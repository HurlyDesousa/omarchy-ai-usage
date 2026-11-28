"""Usage Record seam shared by every provider adapter.

A Usage Record is the dict persisted as ``~/.local/state/omarchy/agents/usage/<id>.json``
and consumed by the SpaceXAI panel. Providers collect into this shape; the read path
never switches on ``agent_id`` for captions, auth help, or lapse detection.
"""

from __future__ import annotations

from typing import Any

# Live sources that still write their own state files. The panel shows one
# SpaceXAI plan view built from these, because Cursor / Grok Bot / SuperGrok
# share the same allowance.
AGENT_USAGE_IDS = ("cursor", "grokbot", "grok")
AGENT_USAGE_NAMES = {
    "cursor": "Cursor",
    "grokbot": "Grok Bot",
    "grok": "SuperGrok",
    "spacexai": "SpaceXAI",
}

USAGE_RECORD_SCHEMA_VERSION = 1


def base_usage_record(agent_id: str, *, now_iso: str) -> dict[str, Any]:
    """Empty Usage Record for ``agent_id`` before a collector fills it in."""
    return {
        "schemaVersion": USAGE_RECORD_SCHEMA_VERSION,
        "id": agent_id,
        "name": AGENT_USAGE_NAMES.get(agent_id, agent_id),
        "updatedAt": now_iso,
        "ready": False,
        "hasLocalStats": False,
        "tierLabel": "",
        "usageStatusText": "unavailable",
        "authHelpText": "",
        "limits": [],
        "todayTotalTokens": 0,
        "todayPrompts": 0,
        "todaySessions": 0,
        "recentDays": [],
        "modelUsage": {},
    }


def normalize_usage_record(agent_id: str, record: dict[str, Any]) -> dict[str, Any]:
    """Normalize id/name on a loaded Usage Record (display-name aliases included)."""
    normalized = dict(record)
    normalized["id"] = agent_id
    name = str(normalized.get("name") or "").strip()
    if not name:
        normalized["name"] = AGENT_USAGE_NAMES.get(agent_id, agent_id)
    elif agent_id == "grok" and name in (
        "Grok",
        "Grok Build",
        "Grok (grok build)",
        "Grok (chat and build)",
    ):
        normalized["name"] = AGENT_USAGE_NAMES["grok"]
    return normalized
