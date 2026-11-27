#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILL_SRC="$SCRIPT_DIR/skills/sagagate/SKILL.md"

if [[ ! -f "$SKILL_SRC" ]]; then
  echo "Error: $SKILL_SRC not found." >&2
  exit 1
fi

TARGETS=(
  "${HOME}/.agents/skills/sagagate"
  "${HOME}/.gemini/antigravity-cli/skills/sagagate"
  "${HOME}/.claude/skills/sagagate"
)

installed=0
for dir in "${TARGETS[@]}"; do
  parent="$(dirname "$dir")"
  if [[ -d "$(dirname "$parent")" || "$dir" == "${HOME}/.agents/skills/sagagate" ]]; then
    mkdir -p "$dir"
    cp "$SKILL_SRC" "$dir/SKILL.md"
    echo "Installed sagagate skill -> $dir/SKILL.md"
    installed=$((installed + 1))
  fi
done

if [[ "$installed" -eq 0 ]]; then
  mkdir -p "${HOME}/.agents/skills/sagagate"
  cp "$SKILL_SRC" "${HOME}/.agents/skills/sagagate/SKILL.md"
  echo "Installed sagagate skill -> ${HOME}/.agents/skills/sagagate/SKILL.md"
fi
