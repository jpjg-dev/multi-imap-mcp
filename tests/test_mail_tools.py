"""메일 도구를 MCP 요청(HTTP)으로 끝까지 검증하는 테스트.

가짜 게이트웨이에 메일 원문을 넣어 두고, 실제 클라이언트가 보내는 tools/call 요청으로 호출한다.
"""

import base64
import json
import logging
from datetime import timedelta

import pytest
from pydantic import SecretStr
from starlette.testclient import TestClient

from fakes import (
    T0,
    FakeGateway,
    document_mail,
    html_only_mail,
    image_only_mail,
    mailbox,
    plain_mail,
)
from multi_imap_mcp.config import AccountRegistry, Limits, ServerSettings
from multi_imap_mcp.ids import MessageIdCodec, MessageRef
from multi_imap_mcp.imap_client import ImapError
from multi_imap_mcp.policy import FEATURE_MOVE, FEATURE_TRASH, AccessPolicy
from multi_imap_mcp.server import McpApplication
from multi_imap_mcp.service import AccountService, MailService

TOKEN = "t" * 32
AUTH = {"Authorization": f"Bearer {TOKEN}", "Accept": "application/json, text/event-stream"}
# 계정 로그인 정보. 응답·로그 어디에도 나오면 안 된다. 메일 원문에는 일부러 쓰지 않았다.
SECRETS = ("app-pass-1", "app-pass-2", "owner1@kakao.com", "owner2@naver.com")
ENV = {
    "IMAP_1_NAME": "kakao",
    "IMAP_1_HOST": "imap.kakao.com",
    "IMAP_1_USER": "owner1@kakao.com",
    "IMAP_1_PASS": "app-pass-1",
    "IMAP_1_FOLDERS": "INBOX,업무",
    "IMAP_2_NAME": "naver",
    "IMAP_2_HOST": "imap.naver.com",
    "IMAP_2_USER": "owner2@naver.com",
    "IMAP_2_PASS": "app-pass-2",
}

LONG_BODY = "".join(f"{i:04d}가나다라마바사\n" for i in range(1200))  # 약 1.4만 자


def default_mailboxes():
    return {
        "kakao": {
            "INBOX": mailbox(
                plain_mail(subject="견적 요청", body="첫 메일", charset="euc-kr"),
                html_only_mail(),
                image_only_mail(),
                plain_mail(subject="긴 메일", body=LONG_BODY),
                plain_mail(subject="광고", sender_name="쇼핑몰", sender_address="ad@shop.com"),
            ),
            "업무": mailbox(plain_mail(subject="업무 메일"), start_uid=10, uidvalidity=7),
            # 서버에는 있지만 허용 목록에 없는 폴더
            "비밀": mailbox(plain_mail(subject="비밀 메일"), start_uid=20, uidvalidity=9),
            "보낸편지함": mailbox(role="sent"),
        },
        "naver": {"INBOX": mailbox(plain_mail(subject="네이버 메일"), uidvalidity=55)},
    }


class Harness:
    """테스트 클라이언트와 가짜 게이트웨이를 묶어 도구 호출을 짧게 쓰게 한다."""

    def __init__(
        self, gateway: FakeGateway, env=None, allow: str | None = None, limits=None
    ) -> None:
        self.gateway = gateway
        registry = AccountRegistry.from_env(env or ENV)
        policy = AccessPolicy.from_registry(registry, allow)
        settings = ServerSettings(_env_file=None, mcp_api_key=SecretStr(TOKEN))
        mail = MailService(registry, gateway, policy, limits or Limits())
        app = McpApplication(
            settings,
            AccountService(registry, gateway),
            mail,
            read_enabled=policy.read_enabled,
            move_enabled=policy.enabled(FEATURE_MOVE),
            trash_enabled=policy.enabled(FEATURE_TRASH),
        )
        self.client = TestClient(app.asgi_app())
        self.texts: list[str] = []  # 모든 응답 원문(유출 검사용)

    def rpc(self, method: str, params: dict) -> dict:
        res = self.client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            headers=AUTH,
        )
        assert res.status_code == 200
        self.texts.append(res.text)
        return res.json()["result"]

    def call(self, tool: str, **arguments) -> dict:
        return self.rpc("tools/call", {"name": tool, "arguments": arguments})

    def ok(self, tool: str, **arguments) -> dict:
        result = self.call(tool, **arguments)
        assert not result.get("isError"), result
        return result["structuredContent"]

    def error(self, tool: str, **arguments) -> str:
        result = self.call(tool, **arguments)
        assert result.get("isError"), result
        return result["content"][0]["text"]


