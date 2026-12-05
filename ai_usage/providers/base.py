"""Provider adapter protocol behind the Usage Record seam."""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from typing import Any, Callable


class UsageProvider(ABC):
    """One usage source: collect a Usage Record and present it for the panel."""

    id: str
    name: str
    renewable: bool = False
    missing_help: tuple[str, str] = ("No usage data yet", "Open the panel again to collect usage.")

    # Injected by the engine so notice/stale logic stays shared without cycles.
    parse_updated_at: Callable[[Any], float | None] | None = None
    ago: Callable[[float], str] | None = None
    stale_seconds: int = 300
    renew_help: str = ""

    def __init__(
        self,
        *,
        parse_updated_at: Callable[[Any], float | None] | None = None,
        ago: Callable[[float], str] | None = None,
        stale_seconds: int | None = None,
        renew_help: str | None = None,
    ) -> None:
        if parse_updated_at is not None:
            self.parse_updated_at = parse_updated_at
        if ago is not None:
            self.ago = ago
        if stale_seconds is not None:
            self.stale_seconds = stale_seconds
        if renew_help is not None:
            self.renew_help = renew_help

    @abstractmethod
    def collect(self) -> dict[str, Any]:
        """Fetch/build a Usage Record for this source (may touch disk/network)."""

    @abstractmethod
    def panel_limits(self, limits: list[dict]) -> list[dict]:
        """Turn raw limit rows into the captioned rows the panel shows."""

    def normalize_auth_help(self, record: dict) -> tuple[str, str]:
        """Providers override when they rewrite Initialize / missing-auth copy."""
        usage_status = str(record.get("usageStatusText") or "").strip()
        auth_help = str(record.get("authHelpText") or "").strip()
        return usage_status, auth_help

    def sign_in_lapsed(self, usage_status: str) -> bool:
        return False

    def notice(self, usage_status: str, panel_limits: list[dict], record: dict) -> str:
        parse_updated_at = self.parse_updated_at
        ago = self.ago
        if parse_updated_at is None or ago is None:
            return ""
        fetched = parse_updated_at(record.get("limitsFetchedAt"))
        if panel_limits and fetched is not None and time.time() - fetched > 2 * self.stale_seconds:
            renew = record.get("authHelpText") == self.renew_help
            return f"Last checked {ago(fetched)}." + (f" {self.renew_help}" if renew else "")
        return ""
