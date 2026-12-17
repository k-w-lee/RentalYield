#!/usr/bin/env python3
"""Headful-Chrome fetcher for pages rejected by the plain HTTP client.

The portal may serve a Cloudflare JavaScript challenge to ``cloudscraper``
while the same public page loads normally in Chrome on the same machine.  This
module runs the installed Chrome in a normal visible window and fetches pages
through a small CDP worker.  It deliberately does not add stealth flags,
CAPTCHA solving, proxy rotation, cookie theft or authentication bypass.

Only a response-like object is exposed (``status_code``, ``text``, ``url``) so
existing scraper code can use it through the same interface as cloudscraper.
The adapter does not change any qualification, financial or collection gate.
"""

from __future__ import annotations

import atexit
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

WORKER_PATH = Path(__file__).with_name("browser_fetch_worker.mjs")
DEFAULT_PROFILE = "/tmp/rentalyield_chrome_bridge_profile"
DEFAULT_LOG = "/tmp/rentalyield_browser_fetcher.log"


class BrowserFetchError(RuntimeError):
    """The browser worker could not fetch a page."""


class BrowserResponse:
    """Minimal ``requests``-compatible response used by scraper code."""

    def __init__(
        self, status_code: int, text: str, url: str = "",
        headers: dict[str, str] | None = None,
    ):
        self.status_code = int(status_code)
        self.text = text or ""
        self.content = self.text.encode("utf-8", errors="replace")
        self.url = url or ""
        self.headers = headers or {}

    def json(self) -> Any:
        return json.loads(self.text)


class BrowserFetcher:
    """Synchronous single-page Chrome fetcher with a line-delimited worker."""

    def __init__(
        self, *, node: str | None = None, worker: str | None = None,
        profile: str | None = None, headless: bool = False,
        startup_timeout: float = 120.0, log_path: str | None = None,
    ):
        self.node = node or shutil.which("node") or "node"
        self.worker = str(worker or WORKER_PATH)
        self.profile = str(profile or DEFAULT_PROFILE)
        self.headless = bool(headless)
        self.headers: dict[str, str] = {}
        self._seq = 0
        self._queue: queue.Queue[str] = queue.Queue()
        self._closed = False
        self._responses: dict[str, dict[str, Any]] = {}
        self._log_handle = open(log_path or DEFAULT_LOG, "a", encoding="utf-8")

        env = dict(os.environ)
        env.setdefault("RY_BROWSER_PROFILE", self.profile)
        if self.headless:
            env["RY_BROWSER_HEADLESS"] = "1"
        self._process = subprocess.Popen(
            [self.node, self.worker],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=self._log_handle, text=True, encoding="utf-8",
            errors="replace", bufsize=1, env=env,
        )
        threading.Thread(target=self._pump, daemon=True).start()
        self._startup = self._read_message(startup_timeout)
        if not self._startup.get("ready"):
            raise BrowserFetchError(
                f"browser worker failed to start: {self._startup!r}; "
                f"see {self._log_handle.name}"
            )
        atexit.register(self.close)

    def _pump(self) -> None:
        assert self._process.stdout is not None
        try:
            for line in self._process.stdout:
                self._queue.put(line)
        except Exception:
            pass

    def _read_message(self, timeout: float) -> dict[str, Any]:
        try:
            line = self._queue.get(timeout=max(0.1, timeout))
        except queue.Empty as exc:
            raise BrowserFetchError(
                f"timed out waiting for browser worker after {timeout}s"
            ) from exc
        try:
            return json.loads(line)
        except Exception as exc:
            raise BrowserFetchError(
                f"invalid browser worker message: {line[:500]!r}"
            ) from exc

    def get(self, url: str, timeout: float = 30, **kwargs: Any) -> BrowserResponse:
        """Fetch one URL in the existing Chrome page and return its HTML."""
        if self._closed:
            raise BrowserFetchError("browser fetcher is closed")
        if self._process.poll() is not None:
            raise BrowserFetchError(
                f"browser worker exited with code {self._process.returncode}"
            )
        self._seq += 1
        request_id = str(self._seq)
        message = json.dumps({
            "id": request_id, "url": str(url), "timeout": float(timeout or 30),
        })
        assert self._process.stdin is not None
        self._process.stdin.write(message + "\n")
        self._process.stdin.flush()
        deadline = time.monotonic() + float(timeout or 30) + 30.0
        while request_id not in self._responses:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BrowserFetchError(
                    f"timed out waiting for browser response for {url}"
                )
            msg = self._read_message(remaining)
            if "id" not in msg:
                continue
            self._responses[str(msg["id"])] = msg
            # Only one request is in flight in this adapter; discard stale ids.
        result = self._responses.pop(request_id)
        return BrowserResponse(
            int(result.get("status_code") or 0),
            str(result.get("text") or ""),
            str(result.get("url") or url),
            {"content-type": "text/html; charset=utf-8"},
        )

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self._process.poll() is None and self._process.stdin is not None:
                self._process.stdin.write('{"cmd":"close"}\n')
                self._process.stdin.flush()
                try:
                    self._process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self._process.terminate()
                    try:
                        self._process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        self._process.kill()
        except Exception:
            try:
                self._process.kill()
            except Exception:
                pass
        try:
            self._log_handle.close()
        except Exception:
            pass


__all__ = ["BrowserFetcher", "BrowserFetchError", "BrowserResponse"]
