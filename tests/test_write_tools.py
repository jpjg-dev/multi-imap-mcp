"""쓰기 도구(move_messages, trash_messages)를 MCP 요청으로 끝까지 검증하는 테스트."""

import pytest

from fakes import FakeGateway, FakeSession, mailbox, plain_mail
from multi_imap_mcp.ids import MessageIdCodec, MessageRef
from multi_imap_mcp.imap_client import ImapError
from test_mail_tools import ENV, SECRETS, Harness, default_mailboxes


def mailboxes_with_trash():
    boxes = default_mailboxes()
    boxes["kakao"]["휴지통"] = mailbox(start_uid=1, uidvalidity=300)
    boxes["kakao"]["보관"] = mailbox(start_uid=1, uidvalidity=400)
    boxes["naver"]["Trash"] = mailbox(role="trash", uidvalidity=500)
    return boxes


WRITE_ENV = ENV | {"IMAP_1_FOLDERS": "INBOX,업무,보관"}


def make(allow="read,move,trash", env=None, **gateway_kwargs) -> Harness:
    return Harness(FakeGateway(mailboxes_with_trash(), **gateway_kwargs), env or WRITE_ENV, allow)


@pytest.fixture
def w():
    harness = make()
    with harness.client:
        yield harness
    for text in harness.texts:
        for secret in SECRETS:
            assert secret not in text


def ids_by_subject(h: Harness, account="kakao", folder="INBOX") -> dict[str, str]:
    data = h.ok("search_messages", account=account, folder=folder)
    return {m["subject"]: m["id"] for m in data["results"][0]["messages"]}


# --- 도구 등록 ---


def tool_map(h: Harness) -> dict[str, dict]:
    return {t["name"]: t for t in h.rpc("tools/list", {})["tools"]}


def test_write_tools_are_hidden_by_default():
    h = Harness(FakeGateway(mailboxes_with_trash()), WRITE_ENV)
    with h.client:
        tools = tool_map(h)
    assert "move_messages" not in tools and "trash_messages" not in tools


@pytest.mark.parametrize(
    ("allow", "expected"),
    [("read,move", {"move_messages"}), ("read,trash", {"trash_messages"})],
)
def test_each_feature_registers_only_its_tool(allow, expected):
    h = make(allow)
    with h.client:
        names = set(tool_map(h))
    assert names & {"move_messages", "trash_messages"} == expected


def test_write_tool_annotations_and_guard(w):
    tools = tool_map(w)
    move, trash = tools["move_messages"], tools["trash_messages"]
    assert move["annotations"]["readOnlyHint"] is False
    assert move["annotations"]["destructiveHint"] is False
    assert trash["annotations"]["readOnlyHint"] is False
    assert trash["annotations"]["destructiveHint"] is True
    for tool in (move, trash):
        assert "직접 요청했을 때만" in tool["description"]
    # 읽기 도구의 표시는 그대로다.
    assert tools["get_messages"]["annotations"]["readOnlyHint"] is True


def test_instructions_mention_write_rules_only_when_enabled():
    for allow, expected in (("read", False), ("read,trash", True)):
        h = make(allow)
        with h.client:
            info = h.rpc(
                "initialize",
                {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "t", "version": "0"},
                },
            )
        assert ("옮기거나 휴지통으로" in info["instructions"]) is expected


# --- move_messages ---


def test_move_between_allowed_folders_returns_usable_new_id(w):
    ids = ids_by_subject(w)
    data = w.ok("move_messages", ids=[ids["광고"]], folder="보관")
    assert data["errors"] == []
    (moved,) = data["moved"]
    assert moved["id"] == ids["광고"] and moved["folder"] == "보관"
    # 새 id로 바로 읽을 수 있다(보관 폴더는 허용 목록에 있다).
    message = w.ok("get_messages", ids=[moved["new_id"]])["messages"][0]
    assert message["subject"] == "광고" and message["folder"] == "보관"
    # 원래 폴더에서는 사라졌다.
    assert "광고" not in ids_by_subject(w)
    assert w.ok("get_messages", ids=[ids["광고"]])["errors"][0]["error"] == "not_found"
    # 출발 폴더만 쓰기로 열었다.
    writable = [e for e in w.gateway.log if e[0] == "select" and e[2]]
    assert writable == [("select", "INBOX", True)]


