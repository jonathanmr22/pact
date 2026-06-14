#!/usr/bin/env bash
# pre-tool-block-websearch.sh — TIERED policy on WebSearch (formerly hard-block).
#
# History: WebSearch was once hard-blocked under the rule "returns snippet
# summaries, stale > 50% of the time, use the local search script." The
# policy was later re-tiered based on an agent-vs-scraping analysis. This
# hook now emits a soft-warn with explicit tier routing guidance — the agent
# can proceed with WebSearch when it has read the warning and the use case
# fits Tier 3.
#
# THE TIERS (see your project's research-routing doc and model-setup skill):
#
#   TIER 1 — cheap, deterministic, first-pass. Use:
#     - your project's local search script (e.g. DDG + Wikipedia)
#     - a Cloudflare-aware stealth fetcher
#     - curl_cffi.requests.get(url, impersonate='chrome')
#   For: fields-from-known-URL, factual claim validation, Cloudflare refetch,
#   batch URL discovery.
#
#   TIER 2 — discover + synthesize. Use:
#     - Agent subagent (general-purpose) with task: "research X across the
#       Tier-1 sources and synthesize". Subagent uses Tier-1 fetchers, NOT
#       raw WebFetch.
#   For: find-consensus across many sources, open-ended sentiment, when the
#   URL set isn't known up front.
#
#   TIER 3 — fallback when Tier 1 + Tier 2 are inapplicable. WebSearch:
#     - Specific factual lookup where Google-grade index quality matters
#     - Verifying a claim that the local search script couldn't surface a URL for
#     - Time-sensitive (last 7 days) news where DDG lags Google's crawl
#   For: niche queries the free indexes miss, post-Wikipedia events, fast
#   factual Q&A where you don't need full page content.
#
# WebSearch is allowed but a Tier-1-first attempt is expected. If you
# haven't tried the local search script yet for this query, do that first; if it
# returned <3 useful URLs, proceed with WebSearch.
#
# Subagent WebSearch/WebFetch is always allowed (separate context, no hook
# firing). Be honest about which path you took.

set -euo pipefail

# Soft-warn — permissionDecision=ask sends the reason to the agent as a
# system reminder; the agent can still invoke WebSearch but does so with
# the tier-routing guidance freshly in context.
cat <<'JSON'
{
  "hookSpecificOutput": {
    "hookEventName": "PreToolUse",
    "permissionDecision": "ask",
    "permissionDecisionReason": "WebSearch is TIER 3 in the research routing policy. Before invoking, confirm: (1) have you tried the project's local search script (Tier 1)? (2) is the use case open-ended-synthesis that warrants a subagent (Tier 2)? Tier 3 (this WebSearch call) is correct ONLY for niche queries the free indexes miss, post-Wikipedia events, or fast factual Q&A where you don't need full page content. If you've already done Tier 1+2 and need WebSearch, proceed — the ask-prompt acknowledges that. See your project's research-routing doc and model-setup skill for the full policy."
  }
}
JSON
