#!/usr/bin/env python3
"""Multi-model frontier assembly runner with snapshot-enforced file ownership."""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unicodedata
from pathlib import Path
from typing import Any

BACKENDS = ("codex-exec", "claude", "gemini", "agy")
BACKENDS_WITH_AUTO = ("auto",) + BACKENDS
BILLING_POLICIES = ("subscription-first", "subscription-only", "any")
EFFORTS = ("low", "medium", "high", "xhigh")
MODES = ("read-only", "write")
RESULT_FORMATS = ("text", "review-json")
RUNNER_VERSION = "3.0.0"
FAMILIES = ("openai", "anthropic", "google")
PROBE_CACHE_TTL_SEC = 21600
# Ordered preference per backend. Used only when --model is omitted: the first entry is
# requested and the rest become implicit fallbacks on model_unavailable / quota_exhausted.
DEFAULT_MODEL_CHAIN: dict[str, list[str]] = {
    "codex-exec": ["gpt-6.2-sol", "gpt-6-luna"],
    "claude": ["opus", "sonnet"],
    "gemini": [],
    "agy": [],
}
API_KEY_ENV_BY_BACKEND: dict[str, tuple[str, ...]] = {
    "claude": ("ANTHROPIC_API_KEY",),
    "codex-exec": ("OPENAI_API_KEY",),
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "agy": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
}
GEMINI_WRITE_TOOLS = ("write_file", "edit_file", "replace", "replace_file_content", "write_to_file")
GEMINI_SHELL_TOOLS = ("run_shell_command", "bash", "shell", "execute_command")
CODEX_MODEL_PREFERENCE = ("gpt-6.2-sol", "gpt-6.2-astra", "gpt-6-luna", "gpt-5.6-luna")
DEFAULT_MODELS = {k: (v[0] if v else None) for k, v in DEFAULT_MODEL_CHAIN.items()}
PACKET_FIELDS = ("Objective", "Context", "Workspace", "Ownership", "Completion", "Return")
MODEL_ALIASES = ("opus", "sonnet", "haiku", "fable", "mythos", "carbon", "neon", "hydrogen")
RETRYABLE_FAILURES = ("model_unavailable", "quota_exhausted")
MAX_IGNORED_ENTRIES = 20_000
MAX_COPY_FILES = 20_000
MAX_COPY_BYTES = 1024 * 1024 * 1024
MAX_SYNC_ENV_BYTES = 1024 * 1024
WORKTREE_SYMLINK_DIRS = ("node_modules", ".venv", "venv")
# Session variables a parent Claude Code session hands down. A nested `claude -p` must not
# inherit them (stale OAuth token / messaging socket); it falls back to the keychain login.
CLAUDE_SESSION_ENV = (
    "CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_CHILD_SESSION",
    "CLAUDE_CODE_CHILD_NOTES_DIR", "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN",
    "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_EXECPATH", "CLAUDE_CODE_SESSION_ATTENDED",
    "CLAUDE_CODE_STARTER_READS_FOLDER_SETTINGS", "CLAUDE_EFFORT", "CLAUDE_PID",
)
CLAUDE_WRITE_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
AGY_WRITE_TOOLS = ("write_file", "edit_file", "replace_file_content", "multi_replace_file_content", "sed_file", "notebook_edit")
AGY_PATH_PARAM_KEYS = ("Path", "TargetFile", "DirectoryPath", "SearchPath", "file_path", "notebook_path", "path")
# agy headless auto-denies any tool call that would prompt, and one denial ends the turn with an empty
# response. Read-only mode denies write_file(*) and mutating commands while allowing read-only inspection;
# write mode scopes file edits to exec_cwd inside the terminal sandbox.
AGY_READONLY_SETTINGS: dict[str, Any] = {
    "allowNonWorkspaceAccess": False,
    "enableTerminalSandbox": True,
    "permissions": {
        "allow": [
            "read_file(*)",
            "command(git status)",
            "command(git diff)",
            "command(git log)",
            "command(git show)",
            "command(rg)",
            "command(grep)",
            "command(find)",
            "command(ls)",
            "command(cat)",
            "command(head)",
            "command(tail)",
            "command(wc)",
            "command(stat)",
            "command(file)",
            "command(jq)",
        ],
        "deny": [
            "write_file(*)",
            "command(rm)",
            "command(mv)",
            "command(cp)",
            "command(mkdir)",
            "command(touch)",
            "command(chmod)",
            "command(chown)",
            "command(ln)",
            "command(tee)",
            "command(git add)",
            "command(git commit)",
            "command(git push)",
            "command(git checkout)",
            "command(git switch)",
            "command(git reset)",
            "command(git clean)",
            "command(git stash)",
            "command(git merge)",
            "command(git rebase)",
        ],
    },
}


def build_agy_settings(mode: str, exec_cwd: Path) -> dict[str, Any]:
    if mode == "read-only":
        return AGY_READONLY_SETTINGS
    return {
        "allowNonWorkspaceAccess": False,
        "enableTerminalSandbox": True,
        "permissions": {
            "allow": [
                "read_file(*)",
                f"write_file({exec_cwd})",
                "command(*)",
            ],
            "deny": [
                "command(git push)",
                "command(git reset --hard)",
            ],
        },
    }
CLAUDE_SHELL_SANDBOX = {"sandbox": {"enabled": True, "autoAllowBashIfSandboxed": True, "allowUnsandboxedCommands": False}}
SKIP_WALK_DIRS = {
    ".git",
    "_workspace",
    "node_modules",
    ".next",
    ".turbo",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".vitest",
}
MAX_CONTEXT_BYTES = 512_000
MAX_HASH_FILE_BYTES = 25 * 1024 * 1024

# Strict JSON Schema compatible with BOTH OpenAI Structured Outputs (--output-schema)
# and Anthropic/AGY (--json-schema): additionalProperties=False and all keys in required.
REVIEW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["verdict", "summary", "findings", "checked_files", "limitations"],
    "properties": {
        "verdict": {"type": "string", "enum": ["pass", "needs_changes", "blocked"]},
        "summary": {"type": "string"},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "severity",
                    "category",
                    "title",
                    "file",
                    "line",
                    "evidence",
                    "recommendation",
                ],
                "properties": {
                    "severity": {
                        "type": "string",
                        "enum": ["critical", "major", "minor", "nit"],
                    },
                    "category": {"type": "string"},
                    "title": {"type": "string"},
                    "file": {"type": ["string", "null"]},
                    "line": {"type": ["integer", "null"]},
                    "evidence": {"type": "string"},
                    "recommendation": {"type": "string"},
                },
            },
        },
        "checked_files": {"type": "array", "items": {"type": "string"}},
        "limitations": {"type": "array", "items": {"type": "string"}},
    },
}


def resolve_nfc_path(raw: str, base: Path | None = None) -> Path:
    """Resolve path safely across macOS APFS NFC/NFD filename normalization."""
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute() and base is not None:
        candidate = base / candidate
    if candidate.exists():
        return candidate.resolve()
    parent = candidate.parent
    if parent.exists():
        target_nfc = unicodedata.normalize("NFC", candidate.name)
        for child in parent.iterdir():
            if unicodedata.normalize("NFC", child.name) == target_nfc:
                return child.resolve()
    return candidate.resolve()