def test_move_to_unlisted_folder_is_rejected(w):
    ids = ids_by_subject(w)
    data = w.ok("move_messages", ids=[ids["광고"]], folder="비밀")
    assert data == {"moved": [], "errors": [{"id": ids["광고"], "error": "folder_not_allowed"}]}
    assert not any(e[0] == "move" for e in w.gateway.log)


def test_move_from_unlisted_folder_is_rejected(w):
    forged = MessageIdCodec().encode(MessageRef("kakao", "비밀", 9, 20))
    data = w.ok("move_messages", ids=[forged], folder="보관")
    assert data["errors"] == [{"id": forged, "error": "folder_not_allowed"}]
    assert not any(e[:2] == ("select", "비밀") for e in w.gateway.log)


def test_move_into_trash_needs_trash_feature():
    # 휴지통이 허용 목록에 있어도, trash가 꺼져 있으면 이동으로 지울 수 없다.
    env = WRITE_ENV | {"IMAP_1_FOLDERS": "INBOX,휴지통"}
    h = make("read,move", env)
    with h.client:
        ids = ids_by_subject(h)
        data = h.ok("move_messages", ids=[ids["광고"]], folder="휴지통")
    assert data["errors"][0]["error"] == "folder_not_allowed"


def test_move_needs_feature_on_that_account():
    # naver에는 read만, kakao에는 move까지
    env = WRITE_ENV | {"IMAP_1_ALLOW": "read,move"}
    h = make("read", env)
    with h.client:
        naver_id = ids_by_subject(h, account="naver")["네이버 메일"]
        data = h.ok("move_messages", ids=[naver_id], folder="INBOX")
    assert data["errors"] == [{"id": naver_id, "error": "feature_disabled"}]


def test_move_partial_results(w):
    ids = ids_by_subject(w)
    stale = MessageIdCodec().encode(MessageRef("kakao", "INBOX", 1, 1))
    gone = MessageIdCodec().encode(MessageRef("kakao", "INBOX", 100, 999))
    work = ids_by_subject(w, folder="업무")["업무 메일"]
    data = w.ok("move_messages", ids=[ids["광고"], stale, gone, work, "엉터리"], folder="업무")
    errors = {e["id"]: e["error"] for e in data["errors"]}
    assert [m["id"] for m in data["moved"]] == [ids["광고"]]
    assert errors == {
        stale: "stale_id",
        gone: "not_found",
        work: "already_in_folder",
        "엉터리": "invalid_argument",
    }


def test_move_argument_validation(w):
    ids = list(ids_by_subject(w).values())
    assert "invalid_argument" in w.error("move_messages", ids=[], folder="보관")
    assert "invalid_argument" in w.error("move_messages", ids=["x"] * 11, folder="보관")
    assert "invalid_argument" in w.error("move_messages", ids=ids[:1], folder="  ")


def test_move_without_copyuid_returns_null_new_id():
    h = make(copyuid=False)
    with h.client:
        ids = ids_by_subject(h)
        data = h.ok("move_messages", ids=[ids["광고"]], folder="보관")
    assert data["moved"] == [{"id": ids["광고"], "folder": "보관", "new_id": None}]


def test_move_unsupported_server():
    h = make(move_supported=False)
    with h.client:
        ids = ids_by_subject(h)
        data = h.ok("move_messages", ids=[ids["광고"]], folder="보관")
        assert "광고" in ids_by_subject(h)
    assert data["errors"] == [{"id": ids["광고"], "error": "move_unsupported"}]


