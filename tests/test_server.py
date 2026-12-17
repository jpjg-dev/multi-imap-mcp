"""서버 전체를 HTTP 요청으로 검증하는 테스트.

실제 메일 서버에는 접속하지 않는다. ImapGateway 자리에 가짜 객체를 넣는다.
"""

import os
import socket
import ssl

import pytest
from imapclient.exceptions import IMAPClientError, LoginError
from pydantic import SecretStr, ValidationError
from starlette.testclient import TestClient

from multi_imap_mcp.config import Account, AccountRegistry, ConfigError, ServerSettings
from multi_imap_mcp.imap_client import ImapError, ImapGateway
from multi_imap_mcp.server import McpApplication
from multi_imap_mcp.service import AccountService

TOKEN = "t" * 32

# 1번과 3번만 있는 환경변수. 번호가 비어 있어도 읽히는지 보려고 일부러 2번을 뺐다.
ENV = {
    "IMAP_1_NAME": "kakao",
    "IMAP_1_HOST": "imap.kakao.com",
    "IMAP_1_USER": "me@kakao.com",
    "IMAP_1_PASS": "app-pass-1",
    "IMAP_3_HOST": "imap.naver.com",
    "IMAP_3_USER": "me@naver.com",
    "IMAP_3_PASS": "app-pass-3",
}

# MCP 클라이언트가 보내는 요청 본문
INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}
CALL_LIST_ACCOUNTS = {
    "jsonrpc": "2.0",
    "id": 2,
    "method": "tools/call",
    "params": {"name": "list_accounts", "arguments": {}},
}
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}
AUTH = {"Authorization": f"Bearer {TOKEN}"}


class FakeGateway(ImapGateway):
    """네트워크 없이 동작하는 게이트웨이. 지정한 계정만 지정한 코드로 실패한다."""

    def __init__(self, failures: dict[str, str] | None = None) -> None:
        super().__init__(timeout=1)
        self._failures = failures or {}

    def check_login(self, account: Account) -> None:
        if account.name in self._failures:
            raise ImapError(self._failures[account.name])


def make_client(gateway: ImapGateway) -> TestClient:
    """가짜 게이트웨이를 끼운 서버에 붙는 테스트 클라이언트를 만든다."""
    settings = ServerSettings(_env_file=None, mcp_api_key=SecretStr(TOKEN))
    service = AccountService(AccountRegistry.from_env(ENV), gateway)
    return TestClient(McpApplication(settings, service).asgi_app())


@pytest.fixture
def client():
    # with 문으로 열어야 서버의 시작·종료 처리가 실행된다.
    with make_client(FakeGateway()) as c:
        yield c


# --- 설정 ---


def test_accounts_load_in_number_order_with_gaps():
    registry = AccountRegistry.from_env(ENV)
    assert [a.name for a in registry] == ["kakao", "account_3"]
    assert registry.get("kakao").port == 993
    assert registry.get("없는계정") is None


def test_password_is_not_in_repr():
    assert "app-pass-1" not in repr(AccountRegistry.from_env(ENV).get("kakao"))


def test_url_as_host_is_rejected_without_leaking_values():
    with pytest.raises(ConfigError) as exc:
        AccountRegistry.from_env(ENV | {"IMAP_1_HOST": "https://kakao.com"})
    assert "app-pass-1" not in str(exc.value)


def test_missing_password_is_rejected():
    env = {k: v for k, v in ENV.items() if k != "IMAP_1_PASS"}
    with pytest.raises(ConfigError, match="IMAP_1_PASS"):
        AccountRegistry.from_env(env)


def test_non_numeric_port_is_rejected():
    with pytest.raises(ConfigError, match="IMAP_1_PORT"):
        AccountRegistry.from_env(ENV | {"IMAP_1_PORT": "abc"})


def test_duplicate_account_name_is_rejected():
    with pytest.raises(ConfigError, match="중복"):
        AccountRegistry.from_env(ENV | {"IMAP_3_NAME": "kakao"})


def test_short_api_key_is_rejected():
    with pytest.raises(ValidationError):
        ServerSettings(_env_file=None, mcp_api_key=SecretStr("short"))


@pytest.mark.parametrize(
    "key",
    [
        "change-me",  # 지금 .env.example의 예시 값
        "change-me-to-a-long-random-string",  # 예전 예시 값(24자를 넘는다)
        "CHANGE-ME-please-use-a-random-value-here",
    ],
)
def test_placeholder_api_key_is_rejected(key):
    with pytest.raises(ValidationError, match="예시 값") as info:
        ServerSettings(_env_file=None, mcp_api_key=SecretStr(key))
    assert key not in str(info.value)  # 오류 메시지에 입력값을 싣지 않는다


def test_env_example_api_key_does_not_start_the_server():
    from pathlib import Path

    from dotenv import dotenv_values

    example = Path(__file__).resolve().parents[1] / ".env.example"
    key = dotenv_values(example, encoding="utf-8")["MCP_API_KEY"]
    with pytest.raises(ValidationError):
        ServerSettings(_env_file=None, mcp_api_key=SecretStr(key))


# --- 인증 ---


def test_health_is_public(client):
    assert client.get("/health").json() == {"status": "ok"}