def private_write_text(path: Path, content: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(content)
    os.chmod(path, 0o600)


def private_write_json(path: Path, payload: Any) -> None:
    private_write_text(path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def read_checked_file(raw: str, label: str, base: Path | None = None) -> tuple[str, dict[str, Any]]:
    path = resolve_nfc_path(raw, base)
    if not path.is_file():
        raise ValueError(f"{label} does not exist or is not a file: {raw}")
    data = path.read_bytes()
    if not data.strip():
        raise ValueError(f"{label} is empty: {path}")
    if len(data) > MAX_CONTEXT_BYTES:
        raise ValueError(f"{label} exceeds {MAX_CONTEXT_BYTES} bytes: {path} ({len(data)} bytes)")
    text = data.decode("utf-8", errors="replace")
    meta = {
        "path": str(path),
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    return text, meta


def check_packet_fields(prompt_text: str) -> list[str]:
    """Return the 6-field packet headers missing from a prompt (header = field name at line start)."""
    missing = []
    for field in PACKET_FIELDS:
        pattern = r"(?im)^[\s#>*\-\d.)\[`]*" + field + r"\b[*`\]]*\s*(?:[:\uFF1A]|$)"
        if not re.search(pattern, prompt_text):
            missing.append(field)
    return missing


def family_of(model: str | None, backend: str | None) -> str | None:
    """Model family comes from the model name, not the backend: agy can run Claude models."""
    name = (model or "").lower()
    if re.search(r"claude|opus|sonnet|haiku|fable|mythos", name):
        return "anthropic"
    if re.search(r"gemini|gemma|orchestrator|carbon|neon|hydrogen|argon", name):
        return "google"
    if re.search(r"gpt|codex|^o\d|\b(?:sol|astra|luna)\b", name):
        return "openai"
    return {"codex-exec": "openai", "claude": "anthropic", "gemini": "google"}.get(backend or "")


def model_match(requested: str | None, observed: str | None) -> str:
    if not observed:
        return "unobserved"
    if not requested:
        return "unrequested"
    obs = re.sub(r"\[.*?\]$", "", observed.strip().lower())
    req = re.sub(r"\[.*?\]$", "", requested.strip().lower())
    if obs == req:
        return "exact"
    if req in MODEL_ALIASES and req in obs:
        return "alias"
    return "mismatch"


def classify_failure(text: str) -> str | None:
    low = text.lower()
    if re.search(r"not supported when using|model metadata for|unknown model|invalid model|model .{0,60}(not found|does not exist|not available|is not supported)", low):
        return "model_unavailable"
    if re.search(r"resource_exhausted|quota|\b429\b|usage limit|rate limit|limit reached|out of credits", low):
        return "quota_exhausted"
    if re.search(r"budget", low):
        return "budget_exceeded"
    if re.search(r"\b401\b|unauthorized|not logged in|please log in|oauth|authentication", low):
        return "auth_error"
    return None


def path_outside(raw: str, root: Path) -> bool:
    try:
        cand = Path(raw).expanduser()
        if not cand.is_absolute():
            cand = root / cand
        resolved = cand.resolve()
        root_res = root.resolve()
        return not (resolved == root_res or root_res in resolved.parents)
    except (OSError, ValueError):
        return True


def load_builder_report(raw: str) -> dict[str, Any]:
    path = Path(raw).expanduser()
    if path.is_dir():
        path = path / "report.json"
    if not path.is_file():
        raise ValueError(f"--critic-of report not found: {raw}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or "backend" not in data:
        raise ValueError(f"--critic-of is not an assemble report: {path}")
    family = data.get("model_family") or family_of(
        data.get("effective_model") or data.get("observed_model") or data.get("requested_model"), data.get("backend")
    )
    return {
        "report": str(path.resolve()),
        "status": data.get("status"),
        "family": family,
        "model": data.get("effective_model") or data.get("observed_model") or data.get("requested_model"),
        "touched_files": [p for p in (data.get("applied_files") or data.get("touched_files") or []) if isinstance(p, str)],
    }


def hash_file_signature(path: Path) -> str:
    try:
        st = path.lstat()
    except OSError:
        return "MISSING"
    if os.path.islink(path):
        try:
            target = os.readlink(path)
        except OSError:
            target = "?"
        return f"SYMLINK:{target}"
    if not path.is_file():
        return f"OTHER:{st.st_mode}"
    if st.st_size > MAX_HASH_FILE_BYTES:
        return f"LARGE:{st.st_size}:{st.st_mtime_ns}"
    h = hashlib.sha256()
    try:
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
    except OSError:
        return f"UNREADABLE:{st.st_size}:{st.st_mtime_ns}"
    return f"SHA256:{h.hexdigest()}"


def _excluded(full: Path, excl: Path | None) -> bool:
    return bool(excl and (full == excl or excl in full.parents))


def snapshot_workspace(workspace: Path, exclude_dir: Path | None = None) -> dict[str, Any]:
    """Capture workspace state.

    git workspace: porcelain status + content hash for tracked/untracked files, plus ignored files
    (content hash for single files, size+mtime for files inside ignored directories).
    Directories named in SKIP_WALK_DIRS are never watched and are listed in `blind`.
    """
    excl = exclude_dir.resolve() if exclude_dir is not None else None
    state: dict[str, str] = {}
    ignored: set[str] = set()
    blind: set[str] = set()
    if (workspace / ".git").exists():
        try:
            proc = subprocess.run(
                ["git", "status", "--porcelain=v1", "-z", "-uall", "--no-renames"],
                cwd=workspace, capture_output=True, timeout=30,
            )
            if proc.returncode == 0:
                for entry in proc.stdout.split(b"\0"):
                    if len(entry) < 4:
                        continue
                    status_xy = entry[:2].decode("utf-8", errors="replace")
                    rel_raw = entry[3:].decode("utf-8", errors="surrogateescape")
                    rel_norm = unicodedata.normalize("NFC", rel_raw)
                    skip_at = next((i for i, part in enumerate(Path(rel_norm).parts) if part in SKIP_WALK_DIRS), None)
                    if skip_at is not None:
                        blind.add("/".join(Path(rel_norm).parts[: skip_at + 1]))
                        continue
                    if _excluded((workspace / rel_raw).resolve(), excl):
                        continue
                    state[rel_norm] = f"{status_xy}|{hash_file_signature(workspace / rel_raw)}"
                ign = subprocess.run(
                    ["git", "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory"],
                    cwd=workspace, capture_output=True, timeout=30,
                )
                budget = MAX_IGNORED_ENTRIES
                for entry in ign.stdout.split(b"\0") if ign.returncode == 0 else []:
                    if not entry:
                        continue
                    rel_raw = entry.decode("utf-8", errors="surrogateescape")
                    rel_clean = rel_raw.rstrip("/")
                    rel_norm = unicodedata.normalize("NFC", rel_clean)
                    parts = Path(rel_clean).parts
                    if any(part in SKIP_WALK_DIRS for part in parts):
                        blind.add(rel_norm)
                        continue
                    full = workspace / rel_clean
                    if _excluded(full.resolve(), excl):
                        continue
                    if rel_raw.endswith("/") and full.is_dir() and not full.is_symlink():
                        for root, dirs, files in os.walk(full):
                            kept = []
                            for d in dirs:
                                if d in SKIP_WALK_DIRS:
                                    blind.add(unicodedata.normalize("NFC", (Path(root) / d).relative_to(workspace).as_posix()))
                                else:
                                    kept.append(d)
                            dirs[:] = kept
                            for fname in files:
                                if budget <= 0:
                                    blind.add(rel_norm + " (truncated)")
                                    break
                                fpath = Path(root) / fname
                                try:
                                    st = fpath.lstat()
                                    sig = f"STAT:{st.st_size}:{st.st_mtime_ns}"
                                except OSError:
                                    sig = "MISSING"
                                key = unicodedata.normalize("NFC", fpath.relative_to(workspace).as_posix())
                                state[key] = "!!|" + sig
                                ignored.add(key)
                                budget -= 1
                    else:
                        state[rel_norm] = "!!|" + hash_file_signature(full)
                        ignored.add(rel_norm)
                return {"method": "git-porcelain-sha256+ignored", "state": state, "ignored": ignored, "blind": sorted(blind)}
        except (OSError, subprocess.TimeoutExpired):
            state, ignored, blind = {}, set(), set()

    for root, dirs, files in os.walk(workspace):
        root_path = Path(root).resolve()
        if _excluded(root_path, excl):
            dirs[:] = []
            continue
        kept = []
        for d in dirs:
            if d in SKIP_WALK_DIRS:
                blind.add(unicodedata.normalize("NFC", (Path(root) / d).relative_to(workspace).as_posix()))
            elif not (excl and (root_path / d).resolve() == excl):
                kept.append(d)
        dirs[:] = kept
        for fname in files:
            fpath = Path(root) / fname
            try:
                rel = fpath.relative_to(workspace).as_posix()
            except ValueError:
                continue
            state[unicodedata.normalize("NFC", rel)] = hash_file_signature(fpath)
    return {"method": "walk-sha256", "state": state, "ignored": ignored, "blind": sorted(blind)}


def compute_workspace_delta(pre: dict[str, str], post: dict[str, str]) -> list[str]:
    changed: set[str] = set()
    for rel, post_sig in post.items():
        if pre.get(rel) != post_sig:
            changed.add(rel)
    for rel, pre_sig in pre.items():
        if rel not in post:
            changed.add(rel)
    return sorted(changed)


def normalize_owned_paths(workspace: Path, raw_owned: list[str]) -> list[str]:
    normalized: list[str] = []
    ws_resolved = workspace.resolve()
    for raw in raw_owned:
        cand = Path(raw).expanduser()
        if not cand.is_absolute():
            cand = ws_resolved / cand
        cand_resolved = cand.resolve()
        try:
            rel = cand_resolved.relative_to(ws_resolved).as_posix()
        except ValueError as exc:
            raise ValueError(f"--owned-path must reside inside workspace ({ws_resolved}): {raw}") from exc
        rel_nfc = unicodedata.normalize("NFC", rel.rstrip("/"))
        normalized.append(rel_nfc or ".")
    return sorted(set(normalized))


def is_path_owned(rel_path: str, owned_prefixes: list[str]) -> bool:
    rel_nfc = unicodedata.normalize("NFC", rel_path.lstrip("./"))
    for prefix in owned_prefixes:
        if prefix == ".":
            return True
        if rel_nfc == prefix or rel_nfc.startswith(prefix + "/"):
            return True
    return False


def create_isolated_worktree(workspace: Path, wt_dir: Path, sync_env: bool = True) -> None:
    """Create a detached git worktree with current uncommitted files and runtime deps synced."""
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(wt_dir), "HEAD"],
        cwd=workspace,
        check=True,
        capture_output=True,
        timeout=20,
    )
    # Symlink ignored top-level runtime dependency directories so typecheckers/pytest work without copying GBs
    for dep_name in WORKTREE_SYMLINK_DIRS:
        ws_dep = workspace / dep_name
        wt_dep = wt_dir / dep_name
        if ws_dep.is_dir() and not wt_dep.exists() and not wt_dep.is_symlink():
            os.symlink(ws_dep, wt_dep)

    proc = subprocess.run(
        ["git", "status", "--porcelain=v1", "-z", "-uall", "--no-renames"],
        cwd=workspace,
        check=True,
        capture_output=True,
        timeout=15,
    )
    for entry in proc.stdout.split(b"\0"):
        if len(entry) < 4:
            continue
        rel_raw = entry[3:].decode("utf-8", errors="surrogateescape")
        src = workspace / rel_raw
        dst = wt_dir / rel_raw
        if src.is_file() or src.is_symlink():
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists() or dst.is_symlink():
                dst.unlink()
            shutil.copy2(src, dst, follow_symlinks=False)
        elif not src.exists() and dst.exists():
            dst.unlink()

    if sync_env:
        ign = subprocess.run(
            ["git", "ls-files", "-z", "--others", "--ignored", "--exclude-standard"],
            cwd=workspace,
            capture_output=True,
            timeout=15,
        )
        for entry in ign.stdout.split(b"\0") if ign.returncode == 0 else []:
            if not entry:
                continue
            rel_raw = entry.decode("utf-8", errors="surrogateescape")
            rel_path = Path(rel_raw)
            if any(part in SKIP_WALK_DIRS for part in rel_path.parts):
                continue
            fname = rel_path.name
            if not (fname == ".env" or fname.startswith(".env.")):
                continue
            src = workspace / rel_raw
            dst = wt_dir / rel_raw
            try:
                if not src.is_file() or src.is_symlink() or src.lstat().st_size > MAX_SYNC_ENV_BYTES:
                    continue
            except OSError:
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists() or dst.is_symlink():
                dst.unlink()
            shutil.copy2(src, dst, follow_symlinks=False)


def apply_worktree_changes(wt_dir: Path, workspace: Path, touched_files: list[str]) -> None:
    for rel in touched_files:
        src = wt_dir / rel
        dst = workspace / rel
        if src.is_file() or src.is_symlink():
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists() or dst.is_symlink():
                dst.unlink()
            shutil.copy2(src, dst, follow_symlinks=False)
        elif not src.exists() and (dst.exists() or dst.is_symlink()):
            dst.unlink()


def remove_isolated_worktree(workspace: Path, wt_dir: Path) -> None:
    for dep_name in WORKTREE_SYMLINK_DIRS:
        wt_dep = wt_dir / dep_name
        if wt_dep.is_symlink():
            try:
                wt_dep.unlink()
            except OSError:
                pass
    subprocess.run(
        ["git", "worktree", "remove", "--force", str(wt_dir)],
        cwd=workspace,
        capture_output=True,
        timeout=20,
    )
    if wt_dir.exists():
        shutil.rmtree(wt_dir, ignore_errors=True)


def git_head_ok(workspace: Path) -> bool:
    if not (workspace / ".git").exists():
        return False
    try:
        proc = subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=workspace, capture_output=True, timeout=10)
        return proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def create_isolated_copy(workspace: Path, copy_dir: Path, exclude_dir: Path | None) -> None:
    """Copy a non-git workspace (minus SKIP_WALK_DIRS and the output dir) for isolated execution."""
    excl = exclude_dir.resolve() if exclude_dir is not None else None
    count = 0
    total = 0
    for root, dirs, files in os.walk(workspace):
        root_path = Path(root).resolve()
        dirs[:] = [d for d in dirs if d not in SKIP_WALK_DIRS and not (excl and (root_path / d).resolve() == excl)]
        for fname in files:
            try:
                total += (Path(root) / fname).lstat().st_size
            except OSError:
                pass
            count += 1
            if count > MAX_COPY_FILES or total > MAX_COPY_BYTES:
                raise ValueError(
                    f"workspace too large for copy isolation (> {MAX_COPY_FILES} files or {MAX_COPY_BYTES} bytes); "
                    "run from a git repository or pass --in-place"
                )

    def _ignore(directory: str, names: list[str]) -> set[str]:
        base = Path(directory).resolve()
        return {n for n in names if n in SKIP_WALK_DIRS or (excl is not None and (base / n).resolve() == excl)}

    shutil.copytree(workspace, copy_dir, symlinks=True, ignore=_ignore)


def stop_process_group(process: subprocess.Popen[Any], grace_sec: float = 2.0) -> None:
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + grace_sec
    while time.monotonic() < deadline:
        if process.poll() is not None:
            return
        time.sleep(0.05)
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass


def check_tcp_port(host: str, port: int, timeout: float = 0.35) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def read_codex_defaults() -> dict[str, str | None]:
    cfg_path = Path.home() / ".codex" / "config.toml"
    info: dict[str, str | None] = {"model": None, "model_reasoning_effort": None}
    if not cfg_path.is_file():
        return info
    try:
        for raw_line in cfg_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.split("#", 1)[0].strip()
            if line.startswith("["):
                break
            for key in ("model", "model_reasoning_effort"):
                if line.startswith(key) and "=" in line:
                    lhs, rhs = [p.strip() for p in line.split("=", 1)]
                    if lhs == key:
                        info[key] = rhs.strip("\"'")
    except OSError:
        pass
    return info


def cli_version_info(binary_name: str) -> dict[str, Any]:
    resolved = shutil.which(binary_name)
    if not resolved:
        return {"installed": False, "path": None, "version": None}
    try:
        proc = subprocess.run(
            [resolved, "--version"],
            cwd="/tmp",
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=6,
        )
        out = (proc.stdout or proc.stderr or "").strip().splitlines()
        return {
            "installed": proc.returncode == 0,
            "path": resolved,
            "version": out[0][:200] if out else None,
            "returncode": proc.returncode,
        }
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"installed": False, "path": resolved, "version": None, "error": str(exc)}


def read_codex_listed_models() -> list[str]:
    override = os.environ.get("CODEX_MODELS_CACHE")
    cache = Path(override).expanduser() if override else (Path.home() / ".codex" / "models_cache.json")
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    out = []
    for item in data.get("models") or []:
        if isinstance(item, dict) and item.get("visibility") == "list" and isinstance(item.get("slug"), str):
            out.append(item["slug"])
    return out


def resolve_default_model_chain(backend: str, custom_executable: bool = False) -> list[str]:
    if backend == "codex-exec" and (not custom_executable or os.environ.get("CODEX_MODELS_CACHE")):
        listed = read_codex_listed_models()
        if listed:
            ordered = [m for m in CODEX_MODEL_PREFERENCE if m in listed]
            for m in listed:
                if m not in ordered:
                    ordered.append(m)
            return ordered
    return list(DEFAULT_MODEL_CHAIN[backend])


