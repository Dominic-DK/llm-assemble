#!/usr/bin/env python3
"""Install llm-assemble skill into Claude Code, Codex, Gemini CLI, and shared .agents skill directories."""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

SKILL_NAME = "llm-assemble"
TARGETS = (
    ("agents", Path.home() / ".agents" / "skills"),
    ("claude", Path.home() / ".claude" / "skills"),
    ("codex", Path.home() / ".codex" / "skills"),
    ("gemini", Path.home() / ".gemini" / "skills"),
)


def install_link(source: Path, dest_parent: Path, copy_mode: bool, force: bool = False) -> str:
    dest_parent.mkdir(parents=True, exist_ok=True)
    dest = dest_parent / SKILL_NAME
    if dest.exists() and dest.resolve() == source.resolve():
        return f"already-source: {dest}"
    if dest.is_symlink():
        dest.unlink()
    elif dest.exists():
        if not force:
            return f"skipped-existing (pass --force to replace): {dest}"
        if dest.is_dir():
            shutil.rmtree(dest)
        else:
            dest.unlink()
    if copy_mode:
        shutil.copytree(source, dest, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc", ".DS_Store"))
        return f"copied: {dest}"
    os.symlink(source, dest)
    return f"linked: {dest} -> {source}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install llm-assemble across agent CLI skill directories")
    parser.add_argument("--copy", action="store_true", help="Copy files instead of creating symlinks")
    parser.add_argument("--force", action="store_true", help="Replace an existing non-symlink llm-assemble file or directory")
    parser.add_argument(
        "--only",
        action="append",
        choices=[name for name, _ in TARGETS],
        default=[],
        help="Install only into selected target(s) (repeatable)",
    )
    args = parser.parse_args(argv)

    source = Path(__file__).resolve().parent.parent
    if not (source / "SKILL.md").is_file():
        print(f"error: SKILL.md not found next to installer ({source})", file=sys.stderr)
        return 2

    selected = set(args.only) if args.only else {name for name, _ in TARGETS}
    for name, parent in TARGETS:
        if name not in selected:
            continue
        status = install_link(source, parent, copy_mode=args.copy, force=args.force)
        print(f"[{name}] {status}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