@pytest.fixture
def h():
    harness = Harness(FakeGateway(default_mailboxes()))
    with harness.client:
        yield harness
    # 어떤 테스트에서든 응답에 로그인 정보가 섞이면 안 된다.
    for text in harness.texts:
        for secret in SECRETS:
            assert secret not in text
    # 읽기 도구는 폴더를 언제나 읽기 전용으로 연다.
    assert not any(e[0] == "select" and e[2] for e in harness.gateway.log)


def ids_by_subject(h: Harness, **kwargs) -> dict[str, str]:
    data = h.ok("search_messages", account="kakao", **kwargs)
    return {m["subject"]: m["id"] for m in data["results"][0]["messages"]}


# --- 도구 목록 ---


def test_tools_list_has_six_read_only_tools(h):
    tools = h.rpc("tools/list", {})["tools"]
    assert {t["name"] for t in tools} == {
        "list_accounts",
        "list_folders",
        "search_messages",
        "get_messages",
        "get_attachment",
        "read_attachment",
    }
    for tool in tools:
        assert tool["annotations"]["readOnlyHint"] is True
    for tool in tools:
        if tool["name"] != "list_accounts":
            assert "신뢰할 수 없는 데이터" in tool["description"]


# --- list_folders ---


def test_list_folders_shows_only_allowed(h):
    data = h.ok("list_folders", account="kakao")
    assert data == {
        "account": "kakao",
        "folders": [{"name": "INBOX", "role": "inbox"}, {"name": "업무", "role": None}],
    }


def test_list_folders_unknown_account(h):
    assert "unknown_account" in h.error("list_folders", account="daum")


# --- search_messages ---


def test_search_all_accounts_newest_first(h):
    data = h.ok("search_messages")
    kakao, naver = data["results"]
    assert kakao["account"] == "kakao" and naver["account"] == "naver"
    subjects = [m["subject"] for m in kakao["messages"]]
    assert subjects == ["광고", "긴 메일", "image", "html", "견적 요청"]
    first = kakao["messages"][-1]
    assert first["from"] == {"name": "홍길동", "address": "hong@example.com"}
    assert first["date"] == T0.isoformat() and first["seen"] is False
    assert first["preview"] is None and first["message_id"] == "<m1@example.com>"
    assert kakao["messages"][2]["has_attachments"] is True
    assert naver["messages"][0]["subject"] == "네이버 메일"


def test_search_filters_by_exact_time_and_text(h):
    data = h.ok(
        "search_messages",
        account="kakao",
        since=(T0 + timedelta(minutes=30)).isoformat(),
        before=(T0 + timedelta(hours=3)).isoformat(),
    )
    assert [m["subject"] for m in data["results"][0]["messages"]] == ["image", "html"]
    data = h.ok("search_messages", account="kakao", from_contains="쇼핑")
    assert [m["subject"] for m in data["results"][0]["messages"]] == ["광고"]
    data = h.ok("search_messages", account="kakao", subject_contains="견적")
    assert [m["subject"] for m in data["results"][0]["messages"]] == ["견적 요청"]


def test_search_pagination_with_cursor(h):
    page1 = h.ok("search_messages", account="kakao", limit=2)["results"][0]
    assert len(page1["messages"]) == 2 and page1["next_cursor"]
    page2 = h.ok("search_messages", account="kakao", limit=2, cursor=page1["next_cursor"])
    page2 = page2["results"][0]
    page3 = h.ok("search_messages", account="kakao", limit=2, cursor=page2["next_cursor"])
    page3 = page3["results"][0]
    subjects = [m["subject"] for p in (page1, page2, page3) for m in p["messages"]]
    assert subjects == ["광고", "긴 메일", "image", "html", "견적 요청"]
    assert page3["next_cursor"] is None


def test_total_pages_and_remaining_stay_consistent_across_pages(h):
    page1 = h.ok("search_messages", account="kakao", limit=2)["results"][0]
    assert (page1["total"], page1["total_pages"], page1["remaining"]) == (5, 3, 3)
    assert page1["total_is_estimate"] is False
    page2 = h.ok("search_messages", account="kakao", limit=2, cursor=page1["next_cursor"])
    page2 = page2["results"][0]
    # 커서로 이어 받아도 전체 규모는 그대로이고, 남은 수만 준다.
    assert (page2["total"], page2["total_pages"], page2["remaining"]) == (5, 3, 1)
    page3 = h.ok("search_messages", account="kakao", limit=2, cursor=page2["next_cursor"])
    assert page3["results"][0]["remaining"] == 0


