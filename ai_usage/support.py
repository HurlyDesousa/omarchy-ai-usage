"""Shared helpers for provider collectors and the engine update/read loop."""

from __future__ import annotations

import base64
import contextlib
import fcntl
import json
import os
import signal
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ai_usage.record import base_usage_record

APP_VERSION = "0.7.1"

STATE_HOME = Path(os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state"))
USAGE_STALE_SECONDS = 300
USAGE_MAX_RESPONSE_BYTES = 1 << 20


class RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """urllib keeps Authorization (and resends bodies) across redirects, even to
    another host. Every request here carries a token, so no redirect is followed."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(RefuseRedirects)


class CappedResponse:
    def __init__(self, response):
        self._response = response

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self._response.close()

    def __getattr__(self, name):
        return getattr(self._response, name)

    def read(self, *_args) -> bytes:
        length = str(self._response.headers.get("Content-Length") or "").strip()
        if length.isdigit() and int(length) > USAGE_MAX_RESPONSE_BYTES:
            raise ValueError("response too large")
        data = self._response.read(USAGE_MAX_RESPONSE_BYTES + 1)
        if len(data) > USAGE_MAX_RESPONSE_BYTES:
            raise ValueError("response too large")
        return data


def urlopen(request: urllib.request.Request, timeout: float):
    return CappedResponse(_OPENER.open(request, timeout=timeout))


@contextlib.contextmanager
def hold_signals():
    """A token refresh rotates the refresh token on the server: dying between
    the POST and saving the new pair would sign that app out. Termination and
    the update deadline wait until the block ends."""
    held = {signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGALRM}
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, held)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


@contextlib.contextmanager
def renewal_lock(name: str, wait_seconds: float = 10.0):
    """Yield True while holding this sign-in's renewal lock, False if busy."""
    lock_dir = STATE_HOME / "omarchy" / "ai-usage" / "locks"
    fd = -1
    try:
        lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(
            lock_dir / f"{name}.lock",
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
    except OSError:
        yield False
        return
    try:
        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(0.2)
        yield True
    finally:
        os.close(fd)


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def today() -> str:
    return time.strftime("%Y-%m-%d")


def number(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def make_base_record(agent_id: str) -> dict:
    return base_usage_record(agent_id, now_iso=now_iso())


def parse_updated_at(value: Any) -> float | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def ago(timestamp: float) -> str:
    minutes = max(0, int((time.time() - timestamp) // 60))
    if minutes < 60:
        return f"{minutes} min ago"
    if minutes < 48 * 60:
        return f"{minutes // 60} h ago"
    return f"{minutes // 1440} days ago"


def jwt_is_expired(token: str) -> bool:
    parts = str(token or "").split(".")
    if len(parts) < 2:
        return True
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
        exp = payload.get("exp")
        if exp is None:
            return False
        return float(exp) <= time.time()
    except Exception:
        return False


def field(data: dict, *names: str):
    for name in names:
        if name in data and data[name] is not None:
            return data[name]
    return None


def write_private_json(path: Path, data: dict, indent: int | None = None) -> None:
    """Atomically replace a credential file, keeping it owner-only (0600).

    The temp file is new (mkstemp: O_EXCL, 0600) and synced before the rename,
    so a crash or power cut leaves the old file or the new one, never a
    truncated or world-readable one."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(data, indent=indent) + ("\n" if indent else ""))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    with contextlib.suppress(OSError):
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


def add_tokens(
    day: str,
    model: str,
    tokens: int,
    *,
    today: str,
    today_tokens: int,
    total_tokens: int,
    model_usage: dict,
) -> tuple[int, int]:
    if tokens <= 0:
        return today_tokens, total_tokens
    total_tokens += tokens
    if day == today:
        today_tokens += tokens
    bucket = model_usage.setdefault(
        model,
        {
            "inputTokens": 0,
            "outputTokens": 0,
            "cacheReadInputTokens": 0,
            "cacheCreationInputTokens": 0,
        },
    )
    bucket["outputTokens"] = number(bucket.get("outputTokens")) + tokens
    return today_tokens, total_tokens


def fraction_from_percent_value(value: Any) -> float | None:
    try:
        percent = float(value)
    except (TypeError, ValueError):
        return None
    if percent != percent:
        return None
    if percent > 1:
        percent /= 100.0
    return min(1.0, max(0.0, percent))

CONSENT_FILE = STATE_HOME / "omarchy" / "ai-usage" / "consent.json"


def load_consent() -> dict:
    try:
        renew = json.loads(CONSENT_FILE.read_text(encoding="utf-8")).get("renew")
    except Exception:
        return {}
    return renew if isinstance(renew, dict) else {}


def consented(provider: str) -> bool:
    """Renewing a sign-in rewrites another app's credential file: only with consent."""
    return load_consent().get(provider) is True
