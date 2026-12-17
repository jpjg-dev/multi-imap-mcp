"""접근 정책과 그 설정 테스트."""

import pytest

from multi_imap_mcp.config import AccountRegistry, ConfigError
from multi_imap_mcp.policy import AccessPolicy, FolderPolicy

ENV = {
    "IMAP_1_NAME": "kakao",
    "IMAP_1_HOST": "imap.kakao.com",
    "IMAP_1_USER": "me@kakao.com",
    "IMAP_1_PASS": "app-pass-1",
}


def policy(env_extra=None, global_allow=None) -> AccessPolicy:
    return AccessPolicy.from_registry(
        AccountRegistry.from_env(ENV | (env_extra or {})), global_allow
    )


def test_default_is_read_and_inbox_only():
    p = policy()
    assert p.read_enabled and p.can_read("kakao")
    assert p.allows_folder("kakao", "INBOX") and p.allows_folder("kakao", "inbox")
    assert not p.allows_folder("kakao", "보낸편지함")
    assert not p.allows_folder("없는계정", "INBOX")


def test_folder_list_is_exact_and_subfolders_need_own_entry():
    p = policy({"IMAP_1_FOLDERS": "INBOX, 프로젝트"})
    assert p.allows_folder("kakao", "프로젝트")
    assert not p.allows_folder("kakao", "프로젝트/A사")
    assert not p.allows_folder("kakao", "프로")


def test_star_opens_everything():
    assert policy({"IMAP_1_FOLDERS": "*"}).allows_folder("kakao", "아무폴더/하위")


@pytest.mark.parametrize("value", ["flag", "read,flag", "FLAG"])
def test_reserved_features_stop_startup(value):
    with pytest.raises(ConfigError, match="아직 지원하지 않습니다"):
        policy(global_allow=value)
    with pytest.raises(ConfigError, match="아직 지원하지 않습니다"):
        policy({"IMAP_1_ALLOW": value})


@pytest.mark.parametrize("value", ["send", "read,delete", "rea d"])
def test_unknown_features_stop_startup(value):
    with pytest.raises(ConfigError, match="알 수 없는 값"):
        policy(global_allow=value)


def test_move_and_trash_are_separate_features():
    p = policy({"IMAP_1_ALLOW": "read, MOVE"})
    assert p.can("kakao", "move") and not p.can("kakao", "trash")
    assert p.enabled("move") and not p.enabled("trash")
    p = policy(global_allow="read,trash")
    assert p.can("kakao", "trash") and not p.can("kakao", "move")


def test_default_has_no_write_features():
    p = policy()
    assert not p.enabled("move") and not p.enabled("trash")


def test_listed_ignores_features_but_allows_folder_needs_read():
    p = policy({"IMAP_1_ALLOW": "move", "IMAP_1_FOLDERS": "INBOX,보관"})
    assert p.listed("kakao", "보관") and not p.listed("kakao", "휴지통")
    assert not p.allows_folder("kakao", "보관")  # read가 꺼져 있다
    assert not p.listed("없는계정", "INBOX")


def test_explicit_read_is_accepted():
    assert policy(global_allow="read").can_read("kakao")
    assert policy({"IMAP_1_ALLOW": " READ "}).can_read("kakao")


def test_inbox_canonical_name():
    assert FolderPolicy.canonical("Inbox") == "INBOX"
    assert FolderPolicy.canonical("보낸편지함") == "보낸편지함"


@pytest.mark.parametrize("value", ["flag", "unknown"])
def test_server_startup_stops_on_bad_mcp_allow(monkeypatch, tmp_path, value):
    # 실제 실행 경로(McpApplication.from_env)에서 정책 오류가 시작을 막는지 본다.
    from multi_imap_mcp.server import McpApplication

    monkeypatch.chdir(tmp_path)  # 작업 폴더의 .env를 읽지 않게
    for key, val in ENV.items():
        monkeypatch.setenv(key, val)
    monkeypatch.setenv("MCP_API_KEY", "k" * 32)
    monkeypatch.setenv("MCP_ALLOW", value)
    with pytest.raises(ConfigError):
        McpApplication.from_env()
