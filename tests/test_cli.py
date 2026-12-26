"""CLI exit codes and usage checks, and the attach-only rule of the engine."""

from __future__ import annotations

import io
import json
import socket
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from core.cli import main
from core.engine import BrowserEngine, EngineError, TargetNotFoundError
from core.store import RunStore, SchemaTooNewError
from tests.helpers import Scratch, open_test_page, page_url, require_browser, start_site


def run_cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main(list(argv))
    return code, out.getvalue(), err.getvalue()


def free_closed_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class TestCliUsage(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = Scratch()
        self.db = str(self.scratch.root / "runs.db")

    def tearDown(self) -> None:
        self.scratch.close()

    def test_reserved_port_is_refused(self) -> None:
        code, _, err = run_cli("--db", self.db, "tabs", "--endpoint", "http://127.0.0.1:9222")
        self.assertEqual(code, 2)
        self.assertIn("reserved", err)

    def test_non_loopback_endpoint_is_refused(self) -> None:
        code, _, _ = run_cli("--db", self.db, "tabs", "--endpoint", "http://10.0.0.1:9000")
        self.assertEqual(code, 2)

    def test_run_needs_goal_planner_and_script_for_scripted(self) -> None:
        base = ["--db", self.db, "run", "--endpoint", "http://127.0.0.1:9333", "--target", "x"]
        self.assertEqual(run_cli(*base, "--planner", "scripted", "--script", "x.json")[0], 2)
        self.assertEqual(run_cli(*base, "--goal", "g")[0], 2)
        self.assertEqual(run_cli(*base, "--goal", "g", "--planner", "scripted")[0], 2)

    def test_allow_open_tab_needs_an_open_url(self) -> None:
        code, _, err = run_cli(
            "--db", self.db, "run", "--endpoint", "http://127.0.0.1:9333", "--url-contains", "x",
            "--allow-open-tab", "--goal", "g", "--planner", "scripted", "--script", "s.json",
        )
        self.assertEqual(code, 2)
        self.assertIn("--open-url", err)

    def test_check_takes_a_selector_and_a_text(self) -> None:
        argv = [
            "--db", self.db, "run", "--endpoint", "http://127.0.0.1:9333", "--target", "x",
            "--goal", "g", "--planner", "scripted", "--script", "s.json", "--check", "h1",
        ]
        with self.assertRaises(SystemExit) as caught:
            run_cli(*argv)
        self.assertEqual(caught.exception.code, 2)

    def test_runs_show_recover_on_empty_store(self) -> None:
        code, out, _ = run_cli("--db", self.db, "runs", "--json")
        self.assertEqual((code, json.loads(out)), (0, []))
        code, out, _ = run_cli("--db", self.db, "recover")
        self.assertEqual((code, out.strip()), (0, "nothing to recover"))
        code, _, err = run_cli("--db", self.db, "show", "missing-run")
        self.assertEqual(code, 1)
        self.assertIn("no run", err)

    def test_newer_database_is_refused_with_exit_1(self) -> None:
        import sqlite3

        raw = Path(self.db)
        conn = sqlite3.connect(raw)
        conn.execute("PRAGMA user_version = 7")
        conn.commit()
        conn.close()
        code, _, err = run_cli("--db", self.db, "runs")
        self.assertEqual(code, 1)
        self.assertIn("newer", err)
        with self.assertRaises(SchemaTooNewError):
            RunStore(raw)


class TestEngineAttachOnly(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.browser = require_browser()
        cls.site = start_site() if cls.browser else None

    @classmethod
    def tearDownClass(cls) -> None:
        if cls.site is not None:
            cls.site.stop()
        if cls.browser is not None:
            cls.browser.stop()

    async def test_no_browser_and_no_launch_is_an_error(self) -> None:
        endpoint = f"http://127.0.0.1:{free_closed_port()}"
        engine = BrowserEngine(endpoint, launch_missing=False)
        with self.assertRaises(EngineError):
            await engine.connect()

    async def test_launch_without_explicit_profile_is_refused(self) -> None:
        endpoint = f"http://127.0.0.1:{free_closed_port()}"
        engine = BrowserEngine(endpoint)
        with self.assertRaises(EngineError) as caught:
            await engine.connect()
        self.assertIn("user_data_dir", str(caught.exception))

    async def test_existing_blank_tab_is_not_navigated_without_flag(self) -> None:
        blank_id = open_test_page(self.browser.endpoint, "about:blank")
        engine = BrowserEngine(self.browser.endpoint, launch_missing=False)
        try:
            with self.assertRaises(TargetNotFoundError):
                await engine.get_or_open_target("no-such-page.invalid", "https://example.com/")
            rows = await engine.list_targets()
            blank = next(r for r in rows if r.target_id == blank_id)
            self.assertEqual(blank.url, "about:blank")
        finally:
            await engine.disconnect()

    async def test_existing_blank_tab_is_navigated_only_with_flag(self) -> None:
        open_test_page(self.browser.endpoint, "about:blank")
        target = page_url(self.site, "/long.html")
        engine = BrowserEngine(self.browser.endpoint, launch_missing=False)
        try:
            tab = await engine.get_or_open_target(
                "no-such-page.invalid", target, allow_open_tab=True
            )
            self.assertIn("/long.html", tab.page.url)
        finally:
            await engine.disconnect()


if __name__ == "__main__":
    unittest.main()
