#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${REPO_ROOT}"

echo "==> [1/5] ruff check"
uv run --frozen ruff check .

echo "==> [2/5] mypy (mypy==2.5.0)"
MYPY_PIN="mypy==2.5.0"
MYPY_ARGS=(--python-version 3.11 --ignore-missing-imports --follow-imports=silent src/research_intel)
MYPY_BIN=""
if command -v mypy >/dev/null 2>&1; then
    MYPY_BIN="$(command -v mypy)"
elif [[ -x "/opt/pipx/bin/mypy" ]]; then
    MYPY_BIN="/opt/pipx/bin/mypy"
fi

if command -v uvx >/dev/null 2>&1; then
    uvx --from "${MYPY_PIN}" mypy "${MYPY_ARGS[@]}"
elif [[ -n "${MYPY_BIN}" ]]; then
    "${MYPY_BIN}" "${MYPY_ARGS[@]}"
else
    echo "[SKIP] mypy not found via uvx (${MYPY_PIN}), PATH, or /opt/pipx/bin/mypy"
fi

echo "==> [3/5] pytest"
uv run --frozen pytest -q

echo "==> [4/5] ri compile-roles --check --json"
uv run --frozen ri compile-roles --check --json

echo "==> [5/5] ri sync-adapters --check --json"
uv run --frozen ri sync-adapters --check --json

echo "[OK] All local verification gates passed."
