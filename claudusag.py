#!/usr/bin/env python3
"""claudusag - a small live indicator of your Claude Code usage limits.

Shows the 5-hour session and the weekly limit as percentage bars, in a
full-screen view that adapts to the terminal. Standard library only.
"""

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import select
import shutil
import signal
import ssl
import subprocess
import sys
import termios
import threading
import time
import tty
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

URL = "https://api.anthropic.com/api/oauth/usage"

# --- How often the server is asked (seconds) --------------------------------
# The server accepts one request every 120 s (measured in December 2026, it isn't
# documented) and doesn't say how long to wait when it refuses. 10 s are margin.
SERVER_PACE = 130
ACTIVE_EVERY = SERVER_PACE  # Claude Code has written to a transcript since the last check
IDLE_EVERY = 900  # nothing happened here (usage elsewhere can still move it)
MANUAL_GAP = 5  # r pressed sooner than this waits for it
AFTER_RESET = 5  # a window rolled over: check shortly after
BACKOFF_FIRST, BACKOFF_MAX = 60, 1800  # after errors, doubling
LOCAL_SCAN = 5  # looking at local files only, never the network
KEYCHAIN_EVERY = 60  # macOS keeps the sign-in in the Keychain, also local

CONFIG = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
CLAUDE_JSON = (
    CONFIG / ".claude.json" if os.environ.get("CLAUDE_CONFIG_DIR") else Path.home() / ".claude.json"
)
CACHE = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "claudusag"
SETTINGS = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "claudusag"
SECURITY = "/usr/bin/security"  # the macOS Keychain tool

WINDOWS = (("five_hour", "Current session", "5h"), ("seven_day", "Current week", "week"))


# --- Data --------------------------------------------------------------------


