---
name: llm-assemble
description: >
  Subscription-aware multi-runtime subagent spawner and isolated assembly skill for Claude Code, OpenAI Codex, Google Gemini CLI, and Google Antigravity (agy).
  Provides two explicit tiers in one zero-dependency runner (scripts/assemble.py):
  (1) Tier 1 Fast CLI Dispatch (`assemble.py call`) — zero-worktree, CLI-flag mode-injected subagent calls with inline `--prompt` or stdin, auto-routed by subscription/API plan and host session;
  (2) Tier 2 Isolated Multi-Model Assembly (`assemble.py run` + `gate`) — git worktree isolation, SHA-256 disjoint `--owned-path` enforcement, 6-field task packets, and runner-enforced cross-family adversarial critique.
  Use when the user asks to spawn subagents across Gemini/GPT/Claude according to their subscription or API plan, run lightweight CLI-flag workers, get a cross-model second opinion, or execute high-stakes multi-file refactoring and document assembly ("llm-assemble", "LLM 어셈블", "서브에이전트 스폰", "경량 CLI 워커", "교차 크리틱").
---

# LLM Assemble (v3.0)

`llm-assemble` keeps the **active main agent session (Claude Code, Codex, Gemini CLI, or Antigravity) as the accountable Lead Orchestrator** and dispatches bounded subagents across **OpenAI (`codex-exec`), Anthropic (`claude`), and Google (`gemini` / `agy`)** through one zero-dependency runner (`scripts/assemble.py`).

## Choose the Right Tier First

Pick the lightest tier that guarantees the safety boundary your task actually needs:

| Need | Tier & Command | Startup Overhead | Isolation & Checks |
|---|---|---|---|
| Quick subagent spawn, cross-model second opinion, parallel read-only research, schema extraction, or a fast single-worker edit | **Tier 1: Fast CLI Dispatch** (`assemble.py call`) | Milliseconds (no worktree, no full-repo hash walk, no packet file) | CLI-flag mode injection (`read-only` / `write`, ephemeral session, stripped parent hooks/MCP, API-key shadow stripping) |
| Parallel multi-file edits, strict disjoint ownership across workers, high-stakes refactoring, or mandatory adversarial sign-off | **Tier 2: Isolated Assembly** (`assemble.py run` + `gate`) | Git worktree + pre/post SHA-256 snapshot | 6-field packet check, isolated worktree/copy, `--owned-path` enforcement (`exit 3`), cross-family `--critic-of`, `assemble.py gate` |

---

## Subscription-First Auto-Routing (Works From Any Host Agent)

Run `doctor` or `route` to inspect installed CLIs, detected host session, and billing mode (`subscription` vs `api`) without exposing any secret values:

```bash
python3 "$HOME/.agents/skills/llm-assemble/scripts/assemble.py" doctor
python3 "$HOME/.agents/skills/llm-assemble/scripts/assemble.py" route --different-from host
```

How `--backend auto` routes by default (`--billing subscription-first`):
1. **Subscription (OAuth) first**: prefers flat-rate authenticated runtimes (`claude` OAuth, `codex` ChatGPT login, `gemini` OAuth, `agy` OAuth with remaining quota > 0%).
2. **API-key shadow protection**: if a backend is logged in via subscription AND a pay-per-token API key (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, `GOOGLE_API_KEY`) is also present in the shell environment, `assemble.py` strips the shadowing API key from the child worker environment so it uses the subscription instead of silently billing API credits.
3. **Controlled API fallback**: falls back to an API-billed backend only when no matching subscription runtime exists for the requested family/constraint, or when `--allow-api` / `--max-budget-usd` is explicitly passed. Pass `--billing subscription-only` to forbid API billing completely (`exit 2`, `billing_blocked`).
4. **Host-aware cross-family routing**: `--different-from host` detects the current Lead runtime (`CLAUDECODE`, `CODEX_THREAD_ID`, `GEMINI_CLI`, `ANTIGRAVITY_*`) and dispatches to a different model family automatically.
5. **Cached probe awareness**: `doctor --probe` runs live minimal checks and caches usable models for 6 hours in `$HOME/.cache/llm-assemble/probe_cache.json` (`--no-cache` bypasses it).

