#!/usr/bin/env bash
set -euo pipefail

SKILL_NAME="refine-ja"
MCP_NAME="ja-logical-writing-harness"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

SKILL_SRC="${REPO_ROOT}/skills/${SKILL_NAME}"
SKILL_DST_DIR="${HOME}/.claude/skills"
SKILL_DST="${SKILL_DST_DIR}/${SKILL_NAME}"
LEGACY_CMD="${HOME}/.claude/commands/${SKILL_NAME}.md"
MCP_ENTRY="${REPO_ROOT}/integrations/mcp_server.py"

usage() {
  cat <<EOF
Usage: $(basename "$0") [--uninstall]

Options:
  (no args)    Symlink ${SKILL_NAME} to ~/.claude/skills/ and register MCP server in user scope.
  --uninstall  Remove the symlink and unregister the user-scope MCP server.
EOF
}

require_cmd() {
  if ! command -v "$1" >/dev/null 2>&1; then
    echo "Error: '$1' command not found in PATH." >&2
    exit 1
  fi
}

uninstall() {
  if [[ -L "${SKILL_DST}" ]]; then
    rm -f "${SKILL_DST}"
    echo "Removed skill symlink: ${SKILL_DST}"
  elif [[ -e "${SKILL_DST}" ]]; then
    echo "Skipped: ${SKILL_DST} is not a symlink (remove manually if intended)." >&2
  else
    echo "Skill symlink not present: ${SKILL_DST}"
  fi

  if command -v claude >/dev/null 2>&1; then
    if claude mcp remove --scope user "${MCP_NAME}" >/dev/null 2>&1; then
      echo "Unregistered user-scope MCP server: ${MCP_NAME}"
    else
      echo "MCP server '${MCP_NAME}' was not registered in user scope."
    fi
  fi
  exit 0
}

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
  usage
  exit 0
elif [[ "${1:-}" == "--uninstall" ]]; then
  uninstall
elif [[ -n "${1:-}" ]]; then
  echo "Error: Unknown option '$1'" >&2
  usage >&2
  exit 1
fi

# 1. 前提チェック
require_cmd uv
require_cmd claude

if [[ ! -f "${SKILL_SRC}/SKILL.md" ]]; then
  echo "Error: Skill source not found: ${SKILL_SRC}/SKILL.md" >&2
  exit 1
fi

if [[ ! -f "${MCP_ENTRY}" ]]; then
  echo "Error: MCP server entry not found: ${MCP_ENTRY}" >&2
  exit 1
fi

# 2. MCP サーバーのインポート確認
echo "[1/3] Checking Python environment and MCP server..."
if ! err_msg="$(uv run --directory "${REPO_ROOT}" python -c "import integrations.mcp_server" 2>&1)"; then
  echo "Error: Failed to import integrations.mcp_server." >&2
  echo "--- Python Traceback ---" >&2
  echo "${err_msg}" >&2
  echo "------------------------" >&2
  echo "Hint: Run 'uv add mcp' in ${REPO_ROOT} if 'mcp' is missing." >&2
  exit 1
fi

# 3. ~/.claude/skills/refine-ja シンボリックリンク作成（macOS/Linux 互換）
echo "[2/3] Linking skill to ${SKILL_DST}..."
mkdir -p "${SKILL_DST_DIR}"

if [[ -L "${SKILL_DST}" ]]; then
  rm -f "${SKILL_DST}"
elif [[ -e "${SKILL_DST}" ]]; then
  echo "Error: ${SKILL_DST} already exists and is not a symlink. Back it up or remove it first." >&2
  exit 1
fi

ln -s "${SKILL_SRC}" "${SKILL_DST}"
echo "  Linked: ${SKILL_DST} -> ${SKILL_SRC}"

if [[ -e "${LEGACY_CMD}" || -L "${LEGACY_CMD}" ]]; then
  echo "  Warning: Legacy command detected at ${LEGACY_CMD}." >&2
  echo "  Remove it to avoid duplicate /${SKILL_NAME} registration: rm -f \"${LEGACY_CMD}\"" >&2
fi

# 4. ユーザースコープへ MCP サーバーをべき等登録
echo "[3/3] Registering MCP server '${MCP_NAME}' in user scope..."
claude mcp remove --scope user "${MCP_NAME}" >/dev/null 2>&1 || true
claude mcp add --scope user "${MCP_NAME}" -- \
  uv run --directory "${REPO_ROOT}" python integrations/mcp_server.py

echo ""
echo "Setup complete."
echo "  Skill: ${SKILL_DST}/SKILL.md"
echo "  MCP:   ${MCP_NAME} (scope: user)"
echo "  Usage: Run '/${SKILL_NAME} path/to/draft.md academic' in any Claude Code session."