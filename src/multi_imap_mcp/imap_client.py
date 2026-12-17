"""IMAP 서버와의 통신.

IMAPClient 라이브러리를 쓰는 곳은 이 모듈뿐이다. 다른 모듈은 ImapGateway와 이 모듈의
값 객체(FolderEntry 등)만 알면 되므로, 나중에 라이브러리를 바꾸더라도 이 파일만 고치면 된다.
"""

from __future__ import annotations

import re
import ssl
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime

from imapclient import IMAPClient
from imapclient.exceptions import IMAPClientAbortError, IMAPClientError, LoginError

from .config import Account


class ImapError(Exception):
    """IMAP 작업 실패.

    원인을 분류한 짧은 코드만 담는다. 서버 응답 원문이나 계정 정보는 담지 않는다.
    이 코드는 AI에게 그대로 전달되기 때문이다.
    """

    # 실패 원인 코드
    AUTH_FAILED = "auth_failed"  # 아이디·비밀번호가 틀림, 또는 IMAP 사용이 꺼져 있음
    TLS_FAILED = "tls_failed"  # 인증서 검증 등 TLS 단계 실패
    TIMEOUT = "timeout"  # 제한 시간 안에 응답이 없음
    CONNECTION_FAILED = "connection_failed"  # 주소·포트 오류, 네트워크 차단 등
    # 폴더를 열 수 없음(없거나 선택 불가). 서비스가 folder_not_allowed로 바꿔 내보낸다.
    # 없는 폴더와 허용하지 않은 폴더를 구분해 주지 않기 위해서다.
    FOLDER_MISSING = "folder_missing"
    # 서버가 MOVE(RFC 6851)를 지원하지 않음. 복사 후 지우기로 흉내 내지 않는다.
    # 그 방식은 EXPUNGE가 다른 메일까지 영구 삭제할 수 있어서다.
    MOVE_UNSUPPORTED = "move_unsupported"

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class FolderEntry:
    """서버에 있는 폴더 하나."""

    name: str  # 사람이 읽는 이름(수정 UTF-7을 푼 것)
    role: str | None  # inbox · sent · drafts · trash · junk · archive 또는 None
    selectable: bool  # 메일을 담을 수 있는 폴더인지(\Noselect가 아닌지)


@dataclass(frozen=True)
class SearchQuery:
    """서버에 보낼 검색 조건. 날짜 단위라 서비스가 시각으로 다시 거른다.

    보낸이·제목 같은 글자 조건은 일부러 없다. 카카오 IMAP 서버는 FROM·SUBJECT 검색을
    거절하지 않으면서, 인코딩된(RFC 2047) 제목과 이름을 풀지 않고 비교해 빈 결과를 돌려준다
    (2026-12-15 실제 계정 확인: "개발", "JAVA" 모두 0건). 오류가 아니라 틀린 결과라
    대비할 수도 없으므로, 글자 조건은 서비스가 헤더를 풀어 직접 거른다.
    """

    since: date | None = None
    before: date | None = None
    unseen: bool = False


@dataclass(frozen=True)
class MoveOutcome:
    """이동 결과. 서버가 COPYUID를 주지 않으면 uidvalidity가 None이고 new_uids가 비어 있다."""

    uidvalidity: int | None  # 도착 폴더의 UIDVALIDITY
    new_uids: dict[int, int]  # 원래 UID → 도착 폴더의 새 UID


@dataclass(frozen=True)
class FetchedMail:
    """서버에서 가져온 메일 한 통의 원재료.

    목록용으로 가져오면 data에 헤더만, 본문용으로 가져오면 메일 전체가 들어 있다.
    """

    uid: int
    data: bytes
    received: datetime  # 서버 수신 시각(INTERNALDATE). 시간대 포함
    seen: bool
    flagged: bool
    size: int
    has_attachments: bool


