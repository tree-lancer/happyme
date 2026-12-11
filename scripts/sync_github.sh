#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT_DIR}"

# 1. Enforce sanitization & identity gate before staging/committing
python3 "${ROOT_DIR}/scripts/check_sanitized.py"

# 2. Stage changes if working tree is dirty
if [[ -n "$(git status --porcelain)" ]]; then
  msg="${1:-chore: sync latest updates}"
  git add -A
  python3 "${ROOT_DIR}/scripts/check_sanitized.py"
  git commit -m "${msg}"
fi

# 3. Push current branch to origin
branch="$(git rev-parse --abbrev-ref HEAD)"
echo "🚀 Syncing branch '${branch}' to GitHub (tree-lancer)..."
git push -u origin "${branch}"
echo "✅ Successfully synced '${branch}' to GitHub!"
