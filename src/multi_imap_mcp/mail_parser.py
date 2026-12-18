"""메일 원문(바이트)을 AI가 읽을 수 있는 사실로 바꾼다.

IMAP도 MCP도 모르고, 바이트를 받아 값을 돌려주기만 한다. 그래서 메일 원문을 직접 만들어
네트워크 없이 테스트할 수 있다.

한국 메일은 문자셋 선언이 빠졌거나 틀린 경우가 흔하다(EUC-KR이라 적고 CP949 글자를 쓰는 등).
어떤 경우에도 예외로 죽지 않고, 가장 그럴듯한 해석을 돌려주는 것이 이 모듈의 원칙이다.
"""

from __future__ import annotations

import email
import re
from dataclasses import dataclass, field
from email.header import decode_header
from email.message import Message
from email.utils import getaddresses

from bs4 import BeautifulSoup, Comment

# 선언이 없거나 틀렸을 때 차례로 시도할 문자셋. UTF-8을 먼저 보는 이유는 UTF-8이
# 형식이 엄격해서 우연히 맞을 확률이 낮기 때문이다. CP949는 EUC-KR을 포함한다.
_FALLBACK_CHARSETS = ("utf-8", "cp949")
# EUC-KR로 선언된 메일도 실제로는 CP949 확장 글자(똠, 햏 등)를 쓰는 경우가 많다.
# 상위 집합으로 읽으면 EUC-KR 범위의 글자는 똑같이 읽히고 확장 글자도 살아난다.
_CHARSET_ALIASES = {
    "euc-kr": "cp949",
    "euc_kr": "cp949",
    "ks_c_5601-1987": "cp949",
    "ks_c_5601": "cp949",
    "x-windows-949": "cp949",
    "unicode-1-1-utf-7": "utf-7",
}
# 아무 바이트열이나 오류 없이 읽어 버리는 8비트 문자셋. 이 선언은 UTF-8보다 덜 믿는다.
_LEGACY_8BIT = frozenset({"cp949", "us-ascii", "ascii", "latin-1", "latin1"})
# 본문 정리 규칙에서 줄바꿈으로 바꿀 HTML 블록 요소
_BLOCK_TAGS = (
    "p",
    "div",
    "tr",
    "li",
    "ul",
    "ol",
    "table",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "blockquote",
    "pre",
    "section",
    "article",
    "header",
    "footer",
    "hr",
)
# HTML에서 본문이 아닌 부분
_DROP_TAGS = ("script", "style", "head", "title", "noscript", "template")
# 이미지뿐인 메일로 볼 본문 글자 수(공백 제외) 상한
_IMAGE_ONLY_MAX_CHARS = 30


@dataclass(frozen=True)
class Address:
    """보낸이·받는이 한 명."""

    name: str | None
    address: str


@dataclass(frozen=True)
class HeaderInfo:
    """목록에 필요한 헤더 값들. 모두 사람이 읽는 형태로 풀어 둔 것이다."""

    subject: str
    from_: Address | None
    to: list[Address]
    cc: list[Address]
    reply_to: Address | None
    message_id: str | None
    in_reply_to: str | None


@dataclass(frozen=True)
class AttachmentInfo:
    """첨부 또는 본문 내 이미지 한 개의 정보."""

    part: str  # IMAP 방식의 부분 번호("1", "2.1" …)
    filename: str | None
    content_type: str
    size_bytes: int
    inline: bool


@dataclass(frozen=True)
class PartContent:
    """부분 번호로 찾은 첨부 하나의 내용."""

    content_type: str
    filename: str | None
    charset: str | None  # 글자 첨부(csv·txt)가 선언한 문자셋
    data: bytes  # 전송 인코딩을 푼 바이트


@dataclass(frozen=True)
class ParsedBody:
    """정리한 본문과 첨부 목록."""

    text: str
    source: str  # plain · html · none
    image_only: bool
    attachments: list[AttachmentInfo] = field(default_factory=list)


