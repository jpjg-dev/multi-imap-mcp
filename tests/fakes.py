"""테스트용 가짜 메일 서버와 메일 원문 생성기.

실제 메일 서버에 접속하지 않기 위해 ImapGateway 자리에 FakeGateway를 넣는다.
메일은 바이트 원문을 직접 만들어 쓴다. 파서가 실제 원문을 그대로 읽게 하기 위해서다.
"""

from __future__ import annotations

import base64
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from multi_imap_mcp.config import Account
from multi_imap_mcp.imap_client import (
    FetchedMail,
    FolderEntry,
    ImapError,
    ImapGateway,
    MoveOutcome,
    SearchQuery,
)
from multi_imap_mcp.mail_parser import MessageParser

T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)  # 첫 메일의 수신 시각

# 1x1 PNG
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)


def b64(data: bytes) -> str:
    return base64.encodebytes(data).decode()


def plain_mail(
    subject: str = "안녕하세요",
    body: str = "본문입니다.",
    sender_name: str = "홍길동",
    sender_address: str = "hong@example.com",
    charset: str = "utf-8",
) -> bytes:
    """일반 텍스트 메일. 제목·보낸이 이름은 RFC 2047 B 인코딩, 본문은 base64."""
    enc_subject = base64.b64encode(subject.encode(charset)).decode()
    enc_name = base64.b64encode(sender_name.encode(charset)).decode()
    return (
        f"From: =?{charset}?B?{enc_name}?= <{sender_address}>\r\n"
        "To: Reader <reader@example.org>\r\n"
        f"Subject: =?{charset}?B?{enc_subject}?=\r\n"
        "Message-ID: <m1@example.com>\r\n"
        "MIME-Version: 1.0\r\n"
        f'Content-Type: text/plain; charset="{charset}"\r\n'
        "Content-Transfer-Encoding: base64\r\n\r\n" + b64(body.encode(charset))
    ).encode("ascii")


def html_only_mail() -> bytes:
    html = (
        "<html><head><title>T</title><style>p{color:red}</style></head><body>"
        "<script>alert(1)</script>"
        "<p>첫&nbsp;문단</p><p>둘째   문단</p><br><br><br>"
        '<a href="https://example.com/x">자세히</a>'
        '<img src="https://tracker.example.com/open.gif" alt="로고">'
        "</body></html>"
    )
    return (
        "From: shop@example.com\r\nTo: reader@example.org\r\nSubject: html\r\n"
        "MIME-Version: 1.0\r\nContent-Type: text/html; charset=utf-8\r\n"
        "Content-Transfer-Encoding: base64\r\n\r\n" + b64(html.encode())
    ).encode("ascii")


def image_only_mail() -> bytes:
    return (
        "From: ad@example.com\r\nTo: reader@example.org\r\nSubject: image\r\n"
        "MIME-Version: 1.0\r\n"
        'Content-Type: multipart/related; boundary="B"\r\n\r\n'
        "--B\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
        '<html><body><img src="cid:img1"></body></html>\r\n'
        "--B\r\nContent-Type: image/png\r\nContent-ID: <img1>\r\n"
        "Content-Transfer-Encoding: base64\r\n\r\n" + b64(PNG) + "--B\r\n"
        "Content-Type: application/pdf\r\n"
        'Content-Disposition: attachment; filename="=?utf-8?B?'
        + base64.b64encode("명세서.pdf".encode()).decode()
        + '?="\r\nContent-Transfer-Encoding: base64\r\n\r\n'
        + b64(b"%PDF-1.4")
        + "--B--\r\n"
    ).encode("ascii")


