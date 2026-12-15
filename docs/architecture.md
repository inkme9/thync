# 아키텍처

[문서 목차](README.md) · [프로젝트 소개](../README.md)

thync는 Python 로컬 서버와 TypeScript 웹 화면으로 나뉩니다. Python은 표준 라이브러리만 사용하고, 화면은 esbuild로 한 파일에 묶습니다. 화면은 `GET /graph.json`으로 그래프를 읽고, 이름 변경·카드 편집·PR 위임은 별도 POST 요청으로 보냅니다.

출처별 데이터를 같은 그래프 형식으로 바꾸므로, 기존 스키마 안에서 출처를 바꾸거나 추가하면 화면을 그대로 사용할 수 있습니다. 같은 데이터 인터페이스를 Chrome 확장 같은 다른 화면에서도 사용할 수 있습니다.

## 이 문서에서 찾기

- [데이터 흐름](#데이터-흐름)
- [작업 단위](#작업-단위), [활동 출처](#활동-출처last_at), [진행 중 판정](#진행-중live)
- [서버 모듈](#서버-thync)
- [화면 모듈](#화면-websrc)
- [그래프 조회 API](#get-graphjson-schema-1), [쓰기 API](#쓰기-요청)
- [출처 추가](#출처를-더하려면), [외부 렌더러](#brain-atlas)

## 데이터 흐름

```mermaid
flowchart TD
    Claude["Claude Code·Codex 세션 로그: 선택"] --> Graph["graph.build_graph()"]
    GitHub["GitHub: 계정별 gh 조회(백그라운드)"] --> Graph
    Jira["Jira API → jira.json"] --> Graph
    Notion["Notion 검색 API와 캐시"] --> Graph
    Obsidian["Obsidian vault 폴더: 선택"] --> Graph
    Store["names.json · cards/*.md"] --> Graph
    Graph --> Model["model.think() · mark_live()"]
    Model --> Board["board.build_board()"]
    Board --> API["GET /graph.json"]
    API --> Main["web/src/main.ts: 2초마다 조회"]
    Main --> Layout["layout.ts · renderer.ts: 뇌 그래프"]
    Main --> Views["panel.ts · board.ts · live.ts · detail.ts"]
    Main --> Write["POST /rename · /board · /reflex · /answer"]
    Write --> Store
    Write --> Reflex["reflex.py: PR 위임"]
```

설정과 저장 파일은 기본 `~/.thync/`에 둡니다. 세션 로그는 `~/.claude/projects/`(Claude Code)와 `~/.codex/sessions/`(Codex) 아래의 JSONL 파일에서 읽습니다. 외부 수집 주기는 [설정 안내](configuration.md#수집-주기와-범위)에 정리했습니다.

## 작업 단위

활동의 출처(세션, 커밋, 배정된 티켓, Notion 페이지, Obsidian 노트)는 하나의 작업 단위에 속합니다. 순서대로 처음 일치하는 기준을 적용합니다.

1. 브랜치 이름, 세션 제목, 커밋 메시지, 페이지 제목, 노트 제목에 Jira 키가 있으면: 티켓에 에픽이 있으면 에픽(`epic:KEY`), 없으면 티켓(`jira:KEY`)
2. 기본 브랜치가 아니면: 브랜치(`branch:<repo>:<branch>`)
3. 저장소 폴더나 기본 브랜치 커밋이면: 저장소(`repo:<repo>`)
4. 그 밖: 세션 하나(`session:<id>`), Notion 페이지 하나(`notion:<id>`), Obsidian 노트 하나(`obsidian:<vault>:<경로>`)

제목·메시지 속 대문자 키(`ABC-123`)는 같은 접두어가 브랜치 이름이나 배정된 티켓에 나올 때만 Jira 키로 봅니다.

Obsidian 노트 본문의 Jira 키는 작업 단위를 정하지 않고 티켓과 연결만 합니다. 노트는 다른 출처를 모두 넣은 뒤에 처리하므로, 이미 있는 티켓과 PR 노드의 종류와 프로필은 노트 때문에 바뀌지 않습니다. 본문에만 나온 티켓은 노트의 작업 단위에 그리되 `detail.mention`으로 표시하고, 칸반은 이 티켓의 상태를 카드에 반영하지 않습니다. 노트 제목의 Jira 키는 다른 출처의 제목처럼 작업 단위를 만들므로, 같은 키를 가진 리뷰 요청은 위 규칙대로 그 단위로 들어갑니다. 근거는 [Obsidian vault 출처 설계](design/obsidian-source.md)에 있습니다.

## 활동 출처(`last_at`)

`detail.last_at`이 있는 노드가 활동 출처입니다. 세션 로그를 읽는 모드에서는 세션과, 세션 없이 최근 10분(`LIVE_FILE_SEC`) 안에 직접 고친 Obsidian 노트만 `last_at`을 가집니다. 아래 다른 출처의 시각은 세션 로그를 읽지 않을 때 작업공간 경쟁에 사용합니다. `model.think()`는 활동 출처 중 작업공간에 포함할 항목을 선택하고, 나머지 노드는 출처에서 퍼진 활성으로 밝기가 정해집니다.

| 출처 | 노드 | `last_at` |
| --- | --- | --- |
| Claude Code·Codex 세션 | `session:<id>` | 마지막 프롬프트 |
| 기본 브랜치가 아닌 브랜치의 커밋·push | `branch:<repo>:<branch>` | 마지막 push |
| 기본 브랜치 커밋 | 메시지의 Jira 티켓, 없으면 `repo:<repo>` | 커밋 시각 |
| 나에게 배정된 티켓 | `jira:<KEY>` | 티켓 `updated` |
| Notion 페이지 | `notion:<id>` | `last_edited_time` |
| Obsidian 노트 | `obsidian:<vault>:<경로>` | 파일 수정 시각 |

백그라운드(`running`)는 Claude가 일하는데 내가 입력하지 않는 세션, 또는 진행 중인 내 티켓 가운데 작업공간 단위에 들지 못한 것입니다. 세션이 고치고 있는 Obsidian 노트는 활동 출처가 아니어도 그 세션의 `focus`나 `running` 역할을 함께 받습니다([Obsidian vault 출처](design/obsidian-source.md)).

리뷰 요청과 내 PR은 제목의 Jira 키가 가리키는 작업 단위로 들어가고, 없으면 `review`, `sent` 묶음에 모입니다. 저장소 자체가 작업 단위가 아닌 저장소와 작업 단위가 정해지지 않은 노드는 `common`이 됩니다. `common` 노드는 패널 목록에 넣지 않습니다. 뇌에는 `common` 가운데 저장소만 올리고, 이어진 노드들의 가운데에 놓아 여러 단위가 함께 쓰는 저장소가 단위 사이를 잇게 합니다. 뇌에 이어진 노드가 없는 저장소는 그리지 않습니다.

## 진행 중(live)

집중·백그라운드 작업, 최근 24시간 안에 활동한 출처, 열린 리뷰 요청, 리뷰를 기다리는 내 PR이 기준 노드입니다. 기준 노드와 바로 이어진 노드도 진행 중입니다. 다만 Jira 상태가 할 일이나 완료인 티켓과, 활동 출처(세션·브랜치·티켓·페이지·노트)는 이어져 있어도 제외합니다. 활동 출처는 최근 24시간 안에 활동했을 때만 진행 중입니다. 화면은 기본으로 진행 중인 것만 뇌에 올립니다. **진행 중인 작업과 이어진 것도 보기**를 켜면 화면이 선택한 탭의 진행 중인 노드와 바로 이어진 노드를 더 올립니다. 이 단계에서는 위의 두 제외 규칙을 적용하지 않으므로, 할 일·완료 상태의 Jira 티켓과 최근 24시간 안에 활동하지 않은 출처도 이어져 있으면 올라옵니다. **지난 작업도 보기**를 켜면 기간 안의 노드를 모두 올립니다.

## 서버 (`thync/`)

| 파일 | 하는 일 |
| --- | --- |
| `__main__.py` | `python3 -m thync` 진입점 |
| `config.py` | 경로(`THYNC_HOME`), `config.json` 읽기, 출처 선택(`SOURCES`), PR 맡기기 가능 여부(`HANDOFF`), 시간 창과 모델 상수 |
| `util.py` | 시각 변환, JSON 읽기·원자적 쓰기, Obsidian Kanban 보드 파일 판정(`is_kanban`)과 보드 카드 id의 접두어(`BOARD_CARD`) |
| `store.py` | `~/.thync`의 파일: 토큰, 바꾼 이름, 칸반 카드(Markdown), 맡긴 일 기록. 카드 폴더의 Kanban 보드 파일과 UTF-8이 아닌 파일은 카드로 읽지 않고 덮어쓰지도 않습니다 |
| `sources/claude_code.py` | Claude Code 세션 로그를 새로 붙은 줄만 이어 읽습니다. Codex 로그도 같은 방식으로 읽습니다 |
| `sources/codex.py` | Codex 세션 로그의 한 줄을 해석합니다. 사용자가 친 글은 프롬프트, 도구 호출은 활동으로 기록합니다. Codex가 메시지에 넣은 문맥은 프롬프트로 세지 않습니다. 규칙은 [Codex 세션의 프롬프트 읽기](design/codex-prompts.md)에 있습니다 |
| `sources/github.py` | `gh`로 리뷰 요청, 내 PR, 내 커밋을 조회합니다. 커밋은 `search/commits`(`author:@me`, 기본 브랜치만 검색 대상)와 내 PushEvent(브랜치별 마지막 push, 그 head 커밋 메시지)를 합치며, 세션 로그를 읽지 않을 때만 조회합니다. `mien_profiles`가 있으면 GitHub 계정이 있는 프로필마다 `mien exec`로 받아 메모리에 1시간 보관한 그 프로필의 토큰으로 `gh`를 불러 조회해 PR 주소 기준으로 합치고, PR마다 그 PR을 지금 목록에 올린 계정(리뷰 요청이 내 PR보다 먼저)을 기억합니다. 조회는 백그라운드 스레드만 120초마다 계정들을 동시에 하고, 요청은 마지막 결과만 읽습니다. 스레드가 없는 MCP 서버는 데이터가 120초보다 오래됐을 때 호출 안에서 조회합니다 |
| `sources/jira.py` | `jira.json`의 티켓 요약과 에픽, 브랜치·제목에서 Jira 키 찾기. 설정하면 백그라운드 스레드가 그래프에 나온 키와 나에게 배정된 티켓(`/rest/api/3/search/jql`)을 Jira REST API로 받아 `jira.json`을 갱신하고, 배정된 티켓에 `mine: true`를 기록합니다 |
| `sources/remote.py` | 다른 서버의 세션(`remotes` 설정). 서버마다 SSH 터널을 하나 열어 두고, 그 서버 thync 의 `/sessions.json`을 1.5초마다 읽어 이 서버의 세션 옆에 놓습니다. 바뀌지 않은 응답은 ETag 로 건너뜁니다. 터널이 끊기면 최대 30초 간격으로 다시 엽니다 |
| `export.py` | `GET /sessions.json`. 이 서버의 세션을 그래프가 읽는 만큼만 잘라 내보냅니다. 프로필·저장소·PR 위임 여부·답할 수 있는 질문인지처럼 이 서버만 아는 값을 여기서 정합니다 |
| `sources/notion.py` | Notion API `POST /v1/search`로 최근에 고친 페이지를 받습니다. 토큰이 있을 때 백그라운드 스레드가 1분마다 갱신을 시도하고 결과를 기본 120초 동안 재사용합니다 |
| `sources/obsidian.py` | 설정한 vault 폴더에서 최근에 고친 `.md` 파일을 찾아 제목과 본문의 링크·태그·Jira 키·PR 주소를 뽑습니다. 서버에서는 백그라운드 스레드가 훑고, 요청은 마지막 결과만 읽습니다. `obsidian_board`의 Kanban 보드 파일은 노트로 읽지 않고, `board_cards()`가 요청 때 읽어 읽기 전용 카드로 돌려줍니다([설계](design/obsidian-board.md)) |
| `graph.py` | 출처를 모아 노드·연결·작업 단위·활동 목록을 만듭니다 |
| `model.py` | 연구에서 가져온 규칙으로 밝기, 상태, 작업공간, 진행 중 여부를 정합니다 ([brain-model.md](brain-model.md)) |
| `board.py` | 칸반 카드와 자동 칸을 계산하고, 카드 파일에 사용자가 지정한 값을 최종 카드에 적용합니다. 파일 저장은 `store.py`가 맡습니다. 끝에 Obsidian Kanban 보드의 읽기 전용 카드를 더합니다 |
| `reflex.py` | PR을 Concord 작업으로 맡깁니다. 로컬 클론, mien 프로필, `gh` 계정, PR 작성자를 확인하고(`plan_reflex`), tmux에서 Claude Code로 `review-until-approve`(남의 PR)나 `pr-to-merge`(내 PR)를 시작합니다([설계](design/review-handoff.md)) |
| `server.py` | HTTP 처리, 토큰 확인, 화면 파일 제공 |
| `mcp.py` | 표준 입출력 MCP 서버. `thync_now` 도구로 패널과 '맡긴 일' 목록을 짧은 글로 반환합니다 |
| `hook.py` | Claude Code SessionStart hook. 실행 중인 서버의 그래프를 세션 폴더의 프로필로 줄여 세션 맥락에 넣는다 |
| `ask.py` | Claude Code PreToolUse hook(AskUserQuestion). 질문을 잡아 두고 서버에서 화면의 답을 받아 `updatedInput.answers`로 돌려준다. 서버 쪽에는 hook 이 기다리는 질문과 아직 가져가지 않은 답을 메모리에 둔다 |

## 화면 (`web/src/`)

| 파일 | 하는 일 |
| --- | --- |
| `main.ts` | 진입점. 2초마다 `/graph.json`을 가져와 `apply()`로 다시 그립니다. 탭·기간 조작 |
| `state.ts` | 공유 상태(데이터, 그래프, 탭, 기간)와 localStorage 기억 |
| `api.ts` | 토큰을 붙인 요청. 주소의 `#t=`나 화면 위쪽 입력 칸에서 받은 토큰을 저장합니다 |
| `types.ts` | `/graph.json`의 타입 |
| `style.ts` | 색과 짧은 글자 도우미 |
| `layout.ts` | 작업 단위를 집중도 단계별 자리에 놓고, 노드 위치와 제목을 만듭니다 |
| `renderer.ts` | brain-atlas 렌더러를 상속해 신호 연쇄, 터뜨리기, 척수에 놓기를 더합니다 |
| `panel.ts` | 오른쪽 패널 목록과 상단 상태 줄 |
| `board.ts` | 칸반: 끌어 옮기기, 그 자리 편집, 보기 모드, 높이 조절 손잡이, 카드 추가 |
| `detail.ts` | 상세 모달과 이름 바꾸기 |
| `reflex.ts` | Claude에게 맡기기 확인 창 |
| `live.ts` | 실시간 활동 목록, 점화·두드러짐·되짚기 반응 |

브라우저에 저장하는 값(`localStorage`의 `thync.*`)은 토큰, 탭, 기간, 지난 작업 보기, 이어진 것 보기, 보기 모드, 칸반 높이입니다.

## `GET /graph.json` (schema 1)

`X-Thync-Token` 헤더가 필요합니다. `?days=1..30`으로 기간을 선택합니다(기본 7).

| 필드 | 내용 |
| --- | --- |
| `schema` | 형식 버전. 지금은 1 |
| `generated` | 만든 시각 (초) |
| `days` | 기간 (일) |
| `focus_level` | 몰입 정도 0..1 |
| `handoff` | PR을 Claude에게 맡길 수 있는지 (`claude` CLI가 있고 `sources`에 `claude_code`가 있을 때 `true`). `false`면 화면이 '맡긴 일' 칸을 숨깁니다 |
| `units[]` | 작업 단위: `id`, `name`, `auto_name`, `title`(세션 모드에서는 가장 최근 세션 제목, 세션이 없는 단위는 자기 활동의 제목), `profile`, `sessions`, `keys`, `working`, `count`, `updated`, `glow` |
| `nodes[]` | `id`, `name`, `kind`, `profile`, `glow`, `status`(`active`·`dormantRelevant`·`archived`), `roles`(`focus`·`running`·`review`·`sent`), `detail`(아래) |
| `edges[]` | 노드 id 두 개 |
| `hosts[]` | `remotes`에 적은 다른 서버의 상태: `name`, `ok`, `error`(연결되지 않은 이유), `seen`(마지막으로 받은 시각, 초). 없으면 빈 목록 |
| `received[]` | 내 PR 에 다른 사람이 남긴 리뷰(리뷰어마다 가장 최근 것), 최신순 최대 30개: `pr`(PR 노드 id), `author`, `state`, `at`, `text`(본문 앞 300자) |
| `activity[]` | 최근 활동(세션 로그를 읽으면 30분, 아니면 24시간): `at`, `kind`(`prompt`·`tool`·`commit`·`jira`·`notion`·`obsidian`), `text`, `session`(활동한 노드 id), `title`, `profile`, `host`(다른 서버의 세션이면 그 이름) |
| `board[]` | 칸반 카드: `id`, `title`, `sub`, `column`, `auto_column`, `moved`, `note`, `file`, `profile`, `updated`, `focus`, `tags`. Obsidian Kanban 보드에서 읽은 카드는 `id`가 `obsidian-card:`로 시작하고 `readonly`가 `true`이며 `url`(보드를 여는 `obsidian://` 주소)이 있습니다. 서버는 이 id에 대한 `POST /board`와 `POST /rename`을 400으로 거부합니다 |

### 노드 종류

`nodes[].kind`는 brain-atlas의 노드 종류를 빌려 사용합니다.

| `kind` | thync에서의 의미 |
| --- | --- |
| `workThread` | Claude Code·Codex 세션. `detail.source`로 구분합니다(`claude_code`, `codex`) |
| `repo` | 저장소 |
| `tool` | 브랜치 |
| `project` | Jira 티켓 |
| `source` | PR |
| `incident` | 나에게 온 리뷰 요청 |
| `dailyNote` | 파일, Notion 페이지 또는 Obsidian 노트 |
| `concept` | Obsidian 노트 두 개 이상이 함께 가진 태그 |

### 노드 상세 정보

`nodes[].detail`은 노드에 따라 필요한 키만 포함합니다.

| 키 | 의미 |
| --- | --- |
| `unit` | 작업 단위 ID |
| `live` | 진행 중 판정 |
| `act` | 활성 정도, 0~1 |
| `kind_label`, `text` | 종류 표시와 설명 |
| `mention` | Obsidian 노트 본문에만 나온 Jira 티켓이면 `true`. 노트의 작업 단위에 그리지만 칸반 카드의 칸과 꼬리표에는 반영하지 않습니다 |
| `url` | 관련 항목 링크 |
| `repo`, `branch`, `cwd` | 저장소·브랜치·작업 폴더 |
| `host` | 세션과 파일이 있는 서버 이름(`remotes`의 `name`). 이 서버의 것이면 빈 문자열. 다른 서버의 파일 노드 id 는 `file:<host>:<경로>`입니다 |
| `updated`, `last_at` | 갱신 시각과 활동 출처의 마지막 활동 시각(초) |
| `claude_working`, `subagents` | Claude 작업 여부와 하위 에이전트 수 |
| `reflex` | 맡긴 PR 주소 |
| `waiting` | 세션이 나에게 묻고 아직 답을 받지 못한 질문(24시간 안): `id`, `at`, `tool`(`AskUserQuestion`·`ExitPlanMode`·`request_user_input`), `questions[]`(`question`, `options[]`, 계획이면 `detail`). 답하면 사라집니다 |
| `review_state`, `reviewers`, `author` | 리뷰 상태·리뷰어·작성자 |
| `jira_status` | Jira 상태 |
| `edited_by` | Obsidian 노트를 최근 1시간 안에 고친 이 컴퓨터의 세션 이름(바꾼 이름이 있으면 그 이름). 여러 개면 줄을 바꿔 적습니다 |
| `auto_name` | 사용자가 바꾸기 전 자동 이름 |

## `GET /reviews?url=<PR 주소>`

내 PR 의 상세 창을 열 때 화면이 한 번 부릅니다. `X-Thync-Token`이 필요하고, 주소는 `https://github.com/<owner>/<repo>/pull/<번호>` 형식만 받습니다. `gh` GraphQL 한 번으로 그 PR 의 리뷰와 코멘트 스레드를 가져와 1분 동안 재사용합니다. `mien_profiles`가 있으면 그 PR을 목록에 올린 계정의 토큰으로 조회합니다. 어느 계정도 올리지 않은 PR은 응답한 첫 계정으로 읽습니다.

| 필드 | 내용 |
| --- | --- |
| `reviews[]` | 다른 사람이 남긴 리뷰, 최신순: `author`, `state`(`APPROVED`·`CHANGES_REQUESTED`·`COMMENTED`·`DISMISSED`), `body`, `at`, `url`. 내 리뷰와 본문 없는 코멘트는 뺍니다 |
| `threads[]` | 코멘트 스레드, 해결 안 된 것 먼저: `path`, `line`, `resolved`, `outdated`, `comments[]`(`author`, `body`, `at`, `url`) |

본문의 HTML 주석(`<!-- ... -->`)은 봇이 숨겨 둔 표시라 지웁니다. 화면은 본문을 HTML 로 해석하지 않고 글자 그대로 보여 줍니다. GitHub 에서 가져오지 못하면 `502`, 주소 형식이 틀리면 `400`입니다.

## 쓰기 요청

모두 `X-Thync-Token`이 필요하고 JSON 객체 본문을 받습니다. 아래 `?` 표시는 선택 필드입니다.

| 요청 | 본문 | 하는 일 |
| --- | --- | --- |
| `POST /rename` | `{id, name}` | 노드 이름을 바꿉니다. 빈 이름이면 원래 이름으로 |
| `GET /answer?id=` | 없음 | 질문 hook 이 1초마다 묻습니다. 화면에서 고른 답이 있으면 `200`과 질문 순서대로 된 답 목록, 없으면 `204`. 이 요청이 5초 안에 있었던 질문만 노드의 `waiting.answerable`이 `true`가 됩니다 |
| `GET /status.json` | 없음 | 데스크톱 구름([desktop.md](desktop.md))이 2초마다 읽습니다. `waiting[]`(`session`, `title`, `host`, `question`, `answerable`), `running`, `working`, `focus`, `reviews`, `sessions[]`(`session`, `title`, `host`, `state`: `working`·`waiting`·`ended`·`stalled`, `background`, `source` (`claude_code`, `codex`, or empty if unavailable)), `hosts[]` |
| `POST /ask` | `{id, session, questions[]}` | 질문 hook 이 잡아 둔 질문을 알립니다. Claude Code 는 hook 이 끝난 뒤에야 질문을 세션 로그에 적으므로, 기다리는 동안에는 이 알림으로 그 세션의 `waiting`을 채웁니다. hook 이 5초 넘게 묻지 않거나 답을 가져가면 사라집니다 |
| `POST /answer` | `{id, answers[]}` | 화면에서 고른 답을 hook 에 넘깁니다. hook 이 기다리지 않는 질문이면 `409` |
| `POST /board` | `{id, column?, title?, note?, reset?}` 또는 `{new: true, title, column?, profile?}` | 카드 파일을 고치거나 새 카드를 만듭니다 |
| `POST /reflex` | `{id \| node, check: true}` 또는 `{id \| node, plan}` | `check`는 실행할 계획(`plan`)을 돌려주고 아무것도 시작하지 않습니다. `plan`을 보내면 다시 확인하고, 계정·프로필·작업이 같을 때만 시작합니다. `reflex_host`가 있으면 노드를 그 서버로 한 번 넘기고, 넘겨받은 서버는 `node`를 그대로 씁니다 |
| `GET /sessions.json?days=` | 없음 | 다른 서버의 허브가 1.5초마다 읽습니다. `sessions[]`(세션 하나에 `id`, `source`, `cwd`, `branch`, `title`, `ai_title`, `prompts`(첫 프롬프트, 최근 집중 창 안의 프롬프트, 마지막 프롬프트), `prs`, `files`(최근 1시간), `events`(최근 활동 창), `web_url`(Remote Control 이 연결된 세션의 claude.ai 주소), `claude_turn`, `waiting`, `last_at`, `last`, `subs`, `profile`, `repo`, `reflex`, `answerable`)과 `reflexes`(이 서버가 실행하는 PR 위임과 `alive`(tmux 세션 있음), `exit`(종료 코드)). `ETag`가 같으면 `304`, `Accept-Encoding: gzip`이면 압축합니다 |

허브가 다른 서버로 넘기는 요청(`/answer`, `/reflex`)에는 `X-Thync-Forwarded: 1`이 붙고, 받은 서버는 그 요청을 다시 넘기지 않습니다. 다른 서버 세션의 질문에 대한 `POST /answer`는 그 서버로 넘어가, 그 서버의 질문 hook 이 답을 가져갑니다.

`/rename`과 `/board` 성공 응답은 본문 없는 `204`입니다. `/reflex`는 HTTP 상태와 함께 `{"message": "..."}`를 돌려주며, 시작 성공은 `202`, 이미 실행 중이면 `409`, 위임 기능이 꺼져 있으면 `503`입니다. 토큰이 없거나 틀리면 `401`, `Host`가 로컬 호스트도 `*.ts.net`도 아니면 `403`을 반환합니다.

카드의 일반 `column` 값은 `todo`, `doing`, `done`입니다. Claude가 혼자 일하는 작업도 `doing`에 들어갑니다. `reflex`는 PR 위임 결과에서 생성되며 `/board`로 직접 지정할 수 없습니다. `waiting`(선택 대기)은 작업 단위의 세션이 내 답을 기다릴 때 자동으로 정해지고, 직접 지정한 칸보다 우선합니다. 답하면 원래 칸으로 돌아갑니다. `reset: true`는 수동으로 지정한 칸을 해제합니다. 카드 파일 형식은 [사용법](usage.md#칸반-카드-파일), PR 위임의 동작과 권한은 [위임 안내](handoff.md)에 있습니다.

## 출처를 더하려면

`thync/sources/`에 모듈을 하나 더하고, `graph.build_graph()`에서 그 결과를 `node()`와 `edge()`로 넣습니다. 노드에 `detail.unit`을 주면 그 작업 단위에 모이고, `roles`를 주면 색과 패널 목록이 반영됩니다. 화면은 고치지 않아도 됩니다.

화면 코드에서 DOM 없이 판정할 수 있는 부분(`web/src/link.ts`, `web/src/card.ts`)은 `web/test/`의 테스트로 확인합니다. `npm test`가 Node의 내장 테스트 실행기로 돌립니다.

## brain-atlas

`vendor/brain-atlas/`는 [colorpulse6/brain-atlas](https://github.com/colorpulse6/brain-atlas)의 Canvas2D 렌더러를 가져온 것입니다. 수정 지점은 `thync:` 주석으로 표시했습니다. 기준 커밋, 가져오지 않은 파일, 수정 내역과 라이선스는 [외부 코드 안내](../vendor/brain-atlas/README.md)에 있습니다.
