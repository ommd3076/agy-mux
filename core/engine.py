"""Asynchronous, target-scoped browser engine using Playwright over CDP.

Architecture:
- Primary transport: Playwright async `connect_over_cdp`.
- Targeted fallback: Per-page `CDPSession` for canvas input and Fetch interception.
- Isolation: Attaches only to explicitly selected existing Chromium tabs.
- Preservation: Never closes pages or contexts; cleanly detaches sessions on exit.
- Serialization: Each tab gets an `asyncio.Lock` serializing all inputs and actions.

Limitations:
- No guaranteed unthrottled background execution. Chromium background tabs remain
  subject to timer throttling, lifecycle suspension, and OS resource constraints.
- No DOM access inside WebGL or canvas pixel buffers; canvas interaction requires
  coordinate-based inputs via the per-page CDPSession fallback.
- Raw CDP is not primary; Playwright async API is the primary engine interface.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
import urllib.error
import urllib.request

from playwright.async_api import (
    Browser,
    CDPSession,
    Page,
    Playwright,
    async_playwright,
)

LOG = logging.getLogger("agy_engine")


class EngineError(RuntimeError):
    """Base exception for browser engine failures."""


class CDPError(EngineError):
    """A protocol, transport, or browser-side command failure."""


class TargetNotFoundError(EngineError):
    """Raised when an explicitly requested target tab cannot be found."""


@dataclass(frozen=True, slots=True)
class Target:
    target_id: str
    type: str
    title: str
    url: str
    websocket_url: str = ""


class TabSession:
    """An attached, explicitly selected existing Chromium tab.

    Serializes all interactions through a dedicated lock and manages an
    optional per-page CDPSession for fallback operations (canvas, Fetch).
    Never closes the underlying Page or BrowserContext upon detachment.
    """

    def __init__(
        self,
        page: Page,
        target_id: str,
        title: str,
        url: str,
        engine: BrowserEngine,
    ) -> None:
        self.page = page
        self.target_id = target_id
        self.title = title
        self.url = url
        self.engine = engine
        self.lock = asyncio.Lock()
        self._cdp_session: CDPSession | None = None
        self._attached: bool = True
        self._registered_skills: set[Any] = set()
        self._cleanup_callbacks: list[Any] = []

    def register_skills(self, skills: Any) -> None:
        """Register a BrowserSkills instance with this tab for lifecycle management."""
        self._registered_skills.add(skills)

    def unregister_skills(self, skills: Any) -> None:
        """Unregister a BrowserSkills instance."""
        self._registered_skills.discard(skills)

    def register_cleanup(self, callback: Any) -> None:
        """Register an arbitrary async cleanup callback."""
        self._cleanup_callbacks.append(callback)

    def unregister_cleanup(self, callback: Any) -> None:
        """Unregister a cleanup callback."""
        if callback in self._cleanup_callbacks:
            self._cleanup_callbacks.remove(callback)

    @property
    def is_attached(self) -> bool:
        return self._attached

    async def get_cdp_session(self) -> CDPSession:
        """Lazily initialize and return a per-page CDPSession fallback."""
        if not self._attached:
            raise EngineError(f"Tab {self.target_id} is detached")
        if self._cdp_session is None:
            self._cdp_session = await self.page.context.new_cdp_session(self.page)
        return self._cdp_session

    async def detach(self) -> None:
        """Detach this tab session and its CDPSession cleanly.

        Shuts down any active response interception and removes passive observers
        on registered skills instances before detaching CDPSession.
        Never calls page.close() or context.close(). The tab remains alive in
        the user's browser.
        """
        for skills in list(self._registered_skills):
            try:
                if hasattr(skills, "close"):
                    await skills.close()
            except Exception as exc:
                LOG.debug("Error closing skills on tab %s detach: %s", self.target_id, exc)
        self._registered_skills.clear()

        for cb in list(self._cleanup_callbacks):
            try:
                res = cb()
                if asyncio.iscoroutine(res):
                    await res
            except Exception as exc:
                LOG.debug("Error executing cleanup callback on tab %s detach: %s", self.target_id, exc)
        self._cleanup_callbacks.clear()

        if self._cdp_session is not None:
            try:
                await self._cdp_session.detach()
            except Exception as exc:
                LOG.debug("Error detaching CDPSession for tab %s: %s", self.target_id, exc)
            self._cdp_session = None
        self._attached = False


def resolve_browser_binary(preference: str | None = None) -> Path | None:
    """Find an installed Chromium browser: standard Windows or macOS folders, PATH, then Playwright's cache."""
    if os.name == "nt":
        candidate_roots: list[Path] = []
        for env_var in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            val = os.environ.get(env_var)
            if val:
                candidate_roots.append(Path(val))

        for fallback in (r"C:\Program Files", r"C:\Program Files (x86)"):
            p = Path(fallback)
            if p not in candidate_roots:
                candidate_roots.append(p)

        if preference and "brave" in preference.lower():
            relative_subpaths = [
                Path("BraveSoftware/Brave-Browser/Application/brave.exe"),
                Path("Microsoft/Edge/Application/msedge.exe"),
            ]
        elif preference and "edge" in preference.lower():
            relative_subpaths = [
                Path("Microsoft/Edge/Application/msedge.exe"),
                Path("BraveSoftware/Brave-Browser/Application/brave.exe"),
            ]
        else:
            relative_subpaths = [
                Path("Microsoft/Edge/Application/msedge.exe"),
                Path("BraveSoftware/Brave-Browser/Application/brave.exe"),
            ]

        relative_subpaths.append(Path("Google/Chrome/Application/chrome.exe"))
        for root in candidate_roots:
            for subpath in relative_subpaths:
                candidate = root / subpath
                if candidate.is_file():
                    return candidate
    else:
        import shutil
        pref = (preference or "").lower()
        if "brave" in pref:
            names = ("brave-browser", "brave", "google-chrome", "chromium", "msedge")
        elif "edge" in pref:
            names = ("msedge", "microsoft-edge", "google-chrome", "chromium", "brave-browser")
        else:
            names = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "msedge", "microsoft-edge", "brave-browser")
        for name in names:
            found = shutil.which(name)
            if found:
                return Path(found)
        mac_apps = [
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
            Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
            Path("/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"),
        ]
        if "brave" in pref:
            mac_apps.sort(key=lambda p: "Brave" not in str(p))
        elif "edge" in pref:
            mac_apps.sort(key=lambda p: "Edge" not in str(p))
        for candidate in mac_apps:
            if sys.platform == "darwin" and candidate.is_file():
                return candidate

    for candidate in _playwright_cache_chromium():
        return candidate
    return None