def pdf_bytes(*pages: str) -> bytes:
    """글자층이 있는 PDF. 쪽마다 ASCII 글자 한 줄을 Helvetica로 쓴다. 빈 글자는 빈 쪽이다."""
    count = len(pages)
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids ["
        + b" ".join(f"{4 + 2 * i} 0 R".encode() for i in range(count))
        + f"] /Count {count} >>".encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for i, text in enumerate(pages):
        stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode() if text else b""
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792]"
            b" /Resources << /Font << /F1 3 0 R >> >>" + f" /Contents {5 + 2 * i} 0 R >>".encode()
        )
        objects.append(f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream")
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    size = len(objects) + 1
    out += f"trailer\n<< /Size {size} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def encrypted_pdf(user_password: str, owner_password: str = "owner") -> bytes:
    """암호를 건 PDF. user_password가 빈 글자면 보기 제한만 걸린 PDF다."""
    import io

    from pypdf import PdfReader, PdfWriter

    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(pdf_bytes("Secret quote"))))
    writer.encrypt(user_password, owner_password, algorithm="RC4-128")
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def xlsx_bytes(sheets: dict[str, list[list[object]]]) -> bytes:
    """시트 이름 → 행 목록으로 엑셀 파일을 만든다. '='로 시작하는 글자는 수식이 된다."""
    import io

    from openpyxl import Workbook

    book = Workbook()
    book.remove(book.active)
    for title, rows in sheets.items():
        sheet = book.create_sheet(title)
        for row in rows:
            sheet.append(row)
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def document_mail() -> bytes:
    """PDF·엑셀·csv(EUC-KR)·txt 첨부가 있는 메일. 엑셀은 octet-stream으로 보낸다."""
    pdf = pdf_bytes("Quote total 1,200,000 KRW", "Due 2026-12-31")
    xlsx = xlsx_bytes({"견적": [["품목", "금액"], ["노트북", 1200000], ["합계", "=SUM(B2)"]]})
    csv = "이름,수량\r\n사과,3\r\n".encode("euc-kr")

    def part(content_type: str, name: str, data: bytes) -> str:
        enc = base64.b64encode(name.encode()).decode()
        return (
            f"--B\r\nContent-Type: {content_type}\r\n"
            f'Content-Disposition: attachment; filename="=?utf-8?B?{enc}?="\r\n'
            "Content-Transfer-Encoding: base64\r\n\r\n" + b64(data)
        )

    return (
        "From: vendor@example.com\r\nTo: reader@example.org\r\nSubject: docs\r\n"
        'MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary="B"\r\n\r\n'
        "--B\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n견적서 보내드립니다.\r\n"
        + part("application/pdf", "견적서.pdf", pdf)
        + part("application/octet-stream", "견적.xlsx", xlsx)
        + part("text/csv; charset=euc-kr", "목록.csv", csv)
        + part("text/plain; charset=utf-8", "메모.txt", ("메모 내용\n" * 200).encode())
        + part("application/zip", "묶음.zip", b"PK\x05\x06" + b"\x00" * 18)
        + "--B--\r\n"
    ).encode("utf-8")


@dataclass
class FakeMail:
    raw: bytes
    received: datetime
    seen: bool = False
    flagged: bool = False


@dataclass
class FakeFolder:
    uidvalidity: int = 100
    mails: dict[int, FakeMail] = field(default_factory=dict)
    role: str | None = None


