"""도구가 AI에게 돌려주는 응답 모델.

여기 정의한 모양이 그대로 MCP 도구의 출력 스키마가 된다.
계정 정보(로그인 아이디, 비밀번호)는 어떤 모델에도 넣지 않는다. 계정은 별칭으로만 가리킨다.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class AccountStatus(BaseModel):
    """계정 하나의 접속 상태."""

    name: str  # 계정 별칭
    ok: bool  # 로그인까지 성공했는지
    error: str | None = None  # 실패했을 때의 원인 코드 (ImapError의 코드)


class AccountList(BaseModel):
    """list_accounts 도구의 응답."""

    accounts: list[AccountStatus]


class Folder(BaseModel):
    """폴더 하나. name은 다른 도구의 folder 인자에 그대로 넣는다."""

    name: str
    role: str | None = None


class FolderList(BaseModel):
    """list_folders 도구의 응답."""

    account: str
    folders: list[Folder]


class Address(BaseModel):
    """보낸이·받는이 한 명."""

    name: str | None = None
    address: str


class MessageSummary(BaseModel):
    """목록의 메일 한 통."""

    # 필드 이름 from은 파이썬 예약어라 from_로 두고, 응답에서는 from으로 내보낸다.
    # 도구 응답의 텍스트 사본도 같은 이름을 쓰도록 직렬화 기본값을 별칭으로 둔다.
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    id: str
    message_id: str | None = None
    account: str
    folder: str
    subject: str
    from_: Address | None = Field(default=None, alias="from")
    to: list[Address]
    date: str  # 서버 수신 시각, 시간대가 포함된 ISO 8601
    seen: bool
    flagged: bool
    size_bytes: int
    has_attachments: bool
    preview: str | None = None


class Body(BaseModel):
    """정리한 본문."""

    text: str
    source: Literal["plain", "html", "none"]
    total_chars: int
    truncated: bool
    next_offset: int | None = None
    image_only: bool


class Attachment(BaseModel):
    """첨부 또는 본문 내 이미지 한 개. part를 get_attachment·read_attachment에 넘긴다."""

    part: str
    filename: str | None = None
    content_type: str
    size_bytes: int
    inline: bool


class AttachmentText(BaseModel):
    """read_attachment 도구의 응답. 첨부 문서에서 뽑은 글자."""

    id: str
    part: str
    filename: str | None = None
    format: Literal["pdf", "xlsx", "csv", "txt"]
    text: str
    total_chars: int  # 뽑은 글자 전체 길이
    truncated: bool
    next_offset: int | None = None
    # False면 쪽·셀·글자·시간 상한 때문에 문서 앞부분만 뽑았다(next_offset으로도 더 못 읽는다).
    complete: bool
    pages: int | None = None  # PDF 전체 쪽 수


class Message(MessageSummary):
    """본문까지 포함한 메일 한 통."""

    cc: list[Address]
    reply_to: Address | None = None
    in_reply_to: str | None = None
    body: Body
    attachments: list[Attachment]


class AccountMessages(BaseModel):
    """search_messages 결과 중 계정 하나의 묶음. 실패하면 error에 원인 코드가 들어간다."""

    account: str
    folder: str
    messages: list[MessageSummary]
    next_cursor: str | None = None
    # 조건에 맞는 메일의 전체 규모. AI가 끝까지 볼지, 조건을 좁힐지 판단하는 재료다.
    # 커서로 이어 받아도 첫 쪽과 같은 값이다. 실패한 계정은 None.
    total: int | None = None  # 조건에 맞는 전체 메일 수
    total_pages: int | None = None  # total을 이번 limit으로 나눈 쪽 수
    remaining: int | None = None  # 이번 쪽 뒤에 아직 확인하지 않은 메일 수
    # 글자 조건(보낸이·제목)이 있고 첫 쪽에서 후보를 다 확인하지 못했으면 total은
    # "최대 이만큼"인 상한값이다. 글자 비교는 헤더를 받아 봐야 해서 다 보기 전에는 셀 수 없다.
    total_is_estimate: bool = False
    error: str | None = None


class SearchResult(BaseModel):
    """search_messages 도구의 응답."""

    results: list[AccountMessages]


class MessageError(BaseModel):
    """처리하지 못한 메일 한 통과 그 이유(get_messages·move_messages·trash_messages 공용)."""

    id: str
    error: str


class MessageBatch(BaseModel):
    """get_messages 도구의 응답."""

    messages: list[Message]
    errors: list[MessageError]


class MovedMessage(BaseModel):
    """옮긴 메일 한 통."""

    id: str  # 요청에 준 원래 id. 옮긴 뒤에는 더 쓸 수 없다
    folder: str  # 도착 폴더
    # 도착 폴더에서의 새 id. 서버가 새 위치를 알려 주지 않으면 null이고,
    # 그때는 도착 폴더를 다시 검색해 찾는다.
    new_id: str | None = None


class MoveResult(BaseModel):
    """move_messages·trash_messages 도구의 응답."""

    moved: list[MovedMessage]
    errors: list[MessageError]
