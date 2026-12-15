# multi-imap-mcp

공식 MCP 커넥터가 없는 여러 IMAP 메일 계정(카카오·네이버·다음 등)을 **원격 MCP 서버 하나**로 묶어, AI 에이전트가 내 메일을 읽을 수 있게 해주는 서버입니다.

> 개발 초기입니다. 지금은 계정 접속 확인 도구(`list_accounts`)만 있고, 메일 조회 도구는 아직 없습니다.

## 무엇을 해결하나

- 카카오메일처럼 공식 MCP 커넥터가 없는 메일도 IMAP만 지원하면 연결할 수 있습니다.
- 내 PC가 아니라 클라우드에서 실행되므로, PC가 꺼져 있어도 예약 작업이 메일을 읽습니다.
- 내 계정으로 직접 띄우므로 메일 비밀번호를 제3자 서비스에 맡기지 않습니다.

## 동작 방식

```
AI 에이전트 ──HTTPS──▶ multi-imap-mcp ──IMAP(SSL)──▶ 카카오 · 네이버 · 다음 · 회사 메일
```

이 서버는 메일에 접근하는 통로만 제공합니다. 가져온 메일로 무엇을 할지는 AI와 사용자가 정합니다.

## 특징

- **다중 계정**: 계정을 추가해도 코드를 고치지 않습니다.
- **무상태**: DB가 없고 메일 내용을 저장하지 않습니다.
- **비밀번호는 서버 밖으로 나가지 않음**: 에이전트에는 서버 주소와 접근 토큰만 전달됩니다.
- **읽기 전용 지향**: 메일을 보내거나 지우지 않습니다.

## 실행

설정은 모두 환경변수로 합니다. [.env.example](.env.example)을 `.env`로 복사해 값을 채웁니다. 메일 비밀번호에는 반드시 각 서비스에서 발급한 **앱 비밀번호**를 씁니다.

| 변수 | 필수 | 설명 |
|---|---|---|
| `MCP_API_KEY` | ✓ | 서버 접근 토큰. 24자 이상 |
| `IMAP_<N>_HOST` | ✓ | IMAP 서버 주소 (예: `imap.kakao.com`) |
| `IMAP_<N>_USER` | ✓ | 메일 주소 |
| `IMAP_<N>_PASS` | ✓ | 앱 비밀번호 |
| `IMAP_<N>_NAME` | | 계정 별칭 (기본 `account_<N>`) |
| `IMAP_<N>_PORT` | | 기본 `993` |
| `MCP_PATH` | | MCP 경로 (기본 `/mcp`) |
| `MCP_ALLOWED_HOSTS` | | 허용할 Host 헤더 목록(쉼표 구분). 비우면 제한하지 않음 |
| `PORT` | | 기본 `8000` |

계정을 추가하려면 `IMAP_2_*`처럼 번호를 늘리고 재시작합니다.

```bash
# Docker
docker compose up -d --build

# 로컬 개발
uv sync
uv run multi-imap-mcp
```

Render는 [render.yaml](render.yaml)로 배포합니다.

### 연결

- MCP 주소: `https://<서버 주소>/mcp`
- 요청 헤더: `Authorization: Bearer <MCP_API_KEY>`
- 상태 확인: `GET /health` (인증 없음)

## 개발

```bash
uv run pytest
uv run ruff check .
```