def test_total_respects_exact_time_and_marks_text_conditions_as_estimate(h):
    # 서버 검색은 날짜 단위지만 total은 시각까지 맞는 값이다.
    since = (T0 + timedelta(minutes=30)).isoformat()
    result = h.ok("search_messages", account="kakao", since=since)["results"][0]
    assert result["total"] == 4 and result["total_is_estimate"] is False
    # 글자 조건이 있어도 첫 쪽에서 후보를 끝까지 훑었으면 정확한 수를 준다.
    result = h.ok("search_messages", account="kakao", subject_contains="견적")["results"][0]
    assert (result["total"], result["total_is_estimate"], result["remaining"]) == (1, False, 0)
    # 다 훑지 못했으면(limit에 먼저 닿음) 후보 수를 상한값으로 준다.
    result = h.ok("search_messages", account="kakao", from_contains="example", limit=1)
    result = result["results"][0]
    assert result["total_is_estimate"] is True and result["total"] == 5


def test_cursor_misuse(h):
    cursor = h.ok("search_messages", account="kakao", limit=1)["results"][0]["next_cursor"]
    assert "invalid_argument" in h.error("search_messages", cursor=cursor)
    assert "invalid_cursor" in h.error("search_messages", account="naver", cursor=cursor)
    assert "invalid_cursor" in h.error("search_messages", account="kakao", cursor="garbage")


def test_search_preview(h):
    data = h.ok("search_messages", account="kakao", include_preview=True)
    previews = {m["subject"]: m["preview"] for m in data["results"][0]["messages"]}
    assert previews["견적 요청"] == "첫 메일"
    assert len(previews["긴 메일"]) == 200


def test_search_argument_validation(h):
    assert "invalid_argument" in h.error("search_messages", limit=0)
    assert "invalid_argument" in h.error("search_messages", limit=51)
    assert "invalid_argument" in h.error("search_messages", since="어제")
    assert "unknown_account" in h.error("search_messages", account="daum")


def test_search_one_account_failure_keeps_others():
    harness = Harness(FakeGateway(default_mailboxes(), failures={"naver": ImapError.AUTH_FAILED}))
    with harness.client:
        kakao, naver = harness.ok("search_messages")["results"]
    assert len(kakao["messages"]) == 5 and kakao["error"] is None
    assert naver == {
        "account": "naver",
        "folder": "INBOX",
        "messages": [],
        "next_cursor": None,
        "total": None,
        "total_pages": None,
        "remaining": None,
        "total_is_estimate": False,
        "error": "auth_failed",
    }


def test_search_opens_one_connection_per_account(h):
    h.ok("search_messages", include_preview=True)
    assert h.gateway.connections == {"kakao": 1, "naver": 1}


# --- 접근 정책: 허용하지 않은 폴더는 모든 경로에서 거절 ---


def test_disallowed_folder_rejected_on_search(h):
    assert "folder_not_allowed" in h.error("search_messages", account="kakao", folder="비밀")
    # 없는 폴더도 같은 오류로 답한다(존재 여부를 알려 주지 않는다).
    assert "folder_not_allowed" in h.error("search_messages", account="kakao", folder="없는폴더")
    # 허용 목록에는 있지만 서버에 없는 폴더도 같은 오류
    harness = Harness(FakeGateway({"kakao": {"INBOX": mailbox()}}))
    with harness.client:
        assert "folder_not_allowed" in harness.error(
            "search_messages", account="kakao", folder="업무"
        )
    # 허용 목록에 없는 폴더는 서버에 접속하기 전에 거절한다.
    assert h.gateway.connections["kakao"] == 0


def test_disallowed_folder_in_all_account_search_is_per_account_error(h):
    kakao, naver = h.ok("search_messages", folder="업무")["results"]
    assert kakao["error"] is None and kakao["messages"][0]["subject"] == "업무 메일"
    assert naver["error"] == "folder_not_allowed" and naver["messages"] == []


