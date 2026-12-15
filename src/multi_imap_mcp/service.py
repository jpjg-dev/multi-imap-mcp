"""메일 계정에 대한 업무 로직.

MCP(전송 방식)도 IMAPClient(라이브러리)도 모른다. 레지스트리와 게이트웨이를 받아
"무엇을 할지"만 정한다. 그래서 가짜 게이트웨이를 넣어 네트워크 없이 테스트할 수 있다.
"""

from __future__ import annotations

import anyio

from .config import Account, AccountRegistry
from .imap_client import ImapError, ImapGateway
from .models import AccountList, AccountStatus


class AccountService:
    """등록된 계정들을 다루는 서비스."""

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