---

## Tier 1 — Fast CLI Subagent Dispatch (`assemble.py call`)

Use `call` when you want fast, lightweight CLI-flag subagent execution without worktree ceremony:

```bash
# 1. Auto-route a fast read-only second opinion from a different model family than the current host
python3 "$HOME/.agents/skills/llm-assemble/scripts/assemble.py" call \
  --backend auto --different-from host --mode read-only --effort medium \
  --workspace "$PWD" \
  --prompt "Review src/auth.py for race conditions and return top 3 concrete risks with file:line."

# 2. Pipe context directly via stdin and get structured JSON back
git diff main | python3 "$HOME/.agents/skills/llm-assemble/scripts/assemble.py" call \
  --backend auto --different-from host --mode read-only --json \
  --json-schema '{"type":"object","required":["risk","summary"],"properties":{"risk":{"type":"string"},"summary":{"type":"string"}}}'

# 3. Fast bounded in-place edit using CLI-level sandbox flags (no worktree copy)
python3 "$HOME/.agents/skills/llm-assemble/scripts/assemble.py" call \
  --backend auto --mode write --effort medium \
  --workspace "$PWD" \
  --prompt "Add input validation to src/parser.py and run pytest tests/test_parser.py."
```

Key `call` behaviors:
- `--prompt` (inline), `--prompt-file`, or piped `stdin` are all accepted; 6-field headers are not required.
- `--output-dir` is optional: when omitted, a private `0700` temp directory is created and automatically deleted on exit.
- Default stdout is the clean worker response text (or formatted JSON when `--json-schema` / `--result-format review-json` is set). Pass `--json` to print a full metadata envelope (`backend`, `model`, `billing`, `duration_ms`, `usage`, `response`).
- Pass `--owned-path <path>` to opt into snapshot ownership verification, or `--isolate` to opt into a git worktree for a specific `call`.

---

## Tier 2 — Isolated Multi-Model Assembly (`assemble.py run` + `gate`)

Use `run` + `gate` for high-stakes multi-file engineering, flagship UI/UX overhauls, or dense technical documents where snapshot-enforced ownership and cross-family verification are required.

### Core Invariants (Runner-Enforced)
1. **Lead Accountability**: The Lead owns problem framing, sealed specs, file ownership boundaries, integration, deterministic tests, and visual inspection.
2. **6-Field Self-Contained Task Packet**: External workers start with zero conversation history. Every `run` prompt file must include line-start headers for `Objective`, `Context`, `Workspace`, `Ownership`, `Completion`, and `Return` (`invalid_packet`, exit 2 if missing; `--allow-loose-packet` skips).
3. **Snapshot-Enforced Disjoint Ownership**: Write workers (and `agy` runs) execute inside an isolated `git worktree` (symlinking `node_modules`, `.venv`, `venv` and syncing/protecting `.env*`) or directory copy. Only changes inside `--owned-path` are copied back, and only when the run completes cleanly (`exit 3`, `ownership_violation` otherwise).
4. **Cross-Family Adversarial Critique & Done-Gate**: `--result-format review-json` requires `--critic-of <builder dir>` or `--author-family <openai|anthropic|google|human>`. Same-family critics are refused (`same_family_critic`). `assemble.py gate` passes only when a completed, read-only, different-family critic returns `verdict: pass` with zero blocking findings and verified coverage of every file the builder changed.

