"""실행 진입점. `multi-imap-mcp` 명령과 `python -m multi_imap_mcp`가 여기로 온다."""

from __future__ import annotations

import sys

import uvicorn
from pydantic import ValidationError

from .config import ConfigError
from .server import McpApplication


def main() -> None:
    """설정을 읽어 서버를 띄운다. 설정이 잘못됐으면 이유를 알리고 종료 코드 2로 끝낸다."""
    try:
        application = McpApplication.from_env()
    except ValidationError as exc:
        # pydantic 오류를 그대로 찍으면 입력값(토큰 등)이 함께 나온다.
        # 어떤 변수가 왜 틀렸는지만 골라 알린다.
        for err in exc.errors():
            name = str(err["loc"][0]).upper() if err["loc"] else "설정"
            print(f"설정 오류: {name}: {err['msg']}", file=sys.stderr)
        raise SystemExit(2) from None
    except ConfigError as exc:
        print(f"설정 오류: {exc}", file=sys.stderr)
        raise SystemExit(2) from None

    uvicorn.run(
        application.asgi_app(),
        host="0.0.0.0",  # 컨테이너 밖에서 접근할 수 있도록 모든 인터페이스에서 받는다
        port=application.settings.port,
        access_log=False,  # 요청 로그를 남기지 않는다
    )


if __name__ == "__main__":
    main()