# RFC 6154 특수 폴더 표시 → 계약의 role 값
_ROLE_FLAGS = {
    b"\\sent": "sent",
    b"\\drafts": "drafts",
    b"\\trash": "trash",
    b"\\junk": "junk",
    b"\\archive": "archive",
    b"\\inbox": "inbox",
}
# 목록용으로 가져올 항목. BODY.PEEK는 읽음 표시를 붙이지 않는다.
_SUMMARY_ITEMS = ["BODY.PEEK[HEADER]", "INTERNALDATE", "FLAGS", "RFC822.SIZE", "BODYSTRUCTURE"]
_FULL_ITEMS = ["BODY.PEEK[]", "INTERNALDATE", "FLAGS", "RFC822.SIZE", "BODYSTRUCTURE"]
# 한 번의 FETCH에 넣을 UID 수. 명령 줄이 너무 길어지지 않게 나눈다.
_FETCH_BATCH = 100
# 응답 코드 [COPYUID <uidvalidity> <원래 UID 집합> <새 UID 집합>] (RFC 4315)
_COPYUID = re.compile(rb"COPYUID\s+(\d+)\s+([\d:,]+)\s+([\d:,]+)", re.IGNORECASE)


class MailboxSession:
    """로그인된 접속 하나. 도구 호출 한 번 동안만 살아 있다.

    폴더는 기본으로 읽기 전용(EXAMINE)으로 연다. 실수로라도 메일함 상태를 바꾸지 않기 위해서다.
    쓰기로 여는 것은 이동처럼 메일함을 바꾸는 작업에서 명시적으로 요청할 때뿐이다.
    """

    def __init__(self, client: IMAPClient) -> None:
        self._client = client

    def list_folders(self) -> list[FolderEntry]:
        """서버의 모든 폴더를 돌려준다. 허용 여부는 여기서 가리지 않는다(정책은 서비스 몫)."""
        entries: list[FolderEntry] = []
        for flags, _delimiter, name in self._client.list_folders():
            lowered = {f.lower() for f in flags}
            role = next((r for f, r in _ROLE_FLAGS.items() if f in lowered), None)
            if name.upper() == "INBOX":
                role = "inbox"
            selectable = b"\\noselect" not in lowered and b"\\nonexistent" not in lowered
            entries.append(FolderEntry(name=str(name), role=role, selectable=selectable))
        return entries

    def select(self, folder: str, writable: bool = False) -> int:
        """폴더를 열고 UIDVALIDITY를 돌려준다. 열 수 없으면 FOLDER_MISSING.

        writable을 주지 않으면 읽기 전용(EXAMINE)으로 연다.
        """
        try:
            response = self._client.select_folder(folder, readonly=not writable)
        except IMAPClientAbortError:
            raise  # 접속이 끊긴 것은 폴더 문제가 아니다. 바깥에서 connection_failed로 분류한다
        except IMAPClientError:
            raise ImapError(ImapError.FOLDER_MISSING) from None
        return int(response[b"UIDVALIDITY"])

    def search(self, query: SearchQuery) -> list[int]:
        """날짜·읽음 조건에 맞는 UID 목록."""
        criteria: list = []
        if query.since:
            criteria += ["SINCE", query.since]
        if query.before:
            criteria += ["BEFORE", query.before]
        if query.unseen:
            criteria.append("UNSEEN")
        return list(self._client.search(criteria or ["ALL"]))

    def fetch_dates(self, uids: list[int]) -> dict[int, datetime]:
        """수신 시각만 가져온다. 헤더보다 훨씬 가벼워 검색 결과 전체에 써도 부담이 적다."""
        result: dict[int, datetime] = {}
        for start in range(0, len(uids), _FETCH_BATCH):
            batch = uids[start : start + _FETCH_BATCH]
            for uid, data in self._client.fetch(batch, ["INTERNALDATE"]).items():
                if b"INTERNALDATE" in data:
                    result[int(uid)] = self._aware(data[b"INTERNALDATE"])
        return result

    def existing(self, uids: list[int]) -> set[int]:
        """선택한 폴더에 아직 있는 UID만 돌려준다.

        MOVE는 없는 UID를 조용히 건너뛰므로, 무엇을 옮겼는지 정확히 답하려면 먼저 확인한다.
        """
        found: set[int] = set()
        for start in range(0, len(uids), _FETCH_BATCH):
            batch = uids[start : start + _FETCH_BATCH]
            found.update(int(uid) for uid in self._client.fetch(batch, ["FLAGS"]))
        return found & set(uids)

    def move(self, uids: list[int], folder: str) -> MoveOutcome:
        """선택한 폴더의 메일을 folder로 옮긴다.

        새 UID는 서버가 COPYUID를 알려 줄 때만 채운다. 폴더는 writable로 열어 두어야 한다.
        """
        if not self._client.has_capability("MOVE"):
            raise ImapError(ImapError.MOVE_UNSUPPORTED)
        untagged = getattr(getattr(self._client, "_imap", None), "untagged_responses", None)
        if isinstance(untagged, dict):
            untagged.pop("COPYUID", None)  # 이전 명령의 응답이 섞이지 않게 비운다
        try:
            self._client.move(uids, folder)
        except IMAPClientAbortError:
            raise
        except IMAPClientError:
            # 도착 폴더가 없거나 서버가 거절함. 원인 문구에는 서버 응답이 들어 있어 버린다.
            raise ImapError(ImapError.FOLDER_MISSING) from None
        # imaplib은 응답 코드 [COPYUID ...]를 꼬리(tagged)·중간(untagged) 응답 어느 쪽에 오든
        # untagged_responses["COPYUID"]에 이름을 뗀 채("<uidvalidity> <원래> <새>") 모아 둔다.
        # IMAPClient.move()의 반환값에는 이 정보가 없다.
        texts: list[bytes] = []
        if isinstance(untagged, dict):
            texts += [b"COPYUID " + v for v in untagged.pop("COPYUID", []) if isinstance(v, bytes)]
        validity: int | None = None
        mapping: dict[int, int] = {}
        for text in texts:
            for found_validity, old_set, new_set in _COPYUID.findall(text):
                old, new = _expand(old_set), _expand(new_set)
                if len(old) == len(new):
                    validity = int(found_validity)
                    mapping.update(zip(old, new, strict=True))
        return MoveOutcome(validity, mapping)

    def fetch_summaries(self, uids: list[int]) -> list[FetchedMail]:
        """목록용 정보(헤더, 수신 시각, 표시, 크기)를 가져온다."""
        return self._fetch(uids, _SUMMARY_ITEMS, b"BODY[HEADER]")

    def fetch_full(self, uids: list[int]) -> list[FetchedMail]:
        """메일 전체를 가져온다. 읽음 표시는 붙지 않는다."""
        return self._fetch(uids, _FULL_ITEMS, b"BODY[]")

    def _fetch(self, uids: list[int], items: list[str], data_key: bytes) -> list[FetchedMail]:
        """요청한 UID 중 서버에 남아 있는 것만 돌려준다. 순서는 보장하지 않는다."""
        result: list[FetchedMail] = []
        for start in range(0, len(uids), _FETCH_BATCH):
            batch = uids[start : start + _FETCH_BATCH]
            for uid, data in self._client.fetch(batch, items).items():
                if data_key not in data:
                    continue  # 그 사이 지워진 메일은 일부 서버가 빈 응답을 준다
                flags = {f.lower() for f in data.get(b"FLAGS", ())}
                result.append(
                    FetchedMail(
                        uid=int(uid),
                        data=bytes(data[data_key] or b""),
                        received=self._aware(data.get(b"INTERNALDATE")),
                        seen=b"\\seen" in flags,
                        flagged=b"\\flagged" in flags,
                        size=int(data.get(b"RFC822.SIZE") or 0),
                        has_attachments=_has_attachments(data.get(b"BODYSTRUCTURE")),
                    )
                )
        return result

    @staticmethod
    def _aware(value: datetime | None) -> datetime:
        """시간대 없는 값은 UTC로 본다. normalise_times를 끄면 보통 시간대가 붙어 온다."""
        if value is None:
            return datetime.fromtimestamp(0, UTC)
        return value if value.tzinfo else value.replace(tzinfo=UTC)