def test_fabricated_id_for_other_folder_is_rejected(h):
    codec = MessageIdCodec()
    real = codec.decode(ids_by_subject(h)["견적 요청"])
    forged = codec.encode(MessageRef("kakao", "비밀", 9, 20))
    data = h.ok("get_messages", ids=[forged])
    assert data == {"messages": [], "errors": [{"id": forged, "error": "folder_not_allowed"}]}
    # 다른 계정의 허용 안 된 폴더를 가리키도록 계정만 바꾼 id
    other = codec.encode(MessageRef("naver", "업무", real.uidvalidity, real.uid))
    assert h.ok("get_messages", ids=[other])["errors"][0]["error"] == "folder_not_allowed"
    assert "folder_not_allowed" in h.error("get_attachment", id=forged, part="1")
    # 비밀 폴더는 한 번도 열리지 않았다.
    assert not any(e[:2] == ("select", "비밀") for e in h.gateway.log)


def test_bad_ids(h):
    codec = MessageIdCodec()
    real = codec.decode(ids_by_subject(h)["견적 요청"])
    stale = codec.encode(MessageRef("kakao", "INBOX", real.uidvalidity + 1, real.uid))
    gone = codec.encode(MessageRef("kakao", "INBOX", real.uidvalidity, 999))
    nobody = codec.encode(MessageRef("daum", "INBOX", 1, 1))
    data = h.ok("get_messages", ids=["not-an-id", stale, gone, nobody])
    assert [e["error"] for e in data["errors"]] == [
        "invalid_argument",
        "stale_id",
        "not_found",
        "unknown_account",
    ]
    # 손으로 만든 base64라도 형식이 틀리면 거절
    junk = base64.urlsafe_b64encode(json.dumps(["kakao", "INBOX", True, 1]).encode()).decode()
    assert h.ok("get_messages", ids=[junk])["errors"][0]["error"] == "invalid_argument"


# --- get_messages ---


def test_get_messages_body_and_attachments(h):
    ids = ids_by_subject(h)
    data = h.ok("get_messages", ids=[ids["견적 요청"], ids["html"], ids["image"]])
    plain, html, image = data["messages"]
    assert plain["body"]["text"] == "첫 메일" and plain["body"]["source"] == "plain"
    assert plain["to"] == [{"name": "Reader", "address": "reader@example.org"}]
    assert (
        html["body"]["source"] == "html"
        and "자세히 (https://example.com/x)" in html["body"]["text"]
    )
    assert image["body"]["image_only"] is True and image["has_attachments"] is True
    assert [a["part"] for a in image["attachments"]] == ["2", "3"]
    assert image["attachments"][1]["filename"] == "명세서.pdf"
    assert data["errors"] == []
    assert h.gateway.connections["kakao"] == 2  # 검색 한 번 + 본문 한 번


def test_body_truncation_and_seamless_continuation(h):
    message_id = ids_by_subject(h)["긴 메일"]
    pieces, offset = [], 0
    while True:
        args = {"ids": [message_id], "max_chars": 5000, "offset": offset}
        body = h.ok("get_messages", **args)["messages"][0]["body"]
        pieces.append(body["text"])
        assert body["truncated"] is (body["next_offset"] is not None)
        if body["next_offset"] is None:
            break
        assert body["next_offset"] == offset + 5000
        offset = body["next_offset"]
    assert len(pieces) == 3
    assert "".join(pieces) == LONG_BODY.strip()
    assert body["total_chars"] == len(LONG_BODY.strip())


def test_get_messages_argument_validation(h):
    some = ids_by_subject(h)["견적 요청"]
    assert "invalid_argument" in h.error("get_messages", ids=[])
    assert "invalid_argument" in h.error("get_messages", ids=[some] * 11)
    assert "invalid_argument" in h.error("get_messages", ids=[some], max_chars=499)
    assert "invalid_argument" in h.error("get_messages", ids=[some, some + "x"], offset=10)


def test_get_messages_partial_account_failure():
    harness = Harness(FakeGateway(default_mailboxes()))
    with harness.client:
        kakao_id = ids_by_subject(harness)["견적 요청"]
        naver_id = harness.ok("search_messages", account="naver")["results"][0]["messages"][0]["id"]
    broken = Harness(FakeGateway(default_mailboxes(), failures={"naver": ImapError.TIMEOUT}))
    with broken.client:
        data = broken.ok("get_messages", ids=[naver_id, kakao_id])
    assert [m["subject"] for m in data["messages"]] == ["견적 요청"]
    assert data["errors"] == [{"id": naver_id, "error": "timeout"}]


