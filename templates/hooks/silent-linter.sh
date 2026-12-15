#!/usr/bin/env bash
# Claude Code shows plain stdout/stderr of PreToolUse/PostToolUse hooks (exit 0) to the USER only; context
# for Claude must go through hookSpecificOutput.additionalContext (code.claude.com/docs/en/hooks).
pact_context() {  # usage: printf '%s' "$MSG" | pact_context PostToolUse
  python3 -c 'import json,sys; m=sys.stdin.read().strip(); m and print(json.dumps({"hookSpecificOutput":{"hookEventName":sys.argv[1],"additionalContext":m}}))' "$1"
}
# =============================================================================
# PACT PostToolUse Hook — Silent linter (only surfaces errors)
#
# Runs your project's static analyzer after every edit. Silent when clean.
# Over a 100-edit session, suppressing "No issues found!" saves hundreds
# of lines of wasted context.
#
# CUSTOMIZE: Replace the analyzer command with your project's tool.
# =============================================================================

# ---- CUSTOMIZE: Your analyzer command ----
# Dart/Flutter:   dart analyze lib
# TypeScript:     npx tsc --noEmit
# Python:         ruff check .
# Rust:           cargo check 2>&1
# Go:             go vet ./...

OUTPUT=$(dart analyze lib 2>&1)

# ---- CUSTOMIZE: Your error/warning patterns ----
# Dart:       'error •\|warning •'
# TypeScript: 'error TS'
# Python:     'error\|warning'
# Rust:       'error\[E'

if echo "$OUTPUT" | grep -q 'error •\|warning •'; then
  echo "$OUTPUT" | grep 'error •\|warning •' | pact_context PostToolUse
fi
exit 0
