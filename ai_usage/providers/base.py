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

    @abstractmethod
    def collect(self) -> dict[str, Any]:
        """Fetch/build a Usage Record for this source (may touch disk/network)."""

    @abstractmethod
    def panel_limits(self, limits: list[dict]) -> list[dict]:
        """Turn raw limit rows into the captioned rows the panel shows."""

    def normalize_auth_help(self, record: dict) -> tuple[str, str]:
        usage_status = str(record.get("usageStatusText") or "").strip()
        auth_help = str(record.get("authHelpText") or "").strip()
        if auth_help.lower() == "initialize":
            auth_help = "Sign in to Cursor on this machine, then refresh."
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
