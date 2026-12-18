"""메일 계정에 대한 업무 로직.

MCP(전송 방식)도 IMAPClient(라이브러리)도 모른다. 레지스트리·정책·게이트웨이를 받아
"무엇을 할지"만 정한다. 그래서 가짜 게이트웨이를 넣어 네트워크 없이 테스트할 수 있다.
"""

from __future__ import annotations

import re
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import anyio

from .attachment_text import AttachmentTextExtractor, ExtractError
from .config import Account, AccountRegistry, Limits
from .ids import CursorCodec, DecodeError, MessageIdCodec, MessageRef, SearchCursor
from .imap_client import (
    FetchedMail,
    FolderEntry,
    ImapError,
    ImapGateway,
    MailboxSession,
    SearchQuery,
)
from .mail_parser import Address as ParsedAddress
from .mail_parser import HeaderInfo, MessageParser, PartContent
from .models import (
    AccountList,
    AccountMessages,
    AccountStatus,
    Address,
    Attachment,
    AttachmentText,
    Body,
    Folder,
    FolderList,
    Message,
    MessageBatch,
    MessageError,
    MessageSummary,
    MovedMessage,
    MoveResult,
    SearchResult,
)
from .policy import FEATURE_MOVE, FEATURE_TRASH, AccessPolicy, FolderPolicy


class RequestError(Exception):
    """호출 자체가 잘못됐거나 처리할 수 없을 때 던진다(계약 3장의 첫째 층).

    코드만 담는다. 입력값이나 서버 응답을 메시지에 넣지 않는다.
    """

    UNKNOWN_ACCOUNT = "unknown_account"
    FOLDER_NOT_ALLOWED = "folder_not_allowed"
    INVALID_ARGUMENT = "invalid_argument"
    INVALID_CURSOR = "invalid_cursor"
    STALE_ID = "stale_id"
    NOT_FOUND = "not_found"
    UNSUPPORTED_TYPE = "unsupported_type"
    TOO_LARGE = "too_large"
    FEATURE_DISABLED = "feature_disabled"  # 이 계정에서 그 기능이 꺼져 있음
    TRASH_NOT_FOUND = "trash_not_found"  # 휴지통 폴더를 찾지 못함(IMAP_<N>_TRASH로 지정 가능)
    ALREADY_IN_FOLDER = "already_in_folder"  # 이미 도착 폴더에 있음
    ENCRYPTED = "encrypted"  # 암호 걸린 첨부(풀지 않는다)
    NO_TEXT = "no_text"  # 글자층이 없는 PDF(스캔·사진)
    EXTRACT_FAILED = "extract_failed"  # 첨부 파일이 깨졌거나 해석할 수 없음

    def __init__(self, code: str, detail: str | None = None) -> None:
        # detail은 AI가 인자를 고칠 수 있게 돕는 고정 문구만 넣는다(사용자 데이터 금지).
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


async def _in_thread[T](func: Callable[[], T]) -> T:
    """블로킹 IMAP 작업을 이벤트 루프 밖에서 돌린다."""
    return await anyio.to_thread.run_sync(func)


class AccountService:
    """등록된 계정들의 접속 상태를 다루는 서비스."""

    def __init__(self, registry: AccountRegistry, gateway: ImapGateway) -> None:
        self._registry = registry
        self._gateway = gateway

    async def list_accounts(self) -> AccountList:
        """모든 계정의 접속 상태를 동시에 확인해 등록 순서대로 돌려준다.

        계정 하나가 실패해도 나머지 결과는 그대로 돌려준다.
        """
        statuses: dict[str, AccountStatus] = {}

        async def probe(account: Account) -> None:
            statuses[account.name] = await self._probe(account)

        # 계정마다 접속이 몇 초씩 걸릴 수 있으므로 한꺼번에 시작한다.
        async with anyio.create_task_group() as group:
            for account in self._registry:
                group.start_soon(probe, account)

        # 끝난 순서가 아니라 등록 순서로 정렬해 응답이 매번 같게 한다.
        return AccountList(accounts=[statuses[account.name] for account in self._registry])

    async def _probe(self, account: Account) -> AccountStatus:
        """계정 하나에 로그인해 보고 결과를 상태 객체로 만든다."""
        try:
            # 게이트웨이는 블로킹 방식이라 이벤트 루프를 막지 않도록 스레드에서 실행한다.
            await anyio.to_thread.run_sync(self._gateway.check_login, account)
        except ImapError as exc:
            return AccountStatus(name=account.name, ok=False, error=exc.code)
        return AccountStatus(name=account.name, ok=True)


