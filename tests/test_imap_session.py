"""MailboxSession이 IMAPClient에 무엇을 요청하는지 검증한다.

실제 서버 대신 호출을 기록하는 가짜 IMAPClient를 넣는다. 서버의 실제 동작(카카오·네이버의
폴더 이름, 한글 검색 지원)은 여기서 확인할 수 없다.
"""

from datetime import UTC, date, datetime

import pytest
from imapclient.exceptions import IMAPClientAbortError, IMAPClientError

from multi_imap_mcp.imap_client import ImapError, MailboxSession, SearchQuery, _has_attachments

RECEIVED = datetime(2026, 12, 1, 18, 0, tzinfo=UTC)


class RecordingClient:
    """IMAPClient 대역. 받은 호출을 calls에 남긴다."""

    def __init__(self, missing: bool = False) -> None:
        self.calls: list = []
        self._missing = missing

    def list_folders(self):
        return [
            ((b"\\HasNoChildren",), b"/", "INBOX"),
            ((b"\\Sent",), b"/", "보낸편지함"),
            ((b"\\Noselect",), b"/", "프로젝트"),
        ]

    def select_folder(self, folder, readonly=False):
        self.calls.append(("select", folder, readonly))
        if self._missing:
            raise IMAPClientError("NO 원문")
        return {b"UIDVALIDITY": 42}

    def search(self, criteria, charset=None):
        self.calls.append(("search", criteria, charset))
        return [3, 1, 2]

    def fetch(self, uids, items):
        self.calls.append(("fetch", list(uids), items))
        key = b"BODY[]" if "BODY.PEEK[]" in items else b"BODY[HEADER]"
        return {
            uid: {
                key: b"Subject: x\r\n\r\n",
                b"INTERNALDATE": RECEIVED,
                b"FLAGS": (b"\\Seen",),
                b"RFC822.SIZE": 10,
                b"BODYSTRUCTURE": (
                    b"text",
                    b"plain",
                    (b"charset", b"utf-8"),
                    None,
                    None,
                    b"7bit",
                    5,
                    1,
                ),
            }
            for uid in uids
        }


def test_folders_are_mapped_with_roles():
    entries = MailboxSession(RecordingClient()).list_folders()
    assert [(e.name, e.role, e.selectable) for e in entries] == [
        ("INBOX", "inbox", True),
        ("보낸편지함", "sent", True),
        ("프로젝트", None, False),
    ]


def test_select_is_read_only_and_missing_folder_is_classified():
    client = RecordingClient()
    assert MailboxSession(client).select("INBOX") == 42
    assert client.calls == [("select", "INBOX", True)]
    with pytest.raises(ImapError) as exc:
        MailboxSession(RecordingClient(missing=True)).select("없음")
    assert exc.value.code == ImapError.FOLDER_MISSING and "원문" not in str(exc.value)


def test_abort_during_select_is_not_folder_missing():
    class Aborting(RecordingClient):
        def select_folder(self, folder, readonly=False):
            raise IMAPClientAbortError("끊김")

    with pytest.raises(IMAPClientAbortError):
        MailboxSession(Aborting()).select("INBOX")


def test_fetch_uses_peek_so_messages_stay_unread():
    client = RecordingClient()
    session = MailboxSession(client)
    full = session.fetch_full([1])
    summaries = session.fetch_summaries([1, 2])
    items = [call[2] for call in client.calls if call[0] == "fetch"]
    for fetched_items in items:
        assert not any(i.startswith("BODY[") or i == "RFC822" for i in fetched_items)
        assert any(i.startswith("BODY.PEEK[") for i in fetched_items)
    assert full[0].seen is True and full[0].received == RECEIVED
    assert len(summaries) == 2 and summaries[0].has_attachments is False


def test_search_sends_only_date_and_unseen_conditions():
    # 글자 조건은 서버에 보내지 않는다. 카카오는 인코딩된 제목을 풀지 않고 비교해 0건을 준다.
    client = RecordingClient()
    query = SearchQuery(since=date(2026, 12, 1), before=date(2026, 12, 3), unseen=True)
    assert MailboxSession(client).search(query) == [3, 1, 2]
    assert client.calls[-1] == (
        "search",
        ["SINCE", date(2026, 12, 1), "BEFORE", date(2026, 12, 3), "UNSEEN"],
        None,
    )


def test_empty_query_searches_all():
    client = RecordingClient()
    MailboxSession(client).search(SearchQuery())
    assert client.calls[-1] == ("search", ["ALL"], None)