class TextDecoder:
    """바이트를 글자로 바꾼다. 선언이 틀려도 예외를 내지 않는다."""

    def decode(self, data: bytes, declared: str | None) -> str:
        """선언된 문자셋 → UTF-8 → CP949 순으로 시도하고, 모두 틀리면 깨진 글자를 대체한다."""
        for charset in self._candidates(declared):
            try:
                return data.decode(charset)
            except (LookupError, UnicodeDecodeError):
                continue
        # 여기까지 오면 어떤 해석도 완벽하지 않다. 대체 문자로라도 읽어 서버가 죽지 않게 한다.
        return data.decode("utf-8", errors="replace")

    @staticmethod
    def _candidates(declared: str | None) -> list[str]:
        """시도할 문자셋 순서. 중복은 뺀다.

        선언이 한국어·서유럽 8비트 문자셋이면 UTF-8을 먼저 본다. CP949나 Latin-1은 거의 모든
        바이트열을 오류 없이 "읽어 버려서", UTF-8 본문을 EUC-KR로 잘못 선언한 메일이
        깨진 글자로 나오기 때문이다. 반대로 진짜 EUC-KR 한글은 UTF-8 규칙에 맞지 않아
        UTF-8 시도가 실패하므로 이 순서로도 올바르게 읽힌다.
        """
        names: list[str] = []
        if declared:
            key = declared.strip().strip('"').lower()
            charset = _CHARSET_ALIASES.get(key, key)
            if charset in _LEGACY_8BIT or charset.startswith(("iso-8859-", "windows-125")):
                names.append("utf-8")
            names.append(charset)
        for fallback in _FALLBACK_CHARSETS:
            if fallback not in names:
                names.append(fallback)
        return names


class HeaderDecoder:
    """메일 헤더 값을 사람이 읽는 글자로 푼다(RFC 2047 인코딩, 선언 없는 8비트 모두)."""

    def __init__(self, decoder: TextDecoder) -> None:
        self._decoder = decoder

    def text(self, raw: str | None) -> str:
        """헤더 값 하나를 푼다. 없으면 빈 문자열."""
        if raw is None:
            return ""
        raw = self._repair_8bit(str(raw))
        try:
            pieces = decode_header(raw)
        except Exception:  # 형식이 망가진 인코딩 단어. 원문이라도 보여 주는 편이 낫다
            return self._unfold(raw)
        out: list[str] = []
        for value, charset in pieces:
            if isinstance(value, str):
                out.append(value)
            elif charset is None:
                # 인코딩되지 않은 조각은 decode_header가 raw-unicode-escape로 바이트화한다.
                out.append(value.decode("raw-unicode-escape", errors="replace"))
            else:
                out.append(self._decoder.decode(value, charset))
        return self._unfold("".join(out))

    def addresses(self, raws: list[str]) -> list[Address]:
        """주소 헤더(들)를 Address 목록으로 바꾼다. 이름은 디코딩하고 주소는 그대로 둔다."""
        repaired = [self._repair_8bit(str(r)) for r in raws if r is not None]
        result: list[Address] = []
        for name, address in getaddresses(repaired):
            if not address:
                continue
            decoded = self.text(name) if name else ""
            result.append(Address(name=decoded or None, address=address))
        return result

    def _repair_8bit(self, raw: str) -> str:
        """선언 없이 8비트로 쓴 헤더를 다시 읽는다.

        파서는 이런 바이트를 surrogateescape 글자로 남기므로, 원래 바이트로 돌려 문자셋을 추측한다.
        """
        if not any("\udc80" <= ch <= "\udcff" for ch in raw):
            return raw
        data = raw.encode("utf-8", errors="surrogateescape")
        return self._decoder.decode(data, None)

    @staticmethod
    def _unfold(value: str) -> str:
        """여러 줄로 접힌 헤더를 한 줄로 펴고 앞뒤 공백을 지운다."""
        return re.sub(r"\s*\r?\n\s*", " ", value).strip()


