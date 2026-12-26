"""Shared test helpers: a temporary headless browser, a local site with an input counter, and the browser policy.

Rules enforced here: the browser is started by the test on a free loopback port with a
temporary profile; the test stops exactly that process by pid and removes the profile.
Port 9222 and personal profiles are never used. With AGY_REQUIRE_BROWSER=1 a missing browser
is an error instead of a skip.
"""

from __future__ import annotations

import http.server
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.engine import resolve_browser_binary

PROJECT_ROOT = Path(__file__).resolve().parent.parent
REQUIRE_ENV = "AGY_REQUIRE_BROWSER"
RESERVED_PORT = 9222


def missing_browser(message: str) -> None:
    """Fail when AGY_REQUIRE_BROWSER=1, otherwise skip the test class."""
    if os.environ.get(REQUIRE_ENV) == "1":
        raise RuntimeError(f"browser required but unavailable: {message}")
    raise unittest.SkipTest(message)


def find_browser() -> Path | None:
    return resolve_browser_binary("edge" if os.name == "nt" else None)


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    if port == RESERVED_PORT:
        return free_port()
    return port


@dataclass
class BrowserProcess:
    process: subprocess.Popen[bytes]
    port: int
    profile: Path

    @property
    def endpoint(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def pid(self) -> int:
        return self.process.pid

    def stop(self) -> None:
        """Stop exactly this process tree, then remove its temporary profile."""
        if self.process.poll() is None:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(self.pid), "/T", "/F"], capture_output=True, check=False
                )
            else:
                self.process.kill()
            try:
                self.process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=15)
        shutil.rmtree(self.profile, ignore_errors=True)


def launch_browser() -> BrowserProcess:
    """Start a temporary headless browser on a free port. Raises through missing_browser when unavailable."""
    binary = find_browser()
    if binary is None:
        raise _MissingBrowser("no Chromium or Edge binary found")
    port = free_port()
    profile = Path(tempfile.mkdtemp(prefix="agy-test-profile-"))
    cmd = [
        str(binary),
        "--headless=new",
        "--disable-gpu",
        "--no-first-run",
        "--no-default-browser-check",
        "--remote-debugging-address=127.0.0.1",
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile}",
    ]
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        cmd.append("--no-sandbox")
    cmd.append("about:blank")
    log_path = profile / "agy-browser-stderr.log"
    with log_path.open("wb") as log:
        process = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=log)
    browser = BrowserProcess(process=process, port=port, profile=profile)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if process.poll() is not None:
            break
        try:
            with urllib.request.urlopen(f"{browser.endpoint}/json/version", timeout=1) as response:
                if response.status == 200:
                    return browser
        except OSError:
            time.sleep(0.2)
    code = process.poll()
    detail = log_path.read_text(encoding="utf-8", errors="replace")[-1500:].strip()
    browser.stop()
    raise RuntimeError(
        f"the temporary browser did not expose CDP on its port ({binary.name}, exit code {code}): {detail}"
    )


class _MissingBrowser(RuntimeError):
    pass


def require_browser() -> BrowserProcess | None:
    """Launch a browser, or follow the missing-browser policy (error or skip)."""
    try:
        return launch_browser()
    except _MissingBrowser as exc:
        missing_browser(str(exc))
    return None


COUNTER_PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>counter</title></head>
<body>
<h1>Counter page</h1>
<button id="go" onclick="fetch('/hit?k=go', {method: 'POST'})">Go</button>
<input id="name" type="text" aria-label="Name">
<div id="out"></div>
<div id="deep"><button id="deepbtn" onclick="fetch('/hit?k=deep', {method: 'POST'})"><span id="deepspan">Save item</span></button></div>
<form id="order" action="/submitted" method="get">
  <input id="qty" name="qty" type="text" aria-label="Quantity">
  <button id="place" type="submit"><span id="placespan">Continue</span></button>
