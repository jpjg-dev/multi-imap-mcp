"""접근 정책: 계정마다 "무엇을"(기능) "어디에"(폴더) 할 수 있는지.

폴더를 다루는 모든 코드(폴더 목록, 검색, id로 가져오기, 첨부 조회)가 이 모듈의
AccessPolicy 하나를 거친다. 검사 지점이 여러 곳에 흩어지면 한 곳을 빠뜨리기 쉽기 때문이다.

정책은 시작할 때 환경변수로만 정해지고, 실행 중에는 바뀌지 않는다.
도구 인자나 도구 호출로 정책을 바꾸는 길을 일부러 만들지 않는다.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from .config import AccountRegistry, ConfigError

# 실제로 동작하는 기능
FEATURE_READ = "read"  # 폴더 목록, 검색, 본문·첨부 조회
FEATURE_MOVE = "move"  # 허용 폴더끼리 이동
# 휴지통으로 보내기. 사용자 눈에는 "삭제"라서 move와 따로 켠다.
# 분류는 시키되 지우는 건 막고 싶은 경우와 그 반대를 모두 표현하기 위해서다.
FEATURE_TRASH = "trash"
# 이름은 정해 두었지만 아직 만들지 않은 기능. 설정에 넣으면 조용히 무시하지 않고 시작을 멈춘다.
_RESERVED_FEATURES = frozenset({"flag"})
_SUPPORTED_FEATURES = frozenset({FEATURE_READ, FEATURE_MOVE, FEATURE_TRASH})
# 기능을 따로 적지 않았을 때의 기본값
_DEFAULT_FEATURES = frozenset({FEATURE_READ})
# 받은편지함은 IMAP 표준에서 대소문자를 가리지 않는 유일한 이름이다(RFC 3501 5.1).
INBOX = "INBOX"
# 폴더를 전부 열겠다는 표시
_ALL_FOLDERS = "*"


class FolderPolicy:
    """계정 하나에서 허용한 폴더 목록.

    이름은 사람이 읽는 형태로 정확히 일치해야 한다. 접두어 일치를 쓰지 않는 이유는
    "프로젝트"를 열었을 때 "프로젝트/비밀"까지 열리는 사고를 막기 위해서다.
    """

    def __init__(self, folders: Iterable[str]) -> None:
        names = [self.canonical(f.strip()) for f in folders if f.strip()]
        # "*"가 하나라도 있으면 전체 허용. 다른 이름과 섞여 있어도 의도는 "전부"다.
        self._all = _ALL_FOLDERS in names
        self._names = frozenset(names or [INBOX])

    @staticmethod
    def canonical(folder: str) -> str:
        """INBOX만 대소문자를 통일한다. 다른 폴더는 서버마다 대소문자를 가릴 수 있어 그대로 둔다."""
        return INBOX if folder.upper() == INBOX else folder

    def allows(self, folder: str) -> bool:
        """이 폴더를 다뤄도 되는지 답한다."""
        return self._all or self.canonical(folder) in self._names


class AccessPolicy:
    """모든 계정의 접근 정책을 들고 있는 단일 판정자."""

    def __init__(
        self, features: Mapping[str, frozenset[str]], folders: Mapping[str, FolderPolicy]
    ) -> None:
        self._features = dict(features)  # 계정 별칭 → 켜진 기능
        self._folders = dict(folders)  # 계정 별칭 → 허용 폴더

    @classmethod
    def from_registry(cls, registry: AccountRegistry, global_allow: str | None) -> AccessPolicy:
        """계정 설정과 MCP_ALLOW 값으로 정책을 만든다. 잘못된 값이면 ConfigError로 시작을 멈춘다."""
        default = cls._parse_features(global_allow, "MCP_ALLOW", _DEFAULT_FEATURES)
        features: dict[str, frozenset[str]] = {}
        folders: dict[str, FolderPolicy] = {}
        for account in registry:
            features[account.name] = cls._parse_features(
                account.allow, f"{account.name} 계정의 ALLOW", default
            )
            folders[account.name] = FolderPolicy((account.folders or INBOX).split(","))
        return cls(features, folders)

    @staticmethod
    def _parse_features(raw: str | None, label: str, default: frozenset[str]) -> frozenset[str]:
        """쉼표로 구분된 기능 목록을 검사한다. 비어 있으면 기본값을 쓴다."""
        values = [v.strip().lower() for v in (raw or "").split(",") if v.strip()]
        if not values:
            return default
        for value in values:
            if value in _RESERVED_FEATURES:
                raise ConfigError(f"{label}: '{value}' 기능은 아직 지원하지 않습니다")
            if value not in _SUPPORTED_FEATURES:
                raise ConfigError(f"{label}: 알 수 없는 값입니다: '{value}'")
        return frozenset(values)

    def enabled(self, feature: str) -> bool:
        """이 기능의 도구를 등록할지. 어느 계정도 켜지 않았다면 도구를 보이지 않게 한다."""
        return any(feature in f for f in self._features.values())

    @property
    def read_enabled(self) -> bool:
        return self.enabled(FEATURE_READ)

    def can(self, account: str, feature: str) -> bool:
        """이 계정에서 이 기능이 켜져 있는지. 모르는 계정은 언제나 거절한다."""
        return feature in self._features.get(account, frozenset())

    def can_read(self, account: str) -> bool:
        """이 계정에서 읽기 기능이 켜져 있는지."""
        return self.can(account, FEATURE_READ)

    def listed(self, account: str, folder: str) -> bool:
        """이 폴더가 계정의 허용 폴더 목록에 있는지. 기능은 따지지 않는다."""
        policy = self._folders.get(account)
        return policy is not None and policy.allows(folder)

    def allows_folder(self, account: str, folder: str) -> bool:
        """이 계정의 이 폴더를 읽어도 되는지."""
        return self.can_read(account) and self.listed(account, folder)