def test_move_opens_one_connection_per_account(w):
    ids = ids_by_subject(w)
    w.gateway.connections.clear()
    w.ok("move_messages", ids=[ids["광고"], ids["견적 요청"]], folder="보관")
    assert w.gateway.connections == {"kakao": 1}
    moves = [e for e in w.gateway.log if e[0] == "move"]
    assert len(moves) == 1 and len(moves[0][1]) == 2


# --- trash_messages ---


def test_trash_finds_trash_by_name_even_if_not_listed(w):
    ids = ids_by_subject(w)
    data = w.ok("trash_messages", ids=[ids["광고"]])
    assert data["errors"] == [] and data["moved"][0]["folder"] == "휴지통"
    assert "광고" not in ids_by_subject(w)
    # 휴지통은 허용 목록에 없으므로 읽을 수는 없다.
    new_id = data["moved"][0]["new_id"]
    assert w.ok("get_messages", ids=[new_id])["errors"][0]["error"] == "folder_not_allowed"
    assert "folder_not_allowed" in w.error("search_messages", account="kakao", folder="휴지통")


def test_trash_finds_trash_by_role(w):
    naver_id = ids_by_subject(w, account="naver")["네이버 메일"]
    data = w.ok("trash_messages", ids=[naver_id])
    assert data["moved"][0]["folder"] == "Trash"


def test_trash_folder_from_setting():
    boxes = mailboxes_with_trash()
    boxes["kakao"]["지운 메일"] = mailbox(uidvalidity=600)
    h = Harness(FakeGateway(boxes), WRITE_ENV | {"IMAP_1_TRASH": "지운 메일"}, "read,trash")
    with h.client:
        ids = ids_by_subject(h)
        data = h.ok("trash_messages", ids=[ids["광고"]])
    assert data["moved"][0]["folder"] == "지운 메일"


def test_trash_not_found():
    boxes = default_mailboxes()  # 휴지통이 없는 메일함
    h = Harness(FakeGateway(boxes), WRITE_ENV, "read,trash")
    with h.client:
        ids = ids_by_subject(h)
        data = h.ok("trash_messages", ids=[ids["광고"]])
    assert data["errors"] == [{"id": ids["광고"], "error": "trash_not_found"}]


def test_trash_disabled_account():
    h = make("read,move")
    with h.client:
        assert "trash_messages" not in tool_map(h)


def test_trash_message_already_in_trash():
    env = WRITE_ENV | {"IMAP_1_FOLDERS": "INBOX,휴지통"}
    boxes = mailboxes_with_trash()
    boxes["kakao"]["휴지통"] = mailbox(plain_mail(subject="지운 것"), uidvalidity=300)
    h = Harness(FakeGateway(boxes), env, "read,trash")
    with h.client:
        trashed = ids_by_subject(h, folder="휴지통")["지운 것"]
        data = h.ok("trash_messages", ids=[trashed])
    assert data["errors"] == [{"id": trashed, "error": "already_in_folder"}]


# --- 휴지통 차단의 빈틈(리뷰에서 나온 경우) ---


def test_move_into_role_trash_with_different_case_is_blocked():
    # 모든 폴더를 열고 trash는 끈 계정. 대소문자만 바꾼 이름으로 휴지통에 보내려 한다.
    env = ENV | {"IMAP_2_FOLDERS": "*"}
    h = make("read,move", env)
    with h.client:
        naver_id = ids_by_subject(h, account="naver")["네이버 메일"]
        for name in ("trash", "TRASH", "Trash"):
            data = h.ok("move_messages", ids=[naver_id], folder=name)
            assert data["errors"] == [{"id": naver_id, "error": "folder_not_allowed"}], name
    assert not any(e[0] == "move" for e in h.gateway.log)