</form>
<button id="removebtn" onclick="fetch('/hit?k=remove', {method: 'POST'})">Delete account</button>
<input id="upload" type="file" aria-label="Upload">
<input id="pw" type="password" aria-label="Password">
<canvas id="canvas" width="300" height="120" style="border:1px solid #000"
  onclick="fetch('/hit?k=canvas', {method: 'POST'})"></canvas>
<a id="away" href="https://example.com/">Away</a>
<a id="local" href="/long.html">Local</a>
<button id="busy" onclick="const t = Date.now(); while (Date.now() - t < 3000) {}">Busy</button>
<div style="height:2000px"></div>
</body></html>
"""

LONG_PAGE = "<!doctype html><title>long</title><body><div style='height:3000px'>Scroll test</div></body>"


class _SiteHandler(http.server.BaseHTTPRequestHandler):
    server: "SiteServer"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        return

    def _send(self, status: int, body: bytes, content_type: str = "text/html; charset=utf-8") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - stdlib name
        parts = urllib.parse.urlsplit(self.path)
        if parts.path in ("/", "/counter.html"):
            self._send(200, COUNTER_PAGE.encode())
        elif parts.path == "/long.html":
            self._send(200, LONG_PAGE.encode())
        elif parts.path == "/submitted":
            self._send(200, b"<!doctype html><title>submitted</title><body>submitted</body>")
        elif parts.path == "/counts":
            self._send(200, json.dumps(self.server.counts(), sort_keys=True).encode(), "application/json")
        elif parts.path == "/redirect":
            self.server.record_auth(self.headers)
            self.send_response(302)
            self.send_header("Location", "/counts")
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self._send(404, b"not found")

    def do_POST(self) -> None:  # noqa: N802 - stdlib name
        parts = urllib.parse.urlsplit(self.path)
        if parts.path == "/hit":
            key = urllib.parse.parse_qs(parts.query).get("k", ["unknown"])[0]
            self.server.hit(key)
            self._send(200, b"ok", "text/plain")
        else:
            self._send(404, b"not found")


class SiteServer(http.server.ThreadingHTTPServer):
    """Local site on 127.0.0.1. Counts /hit requests per key."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _SiteHandler)
        self._lock = threading.Lock()
        self._counts: dict[str, int] = {}
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)
        self.auth_seen: list[dict[str, str]] = []

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"

    def start(self) -> SiteServer:
        self._thread.start()
        return self

    def stop(self) -> None:
        self.shutdown()
        self.server_close()

    def hit(self, key: str) -> None:
        with self._lock:
            self._counts[key] = self._counts.get(key, 0) + 1

    def counts(self) -> dict[str, int]:
        with self._lock:
            return dict(self._counts)

    def record_auth(self, headers: Any) -> None:
        with self._lock:
            self.auth_seen.append({k.lower(): v for k, v in headers.items()})


def start_site() -> SiteServer:
    return SiteServer().start()


def page_url(site: SiteServer, path: str = "/counter.html") -> str:
    return site.base_url + path


def open_test_page(endpoint: str, url: str) -> str:
    """Create a page at url on the temporary browser (test-owned tab) and return its target id."""
    req = urllib.request.Request(f"{endpoint}/json/new?{url}", method="PUT")
    with urllib.request.urlopen(req, timeout=10) as response:
        return str(json.loads(response.read())["id"])


async def attach_tab(endpoint: str, url: str) -> Any:
    """Open a test-owned page at url on the temporary browser and attach to it with the engine.

    Returns the engine and the tab, as (engine, tab). The caller disconnects the engine.
    """
    from core.engine import BrowserEngine

    target_id = open_test_page(endpoint, url)
    engine = BrowserEngine(endpoint, launch_missing=False)
    await engine.connect()
    tab = await engine.attach_target(target_id)
    await tab.page.wait_for_load_state("domcontentloaded")
    return engine, tab


@dataclass
class Scratch:
    """A temporary directory removed at the end of a test."""

    root: Path = field(default_factory=lambda: Path(tempfile.mkdtemp(prefix="agy-test-")))

    def close(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)
