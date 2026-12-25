"""Offline tests: the server is a local stand-in, the config a temp folder."""

import http.server
import json
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import claudusag as app


def iso(when):
    return datetime.fromtimestamp(when, timezone.utc).isoformat()


def answer(session=42, week=80, reset=3600):
    now = time.time()
    return {
        "five_hour": {"utilization": session, "resets_at": iso(now + reset)},
        "seven_day": {"utilization": week, "resets_at": iso(now + 3 * 86400)},
        "meter": {"warning": 75, "critical": 90},
    }


class Server(http.server.BaseHTTPRequestHandler):
    code, headers_out, body, hits = 200, {}, {}, 0

    def do_GET(self):
        Server.hits += 1
        self.send_response(Server.code)
        for item in Server.headers_out.items():
            self.send_header(*item)
        self.end_headers()
        self.wfile.write(json.dumps(Server.body).encode())

    def log_message(self, *_):
        pass


class Limits(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        app.CONFIG, app.CACHE, app.SETTINGS = root / "claude", root / "cache", root / "settings"
        self.root = root
        app.CLAUDE_JSON = root / "claude.json"
        (app.CONFIG / "projects" / "p").mkdir(parents=True)
        self.sign_in()
        server = http.server.HTTPServer(("127.0.0.1", 0), Server)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        app.URL = f"http://127.0.0.1:{server.server_port}/"
        Server.code, Server.headers_out, Server.body, Server.hits = 200, {}, answer(), 0

    def sign_in(self, lasts=3600):
        auth = {"accessToken": "t", "accountUuid": "a", "expiresAt": (time.time() + lasts) * 1000}
        (app.CONFIG / ".credentials.json").write_text(json.dumps({"claudeAiOauth": auth}))

    def ask(self, source, manual=False):
        source.refresh(manual)
        while source.fetching:
            time.sleep(0.01)
        source.scan()

    def test_reads_once_then_waits(self):
        source = app.Source()
        for _ in range(5):
            self.ask(source)
            self.ask(source, manual=True)  # too soon after the first one
        self.assertEqual(Server.hits, 1)
        self.assertEqual(source.state["usage"]["five_hour"]["pct"], 42)

    def test_copies_share_one_request(self):
        first, second = app.Source(), app.Source()
        self.ask(first)
        self.ask(second)
        self.ask(app.Source())
        self.assertEqual(Server.hits, 1)
        self.assertEqual(second.state["usage"], first.state["usage"])

    def test_slow_down_is_obeyed_even_after_restart(self):
        Server.code, Server.headers_out = 429, {"Retry-After": "500"}
        self.ask(app.Source())
        again = app.Source()
        self.ask(again)
        self.ask(again, manual=True)
        self.assertEqual(Server.hits, 1)
        self.assertAlmostEqual(again.due - time.time(), 500, delta=5)

    def test_errors_back_off_and_keep_last_reading(self):
        source = app.Source()
        self.ask(source)
        Server.code, waits = 500, []
        for _ in range(7):
            source.due = 0
            self.ask(source)
            waits.append(round(source.state["retry_at"] - time.time()))
        for got, want in zip(waits, [60, 120, 240, 480, 960, 1800, 1800]):
            self.assertAlmostEqual(got, want, delta=2)
        self.assertEqual(source.state["usage"]["five_hour"]["pct"], 42)

    def test_expired_sign_in_never_reaches_server(self):
        self.sign_in(lasts=-10)
        source = app.Source()
        self.ask(source, manual=True)
        self.assertEqual(Server.hits, 0)
        self.assertIn("expired", app.status(source, time.time())[0])
        self.sign_in(lasts=7200)
        source.scan()
        self.ask(source)
        self.assertEqual(Server.hits, 1)

    def test_bad_answer_is_an_error(self):
        for body in ({}, [], {"five_hour": None}):
            Server.body = body
            source = app.Source()
            source.due = 0
            self.ask(source)
            self.assertIn("Unexpected", source.state["error"])

    def test_claude_code_reading_is_used(self):
        saved = {"accountUuid": "a", "fetchedAtMs": time.time() * 1000, "utilization": answer(9)}
        app.CLAUDE_JSON.write_text(json.dumps({"cachedUsageUtilization": saved}))
        source = app.Source()
        self.ask(source)
        self.assertEqual(Server.hits, 0)
        self.assertEqual(source.state["usage"]["five_hour"]["pct"], 9)

    def test_other_account_reading_is_ignored(self):
        saved = {"accountUuid": "b", "fetchedAtMs": time.time() * 1000, "utilization": answer(9)}
        app.CLAUDE_JSON.write_text(json.dumps({"cachedUsageUtilization": saved}))
        self.assertNotIn("usage", app.Source().state)

    def test_schedule(self):
        def state(reset, **more):
            return {"fetched_at": 1000, "usage": {"five_hour": {"resets_at": reset}}, **more}

        self.assertEqual(app.next_check({}, 0), app.IDLE_EVERY)
        self.assertEqual(app.next_check(state(9999), 0), 1000 + app.IDLE_EVERY)
        self.assertEqual(app.next_check(state(9999), 1001), 1000 + app.ACTIVE_EVERY)
        self.assertEqual(app.next_check(state(1050), 0), 1050 + app.AFTER_RESET)
        self.assertEqual(app.next_check(state(1050, retry_at=5000), 1001), 5000)

    def test_drawing(self):
        source = app.Source()
        self.ask(source)
        now = time.time()
        self.assertEqual(app.reading(source, "five_hour", now)[3], "fill")
        self.assertEqual(app.reading(source, "seven_day", now)[3], "warning")
        self.assertEqual(app.reading(source, "five_hour", now + 4000)[0], 0)
        for style in (
            app.Style(app.DARK, True),
            app.Style(app.LIGHT, True, paper=True),
            app.Style(app.LIGHT, False, paper=True),
        ):
            for pct in (0, 0.1, 50, 99.9, 100, 140):
                self.assertEqual(app.width_of(style.bar(pct, 20, "fill")), 20)

    def test_screen_is_filled_exactly_at_any_size(self):
        source = app.Source()
        now = time.time()
        for problem in (None, "Something went wrong that takes a very long line to explain " * 3):
            for style in (app.Style(app.DARK, True), app.Style(app.LIGHT, False, paper=True)):
                for cols in [*range(1, 100), 250]:
                    for rows in [*range(1, 30), 80]:
                        for compact in (False, True):
                            source.problem = problem
                            lines = app.screen_lines(source, style, cols, rows, now, compact)
                            self.assertEqual(len(lines), rows)
                            self.assertEqual({app.width_of(line) for line in lines}, {cols})
            self.ask(source)

    def test_light_paper_has_no_holes(self):
        source = app.Source()
        self.ask(source)
        style = app.Style(app.LIGHT, True, paper=True)
        for rows in (3, 8, 24):
            for line in app.screen_lines(source, style, 90, rows, time.time()):
                self.assertTrue(line.startswith(style.fg + style.bg))
                for reset in ("\x1b[0m", "\x1b[39", "\x1b[49"):
                    self.assertNotIn(reset, line)

    def test_macos_keychain(self):
        tool = self.root / "security"
        auth = {"accessToken": "k", "accountUuid": "m", "expiresAt": (time.time() + 99) * 1000}
        tool.write_text(
            "#!/bin/sh\n"
            '[ "$*" = "find-generic-password -s Claude Code-credentials -w" ] || exit 44\n'
            f"echo '{json.dumps({'claudeAiOauth': auth})}'\n"
        )
        tool.chmod(0o755)
        with mock.patch.object(app, "SECURITY", str(tool)), mock.patch.object(
            sys, "platform", "darwin"
        ), mock.patch.dict("os.environ"):
            app.os.environ.pop("CLAUDE_CONFIG_DIR", None)
            source = app.Source()
            self.assertEqual(source.auth["accountUuid"], "m")
            self.ask(source)
            self.assertEqual(Server.hits, 1)
            tool.write_text("#!/bin/sh\nexit 44\n")  # no such entry: use the file
            self.assertEqual(app.Source().auth["accountUuid"], "a")

    def test_installed_theme(self):
        self.assertEqual(app.default_theme(), "auto")
        app.SETTINGS.mkdir()
        for saved, want in (("light", "light"), ("dark", "dark"), ("pink", "auto")):
            (app.SETTINGS / "config.json").write_text(json.dumps({"theme": saved}))
            self.assertEqual(app.default_theme(), want)

    def test_theme_choice(self):
        self.assertTrue(app.wants_light("light", False))
        self.assertFalse(app.wants_light("dark", True))
        for theme, terminal, want in (
            ("auto", True, True),
            ("auto", None, False),
            ("light-daltonized", False, True),
            ("dark", True, False),
        ):
            (app.CONFIG / "settings.json").write_text(json.dumps({"theme": theme}))
            self.assertEqual(app.wants_light("auto", terminal), want)


if __name__ == "__main__":
    unittest.main()
