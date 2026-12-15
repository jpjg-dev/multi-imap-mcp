"""IMAP 서버와의 통신.

IMAPClient 라이브러리를 쓰는 곳은 이 모듈뿐이다. 다른 모듈은 ImapGateway만 알면 되므로,
나중에 라이브러리를 바꾸더라도 이 파일만 고치면 된다.
"""

from __future__ import annotations

import ssl

from imapclient import IMAPClient
from imapclient.exceptions import IMAPClientError, LoginError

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

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class ImapGateway:
    """IMAP 서버로 나가는 관문.

    호출 한 번마다 접속을 새로 열고 닫는다. 서버가 상태를 들고 있지 않게 하기 위해서다.
    모든 메서드는 동기(블로킹) 방식이므로 호출하는 쪽에서 스레드로 돌려야 한다.
    """

    def __init__(self, timeout: float) -> None:
        self._timeout = timeout  # 접속과 각 명령의 대기 한도(초)

    def check_login(self, account: Account) -> None:
        """접속해서 로그인만 해 보고 끊는다. 실패하면 ImapError를 던진다."""
        with self._translate_errors():
            with self._connect(account) as client:
                client.login(account.user, account.password.get_secret_value())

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
