"""메일 id와 검색 커서를 문자열로 만들고 되읽는다.

둘 다 AI에게는 뜻 없는 문자열로 보이게 한다. AI가 내용을 해석해 고쳐 쓰는 일을 줄이기 위해서다.
그렇다고 숨기거나 서명하지는 않는다. id는 AI가 얼마든지 지어낼 수 있다고 보고,
되읽은 계정·폴더를 쓰는 쪽(서비스)에서 매번 접근 정책을 검사한다.
"""

from __future__ import annotations

import base64
import binascii
import json
from dataclasses import dataclass


class DecodeError(ValueError):
    """문자열을 해석할 수 없을 때 던진다. 입력값은 메시지에 넣지 않는다."""


@dataclass(frozen=True)
class MessageRef:
    """메일 한 통의 위치. 같은 메일은 언제나 같은 값이다."""

    account: str
    folder: str
    uidvalidity: int
    uid: int


@dataclass(frozen=True)
class SearchCursor:
    """검색 다음 쪽의 시작점. 이 UID보다 작은(더 오래된) 메일부터 이어 간다."""

    account: str
    folder: str
    uidvalidity: int
    before_uid: int


class _OpaqueCodec:
    """JSON 배열을 base64url로 감싸는 공통 부분. 패딩(=)은 떼어 내 URL·인자에 그대로 쓰게 한다."""

    @staticmethod
    def pack(values: list) -> str:
        raw = json.dumps(values, ensure_ascii=False, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    @staticmethod
    def unpack(text: str, length: int) -> list:
        try:
            padded = text + "=" * (-len(text) % 4)
            values = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
        except (ValueError, binascii.Error, UnicodeError):
            raise DecodeError("해석할 수 없는 값") from None
        if not isinstance(values, list) or len(values) != length:
            raise DecodeError("형식이 맞지 않는 값")
        return values

    @staticmethod
    def check(values: list) -> tuple[str, str, int, int]:
        """[계정, 폴더, 정수, 정수] 모양인지 확인한다. bool은 int의 하위라 따로 막는다."""
        account, folder, first, second = values
        texts_ok = isinstance(account, str) and isinstance(folder, str) and account and folder
        ints = (first, second)
        # UID와 UIDVALIDITY는 IMAP에서 32비트 양의 정수다(RFC 3501). 넘는 값은 위조다.
        ints_ok = all(
            isinstance(v, int) and not isinstance(v, bool) and 0 < v <= _MAX_UINT32 for v in ints
        )
        if not (texts_ok and ints_ok):
            raise DecodeError("형식이 맞지 않는 값")
        return account, folder, first, second


_MAX_UINT32 = 2**32 - 1


class MessageIdCodec:
    """MessageRef ↔ id 문자열."""

    def encode(self, ref: MessageRef) -> str:
        return _OpaqueCodec.pack([ref.account, ref.folder, ref.uidvalidity, ref.uid])

    def decode(self, text: str) -> MessageRef:
        values = _OpaqueCodec.check(_OpaqueCodec.unpack(text, 4))
        return MessageRef(*values)


class CursorCodec:
    """SearchCursor ↔ 커서 문자열. id와 섞이지 않게 맨 앞에 표지("c")를 둔다."""

    _TAG = "c"

    def encode(self, cursor: SearchCursor) -> str:
        values = [self._TAG, cursor.account, cursor.folder, cursor.uidvalidity, cursor.before_uid]
        return _OpaqueCodec.pack(values)

    def decode(self, text: str) -> SearchCursor:
        values = _OpaqueCodec.unpack(text, 5)
        if values[0] != self._TAG:
            raise DecodeError("커서가 아닌 값")
        return SearchCursor(*_OpaqueCodec.check(values[1:]))
