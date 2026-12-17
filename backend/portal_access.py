#!/usr/bin/env python3
"""Portal access circuit breaker (v3.1.2).

No retry loop may keep hitting a portal that is persistently denying access.
The breaker is shared by every HTTP client wrapper in one run, counts only
consecutive blocking responses (default HTTP 403), stops all collection at
the configured threshold and yields an auditable state snapshot.
"""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Any


class PortalAccessRestricted(RuntimeError):
    """Raised once the shared circuit breaker has tripped."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class PortalAccessBreaker:
    """Run-scoped consecutive-blocking-response circuit breaker."""

    def __init__(
        self, consecutive_threshold: int = 3,
        status_codes: list[int] | tuple[int, ...] | None = None,
    ):
        self.consecutive_threshold = max(1, int(consecutive_threshold))
        self.status_codes = set(int(code) for code in (status_codes or [403]))
        self.consecutive_blocked = 0
        self.total_blocked = 0
        self.total_responses = 0
        self.tripped = False
        self.tripped_at = ""
        self.last_status: int | None = None
        self.last_url = ""
        self._lock = threading.Lock()
        self.trip_reason = ""

    def record_response(self, status_code: Any, url: str = "") -> bool:
        """Record one response; return True when the breaker is now tripped."""
        try:
            status = int(status_code)
        except (TypeError, ValueError):
            status = 0
        with self._lock:
            self.total_responses += 1
            self.last_status = status
            self.last_url = str(url or "")[:500]
            if status in self.status_codes:
                self.consecutive_blocked += 1
                self.total_blocked += 1
            else:
                self.consecutive_blocked = 0
            if (
                not self.tripped
                and self.consecutive_blocked >= self.consecutive_threshold
            ):
                self.tripped = True
                self.tripped_at = _utc_now()
                self.trip_reason = (
                    f"{self.consecutive_blocked} consecutive HTTP "
                    f"{','.join(str(code) for code in sorted(self.status_codes))} "
                    "responses"
                )
        return self.tripped

    def snapshot(self) -> dict[str, Any]:
        return {
            "status": "ACCESS_RESTRICTED" if self.tripped else "OK",
            "tripped": bool(self.tripped),
            "tripped_at": self.tripped_at,
            "trip_reason": self.trip_reason,
            "consecutive_blocked_responses": self.consecutive_blocked,
            "total_blocked_responses": self.total_blocked,
            "total_responses": self.total_responses,
            "threshold_consecutive": self.consecutive_threshold,
            "blocking_status_codes": sorted(self.status_codes),
            "last_status": self.last_status,
            "last_url": self.last_url,
        }


class CircuitBreakerScraper:
    """Wrap an HTTP session and enforce a shared access circuit breaker."""

    def __init__(self, inner: Any, breaker: PortalAccessBreaker):
        self._inner = inner
        self.access_breaker = breaker
        self.budget = getattr(inner, "budget", None)
        self.headers = getattr(inner, "headers", {})

    def get(self, *args: Any, **kwargs: Any) -> Any:
        if self.access_breaker.tripped:
            raise PortalAccessRestricted(self.access_breaker.trip_reason)
        response = self._inner.get(*args, **kwargs)
        url = args[0] if args else kwargs.get("url", "")
        if self.access_breaker.record_response(
            getattr(response, "status_code", 0), str(url),
        ):
            raise PortalAccessRestricted(self.access_breaker.trip_reason)
        return response

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


__all__ = [
    "PortalAccessRestricted",
    "PortalAccessBreaker",
    "CircuitBreakerScraper",
]