def read_json(path):
    try:
        data = json.loads(Path(path).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def mtime(path):
    try:
        return os.stat(path).st_mtime
    except OSError:
        return 0.0


def epoch(iso):
    try:
        return datetime.fromisoformat(iso).timestamp()
    except (TypeError, ValueError):
        return None


def keychain_auth():
    """Claude Code's sign-in from the macOS Keychain, {} if it isn't there."""
    name = "Claude Code-credentials"
    custom = os.environ.get("CLAUDE_CONFIG_DIR")
    if custom:
        name += "-" + hashlib.sha256(custom.encode()).hexdigest()[:8]
    try:
        found = subprocess.run(
            [SECURITY, "find-generic-password", "-s", name, "-w"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=10,
        )
        return json.loads(found.stdout).get("claudeAiOauth") or {}
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        return {}


def last_activity():
    """When any Claude Code transcript was last written to."""
    newest = 0.0
    for root, _, files in os.walk(CONFIG / "projects"):
        for name in files:
            if name.endswith(".jsonl"):
                newest = max(newest, mtime(os.path.join(root, name)))
    return newest


def parse(raw):
    """Keep only what is displayed from the endpoint's answer."""
    out = {}
    for key, _, _ in WINDOWS:
        window = raw.get(key)
        if not isinstance(window, dict) or window.get("utilization") is None:
            continue
        pct = window["utilization"]
        precise = window.get("utilization_precise")
        out[key] = {
            "pct": pct,
            "precise": pct if precise is None else precise,
            "resets_at": epoch(window.get("resets_at")),
        }
    if not out:
        raise ValueError("no usage limits in the answer")
    meter = raw.get("meter") or {}
    out["warning"] = meter.get("warning") or 75
    out["critical"] = meter.get("critical") or 90
    return out


def next_check(state, activity):
    """When the server may next be asked, as an epoch time."""
    fetched = state.get("fetched_at", 0)
    due = fetched + (ACTIVE_EVERY if activity > fetched else IDLE_EVERY)
    for key, _, _ in WINDOWS:
        reset = (state.get("usage") or {}).get(key, {}).get("resets_at")
        if reset and reset > fetched:
            due = min(due, reset + AFTER_RESET)
    return max(due, state.get("retry_at", 0))


class Problem(Exception):
    def __init__(self, message, retry_after=0, slow_down=False):
        super().__init__(message)
        self.retry_after = retry_after
        self.slow_down = slow_down


def certificates():
    context = ssl.create_default_context()
    # Some Python builds for macOS come without any; the system has them here.
    if sys.platform == "darwin" and os.path.exists("/etc/ssl/cert.pem"):
        context.load_verify_locations("/etc/ssl/cert.pem")
    return context


def fetch(token):
    request = urllib.request.Request(
        URL,
        headers={
            "Authorization": f"Bearer {token}",
            "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": "usage-monitor/1.0",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=15, context=certificates()) as response:
            return parse(json.load(response))
    except urllib.error.HTTPError as error:
        error.close()
        if error.code in (401, 403):
            raise Problem("Sign-in was refused, open Claude Code to renew it")
        if error.code == 429:
            wait = error.headers.get("Retry-After") or ""
            raise Problem("Server asked to slow down", int(wait) if wait.isdigit() else 0, True)
        raise Problem(f"Server error {error.code}")
    except (OSError, urllib.error.URLError):
        raise Problem("Can't reach the server")
    except (ValueError, AttributeError, TypeError):
        raise Problem("Unexpected answer from the server")


class Source:
    """Usage state, shared through a cache file by every running copy."""

    def __init__(self, notify=lambda: None):
        self.notify = notify
        self.file = CACHE / "usage.json"
        self.state = {}
        self.due = 0.0
        self.fetching = False
        self.problem = None
        self.seen = {}
        self.auth = {}
        self.keychain_at = -math.inf
        self.wanted = False  # r was pressed and its answer isn't here yet
        self.pressed_at = -math.inf
        self.hold = 0.0  # another copy is asking: look again after this
        self.scan()

    def changed(self, path):
        stamp = mtime(path)
        if self.seen.get(path) == stamp:
            return False
        self.seen[path] = stamp
        return True

    def read_auth(self):
        file, old = CONFIG / ".credentials.json", self.auth
        if sys.platform == "darwin":
            if time.monotonic() - self.keychain_at < KEYCHAIN_EVERY:
                return
            self.keychain_at = time.monotonic()
            self.auth = keychain_auth() or read_json(file).get("claudeAiOauth") or {}
        elif self.changed(file):
            self.auth = read_json(file).get("claudeAiOauth") or {}
        if self.auth.get("accountUuid") != old.get("accountUuid"):
            # Readings on disk that were not for the old account may be for this one.
            self.state = {}
            self.seen.pop(self.file, None)
            self.seen.pop(CLAUDE_JSON, None)
        elif self.auth.get("accessToken") != old.get("accessToken"):
            # A renewed sign-in: errors of the old one no longer matter.
            self.state = {k: v for k, v in self.state.items() if k not in ("error", "fails", "retry_at")}

    def scan(self):
        """Pick up news from local files. Never touches the network."""
        self.read_auth()
        account = self.auth.get("accountUuid")
        if self.changed(self.file):
            state = read_json(self.file)
            if state.get("account") == account:
                self.state = state
        # Claude Code sometimes saves its own reading: a free update.
        if self.changed(CLAUDE_JSON):
            saved = read_json(CLAUDE_JSON).get("cachedUsageUtilization") or {}
            stamp = (saved.get("fetchedAtMs") or 0) / 1000
            if saved.get("accountUuid") == account and stamp > self.state.get("fetched_at", 0):
                try:
                    usage = parse(saved.get("utilization") or {})
                    self.state = {**self.state, "usage": usage, "fetched_at": stamp}
                except (ValueError, AttributeError, TypeError):
                    pass
        self.due = next_check(self.state, last_activity())

        # The token is only read. Renewing it is left to Claude Code, because
        # doing it here could sign Claude Code out.
        if not self.auth.get("accessToken"):
            self.problem = "Not signed in, open Claude Code and run /login"
        elif (self.auth.get("expiresAt") or math.inf) / 1000 < time.time():
            self.problem = "Sign-in expired, open Claude Code to renew it"
        else:
            self.problem = None

    def press(self):
        """The r key: read everything again, and ask as soon as that is allowed."""
        self.wanted = True
        self.pressed_at = time.monotonic()
        self.seen.pop(CONFIG / ".credentials.json", None)
        self.keychain_at = -math.inf
        self.scan()
        if self.problem:
            self.wanted = False  # signing in again starts a check by itself

    def allowed_at(self):
        """When the server may be asked. r skips the waiting, except the server's own."""
        state = self.state
        if self.wanted:
            return max(state.get("tried_at", 0) + MANUAL_GAP, state.get("slow_until", 0))
        return max(next_check(state, last_activity()), state.get("slow_until", 0))

    def refresh(self):
        """Ask the server in the background, if that is allowed now."""
        now = time.time()
        if self.fetching or self.problem or now < self.hold:
            return
        if now < (self.allowed_at() if self.wanted else self.due):
            return
        self.fetching = True
        threading.Thread(target=self.work, daemon=True).start()

    def work(self):
        try:
            CACHE.mkdir(parents=True, exist_ok=True)
            with open(CACHE / "lock", "w") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    self.hold = time.time() + 1
                    return
                # Another copy may have asked in the meantime: take its answer.
                shared = read_json(self.file)
                if shared.get("account") == self.auth.get("accountUuid") and (
                    max(shared.get("fetched_at", 0), shared.get("tried_at", 0))
                    > max(self.state.get("fetched_at", 0), self.state.get("tried_at", 0))
                ):
                    self.state = shared
                if time.time() >= self.allowed_at():
                    self.ask()
                    self.wanted = False
        except OSError as error:
            self.wanted = False
            self.state = {
                **self.state,
                "error": f"Can't write the cache ({error.strerror})",
                "tried_at": time.time(),
                "retry_at": time.time() + BACKOFF_MAX,
            }
        finally:
            self.fetching = False
            self.notify()

    def ask(self):
        now = time.time()
        state = {**self.state, "account": self.auth.get("accountUuid"), "tried_at": now}
        try:
            state["usage"] = fetch(self.auth["accessToken"])
            state["fetched_at"] = time.time()
            for key in ("error", "fails", "retry_at", "slow_until"):
                state.pop(key, None)
        except Problem as problem:
            fails = state.get("fails", 0)
            first = SERVER_PACE if problem.slow_down else BACKOFF_FIRST
            wait = min(first * 2 ** min(fails, 10), BACKOFF_MAX)
            retry_at = time.time() + max(wait, problem.retry_after)
            state.update(error=str(problem), fails=fails + 1, retry_at=retry_at)
            if problem.slow_down:
                state["slow_until"] = retry_at  # even r has to respect this one
        self.state = state
        temp = self.file.with_suffix(".tmp")
        temp.write_text(json.dumps(state))
        temp.replace(self.file)


# --- Look --------------------------------------------------------------------

# RGB values shipped in Claude Code 2.1.358. The binary doesn't say which role
# each one plays, so some of the pairings below are matched by eye.
DARK = {
    "text": (255, 255, 255),
    "paper": (38, 38, 38),
    "claude": (215, 119, 87),
    "fill": (177, 185, 249),
    "empty": (80, 83, 112),
    "dim": (166, 166, 166),
    "warning": (255, 193, 7),
    "error": (255, 107, 128),
}
LIGHT = {
    "text": (38, 38, 38),
    "paper": (245, 245, 245),
    "claude": (215, 119, 87),
    "fill": (87, 105, 247),
    "empty": (213, 218, 253),
    "dim": (95, 95, 95),
    "warning": (128, 76, 0),
    "error": (171, 0, 63),
}
SPINNER = "·✢✳✶✻✽✻✶✳✢"
EIGHTHS = " ▏▎▍▌▋▊▉"
ANSI = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]")


def width_of(text):
    return len(ANSI.sub("", text))


class Style:
    """Colours. With `paper` the background is painted, else the terminal's shows."""

    def __init__(self, palette, truecolor, clock24=False, paper=False):
        self.palette = palette
        self.truecolor = truecolor
        self.clock24 = clock24
        self.fg = self.code("text") if paper else "\x1b[39m"
        self.bg = self.code("paper", 48) if paper else "\x1b[49m"

    def code(self, name, layer=38):
        r, g, b = self.palette[name]
        if self.truecolor:
            return f"\x1b[{layer};2;{r};{g};{b}m"
        if max(r, g, b) - min(r, g, b) < 10:
            index = 232 + max(0, min(23, round((r - 8) / 10)))
        else:
            r, g, b = (0 if c < 48 else 1 if c < 115 else (c - 35) // 40 for c in (r, g, b))
            index = 16 + 36 * r + 6 * g + b
        return f"\x1b[{layer};5;{index}m"

    def paint(self, name, text):
        return f"{self.code(name)}{text}{self.fg}"

    def bar(self, pct, width, color):
        eighths = round(max(0, min(100, pct)) / 100 * width * 8)
        if pct > 0:
            eighths = max(1, eighths)
        full, part = divmod(eighths, 8)
        cells = "█" * full + (EIGHTHS[part] if part else "")
        return f"{self.code(color)}{self.code('empty', 48)}{cells:<{width}}{self.fg}{self.bg}"

    def clock(self, when, now):
        t, today = datetime.fromtimestamp(when), datetime.fromtimestamp(now)
        if self.clock24:
            text = f"{t:%H:%M}"
        else:
            text = f"{t.hour % 12 or 12}" + (f":{t:%M}" if t.minute else "")
            text += "am" if t.hour < 12 else "pm"
        return text if t.date() == today.date() else f"{t:%b} {t.day} at {text}"


def duration(seconds):
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h {s % 3600 // 60}m"
    return f"{s // 86400}d {s % 86400 // 3600}h"


def reading(source, key, now):
    """(shown percent, exact percent, reset time, colour) or None if unknown."""
    usage = source.state.get("usage") or {}
    window = usage.get(key)
    if not window:
        return None
    reset = window["resets_at"]
    if reset and reset <= now:
        return 0, 0, None, "fill"  # that window is over
    pct = window["pct"]
    color = "error" if pct >= usage["critical"] else "warning" if pct >= usage["warning"] else "fill"
    return round(pct), window["precise"], reset, color


def status(source, now):
    """(text, is it a problem)"""
    state = source.state
    if source.problem:
        # Show that r did look again, even when nothing has changed.
        again = time.monotonic() - source.pressed_at < 2
        return ("Checked again · " if again else "") + source.problem, True
    if source.fetching:
        return "Checking…", False
    if source.wanted and not state.get("error"):
        return f"Refreshing in {math.ceil(max(0, source.allowed_at() - now))}s", False
    if state.get("error"):
        return f"{state['error']} · retry in {duration(source.due - now)}", True
    if not state.get("usage"):
        return "Waiting for the first reading", False
    age = duration(now - state["fetched_at"])
    return f"Updated {age} ago · next in {duration(source.due - now)}", False


# --- Layout: every function returns lines of one exact width ------------------


def fit(line, width):
    return line + " " * max(0, width - width_of(line))


def block(source, style, window, width, now, height=1):
    """One limit: its name, a bar `height` rows thick, and when it resets."""
    key, label, _ = window
    data = reading(source, key, now)
    pct, precise, reset, color = data or (None, 0, None, "fill")
    used, note = f"{pct}% used", "Starts with your next message"
    if data is None:
        used, note = "", "No data yet"
    elif reset:
        note = f"Resets in {duration(reset - now)} · {style.clock(reset, now)}"
    bar = style.bar(precise, width - 11, color)
    lines = [f"\x1b[1m{label}\x1b[22m"] + [bar] * height + [style.paint("dim", note[:width])]
    if used:
        used = used if color == "fill" else style.paint(color, used)
        gap = " " * (11 - width_of(used))
        lines[1 + (height - 1) // 2] += gap + used
    return [fit(line, width) for line in lines]


def panel(source, style, cols, rows, now, glyph="✻"):
    """The bordered view, filling cols x rows. None if it doesn't fit."""
    inner, area = cols - 6, rows - 3  # borders, and the status line
    if inner >= 42 and area >= 7:
        # Thicker bars once there is room to keep some air around them.
        height = max(h for h in (1, 2, 3, 4) if h == 1 or area - 2 * (2 + h) >= 3 * h)
        spare = area - 2 * (2 + height)
        middle = max(1, min(spare // 3, height + 1))
        first, second = (block(source, style, w, inner, now, height) for w in WINDOWS)
        body = first + [""] * middle + second
    elif inner >= 76 and area >= 3:
        half = (inner - 4) // 2
        pair = (block(source, style, w, half, now) for w in WINDOWS)
        body = ["    ".join(both) for both in zip(*pair)]
    else:
        return None
    top = (area - len(body)) // 2
    body = [""] * top + body + [""] * (area - len(body) - top)
    text, bad = status(source, now)
    body.append(style.paint("error" if bad else "dim", text[:inner]))

    title = f"{style.paint('claude', glyph)} \x1b[1mClaude usage\x1b[22m"
    plan = str(source.auth.get("subscriptionType") or "").capitalize()
    if plan:
        title += style.paint("dim", f" · {plan}")
    rule = "─" * (cols - 6 - width_of(title))
    edge = style.paint("claude", "│")
    return [
        f"{style.paint('claude', '╭──')} {title} {style.paint('claude', rule + '╮')}",
        *(f"{edge}  {fit(line, inner)}  {edge}" for line in body),
        style.paint("claude", f"╰{'─' * (cols - 2)}╯"),
    ]


def compact_lines(source, style, cols, now, glyph="✻"):
    """One line per limit. The bar goes last when it gets too narrow for it."""
    lines = []
    bad = status(source, now)[1]
    marks = (style.paint("claude", glyph), style.paint("error", "!") if bad else " ")
    notes = cols >= 34
    for mark, (key, _, label) in zip(marks, WINDOWS):
        pct, precise, reset, color = reading(source, key, now) or (None, 0, None, "fill")
        shown = " --%" if pct is None else f"{pct:>3}%"
        shown = shown if color == "fill" else style.paint(color, shown)
        size = cols - 13 - (9 if notes else 0)
        line = f"{mark} {label:<4} "
        if size >= 3:
            line += style.bar(precise, size, color) + " "
        line += shown
        if notes and reset:
            line += style.paint("dim", f"  {duration(reset - now):<7}")
        lines.append(fit(line, cols))
    return lines


def screen_lines(source, style, cols, rows, now, compact=False, glyph="✻"):
    """The whole screen: exactly `rows` lines of `cols` columns."""
    keys = "  r refresh · c compact · t light/dark · q quit"
    body = None if compact else panel(source, style, cols, rows - 1, now, glyph)
    if body:
        lines = body + [style.paint("dim", keys[: cols - 1])]
    else:
        lines = compact_lines(source, style, cols, now, glyph)
        if rows >= 3:
            text, bad = status(source, now)
            lines.append(style.paint("error" if bad else "dim", f"  {text}"[: cols - 1]))
        lines = [""] * ((rows - len(lines)) // 2) + lines
        lines += [""] * (rows - len(lines))
    if cols < 11:
        lines = [""] * rows  # no room for even the percentages
    return [f"{style.fg}{style.bg}{fit(line, cols)}" for line in lines[:rows]]


# --- Terminal ----------------------------------------------------------------


def light_background(fd):
    """Ask the terminal for its background colour. None if it doesn't say."""
    # The second question is answered by every terminal, so it marks the end.
    os.write(sys.stdout.fileno(), b"\x1b]11;?\x1b\\\x1b[c")
    reply, deadline = b"", time.monotonic() + 0.5
    while not re.search(rb"\x1b\[\?[0-9;]*c", reply):
        left = deadline - time.monotonic()
        if left <= 0 or not select.select([fd], [], [], left)[0]:
            break
        reply += os.read(fd, 256)
    found = re.search(rb"rgba?:([0-9a-f]+)/([0-9a-f]+)/([0-9a-f]+)", reply, re.I)
    if not found:
        return None
    r, g, b = (int(part, 16) / (16 ** len(part) - 1) for part in found.groups())
    return 0.2126 * r + 0.7152 * g + 0.0722 * b > 0.5


def wants_light(theme, terminal_light=None):
    """Turn a theme name into light or not, following Claude Code for "auto"."""
    if theme == "auto":
        settings = read_json(CONFIG / "settings.json")
        theme = settings.get("theme") or read_json(CLAUDE_JSON).get("theme") or "dark"
    return bool(terminal_light) if theme == "auto" else str(theme).startswith("light")


def default_theme():
    """The theme picked when installing. Without one, follow Claude Code."""
    theme = read_json(SETTINGS / "config.json").get("theme")
    return theme if theme in ("light", "dark") else "auto"


def make_style(light, paper=False):
    return Style(
        LIGHT if light else DARK,
        os.environ.get("COLORTERM") in ("truecolor", "24bit"),
        str(read_json(CONFIG / "settings.json").get("timeFormat", "")).startswith("24"),
        paper,
    )


class Screen:
    """The alternate screen. Only lines that changed are sent."""

    def __init__(self):
        self.size, self.lines = None, []
        # Alternate screen, no cursor, no wrapping at the right edge.
        sys.stdout.write("\x1b[?1049h\x1b[?25l\x1b[?7l")
        sys.stdout.flush()

    def show(self, lines, size):
        out = ""
        if size != self.size:
            out, self.lines = "\x1b[0m\x1b[2J", [None] * len(lines)
        for row, (old, new) in enumerate(zip(self.lines, lines), 1):
            if old != new:
                out += f"\x1b[{row};1H{new}"
        self.size, self.lines = size, lines
        if out:
            sys.stdout.write(f"\x1b[?2026h{out}\x1b[?2026l")
            sys.stdout.flush()

    def close(self):
        try:
            sys.stdout.write("\x1b[0m\x1b[?7h\x1b[?25h\x1b[?1049l")
            sys.stdout.flush()
        except OSError:
            pass  # the terminal is gone


def run(compact, theme):
    fd = sys.stdin.fileno()
    before = termios.tcgetattr(fd)
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_r, False)
    os.set_blocking(wake_w, False)

    def notify():
        try:
            os.write(wake_w, b"!")
        except BlockingIOError:
            pass

    def leave(*_):
        raise SystemExit

    signal.set_wakeup_fd(wake_w, warn_on_full_buffer=False)
    signal.signal(signal.SIGWINCH, lambda *_: None)
    signal.signal(signal.SIGTSTP, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, leave)
    signal.signal(signal.SIGHUP, leave)
    screen = None
    try:
        tty.setcbreak(fd)
        screen = Screen()
        terminal_light = light_background(fd)
        light = wants_light(theme, terminal_light)

        def restyle():
            # Light always has its own paper. Dark keeps the terminal's, unless
            # that is a light one.
            return make_style(light, paper=light or bool(terminal_light))

        style = restyle()
        source = Source(notify)
        scanned, frame = time.monotonic(), 0
        while True:
            if time.monotonic() - scanned >= LOCAL_SCAN:
                source.scan()
                scanned = time.monotonic()
            source.refresh()
            busy = source.fetching
            frame = frame + 1 if busy else 0
            glyph = SPINNER[frame % len(SPINNER)] if busy else "✻"
            size = os.get_terminal_size(sys.stdout.fileno())
            cols, rows = size.columns or 80, size.lines or 24
            lines = screen_lines(source, style, cols, rows, time.time(), compact, glyph)
            screen.show(lines, size)

            ready = select.select([fd, wake_r], [], [], 0.12 if busy else 1)[0]
            if wake_r in ready:
                os.read(wake_r, 1024)
                scanned = -math.inf  # re-read the cache and work out the next check
            if fd in ready:
                keys = os.read(fd, 256)
                if not keys:
                    return
                if keys.startswith(b"\x1b"):
                    continue  # arrows and the like
                for key in keys.decode("latin-1").lower():
                    if key in "q\x04":
                        return
                    if key == "r":
                        source.press()
                    elif key == "c":
                        compact = not compact
                    elif key == "t":
                        light = not light
                        style = restyle()
    except KeyboardInterrupt:
        pass
    finally:
        signal.set_wakeup_fd(-1)
        if screen:
            screen.close()
        try:
            termios.tcsetattr(fd, termios.TCSADRAIN, before)
        except termios.error:
            pass


def once(compact, theme):
    """Print a single reading and exit."""
    source = Source()
    if not source.problem and time.time() >= source.due:
        source.work()
        source.scan()
    style, now = make_style(wants_light(theme)), time.time()
    cols = min(shutil.get_terminal_size().columns, 62)
    lines = None if compact else panel(source, style, cols, 12, now)
    text = "\n".join(lines or compact_lines(source, style, cols, now))
    print(text if sys.stdout.isatty() else ANSI.sub("", text))
    return 0 if source.state.get("usage") else 1


def main():
    parser = argparse.ArgumentParser(
        prog="claudusag", description="Live indicator of your Claude Code usage limits."
    )
    parser.add_argument("-c", "--compact", action="store_true", help="one line per limit")
    parser.add_argument(
        "-t", "--theme", choices=("auto", "light", "dark"),
        help="instead of the installed default; auto follows Claude Code",
    )
    parser.add_argument("-1", "--once", action="store_true", help="print once and exit")
    args = parser.parse_args()
    theme = args.theme or default_theme()
    if args.once or not (sys.stdin.isatty() and sys.stdout.isatty()):
        return once(args.compact, theme)
    return run(args.compact, theme)


if __name__ == "__main__":
    sys.exit(main())