def agy_table(executable: str, subcommand: str, timeout: int = 25) -> list[list[str]]:
    """Run `agy usage` / `agy models` (no model call, no quota) and return tab-separated rows."""
    try:
        proc = subprocess.run(
            [executable, subcommand], cwd="/tmp", capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    return [line.split("\t") for line in (proc.stdout or "").splitlines() if "\t" in line]


def detect_host_session() -> dict[str, str | None]:
    """Identify which agent runtime is currently hosting this invocation."""
    if os.environ.get("CLAUDECODE") or os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CLAUDE_CODE_ENTRYPOINT"):
        return {"runtime": "claude", "family": "anthropic"}
    if os.environ.get("CODEX_SANDBOX") or os.environ.get("CODEX_THREAD_ID") or os.environ.get("CODEX_CI"):
        return {"runtime": "codex-exec", "family": "openai"}
    if os.environ.get("GEMINI_CLI") or os.environ.get("GEMINI_CLI_SESSION"):
        return {"runtime": "gemini", "family": "google"}
    if any(k.startswith(("ANTIGRAVITY_", "AGY_")) for k in os.environ):
        return {"runtime": "agy", "family": "google"}
    return {"runtime": None, "family": None}


def _load_billing_override() -> dict[str, Any] | None:
    raw = (os.environ.get("LLM_ASSEMBLE_BILLING_JSON") or "").strip()
    if not raw:
        return None
    try:
        if raw.startswith("{"):
            text = raw
        else:
            cand = Path(raw).expanduser()
            text = cand.read_text(encoding="utf-8") if cand.is_file() else raw
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _parse_pct(raw: str) -> int | None:
    m = re.search(r"(\d+)\s*%", raw or "")
    return int(m.group(1)) if m else None


def detect_backend_billing(backend: str, executable: str | None) -> dict[str, Any]:
    """Classify runtime authentication and billing mode without ever reading or printing secret values."""
    override = _load_billing_override()
    if override and isinstance(override.get(backend), dict):
        entry = dict(override[backend])
        entry.setdefault("authenticated", entry.get("billing") in ("subscription", "api"))
        entry.setdefault("billing", "none")
        entry.setdefault("auth_method", None)
        entry.setdefault("api_env_present", [k for k in API_KEY_ENV_BY_BACKEND.get(backend, ()) if os.environ.get(k)])
        entry.setdefault("api_env_shadow", entry["api_env_present"] if entry["billing"] == "subscription" else [])
        return entry

    api_env = [k for k in API_KEY_ENV_BY_BACKEND.get(backend, ()) if os.environ.get(k)]
    if not executable:
        return {
            "authenticated": False,
            "billing": "none",
            "auth_method": None,
            "api_env_present": api_env,
            "api_env_shadow": [],
            "detail": "not_installed",
        }

    if backend == "claude":
        probe_env = os.environ.copy()
        if probe_env.get("CLAUDECODE") or probe_env.get("CLAUDE_CODE_SESSION_ID"):
            for k in CLAUDE_SESSION_ENV:
                probe_env.pop(k, None)
        data: dict[str, Any] = {}
        try:
            proc = subprocess.run(
                [executable, "auth", "status"],
                cwd="/tmp",
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=probe_env,
                timeout=4,
            )
            raw = (proc.stdout or "").strip()
            if raw.startswith("{"):
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    data = parsed
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
            data = {}
        method = str(data.get("authMethod") or "").lower()
        oauth_ok = bool(data.get("loggedIn")) and method in ("oauth_token", "claude.ai", "oauth")
        if oauth_ok:
            return {
                "authenticated": True,
                "billing": "subscription",
                "auth_method": data.get("authMethod"),
                "api_env_present": api_env,
                "api_env_shadow": list(api_env),
                "detail": "claude_oauth_subscription",
            }
        if api_env or (bool(data.get("loggedIn")) and method == "api_key"):
            return {
                "authenticated": True,
                "billing": "api",
                "auth_method": "api_key",
                "api_env_present": api_env,
                "api_env_shadow": [],
                "detail": "anthropic_api_key",
            }
        return {
            "authenticated": False,
            "billing": "none",
            "auth_method": None,
            "api_env_present": api_env,
            "api_env_shadow": [],
            "detail": "not_logged_in",
        }

    if backend == "codex-exec":
        out = ""
        try:
            proc = subprocess.run(
                [executable, "login", "status"],
                cwd="/tmp",
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=4,
            )
            out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip().lower()
        except (OSError, subprocess.TimeoutExpired):
            out = ""
        if "chatgpt" in out and "not logged in" not in out:
            return {
                "authenticated": True,
                "billing": "subscription",
                "auth_method": "chatgpt_oauth",
                "api_env_present": api_env,
                "api_env_shadow": list(api_env),
                "detail": "chatgpt_subscription",
            }
        if ("api key" in out and "not logged in" not in out) or api_env:
            return {
                "authenticated": True,
                "billing": "api",
                "auth_method": "api_key",
                "api_env_present": api_env,
                "api_env_shadow": [],
                "detail": "openai_api_key",
            }
        return {
            "authenticated": False,
            "billing": "none",
            "auth_method": None,
            "api_env_present": api_env,
            "api_env_shadow": [],
            "detail": "not_logged_in",
        }

    if backend == "gemini":
        selected = ""
        settings_path = Path.home() / ".gemini" / "settings.json"
        if settings_path.is_file():
            try:
                cfg = json.loads(settings_path.read_text(encoding="utf-8", errors="replace"))
                if isinstance(cfg, dict):
                    selected = str(
                        cfg.get("selectedAuthType")
                        or ((cfg.get("security") or {}).get("auth") or {}).get("selectedType")
                        or ""
                    ).lower()
            except (OSError, json.JSONDecodeError):
                selected = ""
        has_oauth_creds = (Path.home() / ".gemini" / "oauth_creds.json").is_file()
        if selected in ("oauth-personal", "oauth") or has_oauth_creds:
            return {
                "authenticated": True,
                "billing": "subscription",
                "auth_method": selected or "oauth-personal",
                "api_env_present": api_env,
                "api_env_shadow": list(api_env),
                "detail": "gemini_oauth",
            }
        if api_env or selected in ("gemini-api-key", "vertex-ai"):
            return {
                "authenticated": True,
                "billing": "api",
                "auth_method": selected or "api_key",
                "api_env_present": api_env,
                "api_env_shadow": [],
                "detail": "gemini_api_key",
            }
        return {
            "authenticated": False,
            "billing": "none",
            "auth_method": None,
            "api_env_present": api_env,
            "api_env_shadow": [],
            "detail": "not_logged_in",
        }

    if backend == "agy":
        rows = agy_table(executable, "usage", timeout=6)
        if rows:
            gemini_pcts: list[int] = []
            claude_pcts: list[int] = []
            for row in rows:
                if len(row) < 3:
                    continue
                pct = _parse_pct(row[2])
                if pct is None:
                    continue
                scope = row[0].lower()
                if "gemini" in scope:
                    gemini_pcts.append(pct)
                elif "claude" in scope or "gpt" in scope:
                    claude_pcts.append(pct)
            return {
                "authenticated": True,
                "billing": "subscription",
                "auth_method": "agy_oauth",
                "api_env_present": api_env,
                "api_env_shadow": list(api_env),
                "quota_remaining_pct": {
                    "google": min(gemini_pcts) if gemini_pcts else None,
                    "anthropic": min(claude_pcts) if claude_pcts else None,
                },
                "detail": "agy_subscription",
            }
        if (Path.home() / ".gemini" / "antigravity-cli").is_dir():
            return {
                "authenticated": True,
                "billing": "subscription",
                "auth_method": "agy_profile",
                "api_env_present": api_env,
                "api_env_shadow": list(api_env),
                "detail": "agy_profile_present",
            }
        return {
            "authenticated": False,
            "billing": "none",
            "auth_method": None,
            "api_env_present": api_env,
            "api_env_shadow": [],
            "detail": "not_logged_in",
        }

    return {
        "authenticated": False,
        "billing": "unknown",
        "auth_method": None,
        "api_env_present": api_env,
        "api_env_shadow": [],
        "detail": "unsupported_backend",
    }


def probe_cache_path() -> Path:
    base = Path(os.environ.get("LLM_ASSEMBLE_CACHE_DIR") or (Path.home() / ".cache" / "llm-assemble")).expanduser()
    return base / "probe_cache.json"


def load_probe_cache() -> dict[str, Any] | None:
    path = probe_cache_path()
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        ts = float(data.get("saved_at", 0))
        if time.time() - ts > PROBE_CACHE_TTL_SEC:
            return None
        return data
    except (OSError, ValueError, json.JSONDecodeError):
        return None


def save_probe_cache(usable: list[dict[str, Any]], agy_listed: list[str] | None = None) -> None:
    path = probe_cache_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        private_write_json(
            path,
            {
                "saved_at": time.time(),
                "runner_version": RUNNER_VERSION,
                "usable": usable,
                "agy_listed_models": agy_listed or [],
            },
        )
    except OSError:
        pass


def _default_binary_for(backend: str) -> str:
    return {"codex-exec": "codex", "claude": "claude", "gemini": "gemini", "agy": "agy"}[backend]


def resolve_route(
    requested_backend: str,
    requested_model: str | None,
    billing_policy: str = "subscription-first",
    allow_api: bool = False,
    has_budget_flag: bool = False,
    family_filter: str = "any",
    different_from: list[str] | None = None,
    mode: str = "read-only",
    effort: str = "medium",
    use_cache: bool = True,
    explicit_executable: str | None = None,
) -> dict[str, Any]:
    """Select backend, model, family, and billing behavior according to subscription-first policy."""
    host = detect_host_session()
    excluded: set[str] = set()
    notes: list[str] = []
    for raw in different_from or []:
        for tok in raw.split(","):
            t = tok.strip().lower()
            if not t:
                continue
            if t == "host":
                if host["family"]:
                    excluded.add(host["family"])
                else:
                    notes.append("host_family_undetected")
            elif t in FAMILIES:
                excluded.add(t)

    cache = load_probe_cache() if use_cache else None
    cached_usable = (cache or {}).get("usable") or []
    cached_agy_models = (cache or {}).get("agy_listed_models") or []
    billing_override = _load_billing_override()

    def pick_model_for(backend: str, target_family: str | None, exe_path: str | None) -> str | None:
        if requested_model is not None:
            return requested_model
        for item in cached_usable:
            if item.get("backend") == backend and (not target_family or item.get("family") == target_family):
                if item.get("model"):
                    return str(item["model"])
        if backend == "codex-exec":
            chain = resolve_default_model_chain("codex-exec", custom_executable=bool(explicit_executable))
            return chain[0] if chain else None
        if backend == "claude":
            return "sonnet" if effort == "low" else "opus"
        if backend == "gemini":
            return None
        if backend == "agy":
            listed = list(cached_agy_models)
            if not listed and exe_path and not billing_override:
                listed = [row[0] for row in agy_table(exe_path, "models", timeout=8) if row and row[0]]
            fam_key = "claude" if target_family == "anthropic" else "gemini"
            tier = "low" if effort == "low" else "high"
            for cand in listed:
                low_c = cand.lower()
                if fam_key in low_c and tier in low_c:
                    return cand
            for cand in listed:
                if fam_key in cand.lower():
                    return cand
            return None
        return None

    # Explicit backend path
    if requested_backend != "auto":
        exe = (
            str(Path(explicit_executable).expanduser().resolve())
            if explicit_executable and "/" in explicit_executable
            else shutil.which(explicit_executable or _default_binary_for(requested_backend))
        )
        check_billing = bool(billing_override) or (explicit_executable is None)
        binfo = detect_backend_billing(requested_backend, exe) if check_billing else {
            "authenticated": True,
            "billing": "unknown",
            "auth_method": "custom_executable",
            "api_env_present": [],
            "api_env_shadow": [],
            "detail": "custom_executable",
        }
        if binfo["billing"] == "api" and billing_policy == "subscription-only" and not allow_api:
            return {
                "ok": False,
                "status": "billing_blocked",
                "error": (
                    f"backend {requested_backend} is authenticated via pay-per-token API key, "
                    "which is blocked under --billing subscription-only (pass --allow-api to permit)"
                ),
                "billing_info": binfo,
            }
        fam = family_of(requested_model, requested_backend)
        strip_shadow = binfo["billing"] == "subscription" and billing_policy != "any" and bool(binfo.get("api_env_shadow"))
        return {
            "ok": True,
            "backend": requested_backend,
            "model": requested_model,
            "family": fam,
            "billing": binfo["billing"],
            "billing_policy": billing_policy,
            "strip_api_shadow": strip_shadow,
            "api_env_shadow": binfo.get("api_env_shadow") or [],
            "host_session": host,
            "reason": "explicit_backend",
            "notes": notes,
        }

    # Auto routing across installed & authenticated backends
    priority = (
        ("codex-exec", "claude", "gemini", "agy")
        if mode == "write"
        else ("claude", "codex-exec", "gemini", "agy")
    )
    candidates: list[dict[str, Any]] = []
    skipped_api: list[dict[str, Any]] = []
    for idx, backend in enumerate(priority):
        if billing_override and backend in billing_override:
            exe = shutil.which(_default_binary_for(backend)) or f"/virtual/{_default_binary_for(backend)}"
        else:
            exe = shutil.which(_default_binary_for(backend))
        if not exe:
            continue
        binfo = detect_backend_billing(backend, exe)
        if not binfo.get("authenticated"):
            continue
        fam = family_of(requested_model, backend) or ("google" if backend == "agy" else None)
        if not fam:
            continue
        if family_filter != "any" and fam != family_filter:
            continue
        if fam in excluded:
            continue
        qmap = binfo.get("quota_remaining_pct") if isinstance(binfo.get("quota_remaining_pct"), dict) else {}
        if qmap.get(fam) == 0:
            notes.append(f"skipped_{backend}_quota_0pct")
            continue
        cached_hit = any(u.get("backend") == backend and u.get("family") == fam for u in cached_usable)
        cand = {
            "backend": backend,
            "family": fam,
            "billing": binfo["billing"],
            "auth_method": binfo.get("auth_method"),
            "api_env_shadow": binfo.get("api_env_shadow") or [],
            "cached_ok": cached_hit,
            "priority": idx,
            "executable": exe,
        }
        if binfo["billing"] == "api" and billing_policy == "subscription-only" and not allow_api:
            skipped_api.append(cand)
            continue
        candidates.append(cand)

    if not candidates:
        if skipped_api:
            return {
                "ok": False,
                "status": "billing_blocked",
                "error": (
                    "no matching subscription runtime available; API-billed runtimes skipped under "
                    f"--billing subscription-only: {', '.join(c['backend'] for c in skipped_api)} "
                    "(pass --allow-api or --billing subscription-first)"
                ),
                "skipped_api": [{"backend": c["backend"], "family": c["family"]} for c in skipped_api],
                "host_session": host,
                "excluded_families": sorted(excluded),
            }
        return {
            "ok": False,
            "status": "no_route",
            "error": (
                "no installed and authenticated runtime matches the requested constraints "
                f"(family={family_filter}, different_from={sorted(excluded)}, billing={billing_policy})"
            ),
            "host_session": host,
            "excluded_families": sorted(excluded),
            "notes": notes,
        }

    sub_cands = [c for c in candidates if c["billing"] == "subscription"]
    api_cands = [c for c in candidates if c["billing"] == "api"]
    if billing_policy == "subscription-first":
        if sub_cands:
            pool = sub_cands
            reason = "subscription_preferred"
        else:
            pool = api_cands or candidates
            reason = "api_fallback_explicit_budget" if (allow_api or has_budget_flag) else "api_fallback_no_subscription"
    elif billing_policy == "subscription-only":
        pool = sub_cands if not allow_api else (sub_cands or api_cands)
        reason = "subscription_only" if sub_cands else "api_explicitly_allowed"
    else:
        pool = candidates
        reason = "billing_any_subscription_tiebreak"

    pool.sort(key=lambda c: (0 if c["billing"] == "subscription" else 1, 0 if c["cached_ok"] else 1, c["priority"]))
    chosen = pool[0]
    chosen_model = pick_model_for(chosen["backend"], chosen["family"], chosen["executable"])
    strip_shadow = chosen["billing"] == "subscription" and billing_policy != "any" and bool(chosen["api_env_shadow"])
    return {
        "ok": True,
        "backend": chosen["backend"],
        "model": chosen_model,
        "family": chosen["family"],
        "billing": chosen["billing"],
        "billing_policy": billing_policy,
        "strip_api_shadow": strip_shadow,
        "api_env_shadow": chosen["api_env_shadow"],
        "host_session": host,
        "excluded_families": sorted(excluded),
        "candidates_considered": [
            {"backend": c["backend"], "family": c["family"], "billing": c["billing"], "cached_ok": c["cached_ok"]}
            for c in candidates
        ],
        "reason": reason,
        "notes": notes,
    }


def cmd_route(args: argparse.Namespace) -> int:
    route = resolve_route(
        requested_backend=args.backend,
        requested_model=args.model,
        billing_policy=args.billing,
        allow_api=args.allow_api,
        has_budget_flag=bool(args.max_budget_usd),
        family_filter=args.family,
        different_from=args.different_from,
        mode=args.mode,
        effort=args.effort,
        use_cache=not args.no_cache,
    )
    print(json.dumps(route, indent=2, ensure_ascii=False))
    return 0 if route.get("ok") else 2


def run_self_probe(backend: str, model: str | None, timeout: int) -> dict[str, Any]:
    """Probe a backend/model through the real `run` path so the probe proves what a worker will use."""
    with tempfile.TemporaryDirectory(prefix="llm-assemble-probe-") as tmp:
        root = Path(tmp)
        ws = root / "ws"
        ws.mkdir()
        prompt = root / "prompt.md"
        prompt.write_text("Reply with the single token READY.\n", encoding="utf-8")
        out = root / "out"
        cmd = [
            sys.executable, "-B", str(Path(__file__).resolve()), "run", "--backend", backend,
            "--effort", "low", "--mode", "read-only", "--in-place", "--allow-loose-packet", "--no-fallback",
            "--workspace", str(ws), "--prompt-file", str(prompt), "--output-dir", str(out),
            "--timeout", str(timeout),
        ]
        if model:
            cmd += ["--model", model]
        t0 = time.monotonic()
        try:
            subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 30)
        except subprocess.TimeoutExpired:
            return {"backend": backend, "model": model, "ok": False, "status": "timeout"}
        report: dict[str, Any] = {}
        if (out / "report.json").is_file():
            report = json.loads((out / "report.json").read_text(encoding="utf-8"))
        ok = report.get("status") == "completed" and "READY" in (report.get("result_excerpt") or "")
        return {
            "backend": backend,
            "model": model,
            "observed_model": report.get("observed_model"),
            "family": report.get("model_family") or family_of(model, backend),
            "ok": ok,
            "status": report.get("status") or "no_report",
            "failure_class": report.get("failure_class"),
            "detail": (report.get("error_excerpt") or "")[:240],
            "latency_ms": round((time.monotonic() - t0) * 1000),
        }


