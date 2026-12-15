#!/usr/bin/env bash
# ============================================================================
# Preflight — architectural metacognitive checks
# ============================================================================
# PostToolUse hook that fires AFTER edits. Unlike post-edit-warnings.sh
# (syntax-level: missing braces, mounted checks), Preflight catches
# ARCHITECTURAL mistakes: wrong call site, missing platform config,
# unverified API assumptions, state changes without UI notification.
#
# Checks defined in preflight-checks.yaml (data-driven, expandable).
# Adding a new check = adding YAML. No script changes needed.
#
# Each check fires ONCE per session (session-scoped dedup prevents alert fatigue).
# ============================================================================

INPUT=$(cat)

# Claude Code shows plain stdout/stderr of PreToolUse/PostToolUse hooks (exit 0) to the USER only; context
# for Claude must go through hookSpecificOutput.additionalContext (code.claude.com/docs/en/hooks).
pact_context() {  # usage: printf '%s' "$MSG" | pact_context PostToolUse
  python3 -c 'import json,sys; m=sys.stdin.read().strip(); m and print(json.dumps({"hookSpecificOutput":{"hookEventName":sys.argv[1],"additionalContext":m}}))' "$1"
}

# Extract file_path from the hook input
FILE_PATH=$(echo "$INPUT" | grep -o '"file_path"[[:space:]]*:[[:space:]]*"[^"]*"' | head -1 | sed 's/.*"file_path"[[:space:]]*:[[:space:]]*"//;s/"$//')

# Only check source files (customize extensions for your project)
if [[ ! "$FILE_PATH" =~ \.(dart|ts|tsx|js|jsx|py|rs|go|xml|yaml)$ ]]; then
  exit 0
fi

# Skip test/generated files
if [[ "$FILE_PATH" =~ /test/ ]] || [[ "$FILE_PATH" =~ \.(g|generated)\. ]]; then
  exit 0
fi

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
CHECKS_FILE="$SCRIPT_DIR/preflight-checks.yaml"

if [ ! -f "$CHECKS_FILE" ]; then
  exit 0
fi

# Extract new_string from the JSON input (the content being written)
NEW_STRING=$(python3 -c "
import sys, json
try:
    d = json.load(sys.stdin)
    ti = d.get('tool_input', {})
    ns = ti.get('new_string', '') or ti.get('content', '')
    print(ns)
except:
    pass
" <<< "$INPUT" 2>/dev/null)

# Extract session_id from hook input JSON (per-conversation, no shared state)
SESSION_ID=$(echo "$INPUT" | grep -o '"session_id"[[:space:]]*:[[:space:]]*"[^"]*"' \
  | head -1 | sed 's/.*"session_id"[[:space:]]*:[[:space:]]*"//;s/"$//')
[ -z "$SESSION_ID" ] && SESSION_ID=$(cat "${TEMP:-${TMP:-/tmp}}/claude_session_id.txt" 2>/dev/null || echo "default")
STATE_FILE="${TEMP:-${TMP:-/tmp}}/preflight_fired_${SESSION_ID}.json"

# Run checks (with session dedup)
WARNINGS=$(python3 -c "
import sys, re, json, os

try:
    import yaml
except ImportError:
    print('Preflight: PyYAML not installed (pip install pyyaml)', file=sys.stderr)
    sys.exit(0)

checks_file = sys.argv[1]
file_path = sys.argv[2]
state_file = sys.argv[3]
new_string = sys.stdin.read()

with open(checks_file, 'r', encoding='utf-8') as f:
    config = yaml.safe_load(f)

if not config or 'checks' not in config:
    sys.exit(0)

# Load session state (which checks already fired)
already_fired = set()
if os.path.exists(state_file):
    try:
        with open(state_file, 'r') as f:
            already_fired = set(json.load(f))
    except:
        pass

fired = []

for check in config['checks']:
    cid = check.get('id', 'unknown')

    # Skip if already fired this session
    if cid in already_fired:
        continue

    trigger = check.get('trigger', {})
    file_match = trigger.get('file_match', '')
    content_new = trigger.get('content_new', '')
    require_all = trigger.get('require_all', True)

    matches = []

    if file_match:
        matches.append(bool(re.search(file_match, file_path)))
    if content_new:
        matches.append(bool(re.search(content_new, new_string)))

    if not matches:
        continue

    if require_all:
        triggered = all(matches)
    else:
        triggered = any(matches)

    if triggered:
        fired.append(check)

if fired:
    # Save fired check IDs to session state
    new_fired = already_fired | {c.get('id', '?') for c in fired}
    try:
        with open(state_file, 'w') as f:
            json.dump(list(new_fired), f)
    except:
        pass

    for check in fired:
        severity = check.get('severity', 'think').upper()
        cid = check.get('id', 'unknown')
        msg = check.get('message', '').strip()
        root = check.get('root_pattern', '')
        print(f'Preflight [{cid}]: {msg}')
        if root:
            print(f'   Root pattern: {root}')
        print()
" "$CHECKS_FILE" "$FILE_PATH" "$STATE_FILE" <<< "$NEW_STRING" 2>/dev/null)

if [ -n "$WARNINGS" ]; then
  echo "$WARNINGS" | pact_context PostToolUse
  # Emit PACT events for dashboard
  if [ -f "$SCRIPT_DIR/pact-event-logger.sh" ]; then
    echo "$WARNINGS" | grep -oP 'Preflight \[\K[^\]]+' | while read -r check_id; do
      bash "$SCRIPT_DIR/pact-event-logger.sh" "preflight" "{\"check\":\"$check_id\",\"file\":\"$FILE_PATH\"}" "$SESSION_ID" 2>/dev/null &
    done
  fi
fi

exit 0