@pytest.mark.parametrize("trash_name", ["INBOX.Trash", "Deleted Items", "deleted messages"])
def test_move_into_trash_like_names_is_blocked_without_trash(trash_name):
    boxes = mailboxes_with_trash()
    boxes["kakao"][trash_name] = mailbox(uidvalidity=700)
    h = Harness(FakeGateway(boxes), WRITE_ENV | {"IMAP_1_FOLDERS": "*"}, "read,move")
    with h.client:
        ids = ids_by_subject(h)
        data = h.ok("move_messages", ids=[ids["광고"]], folder=trash_name)
    assert data["errors"][0]["error"] == "folder_not_allowed"


def test_configured_trash_is_blocked_for_move_too():
    boxes = mailboxes_with_trash()
    boxes["kakao"]["지운 메일"] = mailbox(uidvalidity=600)
    env = WRITE_ENV | {"IMAP_1_FOLDERS": "*", "IMAP_1_TRASH": "지운 메일"}
    h = Harness(FakeGateway(boxes), env, "read,move")
    with h.client:
        ids = ids_by_subject(h)
        for name in ("지운 메일", "휴지통"):  # 설정한 휴지통과 이름으로 아는 휴지통 모두
            data = h.ok("move_messages", ids=[ids["광고"]], folder=name)
            assert data["errors"][0]["error"] == "folder_not_allowed", name


def test_move_to_folder_missing_on_server(w):
    ids = ids_by_subject(w)
    env_folder = "없는폴더"
    data = w.ok("move_messages", ids=[ids["광고"]], folder=env_folder)
    assert data["errors"][0]["error"] == "folder_not_allowed"


def test_connection_failure_midway_keeps_already_moved(monkeypatch):
    original = FakeSession.select

    def flaky(self, folder, writable=False):
        if folder == "업무" and writable:
            raise ImapError(ImapError.TIMEOUT)
        return original(self, folder, writable)

    h = make()
    with h.client:
        inbox = ids_by_subject(h)["광고"]
        work = ids_by_subject(h, folder="업무")["업무 메일"]
        monkeypatch.setattr(FakeSession, "select", flaky)
        data = h.ok("move_messages", ids=[inbox, work], folder="보관")
    assert [m["id"] for m in data["moved"]] == [inbox]
    assert data["errors"] == [{"id": work, "error": "timeout"}]


def test_mail_removed_between_check_and_move_is_not_found(monkeypatch):
    original = FakeSession.move

    def racing(self, uids, folder):
        self._selected.mails.pop(uids[0])  # 다른 기기에서 먼저 지웠다
        return original(self, uids, folder)

    h = make()
    with h.client:
        ids = ids_by_subject(h)
        monkeypatch.setattr(FakeSession, "move", racing)
        data = h.ok("move_messages", ids=[ids["견적 요청"], ids["광고"]], folder="보관")
    assert data["errors"] == [{"id": ids["견적 요청"], "error": "not_found"}]
    assert [m["id"] for m in data["moved"]] == [ids["광고"]]


def test_trash_only_account_can_trash_without_read():
    # 읽기는 끄고 휴지통 정리만 허용한 계정. id는 다른 곳(예: 예전 응답)에서 얻었다.
    env = WRITE_ENV | {"IMAP_1_ALLOW": "trash"}
    h = make("read", env)
    ref_id = MessageIdCodec().encode(MessageRef("kakao", "INBOX", 100, 5))
    with h.client:
        assert "trash_messages" in tool_map(h)
        data = h.ok("trash_messages", ids=[ref_id])
        assert "folder_not_allowed" in h.error("search_messages", account="kakao")
    assert data["moved"][0]["folder"] == "휴지통"


def test_forged_uid_out_of_range_is_invalid(w):
    huge = MessageIdCodec().encode(MessageRef("kakao", "INBOX", 100, 2**32))
    data = w.ok("move_messages", ids=[huge], folder="보관")
    assert data["errors"] == [{"id": huge, "error": "invalid_argument"}]