def cmd_doctor(args: argparse.Namespace) -> int:
    runtimes = {name: cli_version_info(bin_name) for name, bin_name in (
        ("codex-exec", "codex"),
        ("claude", "claude"),
        ("gemini", "gemini"),
        ("agy", "agy"),
    )}
    billing = {
        name: detect_backend_billing(name, info["path"] if info.get("installed") else None)
        for name, info in runtimes.items()
    }
    host_session = detect_host_session()
    ws_ports = {
        str(port): check_tcp_port("127.0.0.1", port)
        for port in range(8787, 8792)
    }
    report: dict[str, Any] = {
        "runner_version": RUNNER_VERSION,
        "status": "ok" if any(r["installed"] for r in runtimes.values()) else "no_runtimes",
        "host_session": host_session,
        "runtimes": runtimes,
        "billing": billing,
        "subscription_backends": [name for name, b in billing.items() if b.get("billing") == "subscription"],
        "api_backends": [name for name, b in billing.items() if b.get("billing") == "api"],
        "codex_config_defaults": read_codex_defaults(),
        "codex_listed_models": read_codex_listed_models(),
        "codex_ws_ports": ws_ports,
        "inside_claude_session": bool(os.environ.get("CLAUDECODE") or os.environ.get("CLAUDE_CODE_SESSION_ID")),
    }
    if args.probe:
        overrides: dict[str, list[str]] = {}
        for raw in args.probe_model:
            backend, _, model = raw.partition("=")
            if backend not in BACKENDS or not model:
                print(json.dumps({"status": "invalid_args", "error": f"--probe-model expects backend=model: {raw}"}), file=sys.stderr)
                return 2
            overrides.setdefault(backend, []).append(model)

        targets: list[tuple[str, str | None]] = []
        if runtimes["codex-exec"]["installed"]:
            models = overrides.get("codex-exec")
            if models is None:
                models = []
                for m in resolve_default_model_chain("codex-exec") + DEFAULT_MODEL_CHAIN["codex-exec"] + report["codex_listed_models"]:
                    if m not in models:
                        models.append(m)
                models = models[:3]
            targets += [("codex-exec", m) for m in models]
        if runtimes["claude"]["installed"]:
            targets += [("claude", m) for m in (overrides.get("claude") or DEFAULT_MODEL_CHAIN["claude"][:1])]
        if runtimes["gemini"]["installed"]:
            g_models = overrides.get("gemini")
            targets += [("gemini", m) for m in (g_models if g_models is not None else [None])]
        agy_listed: list[str] = []
        if runtimes["agy"]["installed"]:
            agy_bin = runtimes["agy"]["path"]
            report["agy_quota"] = [
                {"scope": row[0], "window": row[1], "remaining": row[2], "resets_at": row[3] if len(row) > 3 else None}
                for row in agy_table(agy_bin, "usage") if len(row) >= 3
            ]
            agy_listed = [row[0] for row in agy_table(agy_bin, "models") if row and row[0]]
            report["agy_listed_models"] = agy_listed
            models = overrides.get("agy")
            if models is None:
                models = []
                for fam_key, preferred in (("gemini", "gemini-4-neon-low"), ("claude", "claude-sonnet-5-5-low")):
                    pick = preferred if preferred in agy_listed else next((m for m in agy_listed if fam_key in m), None)
                    if pick:
                        models.append(pick)
            targets += [("agy", m) for m in models]

        results: list[dict[str, Any]] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(targets))) as pool:
            futures = [pool.submit(run_self_probe, backend, model, args.timeout) for backend, model in targets]
            for fut in futures:
                results.append(fut.result())
        report["availability"] = results
        usable = [r for r in results if r["ok"]]
        report["usable"] = [{"backend": r["backend"], "model": r["model"], "family": r["family"]} for r in usable]
        report["usable_families"] = sorted({r["family"] for r in usable if r["family"]})
        report["cross_family_possible"] = len(report["usable_families"]) >= 2
        save_probe_cache(report["usable"], agy_listed)

    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["status"] == "ok" else 1


def validate_review_payload(payload: Any) -> tuple[bool, str | None]:
    if not isinstance(payload, dict):
        return False, "structured output is not a JSON object"
    for key in REVIEW_SCHEMA["required"]:
        if key not in payload:
            return False, f"missing required field: {key}"
    if payload["verdict"] not in ("pass", "needs_changes", "blocked"):
        return False, f"invalid verdict: {payload['verdict']}"
    if not isinstance(payload["findings"], list):
        return False, "findings must be a list"
    for idx, item in enumerate(payload["findings"]):
        if not isinstance(item, dict):
            return False, f"finding[{idx}] is not an object"
        for fkey in ("severity", "category", "title", "file", "line", "evidence", "recommendation"):
            if fkey not in item:
                return False, f"finding[{idx}] missing {fkey}"
    return True, None


def _json_lines(path: Path) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    if not path.is_file():
        return events
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        raw = raw.strip()
        if not raw.startswith("{"):
            continue
        try:
            ev = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(ev, dict):
            events.append(ev)
    return events


def parse_codex_events(events_path: Path, last_msg_path: Path) -> dict[str, Any]:
    observed_model: str | None = None
    thread_id: str | None = None
    usage: dict[str, Any] | None = None
    agent_messages: list[str] = []
    commands: list[str] = []
    errors: list[str] = []
    for ev in _json_lines(events_path):
        etype = ev.get("type")
        if etype == "thread.started":
            thread_id = ev.get("thread_id") or thread_id
        elif etype == "turn.completed" and isinstance(ev.get("usage"), dict):
            usage = ev["usage"]
        elif etype == "error" and isinstance(ev.get("message"), str):
            errors.append(ev["message"])
        elif etype == "turn.failed" and isinstance(ev.get("error"), dict):
            errors.append(str(ev["error"].get("message") or ""))
        if isinstance(ev.get("model"), str):
            observed_model = ev["model"]
        item = ev.get("item")
        if isinstance(item, dict) and etype == "item.completed":
            if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                agent_messages.append(item["text"])
            elif item.get("type") == "command_execution" and isinstance(item.get("command"), str):
                commands.append(item["command"])
            elif item.get("type") == "error" and isinstance(item.get("message"), str):
                errors.append(item["message"])
    result_text = None
    if last_msg_path.is_file():
        txt = last_msg_path.read_text(encoding="utf-8", errors="replace").strip()
        if txt:
            result_text = txt
    if result_text is None and agent_messages:
        result_text = agent_messages[-1]
    return {
        "observed_model": observed_model,
        "session_id": thread_id,
        "usage": usage,
        "shell_commands": commands,
        "observed_files": [],
        "observed_access": list(commands),
        "error_text": "\n".join(dict.fromkeys(e for e in errors if e)),
        "cli_is_error": any("turn.failed" == ev.get("type") for ev in _json_lines(events_path)),
        "result_text": result_text,
    }


def parse_claude_events(events_path: Path, exec_root: Path) -> dict[str, Any]:
    observed_models: list[str] = []
    session_id: str | None = None
    final_event: dict[str, Any] | None = None
    tool_calls: dict[str, dict[str, Any]] = {}
    failed_ids: set[str] = set()
    rate_limit: dict[str, Any] | None = None
    for ev in _json_lines(events_path):
        if isinstance(ev.get("session_id"), str):
            session_id = ev["session_id"]
        etype = ev.get("type")
        if etype == "system" and isinstance(ev.get("model"), str):
            if ev["model"] not in observed_models:
                observed_models.append(ev["model"])
        elif etype == "assistant":
            msg = ev.get("message") or {}
            if isinstance(msg.get("model"), str) and msg["model"] not in observed_models:
                observed_models.append(msg["model"])
            for block in msg.get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_use" and isinstance(block.get("name"), str):
                    tool_calls[str(block.get("id"))] = {"name": block["name"], "input": block.get("input") or {}}
        elif etype == "user":
            content = (ev.get("message") or {}).get("content")
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("is_error"):
                    failed_ids.add(str(block.get("tool_use_id")))
        elif etype == "rate_limit_event" and isinstance(ev.get("rate_limit_info"), dict):
            rate_limit = ev["rate_limit_info"]
        elif etype == "result":
            final_event = ev
    final = final_event or {}
    result_text = final.get("result")
    structured = final.get("structured_output")
    if result_text is None and structured is not None:
        result_text = json.dumps(structured, ensure_ascii=False)

    shell_commands: list[str] = []
    observed_files: list[str] = []
    observed_access: list[str] = []
    outside_writes: list[str] = []
    for call_id, call in tool_calls.items():
        name, inp = call["name"], call["input"] if isinstance(call["input"], dict) else {}
        target = inp.get("file_path") or inp.get("notebook_path") or inp.get("path")
        if name == "Bash" and isinstance(inp.get("command"), str):
            shell_commands.append(inp["command"])
            observed_access.append(inp["command"])
        elif isinstance(target, str):
            observed_files.append(target)
            observed_access.append(target)
            if name in CLAUDE_WRITE_TOOLS and call_id not in failed_ids and path_outside(target, exec_root):
                outside_writes.append(target)
    is_error = bool(final.get("is_error"))
    return {
        "observed_model": observed_models[0] if observed_models else None,
        "observed_models": observed_models,
        "session_id": session_id,
        "tool_uses": [c["name"] for c in tool_calls.values()],
        "shell_commands": shell_commands,
        "observed_files": observed_files,
        "observed_access": observed_access,
        "outside_writes": outside_writes,
        "denied_actions": final.get("permission_denials") or [],
        "cli_is_error": is_error,
        "cli_subtype": final.get("subtype"),
        "error_text": f"{final.get('subtype') or ''}\n{result_text or ''}" if is_error else "",
        "structured_output": structured,
        "result_text": result_text,
        "usage": final.get("usage"),
        "model_usage": final.get("modelUsage"),
        "cost_usd": final.get("total_cost_usd"),
        "num_turns": final.get("num_turns"),
        "rate_limit": rate_limit,
    }


def parse_agy_output(events_path: Path, exec_root: Path) -> dict[str, Any]:
    """Parse `agy --output-format stream-json` (init / step_update / result events)."""
    events = _json_lines(events_path)
    init: dict[str, Any] = {}
    result: dict[str, Any] = {}
    shell_commands: list[str] = []
    observed_files: list[str] = []
    observed_access: list[str] = []
    outside_writes: list[str] = []
    tool_uses: list[str] = []
    for ev in events:
        kind = ev.get("event")
        if kind == "init" and isinstance(ev.get("init"), dict):
            init = ev["init"]
        elif kind == "result" and isinstance(ev.get("result"), dict):
            result = ev["result"]
        elif kind == "step_update" and isinstance(ev.get("step_update"), dict):
            step = ev["step_update"]
            if step.get("step_type") != "tool" or step.get("state") == "ACTIVE":
                continue
            info = step.get("tool_info") if isinstance(step.get("tool_info"), dict) else {}
            name = str(step.get("tool_name") or info.get("name") or "")
            params = info.get("parameters") if isinstance(info.get("parameters"), dict) else {}
            tool_uses.append(name)
            failed = step.get("state") == "ERROR" or "error" in info
            if name == "run_command":
                cmd_val = params.get("CommandLine") or params.get("command")
                if isinstance(cmd_val, str) and cmd_val.strip():
                    shell_commands.append(cmd_val)
                    observed_access.append(cmd_val)
                continue
            for key in AGY_PATH_PARAM_KEYS:
                value = params.get(key)
                if not isinstance(value, str) or not value.strip():
                    continue
                observed_files.append(value)
                observed_access.append(value)
                if name in AGY_WRITE_TOOLS and not failed and path_outside(value, exec_root):
                    outside_writes.append(value)
    if not init and not result and len(events) == 1:
        result = events[0]  # legacy single-object `--output-format json`
    status = result.get("status")
    text = result.get("response") or result.get("result") or result.get("text")
    structured = result.get("structured_output")
    if not text and structured is not None:
        text = json.dumps(structured, ensure_ascii=False)
    return {
        "observed_model": init.get("model") or result.get("model"),
        "session_id": result.get("conversation_id") or ev_conversation(events),
        "tool_uses": tool_uses,
        "shell_commands": shell_commands,
        "observed_files": observed_files,
        "observed_access": observed_access,
        "outside_writes": outside_writes,
        "denied_actions": result.get("denied_actions") or [],
        "cli_is_error": bool(status) and status != "SUCCESS",
        "cli_subtype": status,
        "error_text": str(result.get("error") or ""),
        "structured_output": structured,
        "result_text": text.strip() if isinstance(text, str) and text.strip() else None,
        "usage": result.get("usage"),
        "num_turns": result.get("num_turns"),
    }