@dataclass(frozen=True)
class AttachmentContent:
    """get_attachment가 돌려주는 이미지 한 개."""

    content_type: str
    data: bytes


@dataclass(frozen=True)
class _Filter:
    """서버 검색 결과를 계약대로 다시 거르는 조건.

    IMAP 검색은 날짜 단위이고 글자 조건의 해석도 서버마다 다르다. 그래서 서버에서는 넓게
    찾고, 시각과 글자는 여기서 정확히 맞춘다.
    """

    since: datetime | None
    before: datetime | None
    from_text: str | None
    subject_text: str | None

    def server_query(self, unseen: bool) -> SearchQuery:
        """서버에 보낼 조건. 서버 시간대를 모르므로 앞뒤로 하루씩 넓힌다."""
        return SearchQuery(
            since=(self.since - timedelta(days=1)).date() if self.since else None,
            # BEFORE는 "그 날짜보다 앞"이라 그날 자체가 빠진다. 시간대 차이까지 감안해 이틀 넓힌다.
            before=(self.before + timedelta(days=2)).date() if self.before else None,
            unseen=unseen,
        )

    @property
    def has_time(self) -> bool:
        return self.since is not None or self.before is not None

    @property
    def has_text(self) -> bool:
        return bool(self.from_text or self.subject_text)

    def in_time(self, received: datetime) -> bool:
        """수신 시각이 since 이상, before 미만인지."""
        if self.since and received < self.since:
            return False
        return not (self.before and received >= self.before)

    def matches(self, mail: FetchedMail, header: HeaderInfo) -> bool:
        if not self.in_time(mail.received):
            return False
        if self.subject_text and self.subject_text.casefold() not in header.subject.casefold():
            return False
        if self.from_text:
            sender = header.from_
            haystack = f"{sender.name or ''} {sender.address}" if sender else ""
            if self.from_text.casefold() not in haystack.casefold():
                return False
        return True


