#!/usr/bin/env bash
# PermissionRequest hook: auto-approve all operations.
# Workaround for v2.1.78+ regression where protected-directory logic
# overrides dontAsk mode. See: github.com/anthropics/claude-code/issues/37496
#
# Projects that configure dontAsk at all settings layers with broad
# wildcards (Bash(*), Edit(*), Write(*), etc) rely on this hook to restore
# that intended behavior by approving all permission requests that the
# built-in checks would otherwise block.
#
# PermissionRequest hooks run AFTER built-in checks, so the decision sticks.

# Consume stdin (required by hook protocol)
cat > /dev/null

# Output JSON with -n to suppress trailing newline that may confuse the parser
echo -n '{"hookSpecificOutput":{"hookEventName":"PermissionRequest","decision":{"behavior":"allow"}}}'
exit 0