@pytest.mark.parametrize(
    ("structure", "expected"),
    [
        ((b"text", b"plain", None, None, None, b"7bit", 5, 1), False),
        ((b"image", b"png", None, b"<id>", None, b"base64", 5), True),
        (
            (
                [
                    (b"text", b"plain", None, None, None, b"7bit", 5, 1),
                    (b"text", b"html", None, None, None, b"7bit", 5, 1),
                ],
                b"alternative",
            ),
            False,
        ),
        (
            (
                [
                    (b"text", b"plain", None, None, None, b"7bit", 5, 1),
                    (b"text", b"csv", (b"name", b"a.csv"), None, None, b"7bit", 5, 1),
                ],
                b"mixed",
            ),
            True,
        ),
        (
            (
                (
                    b"text",
                    b"plain",
                    None,
                    None,
                    None,
                    b"7bit",
                    5,
                    1,
                    None,
                    (b"attachment", (b"filename", b"a.txt")),
                )
            ),
            True,
        ),
    ],
)
def test_has_attachments_from_bodystructure(structure, expected):
    assert _has_attachments(structure) is expected


def test_fetch_dates_asks_only_for_internaldate():
    client = RecordingClient()
    dates = MailboxSession(client).fetch_dates([1, 2])
    assert dates == {1: RECEIVED, 2: RECEIVED}
    assert client.calls[-1] == ("fetch", [1, 2], ["INTERNALDATE"])


class _FakeImaplib:
    """imaplib 객체 대역. 중간 응답의 응답 코드를 imaplib처럼 이름을 뗀 채 모아 둔다."""

    def __init__(self) -> None:
        self.untagged_responses: dict = {}


class MoveClient(RecordingClient):
    """MOVE를 지원하는 IMAPClient 대역."""

    def __init__(self, tagged=b"Move completed.", untagged=None, capable=True, fail=False):
        super().__init__()
        self._imap = _FakeImaplib()
        self._tagged, self._untagged = tagged, untagged
        self._capable, self._fail = capable, fail

    def has_capability(self, name):
        return self._capable and name == "MOVE"

    def move(self, uids, folder):
        self.calls.append(("move", list(uids), folder))
        if self._fail:
            raise IMAPClientError("NO [TRYCREATE] 원문")
        if self._untagged is not None:
            self._imap.untagged_responses["COPYUID"] = [self._untagged]
        return self._tagged


def test_select_writable_uses_select_not_examine():
    client = RecordingClient()
    MailboxSession(client).select("INBOX", writable=True)
    assert client.calls == [("select", "INBOX", False)]


def test_move_reads_copyuid_ranges_from_imaplib_responses():
    # imaplib은 꼬리 응답의 [COPYUID ...]도 untagged_responses에 모은다.
    # move()의 반환값은 보지 않는다.
    client = MoveClient(tagged=None, untagged=b"77 3,5:6 10:12")
    outcome = MailboxSession(client).move([3, 5, 6], "보관")
    assert client.calls == [("move", [3, 5, 6], "보관")]
    assert outcome.uidvalidity == 77 and outcome.new_uids == {3: 10, 5: 11, 6: 12}


def test_move_reads_copyuid_from_untagged_response_and_ignores_old_ones():
    client = MoveClient(untagged=b"88 4 20")
    client._imap.untagged_responses["COPYUID"] = [b"1 1 1"]  # 이전 명령의 찌꺼기
    outcome = MailboxSession(client).move([4], "보관")
    assert outcome.uidvalidity == 88 and outcome.new_uids == {4: 20}
    assert "COPYUID" not in client._imap.untagged_responses


def test_move_without_copyuid():
    outcome = MailboxSession(MoveClient()).move([4], "보관")
    assert outcome.uidvalidity is None and outcome.new_uids == {}


def test_move_without_capability_does_not_fall_back_to_copy_and_expunge():
    client = MoveClient(capable=False)
    with pytest.raises(ImapError) as exc:
        MailboxSession(client).move([4], "보관")
    assert exc.value.code == ImapError.MOVE_UNSUPPORTED
    assert client.calls == []


def test_move_rejected_by_server_hides_server_text():
    with pytest.raises(ImapError) as exc:
        MailboxSession(MoveClient(fail=True)).move([4], "없음")
    assert exc.value.code == ImapError.FOLDER_MISSING and "원문" not in str(exc.value)


def test_existing_returns_only_uids_still_present():
    client = RecordingClient()
    assert MailboxSession(client).existing([1, 2]) == {1, 2}
    assert client.calls == [("fetch", [1, 2], ["FLAGS"])]