# --- get_attachment ---


def test_get_attachment_image(h):
    image_id = ids_by_subject(h)["image"]
    result = h.call("get_attachment", id=image_id, part="2")
    assert not result.get("isError")
    content = result["content"][0]
    assert content["type"] == "image" and content["mimeType"] == "image/png"
    assert base64.b64decode(content["data"]).startswith(b"\x89PNG")


def test_get_attachment_errors(h):
    image_id = ids_by_subject(h)["image"]
    assert "unsupported_type" in h.error("get_attachment", id=image_id, part="3")
    assert "not_found" in h.error("get_attachment", id=image_id, part="9")


def test_get_attachment_too_large():
    harness = Harness(FakeGateway(default_mailboxes()))
    harness_mail = MailService(
        AccountRegistry.from_env(ENV),
        harness.gateway,
        AccessPolicy.from_registry(AccountRegistry.from_env(ENV), None),
        Limits(attachment_max_bytes=10),
    )
    settings = ServerSettings(_env_file=None, mcp_api_key=SecretStr(TOKEN))
    app = McpApplication(
        settings, AccountService(AccountRegistry.from_env(ENV), harness.gateway), harness_mail
    )
    harness.client = TestClient(app.asgi_app())
    with harness.client:
        image_id = ids_by_subject(harness)["image"]
        assert "too_large" in harness.error("get_attachment", id=image_id, part="2")


# --- read_attachment ---


@pytest.fixture
def docs(caplog):
    """첨부 문서 메일이 든 받은편지함. 끝나면 로그에 첨부 이름·내용이 없는지 본다."""
    caplog.set_level(logging.DEBUG)
    mailboxes = default_mailboxes()
    mailboxes["kakao"]["INBOX"] = mailbox(document_mail())
    harness = Harness(FakeGateway(mailboxes))
    with harness.client:
        harness.doc_id = ids_by_subject(harness)["docs"]
        yield harness
    for leaked in ("견적서", "노트북", "사과", "Quote", "메모"):
        assert leaked not in caplog.text
    assert not any(e[0] == "select" and e[2] for e in harness.gateway.log)


def test_attachment_parts_are_listed(docs):
    message = docs.ok("get_messages", ids=[docs.doc_id])["messages"][0]
    names = {a["part"]: a["filename"] for a in message["attachments"]}
    assert names == {
        "2": "견적서.pdf",
        "3": "견적.xlsx",
        "4": "목록.csv",
        "5": "메모.txt",
        "6": "묶음.zip",
    }


def test_read_attachment_pdf(docs):
    data = docs.ok("read_attachment", id=docs.doc_id, part="2")
    assert data["format"] == "pdf" and data["pages"] == 2 and data["complete"] is True
    assert data["filename"] == "견적서.pdf" and data["part"] == "2"
    assert data["text"] == "[1쪽]\nQuote total 1,200,000 KRW\n\n[2쪽]\nDue 2026-12-31"
    assert data["truncated"] is False and data["next_offset"] is None


def test_read_attachment_xlsx_sent_as_octet_stream(docs):
    data = docs.ok("read_attachment", id=docs.doc_id, part="3")
    assert data["format"] == "xlsx" and data["pages"] is None
    # 수식(=SUM)은 계산하지 않고, 저장된 값이 없으니 빈칸이다.
    assert data["text"] == "[시트: 견적]\n품목\t금액\n노트북\t1200000\n합계"


def test_read_attachment_csv_in_euc_kr(docs):
    data = docs.ok("read_attachment", id=docs.doc_id, part="4")
    assert data["format"] == "csv" and data["text"] == "이름,수량\n사과,3\n"


def test_read_attachment_in_pieces(docs):
    first = docs.ok("read_attachment", id=docs.doc_id, part="5", max_chars=500)
    assert first["format"] == "txt" and first["total_chars"] == 1200
    assert first["truncated"] is True and first["next_offset"] == 500
    rest = docs.ok("read_attachment", id=docs.doc_id, part="5", max_chars=1000, offset=500)
    assert rest["truncated"] is False and rest["next_offset"] is None
    assert first["text"] + rest["text"] == "메모 내용\n" * 200


def test_read_attachment_errors(docs):
    def error(**kwargs) -> str:
        return docs.error("read_attachment", **{"id": docs.doc_id, **kwargs})

    assert "unsupported_type" in error(part="6")
    assert "not_found" in error(part="9")
    assert "invalid_argument" in error(part="2", max_chars=10)
    assert "invalid_argument" in error(part="2", offset=-1)


