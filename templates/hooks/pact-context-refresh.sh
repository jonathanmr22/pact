#!/usr/bin/env bash
# PACT context refresh — thin bash wrapper around pact-context-refresh.py.
#
# Runs PreEdit / PreBash. Reads .claude/memory/pact_session_state.yaml
# and emits soft nudges into agent context when the ledger shows the
# agent is in a known failure pattern (debugging without bug_fix,
# many edits without skills scan, SQL without schema_verify, etc.).
#
# Usage from settings.json:
#   command: bash $CLAUDE_PROJECT_DIR/.claude/hooks/pact-context-refresh.sh
#
# Always exits 0 — never block tool execution.

PROJECT_ROOT="${CLAUDE_PROJECT_DIR:-$(pwd)}"
LEDGER="$PROJECT_ROOT/.claude/memory/pact_session_state.yaml"

# Skip silently if ledger doesn't exist yet (first tool call of session)
[ -f "$LEDGER" ] || exit 0

PY=$(command -v python3 || command -v python)

"$PY" "$PROJECT_ROOT/.claude/hooks/pact-context-refresh.py" "$LEDGER" 2>/dev/null

exit 0
