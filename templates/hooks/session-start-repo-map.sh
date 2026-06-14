#!/usr/bin/env bash
# SessionStart hook: ensure knowledge/repo_map.md is fresh and surface a short
# signal so the agent knows to consult it before declaring features missing.
#
# - If the dirty flag is set OR the map is older than 24h, regenerate (cached
#   rebuild is ~1s via the mtime parse cache).
# - Emits hookSpecificOutput.additionalContext pointing at repo_map.md with a
#   one-line size hint. Non-blocking.
#
# This is the Tier-1 piece of the Aider-style repo-map system. The Tier-2
# pre-write existence-check hook surfaces specific hits at the moment of
# decision; this one keeps the artifact fresh and reminds the agent it exists.
set -euo pipefail

ROOT="${CLAUDE_PROJECT_DIR:-$(pwd)}"
MAP_MD="$ROOT/knowledge/repo_map.md"
MAP_JSON="$ROOT/plans/dashboard/data/repo_map.json"
DIRTY="$ROOT/.claude/memory/repo_map_dirty"
SCRIPT="$ROOT/scripts/repo_map.py"

# If the script doesn't exist yet (fresh clone), do nothing.
if [ ! -f "$SCRIPT" ]; then
    exit 0
fi

needs_regen=0
if [ ! -f "$MAP_MD" ]; then
    needs_regen=1
elif [ -f "$DIRTY" ]; then
    needs_regen=1
else
    # Stale-after-24h check (epoch comparison via stat — GNU or BSD).
    if [ -f "$MAP_MD" ]; then
        map_mtime=$(stat -c %Y "$MAP_MD" 2>/dev/null || stat -f %m "$MAP_MD" 2>/dev/null || echo 0)
        now=$(date +%s)
        age=$((now - map_mtime))
        if [ "$age" -gt 86400 ]; then
            needs_regen=1
        fi
    fi
fi

if [ "$needs_regen" = "1" ]; then
    # Cached regen — silent, fast. Run with timeout so we never block session start.
    timeout 30 python3 "$SCRIPT" build --quiet >/dev/null 2>&1 || true
fi

# Emit a short signal regardless. Pull node count + drift summary from JSON if available.
node_count="?"
flow_count="?"
flows_red=0
flows_amber=0
orphans=0
undoc_pairs=0
if [ -f "$MAP_JSON" ]; then
    node_count=$(grep -o '"node_count":[[:space:]]*[0-9]*' "$MAP_JSON" 2>/dev/null | head -1 | grep -o '[0-9]*' || echo "?")
    flow_count=$(grep -o '"flow_count":[[:space:]]*[0-9]*' "$MAP_JSON" 2>/dev/null | head -1 | grep -o '[0-9]*' || echo "?")
    flows_red=$(grep -o '"flows_red":[[:space:]]*[0-9]*' "$MAP_JSON" 2>/dev/null | head -1 | grep -o '[0-9]*' || echo 0)
    flows_amber=$(grep -o '"flows_amber":[[:space:]]*[0-9]*' "$MAP_JSON" 2>/dev/null | head -1 | grep -o '[0-9]*' || echo 0)
    orphans=$(grep -o '"orphaned_high_centrality_files":[[:space:]]*[0-9]*' "$MAP_JSON" 2>/dev/null | head -1 | grep -o '[0-9]*' || echo 0)
    undoc_pairs=$(grep -o '"undocumented_cross_flow_pairs":[[:space:]]*[0-9]*' "$MAP_JSON" 2>/dev/null | head -1 | grep -o '[0-9]*' || echo 0)
fi

# Build a drift summary fragment if any drift signals are nonzero
drift_msg=""
if [ "${flows_red:-0}" -gt 0 ] || [ "${flows_amber:-0}" -gt 0 ] || [ "${orphans:-0}" -gt 0 ] || [ "${undoc_pairs:-0}" -gt 0 ]; then
    drift_msg=" Drift: ${flows_red} red flows, ${flows_amber} amber flows, ${orphans} orphaned high-centrality files, ${undoc_pairs} undocumented cross-flow pairs. See dashboard Repo Map -> Drift sub-tab."
fi

cat <<JSON
{
  "hookSpecificOutput": {
    "hookEventName": "SessionStart",
    "additionalContext": "REPO MAP: knowledge/repo_map.md is current (${node_count} files, ${flow_count} feature flows indexed, PageRank + flow-membership). BEFORE declaring any feature/service/provider 'doesn't exist' or building a new file, READ knowledge/repo_map.md and search it for similar names. The Tier-2 pre-write hook surfaces hits + flow membership at the moment of decision.${drift_msg}"
  }
}
JSON