def ev_conversation(events: list[dict[str, Any]]) -> str | None:
    for ev in events:
        if isinstance(ev.get("conversation_id"), str):
            return ev["conversation_id"]
    return None


def extract_json_object(raw: str) -> Any:
    """Parse JSON from raw text, tolerating optional markdown code fences."""
    cleaned = raw.strip()
    fence = re.match(r"^```(?:json)?\s*\n(.*?)\n```\s*$", cleaned, flags=re.S | re.I)
    if fence:
        cleaned = fence.group(1).strip()
    return json.loads(cleaned)


def load_custom_schema(raw: str | None) -> dict[str, Any] | None:
    if not raw:
        return None
    stripped = raw.strip()
    if stripped.startswith("{"):
        text = stripped
    else:
        cand = Path(stripped).expanduser()
        text = cand.read_text(encoding="utf-8") if cand.is_file() else stripped
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("--json-schema must be a JSON object or path to a JSON schema file")
    return parsed


def parse_gemini_events(events_path: Path, exec_root: Path) -> dict[str, Any]:
    """Parse `@google/gemini-cli` `--output-format stream-json` or single-object `json` output."""
    events = _json_lines(events_path)
    observed_model: str | None = None
    session_id: str | None = None
    assistant_chunks: list[str] = []
    tool_calls: dict[str, dict[str, Any]] = {}
    failed_ids: set[str] = set()
    shell_commands: list[str] = []
    observed_files: list[str] = []
    observed_access: list[str] = []
    outside_writes: list[str] = []
    errors: list[str] = []
    stats: dict[str, Any] | None = None
    result_response: str | None = None
    cli_status: str | None = None

    if len(events) == 1 and "type" not in events[0] and ("response" in events[0] or "error" in events[0]):
        obj = events[0]
        err = obj.get("error")
        if err:
            errors.append(json.dumps(err, ensure_ascii=False) if isinstance(err, dict) else str(err))
        resp = obj.get("response")
        return {
            "observed_model": obj.get("model"),
            "session_id": obj.get("session_id"),
            "tool_uses": [],
            "shell_commands": [],
            "observed_files": [],
            "observed_access": [],
            "outside_writes": [],
            "denied_actions": [],
            "cli_is_error": bool(err),
            "cli_subtype": "error" if err else "success",
            "error_text": "\n".join(errors),
            "structured_output": None,
            "result_text": resp.strip() if isinstance(resp, str) and resp.strip() else None,
            "usage": obj.get("stats") if isinstance(obj.get("stats"), dict) else None,
            "cost_usd": (obj.get("stats") or {}).get("total_cost_usd") if isinstance(obj.get("stats"), dict) else None,
        }

    for ev in events:
        etype = ev.get("type")
        if isinstance(ev.get("session_id"), str):
            session_id = ev["session_id"]
        if isinstance(ev.get("model"), str):
            observed_model = ev["model"]
        if etype == "init":
            if isinstance(ev.get("model"), str):
                observed_model = ev["model"]
        elif etype == "message":
            role = str(ev.get("role") or "").lower()
            content = ev.get("content")
            if role in ("assistant", "model") and isinstance(content, str):
                assistant_chunks.append(content)
        elif etype in ("tool_use", "tool_call"):
            tid = str(ev.get("tool_id") or ev.get("id") or len(tool_calls))
            name = str(ev.get("name") or ev.get("tool_name") or "")
            params = ev.get("arguments") or ev.get("parameters") or ev.get("input") or {}
            tool_calls[tid] = {"name": name, "params": params if isinstance(params, dict) else {}}
        elif etype == "tool_result":
            tid = str(ev.get("tool_id") or ev.get("id") or "")
            if str(ev.get("status") or "").lower() == "error" or ev.get("is_error"):
                failed_ids.add(tid)
        elif etype == "error":
            msg = ev.get("message") or ev.get("error")
            if msg:
                errors.append(str(msg))
        elif etype == "result":
            cli_status = str(ev.get("status") or "")
            if isinstance(ev.get("stats"), dict):
                stats = ev["stats"]
            if isinstance(ev.get("response"), str) and ev["response"].strip():
                result_response = ev["response"].strip()
            if ev.get("error"):
                errors.append(str(ev["error"]))

    for tid, call in tool_calls.items():
        name, params = call["name"], call["params"]
        if name in GEMINI_SHELL_TOOLS:
            cmd_val = params.get("command") or params.get("CommandLine") or params.get("cmd")
            if isinstance(cmd_val, str) and cmd_val.strip():
                shell_commands.append(cmd_val)
                observed_access.append(cmd_val)
            continue
        for key in AGY_PATH_PARAM_KEYS:
            val = params.get(key)
            if not isinstance(val, str) or not val.strip():
                continue
            observed_files.append(val)
            observed_access.append(val)
            if name in GEMINI_WRITE_TOOLS and tid not in failed_ids and path_outside(val, exec_root):
                outside_writes.append(val)

    text = result_response or ("".join(assistant_chunks).strip() if assistant_chunks else None)
    is_err = (bool(cli_status) and cli_status.lower() not in ("success", "ok", "completed")) or (bool(errors) and not text)
    return {
        "observed_model": observed_model,
        "session_id": session_id,
        "tool_uses": [c["name"] for c in tool_calls.values()],
        "shell_commands": shell_commands,
        "observed_files": observed_files,
        "observed_access": observed_access,
        "outside_writes": outside_writes,
        "denied_actions": [],
        "cli_is_error": is_err,
        "cli_subtype": cli_status,
        "error_text": "\n".join(dict.fromkeys(e for e in errors if e)),
        "structured_output": None,
        "result_text": text,
        "usage": stats,
        "cost_usd": stats.get("total_cost_usd") if isinstance(stats, dict) else None,
    }


def build_command(
    args: argparse.Namespace,
    executable: str,
    exec_cwd: Path,
    output_dir: Path,
    model: str | None,
    strip_api_shadow: bool = False,
    schema_obj: dict[str, Any] | None = None,
) -> tuple[list[str], dict[str, str], Path | None, list[str]]:
    env = os.environ.copy()
    env.setdefault("LLM_ASSEMBLE_WORKER", "1")
    last_msg_path: Path | None = None
    stripped: list[str] = []

    if strip_api_shadow:
        for key in API_KEY_ENV_BY_BACKEND.get(args.backend, ()):
            if env.pop(key, None) is not None:
                stripped.append(key)

    if args.backend == "codex-exec":
        last_msg_path = output_dir / "last_message.txt"
        cmd = [
            executable,
            "exec",
            "--ephemeral",
            "--ignore-user-config",
            "--color",
            "never",
            "--json",
            "-o",
            str(last_msg_path),
            "-C",
            str(exec_cwd),
            "-s",
            "read-only" if args.mode == "read-only" else "workspace-write",
            "-c",
            f'model_reasoning_effort="{args.effort}"',
            "-c",
            'approval_policy="never"',
        ]
        if model:
            cmd += ["-m", model]
        if not (exec_cwd / ".git").exists():
            cmd.append("--skip-git-repo-check")
        if getattr(args, "codex_remote", None):
            cmd += ["--remote", args.codex_remote]
        if schema_obj is not None:
            schema_path = output_dir / "output_schema.json"
            private_write_json(schema_path, schema_obj)
            cmd += ["--output-schema", str(schema_path)]
        cmd.append("-")
        return cmd, env, last_msg_path, stripped

    if args.backend == "claude":
        if env.get("CLAUDECODE") or env.get("CLAUDE_CODE_SESSION_ID"):
            for key in CLAUDE_SESSION_ENV:
                if env.pop(key, None) is not None:
                    stripped.append(key)
        env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] = "1"
        if args.mode == "read-only":
            tools = allowed = "Read,Glob,Grep"
        else:
            # dontAsk denies everything not pre-allowed: file edits are confined to the exec cwd,
            # and Bash runs inside the OS sandbox unless --unsandboxed-shell is passed.
            tools = "Read,Glob,Grep,Edit,Write,Bash"
            allowed = "Read,Glob,Grep,Bash,Edit(./**)"
        cmd = [
            executable,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--no-session-persistence",
            "--effort",
            args.effort,
            "--permission-mode",
            "dontAsk",
            "--tools",
            tools,
            "--allowedTools",
            allowed,
            "--setting-sources",
            "",
            "--strict-mcp-config",
            "--mcp-config",
            '{"mcpServers":{}}',
        ]
        if args.mode == "write" and not getattr(args, "unsandboxed_shell", False):
            cmd += ["--settings", json.dumps(CLAUDE_SHELL_SANDBOX)]
        if model:
            cmd += ["--model", model]
        if getattr(args, "max_budget_usd", None):
            cmd += ["--max-budget-usd", str(args.max_budget_usd)]
        if schema_obj is not None:
            cmd += ["--json-schema", json.dumps(schema_obj)]
        return cmd, env, None, stripped

    if args.backend == "gemini":
        approval = "plan" if args.mode == "read-only" else "auto_edit"
        cmd = [
            executable,
            "--output-format",
            "stream-json",
            "--approval-mode",
            approval,
        ]
        if getattr(args, "gemini_sandbox", False):
            cmd.append("--sandbox")
        if model:
            cmd += ["--model", model]
        cmd += ["-p", "Follow the instructions provided on stdin."]
        return cmd, env, None, stripped

    if args.backend == "agy":
        agy_settings = build_agy_settings(args.mode, exec_cwd)
        cmd = [
            executable,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--disable-slash-commands",
            "--sandbox",
            "--effort",
            args.effort,
            "--print-timeout",
            f"{max(int(args.timeout) - 5, 5)}s",
            "--settings",
            json.dumps(agy_settings),
        ]
        # `--mode plan` is ignored once slash commands are disabled, so read-only relies on
        # explicit deny rules (`write_file(*)` + mutating commands) plus snapshot + isolation.
        if args.mode == "write":
            cmd += ["--mode", "accept-edits"]
        if model:
            cmd += ["--model", model]
        if schema_obj is not None:
            cmd += ["--json-schema", json.dumps(schema_obj)]
        cmd.append("--print=")  # prompt arrives on stdin as one NDJSON user message
        return cmd, env, None, stripped

    raise ValueError(f"Unsupported backend: {args.backend}")


def guard_levels(args: argparse.Namespace, isolated: bool, snapshot_enabled: bool = True) -> dict[str, str]:
    snap = "snapshot+isolation" if isolated else ("snapshot_only" if snapshot_enabled else "cli_flags_only")
    if args.backend == "codex-exec":
        return {
            "in_workspace": "os_sandbox" if args.mode == "read-only" else snap,
            "outside_workspace": "os_sandbox",
        }
    if args.backend == "claude":
        if args.mode == "read-only":
            return {"in_workspace": "tool_policy", "outside_workspace": "tool_policy"}
        return {
            "in_workspace": snap,
            "outside_workspace": (
                "permission_rule(file tools)+event_detection; shell unsandboxed"
                if getattr(args, "unsandboxed_shell", False)
                else "permission_rule(file tools)+shell_sandbox(tmp dirs stay writable)"
            ),
        }
    if args.backend == "gemini":
        sbx = "+sandbox" if getattr(args, "gemini_sandbox", False) else ""
        if args.mode == "read-only":
            return {"in_workspace": f"approval_mode(plan){sbx}", "outside_workspace": f"approval_mode(plan){sbx}"}
        return {
            "in_workspace": f"{snap}+approval_mode(auto_edit){sbx}",
            "outside_workspace": f"approval_mode(auto_edit){sbx}+event_detection",
        }
    if args.mode == "read-only":
        return {
            "in_workspace": f"{snap}+deny(write_file,mutating_cmds)",
            "outside_workspace": "allowNonWorkspaceAccess=false+deny(write_file)+readonly_cmd_allowlist+sandbox",
        }
    return {
        "in_workspace": snap,
        "outside_workspace": "allowNonWorkspaceAccess=false+write_file(exec_cwd)+event_detection; shell commands recorded",
    }


