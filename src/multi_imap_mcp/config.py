"""환경변수에서 서버 설정과 IMAP 계정 목록을 읽는다.

이 모듈의 객체는 "값을 읽고 검증하는 것"까지만 책임진다.
실제 접속은 imap_client 모듈이 맡는다.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator, Mapping
from typing import Literal

from dotenv import dotenv_values
from pydantic import BaseModel, Field, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# IMAP_1_HOST, IMAP_2_HOST … 에서 계정 번호를 뽑아내는 패턴
_ACCOUNT_KEY = re.compile(r"^IMAP_(\d+)_HOST$")
# 계정 별칭에 허용하는 문자. 도구 인자로 쓰이므로 단순하게 제한한다.
_NAME = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
# 접근 토큰의 최소 길이. 짧은 토큰은 추측당하기 쉽다.
_MIN_API_KEY_LENGTH = 24
# .env.example에 적어 둔 예시 토큰의 표시. 이 글자가 들어 있으면 바꾸지 않은 것으로 보고 거부한다.
# 예시 값은 공개 저장소에 있어 누구나 알기 때문이다(예전 예시는 24자를 넘어 길이 검사를 통과했다).
_PLACEHOLDER_KEY_MARK = "change-me"
# 토큰을 만드는 방법. 오류 메시지에서 안내한다.
_KEY_HINT = 'python -c "import secrets; print(secrets.token_urlsafe(32))"로 만들 수 있습니다'


class ConfigError(ValueError):
    """설정이 잘못됐을 때 던진다.

    메시지는 로그와 화면에 그대로 찍히므로 비밀 값(비밀번호, 토큰)을 넣지 않는다.
    """


class Account(BaseModel):
    """IMAP 계정 하나의 접속 정보.

    만든 뒤에는 바꿀 수 없다(frozen). 비밀번호는 SecretStr로 감싸
    repr이나 로그에 실수로 찍히지 않게 한다.
    """

    model_config = {"frozen": True}

    name: str  # 도구에서 계정을 가리킬 때 쓰는 별칭 (예: kakao)
    host: str  # IMAP 서버 주소 (예: imap.kakao.com)
    port: int = 993  # IMAP over SSL 기본 포트
    user: str  # 로그인 아이디(보통 메일 주소)
    password: SecretStr  # 앱 비밀번호
    # 접근 정책의 원문 값. 해석과 검증은 policy 모듈이 한다(이 모듈은 읽기만 책임진다).
    allow: str | None = None  # IMAP_<N>_ALLOW. 비우면 MCP_ALLOW를 따른다
    folders: str | None = None  # IMAP_<N>_FOLDERS. 비우면 INBOX만
    # IMAP_<N>_TRASH. 휴지통 폴더 이름. 비우면 서버의 \Trash 표시나 흔한 이름으로 찾는다
    trash: str | None = None

    @field_validator("name")
    @classmethod
    def _valid_name(cls, v: str) -> str:
        if not _NAME.match(v):
            raise ValueError("계정 이름은 영문·숫자·_·- 1~32자여야 합니다")
        return v

    @field_validator("host")
    @classmethod
    def _bare_host(cls, v: str) -> str:
        # "https://kakao.com"처럼 URL을 넣는 실수를 시작 단계에서 잡는다.
        if "://" in v or "/" in v:
            raise ValueError("호스트에는 주소만 적습니다 (예: imap.kakao.com)")
        return v


class AccountRegistry:
    """등록된 계정들의 모음.

    계정을 이름으로 찾고 등록 순서대로 순회하는 일만 한다.
    한 번 만들어지면 내용이 바뀌지 않는다.
    """

    def __init__(self, accounts: list[Account]) -> None:
        self._accounts: dict[str, Account] = {}
        for account in accounts:
            if account.name in self._accounts:
                raise ConfigError(f"계정 이름이 중복됩니다: {account.name}")
            self._accounts[account.name] = account

    @classmethod
    def from_env(
        cls, env: Mapping[str, str] | None = None, env_file: str | None = ".env"
    ) -> AccountRegistry:
        """IMAP_<N>_* 환경변수 묶음을 번호 순서로 읽어 레지스트리를 만든다.

        번호가 연속일 필요는 없다. 1번과 3번만 있어도 둘 다 읽는다.
        env를 넘기지 않으면 env_file(.env)과 실제 환경변수를 합쳐 쓴다. 서버 설정
        (ServerSettings)과 같은 규칙으로, 실제 환경변수가 .env보다 우선한다.
        테스트에서는 env에 dict를 넘긴다.
        """
        if env is None:
            env = {**cls._read_env_file(env_file), **os.environ}
        numbers = sorted(int(m.group(1)) for key in env if (m := _ACCOUNT_KEY.match(key)))
        return cls([cls._read_account(env, n) for n in numbers])

    @staticmethod
    def _read_env_file(path: str | None) -> dict[str, str]:
        """.env 파일의 값. 파일이 없으면 빈 dict. 값이 없는 줄(KEY만 있는 줄)은 버린다."""
        if not path or not os.path.isfile(path):
            return {}
        return {k: v for k, v in dotenv_values(path, encoding="utf-8").items() if v is not None}

    @staticmethod
    def _read_account(env: Mapping[str, str], number: int) -> Account:
        """번호 하나에 해당하는 환경변수들로 Account를 만든다."""
        prefix = f"IMAP_{number}_"
        for required in ("USER", "PASS"):
            if not env.get(prefix + required):
                raise ConfigError(f"{prefix}{required} 가 없습니다")
        try:
            return Account(
                name=env.get(prefix + "NAME") or f"account_{number}",
                host=env[prefix + "HOST"].strip(),
                port=int(env.get(prefix + "PORT") or 993),
                user=env[prefix + "USER"].strip(),
                password=SecretStr(env[prefix + "PASS"]),
                allow=env.get(prefix + "ALLOW"),
                folders=env.get(prefix + "FOLDERS"),
                trash=(env.get(prefix + "TRASH") or "").strip() or None,
            )
        except ValidationError as exc:
            # pydantic 오류 원문에는 입력값이 들어 있으므로 사유만 꺼내 쓴다.
            raise ConfigError(f"{prefix}* 설정 오류: {exc.errors()[0]['msg']}") from None
        except ValueError:
            # 포트가 숫자가 아닌 경우
            raise ConfigError(f"{prefix}PORT 는 숫자여야 합니다") from None

    def get(self, name: str) -> Account | None:
        """이름으로 계정을 찾는다. 없으면 None."""
        return self._accounts.get(name)

    def __iter__(self) -> Iterator[Account]:
        """등록 순서(번호 순서)대로 계정을 돌려준다."""
        return iter(self._accounts.values())

    def __len__(self) -> int:
        return len(self._accounts)


class ServerSettings(BaseSettings):
    """서버 자체의 설정. 환경변수와 .env 파일에서 읽는다.

    필드 이름을 대문자로 바꾼 것이 환경변수 이름이다 (mcp_api_key → MCP_API_KEY).
    """

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    mcp_api_key: SecretStr  # 클라이언트가 Authorization 헤더로 보내야 하는 토큰
    mcp_path: str = "/mcp"  # MCP 엔드포인트 경로
    mcp_allowed_hosts: str = ""  # 허용할 Host 헤더 목록(쉼표 구분). 비우면 제한 없음
    port: int = 8000  # 서버가 열 포트. Render는 PORT를 직접 넣어 준다
    imap_timeout_seconds: float = Field(default=20, gt=0)  # IMAP 접속·응답 대기 한도
    mcp_allow: str = ""  # 모든 계정에 적용할 기능 목록. 비우면 read. 검증은 policy 모듈이 한다
    # 로그 수준. INFO면 도구 호출이 모두 보이고, WARNING이면 실패만 보인다
    mcp_log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    @field_validator("mcp_api_key")
    @classmethod
    def _long_enough(cls, v: SecretStr) -> SecretStr:
        key = v.get_secret_value()
        if _PLACEHOLDER_KEY_MARK in key.lower():
            raise ValueError(
                f"MCP_API_KEY가 .env.example의 예시 값입니다. 무작위 문자열로 바꾸세요. {_KEY_HINT}"
            )
        if len(key) < _MIN_API_KEY_LENGTH:
            raise ValueError(
                f"MCP_API_KEY는 {_MIN_API_KEY_LENGTH}자 이상이어야 합니다. {_KEY_HINT}"
            )
        return v

    @field_validator("mcp_log_level", mode="before")
    @classmethod
    def _upper(cls, v: object) -> object:
        # info처럼 소문자로 적어도 받아 준다.
        return v.strip().upper() if isinstance(v, str) else v

    @field_validator("mcp_path")
    @classmethod
    def _path(cls, v: str) -> str:
        # /health는 인증 없이 여는 경로라 MCP 경로와 겹치면 안 된다.
        if not v.startswith("/") or v == "/health":
            raise ValueError("MCP_PATH는 /로 시작해야 하고 /health일 수 없습니다")
        return v

    @property
    def allowed_hosts(self) -> list[str]:
        """쉼표로 구분된 문자열을 목록으로 바꾼다."""
        return [h.strip() for h in self.mcp_allowed_hosts.split(",") if h.strip()]


class Limits(BaseModel):
    """응답 크기와 인자 범위의 상한.

    사용자가 명시적으로 승인하지 않은 권장값이라 바꾸기 쉽게 한곳에 모았다.
    값을 바꾸면 도구 설명과 검증이 함께 따라간다.
    """

    model_config = {"frozen": True}

    preview_chars: int = 200  # search_messages의 미리보기 길이
    search_limit_default: int = 20  # 계정당 기본 건수
    search_limit_max: int = 50  # 계정당 최대 건수
    # 검색 한 번에 헤더를 훑어볼 최대 메일 수. 조건이 까다로워 결과가 적어도 응답 시간을
    # 묶어 두기 위해서다. 넘으면 다음 커서로 이어 간다.
    search_scan_max: int = 500
    get_messages_max_ids: int = 10  # get_messages 한 번에 받을 수 있는 메일 수
    # move_messages·trash_messages 한 번에 옮길 수 있는 메일 수. 잘못된 지시 한 번의 피해를 묶는다.
    move_max_ids: int = 10
    body_chars_default: int = 8000  # 메일 한 통당 본문 기본 상한
    body_chars_min: int = 500
    body_chars_max: int = 50000
    # 첨부 이미지 한 개의 최대 크기(바이트). base64로 바뀌면 1.33배가 되어 응답에 실린다.
    attachment_max_bytes: int = 5 * 1024 * 1024
    # read_attachment가 첨부 문서에서 글자를 뽑을 때의 상한. 외부인이 보낸 파일이라
    # 처리량을 묶어 둔다. 쪽·셀·글자·시간 상한에 걸리면 거기까지 뽑은 글자만 돌려주고,
    # 풀린 크기 상한(xlsx는 zip이라 압축 폭탄 대비)에 걸리면 too_large 오류다.
    attachment_max_pages: int = 300  # PDF 쪽 수
    attachment_max_cells: int = 200_000  # 엑셀 셀 수(모든 시트 합)
    attachment_unzipped_max_bytes: int = 50 * 1024 * 1024  # xlsx를 풀었을 때 크기
    attachment_text_max_chars: int = 1_000_000  # 뽑는 글자 수. 응답은 max_chars씩 나눠 준다
    attachment_seconds: float = 20.0  # 글자 뽑기 처리 시간