### Tier 2 Workflow Commands
```bash
# 0. Preflight (live probe + refresh 6h cache)
python3 "$HOME/.agents/skills/llm-assemble/scripts/assemble.py" doctor --probe

# 1. Bounded write worker in isolated git worktree
python3 "$HOME/.agents/skills/llm-assemble/scripts/assemble.py" run \
  --backend auto --mode write --effort high \
  --workspace /abs/path/to/repo \
  --owned-path src/view.tsx --owned-path src/drawer.tsx \
  --prompt-file /tmp/run-01/packet-view.md \
  --context-file /tmp/run-01/sealed-spec.md \
  --output-dir /tmp/run-01/worker-view \
  --ledger /tmp/run-01/ledger.jsonl

# 2. Cross-family read-only critic (auto-picks a different family than the builder)
python3 "$HOME/.agents/skills/llm-assemble/scripts/assemble.py" run \
  --backend auto --mode read-only --effort high \
  --result-format review-json \
  --critic-of /tmp/run-01/worker-view \
  --workspace /abs/path/to/repo \
  --prompt-file /tmp/run-01/critic.md \
  --context-file /tmp/run-01/sealed-spec.md \
  --output-dir /tmp/run-01/critic \
  --ledger /tmp/run-01/ledger.jsonl

# 3. Deterministic done-gate
python3 "$HOME/.agents/skills/llm-assemble/scripts/assemble.py" gate \
  --builder /tmp/run-01/worker-view \
  --critic /tmp/run-01/critic
```

---

## Backend Isolation & Mode-Injection Matrix

All 4 backends receive `LLM_ASSEMBLE_WORKER=1` so user-level interactive hooks can detect headless subagents cleanly, and all prompts travel over `stdin` (never shell-interpolated).

| Backend | CLI Mode-Injection Flags | Read-Only Guard | Write Guard |
|---|---|---|---|
| `codex-exec` | `codex exec --ephemeral --ignore-user-config --json -c approval_policy="never" -c model_reasoning_effort=...` | OS sandbox (`-s read-only`) | OS sandbox (`-s workspace-write`) + Tier 2 worktree/snapshot |
| `claude` | `claude -p --output-format stream-json --no-session-persistence --permission-mode dontAsk --setting-sources "" --strict-mcp-config` (strips inherited `CLAUDE_*` session vars) | `--tools Read,Glob,Grep` | `Edit(./**)` + OS shell sandbox + Tier 2 worktree/snapshot |
| `gemini` | `gemini --output-format stream-json --approval-mode plan|auto_edit` (optional `--gemini-sandbox`) | `--approval-mode plan` | `--approval-mode auto_edit` + event detection + Tier 2 worktree/snapshot |
| `agy` | `agy --input-format stream-json --output-format stream-json --disable-slash-commands --sandbox --settings ...` | `allowNonWorkspaceAccess=false` + `deny(write_file, mutating_cmds)` | `write_file(exec_cwd)` + event detection + Tier 2 worktree/snapshot |

### Status & Exit Codes
| Exit | Status | Meaning |
|---|---|---|
| 0 | `completed` | Run succeeded (Tier 2 owned changes copied back) |
| 1 | `model_unavailable` / `quota_exhausted` / `auth_error` / `budget_exceeded` / `cli_error` | CLI failed; classified from error output |
| 1 | `model_mismatch` / `same_family_critic` / `empty_response` / `permission_denied` / `invalid_structured_output` | Contract violation or empty output |
| 2 | `invalid_args` / `invalid_packet` / `invalid_input` / `billing_blocked` / `no_route` / `isolation_failed` | Refused before spawning |
| 3 | `ownership_violation` | Unowned file modified or outside-workspace write detected |
| 124 / 128+sig | `timeout` / `interrupted` | Entire process group terminated cleanly |

## Playbooks
Read [references/playbooks.md](references/playbooks.md) when assembling:
1. **Playbook A — Flagship UI/UX Full Refactoring**
2. **Playbook B — High-Density Technical Proposal, Case Study, and Executive Document Assembly**