@pytest.mark.parametrize("auth", [None, "Bearer wrong", TOKEN, f"bearer {TOKEN}x"])
def test_mcp_rejects_bad_token(client, auth):
    headers = MCP_HEADERS | ({"Authorization": auth} if auth else {})
    res = client.post("/mcp", json=INIT, headers=headers)
    assert res.status_code == 401
    assert res.headers["www-authenticate"] == "Bearer"


def test_mcp_initialize_with_token(client):
    res = client.post("/mcp", json=INIT, headers=MCP_HEADERS | AUTH)
    assert res.status_code == 200
    info = res.json()["result"]["serverInfo"]
    assert info["name"] == "multi-imap-mcp" and info["title"] == "Multi IMAP Mail"
    assert info["version"]


# --- 도구 ---


def test_list_accounts_reports_partial_failure():
    with make_client(FakeGateway({"account_3": ImapError.AUTH_FAILED})) as client:
        res = client.post("/mcp", json=CALL_LIST_ACCOUNTS, headers=MCP_HEADERS | AUTH)
    assert res.status_code == 200
    assert res.json()["result"]["structuredContent"] == {
        "accounts": [
            {"name": "kakao", "ok": True, "error": None},
            {"name": "account_3", "ok": False, "error": "auth_failed"},
        ]
    }
    # 응답 어디에도 비밀번호나 메일 주소가 섞여 나오면 안 된다.
    assert "app-pass" not in res.text and "me@" not in res.text


# --- IMAP 오류 분류 ---


@pytest.mark.parametrize(
    ("raised", "code"),
    [
        (LoginError("서버 응답 원문"), ImapError.AUTH_FAILED),
        (ssl.SSLError("인증서 오류"), ImapError.TLS_FAILED),
        (TimeoutError(), ImapError.TIMEOUT),
        (socket.gaierror("주소를 찾을 수 없음"), ImapError.CONNECTION_FAILED),
        (IMAPClientError("프로토콜 오류"), ImapError.CONNECTION_FAILED),
    ],
)
def test_gateway_translates_errors_without_leaking_details(monkeypatch, raised, code):
    def boom(self, account):
        raise raised

    monkeypatch.setattr(ImapGateway, "_connect", boom)
    account = AccountRegistry.from_env(ENV).get("kakao")
    with pytest.raises(ImapError) as exc:
        ImapGateway(timeout=1).check_login(account)
    assert exc.value.code == code
    # 원래 예외의 메시지가 따라오지 않아야 한다.
    assert str(exc.value) == code and exc.value.__cause__ is None


def test_gateway_does_not_hide_unknown_errors(monkeypatch):
    def boom(self, account):
        raise RuntimeError("버그")

    monkeypatch.setattr(ImapGateway, "_connect", boom)
    with pytest.raises(RuntimeError):
        ImapGateway(timeout=1).check_login(AccountRegistry.from_env(ENV).get("kakao"))


def test_accounts_are_read_from_env_file_and_real_env_wins(monkeypatch, tmp_path):
    # 로컬에서 .env만 두고 띄워도 계정이 잡혀야 한다(이슈 #2).
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        "IMAP_1_NAME=kakao\n"
        "IMAP_1_HOST=imap.kakao.com\n"
        "IMAP_1_USER=file@kakao.com\n"
        "IMAP_1_PASS=file-pass\n"
        "IMAP_1_FOLDERS=INBOX,공고메일\n",
        encoding="utf-8",
    )
    for key in list(os.environ):
        if key.startswith("IMAP_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("IMAP_1_USER", "real@kakao.com")  # 실제 환경변수가 우선
    account = AccountRegistry.from_env().get("kakao")
    assert account is not None
    assert account.user == "real@kakao.com"
    assert account.password.get_secret_value() == "file-pass"
    assert account.folders == "INBOX,공고메일"


def test_missing_env_file_is_fine(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for key in list(os.environ):
        if key.startswith("IMAP_"):
            monkeypatch.delenv(key)
    assert len(AccountRegistry.from_env()) == 0


def test_log_level_accepts_lowercase_and_rejects_unknown():
    from pydantic import SecretStr, ValidationError

    from multi_imap_mcp.config import ServerSettings

    key = SecretStr("k" * 32)
    assert (
        ServerSettings(_env_file=None, mcp_api_key=key, mcp_log_level="warning").mcp_log_level
        == "WARNING"
    )
    assert ServerSettings(_env_file=None, mcp_api_key=key).mcp_log_level == "INFO"
    with pytest.raises(ValidationError):
        ServerSettings(_env_file=None, mcp_api_key=key, mcp_log_level="loud")


@pytest.mark.parametrize(
    ("level", "tool_shown", "session_shown"),
    [
        ("INFO", True, False),
        ("WARNING", False, False),
    ],
)
def test_configure_logging_hides_session_noise(level, tool_shown, session_shown):
    import logging

    from multi_imap_mcp.__main__ import configure_logging

    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    noisy = logging.getLogger("mcp.server.streamable_http")
    duplicate = logging.getLogger("mcp.server.mcpserver.server")
    saved_noisy, saved_duplicate = noisy.level, duplicate.level
    try:
        configure_logging(level)
        assert logging.getLogger("multi_imap_mcp.tools").isEnabledFor(logging.INFO) is tool_shown
        assert noisy.isEnabledFor(logging.INFO) is session_shown
        assert noisy.isEnabledFor(logging.WARNING)
        assert duplicate.isEnabledFor(logging.INFO) is session_shown
    finally:
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)
        noisy.setLevel(saved_noisy)
        duplicate.setLevel(saved_duplicate)