def test_read_attachment_too_large():
    mailboxes = default_mailboxes()
    mailboxes["kakao"]["INBOX"] = mailbox(document_mail())
    harness = Harness(FakeGateway(mailboxes), limits=Limits(attachment_max_bytes=100))
    with harness.client:
        doc_id = ids_by_subject(harness)["docs"]
        assert "too_large" in harness.error("read_attachment", id=doc_id, part="2")
        assert harness.ok("read_attachment", id=doc_id, part="4")["format"] == "csv"


def test_read_attachment_broken_pdf_and_image(h):
    image_id = ids_by_subject(h)["image"]
    # 이 메일의 PDF 첨부는 머리만 있는 깨진 파일이다.
    assert "extract_failed" in h.error("read_attachment", id=image_id, part="3")
    assert "unsupported_type" in h.error("read_attachment", id=image_id, part="2")


def test_read_attachment_checks_allowed_folder(h):
    forged = MessageIdCodec().encode(MessageRef("kakao", "비밀", 9, 20))
    assert "folder_not_allowed" in h.error("read_attachment", id=forged, part="1")


# --- 유출 ---


def test_logs_and_errors_do_not_leak_credentials(caplog):
    caplog.set_level(logging.DEBUG)
    failures = {"naver": ImapError.AUTH_FAILED}
    harness = Harness(FakeGateway(default_mailboxes(), failures=failures))
    with harness.client:
        harness.ok("list_accounts")
        harness.ok("search_messages", include_preview=True)
        harness.error("list_folders", account="naver")
        harness.error("search_messages", account="kakao", folder="비밀")
        harness.call("get_messages", ids=["x"])
    logged = caplog.text + "".join(harness.texts)
    for secret in SECRETS:
        assert secret not in logged


# --- 도구 호출 기록 ---------------------------------------------------------------


def tool_records(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == "multi_imap_mcp.tools"]


def test_tool_call_is_logged_once_without_arguments(h, caplog):
    caplog.set_level(logging.INFO, logger="multi_imap_mcp.tools")
    h.rpc("tools/list", {})
    h.ok("search_messages", account="kakao", subject_contains="견적", include_preview=True)

    records = tool_records(caplog)
    assert len(records) == 1  # tools/list 같은 접속 과정은 남기지 않는다
    record = records[0]
    assert record.levelno == logging.INFO
    message = record.getMessage()
    assert message.startswith("tool=search_messages status=ok ms=")
    # 인자(계정·검색어)와 응답 내용은 남기지 않는다.
    for leaked in ("kakao", "견적", "첫 메일", *SECRETS):
        assert leaked not in message


def test_request_error_is_logged_as_warning_with_code(h, caplog):
    caplog.set_level(logging.INFO, logger="multi_imap_mcp.tools")
    h.error("list_folders", account="nobody")

    (record,) = tool_records(caplog)
    assert record.levelno == logging.WARNING
    assert "tool=list_folders status=error code=unknown_account" in record.getMessage()
    assert "nobody" not in record.getMessage()


def test_unexpected_error_is_logged_as_error_without_detail(h, caplog, monkeypatch):
    async def boom(self, account):
        raise RuntimeError("server said owner1@kakao.com")

    monkeypatch.setattr(MailService, "list_folders", boom)
    caplog.set_level(logging.DEBUG)
    assert h.error("list_folders", account="kakao").endswith(": internal_error")

    (record,) = tool_records(caplog)
    assert record.levelno == logging.ERROR
    message = record.getMessage()
    assert "tool=list_folders status=error code=internal_error type=RuntimeError" in message
    # SDK 로그(스택트레이스 포함)에도 예외 메시지가 남지 않는다.
    assert "owner1@kakao.com" not in caplog.text
    assert not any(r.exc_info for r in caplog.records)


def test_write_tools_are_logged(caplog):
    harness = Harness(FakeGateway(default_mailboxes()), allow="read,move,trash")
    caplog.set_level(logging.INFO, logger="multi_imap_mcp.tools")
    with harness.client:
        mail_id = ids_by_subject(harness)["광고"]
        harness.ok("trash_messages", ids=[mail_id])

    tools = [r.getMessage().split()[0] for r in tool_records(caplog)]
    assert tools == ["tool=search_messages", "tool=trash_messages"]
