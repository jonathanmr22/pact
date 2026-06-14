#!/usr/bin/env bash
# UserPromptSubmit hook: detects bug-related keywords in user messages
# and reminds the agent to create a bug tracker file BEFORE debugging.
#
# This hook outputs a reminder (not a block) when the user's message
# suggests they're reporting a bug. The agent should then create a
# bugs/{system}/{system}-NNN.yaml file immediately.

INPUT=$(cat)

# Extract the user's message from the hook payload
MESSAGE=$(echo "$INPUT" | python3 -c "
import sys, json
try:
    d = json.load(sys.stdin)
    print(d.get('tool_input', {}).get('message', d.get('message', '')))
except:
    print('')
" 2>/dev/null)

# Skip if message is empty or very short
if [ ${#MESSAGE} -lt 10 ]; then
  exit 0
fi

# Check for bug-related keywords (case-insensitive)
if echo "$MESSAGE" | grep -qiE 'bug|broken|not working|keeps happening|still doing it|doesnt work|doesn.t work|phantom|duplicate|wrong|crash|error|fail|regress|stuck|freeze|hang|loop|infinite|spam|flicker'; then
  echo ""
  echo "═══ BUG DETECTED IN USER MESSAGE ═══"
  echo "  The user appears to be reporting a bug."
  echo "  Create a bugs/{system}/{system}-NNN.yaml file NOW,"
  echo "  BEFORE you start debugging. Log every attempt in real time."
  echo "  Check _SOLUTIONS.yaml for matching tags first."
  echo "═════════════════════════════════════"
fi

exit 0