def _expand(uid_set: bytes) -> list[int]:
    """ "3,5:7" 같은 UID 집합을 순서대로 펼친다(RFC 4315는 두 집합의 순서가 대응한다고 정한다)."""
    out: list[int] = []
    for part in uid_set.split(b","):
        if b":" in part:
            low, high = (int(x) for x in part.split(b":", 1))
            step = 1 if high >= low else -1
            out.extend(range(low, high + step, step))
        elif part:
            out.append(int(part))
    return out


def _has_attachments(structure) -> bool:
    """BODYSTRUCTURE에서 첨부 유무를 판단한다.

    본문 파싱 규칙(mail_parser)과 같은 기준을 쓴다: 글자(text/*)가 아니거나,
    파일 이름이 있거나, attachment로 표시된 말단 부분이 하나라도 있으면 첨부가 있다.
    """
    if not structure:
        return False
    if isinstance(structure[0], list):  # 멀티파트: 첫 원소가 하위 부분 목록
        return any(_has_attachments(child) for child in structure[0])
    maintype = (structure[0] or b"").lower()
    if maintype != b"text":
        return True
    params = structure[2] if len(structure) > 2 and isinstance(structure[2], tuple) else ()
    if any(isinstance(p, bytes) and p.lower() == b"name" for p in params[::2]):
        return True
    for item in structure[7:]:
        if isinstance(item, tuple) and item and isinstance(item[0], bytes):
            disposition = item[0].lower()
            if disposition == b"attachment":
                return True
            if disposition == b"inline" and len(item) > 1 and isinstance(item[1], tuple):
                dparams = item[1]
                if any(isinstance(p, bytes) and p.lower() == b"filename" for p in dparams[::2]):
                    return True
    return False


