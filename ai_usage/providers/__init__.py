"""Live usage providers (Cursor, Grok Bot, SuperGrok)."""

from __future__ import annotations

from ai_usage.providers.base import UsageProvider
from ai_usage.providers.cursor import CursorProvider
from ai_usage.providers.grok import GrokProvider
from ai_usage.providers.grokbot import GrokBotProvider
from ai_usage.support import USAGE_STALE_SECONDS, ago, parse_updated_at

_HELPERS = dict(
    parse_updated_at=parse_updated_at,
    ago=ago,
    stale_seconds=USAGE_STALE_SECONDS,
)

# Order matches the previous update loop: grokbot, cursor, grok.
# Shared helpers are passed at construction (no runtime singleton mutation).
LIVE_PROVIDERS: tuple[UsageProvider, ...] = (
    GrokBotProvider(**_HELPERS),
    CursorProvider(**_HELPERS),
    GrokProvider(**_HELPERS),
)

PROVIDERS_BY_ID: dict[str, UsageProvider] = {p.id: p for p in LIVE_PROVIDERS}


def provider_for(agent_id: str) -> UsageProvider | None:
    return PROVIDERS_BY_ID.get(agent_id)


__all__ = [
    "LIVE_PROVIDERS",
    "PROVIDERS_BY_ID",
    "UsageProvider",
    "CursorProvider",
    "GrokBotProvider",
    "GrokProvider",
    "provider_for",
]
