# llm-assemble

**Subscription-aware CLI subagent spawner & isolated multi-model assembly skill** for Claude Code, OpenAI Codex, Google Gemini CLI, and Google Antigravity (`agy`).

어떤 AI 코딩 에이전트(Claude Code, Codex, Gemini CLI, Antigravity)를 메인으로 쓰든, 사용자가 보유한 **구독(OAuth 정액제)과 종량제 API 요금제**에 맞춰 서브에이전트를 자동 배정하고, 작업 무게에 따라 **초경량 CLI 플래그 호출(`call`)** 과 **워크트리 격리 멀티모델 조립(`run` + `gate`)** 두 경로로 나누어 실행하는 제로 의존성(Python 3.10+ 표준 라이브러리) 스킬입니다.

---

## 왜 두 가지 경로로 나누었는가

멀티 에이전트를 실제로 운영해 보면 요구가 크게 두 갈래로 갈립니다.

1. **요금제에 맞춘 간편한 서브에이전트 스폰 (`--backend auto`, `--billing subscription-first`)**
   - 주체가 제미나이, 지피티(Codex), 클로드 중 어디든 현재 환경에 설치·로그인된 CLI와 요금제 유형(OAuth 구독인지, 종량제 API 키인지)을 자동으로 판별합니다.
   - 구독 로그인된 런타임을 최우선으로 배정하며, 셸에 API 키 환경변수(`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`)가 함께 설정되어 구독 대신 API 요금이 나가는 사고를 막기 위해 구독 모드 실행 시 해당 환경변수를 자식 프로세스에서 자동 제거합니다.
   - 종량제 API 런타임은 해당 패밀리의 구독이 없을 때 또는 `--allow-api` / `--max-budget-usd`를 명시했을 때만 폴백합니다.

2. **무거운 샌드박스 워커 대신, 빠른 CLI 플래그 주입 경량 호출 (`call`) vs 격리 조립 (`run` + `gate`)**
   - 단순 리뷰, 교차 검증, 단일 파일 수정, 구조화 JSON 추출까지 매번 `git worktree`를 복제하고 전체 파일 SHA-256 스냅샷을 찍으면 느리고 번거롭습니다.
   - **1단계 경량 경로 (`assemble.py call`)**: 워크트리 생성과 전체 해시 스캔, 6-필드 패킷 파일 없이 각 CLI의 무상태·권한 제어 플래그(`--ephemeral`, `--no-session-persistence`, `--permission-mode dontAsk`, `--approval-mode plan`, `--sandbox`)만 주입해 밀리초 단위 오버헤드로 서브에이전트를 호출합니다.
   - **2단계 격리 조립 경로 (`assemble.py run` + `gate`)**: 다중 파일 병렬 구현이나 고위험 리팩토링에서는 `git worktree` 격리, SHA-256 `--owned-path` 소유권 검사, 6-필드 작업 패킷 검증, 이종 모델 패밀리 강제 크리틱(`--critic-of`)과 결정론 완료 게이트(`gate`)를 그대로 적용합니다.

---

## 설치 (Install)

외부 Python 패키지가 필요하지 않습니다. 저장소를 복제한 뒤 설치 스크립트를 실행하면 Claude Code, Codex, Gemini CLI, 공용 `.agents` 스킬 폴더에 한 번에 연결됩니다.

```bash
git clone https://github.com/Dominic-DK/llm-assemble.git "$HOME/.agents/skills/llm-assemble"
python3 "$HOME/.agents/skills/llm-assemble/scripts/install.py"
```

특정 CLI에만 설치하거나 심볼릭 링크 대신 복사를 원하면 옵션을 지정합니다.

```bash
python3 "$HOME/.agents/skills/llm-assemble/scripts/install.py" --only claude --only codex
python3 "$HOME/.agents/skills/llm-assemble/scripts/install.py" --copy
```

---

## 빠른 시작 (Quickstart)

### 1. 설치된 CLI와 요금제(구독 vs API) 점검
```bash
python3 "$HOME/.agents/skills/llm-assemble/scripts/assemble.py" doctor
```
비밀값이나 토큰 원문은 절대 읽거나 출력하지 않습니다. 현재 호스트 세션(`host_session`), 각 CLI 버전, `subscription` / `api` / `none` 분류, 그리고 구독을 가리는 API 키 환경변수 경고(`api_env_shadow`)를 JSON으로 출력합니다.

실제 가용 모델까지 검증해 6시간 캐시에 저장하려면 `--probe`를 붙입니다.
```bash
python3 "$HOME/.agents/skills/llm-assemble/scripts/assemble.py" doctor --probe
```