class FakeSession:
    """MailboxSession과 같은 메서드를 가진 가짜.

    move는 쓰기로 연 폴더에서만 동작한다(실제 서버가 EXAMINE 상태의 MOVE를 거절하듯).
    """

    def __init__(
        self,
        folders: dict[str, FakeFolder],
        log: list,
        move_supported: bool = True,
        copyuid: bool = True,
    ) -> None:
        self._folders = folders
        self._selected: FakeFolder | None = None
        self._writable = False
        self._log = log
        self._move_supported = move_supported
        self._copyuid = copyuid

    def list_folders(self) -> list[FolderEntry]:
        # 실제 세션처럼 INBOX에는 inbox 역할을 붙인다.
        return [
            FolderEntry(name, f.role or ("inbox" if name == "INBOX" else None), True)
            for name, f in self._folders.items()
        ]

    def select(self, folder: str, writable: bool = False) -> int:
        key = self._key(folder)
        if key not in self._folders:
            raise ImapError(ImapError.FOLDER_MISSING)
        self._selected = self._folders[key]
        self._writable = writable
        self._log.append(("select", key, writable))
        return self._selected.uidvalidity

    @staticmethod
    def _key(folder: str) -> str:
        return "INBOX" if folder.upper() == "INBOX" else folder

    def existing(self, uids: list[int]) -> set[int]:
        assert self._selected is not None
        return {u for u in uids if u in self._selected.mails}

    def move(self, uids: list[int], folder: str) -> MoveOutcome:
        assert self._selected is not None and self._writable, "읽기 전용 폴더에서 MOVE"
        if not self._move_supported:
            raise ImapError(ImapError.MOVE_UNSUPPORTED)
        dest = self._folders.get(self._key(folder))
        if dest is None:
            raise ImapError(ImapError.FOLDER_MISSING)
        self._log.append(("move", list(uids), self._key(folder)))
        mapping: dict[int, int] = {}
        for uid in uids:
            if uid in self._selected.mails:
                new_uid = max(dest.mails, default=dest.uidvalidity * 1000) + 1
                dest.mails[new_uid] = self._selected.mails.pop(uid)
                mapping[uid] = new_uid
        if not self._copyuid:
            return MoveOutcome(None, {})
        return MoveOutcome(dest.uidvalidity, mapping)

    def search(self, query: SearchQuery) -> list[int]:
        # 실제 서버처럼 날짜 단위로만 거른다. 시각과 글자는 서비스가 다시 거른다.
        assert self._selected is not None
        out = []
        for uid, mail in self._selected.mails.items():
            day = mail.received.date()
            if query.since and day < query.since:
                continue
            if query.before and day >= query.before:
                continue
            if query.unseen and mail.seen:
                continue
            out.append(uid)
        return out

    def fetch_dates(self, uids: list[int]) -> dict:
        assert self._selected is not None
        return {u: self._selected.mails[u].received for u in uids if self._has(u)}

    def fetch_summaries(self, uids: list[int]) -> list[FetchedMail]:
        self._log.append(("fetch_summaries", len(uids)))
        return [self._fetched(uid, header_only=True) for uid in uids if self._has(uid)]

    def fetch_full(self, uids: list[int]) -> list[FetchedMail]:
        self._log.append(("fetch_full", len(uids)))
        return [self._fetched(uid, header_only=False) for uid in uids if self._has(uid)]

    def _has(self, uid: int) -> bool:
        assert self._selected is not None
        return uid in self._selected.mails

    def _fetched(self, uid: int, header_only: bool) -> FetchedMail:
        assert self._selected is not None
        mail = self._selected.mails[uid]
        data = mail.raw.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n" if header_only else mail.raw
        return FetchedMail(
            uid=uid,
            data=data,
            received=mail.received,
            seen=mail.seen,
            flagged=mail.flagged,
            size=len(mail.raw),
            has_attachments=bool(MessageParser().parse_body(mail.raw).attachments),
        )


class FakeGateway(ImapGateway):
    """계정 별칭 → 폴더 묶음을 들고 있는 가짜 게이트웨이.

    failures에 넣은 계정은 접속 단계에서 그 코드로 실패한다.
    connections는 계정마다 접속을 몇 번 열었는지 센다(호출당 1회 규칙 확인용).
    """

    def __init__(
        self,
        mailboxes: dict[str, dict[str, FakeFolder]] | None = None,
        failures: dict[str, str] | None = None,
        move_supported: bool = True,
        copyuid: bool = True,
    ) -> None:
        super().__init__(timeout=1)
        self._move_supported = move_supported
        self._copyuid = copyuid
        self.mailboxes = mailboxes or {}
        self._failures = failures or {}
        self.connections: Counter[str] = Counter()
        self.log: list = []

    @contextmanager
    def open_session(self, account: Account) -> Iterator[FakeSession]:
        self.connections[account.name] += 1
        if account.name in self._failures:
            raise ImapError(self._failures[account.name])
        yield FakeSession(
            self.mailboxes.get(account.name, {}), self.log, self._move_supported, self._copyuid
        )


def mailbox(*raws: bytes, start_uid: int = 1, **kwargs) -> FakeFolder:
    """원문들을 1시간 간격으로 받은 폴더 하나를 만든다."""
    mails = {
        start_uid + i: FakeMail(raw=raw, received=T0 + timedelta(hours=i))
        for i, raw in enumerate(raws)
    }
    return FakeFolder(mails=mails, **kwargs)
