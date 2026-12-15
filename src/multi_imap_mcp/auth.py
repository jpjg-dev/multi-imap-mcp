"""고정 Bearer 토큰 검증.

Starlette의 BaseHTTPMiddleware 대신 순수 ASGI 미들웨어로 만든다.
BaseHTTPMiddleware는 응답을 중간에 모아 두기 때문에 MCP의 스트리밍 응답과 맞지 않는다.
"""

from __future__ import annotations

import hmac

from starlette.types import ASGIApp, Receive, Scope, Send


class BearerAuthMiddleware:
    """Authorization 헤더의 토큰이 맞을 때만 요청을 안쪽 앱으로 넘긴다."""

    # 인증 실패 시 돌려주는 본문. 실패 이유를 구분해 주지 않는다.
    _UNAUTHORIZED_BODY = b'{"error":"unauthorized"}'

    def __init__(self, app: ASGIApp, token: str, public_paths: frozenset[str]) -> None:
        self._app = app
        # 비교할 헤더 값 전체를 미리 만들어 둔다 ("Bearer <토큰>").
        self._expected = f"Bearer {token}".encode()
        # 인증 없이 열어 둘 경로 (헬스체크 등)
        self._public_paths = public_paths

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # http가 아닌 것(서버 시작·종료를 알리는 lifespan 등)은 그대로 통과시킨다.
        if scope["type"] != "http" or scope["path"] in self._public_paths:
            await self._app(scope, receive, send)
            return
        if self._is_authorized(scope):
            await self._app(scope, receive, send)
            return
        await self._reject(send)

    def _is_authorized(self, scope: Scope) -> bool:
        """요청의 Authorization 헤더가 기대한 값과 같은지 본다."""
        given = dict(scope["headers"]).get(b"authorization", b"")
        # 일반 == 비교는 앞에서부터 다른 글자를 만나면 바로 끝나므로,
        # 응답 시간 차이로 토큰을 한 글자씩 추측당할 수 있다. 상수 시간 비교를 쓴다.
        return hmac.compare_digest(given, self._expected)

    async def _reject(self, send: Send) -> None:
        """401 응답을 보낸다."""
        body = self._UNAUTHORIZED_BODY
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"www-authenticate", b"Bearer"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