### 2. 자동 라우팅 미리보기 (`route`)
```bash
# 현재 호스트 에이전트와 다른 모델 패밀리를 구독 우선으로 선택
python3 "$HOME/.agents/skills/llm-assemble/scripts/assemble.py" route --different-from host

# 구독 전용(API 과금 원천 차단)으로 쓰기 작업에 적합한 런타임 선택
python3 "$HOME/.agents/skills/llm-assemble/scripts/assemble.py" route --mode write --billing subscription-only
```

### 3. 1단계 — 경량 CLI 서브에이전트 호출 (`call`)
```bash
# 인라인 프롬프트로 현재 호스트와 다른 모델에게 읽기 전용 코드 리뷰 요청
python3 "$HOME/.agents/skills/llm-assemble/scripts/assemble.py" call \
  --backend auto --different-from host --mode read-only --effort medium \
  --workspace "$PWD" \
  --prompt "src/auth.py에서 경쟁 상태 위험 3가지를 파일:줄 번호 근거와 함께 정리해 줘."

# 표준입력(stdin) 파이프 + 사용자 정의 JSON 스키마 출력
git diff main | python3 "$HOME/.agents/skills/llm-assemble/scripts/assemble.py" call \
  --backend auto --different-from host --mode read-only --json \
  --json-schema '{"type":"object","required":["risk","summary"],"properties":{"risk":{"type":"string"},"summary":{"type":"string"}}}'

# 워크트리 복제 없이 CLI 샌드박스 플래그만으로 빠른 수정 실행
python3 "$HOME/.agents/skills/llm-assemble/scripts/assemble.py" call \
  --backend auto --mode write --effort medium \
  --workspace "$PWD" \
  --prompt "src/parser.py에 입력 검증을 추가하고 pytest tests/test_parser.py를 실행해 줘."
```

### 4. 2단계 — 격리 멀티모델 조립 및 교차 크리틱 게이트 (`run` + `gate`)
```bash
# 1) 격리된 git worktree에서 소유 경로만 수정하는 빌더 워커
python3 "$HOME/.agents/skills/llm-assemble/scripts/assemble.py" run \
  --backend auto --mode write --effort high \
  --workspace /abs/path/to/repo \
  --owned-path src/view.tsx --owned-path src/drawer.tsx \
  --prompt-file /tmp/run-01/packet-view.md \
  --context-file /tmp/run-01/sealed-spec.md \
  --output-dir /tmp/run-01/worker-view

# 2) 빌더와 다른 모델 패밀리로 자동 배정되는 읽기 전용 크리틱
python3 "$HOME/.agents/skills/llm-assemble/scripts/assemble.py" run \
  --backend auto --mode read-only --effort high \
  --result-format review-json \
  --critic-of /tmp/run-01/worker-view \
  --workspace /abs/path/to/repo \
  --prompt-file /tmp/run-01/critic.md \
  --output-dir /tmp/run-01/critic

# 3) 빌더가 바꾼 파일을 크리틱이 실제로 읽고 통과 판정했는지 검증
python3 "$HOME/.agents/skills/llm-assemble/scripts/assemble.py" gate \
  --builder /tmp/run-01/worker-view \
  --critic /tmp/run-01/critic
```

---

## 지원 런타임 및 플래그 격리 표

모든 백엔드에는 `LLM_ASSEMBLE_WORKER=1` 환경변수가 주입되므로, 개인 훅(Hook)이 헤드리스 서브에이전트 호출을 감지해 간섭을 피할 수 있습니다.

| 백엔드 | CLI 바이너리 | 구독 인증 감지 | 읽기 전용 플래그 | 쓰기 플래그 |
|---|---|---|---|---|
| `codex-exec` | `codex` | `codex login status` (ChatGPT) | `--ephemeral --ignore-user-config -s read-only` | `-s workspace-write` |
| `claude` | `claude` | `claude auth status` (`oauth_token`) | `--no-session-persistence --permission-mode dontAsk --tools Read,Glob,Grep` | `Edit(./**)` + OS 셸 샌드박스 |
| `gemini` | `gemini` | `$HOME/.gemini/settings.json` / `oauth_creds.json` | `--output-format stream-json --approval-mode plan` | `--approval-mode auto_edit` (선택 `--gemini-sandbox`) |
| `agy` | `agy` | `agy usage` (잔여 쿼터 % 포함) | `--disable-slash-commands --sandbox` + `deny(write_file, mutating_cmds)` | `--mode accept-edits` + `write_file(exec_cwd)` |

---

## 오프라인 단위 테스트

실제 모델 호출이나 과금 없이 가짜(fake) CLI로 전체 격리·소유권·라우팅·게이트 로직을 검증합니다.

```bash
python3 "$HOME/.agents/skills/llm-assemble/scripts/test_assemble.py" -v
```

## License

MIT License — see [LICENSE](LICENSE).