def _playwright_cache_chromium() -> list[Path]:
    """Chromium binaries installed by `playwright install chromium` in the standard cache."""
    roots: list[Path] = []
    env_root = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if env_root and env_root != "0":
        roots.append(Path(env_root))
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA")
        base = Path(local) if local else Path.home() / "AppData" / "Local"
        roots.append(base / "ms-playwright")
        patterns = ["chrome-win*/chrome.exe"]
    elif sys.platform == "darwin":
        roots.append(Path.home() / "Library" / "Caches" / "ms-playwright")
        patterns = ["chrome-mac*/Chromium.app/Contents/MacOS/Chromium"]
    else:
        roots.append(Path(os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache"))) / "ms-playwright")
        patterns = ["chrome-linux*/chrome"]
    found: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        for build in sorted(root.glob("chromium-*"), reverse=True):
            for pattern in patterns:
                for candidate in sorted(build.glob(pattern)):
                    if candidate.is_file():
                        found.append(candidate)
    return found


class BrowserEngine:
    """Connect to a local browser over CDP and control selected page tabs.

    Uses Playwright async `connect_over_cdp` as the primary engine. Only
    existing tabs may be attached; new tabs/contexts are never created,
    and user tabs/contexts are never closed.
    """

    def __init__(
        self,
        endpoint: str | None = None,
        *,
        timeout: float = 15.0,
        user_data_dir: Path | str | None = None,
        browser_name: str | None = None,
        launch_missing: bool = True,
    ) -> None:
        if endpoint is None:
            raise ValueError("an explicit loopback CDP endpoint is required; there is no default port")
        parts = urlsplit(endpoint)
        if parts.scheme not in {"http", "https"} or parts.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("CDP endpoint must use HTTP(S) on loopback (127.0.0.1, localhost, or ::1)")
        self.endpoint = endpoint.rstrip("/")
        self.timeout = timeout
        # No default profile: the personal browser profile is never used implicitly.
        self.user_data_dir: Path | None = Path(user_data_dir) if user_data_dir is not None else None
        self.browser_name = browser_name
        # When False, connect() only attaches to a running endpoint and never starts a browser.
        self.launch_missing = launch_missing
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._attached_tabs: dict[str, TabSession] = {}

    def _check_cdp_available(self, timeout: float = 0.5) -> dict[str, Any] | None:
        """Query /json/version over loopback with a short timeout.

        Returns parsed version dictionary if CDP is responding and valid, else None.
        """
        request = urllib.request.Request(
            f"{self.endpoint}/json/version",
            headers={"Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                if response.status == 200:
                    data = json.loads(response.read())
                    if isinstance(data, dict) and data.get("webSocketDebuggerUrl"):
                        return data
        except Exception:
            return None
        return None

    def _http_json(self, path: str) -> Any:
        request = urllib.request.Request(f"{self.endpoint}{path}", headers={"Accept": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read())
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise CDPError(f"Could not read CDP endpoint {path}: {exc}") from exc

    async def list_targets(self) -> list[Target]:
        """Discover existing page targets over loopback without modifying browser state."""
        rows = await asyncio.to_thread(self._http_json, "/json/list")
        return [
            Target(
                target_id=row["id"],
                type=row.get("type", ""),
                title=row.get("title", ""),
                url=row.get("url", ""),
                websocket_url=row.get("webSocketDebuggerUrl", ""),
            )
            for row in rows
            if row.get("type") == "page"
        ]

    async def connect(self, *, start_url: str | None = None, browser_name: str | None = None) -> None:
        """Connect Playwright to the remote Chromium browser via CDP.

        If no browser is exposing the configured loopback CDP endpoint, automatically
        bootstraps a dedicated managed browser process with an isolated persistent profile.

        Parameters
        ----------
        start_url: str | None
            On cold launch, passed as the browser's initial URL without opening extra tabs.
            On a warm existing CDP endpoint, ignored (no process is spawned and no tabs
            are created or navigated).
        browser_name: str | None
            Optional browser preference (e.g. 'brave', 'edge').
        """
        if self._browser is not None:
            return
        parts = urlsplit(self.endpoint)
        if parts.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("Refusing connection to non-loopback endpoint")

        # 1. Probe <endpoint>/json/version; if already active, attach without spawning
        version_info = await asyncio.to_thread(self._check_cdp_available, 0.5)
        if not (version_info and version_info.get("webSocketDebuggerUrl")):
            if not self.launch_missing:
                raise EngineError(f"No browser is exposing CDP at {self.endpoint} and launching is disabled")
            if self.user_data_dir is None:
                raise EngineError("Launching a browser needs an explicit user_data_dir; no default profile is used")
            # 2. Resolve browser binary from standard locations
            binary = resolve_browser_binary(browser_name or self.browser_name)
            if binary is None:
                raise EngineError(
                    f"No supported Chromium browser binary (msedge.exe, brave.exe) found in standard locations, "
                    f"and no active CDP endpoint was reachable at {self.endpoint}"
                )

            if parts.port is None:
                raise EngineError("the CDP endpoint must name an explicit port")
            port = parts.port
            self.user_data_dir.mkdir(parents=True, exist_ok=True)
            cmd = [
                str(binary),
                f"--remote-debugging-port={port}",
                f"--user-data-dir={str(self.user_data_dir)}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-background-timer-throttling",
                "--disable-renderer-backgrounding",
                "--disable-features=CalculateNativeWinOcclusion",
            ]
            if start_url:
                cmd.append(start_url)

            creationflags = 0
            startupinfo = None
            if os.name == "nt":
                creationflags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                startupinfo = subprocess.STARTUPINFO()
                startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                startupinfo.wShowWindow = 4  # SW_SHOWNOACTIVATE

            LOG.info("Bootstrapping managed browser process: %s on port %d", binary, port)
            try:
                subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=creationflags,
                    startupinfo=startupinfo,
                    close_fds=True,
                )
            except Exception as exc:
                raise EngineError(f"Failed to launch browser binary {binary} on port {port}: {exc}") from exc

            # 3. Bounded readiness polling (250 ms, max 10 s)
            deadline = asyncio.get_running_loop().time() + 10.0
            version_info = None
            while asyncio.get_running_loop().time() < deadline:
                version_info = await asyncio.to_thread(self._check_cdp_available, 0.25)
                if version_info and version_info.get("webSocketDebuggerUrl"):
                    break
                await asyncio.sleep(0.25)

            if not version_info or not version_info.get("webSocketDebuggerUrl"):
                raise EngineError(
                    f"Managed browser failed to expose valid CDP endpoint at {self.endpoint} within 10.0s "
                    "(webSocketDebuggerUrl missing or endpoint unresponsive)"
                )

        # 4. Connect Playwright over CDP to the validated endpoint
        try:
            self._playwright = await async_playwright().start()
            self._browser = await self._playwright.chromium.connect_over_cdp(
                self.endpoint,
                timeout=self.timeout * 1000,
            )
        except Exception as exc:
            await self.disconnect()
            raise CDPError(f"Failed to connect to browser over CDP at {self.endpoint}: {exc}") from exc

    async def connect_with_profile(
        self,
        port: int,
        profile_dir: str | Path,
        start_url: str | None = None,
        *,
        browser_name: str | None = None,
    ) -> None:
        """Connect to or bootstrap a local browser over CDP.

        Honors the requested loopback port and profile directory, then delegates
        to the existing connect() bootstrap/reattach implementation.

        Parameters
        ----------
        port: int
            The loopback debugging port. Required; there is no default.
        profile_dir: str | Path
            The profile directory. Required; relative paths resolve under Path.home().
        start_url: str | None
            On cold launch, passed as the browser's initial URL without opening extra tabs.
            On a warm existing CDP endpoint, ignored (no process is spawned and no tabs
            are created or navigated).
        browser_name: str | None
            Optional browser preference (e.g. 'brave', 'edge').
        """
        if not (1 <= port <= 65535):
            raise ValueError(f"port must be between 1 and 65535, got {port}")
        parts = urlsplit(self.endpoint)
        host = parts.hostname or "127.0.0.1"
        self.endpoint = f"http://{host}:{port}"

        profile_path = Path(profile_dir)
        if not profile_path.is_absolute():
            profile_path = Path.home() / profile_path
        self.user_data_dir = profile_path
        if browser_name:
            self.browser_name = browser_name

        await self.connect(start_url=start_url, browser_name=browser_name or self.browser_name)

    # Direct alias used by callers that expect the conventional method name.
    connect_over_cdp = connect

    async def get_or_open_target(
        self,
        url_substring: str = "figma.com",
        fallback_url: str = "https://www.figma.com",
        *,
        allow_open_tab: bool = False,
    ) -> TabSession:
        """Attach to a page whose URL contains url_substring.

        Without allow_open_tab (default) this only attaches: no page is opened and no
        existing blank tab is navigated; TargetNotFoundError is raised when nothing matches.
        With allow_open_tab=True, a blank tab is navigated to fallback_url, or a new page is
        opened when there is no blank tab.
        """
        await self.connect()
        assert self._browser is not None
        needle = url_substring.casefold()
        pages = [page for context in self._browser.contexts for page in context.pages]
        selected = next((page for page in pages if needle in page.url.casefold()), None)
        if selected is None:
            if not allow_open_tab:
                raise TargetNotFoundError(
                    f"No existing tab URL contains {url_substring!r}. Pass allow_open_tab=True to open one."
                )
            selected = next((page for page in pages if page.url in {"about:blank", "chrome://newtab/", "edge://newtab/"}), None)
            if selected is None:
                context = self._browser.contexts[0] if self._browser.contexts else await self._browser.new_context()
                selected = await context.new_page()
            await selected.goto(fallback_url, wait_until="domcontentloaded")

        context = selected.context
        cdp = await context.new_cdp_session(selected)
        try:
            info = await cdp.send("Target.getTargetInfo")
            target_id = info.get("targetInfo", {}).get("targetId")
        finally:
            await cdp.detach()
        if not target_id:
            raise CDPError("Could not resolve target ID for selected page")
        return await self.attach_target(str(target_id))


    async def attach_target(self, target: Target | str) -> TabSession:
        """Attach to an explicitly selected existing Chromium tab.

        Never opens a new tab or context. Raises TargetNotFoundError if no
        matching existing tab is found.
        """
        await self.connect()
        assert self._browser is not None

        if isinstance(target, str) and (target.startswith("http://") or target.startswith("https://")):
            raise ValueError(
                f"Attachment by URL string {target!r} is rejected to prevent ambiguous target selection. "
                "Pass a Target from list_targets() or an explicit target_id."
            )

        target_id = target.target_id if isinstance(target, Target) else str(target)
        existing = self._attached_tabs.get(target_id)
        if existing and existing.is_attached:
            return existing

        matched_page: Page | None = None
        resolved_target_id = target_id
        resolved_title = ""
        resolved_url = ""

        for context in self._browser.contexts:
            for page in context.pages:
                temp_cdp: CDPSession | None = None
                p_target_id = ""
                try:
                    temp_cdp = await context.new_cdp_session(page)
                    info = await temp_cdp.send("Target.getTargetInfo")
                    p_target_id = info.get("targetInfo", {}).get("targetId", "")
                except Exception as exc:
                    LOG.debug("Could not retrieve targetInfo for page: %s", exc)
                finally:
                    if temp_cdp is not None:
                        try:
                            await temp_cdp.detach()
                        except Exception:
                            pass

                if p_target_id == target_id:
                    matched_page = page
                    resolved_target_id = p_target_id
                    try:
                        resolved_title = await page.title()
                    except Exception:
                        resolved_title = ""
                    resolved_url = page.url
                    break
            if matched_page is not None:
                break

        if matched_page is None:
            raise TargetNotFoundError(
                f"No existing Chromium tab matches target ID {target_id!r}. "
                "The engine only attaches to explicitly selected existing tabs and never opens new ones."
            )

        tab = TabSession(
            page=matched_page,
            target_id=resolved_target_id,
            title=resolved_title,
            url=resolved_url,
            engine=self,
        )
        self._attached_tabs[resolved_target_id] = tab
        return tab

    async def connect_target(self, target: Target) -> TabSession:
        """Compatibility alias for attach_target."""
        return await self.attach_target(target)

    async def detach_target(self, tab: TabSession) -> None:
        """Detach a specific tab session without closing the page or context."""
        await tab.detach()
        self._attached_tabs.pop(tab.target_id, None)

    async def evaluate(self, tab: TabSession, expression: str, *, arg: Any = None) -> Any:
        """Evaluate JavaScript inside the tab's main frame using Playwright."""
        if not tab.is_attached:
            raise EngineError(f"Tab {tab.target_id} is detached")
        async with tab.lock:
            try:
                return await tab.page.evaluate(expression, arg)
            except Exception as exc:
                raise CDPError(f"Evaluation failed: {exc}") from exc

    async def disconnect(self) -> None:
        """Cleanly detach all sessions and disconnect Playwright.

        Never closes user pages or browser contexts.
        """
        for tab in list(self._attached_tabs.values()):
            await tab.detach()
        self._attached_tabs.clear()

        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception as exc:
                LOG.debug("Error closing browser CDP connection: %s", exc)
            self._browser = None

        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception as exc:
                LOG.debug("Error stopping Playwright: %s", exc)
            self._playwright = None

    async def close(self) -> None:
        """Alias for disconnect."""
        await self.disconnect()

    async def __aenter__(self) -> BrowserEngine:
        await self.connect()
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        await self.disconnect()


async def _main(endpoint: str, start_url: str | None = None, browser: str | None = None) -> None:
    engine = BrowserEngine(endpoint, browser_name=browser)
    await engine.connect_over_cdp(start_url=start_url)
    targets = await engine.list_targets()
    for target in targets:
        print(json.dumps({"id": target.target_id, "title": target.title, "url": target.url}))
    await engine.disconnect()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", required=True, help="Loopback browser debugging endpoint, with an explicit port")
    parser.add_argument("--url", default=None, help="Initial URL to open on cold launch")
    parser.add_argument("--browser", default=None, help="Preferred browser (brave, edge)")
    parser.add_argument("--log-level", default="INFO", choices=("DEBUG", "INFO", "WARNING", "ERROR"))
    args = parser.parse_args()
    logging.basicConfig(level=getattr(logging, args.log_level), format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        asyncio.run(_main(args.endpoint, start_url=args.url, browser=args.browser))
    except (EngineError, ValueError) as exc:
        parser.exit(2, f"Engine error: {exc}\n")


if __name__ == "__main__":
    main()
