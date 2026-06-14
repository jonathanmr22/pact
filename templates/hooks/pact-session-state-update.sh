#!/usr/bin/env bash
# PACT session-state ledger maintenance — thin wrapper around the Python script.
#
# Runs on PreToolUse + PostToolUse for Edit/Write/Bash/Read/TaskCreate/TaskUpdate/
# TaskList/TaskGet/Agent (TodoWrite kept for back-compat; disabled by default since
# Claude Code v2.1.142, where the Task* family replaced it).
# Updates .claude/memory/pact_session_state.yaml so other PACT hooks can
# answer "what has the agent done so far?".
#
# Usage from settings.json:
#   command: bash $CLAUDE_PROJECT_DIR/.claude/hooks/pact-session-state-update.sh post
#
# Always exits 0 — never block tool execution on ledger errors.

PHASE="${1:-post}"
PROJECT_ROOT="${CLAUDE_PROJECT_DIR:-$(pwd)}"
LEDGER="$PROJECT_ROOT/.claude/memory/pact_session_state.yaml"

# Prefer python3; fall back to `python` if python3 isn't on PATH.
PY=$(command -v python3 || command -v python)

# Forward stdin (the hook event JSON) to the Python worker.
"$PY" "$PROJECT_ROOT/.claude/hooks/pact-session-state-update.py" \
  "$LEDGER" "$PHASE" 2>/dev/null

exit 0