class HtmlToText:
    """HTML 본문을 텍스트로 바꾼다. 계약의 본문 정리 규칙을 따른다.

    외부 이미지를 받아 오지 않는다. <img>는 대체 텍스트로만 남기므로
    추적용 이미지(열람 확인)가 서버를 통해 불리는 일이 없다.
    """

    def convert(self, html: str) -> tuple[str, bool]:
        """(텍스트, 이미지 태그가 있었는지)를 돌려준다."""
        soup = BeautifulSoup(html, "html.parser")
        for tag in soup.find_all(list(_DROP_TAGS)):
            tag.decompose()
        for comment in soup.find_all(string=lambda s: isinstance(s, Comment)):
            comment.extract()
        images = soup.find_all("img")
        for img in images:
            alt = (img.get("alt") or "").strip()
            img.replace_with(f"[{alt}]" if alt else "")
        for link in soup.find_all("a"):
            self._inline_link(link)
        for br in soup.find_all("br"):
            br.replace_with("\n")
        for block in soup.find_all(list(_BLOCK_TAGS)):
            block.insert_before("\n")
            block.insert_after("\n")
        for cell in soup.find_all(["td", "th"]):
            cell.insert_after(" ")
        return soup.get_text(), bool(images)

    @staticmethod
    def _inline_link(link) -> None:
        """링크는 글자와 주소를 함께 남긴다. AI가 어디로 가는 링크인지 볼 수 있어야 한다.

        링크 앞에는 공백을 둔다. 붙어 있는 링크들이 한 덩어리(주소+주소)로 이어지면
        AI가 주소를 잘못 읽는다. 뒤에는 두지 않는다. "여기를"처럼 조사가 떨어지지 않게 하려는
        것이다. 앞의 공백만으로 링크끼리는 갈린다. 겹친 공백은 BodyCleaner가 하나로 줄인다.
        """
        link.insert_before(" ")
        href = (link.get("href") or "").strip()
        text = link.get_text().strip()
        if not href or href.startswith(("#", "javascript:")) or href == text:
            return
        link.append(f" ({href})" if text else href)


class BodyCleaner:
    """본문 텍스트의 공백을 정리한다. 인용(>)과 서명은 판단의 영역이라 건드리지 않는다."""

    def clean(self, text: str) -> str:
        text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
        text = text.replace("​", "").replace("﻿", "")
        lines = [re.sub(r"[ \t\f\v]+", " ", line).strip() for line in text.split("\n")]
        text = "\n".join(lines)
        # 빈 줄이 둘 이상 이어지면 하나로 줄인다.
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()