class ImapGateway:
    """IMAP 서버로 나가는 관문.

    도구 호출 한 번마다 계정당 접속을 하나 열고 닫는다. 서버가 상태를 들고 있지 않게 하고,
    한 호출 안에서는 접속을 재사용해 왕복을 줄이기 위해서다.
    모든 메서드는 동기(블로킹) 방식이므로 호출하는 쪽에서 스레드로 돌려야 한다.
    """

    def __init__(self, timeout: float) -> None:
        self._timeout = timeout  # 접속과 각 명령의 대기 한도(초)

    def check_login(self, account: Account) -> None:
        """접속해서 로그인만 해 보고 끊는다. 실패하면 ImapError를 던진다."""
        with self.open_session(account):
            pass

    @contextmanager
    def open_session(self, account: Account) -> Iterator[MailboxSession]:
        """로그인된 세션을 연다. with 블록 안에서 난 IMAP 예외는 ImapError로 바뀐다."""
        with self._translate_errors():
            with self._connect(account) as client:
                # 수신 시각을 서버가 준 시간대 그대로 받는다(기본값은 로컬 시각으로 바꿔 버린다).
                client.normalise_times = False
                client.login(account.user, account.password.get_secret_value())
                yield MailboxSession(client)

    def _connect(self, account: Account) -> IMAPClient:
        """계정의 서버에 TLS로 접속한 클라이언트를 만든다. with 문으로 써서 반드시 닫는다."""
        return IMAPClient(account.host, port=account.port, ssl=True, timeout=self._timeout)

    @staticmethod
    def _translate_errors() -> _ErrorTranslator:
        """라이브러리·네트워크 예외를 ImapError로 바꾸는 컨텍스트 매니저를 돌려준다."""
        return _ErrorTranslator()


class _ErrorTranslator:
    """with 블록 안에서 난 예외를 ImapError로 바꾼다.

    예외 종류를 코드로 분류하는 규칙을 한곳에 모아, 메서드마다 같은 except 절을
    되풀이하지 않게 한다. 원래 예외는 이어 붙이지 않는다(from None).
    원문에 서버 응답이나 계정 정보가 들어 있을 수 있기 때문이다.
    """

    def __enter__(self) -> None:
        return None

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb) -> bool:
        if exc is None or isinstance(exc, ImapError):
            return False  # 예외가 없거나 이미 변환된 예외면 그대로 둔다
        code = self._classify(exc)
        if code is None:
            return False  # 우리가 모르는 예외는 숨기지 않고 그대로 올린다
        raise ImapError(code) from None

    @staticmethod
    def _classify(exc: BaseException) -> str | None:
        """예외를 실패 원인 코드로 분류한다. 순서가 중요하다(구체적인 것부터)."""
        if isinstance(exc, LoginError):
            return ImapError.AUTH_FAILED
        if isinstance(exc, ssl.SSLError):  # SSLError는 OSError의 하위라 먼저 검사한다
            return ImapError.TLS_FAILED
        if isinstance(exc, TimeoutError):  # TimeoutError도 OSError의 하위
            return ImapError.TIMEOUT
        if isinstance(exc, (OSError, IMAPClientError)):
            return ImapError.CONNECTION_FAILED
        return None
