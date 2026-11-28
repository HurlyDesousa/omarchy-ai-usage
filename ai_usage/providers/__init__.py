"""Live usage providers (Cursor, Grok Bot, SuperGrok). Claude is intentionally omitted."""

from __future__ import annotations

from ai_usage.providers.base import UsageProvider
from ai_usage.providers.cursor import CursorProvider
from ai_usage.providers.grok import GrokProvider
from ai_usage.providers.grokbot import GrokBotProvider

# Order matches the previous update loop: grokbot, cursor, grok.
LIVE_PROVIDERS: tuple[UsageProvider, ...] = (
    GrokBotProvider(),
    CursorProvider(),
    GrokProvider(),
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