def compose_stdin_prompt(
    args: argparse.Namespace,
    prompt_text: str,
    contexts: list[tuple[str, dict[str, Any]]],
    owned_prefixes: list[str],
    builders: list[dict[str, Any]],
    schema_obj: dict[str, Any] | None = None,
) -> str:
    ownership_banner = (
        "STRICT MODE: READ-ONLY. Do NOT modify, create, or delete any files."
        if args.mode == "read-only"
        else (
            "STRICT FILE OWNERSHIP: You may ONLY create or modify files matching these workspace-relative paths: "
            + (", ".join(owned_prefixes) if owned_prefixes else "<full-workspace>")
            + ". Modifying any file outside this list automatically fails the run."
        )
    )
    if args.backend == "agy" and args.mode == "read-only":
        ownership_banner += (
            " Use built-in read/search tools (read_file, grep_search, find_by_name) or allowed read-only "
            "inspection commands (git diff, git status, rg, cat, ls); do NOT run mutating shell commands or redirections."
        )
    contract = (
        f"[LLM-ASSEMBLE EXECUTION CONTRACT]\nBackend: {args.backend} | Mode: {args.mode} | Effort: {args.effort}\n"
        f"{ownership_banner}\nDo NOT create `_workspace/` scratch directories, do NOT write outside the working "
        "directory, and do NOT open visible browser windows."
    )
    for builder in builders:
        files = ", ".join(builder["touched_files"]) or "<none recorded>"
        contract += (
            f"\nARTIFACT UNDER REVIEW: built by {builder['family']} ({builder['model']}). "
            f"Files changed by that run: {files}. Read every one of them before giving a verdict."
        )
    if args.backend == "gemini" and schema_obj is not None:
        contract += (
            "\nCRITICAL OUTPUT FORMAT: Respond with ONLY a single raw JSON object (no markdown fences, no prose "
            "before or after) strictly conforming to this JSON Schema:\n"
            + json.dumps(schema_obj, ensure_ascii=False)
        )
    sections = [contract, prompt_text.strip()]
    for text, meta in contexts:
        sections.append(
            f"=== ATTACHED CONTEXT FILE: {meta['path']} (sha256: {meta['sha256'][:16]}) ===\n{text.strip()}"
        )
    return "\n\n".join(sections) + "\n"


def fail_args(status: str, error: str, **extra: Any) -> int:
    print(json.dumps({"status": status, "error": error, **extra}, ensure_ascii=False), file=sys.stderr)
    return 2