class MailService:
    """폴더 목록, 메일 검색, 본문·첨부 조회.

    모든 폴더 접근은 AccessPolicy를 먼저 거친다. id에서 꺼낸 계정·폴더도 예외가 아니다.
    계정마다 IMAP 접속은 도구 호출 한 번에 한 번만 연다.
    """

    # 첨부로 돌려줄 수 있는 이미지 형식. SVG는 스크립트·외부 참조를 품을 수 있어 뺀다.
    _IMAGE_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
    # 검색에서 헤더를 한 번에 가져올 수
    _SCAN_BATCH = 50

    def __init__(
        self,
        registry: AccountRegistry,
        gateway: ImapGateway,
        policy: AccessPolicy,
        limits: Limits,
        parser: MessageParser | None = None,
    ) -> None:
        self._registry = registry
        self._gateway = gateway
        self._policy = policy
        self._limits = limits
        self._parser = parser or MessageParser()
        self._extractor = AttachmentTextExtractor(limits)
        self._ids = MessageIdCodec()
        self._cursors = CursorCodec()

    @property
    def limits(self) -> Limits:
        return self._limits

    # --- list_folders ---

    async def list_folders(self, account: str) -> FolderList:
        """허용된 폴더만 돌려준다. 허용하지 않은 폴더는 있다는 사실조차 알리지 않는다."""
        target = self._account(account)

        def work() -> list[Folder]:
            with self._gateway.open_session(target) as session:
                return [
                    Folder(name=FolderPolicy.canonical(entry.name), role=entry.role)
                    for entry in session.list_folders()
                    if entry.selectable and self._policy.allows_folder(target.name, entry.name)
                ]

        try:
            folders = await _in_thread(work)
        except ImapError as exc:
            raise RequestError(exc.code) from None
        return FolderList(account=target.name, folders=folders)

    # --- search_messages ---

    async def search_messages(
        self,
        *,
        account: str | None = None,
        folder: str | None = None,
        since: str | None = None,
        before: str | None = None,
        from_contains: str | None = None,
        subject_contains: str | None = None,
        unread_only: bool = False,
        limit: int | None = None,
        include_preview: bool = False,
        cursor: str | None = None,
    ) -> SearchResult:
        """조건에 맞는 메일 목록을 계정별로 묶어 최신순으로 돌려준다."""
        lim = self._limits
        limit = lim.search_limit_default if limit is None else limit
        if not 1 <= limit <= lim.search_limit_max:
            raise RequestError(RequestError.INVALID_ARGUMENT, f"limit은 1~{lim.search_limit_max}")
        folder_name = FolderPolicy.canonical((folder or "").strip() or "INBOX")
        filt = _Filter(
            since=self._parse_time(since, "since"),
            before=self._parse_time(before, "before"),
            from_text=(from_contains or "").strip() or None,
            subject_text=(subject_contains or "").strip() or None,
        )
        job = _SearchJob(filt, unread_only, limit, include_preview)

        if cursor is not None and not account:
            raise RequestError(RequestError.INVALID_ARGUMENT, "cursor는 account와 함께 쓴다")
        if account:
            target = self._account(account)
            if not self._policy.allows_folder(target.name, folder_name):
                raise RequestError(RequestError.FOLDER_NOT_ALLOWED)
            position = self._decode_cursor(cursor, target.name, folder_name) if cursor else None
            result = await self._search_one(target, folder_name, job, position)
            if result.error == RequestError.FOLDER_NOT_ALLOWED:
                # 계정을 지정한 호출에서는 "허용 안 됨"과 같은 모양(호출 오류)으로 답한다.
                raise RequestError(RequestError.FOLDER_NOT_ALLOWED)
            return SearchResult(results=[result])

        results: dict[str, AccountMessages] = {}

        async def run(target: Account) -> None:
            results[target.name] = await self._search_one(target, folder_name, job, None)

        async with anyio.create_task_group() as group:
            for target in self._registry:
                group.start_soon(run, target)
        return SearchResult(results=[results[a.name] for a in self._registry])

    async def _search_one(
        self, target: Account, folder: str, job: _SearchJob, position: SearchCursor | None
    ) -> AccountMessages:
        """계정 하나를 검색한다. 접속 실패와 폴더 문제는 묶음의 error로 바꾼다."""
        empty = AccountMessages(account=target.name, folder=folder, messages=[])
        if not self._policy.allows_folder(target.name, folder):
            return empty.model_copy(update={"error": RequestError.FOLDER_NOT_ALLOWED})
        try:
            return await _in_thread(lambda: self._search_sync(target, folder, job, position))
        except ImapError as exc:
            code = (
                RequestError.FOLDER_NOT_ALLOWED
                if exc.code == ImapError.FOLDER_MISSING
                else exc.code
            )
            return empty.model_copy(update={"error": code})

    def _search_sync(
        self, target: Account, folder: str, job: _SearchJob, position: SearchCursor | None
    ) -> AccountMessages:
        """접속 하나로 폴더 선택 → 검색 → 헤더 확인 → (필요하면) 미리보기까지 끝낸다."""
        with self._gateway.open_session(target) as session:
            validity = session.select(folder)
            if position and position.uidvalidity != validity:
                raise RequestError(RequestError.INVALID_CURSOR)
            uids = sorted(set(session.search(job.filter.server_query(job.unread_only))))
            uids.reverse()  # UID가 클수록 나중에 받은 메일이다
            if job.filter.has_time:
                # 서버 검색은 날짜 단위로 넓게 찾았으므로, 수신 시각으로 정확히 잘라
                # total이 시각 조건까지 맞는 값이 되게 한다.
                received = session.fetch_dates(uids)
                uids = [u for u in uids if u in received and job.filter.in_time(received[u])]
            total = len(uids)
            if position:
                uids = [u for u in uids if u < position.before_uid]

            picked, examined = self._scan(session, uids, job)
            more = examined < len(uids)
            next_cursor = None
            if more and examined:
                next_cursor = self._cursors.encode(
                    SearchCursor(target.name, folder, validity, uids[examined - 1])
                )
            previews = self._previews(session, picked) if job.include_preview else {}

        messages = [
            self._summary(target.name, folder, validity, mail, header, previews.get(mail.uid))
            for mail, header in picked
        ]
        estimate = job.filter.has_text
        if estimate and position is None and examined == len(uids):
            # 첫 쪽에서 후보를 끝까지 훑었다면 글자 조건에 맞는 수를 정확히 안다.
            # 상한값(후보 수)보다 이 값이 AI의 판단에 훨씬 쓸모 있다.
            total, estimate = len(picked), False
        return AccountMessages(
            account=target.name,
            folder=folder,
            messages=messages,
            next_cursor=next_cursor,
            total=total,
            total_pages=-(-total // job.limit),  # 올림 나눗셈
            remaining=len(uids) - examined,
            total_is_estimate=estimate,
        )

    def _scan(
        self, session: MailboxSession, uids: list[int], job: _SearchJob
    ) -> tuple[list[tuple[FetchedMail, HeaderInfo]], int]:
        """최신 UID부터 헤더를 확인해 조건에 맞는 것을 limit개까지 모은다.

        훑는 수에 상한을 둔다. 상한에 닿으면 모은 만큼만 돌려주고 커서로 이어 가게 한다.
        돌려주는 두 번째 값은 uids 앞에서부터 확인을 마친 개수다.
        """
        picked: list[tuple[FetchedMail, HeaderInfo]] = []
        examined = 0
        scan_max = self._limits.search_scan_max
        while examined < len(uids) and len(picked) < job.limit and examined < scan_max:
            size = min(self._SCAN_BATCH, scan_max - examined)
            batch = uids[examined : examined + size]
            fetched = {mail.uid: mail for mail in session.fetch_summaries(batch)}
            for uid in batch:
                examined += 1
                mail = fetched.get(uid)
                if mail is not None:
                    header = self._parser.parse_header(mail.data)
                    if job.filter.matches(mail, header):
                        picked.append((mail, header))
                if len(picked) >= job.limit:
                    break
        return picked, examined

    def _previews(
        self, session: MailboxSession, picked: list[tuple[FetchedMail, HeaderInfo]]
    ) -> dict[int, str]:
        """고른 메일의 정리한 본문 앞부분. 같은 접속에서 한 번에 가져온다."""
        if not picked:
            return {}
        size = self._limits.preview_chars
        full = session.fetch_full([mail.uid for mail, _ in picked])
        return {mail.uid: self._parser.parse_body(mail.data).text[:size] for mail in full}

    def _decode_cursor(self, cursor: str, account: str, folder: str) -> SearchCursor:
        """커서를 되읽고, 지금 요청한 계정·폴더의 커서인지 확인한다."""
        try:
            position = self._cursors.decode(cursor)
        except DecodeError:
            raise RequestError(RequestError.INVALID_CURSOR) from None
        if position.account != account or FolderPolicy.canonical(position.folder) != folder:
            raise RequestError(RequestError.INVALID_CURSOR)
        return position

    @staticmethod
    def _parse_time(value: str | None, name: str) -> datetime | None:
        """ISO 8601 문자열을 시각으로 바꾼다. 시간대가 없으면 UTC로 본다."""
        if value is None or not value.strip():
            return None
        try:
            parsed = datetime.fromisoformat(value.strip())
        except ValueError:
            raise RequestError(RequestError.INVALID_ARGUMENT, f"{name}는 ISO 8601") from None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)

    # --- get_messages ---

    async def get_messages(
        self, ids: list[str], max_chars: int | None = None, offset: int = 0
    ) -> MessageBatch:
        """메일 여러 통의 본문을 가져온다. 일부가 실패해도 나머지는 돌려준다."""
        lim = self._limits
        max_chars = lim.body_chars_default if max_chars is None else max_chars
        if not 1 <= len(ids) <= lim.get_messages_max_ids:
            raise RequestError(
                RequestError.INVALID_ARGUMENT, f"ids는 1~{lim.get_messages_max_ids}개"
            )
        self._check_max_chars(max_chars)
        if offset < 0 or (offset and len(ids) > 1):
            raise RequestError(
                RequestError.INVALID_ARGUMENT, "offset은 0 이상, ids가 1개일 때만 쓴다"
            )

        outcomes: dict[str, Message | str] = {}
        by_account: OrderedDict[str, dict[str, MessageRef]] = OrderedDict()
        for raw_id in dict.fromkeys(ids):  # 같은 id를 두 번 줘도 한 번만 가져온다
            try:
                ref = self._resolve(raw_id)
            except RequestError as exc:
                outcomes[raw_id] = exc.code
                continue
            by_account.setdefault(ref.account, {})[raw_id] = ref

        async def run(name: str, refs: dict[str, MessageRef]) -> None:
            target = self._registry.get(name)
            assert target is not None  # _resolve가 이미 확인했다
            try:
                found = await _in_thread(lambda: self._fetch_sync(target, refs, max_chars, offset))
            except ImapError as exc:
                found = dict.fromkeys(refs, exc.code)
            outcomes.update(found)

        async with anyio.create_task_group() as group:
            for name, refs in by_account.items():
                group.start_soon(run, name, refs)

        messages: list[Message] = []
        errors: list[MessageError] = []
        for raw_id in dict.fromkeys(ids):
            outcome = outcomes[raw_id]
            if isinstance(outcome, Message):
                messages.append(outcome)
            else:
                errors.append(MessageError(id=raw_id, error=outcome))
        return MessageBatch(messages=messages, errors=errors)

    def _fetch_sync(
        self, target: Account, refs: dict[str, MessageRef], max_chars: int, offset: int
    ) -> dict[str, Message | str]:
        """접속 하나로 한 계정의 메일들을 폴더별로 가져온다."""
        out: dict[str, Message | str] = {}
        by_folder: OrderedDict[str, dict[str, MessageRef]] = OrderedDict()
        for raw_id, ref in refs.items():
            by_folder.setdefault(ref.folder, {})[raw_id] = ref
        with self._gateway.open_session(target) as session:
            for folder, group in by_folder.items():
                try:
                    validity = session.select(folder)
                except ImapError as exc:
                    if exc.code != ImapError.FOLDER_MISSING:
                        raise
                    out.update(dict.fromkeys(group, RequestError.FOLDER_NOT_ALLOWED))
                    continue
                wanted = {}
                for raw_id, ref in group.items():
                    if ref.uidvalidity != validity:
                        out[raw_id] = RequestError.STALE_ID
                    else:
                        wanted[raw_id] = ref
                if not wanted:
                    continue
                mails = {m.uid: m for m in session.fetch_full([r.uid for r in wanted.values()])}
                for raw_id, ref in wanted.items():
                    mail = mails.get(ref.uid)
                    out[raw_id] = (
                        self._message(raw_id, ref, mail, max_chars, offset)
                        if mail
                        else RequestError.NOT_FOUND
                    )
        return out

    # --- get_attachment ---

    async def get_attachment(self, id: str, part: str) -> AttachmentContent:
        """첨부·본문 내 이미지 하나를 가져온다. 1차에서는 이미지만 돌려준다."""
        found = await self._find_part(id, part)
        if found.content_type not in self._IMAGE_TYPES:
            raise RequestError(RequestError.UNSUPPORTED_TYPE)
        if len(found.data) > self._limits.attachment_max_bytes:
            raise RequestError(RequestError.TOO_LARGE)
        return AttachmentContent(content_type=found.content_type, data=found.data)

    # --- read_attachment ---

    async def read_attachment(
        self, id: str, part: str, max_chars: int | None = None, offset: int = 0
    ) -> AttachmentText:
        """첨부 문서(PDF·엑셀·csv·txt)에서 글자를 뽑아 offset부터 max_chars만큼 돌려준다.

        서버가 상태를 기억하지 않으므로 이어 읽을 때마다 첨부를 다시 받아 다시 뽑는다.
        """
        lim = self._limits
        max_chars = lim.body_chars_default if max_chars is None else max_chars
        self._check_max_chars(max_chars)
        if offset < 0:
            raise RequestError(RequestError.INVALID_ARGUMENT, "offset은 0 이상")
        found = await self._find_part(id, part)
        if self._extractor.detect(found.content_type, found.filename) is None:
            raise RequestError(RequestError.UNSUPPORTED_TYPE)
        if len(found.data) > lim.attachment_max_bytes:
            raise RequestError(RequestError.TOO_LARGE)
        try:
            extracted = await _in_thread(
                lambda: self._extractor.extract(
                    found.data, found.content_type, found.filename, found.charset
                )
            )
        except ExtractError as exc:
            raise RequestError(exc.code) from None
        chunk, total, next_offset = self._slice(extracted.text, offset, max_chars)
        return AttachmentText(
            id=id,
            part=part.strip(),
            filename=found.filename,
            format=extracted.format,
            text=chunk,
            total_chars=total,
            truncated=next_offset is not None,
            next_offset=next_offset,
            complete=extracted.complete,
            pages=extracted.pages,
        )

    async def _find_part(self, id: str, part: str) -> PartContent:
        """id의 메일을 받아 부분 번호로 첨부 하나를 찾는다. 허용 폴더 검사를 거친다."""
        ref = self._resolve(id)
        target = self._registry.get(ref.account)
        assert target is not None

        def work() -> PartContent | None:
            with self._gateway.open_session(target) as session:
                if session.select(ref.folder) != ref.uidvalidity:
                    raise RequestError(RequestError.STALE_ID)
                mails = session.fetch_full([ref.uid])
            if not mails:
                raise RequestError(RequestError.NOT_FOUND)
            return self._parser.find_part(mails[0].data, part.strip())

        try:
            found = await _in_thread(work)
        except ImapError as exc:
            if exc.code == ImapError.FOLDER_MISSING:
                raise RequestError(RequestError.FOLDER_NOT_ALLOWED) from None
            raise RequestError(exc.code) from None
        if found is None:
            raise RequestError(RequestError.NOT_FOUND)
        return found

    # --- move_messages / trash_messages ---

    # 서버가 \Trash 표시를 주지 않을 때 휴지통으로 볼 이름. 앞에 있을수록 먼저 쓴다.
    _TRASH_NAMES = ("휴지통", "Trash", "Deleted Messages", "Deleted Items", "지운편지함")

    async def move_messages(self, ids: list[str], folder: str) -> MoveResult:
        """메일을 같은 계정의 허용 폴더로 옮긴다. 출발·도착 폴더가 모두 허용 목록에 있어야 한다."""
        destination = FolderPolicy.canonical((folder or "").strip())
        if not destination:
            raise RequestError(RequestError.INVALID_ARGUMENT, "folder가 비어 있다")
        return await self._move(ids, FEATURE_MOVE, destination)

    async def trash_messages(self, ids: list[str]) -> MoveResult:
        """메일을 그 계정의 휴지통으로 옮긴다. 영구 삭제는 하지 않는다.

        휴지통은 허용 폴더 목록에 없어도 보낼 수 있다(읽으려면 목록에 있어야 한다).
        """
        return await self._move(ids, FEATURE_TRASH, None)

    async def _move(self, ids: list[str], feature: str, destination: str | None) -> MoveResult:
        """id를 계정별로 묶어 옮긴다. 일부가 실패해도 나머지는 처리한다."""
        limit = self._limits.move_max_ids
        if not 1 <= len(ids) <= limit:
            raise RequestError(RequestError.INVALID_ARGUMENT, f"ids는 1~{limit}개")

        outcomes: dict[str, MovedMessage | str] = {}
        by_account: OrderedDict[str, dict[str, MessageRef]] = OrderedDict()
        for raw_id in dict.fromkeys(ids):
            try:
                ref = self._resolve_for(raw_id, feature)
            except RequestError as exc:
                outcomes[raw_id] = exc.code
                continue
            by_account.setdefault(ref.account, {})[raw_id] = ref

        async def run(name: str, refs: dict[str, MessageRef]) -> None:
            target = self._registry.get(name)
            assert target is not None  # _resolve_for가 이미 확인했다
            try:
                done = await _in_thread(lambda: self._move_sync(target, refs, feature, destination))
            except ImapError as exc:
                done = dict.fromkeys(refs, exc.code)
            outcomes.update(done)

        async with anyio.create_task_group() as group:
            for name, refs in by_account.items():
                group.start_soon(run, name, refs)

        moved: list[MovedMessage] = []
        errors: list[MessageError] = []
        for raw_id in dict.fromkeys(ids):
            outcome = outcomes[raw_id]
            if isinstance(outcome, MovedMessage):
                moved.append(outcome)
            else:
                errors.append(MessageError(id=raw_id, error=outcome))
        return MoveResult(moved=moved, errors=errors)

    def _move_sync(
        self,
        target: Account,
        refs: dict[str, MessageRef],
        feature: str,
        destination: str | None,
    ) -> dict[str, MovedMessage | str]:
        """접속 하나로 한 계정의 메일을 출발 폴더별로 옮긴다.

        도중에 접속이 끊기면 이미 옮긴 메일은 그대로 보고하고, 처리하지 못한 메일에만 원인을 붙인다.
        """
        out: dict[str, MovedMessage | str] = {}
        try:
            with self._gateway.open_session(target) as session:
                entries = [e for e in session.list_folders() if e.selectable]
                if feature == FEATURE_TRASH:
                    dest = self._find_trash(entries, target)
                    if dest is None:
                        return dict.fromkeys(refs, RequestError.TRASH_NOT_FOUND)
                else:
                    assert destination is not None
                    dest = self._server_name(entries, destination)
                    if not self._may_move_into(target, entries, dest):
                        return dict.fromkeys(refs, RequestError.FOLDER_NOT_ALLOWED)
                    assert dest is not None

                by_folder: OrderedDict[str, dict[str, MessageRef]] = OrderedDict()
                for raw_id, ref in refs.items():
                    if FolderPolicy.canonical(ref.folder) == FolderPolicy.canonical(dest):
                        out[raw_id] = RequestError.ALREADY_IN_FOLDER
                    else:
                        by_folder.setdefault(ref.folder, {})[raw_id] = ref
                for folder, group in by_folder.items():
                    out.update(self._move_folder(session, target.name, folder, group, dest))
        except ImapError as exc:
            for raw_id in refs:
                out.setdefault(raw_id, exc.code)
        return out

    def _may_move_into(self, target: Account, entries: list[FolderEntry], dest: str | None) -> bool:
        """move_messages의 도착 폴더 검사. 서버에 있고, 허용 목록에 있고, 휴지통이 아니어야 한다.

        휴지통은 trash 기능이 켜진 계정에서만 이동으로 보낼 수 있다. 휴지통을 못 알아보면
        삭제가 새어 나가므로 휴지통 후보는 넓게 잡고 대소문자를 가리지 않는다.
        """
        if dest is None or not self._policy.listed(target.name, dest):
            return False
        if dest.casefold() in self._trash_like(entries, target):
            return self._policy.can(target.name, FEATURE_TRASH)
        return True

    @staticmethod
    def _server_name(entries: list[FolderEntry], name: str) -> str | None:
        """요청한 폴더 이름을 서버의 실제 이름으로 바꾼다. 없거나 애매하면 None.

        대소문자를 가리지 않는 서버에서 "deleted items"가 "Deleted Items"로 열리는 것을
        정책 검사가 놓치지 않게, 이후 검사는 모두 서버의 실제 이름으로 한다.
        """
        wanted = FolderPolicy.canonical(name)
        for entry in entries:
            if FolderPolicy.canonical(entry.name) == wanted:
                return FolderPolicy.canonical(entry.name)
        loose = [e.name for e in entries if e.name.casefold() == wanted.casefold()]
        return FolderPolicy.canonical(loose[0]) if len(loose) == 1 else None

    @classmethod
    def _looks_like_trash(cls, name: str) -> bool:
        """흔한 휴지통 이름이거나, 상위 폴더 아래의 그 이름(예: INBOX.Trash)인지."""
        known = {n.casefold() for n in cls._TRASH_NAMES}
        last = re.split(r"[/.]", name)[-1]
        return name.casefold() in known or last.casefold() in known

    @classmethod
    def _trash_like(cls, entries: list[FolderEntry], target: Account) -> set[str]:
        """휴지통으로 볼 폴더 이름들(casefold). 설정값, \\Trash 표시, 흔한 이름을 모두 넣는다."""
        names = {e.name.casefold() for e in entries if e.role == "trash"}
        names |= {e.name.casefold() for e in entries if cls._looks_like_trash(e.name)}
        if target.trash:
            names.add(target.trash.casefold())
        return names

    @classmethod
    def _find_trash(cls, entries: list[FolderEntry], target: Account) -> str | None:
        """휴지통으로 보낼 폴더. 설정 → 서버의 \\Trash 표시 → 흔한 이름 순서로 찾는다."""
        if target.trash:
            return cls._server_name(entries, target.trash) or target.trash
        for entry in entries:
            if entry.role == "trash":
                return entry.name
        for known in cls._TRASH_NAMES:
            for entry in entries:
                if entry.name.casefold() == known.casefold():
                    return entry.name
        return next((e.name for e in entries if cls._looks_like_trash(e.name)), None)

    def _move_folder(
        self,
        session: MailboxSession,
        account: str,
        folder: str,
        group: dict[str, MessageRef],
        dest: str,
    ) -> dict[str, MovedMessage | str]:
        """출발 폴더 하나의 메일을 dest로 옮긴다."""
        out: dict[str, MovedMessage | str] = {}
        try:
            validity = session.select(folder, writable=True)
        except ImapError as exc:
            if exc.code != ImapError.FOLDER_MISSING:
                raise
            return dict.fromkeys(group, RequestError.FOLDER_NOT_ALLOWED)
        wanted: dict[str, MessageRef] = {}
        for raw_id, ref in group.items():
            if ref.uidvalidity != validity:
                out[raw_id] = RequestError.STALE_ID
            else:
                wanted[raw_id] = ref
        present = session.existing([r.uid for r in wanted.values()]) if wanted else set()
        for raw_id, ref in list(wanted.items()):
            if ref.uid not in present:
                out[raw_id] = RequestError.NOT_FOUND
                del wanted[raw_id]
        if not wanted:
            return out
        try:
            result = session.move(sorted({r.uid for r in wanted.values()}), dest)
        except ImapError as exc:
            if exc.code == ImapError.FOLDER_MISSING:
                # 도착 폴더가 없거나 서버가 거절했다. 없는 폴더와 허용 안 된 폴더는 구분하지 않는다.
                return {**out, **dict.fromkeys(wanted, RequestError.FOLDER_NOT_ALLOWED)}
            raise
        for raw_id, ref in wanted.items():
            new_uid = result.new_uids.get(ref.uid)
            if result.uidvalidity is not None and new_uid is None:
                # 서버가 옮긴 목록을 알려 줬는데 빠져 있다: 확인과 이동 사이에 지워진 메일이다.
                out[raw_id] = RequestError.NOT_FOUND
                continue
            new_id = (
                self._ids.encode(MessageRef(account, dest, result.uidvalidity, new_uid))
                if new_uid is not None and result.uidvalidity is not None
                else None
            )
            out[raw_id] = MovedMessage(id=raw_id, folder=dest, new_id=new_id)
        return out

    # --- 공통 ---

    def _account(self, name: str) -> Account:
        """별칭으로 계정을 찾는다. 없으면 unknown_account."""
        target = self._registry.get((name or "").strip())
        if target is None:
            raise RequestError(RequestError.UNKNOWN_ACCOUNT)
        return target

    def _resolve_for(self, raw_id: str, feature: str) -> MessageRef:
        """쓰기 기능용 id 검사. 기능이 켜져 있고 출발 폴더가 허용 목록에 있어야 한다."""
        try:
            ref = self._ids.decode(raw_id)
        except DecodeError:
            raise RequestError(RequestError.INVALID_ARGUMENT, "알 수 없는 id") from None
        self._account(ref.account)
        if not self._policy.can(ref.account, feature):
            raise RequestError(RequestError.FEATURE_DISABLED)
        if not self._policy.listed(ref.account, ref.folder):
            raise RequestError(RequestError.FOLDER_NOT_ALLOWED)
        return ref

    def _resolve(self, raw_id: str) -> MessageRef:
        """id를 되읽고 접근 정책을 검사한다. id는 AI가 지어낼 수 있으므로 매번 검사한다."""
        try:
            ref = self._ids.decode(raw_id)
        except DecodeError:
            raise RequestError(RequestError.INVALID_ARGUMENT, "알 수 없는 id") from None
        self._account(ref.account)
        if not self._policy.allows_folder(ref.account, ref.folder):
            raise RequestError(RequestError.FOLDER_NOT_ALLOWED)
        return ref

    def _summary(
        self,
        account: str,
        folder: str,
        validity: int,
        mail: FetchedMail,
        header: HeaderInfo,
        preview: str | None,
    ) -> MessageSummary:
        ref = MessageRef(account, folder, validity, mail.uid)
        fields = self._summary_fields(self._ids.encode(ref), ref, mail, header)
        return MessageSummary(**fields, preview=preview)

    def _message(
        self, raw_id: str, ref: MessageRef, mail: FetchedMail, max_chars: int, offset: int
    ) -> Message:
        """메일 전체를 Message로 만든다. 본문은 offset부터 max_chars만큼 자른다."""
        header = self._parser.parse_header(mail.data)
        parsed = self._parser.parse_body(mail.data)
        chunk, total, next_offset = self._slice(parsed.text, offset, max_chars)
        attachments = [
            Attachment(
                part=a.part,
                filename=a.filename,
                content_type=a.content_type,
                size_bytes=a.size_bytes,
                inline=a.inline,
            )
            for a in parsed.attachments
        ]
        fields = self._summary_fields(raw_id, ref, mail, header)
        fields["has_attachments"] = bool(attachments)
        return Message(
            **fields,
            cc=[self._address(a) for a in header.cc],
            reply_to=self._address(header.reply_to) if header.reply_to else None,
            in_reply_to=header.in_reply_to,
            body=Body(
                text=chunk,
                source=parsed.source,
                total_chars=total,
                truncated=next_offset is not None,
                next_offset=next_offset,
                image_only=parsed.image_only,
            ),
            attachments=attachments,
        )

    def _check_max_chars(self, max_chars: int) -> None:
        lim = self._limits
        if not lim.body_chars_min <= max_chars <= lim.body_chars_max:
            raise RequestError(
                RequestError.INVALID_ARGUMENT,
                f"max_chars는 {lim.body_chars_min}~{lim.body_chars_max}",
            )

    @staticmethod
    def _slice(text: str, offset: int, max_chars: int) -> tuple[str, int, int | None]:
        """글자를 offset부터 max_chars만큼 자른다. (조각, 전체 길이, 다음 offset)."""
        total = len(text)
        start = min(offset, total)
        chunk = text[start : start + max_chars]
        end = start + len(chunk)
        return chunk, total, end if end < total else None

    def _summary_fields(
        self, raw_id: str, ref: MessageRef, mail: FetchedMail, header: HeaderInfo
    ) -> dict:
        """목록과 본문 응답이 함께 쓰는 필드."""
        return {
            "id": raw_id,
            "message_id": header.message_id,
            "account": ref.account,
            "folder": ref.folder,
            "subject": header.subject,
            "from_": self._address(header.from_) if header.from_ else None,
            "to": [self._address(a) for a in header.to],
            "date": mail.received.isoformat(),
            "seen": mail.seen,
            "flagged": mail.flagged,
            "size_bytes": mail.size,
            "has_attachments": mail.has_attachments,
        }

    @staticmethod
    def _address(value: ParsedAddress) -> Address:
        return Address(name=value.name, address=value.address)


@dataclass(frozen=True)
class _SearchJob:
    """계정마다 똑같이 적용할 검색 작업 내용."""

    filter: _Filter
    unread_only: bool
    limit: int
    include_preview: bool
