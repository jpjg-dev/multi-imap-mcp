"""도구가 AI에게 돌려주는 응답 모델.

여기 정의한 모양이 그대로 MCP 도구의 출력 스키마가 된다.
계정 정보(메일 주소, 비밀번호)는 어떤 모델에도 넣지 않는다.
"""

from __future__ import annotations

from pydantic import BaseModel


class AccountStatus(BaseModel):
    """계정 하나의 접속 상태."""

    name: str  # 계정 별칭
    ok: bool  # 로그인까지 성공했는지
    error: str | None = None  # 실패했을 때의 원인 코드 (ImapError의 코드)


class AccountList(BaseModel):
    """list_accounts 도구의 응답."""

    accounts: list[AccountStatus]
