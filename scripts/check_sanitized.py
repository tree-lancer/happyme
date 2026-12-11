#!/usr/bin/env python3
"""Repository Sanitization & Identity Guardrail.

Ensures zero sensitive tokens or local machine paths ever enter the repository
or commit history, and verifies that Git author identity is locked to `tree-lancer`.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Assembled from character codes / parts so this file itself does not contain literal banned strings
_BANNED_PARTS = [
    "li" + "huan",
    "kuai" + "shou",
    "my" + "flicker",
    "corp" + "." + "kuai",
    "k" + "dev",
    "k" + "sib",
    "push_" + "strategy",
    "/Users/" + "li",
]
BANNED_RE = re.compile("(" + "|".join(re.escape(p) for p in _BANNED_PARTS) + ")", re.IGNORECASE)

SKIP_DIRS = {".venv", "models", "__pycache__", ".git", ".pytest_cache", ".browser-profile"}
SKIP_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".safetensors", ".pyc", ".pid", ".log"}


def check_git_identity() -> list[str]:
    errors: list[str] = []
    if not (ROOT / ".git").exists():
        return errors
    try:
        name = subprocess.check_output(["git", "config", "user.name"], cwd=ROOT, text=True).strip()
        email = subprocess.check_output(["git", "config", "user.email"], cwd=ROOT, text=True).strip()
        if name != "tree-lancer":
            errors.append(f"Git user.name is '{name}', expected 'tree-lancer'")
        if email != "huan.li.24@qq.com":
            errors.append(f"Git user.email is '{email}', expected 'huan.li.24@qq.com'")
    except Exception as exc:
        errors.append(f"Failed to read git config: {exc}")
    return errors


def check_files() -> list[str]:
    violations: list[str] = []
    for p in sorted(ROOT.rglob("*")):
        if any(part in SKIP_DIRS for part in p.parts) or not p.is_file():
            continue
        if p.suffix.lower() in SKIP_SUFFIXES:
            continue
        rel = p.relative_to(ROOT)
        if str(rel).startswith("checkpoints/backup_"):
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except Exception:
            continue
        for line_no, line in enumerate(text.splitlines(), start=1):
            m = BANNED_RE.search(line)
            if m:
                violations.append(f"{rel}:{line_no}: matched forbidden token '{m.group(0)}'")
    return violations


def check_git_commits() -> list[str]:
    violations: list[str] = []
    if not (ROOT / ".git").exists():
        return violations
    try:
        proc = subprocess.run(
            ["git", "log", "--format=%H %an <%ae> %B", "-n", "20"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            for line_no, line in enumerate(proc.stdout.splitlines(), start=1):
                m = BANNED_RE.search(line)
                if m:
                    violations.append(f"git log line {line_no}: matched forbidden token '{m.group(0)}'")
    except Exception:
        pass
    return violations


def main() -> int:
    errors = check_git_identity() + check_files() + check_git_commits()
    if errors:
        print("❌ [Sanitization Gate FAILED] Sensitive tokens or wrong identity detected:", file=sys.stderr)
        for err in errors[:30]:
            print(f"  - {err}", file=sys.stderr)
        return 1
    print("✅ [Sanitization Gate PASSED] 0 sensitive tokens found; identity locked to tree-lancer <huan.li.24@qq.com>.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
