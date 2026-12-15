#!/usr/bin/env python3
"""Unit tests for llm-assemble runner v2 (offline fake CLIs; no model calls)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "assemble.py"
PACKET = textwrap.dedent(
    """\
    ## Objective
    test objective
    ## Context
    Invariant list attached.
    ## Workspace
    temp repo
    ## Ownership
    allowed.txt
    ## Completion
    file updated
    ## Return
    changed paths
    """
)

FAKE_CODEX_OK = """
    import json, pathlib, sys
    args = sys.argv[1:]
    stdin_data = sys.stdin.read()
    ws = pathlib.Path(args[args.index("-C") + 1])
    (ws / "allowed.txt").write_text("updated\\n", encoding="utf-8")
    pathlib.Path(args[args.index("-o") + 1]).write_text("Updated allowed.txt cleanly.", encoding="utf-8")
    print(json.dumps({"type": "thread.started", "thread_id": "thr-1"}))
    print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}}))
"""

FAKE_CLAUDE_REVIEW = """
    import json, os, sys
    if "--version" in sys.argv:
        print("2.1.346 (Claude Code)")
        sys.exit(0)
    _ = sys.stdin.read()
    model = sys.argv[sys.argv.index("--model") + 1] if "--model" in sys.argv else "opus"
    observed = os.environ.get("FAKE_OBSERVED", "claude-opus-5-5" if model == "opus" else model)
    structured = {
        "verdict": os.environ.get("FAKE_VERDICT", "pass"), "summary": "Clean review", "findings": [],
        "checked_files": ["allowed.txt"], "limitations": [],
    }
    print(json.dumps({"type": "system", "model": observed, "session_id": "s-1"}))
    print(json.dumps({"type": "assistant", "message": {"model": observed, "content": [
        {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": os.path.join(os.getcwd(), "allowed.txt")}}]}}))
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": json.dumps(structured),
                      "structured_output": structured, "total_cost_usd": 0.0123, "num_turns": 2,
                      "usage": {"input_tokens": 3, "output_tokens": 4}}))
"""


class AssembleRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.ws = self.root / "repo"
        self.ws.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.ws, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.ws, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=self.ws, check=True)
        (self.ws / ".gitignore").write_text("secret.env\nbuild/\n", encoding="utf-8")
        (self.ws / "allowed.txt").write_text("base\n", encoding="utf-8")
        (self.ws / "forbidden.txt").write_text("keep\n", encoding="utf-8")
        (self.ws / "pre_dirty.txt").write_text("clean\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=self.ws, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=self.ws, check=True)
        # Pre-existing uncommitted modification that must NOT trigger false ownership violations
        (self.ws / "pre_dirty.txt").write_text("already-dirty-before-worker\n", encoding="utf-8")
        (self.ws / "secret.env").write_text("TOKEN=original\n", encoding="utf-8")  # git-ignored, pre-existing

        self.prompt_file = self.root / "prompt.md"
        self.prompt_file.write_text(PACKET, encoding="utf-8")
        self.ctx_file = self.root / "ctx.md"
        self.ctx_file.write_text("Invariant A\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def make_exec(self, name: str, body: str) -> Path:
        path = self.root / name
        path.write_text("#!/usr/bin/env python3\n" + textwrap.dedent(body), encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return path

    def run_cli(self, *argv: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        full_env = os.environ.copy()
        full_env.update(env or {})
        return subprocess.run([sys.executable, "-B", str(SCRIPT), *argv], capture_output=True, text=True, env=full_env)

    def run_worker(self, out: str, backend: str, exe: Path, *extra: str, workspace: Path | None = None,
                   env: dict[str, str] | None = None) -> tuple[subprocess.CompletedProcess[str], dict]:
        out_dir = self.root / out
        proc = self.run_cli(
            "run", "--backend", backend, "--workspace", str(workspace or self.ws), "--prompt-file", str(self.prompt_file),
            "--output-dir", str(out_dir), "--executable", str(exe), *extra, env=env,
        )
        report_path = out_dir / "report.json"
        report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.is_file() else {}
        return proc, report

    # ---------- doctor / input gates ----------
    def test_doctor_offline_json(self) -> None:
        proc = self.run_cli("doctor")
        data = json.loads(proc.stdout)
        self.assertIn("runtimes", data)
        self.assertIn("billing", data)
        self.assertIn("host_session", data)
        self.assertIn("gemini", data["runtimes"])
        self.assertIn("codex_ws_ports", data)
        self.assertEqual(data["runner_version"], "3.0.0")

    def test_packet_missing_fields_is_rejected_before_spawn(self) -> None:
        self.prompt_file.write_text("Objective: test\nContext: x\n", encoding="utf-8")
        marker = self.root / "spawned"
        fake = self.make_exec("fake_never.py", f"open({json.dumps(str(marker))}, 'w').write('x')\n")
        proc, _ = self.run_worker("out_packet", "codex-exec", fake)
        self.assertEqual(proc.returncode, 2)
        err = json.loads(proc.stderr)
        self.assertEqual(err["status"], "invalid_packet")
        self.assertEqual(err["missing_fields"], ["Workspace", "Ownership", "Completion", "Return"])
        self.assertFalse(marker.exists())

    def test_budget_flag_rejected_where_not_enforceable(self) -> None:
        fake = self.make_exec("fake_codex.py", FAKE_CODEX_OK)
        proc, _ = self.run_worker("out_budget", "codex-exec", fake, "--max-budget-usd", "1")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("claude backend", proc.stderr)

    def test_review_json_requires_author_declaration(self) -> None:
        fake = self.make_exec("fake_claude.py", FAKE_CLAUDE_REVIEW)
        proc, _ = self.run_worker("out_noauthor", "claude", fake, "--result-format", "review-json")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("--critic-of", proc.stderr)

    # ---------- ownership ----------
    def test_codex_write_in_place_respects_owned_path_and_ignores_preexisting_dirty(self) -> None:
        fake = self.make_exec("fake_codex.py", FAKE_CODEX_OK)
        proc, report = self.run_worker(
            "out_ok", "codex-exec", fake, "--mode", "write", "--in-place", "--owned-path", "allowed.txt",
            "--context-file", str(self.ctx_file),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(report["status"], "completed")
        self.assertEqual(report["touched_files"], ["allowed.txt"])
        self.assertEqual(report["unauthorized_files"], [])
        self.assertEqual(report["isolation"], "in-place")
        self.assertEqual(report["usage"], {"input_tokens": 10, "output_tokens": 5})
        self.assertEqual(report["model_match"], "unobserved")
        self.assertEqual(stat.S_IMODE((self.root / "out_ok").stat().st_mode), 0o700)

    def test_violation_in_isolation_never_reaches_workspace(self) -> None:
        fake = self.make_exec(
            "fake_codex_bad.py",
            """
            import json, pathlib, sys
            args = sys.argv[1:]
            _ = sys.stdin.read()
            ws = pathlib.Path(args[args.index("-C") + 1])
            (ws / "allowed.txt").write_text("ok\\n", encoding="utf-8")
            (ws / "forbidden.txt").write_text("oops\\n", encoding="utf-8")
            pathlib.Path(args[args.index("-o") + 1]).write_text("Done", encoding="utf-8")
            print(json.dumps({"type": "thread.started", "thread_id": "thr-2"}))
            """,
        )
        proc, report = self.run_worker("out_bad", "codex-exec", fake, "--mode", "write", "--owned-path", "allowed.txt")
        self.assertEqual(proc.returncode, 3)
        self.assertEqual(report["status"], "ownership_violation")
        self.assertEqual(report["unauthorized_files"], ["forbidden.txt"])
        self.assertEqual(report["isolation"], "git-worktree")
        self.assertFalse(report["workspace_residue"])
        self.assertEqual((self.ws / "forbidden.txt").read_text(encoding="utf-8"), "keep\n")
        self.assertEqual((self.ws / "allowed.txt").read_text(encoding="utf-8"), "base\n")

        proc, report = self.run_worker(
            "out_bad_inplace", "codex-exec", fake, "--mode", "write", "--in-place", "--owned-path", "allowed.txt"
        )
        self.assertEqual(proc.returncode, 3)
        self.assertTrue(report["workspace_residue"])

    def test_isolation_is_default_and_applies_only_owned_changes(self) -> None:
        fake = self.make_exec(
            "fake_codex_wt.py",
            """
            import json, pathlib, sys
            args = sys.argv[1:]
            _ = sys.stdin.read()
            wt = pathlib.Path(args[args.index("-C") + 1])
            assert (wt / "pre_dirty.txt").read_text(encoding="utf-8") == "already-dirty-before-worker\\n"
            (wt / "allowed.txt").write_text("from-isolated-wt\\n", encoding="utf-8")
            (wt / "build").mkdir()
            (wt / "build" / "out.js").write_text("byproduct", encoding="utf-8")
            (wt / "__pycache__").mkdir()
            (wt / "__pycache__" / "calc.cpython-312.pyc").write_text("cache", encoding="utf-8")
            pathlib.Path(args[args.index("-o") + 1]).write_text("WT done", encoding="utf-8")
            print(json.dumps({"type": "thread.started", "thread_id": "thr-wt"}))
            """,
        )
        proc, report = self.run_worker("out_wt", "codex-exec", fake, "--mode", "write", "--owned-path", "allowed.txt")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(report["isolation"], "git-worktree")
        self.assertTrue(report["applied_to_workspace"])
        self.assertEqual(report["applied_files"], ["allowed.txt"])
        self.assertEqual(report["ignored_created"], ["build/out.js"])
        self.assertIn("__pycache__", report["snapshot_blind_spots"])
        self.assertEqual((self.ws / "allowed.txt").read_text(encoding="utf-8"), "from-isolated-wt\n")
        self.assertFalse((self.ws / "build").exists())
        self.assertFalse((self.root / "out_wt" / "worktree").exists())

    def test_preexisting_ignored_file_change_is_a_violation(self) -> None:
        fake = self.make_exec(
            "fake_codex_env.py",
            """
            import json, pathlib, sys
            args = sys.argv[1:]
            _ = sys.stdin.read()
            ws = pathlib.Path(args[args.index("-C") + 1])
            (ws / "secret.env").write_text("TOKEN=changed\\n", encoding="utf-8")
            pathlib.Path(args[args.index("-o") + 1]).write_text("Done", encoding="utf-8")
            """,
        )
        proc, report = self.run_worker(
            "out_env", "codex-exec", fake, "--mode", "write", "--in-place", "--owned-path", "allowed.txt"
        )
        self.assertEqual(proc.returncode, 3)
        self.assertEqual(report["unauthorized_files"], ["secret.env"])

    def test_copy_isolation_for_non_git_workspace(self) -> None:
        plain = self.root / "plain"
        plain.mkdir()
        (plain / "allowed.txt").write_text("base\n", encoding="utf-8")
        (plain / "forbidden.txt").write_text("keep\n", encoding="utf-8")
        fake = self.make_exec("fake_codex.py", FAKE_CODEX_OK)
        proc, report = self.run_worker(
            "out_copy", "codex-exec", fake, "--mode", "write", "--owned-path", "allowed.txt", workspace=plain
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(report["isolation"], "copy")
        self.assertEqual((plain / "allowed.txt").read_text(encoding="utf-8"), "updated\n")

    # ---------- claude ----------
    def test_claude_review_json_eperm_fallback_cost_and_env_strip(self) -> None:
        fake = self.make_exec(
            "fake_claude_eperm.py",
            f"""
            import json, os, sys
            if "--version" in sys.argv:
                if os.getcwd() == {json.dumps(str(self.ws.resolve()))}:
                    sys.stderr.write("Can't read the current directory (EPERM).\\n")
                    sys.exit(1)
                print("2.1.346 (Claude Code)")
                sys.exit(0)
            assert "CLAUDECODE" not in os.environ and "CLAUDE_CODE_OAUTH_TOKEN" not in os.environ
            assert sys.argv[sys.argv.index("--max-budget-usd") + 1] == "2.5"
            _ = sys.stdin.read()
            structured = {{"verdict": "pass", "summary": "ok", "findings": [], "checked_files": [], "limitations": []}}
            print(json.dumps({{"type": "system", "model": "claude-opus-5-5", "session_id": "s-1"}}))
            print(json.dumps({{"type": "result", "subtype": "success", "is_error": False,
                              "result": json.dumps(structured), "structured_output": structured,
                              "total_cost_usd": 0.0123}}))
            """,
        )
        proc, report = self.run_worker(
            "out_claude", "claude", fake, "--model", "opus", "--result-format", "review-json",
            "--author-family", "openai", "--max-budget-usd", "2.5", "--context-file", str(self.ctx_file),
            env={"CLAUDECODE": "1", "CLAUDE_CODE_OAUTH_TOKEN": "stale"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(report["status"], "completed")
        self.assertEqual(report["cwd_fallback"], "isolated_tmp_due_to_tcc_eperm")
        self.assertEqual(report["structured_output"]["verdict"], "pass")
        self.assertEqual(report["model_match"], "alias")
        self.assertEqual(report["cost_usd"], 0.0123)
        self.assertIn("CLAUDE_CODE_OAUTH_TOKEN", report["session_env_stripped"])

    def test_exact_model_mismatch_fails(self) -> None:
        fake = self.make_exec("fake_claude.py", FAKE_CLAUDE_REVIEW)
        proc, report = self.run_worker(
            "out_mismatch", "claude", fake, "--model", "claude-opus-5-5", env={"FAKE_OBSERVED": "claude-sonnet-5-5"}
        )
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(report["status"], "model_mismatch")

    def test_claude_write_command_confines_edits_and_flags_outside_write(self) -> None:
        outside = self.root / "outside.txt"
        fake = self.make_exec(
            "fake_claude_write.py",
            f"""
            import json, sys
            if "--version" in sys.argv:
                print("2.1.346 (Claude Code)"); sys.exit(0)
            argv = sys.argv
            assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
            assert argv[argv.index("--allowedTools") + 1] == "Read,Glob,Grep,Bash,Edit(./**)"
            assert '"sandbox"' in argv[argv.index("--settings") + 1]
            _ = sys.stdin.read()
            print(json.dumps({{"type": "system", "model": "claude-opus-5-5"}}))
            print(json.dumps({{"type": "assistant", "message": {{"content": [
                {{"type": "tool_use", "id": "w1", "name": "Write", "input": {{"file_path": {json.dumps(str(outside))}}}}}]}}}}))
            print(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "result": "done"}}))
            """,
        )
        proc, report = self.run_worker(
            "out_cw", "claude", fake, "--model", "opus", "--mode", "write", "--owned-path", "allowed.txt"
        )
        self.assertEqual(proc.returncode, 3)
        self.assertEqual(report["outside_workspace_writes"], [str(outside)])

    # ---------- availability ----------
    def test_fallback_on_model_unavailable(self) -> None:
        fake = self.make_exec(
            "fake_codex_models.py",
            """
            import json, pathlib, sys
            args = sys.argv[1:]
            _ = sys.stdin.read()
            model = args[args.index("-m") + 1]
            print(json.dumps({"type": "thread.started", "thread_id": "thr"}))
            if model != "gpt-6-luna":
                msg = f"The '{model}' model is not supported when using Codex with a ChatGPT account."
                print(json.dumps({"type": "error", "message": msg}))
                print(json.dumps({"type": "turn.failed", "error": {"message": msg}}))
                sys.exit(1)
            pathlib.Path(args[args.index("-o") + 1]).write_text("READY", encoding="utf-8")
            """,
        )
        proc, report = self.run_worker("out_fb", "codex-exec", fake)  # no --model: default chain
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertTrue(report["fallback_used"])
        self.assertEqual(report["requested_model"], "gpt-6.2-sol")
        self.assertEqual(report["effective_model"], "gpt-6-luna")
        self.assertEqual(report["attempts"][0]["failure_class"], "model_unavailable")
        self.assertTrue((self.root / "out_fb" / "attempt1.events.jsonl").is_file())

        proc, report = self.run_worker("out_nofb", "codex-exec", fake, "--model", "gpt-6.2-sol")
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(report["status"], "model_unavailable")

    def test_timeout_kills_process_group(self) -> None:
        child_pid_file = self.root / "child.pid"
        fake_hang = self.make_exec(
            "fake_hang.py",
            f"""
            import os, subprocess, sys, time
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            with open({json.dumps(str(child_pid_file))}, "w") as f:
                f.write(str(child.pid))
            time.sleep(60)
            """,
        )
        proc, _ = self.run_worker("out_timeout", "codex-exec", fake_hang, "--timeout", "1")
        self.assertEqual(proc.returncode, 124)
        child_pid = int(child_pid_file.read_text().strip())
        with self.assertRaises(ProcessLookupError):
            os.kill(child_pid, 0)

    # ---------- agy ----------
    def agy_fake(self, name: str, behaviour: str) -> Path:
        return self.make_exec(
            name,
            f"""
            import json, os, pathlib, sys
            argv = sys.argv[1:]
            assert argv[-1] == "--print=", argv
            assert "--disable-slash-commands" in argv and "--sandbox" in argv and "plan" not in argv
            assert argv[argv.index("--input-format") + 1] == "stream-json"
            assert os.environ.get("LLM_ASSEMBLE_WORKER") == "1"
            settings = json.loads(argv[argv.index("--settings") + 1])
            assert settings.get("allowNonWorkspaceAccess") is False
            assert settings.get("enableTerminalSandbox") is True
            perms = settings.get("permissions") or {{}}
            if "--mode" in argv and argv[argv.index("--mode") + 1] == "accept-edits":
                assert "command(*)" in (perms.get("allow") or [])
            else:
                assert "command(*)" not in (perms.get("allow") or [])
                assert "write_file(*)" in (perms.get("deny") or [])
            msg = json.loads(sys.stdin.readline())
            assert msg["event"] == "user" and "Objective" in msg["message"]["content"]
            model = argv[argv.index("--model") + 1]
            def emit(obj): print(json.dumps(obj))
            emit({{"event": "init", "conversation_id": "c-1", "init": {{"model": model, "cwd": os.getcwd()}}}})
            behaviour = {json.dumps(behaviour)}
            if behaviour == "quota":
                emit({{"event": "result", "result": {{"conversation_id": "c-1", "status": "ERROR", "response": "",
                      "error": "Individual quota reached. Resets in 8h29m52s."}}}})
                sys.stderr.write('AGY_ERROR: {{"status":"RESOURCE_EXHAUSTED","error_code":429}}\\n')
                sys.exit(3)
            if behaviour == "shell_write":
                pathlib.Path("shell.txt").write_text("hi")
                emit({{"event": "step_update", "step_update": {{"state": "DONE", "step_type": "tool", "tool_name": "run_command",
                      "tool_info": {{"name": "run_command", "parameters": {{"CommandLine": "echo hi > shell.txt"}}}}}}}})
            if behaviour == "outside_write":
                emit({{"event": "step_update", "step_update": {{"state": "DONE", "step_type": "tool", "tool_name": "write_file",
                      "tool_info": {{"name": "write_file", "parameters": {{"Path": "/Users/nobody/elsewhere.txt"}}}}}}}})
            if behaviour == "relative_edit_outside":
                emit({{"event": "step_update", "step_update": {{"state": "DONE", "step_type": "tool", "tool_name": "edit_file",
                      "tool_info": {{"name": "edit_file", "parameters": {{"Path": "../outside_rel.txt", "Target": "allowed.txt", "Replacement": "x"}}}}}}}})
            emit({{"event": "result", "result": {{"conversation_id": "c-1", "status": "SUCCESS", "response": "READY",
                  "usage": {{"input_tokens": 7, "output_tokens": 1, "total_tokens": 8}}}}}})
            """,
        )

    def test_agy_stream_read_only_observes_model_and_usage(self) -> None:
        proc, report = self.run_worker("out_agy", "agy", self.agy_fake("fake_agy.py", "ok"), "--model", "gemini-4-neon-high")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(report["observed_model"], "gemini-4-neon-high")
        self.assertEqual(report["model_match"], "exact")
        self.assertEqual(report["model_family"], "google")
        self.assertEqual(report["usage"]["total_tokens"], 8)
        self.assertEqual(report["isolation"], "git-worktree")

    def test_agy_quota_is_classified(self) -> None:
        proc, report = self.run_worker("out_agy_q", "agy", self.agy_fake("fake_agy_q.py", "quota"), "--model", "gemini-4-carbon-high")
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(report["status"], "quota_exhausted")
        self.assertIn("quota", report["error_excerpt"].lower())

    def test_agy_read_only_shell_write_is_caught_and_isolated(self) -> None:
        proc, report = self.run_worker("out_agy_w", "agy", self.agy_fake("fake_agy_w.py", "shell_write"), "--model", "gemini-4-neon-high")
        self.assertEqual(proc.returncode, 3)
        self.assertEqual(report["unauthorized_files"], ["shell.txt"])
        self.assertFalse((self.ws / "shell.txt").exists())

    def test_agy_outside_write_detected_from_events(self) -> None:
        proc, report = self.run_worker(
            "out_agy_o", "agy", self.agy_fake("fake_agy_o.py", "outside_write"), "--model", "gemini-4-neon-high",
            "--mode", "write", "--owned-path", "allowed.txt",
        )
        self.assertEqual(proc.returncode, 3)
        self.assertEqual(report["outside_workspace_writes"], ["/Users/nobody/elsewhere.txt"])

    # ---------- cross-family critique + gate ----------
    def test_cross_family_enforced_and_gate(self) -> None:
        builder_exe = self.make_exec("fake_codex.py", FAKE_CODEX_OK)
        proc, builder = self.run_worker(
            "builder", "codex-exec", builder_exe, "--model", "gpt-6-luna", "--mode", "write", "--owned-path", "allowed.txt"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        builder_report = str(self.root / "builder" / "report.json")

        # Same family is refused before anything is spawned.
        proc, _ = self.run_worker(
            "critic_same", "codex-exec", builder_exe, "--model", "gpt-5.6-luna", "--critic-of", builder_report
        )
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(json.loads(proc.stderr)["status"], "same_family_critic")

        # agy running a GPT-family model is still the same family.
        proc, _ = self.run_worker(
            "critic_agy_gpt", "agy", self.agy_fake("fake_agy.py", "ok"), "--model", "gpt-6.2-sol", "--critic-of", builder_report
        )
        self.assertEqual(proc.returncode, 2)

        critic_exe = self.make_exec("fake_claude.py", FAKE_CLAUDE_REVIEW)
        proc, critic = self.run_worker(
            "critic_ok", "claude", critic_exe, "--model", "opus", "--result-format", "review-json", "--critic-of", builder_report
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(critic["critic_of"][0]["family"], "openai")
        stdin_prompt = (self.root / "critic_ok" / "stdin_prompt.txt").read_text(encoding="utf-8")
        self.assertIn("Files changed by that run: allowed.txt", stdin_prompt)

        gate = self.run_cli("gate", "--builder", builder_report, "--critic", str(self.root / "critic_ok"))
        self.assertEqual(gate.returncode, 0, gate.stdout)
        verdict = json.loads(gate.stdout)
        self.assertEqual(verdict["gate"], "pass")
        self.assertEqual(verdict["coverage"], {"allowed.txt": "observed"})

        gate = self.run_cli("gate", "--builder", builder_report)
        self.assertEqual(gate.returncode, 1)

        proc, _ = self.run_worker(
            "critic_reject", "claude", critic_exe, "--model", "opus", "--result-format", "review-json",
            "--critic-of", builder_report, env={"FAKE_VERDICT": "needs_changes"},
        )
        self.assertEqual(proc.returncode, 0)
        gate = self.run_cli("gate", "--builder", builder_report, "--critic", str(self.root / "critic_reject"))
        self.assertEqual(gate.returncode, 1)
        self.assertIn("verdict needs_changes", gate.stdout)

    # ---------- v2.1 regressions ----------
    def test_worktree_links_venv_and_syncs_and_protects_env(self) -> None:
        (self.ws / ".gitignore").write_text("secret.env\nbuild/\n.venv/\n.env\n.env.local\n", encoding="utf-8")
        subprocess.run(["git", "add", ".gitignore"], cwd=self.ws, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "ignore venv and env"], cwd=self.ws, check=True)
        (self.ws / ".venv" / "bin").mkdir(parents=True)
        (self.ws / ".venv" / "bin" / "marker").write_text("venv-ok\n", encoding="utf-8")
        (self.ws / ".env").write_text("APP_KEY=secret123\n", encoding="utf-8")

        fake_read = self.make_exec(
            "fake_codex_venv.py",
            """
            import json, pathlib, sys
            args = sys.argv[1:]
            _ = sys.stdin.read()
            wt = pathlib.Path(args[args.index("-C") + 1])
            assert (wt / ".venv" / "bin" / "marker").read_text(encoding="utf-8") == "venv-ok\\n"
            assert (wt / ".env").read_text(encoding="utf-8") == "APP_KEY=secret123\\n"
            (wt / "allowed.txt").write_text("used-venv-and-env\\n", encoding="utf-8")
            pathlib.Path(args[args.index("-o") + 1]).write_text("OK", encoding="utf-8")
            print(json.dumps({"type": "thread.started", "thread_id": "thr-venv"}))
            """,
        )
        proc, report = self.run_worker("out_venv_ok", "codex-exec", fake_read, "--mode", "write", "--owned-path", "allowed.txt")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual((self.ws / "allowed.txt").read_text(encoding="utf-8"), "used-venv-and-env\n")
        self.assertTrue((self.ws / ".venv" / "bin" / "marker").is_file())

        # Modifying synced .env inside isolated worktree must fail ownership_violation and leave original intact
        fake_mut = self.make_exec(
            "fake_codex_mut_env.py",
            """
            import json, pathlib, sys
            args = sys.argv[1:]
            _ = sys.stdin.read()
            wt = pathlib.Path(args[args.index("-C") + 1])
            (wt / ".env").write_text("APP_KEY=hijacked\\n", encoding="utf-8")
            (wt / "allowed.txt").write_text("mutated\\n", encoding="utf-8")
            pathlib.Path(args[args.index("-o") + 1]).write_text("Done", encoding="utf-8")
            """,
        )
        proc, report = self.run_worker("out_venv_bad", "codex-exec", fake_mut, "--mode", "write", "--owned-path", "allowed.txt")
        self.assertEqual(proc.returncode, 3)
        self.assertEqual(report["unauthorized_files"], [".env"])
        self.assertEqual((self.ws / ".env").read_text(encoding="utf-8"), "APP_KEY=secret123\n")

        # --no-sync-env skips copying .env into worktree
        fake_nosync = self.make_exec(
            "fake_codex_nosync.py",
            """
            import json, pathlib, sys
            args = sys.argv[1:]
            _ = sys.stdin.read()
            wt = pathlib.Path(args[args.index("-C") + 1])
            assert not (wt / ".env").exists()
            (wt / "allowed.txt").write_text("nosync-ok\\n", encoding="utf-8")
            pathlib.Path(args[args.index("-o") + 1]).write_text("OK", encoding="utf-8")
            """,
        )
        proc, _ = self.run_worker(
            "out_nosync", "codex-exec", fake_nosync, "--mode", "write", "--owned-path", "allowed.txt", "--no-sync-env"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)

    def test_agy_relative_edit_file_outside_write_and_clean_observed_files(self) -> None:
        proc, report = self.run_worker(
            "out_agy_rel", "agy", self.agy_fake("fake_agy_rel.py", "relative_edit_outside"),
            "--model", "gemini-4-neon-high", "--mode", "write", "--owned-path", "allowed.txt",
        )
        self.assertEqual(proc.returncode, 3)
        self.assertEqual(report["outside_workspace_writes"], ["../outside_rel.txt"])
        # Non-path parameters (Target="allowed.txt") must not leak into observed_files
        self.assertEqual(report["observed_files"], ["../outside_rel.txt"])

    def test_gate_blocks_substring_false_green(self) -> None:
        (self.ws / "api.py").write_text("v = 1\n", encoding="utf-8")
        (self.ws / "a.py").write_text("x = 1\n", encoding="utf-8")
        (self.ws / "tests").mkdir()
        (self.ws / "tests" / "test_api.py").write_text("pass\n", encoding="utf-8")
        (self.ws / "data.py").write_text("y = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=self.ws, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "add api and a"], cwd=self.ws, check=True)

        builder_exe = self.make_exec(
            "fake_builder_sub.py",
            """
            import json, pathlib, sys
            args = sys.argv[1:]
            _ = sys.stdin.read()
            ws = pathlib.Path(args[args.index("-C") + 1])
            (ws / "api.py").write_text("v = 2\\n", encoding="utf-8")
            (ws / "a.py").write_text("x = 2\\n", encoding="utf-8")
            pathlib.Path(args[args.index("-o") + 1]).write_text("Done", encoding="utf-8")
            print(json.dumps({"type": "thread.started", "thread_id": "thr-sub"}))
            """,
        )
        proc, _ = self.run_worker(
            "b_sub", "codex-exec", builder_exe, "--model", "gpt-6-luna", "--mode", "write",
            "--owned-path", "api.py", "--owned-path", "a.py",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        b_report = str(self.root / "b_sub" / "report.json")

        # Critic reads only tests/test_api.py and data.py (both contain api.py / a.py as substrings!)
        critic_wrong = self.make_exec(
            "fake_critic_sub.py",
            """
            import json, os, sys
            if "--version" in sys.argv:
                print("2.1.346 (Claude Code)"); sys.exit(0)
            _ = sys.stdin.read()
            structured = {"verdict": "pass", "summary": "ok", "findings": [], "checked_files": ["tests/test_api.py", "data.py"], "limitations": []}
            print(json.dumps({"type": "system", "model": "claude-opus-5-5"}))
            print(json.dumps({"type": "assistant", "message": {"model": "claude-opus-5-5", "content": [
                {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": os.path.join(os.getcwd(), "tests/test_api.py")}},
                {"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": "cat data.py"}}
            ]}}))
            print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                              "result": json.dumps(structured), "structured_output": structured}))
            """,
        )
        proc, _ = self.run_worker(
            "c_wrong", "claude", critic_wrong, "--model", "opus", "--result-format", "review-json", "--critic-of", b_report
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        gate = self.run_cli("gate", "--builder", b_report, "--critic", str(self.root / "c_wrong"))
        self.assertEqual(gate.returncode, 1)
        verdict = json.loads(gate.stdout)
        self.assertEqual(verdict["coverage"], {"a.py": "uncovered", "api.py": "uncovered"})

    def test_family_of_google_and_openai_aliases(self) -> None:
        sys.path.insert(0, str(SCRIPT.parent))
        try:
            import assemble as mod
            self.assertEqual(mod.family_of("carbon", "agy"), "google")
            self.assertEqual(mod.family_of("neon", "agy"), "google")
            self.assertEqual(mod.family_of("hydrogen", "agy"), "google")
            self.assertEqual(mod.family_of("gemini-4-carbon-high", "agy"), "google")
            self.assertEqual(mod.family_of("gpt-6-luna", "codex-exec"), "openai")
            self.assertEqual(mod.family_of("luna", None), "openai")
            self.assertEqual(mod.model_match("carbon", "gemini-4-carbon-high"), "alias")
            self.assertEqual(mod.model_match("gemini-4-neon-low", "gemini-4-neon-high"), "mismatch")
        finally:
            sys.path.pop(0)

    def test_codex_default_chain_uses_models_cache(self) -> None:
        cache = self.root / "models_cache.json"
        cache.write_text(json.dumps({
            "models": [
                {"slug": "gpt-6.2-sol", "visibility": "hidden"},
                {"slug": "gpt-5.6-luna", "visibility": "list"},
                {"slug": "gpt-6-luna", "visibility": "list"},
            ]
        }), encoding="utf-8")
        fake = self.make_exec(
            "fake_codex_cache.py",
            """
            import json, pathlib, sys
            args = sys.argv[1:]
            _ = sys.stdin.read()
            model = args[args.index("-m") + 1]
            assert model == "gpt-6-luna", f"expected gpt-6-luna first, got {model}"
            pathlib.Path(args[args.index("-o") + 1]).write_text("READY", encoding="utf-8")
            print(json.dumps({"type": "thread.started", "thread_id": "thr-cache"}))
            """,
        )
        proc, report = self.run_worker(
            "out_cache", "codex-exec", fake, env={"CODEX_MODELS_CACHE": str(cache)}
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertFalse(report["fallback_used"])
        self.assertEqual(report["requested_model"], "gpt-6-luna")
        self.assertEqual(report["effective_model"], "gpt-6-luna")

    # ---------- v3.0: gemini backend, billing, auto-router, lightweight call ----------
    def test_gemini_stream_json_readonly_and_outside_write_detection(self) -> None:
        fake_ro = self.make_exec(
            "fake_gemini_ro.py",
            """
            import json, os, sys
            argv = sys.argv[1:]
            assert "--output-format" in argv and argv[argv.index("--output-format") + 1] == "stream-json"
            assert "--approval-mode" in argv and argv[argv.index("--approval-mode") + 1] == "plan"
            assert os.environ.get("LLM_ASSEMBLE_WORKER") == "1"
            prompt = sys.stdin.read()
            assert "STRICT MODE: READ-ONLY" in prompt
            print(json.dumps({"type": "init", "session_id": "g-1", "model": "gemini-2.5-pro"}))
            print(json.dumps({"type": "tool_use", "tool_id": "t1", "name": "read_file", "arguments": {"path": "allowed.txt"}}))
            print(json.dumps({"type": "tool_result", "tool_id": "t1", "status": "success", "output": "base"}))
            print(json.dumps({"type": "message", "role": "assistant", "content": "ALL "}))
            print(json.dumps({"type": "message", "role": "assistant", "content": "CLEAR"}))
            print(json.dumps({"type": "result", "status": "success", "stats": {"input_tokens": 12, "output_tokens": 4, "total_cost_usd": 0.001}}))
            """,
        )
        proc, report = self.run_worker("out_gem_ro", "gemini", fake_ro, "--model", "gemini-2.5-pro")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(report["observed_model"], "gemini-2.5-pro")
        self.assertEqual(report["model_family"], "google")
        self.assertEqual(report["result_excerpt"], "ALL CLEAR")
        self.assertEqual(report["observed_files"], ["allowed.txt"])
        self.assertEqual(report["cost_usd"], 0.001)

        fake_outside = self.make_exec(
            "fake_gemini_out.py",
            """
            import json, sys
            _ = sys.stdin.read()
            print(json.dumps({"type": "init", "session_id": "g-2", "model": "gemini-2.5-pro"}))
            print(json.dumps({"type": "tool_use", "tool_id": "t1", "name": "write_file", "arguments": {"path": "/tmp/escape_test_file.txt"}}))
            print(json.dumps({"type": "tool_result", "tool_id": "t1", "status": "success"}))
            print(json.dumps({"type": "message", "role": "assistant", "content": "done"}))
            print(json.dumps({"type": "result", "status": "success"}))
            """,
        )
        proc, report = self.run_worker(
            "out_gem_out", "gemini", fake_outside, "--model", "gemini-2.5-pro", "--mode", "write", "--owned-path", "allowed.txt"
        )
        self.assertEqual(proc.returncode, 3)
        self.assertEqual(report["status"], "ownership_violation")
        self.assertEqual(report["outside_workspace_writes"], ["/tmp/escape_test_file.txt"])

    def test_billing_detection_and_api_shadow_stripping(self) -> None:
        billing_map = {
            "claude": {"authenticated": True, "billing": "subscription", "auth_method": "oauth_token"},
            "codex-exec": {"authenticated": True, "billing": "api", "auth_method": "api_key"},
        }
        fake_claude = self.make_exec(
            "fake_claude_shadow.py",
            """
            import json, os, sys
            if "--version" in sys.argv:
                print("2.1.346 (Claude Code)")
                sys.exit(0)
            _ = sys.stdin.read()
            assert "ANTHROPIC_API_KEY" not in os.environ, "API key shadow should be stripped in subscription mode"
            assert os.environ.get("LLM_ASSEMBLE_WORKER") == "1"
            print(json.dumps({"type": "system", "model": "claude-opus-5-5", "session_id": "s-shadow"}))
            print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "SUB_OK"}))
            """,
        )
        proc, report = self.run_worker(
            "out_shadow",
            "claude",
            fake_claude,
            "--model",
            "opus",
            env={
                "LLM_ASSEMBLE_BILLING_JSON": json.dumps(billing_map),
                "ANTHROPIC_API_KEY": "sk-ant-dummy-shadow-value",
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertTrue(report["api_shadow_stripped"])
        self.assertIn("ANTHROPIC_API_KEY", report["session_env_stripped"])
        self.assertEqual(report["billing"], "subscription")

    def test_auto_router_subscription_first_and_different_from_host(self) -> None:
        billing_map = {
            "codex-exec": {"authenticated": True, "billing": "subscription", "auth_method": "chatgpt_oauth"},
            "claude": {"authenticated": True, "billing": "api", "auth_method": "api_key"},
            "gemini": {"authenticated": False, "billing": "none"},
            "agy": {"authenticated": False, "billing": "none"},
        }
        env_base = {"LLM_ASSEMBLE_BILLING_JSON": json.dumps(billing_map)}

        # subscription-first picks codex-exec (subscription) over claude (api)
        proc = self.run_cli("route", "--billing", "subscription-first", "--no-cache", env=env_base)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        r1 = json.loads(proc.stdout)
        self.assertEqual(r1["backend"], "codex-exec")
        self.assertEqual(r1["billing"], "subscription")

        # --different-from openai has no anthropic/google subscription -> falls back to claude (api) under subscription-first
        proc = self.run_cli("route", "--billing", "subscription-first", "--different-from", "openai", "--no-cache", env=env_base)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        r2 = json.loads(proc.stdout)
        self.assertEqual(r2["backend"], "claude")
        self.assertEqual(r2["billing"], "api")
        self.assertEqual(r2["reason"], "api_fallback_no_subscription")

        # under subscription-only, API fallback is blocked with exit 2 unless --allow-api is passed
        proc = self.run_cli("route", "--billing", "subscription-only", "--different-from", "openai", "--no-cache", env=env_base)
        self.assertEqual(proc.returncode, 2)
        r3 = json.loads(proc.stdout)
        self.assertEqual(r3["status"], "billing_blocked")

        proc = self.run_cli(
            "route", "--billing", "subscription-only", "--allow-api", "--different-from", "openai", "--no-cache", env=env_base
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        r4 = json.loads(proc.stdout)
        self.assertEqual(r4["backend"], "claude")

        # inside Claude host session, --different-from host excludes anthropic and picks openai
        env_host = dict(env_base)
        env_host["CLAUDECODE"] = "1"
        proc = self.run_cli("route", "--different-from", "host", "--no-cache", env=env_host)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        r5 = json.loads(proc.stdout)
        self.assertEqual(r5["host_session"]["family"], "anthropic")
        self.assertEqual(r5["backend"], "codex-exec")

    def test_call_lightweight_inline_prompt_and_stdin_without_worktree(self) -> None:
        fake_codex = self.make_exec(
            "fake_codex_call.py",
            """
            import json, os, pathlib, sys
            args = sys.argv[1:]
            prompt = sys.stdin.read()
            ws = pathlib.Path(args[args.index("-C") + 1])
            assert not (ws / ".git").is_file(), "call should run directly in workspace, not a git worktree"
            assert os.environ.get("LLM_ASSEMBLE_WORKER") == "1"
            out_path = pathlib.Path(args[args.index("-o") + 1])
            if "--output-schema" in args:
                out_path.write_text(json.dumps({"answer": 42}), encoding="utf-8")
            else:
                out_path.write_text("INLINE_OK:" + ("PING" if "PING" in prompt else "STDIN"), encoding="utf-8")
            print(json.dumps({"type": "thread.started", "thread_id": "thr-call"}))
            print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 3}}))
            """,
        )
        # 1. Inline --prompt, no --output-dir, no 6-field headers, clean text stdout
        proc = self.run_cli(
            "call", "--backend", "codex-exec", "--executable", str(fake_codex), "--workspace", str(self.ws),
            "--prompt", "Say PING",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(proc.stdout.strip(), "INLINE_OK:PING")

        # 2. --json envelope + custom --json-schema + piped stdin
        full_env = os.environ.copy()
        proc2 = subprocess.run(
            [
                sys.executable, "-B", str(SCRIPT), "call",
                "--backend", "codex-exec", "--executable", str(fake_codex), "--workspace", str(self.ws),
                "--json", "--json-schema", json.dumps({"type": "object", "required": ["answer"], "properties": {"answer": {"type": "integer"}}}),
            ],
            input="Compute answer via stdin",
            capture_output=True,
            text=True,
            env=full_env,
        )
        self.assertEqual(proc2.returncode, 0, proc2.stderr + proc2.stdout)
        payload = json.loads(proc2.stdout)
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["isolation"], "in-place")
        self.assertEqual(payload["snapshot_method"], "skipped")
        self.assertEqual(payload["structured_output"], {"answer": 42})

    def test_route_subcommand_json(self) -> None:
        billing_map = {
            "codex-exec": {"authenticated": True, "billing": "subscription"},
            "claude": {"authenticated": True, "billing": "subscription"},
        }
        proc = self.run_cli(
            "route", "--different-from", "openai", "--mode", "read-only", "--no-cache",
            env={"LLM_ASSEMBLE_BILLING_JSON": json.dumps(billing_map)},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        data = json.loads(proc.stdout)
        self.assertTrue(data["ok"])
        self.assertEqual(data["backend"], "claude")
        self.assertEqual(data["family"], "anthropic")
        self.assertEqual(data["billing"], "subscription")


if __name__ == "__main__":
    unittest.main()