def _execute_worker(args: argparse.Namespace, *, lightweight: bool = False) -> int:
    workspace = resolve_nfc_path(args.workspace)
    if not workspace.is_dir():
        print(json.dumps({"status": "invalid_workspace", "workspace": str(workspace)}), file=sys.stderr)
        return 2

    if args.mode == "read-only" and args.owned_path:
        return fail_args("invalid_args", "--owned-path is only valid with --mode write")
    if not lightweight and args.mode == "write" and not args.owned_path and not args.allow_full_workspace:
        return fail_args("invalid_args", "--mode write requires at least one --owned-path (or explicit --allow-full-workspace)")
    if getattr(args, "critic_of", None) and args.mode != "read-only":
        return fail_args("invalid_args", "--critic-of requires --mode read-only")
    if not lightweight and args.result_format == "review-json" and not args.critic_of and not args.author_family:
        return fail_args(
            "invalid_args",
            "review-json is a critic run: pass --critic-of <builder report.json> or --author-family "
            "<openai|anthropic|google|human> so the runner can enforce cross-family critique",
        )

    try:
        owned_prefixes = (
            ["."]
            if (args.mode == "write" and not args.owned_path and (lightweight or getattr(args, "allow_full_workspace", False)))
            else normalize_owned_paths(workspace, args.owned_path)
        )
        if lightweight:
            inline_prompt = getattr(args, "prompt", None)
            pfile = getattr(args, "prompt_file", None)
            if inline_prompt and pfile:
                return fail_args("invalid_args", "pass either --prompt or --prompt-file, not both")
            if pfile:
                prompt_text, prompt_meta = read_checked_file(pfile, "prompt file")
            elif inline_prompt is not None:
                if not inline_prompt.strip():
                    return fail_args("invalid_input", "--prompt is empty")
                prompt_text = inline_prompt
                raw_b = inline_prompt.encode("utf-8")
                prompt_meta = {"path": "<inline>", "bytes": len(raw_b), "sha256": hashlib.sha256(raw_b).hexdigest()}
            elif not sys.stdin.isatty():
                stdin_text = sys.stdin.read()
                if not stdin_text.strip():
                    return fail_args("invalid_input", "stdin prompt is empty")
                prompt_text = stdin_text
                raw_b = stdin_text.encode("utf-8")
                prompt_meta = {"path": "<stdin>", "bytes": len(raw_b), "sha256": hashlib.sha256(raw_b).hexdigest()}
            else:
                return fail_args("invalid_args", "call requires --prompt, --prompt-file, or piped stdin")
        else:
            prompt_text, prompt_meta = read_checked_file(args.prompt_file, "prompt file")

        contexts = [read_checked_file(c, "context file") for c in args.context_file]
        builders = [load_builder_report(raw) for raw in getattr(args, "critic_of", [])]
        custom_schema = load_custom_schema(getattr(args, "json_schema", None))
        schema_obj = REVIEW_SCHEMA if args.result_format == "review-json" else custom_schema
    except (ValueError, json.JSONDecodeError) as exc:
        print(json.dumps({"status": "invalid_input", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2

    packet_check = "skipped"
    if not lightweight and not args.allow_loose_packet:
        missing = check_packet_fields(prompt_text)
        if missing:
            return fail_args(
                "invalid_packet",
                "prompt file is missing 6-field packet headers: " + ", ".join(missing),
                missing_fields=missing,
            )
        packet_check = "ok"

    author_families: list[str] = [b["family"] for b in builders if b["family"]]
    if getattr(args, "author_family", None) and args.author_family != "human":
        author_families.append(args.author_family)
    if builders or getattr(args, "author_family", None):
        for builder in builders:
            if builder["status"] != "completed":
                return fail_args("invalid_input", f"builder run did not complete ({builder['status']}): {builder['report']}")
            if not builder["family"]:
                return fail_args("invalid_input", f"cannot determine builder model family: {builder['report']}")

    diff_from = list(getattr(args, "different_from", []) or []) + list(author_families)
    route = resolve_route(
        requested_backend=args.backend,
        requested_model=args.model,
        billing_policy=getattr(args, "billing", "subscription-first"),
        allow_api=bool(getattr(args, "allow_api", False)),
        has_budget_flag=bool(getattr(args, "max_budget_usd", None)),
        family_filter=getattr(args, "family", "any"),
        different_from=diff_from,
        mode=args.mode,
        effort=args.effort,
        use_cache=not bool(getattr(args, "no_cache", False)),
        explicit_executable=getattr(args, "executable", None),
    )
    if not route.get("ok"):
        return fail_args(route.get("status") or "no_route", route.get("error") or "routing failed")

    resolved_backend = str(route["backend"])
    args.backend = resolved_backend
    strip_api_shadow = bool(route.get("strip_api_shadow"))

    if getattr(args, "max_budget_usd", None) and args.backend != "claude":
        return fail_args(
            "invalid_args",
            "--max-budget-usd is enforced only by the claude backend; bound codex-exec/gemini/agy runs with --timeout",
        )
    if getattr(args, "unsandboxed_shell", False) and not (args.backend == "claude" and args.mode == "write"):
        return fail_args("invalid_args", "--unsandboxed-shell applies only to --backend claude --mode write")

    routed_model = args.model if args.model is not None else route.get("model")
    if routed_model is not None:
        model_chain: list[str | None] = [routed_model] + list(getattr(args, "fallback_model", []) or [])
    else:
        model_chain = (
            resolve_default_model_chain(args.backend, custom_executable=bool(args.executable))
            + list(getattr(args, "fallback_model", []) or [])
            or [None]
        )
    if getattr(args, "no_fallback", False):
        model_chain = model_chain[:1]

    if builders or getattr(args, "author_family", None):
        for candidate in model_chain:
            critic_family = family_of(candidate, args.backend)
            if critic_family is None:
                return fail_args("invalid_args", "pass an explicit --model so the critic's model family is known before it runs")
            if critic_family in author_families:
                return fail_args(
                    "same_family_critic",
                    f"critic model {candidate} is {critic_family}, the same family as the author; pick another family",
                    author_families=sorted(set(author_families)),
                )

    temp_out_ctx: tempfile.TemporaryDirectory[str] | None = None
    keep_output = bool(getattr(args, "output_dir", None))
    if keep_output:
        output_dir = Path(args.output_dir).expanduser().resolve()
        if output_dir.exists() and any(output_dir.iterdir()):
            print(json.dumps({"status": "invalid_output_dir", "error": f"output-dir is not empty: {output_dir}"}), file=sys.stderr)
            return 2
        output_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(output_dir, 0o700)
    else:
        temp_out_ctx = tempfile.TemporaryDirectory(prefix="llm-assemble-call-")
        output_dir = Path(temp_out_ctx.name).resolve()
        os.chmod(output_dir, 0o700)

    try:
        default_bin = _default_binary_for(args.backend)
        raw_exec = args.executable or default_bin
        executable = str(Path(raw_exec).expanduser().resolve()) if "/" in raw_exec else shutil.which(raw_exec)
        if not executable or not os.access(executable, os.X_OK):
            report = {"status": "missing_executable", "backend": args.backend, "requested_executable": raw_exec}
            if keep_output:
                private_write_json(output_dir / "report.json", report)
                print(json.dumps({"status": "missing_executable", "report": str(output_dir / "report.json")}))
            else:
                print(json.dumps(report, ensure_ascii=False), file=sys.stderr)
            return 2

        if lightweight:
            isolate = bool(getattr(args, "isolate", False))
            snapshot_enabled = bool(isolate or args.owned_path)
        else:
            # Isolation is the default wherever the CLI itself cannot guarantee the ownership contract:
            # every write worker, and agy read-only (its sandbox still lets shell commands write in cwd).
            needs_isolation = args.mode == "write" or args.backend == "agy" or args.isolate_worktree
            isolate = needs_isolation and not args.in_place
            snapshot_enabled = True

        exec_cwd = workspace
        cwd_fallback: str | None = None

        # Pre-check macOS TCC EPERM for Claude in non-git ~/Documents subdirectories
        if args.backend == "claude":
            probe = subprocess.run(
                [executable, "--version"],
                cwd=workspace,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=6,
            )
            combined = (probe.stdout or "") + (probe.stderr or "")
            if probe.returncode != 0 and ("EPERM" in combined or "Can't read the current directory" in combined):
                if args.mode == "read-only":
                    exec_cwd = output_dir / "isolated_cwd"
                    exec_cwd.mkdir(mode=0o700, exist_ok=True)
                    os.chmod(exec_cwd, 0o700)
                    cwd_fallback = "isolated_tmp_due_to_tcc_eperm"
                    isolate = False
                elif isolate:
                    cwd_fallback = "isolated_execution_due_to_tcc_eperm"
                else:
                    report = {
                        "status": "workspace_permission_error",
                        "backend": args.backend,
                        "workspace": str(workspace),
                        "error": combined.strip()[:500],
                    }
                    if keep_output:
                        private_write_json(output_dir / "report.json", report)
                        print(json.dumps({"status": "workspace_permission_error", "report": str(output_dir / "report.json")}))
                    else:
                        print(json.dumps(report, ensure_ascii=False), file=sys.stderr)
                    return 2

        full_prompt = compose_stdin_prompt(args, prompt_text, contexts, owned_prefixes, builders, schema_obj=schema_obj)
        private_write_text(output_dir / "stdin_prompt.txt", full_prompt)
        stdin_payload = full_prompt
        if args.backend == "agy":
            stdin_payload = json.dumps({"event": "user", "message": {"content": full_prompt}}, ensure_ascii=False) + "\n"

        iso_dir: Path | None = None
        iso_method: str | None = None
        if isolate:
            iso_dir = output_dir / "worktree"
            try:
                if git_head_ok(workspace):
                    create_isolated_worktree(workspace, iso_dir, sync_env=not getattr(args, "no_sync_env", False))
                    iso_method = "git-worktree"
                else:
                    create_isolated_copy(workspace, iso_dir, output_dir if keep_output else None)
                    iso_method = "copy"
            except (ValueError, OSError, subprocess.SubprocessError) as exc:
                if iso_dir.exists():
                    remove_isolated_worktree(workspace, iso_dir)
                detail = exc.stderr.decode("utf-8", "replace")[:300] if isinstance(exc, subprocess.CalledProcessError) and exc.stderr else str(exc)
                return fail_args("isolation_failed", detail)
            exec_cwd = iso_dir

        snapshot_target = iso_dir if iso_dir is not None else workspace
        snap_exclude = None if (iso_dir is not None or not keep_output) else output_dir
        pre = (
            snapshot_workspace(snapshot_target, snap_exclude)
            if snapshot_enabled
            else {"method": "skipped", "state": {}, "ignored": set(), "blind": []}
        )
        events_path = output_dir / "events.jsonl"
        stderr_path = output_dir / "stderr.log"
        last_msg_default = output_dir / "last_message.txt"

        interruption_sig = signal.SIGINT

        def handle_stop(signum: int, _frame: Any) -> None:
            nonlocal interruption_sig
            interruption_sig = signum
            raise KeyboardInterrupt

        def spawn(model: str | None) -> dict[str, Any]:
            cmd, env, last_msg_path, stripped = build_command(
                args,
                executable,
                exec_cwd,
                output_dir,
                model,
                strip_api_shadow=strip_api_shadow,
                schema_obj=schema_obj,
            )
            t0 = time.monotonic()
            execution_status = "completed"
            cli_returncode: int | None = None
            process: subprocess.Popen[str] | None = None
            with events_path.open("w", encoding="utf-8") as out_f, stderr_path.open("w", encoding="utf-8") as err_f:
                os.chmod(events_path, 0o600)
                os.chmod(stderr_path, 0o600)
                try:
                    process = subprocess.Popen(
                        cmd,
                        cwd=exec_cwd,
                        stdin=subprocess.PIPE,
                        stdout=out_f,
                        stderr=err_f,
                        text=True,
                        encoding="utf-8",
                        env=env,
                        start_new_session=True,
                    )
                    process.communicate(input=stdin_payload, timeout=args.timeout)
                    cli_returncode = process.returncode
                except subprocess.TimeoutExpired:
                    if process is not None:
                        stop_process_group(process)
                    execution_status = "timeout"
                except KeyboardInterrupt:
                    if process is not None:
                        stop_process_group(process)
                    execution_status = "interrupted"
                except OSError as exc:
                    err_f.write(f"launch_error: {exc}\n")
                    if process is not None:
                        stop_process_group(process)
                    execution_status = "launch_error"
            if args.backend == "codex-exec":
                parsed = parse_codex_events(events_path, last_msg_path or last_msg_default)
            elif args.backend == "claude":
                parsed = parse_claude_events(events_path, exec_cwd)
            elif args.backend == "gemini":
                parsed = parse_gemini_events(events_path, exec_cwd)
            else:
                parsed = parse_agy_output(events_path, exec_cwd)
            stderr_text = stderr_path.read_text(encoding="utf-8", errors="replace") if stderr_path.is_file() else ""
            failed = execution_status != "completed" or cli_returncode != 0 or bool(parsed.get("cli_is_error"))
            error_text = "\n".join(t for t in (parsed.get("error_text") or "", stderr_text[-2000:]) if t).strip()
            failure_class = classify_failure(error_text) if failed and execution_status == "completed" else None
            return {
                "model": model,
                "execution_status": execution_status,
                "cli_returncode": cli_returncode,
                "duration_ms": round((time.monotonic() - t0) * 1000),
                "parsed": parsed,
                "failed": failed,
                "failure_class": failure_class,
                "error_excerpt": error_text[-600:] if failed else "",
                "stderr_text": stderr_text,
                "session_env_stripped": stripped,
            }

        prev_handlers = {
            sig: signal.signal(sig, handle_stop)
            for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
        }
        attempts: list[dict[str, Any]] = []
        applied_to_workspace = False
        post = pre
        touched_files: list[str] = []
        try:
            try:
                for index, candidate in enumerate(model_chain):
                    attempt = spawn(candidate)
                    attempts.append(attempt)
                    if snapshot_enabled:
                        post = snapshot_workspace(snapshot_target, snap_exclude)
                        touched_files = compute_workspace_delta(pre["state"], post["state"])
                    retry = (
                        attempt["failure_class"] in RETRYABLE_FAILURES
                        and not touched_files
                        and index + 1 < len(model_chain)
                    )
                    if not retry:
                        break
                    for path in (events_path, stderr_path, last_msg_default):
                        if path.is_file():
                            path.rename(path.with_name(f"attempt{index + 1}.{path.name}"))
            finally:
                for sig, handler in prev_handlers.items():
                    signal.signal(sig, handler)

            final = attempts[-1]
            parsed = final["parsed"]
            model = final["model"]
            execution_status = final["execution_status"]
            cli_returncode = final["cli_returncode"]

            ignored_all = pre["ignored"] | post["ignored"]
            owned_touched: list[str] = []
            ignored_created: list[str] = []
            unauthorized_files: list[str] = []
            for rel in touched_files:
                if args.mode == "write" and is_path_owned(rel, owned_prefixes):
                    owned_touched.append(rel)
                elif rel in ignored_all and rel not in pre["state"]:
                    ignored_created.append(rel)  # new build/test by-product, not a pre-existing file
                else:
                    unauthorized_files.append(rel)
            outside_writes = sorted(set(parsed.get("outside_writes") or []))

            result_text = parsed.get("result_text")
            if isinstance(result_text, str) and result_text:
                private_write_text(output_dir / "response.txt", result_text + ("\n" if not result_text.endswith("\n") else ""))

            structured_output = parsed.get("structured_output")
            schema_error: str | None = None
            if schema_obj is not None:
                if structured_output is None and isinstance(result_text, str):
                    try:
                        structured_output = extract_json_object(result_text)
                    except json.JSONDecodeError as exc:
                        schema_error = f"invalid JSON in structured output: {exc}"
                if schema_error is None:
                    if args.result_format == "review-json":
                        ok, err = validate_review_payload(structured_output)
                        if not ok:
                            schema_error = err
                    elif not isinstance(structured_output, dict):
                        schema_error = "structured output is not a JSON object"

            observed_model = parsed.get("observed_model")
            match = model_match(model, observed_model)
            model_family = family_of(observed_model or model, args.backend)

            status = execution_status
            exit_code = 0
            if unauthorized_files or outside_writes:
                status = "ownership_violation"
                exit_code = 3
            elif execution_status == "timeout":
                exit_code = 124
            elif execution_status == "interrupted":
                exit_code = 128 + interruption_sig
            elif final["failed"]:
                status = final["failure_class"] or ("cli_error" if execution_status == "completed" else execution_status)
                exit_code = 1
            elif match == "mismatch":
                status = "model_mismatch"
                exit_code = 1
            elif model_family and model_family in author_families:
                status = "same_family_critic"
                exit_code = 1
            elif not result_text and structured_output is None:
                status = "permission_denied" if parsed.get("denied_actions") else "empty_response"
                exit_code = 1
            elif schema_error is not None:
                status = "invalid_structured_output"
                exit_code = 1

            if iso_dir is not None and owned_touched and not unauthorized_files and not outside_writes:
                apply_worktree_changes(iso_dir, output_dir / "staged_owned", owned_touched)
                if status == "completed":
                    apply_worktree_changes(iso_dir, workspace, owned_touched)
                    applied_to_workspace = True
        finally:
            if iso_dir is not None:
                remove_isolated_worktree(workspace, iso_dir)

        shell_commands = [c for c in (parsed.get("shell_commands") or []) if isinstance(c, str)]
        shell_outside_refs = []
        for command in shell_commands:
            refs = re.findall(r"(?<![\w.])(~/[^\s'\";|&>]+|/(?:Users|home|etc|var|opt|Volumes)/[^\s'\";|&>]+)", command)
            if any(path_outside(ref, exec_cwd) for ref in refs):
                shell_outside_refs.append(command[:300])
        duration_ms = sum(a["duration_ms"] for a in attempts)
        stderr_text = final["stderr_text"]
        report = {
            "runner_version": RUNNER_VERSION,
            "tier": "call" if lightweight else "run",
            "status": status,
            "execution_status": execution_status,
            "failure_class": final["failure_class"],
            "error_excerpt": final["error_excerpt"],
            "backend": args.backend,
            "mode": args.mode,
            "billing": route.get("billing"),
            "billing_policy": route.get("billing_policy"),
            "api_shadow_stripped": strip_api_shadow,
            "requested_model": model_chain[0],
            "effective_model": model,
            "observed_model": observed_model,
            "observed_models": parsed.get("observed_models") or ([observed_model] if observed_model else []),
            "model_match": match,
            "model_family": model_family,
            "fallback_used": len(attempts) > 1,
            "attempts": [
                {
                    "model": a["model"],
                    "failed": a["failed"],
                    "failure_class": a["failure_class"],
                    "cli_returncode": a["cli_returncode"],
                    "duration_ms": a["duration_ms"],
                    "error_excerpt": a["error_excerpt"][-300:],
                }
                for a in attempts
            ],
            "requested_effort": args.effort,
            "workspace": str(workspace),
            "exec_cwd": str(exec_cwd),
            "cwd_fallback": cwd_fallback,
            "isolation": iso_method or "in-place",
            "applied_to_workspace": applied_to_workspace if iso_dir is not None else bool(owned_touched),
            "workspace_residue": iso_dir is None and bool(unauthorized_files or ignored_created),
            "guards": guard_levels(args, iso_dir is not None, snapshot_enabled=snapshot_enabled),
            "snapshot_method": pre["method"],
            "snapshot_blind_spots": sorted(set(pre["blind"]) | set(post["blind"])),
            "owned_paths": owned_prefixes,
            "touched_files": touched_files,
            "applied_files": owned_touched,
            "ignored_created": ignored_created,
            "unauthorized_files": unauthorized_files,
            "outside_workspace_writes": outside_writes,
            "denied_actions": parsed.get("denied_actions") or [],
            "shell_commands": [c[:300] for c in shell_commands][:200],
            "shell_outside_path_refs": shell_outside_refs[:50],
            "observed_files": [c[:300] for c in (parsed.get("observed_files") or [])][:400],
            "observed_access": [c[:300] for c in (parsed.get("observed_access") or [])][:400],
            "duration_ms": duration_ms,
            "cli_returncode": cli_returncode,
            "session_id": parsed.get("session_id"),
            "usage": parsed.get("usage"),
            "model_usage": parsed.get("model_usage"),
            "cost_usd": parsed.get("cost_usd"),
            "num_turns": parsed.get("num_turns"),
            "max_budget_usd": getattr(args, "max_budget_usd", None),
            "rate_limit": parsed.get("rate_limit"),
            "packet_check": packet_check,
            "critic_of": builders,
            "author_family": getattr(args, "author_family", None),
            "session_env_stripped": final["session_env_stripped"],
            "prompt": prompt_meta,
            "context_files": [m for _, m in contexts],
            "result_format": args.result_format,
            "structured_output": structured_output,
            "schema_error": schema_error,
            "result_excerpt": (result_text or "")[:2000],
            "response_path": str(output_dir / "response.txt") if (keep_output and result_text) else None,
            "events_path": str(events_path) if keep_output else None,
            "stderr_path": str(stderr_path) if keep_output else None,
            "stderr_excerpt": stderr_text[-3000:],
        }
        if keep_output:
            private_write_json(output_dir / "report.json", report)
        if getattr(args, "ledger", None):
            ledger_path = Path(args.ledger).expanduser()
            ledger_path.parent.mkdir(parents=True, exist_ok=True)
            with ledger_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({
                    "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                    "tier": "call" if lightweight else "run",
                    "report": str(output_dir / "report.json") if keep_output else None,
                    "backend": args.backend,
                    "model": observed_model or model,
                    "billing": route.get("billing"),
                    "mode": args.mode,
                    "status": status,
                    "duration_ms": duration_ms,
                    "usage": parsed.get("usage"),
                    "cost_usd": parsed.get("cost_usd"),
                }, ensure_ascii=False) + "\n")

        if lightweight:
            if getattr(args, "json", False):
                print(
                    json.dumps(
                        {
                            "status": status,
                            "backend": args.backend,
                            "model": observed_model or model,
                            "model_family": model_family,
                            "billing": route.get("billing"),
                            "billing_policy": route.get("billing_policy"),
                            "api_shadow_stripped": strip_api_shadow,
                            "isolation": report["isolation"],
                            "snapshot_method": report["snapshot_method"],
                            "duration_ms": duration_ms,
                            "usage": parsed.get("usage"),
                            "cost_usd": parsed.get("cost_usd"),
                            "response": result_text,
                            "structured_output": structured_output,
                            "report": str(output_dir / "report.json") if keep_output else None,
                            "error": final["error_excerpt"] or schema_error if exit_code != 0 else None,
                        },
                        indent=2,
                        ensure_ascii=False,
                    )
                )
            elif exit_code == 0:
                if structured_output is not None:
                    print(json.dumps(structured_output, indent=2, ensure_ascii=False))
                elif isinstance(result_text, str):
                    print(result_text)
            else:
                print(
                    json.dumps(
                        {
                            "status": status,
                            "backend": args.backend,
                            "model": observed_model or model,
                            "error": final["error_excerpt"] or schema_error or status,
                        },
                        ensure_ascii=False,
                    ),
                    file=sys.stderr,
                )
        else:
            print(
                json.dumps(
                    {
                        "status": status,
                        "backend": args.backend,
                        "model": observed_model or model,
                        "model_match": match,
                        "fallback_used": len(attempts) > 1,
                        "billing": route.get("billing"),
                        "duration_ms": duration_ms,
                        "touched_files": touched_files,
                        "unauthorized_files": unauthorized_files,
                        "outside_workspace_writes": outside_writes,
                        "cost_usd": parsed.get("cost_usd"),
                        "report": str(output_dir / "report.json"),
                        "response": report["response_path"],
                    },
                    ensure_ascii=False,
                )
            )
        return exit_code
    finally:
        if temp_out_ctx is not None:
            temp_out_ctx.cleanup()


def cmd_run(args: argparse.Namespace) -> int:
    return _execute_worker(args, lightweight=False)


def cmd_call(args: argparse.Namespace) -> int:
    return _execute_worker(args, lightweight=True)


def _load_report(raw: str) -> dict[str, Any]:
    path = Path(raw).expanduser()
    if path.is_dir():
        path = path / "report.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["_path"] = str(path.resolve())
    return data


def _normalize_rel_candidate(raw: str) -> str:
    cleaned = unicodedata.normalize("NFC", raw.strip().replace("\\", "/"))
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.rstrip("/")


def _file_matches_rel(candidate: str, rel: str, roots: list[Path]) -> bool:
    if not candidate or not candidate.strip():
        return False
    rel_nfc = _normalize_rel_candidate(rel)
    cand_norm = _normalize_rel_candidate(candidate)
    if cand_norm == rel_nfc:
        return True
    p = Path(candidate).expanduser()
    if p.is_absolute():
        cand_res = unicodedata.normalize("NFC", str(p.resolve()))
        for root in roots:
            target_res = unicodedata.normalize("NFC", str((root / rel_nfc).resolve()))
            if cand_res == target_res:
                return True
        if cand_norm.endswith("/" + rel_nfc) and not any(
            unicodedata.normalize("NFC", str(root.resolve())) in cand_res for root in roots
        ):
            return False
    else:
        for root in roots:
            try:
                cand_res = unicodedata.normalize("NFC", str((root / cand_norm).resolve()))
                target_res = unicodedata.normalize("NFC", str((root / rel_nfc).resolve()))
                if cand_res == target_res:
                    return True
            except OSError:
                continue
    return False


def _command_mentions_rel(command: str, rel: str, roots: list[Path]) -> bool:
    if not command or not command.strip():
        return False
    cmd_nfc = unicodedata.normalize("NFC", command)
    rel_nfc = _normalize_rel_candidate(rel)
    rel_pat = re.compile(r"(?<![\w.\-/])(?:\./)?" + re.escape(rel_nfc) + r"(?![\w.\-/])")
    if rel_pat.search(cmd_nfc):
        return True
    for root in roots:
        abs_target = unicodedata.normalize("NFC", str((root / rel_nfc).resolve()))
        abs_pat = re.compile(r"(?<![\w.\-/])" + re.escape(abs_target) + r"(?![\w.\-/])")
        if abs_pat.search(cmd_nfc):
            return True
    return False


def cmd_gate(args: argparse.Namespace) -> int:
    """Deterministic done-gate: a builder run passes only with a completed cross-family critic."""
    try:
        builder = _load_report(args.builder)
        critics = [_load_report(raw) for raw in args.critic]
    except (OSError, json.JSONDecodeError) as exc:
        return fail_args("invalid_input", str(exc))

    blocking = {s.strip() for s in args.blocking_severity.split(",") if s.strip()}
    reasons: list[str] = []
    builder_family = builder.get("model_family") or family_of(
        builder.get("effective_model") or builder.get("observed_model") or builder.get("requested_model"), builder.get("backend")
    )
    builder_files = [p for p in (builder.get("applied_files") or builder.get("touched_files") or []) if isinstance(p, str)]
    if builder.get("status") != "completed":
        reasons.append(f"builder status is {builder.get('status')}")
    if builder.get("unauthorized_files") or builder.get("outside_workspace_writes"):
        reasons.append("builder has ownership violations")

    builder_roots = [Path(r) for r in (builder.get("workspace"), builder.get("exec_cwd")) if isinstance(r, str) and r]

    critic_rows: list[dict[str, Any]] = []
    coverage: dict[str, str] = {rel: "uncovered" for rel in builder_files}
    cross_family_ok = False
    for critic in critics:
        family = critic.get("model_family") or family_of(critic.get("observed_model") or critic.get("requested_model"), critic.get("backend"))
        structured = critic.get("structured_output") if isinstance(critic.get("structured_output"), dict) else None
        findings = structured.get("findings", []) if structured else []
        blockers = [f for f in findings if isinstance(f, dict) and f.get("severity") in blocking]
        row = {
            "report": critic["_path"],
            "family": family,
            "model": critic.get("observed_model") or critic.get("effective_model") or critic.get("requested_model"),
            "status": critic.get("status"),
            "verdict": structured.get("verdict") if structured else None,
            "blocking_findings": len(blockers),
        }
        critic_rows.append(row)
        problems = []
        if critic.get("status") != "completed":
            problems.append(f"status {critic.get('status')}")
        if critic.get("mode") != "read-only":
            problems.append("not read-only")
        if not family or family == builder_family:
            problems.append(f"same or unknown family ({family})")
        reviewed = [b.get("report") for b in critic.get("critic_of") or [] if isinstance(b, dict)]
        if builder["_path"] not in reviewed:
            problems.append("was not run with --critic-of this builder report")
        if structured is None:
            problems.append("no structured verdict (use --result-format review-json)")
        elif structured.get("verdict") != "pass" or blockers:
            problems.append(f"verdict {structured.get('verdict')} with {len(blockers)} blocking finding(s)")
        if problems:
            reasons.append(f"critic {row['model']}: " + "; ".join(problems))
            continue
        cross_family_ok = True
        critic_roots = list(builder_roots)
        for r in (critic.get("workspace"), critic.get("exec_cwd")):
            if isinstance(r, str) and r:
                critic_roots.append(Path(r))
        context_paths = [str(m.get("path")) for m in critic.get("context_files") or [] if isinstance(m, dict) and m.get("path")]
        shell_cmds = [str(x) for x in critic.get("shell_commands") or [] if isinstance(x, str)]
        if "observed_files" in critic:
            file_entries = [str(x) for x in critic.get("observed_files") or [] if isinstance(x, str)] + context_paths
            legacy_entries: list[str] = []
        else:
            file_entries = list(context_paths)
            legacy_entries = [str(x) for x in critic.get("observed_access") or [] if isinstance(x, str)]
        claimed = [str(x) for x in (structured.get("checked_files") or []) if isinstance(x, str)]
        for rel in builder_files:
            observed_hit = (
                any(_file_matches_rel(entry, rel, critic_roots) for entry in file_entries)
                or any(_command_mentions_rel(cmd, rel, critic_roots) for cmd in shell_cmds)
                or any(
                    _file_matches_rel(entry, rel, critic_roots) or _command_mentions_rel(entry, rel, critic_roots)
                    for entry in legacy_entries
                )
            )
            if observed_hit:
                coverage[rel] = "observed"
            elif coverage[rel] != "observed" and any(_file_matches_rel(entry, rel, critic_roots) for entry in claimed):
                coverage[rel] = "self_reported"
    if not critics:
        reasons.append("no critic reports given")
    elif not cross_family_ok and not any("critic" in r for r in reasons):
        reasons.append("no passing cross-family critic")
    uncovered = sorted(rel for rel, basis in coverage.items() if basis == "uncovered")
    self_reported = sorted(rel for rel, basis in coverage.items() if basis == "self_reported")
    if uncovered and not args.allow_uncovered:
        reasons.append("builder files no passing critic read: " + ", ".join(uncovered))
    if self_reported and args.require_observed_coverage:
        reasons.append("coverage only self-reported for: " + ", ".join(self_reported))

    verdict = "pass" if not reasons else "fail"
    print(json.dumps({
        "gate": verdict,
        "builder": {"report": builder["_path"], "family": builder_family, "status": builder.get("status"), "files": builder_files},
        "critics": critic_rows,
        "coverage": coverage,
        "reasons": reasons,
    }, indent=2, ensure_ascii=False))
    return 0 if verdict == "pass" else 1


def positive_number(raw: str) -> float:
    value = float(raw)
    if value <= 0:
        raise argparse.ArgumentTypeError("must be > 0")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="LLM Assemble v3.0 — Subscription-aware CLI subagent spawner & multi-model assembly runner")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_doc = sub.add_parser("doctor", help="Inspect installed frontier CLIs, billing plans (subscription vs API), host session, and live availability")
    p_doc.add_argument("--probe", action="store_true", help="Run live minimal probes through the real run path, read agy quota, and refresh probe cache")
    p_doc.add_argument("--probe-model", action="append", default=[], metavar="BACKEND=MODEL", help="Probe this model instead of the defaults (repeatable)")
    p_doc.add_argument("--timeout", type=int, default=60, help="Per-probe timeout in seconds")

    p_route = sub.add_parser("route", help="Dry-run subscription-first auto-routing and print the selected backend/model/billing JSON")
    p_route.add_argument("--backend", choices=BACKENDS_WITH_AUTO, default="auto")
    p_route.add_argument("--model", default=None)
    p_route.add_argument("--billing", choices=BILLING_POLICIES, default="subscription-first")
    p_route.add_argument("--allow-api", action="store_true", help="Permit pay-per-token API fallback even under subscription-only")
    p_route.add_argument("--max-budget-usd", type=positive_number, default=None)
    p_route.add_argument("--family", choices=("any",) + FAMILIES, default="any")
    p_route.add_argument("--different-from", action="append", default=[], help="Exclude family (host|openai|anthropic|google; repeatable)")
    p_route.add_argument("--mode", choices=MODES, default="read-only")
    p_route.add_argument("--effort", choices=EFFORTS, default="medium")
    p_route.add_argument("--no-cache", action="store_true", help="Ignore cached doctor --probe results")

    p_call = sub.add_parser("call", help="Tier 1: Fast CLI-flag mode-injected subagent call (no worktree, no 6-field packet file required)")
    p_call.add_argument("--backend", choices=BACKENDS_WITH_AUTO, default="auto")
    p_call.add_argument("--model", default=None)
    p_call.add_argument("--fallback-model", action="append", default=[])
    p_call.add_argument("--no-fallback", action="store_true")
    p_call.add_argument("--billing", choices=BILLING_POLICIES, default="subscription-first")
    p_call.add_argument("--allow-api", action="store_true", help="Permit API-key fallback even under subscription-only")
    p_call.add_argument("--family", choices=("any",) + FAMILIES, default="any")
    p_call.add_argument("--different-from", action="append", default=[], help="Exclude family (host|openai|anthropic|google; repeatable)")
    p_call.add_argument("--effort", choices=EFFORTS, default="medium")
    p_call.add_argument("--mode", choices=MODES, default="read-only")
    p_call.add_argument("--workspace", default=".")
    p_call.add_argument("--prompt", default=None, help="Inline prompt text (alternative to --prompt-file or piped stdin)")
    p_call.add_argument("--prompt-file", default=None, help="Path to prompt file (optional if --prompt or stdin is provided)")
    p_call.add_argument("--context-file", action="append", default=[])
    p_call.add_argument("--owned-path", action="append", default=[], help="Optional write ownership guard (enables snapshot check)")
    p_call.add_argument("--isolate", action="store_true", help="Opt into git worktree/copy isolation for this call")
    p_call.add_argument("--no-sync-env", action="store_true")
    p_call.add_argument("--result-format", choices=RESULT_FORMATS, default="text")
    p_call.add_argument("--json-schema", default=None, help="Custom JSON schema (file path or inline JSON) for structured output")
    p_call.add_argument("--json", action="store_true", help="Print structured JSON envelope to stdout instead of raw text")
    p_call.add_argument("--max-budget-usd", type=positive_number, default=None, help="Hard spend cap (claude backend only)")
    p_call.add_argument("--unsandboxed-shell", action="store_true")
    p_call.add_argument("--gemini-sandbox", action="store_true", help="Pass --sandbox to gemini CLI")
    p_call.add_argument("--ledger", default=None)
    p_call.add_argument("--output-dir", default=None, help="Optional directory to persist receipt files (auto temp dir cleaned up when omitted)")
    p_call.add_argument("--timeout", type=int, default=240)
    p_call.add_argument("--executable", default=None)
    p_call.add_argument("--codex-remote", default=None)
    p_call.add_argument("--no-cache", action="store_true")

    p_run = sub.add_parser("run", help="Tier 2: Isolated multi-model worker or cross-family critic with snapshot-enforced ownership")
    p_run.add_argument("--backend", choices=BACKENDS_WITH_AUTO, required=True)
    p_run.add_argument("--model", default=None)
    p_run.add_argument("--fallback-model", action="append", default=[], help="Next model to try when the previous one is unavailable or out of quota before doing any work (repeatable)")
    p_run.add_argument("--no-fallback", action="store_true", help="Never retry with another model")
    p_run.add_argument("--billing", choices=BILLING_POLICIES, default="subscription-first")
    p_run.add_argument("--allow-api", action="store_true")
    p_run.add_argument("--family", choices=("any",) + FAMILIES, default="any")
    p_run.add_argument("--different-from", action="append", default=[])
    p_run.add_argument("--effort", choices=EFFORTS, default="high")
    p_run.add_argument("--mode", choices=MODES, default="read-only")
    p_run.add_argument("--workspace", default=".")
    p_run.add_argument("--owned-path", action="append", default=[])
    p_run.add_argument("--allow-full-workspace", action="store_true")
    p_run.add_argument("--in-place", action="store_true", help="Run directly in the workspace instead of an isolated worktree/copy; violations then stay on disk")
    p_run.add_argument("--isolate-worktree", action="store_true", help="Force isolation (already the default for write workers and agy)")
    p_run.add_argument("--no-sync-env", action="store_true", help="Do not copy git-ignored .env* files into an isolated git worktree")
    p_run.add_argument("--prompt-file", required=True)
    p_run.add_argument("--allow-loose-packet", action="store_true", help="Skip the 6-field packet header check")
    p_run.add_argument("--context-file", action="append", default=[])
    p_run.add_argument("--result-format", choices=RESULT_FORMATS, default="text")
    p_run.add_argument("--json-schema", default=None, help="Custom JSON schema (file path or inline JSON)")
    p_run.add_argument("--critic-of", action="append", default=[], metavar="REPORT", help="Builder report.json (or its output dir) this read-only run critiques; same-family critics are refused")
    p_run.add_argument("--author-family", choices=FAMILIES + ("human",), default=None, help="Family that authored the artifact when there is no builder report (e.g. the Lead)")
    p_run.add_argument("--max-budget-usd", type=positive_number, default=None, help="Hard spend cap (claude backend only)")
    p_run.add_argument("--unsandboxed-shell", action="store_true", help="claude write mode: run Bash outside the OS sandbox")
    p_run.add_argument("--gemini-sandbox", action="store_true", help="Pass --sandbox to gemini CLI")
    p_run.add_argument("--ledger", default=None, help="Append one usage/cost line per run to this JSONL file")
    p_run.add_argument("--output-dir", required=True)
    p_run.add_argument("--timeout", type=int, default=480)
    p_run.add_argument("--executable", default=None)
    p_run.add_argument("--codex-remote", default=None)
    p_run.add_argument("--no-cache", action="store_true")

    p_gate = sub.add_parser("gate", help="Deterministic done-gate over a builder report and its critic reports")
    p_gate.add_argument("--builder", required=True)
    p_gate.add_argument("--critic", action="append", default=[])
    p_gate.add_argument("--blocking-severity", default="critical,major")
    p_gate.add_argument("--allow-uncovered", action="store_true", help="Do not fail when a builder file was read by no passing critic")
    p_gate.add_argument("--require-observed-coverage", action="store_true", help="Fail when coverage rests only on the critic's own checked_files")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.subcommand == "doctor":
        return cmd_doctor(args)
    if args.subcommand == "route":
        return cmd_route(args)
    if args.subcommand == "call":
        return cmd_call(args)
    if args.subcommand == "run":
        return cmd_run(args)
    if args.subcommand == "gate":
        return cmd_gate(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