class MessageParser:
    """메일 원문을 헤더·본문·첨부 정보로 나눈다."""

    def __init__(self) -> None:
        self._decoder = TextDecoder()
        self._headers = HeaderDecoder(self._decoder)
        self._html = HtmlToText()
        self._cleaner = BodyCleaner()

    # --- 헤더 ---

    def parse_header(self, raw: bytes) -> HeaderInfo:
        """헤더(또는 메일 전체) 바이트에서 목록용 헤더 값을 꺼낸다."""
        msg = email.message_from_bytes(raw)
        h = self._headers
        senders = h.addresses(self._raw_all(msg, "From"))
        reply_to = h.addresses(self._raw_all(msg, "Reply-To"))
        return HeaderInfo(
            subject=h.text(self._raw_one(msg, "Subject")),
            from_=senders[0] if senders else None,
            to=h.addresses(self._raw_all(msg, "To")),
            cc=h.addresses(self._raw_all(msg, "Cc")),
            reply_to=reply_to[0] if reply_to else None,
            message_id=self._msg_id(self._raw_one(msg, "Message-ID")),
            in_reply_to=self._msg_id(self._raw_one(msg, "In-Reply-To")),
        )

    @staticmethod
    def _raw_all(msg: Message, name: str) -> list[str]:
        """헤더 원문 값들. msg.get()은 8비트 헤더를 대체 문자(�)로 바꿔 버리므로 원문을 쓴다."""
        wanted = name.lower()
        return [str(value) for key, value in msg.raw_items() if key.lower() == wanted]

    @classmethod
    def _raw_one(cls, msg: Message, name: str) -> str | None:
        values = cls._raw_all(msg, name)
        return values[0] if values else None

    def _msg_id(self, raw: str | None) -> str | None:
        value = self._headers.text(raw)
        return value or None

    # --- 본문 ---

    def parse_body(self, raw: bytes) -> ParsedBody:
        """본문을 정리하고 첨부 목록을 만든다.

        일반 텍스트 부분이 있으면 그것을, 없으면 HTML을 텍스트로 바꿔 쓴다.
        본문으로 쓰이지 않는 부분(이미지, 파일 등)은 모두 첨부 목록에 올린다.
        """
        msg = email.message_from_bytes(raw)
        plain: list[str] = []
        html: list[str] = []
        attachments: list[AttachmentInfo] = []
        for number, part in self._leaves(msg):
            kind = self._classify(part)
            if kind == "plain":
                plain.append(self._payload_text(part))
            elif kind == "html":
                html.append(self._payload_text(part))
            else:
                attachments.append(self._attachment(number, part))

        has_image_part = any(a.content_type.startswith("image/") for a in attachments)
        if plain:
            text, source, has_img_tag = "\n\n".join(plain), "plain", False
        elif html:
            converted = [self._html.convert(h) for h in html]
            text = "\n\n".join(t for t, _ in converted)
            source = "html"
            has_img_tag = any(found for _, found in converted)
        else:
            text, source, has_img_tag = "", "none", False

        text = self._cleaner.clean(text)
        visible = len(re.sub(r"\s+", "", re.sub(r"\[[^\]]*\]", "", text)))
        image_only = (has_image_part or has_img_tag) and visible <= _IMAGE_ONLY_MAX_CHARS
        return ParsedBody(text=text, source=source, image_only=image_only, attachments=attachments)

    def find_part(self, raw: bytes, number: str) -> PartContent | None:
        """부분 번호로 첨부 하나를 찾아 형식·이름·문자셋과 디코딩한 바이트를 돌려준다."""
        msg = email.message_from_bytes(raw)
        for candidate, part in self._leaves(msg):
            if candidate == number:
                return PartContent(
                    content_type=part.get_content_type(),
                    filename=self._filename(part),
                    charset=part.get_content_charset(),
                    data=self._payload_bytes(part),
                )
        return None

    def _leaves(self, msg: Message, prefix: str = "") -> list[tuple[str, Message]]:
        """MIME 트리의 말단 부분을 IMAP 부분 번호와 함께 펼친다.

        IMAP 번호 규칙(RFC 3501 6.4.5)을 따른다. 멀티파트가 아닌 메일의 유일한 부분은 "1"이다.
        첨부된 메일(message/rfc822)은 안으로 들어가지 않고 첨부 하나로 본다.
        """
        if not msg.is_multipart() or msg.get_content_maintype() != "multipart":
            return [(prefix or "1", msg)]
        result: list[tuple[str, Message]] = []
        for index, child in enumerate(msg.get_payload(), start=1):
            number = f"{prefix}.{index}" if prefix else str(index)
            if child.get_content_maintype() == "multipart":
                result.extend(self._leaves(child, number))
            else:
                result.append((number, child))
        return result

    def _classify(self, part: Message) -> str:
        """본문으로 쓸 부분인지(plain/html), 첨부인지 가른다."""
        disposition = (part.get_content_disposition() or "").lower()
        if disposition == "attachment" or part.get_filename():
            return "attachment"
        content_type = part.get_content_type()
        if content_type == "text/plain":
            return "plain"
        if content_type == "text/html":
            return "html"
        return "attachment"

    def _filename(self, part: Message) -> str | None:
        filename = part.get_filename()
        if not filename:
            return None
        # 8비트 이름은 Header 객체로 올 수 있다
        return self._headers.text(str(filename)) or None

    def _attachment(self, number: str, part: Message) -> AttachmentInfo:
        disposition = (part.get_content_disposition() or "").lower()
        return AttachmentInfo(
            part=number,
            filename=self._filename(part),
            content_type=part.get_content_type(),
            size_bytes=len(self._payload_bytes(part)),
            # inline 표시가 있거나, 표시가 없어도 Content-ID로 본문이 가리키면 삽입 이미지다.
            inline=disposition == "inline"
            or (disposition != "attachment" and part.get("Content-ID") is not None),
        )

    @staticmethod
    def _payload_bytes(part: Message) -> bytes:
        """전송 인코딩(base64 등)을 푼 내용. 첨부된 메일은 원문 그대로."""
        if part.get_content_maintype() == "message":
            return part.as_bytes()
        payload = part.get_payload(decode=True)
        return payload if isinstance(payload, bytes) else b""

    def _payload_text(self, part: Message) -> str:
        return self._decoder.decode(self._payload_bytes(part), part.get_content_charset())
