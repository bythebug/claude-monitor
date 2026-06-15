import fcntl
import glob
import json
import os
import pty
import re
import select
import struct
import subprocess
import termios
import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import rumps

DEFAULT_CONFIG_DIR = os.path.expanduser("~/.claude")
MONITOR_CONFIG_FILE = os.path.expanduser("~/.claude/monitor-config.json")


def jobs_pattern(config_dir: str) -> str:
    return os.path.join(config_dir, "jobs", "*", "state.json")


def read_config() -> dict:
    try:
        with open(MONITOR_CONFIG_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def write_config(data: dict) -> None:
    try:
        with open(MONITOR_CONFIG_FILE, "w") as f:
            json.dump(data, f, indent=2)
    except Exception:
        pass

PCT_RE = re.compile(r"(\d{1,3})\s*%\s*use", re.IGNORECASE)
# Timezone may have spaces injected by ANSI stripping, so match \S+ words joined by /
TZ_RE = r"((?:\S+\s*/\s*\S+))"
SESSION_RESET_RE = re.compile(r"Resets\s+(\d+:\d+\s*(?:am|pm))\s*\(?" + TZ_RE, re.IGNORECASE)
WEEK_RESET_RE = re.compile(r"Resets\s+(\w+\s*\d+\s*at\s*[\d:]+\s*(?:am|pm))\s*\(?" + TZ_RE, re.IGNORECASE)

REFRESH_INTERVAL = 60   # seconds between full /usage spawns
DISPLAY_INTERVAL = 15   # seconds between countdown ticks

STALE_BLOCKED_SECS = 6 * 3600  # ignore job state files older than 6 hours
PROJECTS_PATTERN = os.path.expanduser("~/.claude/projects/*/*.jsonl")


def read_today_output_tokens(config_dir: str) -> int | None:
    """Sum output tokens from today's JSONL sessions for a given config dir."""
    today = datetime.now().strftime("%Y-%m-%d")
    pattern = os.path.join(config_dir, "projects", "*", "*.jsonl")
    total = 0
    found = False
    for path in glob.glob(pattern):
        if datetime.fromtimestamp(os.path.getmtime(path)).strftime("%Y-%m-%d") != today:
            continue
        try:
            with open(path) as f:
                for line in f:
                    try:
                        entry = json.loads(line)
                        ts = entry.get("timestamp", "")
                        if not (isinstance(ts, str) and ts.startswith(today)):
                            continue
                        usage = entry.get("message", {}).get("usage", {})
                        if usage:
                            total += usage.get("output_tokens", 0)
                            found = True
                    except Exception:
                        continue
        except Exception:
            continue
    return total if found else None


def fmt_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def strip_ansi(data: bytes) -> str:
    # Drop all ANSI escape sequences (don't replace with space — that splits words)
    text = re.sub(rb"\x1b\[[0-9;?]*[mGKHJABCDrhlsuXP@]", b"", data)
    text = re.sub(rb"\x1b[()78MH]", b"", text)
    text = re.sub(rb"\r", b"\n", text)
    return text.decode("utf-8", errors="replace")


def fetch_usage_from_cli(claude_cmd: str = "claude", config_dir: str | None = None) -> dict:
    """Spawn claude in a PTY, send /usage, parse the rich output."""
    master, slave = pty.openpty()
    winsize = struct.pack("HHHH", 50, 220, 0, 0)
    fcntl.ioctl(slave, termios.TIOCSWINSZ, winsize)

    env = os.environ.copy()
    env.update({"TERM": "xterm-256color", "COLUMNS": "220", "LINES": "50"})
    if config_dir:
        env["CLAUDE_CONFIG_DIR"] = config_dir

    try:
        proc = subprocess.Popen(
            [claude_cmd],
            stdin=slave, stdout=slave, stderr=slave,
            env=env, close_fds=True,
        )
    except Exception:
        os.close(slave)
        os.close(master)
        return {}

    os.close(slave)

    buf = b""
    sent = False
    _sent_at = 0.0
    deadline = time.time() + 30

    try:
        while time.time() < deadline:
            r, _, _ = select.select([master], [], [], 0.2)
            if r:
                try:
                    buf += os.read(master, 4096)
                except OSError:
                    break

            text = strip_ansi(buf)
            # Wait until the initial UI has rendered. 2.5s covers both fast accounts
            # (jasmine renders in ~0.3s) and slow ones (primary has a loading spinner).
            if not sent and len(text) > 50:
                time.sleep(2.5)
                os.write(master, b"/usage\r")
                sent = True
                _sent_at = time.time()

            # Exit once the output has been stable for 1.5s after /usage was sent,
            # meaning the scan finished regardless of whether bars are shown.
            if sent and time.time() - _sent_at >= 12:
                # Drain any remaining output before parsing
                try:
                    while True:
                        r2, _, _ = select.select([master], [], [], 0.3)
                        if r2:
                            buf += os.read(master, 4096)
                        else:
                            break
                except OSError:
                    pass
                break
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except Exception:
            proc.kill()
        os.close(master)

    return _parse_usage(strip_ansi(buf))


def _clean_tz(raw: str) -> str:
    """Strip punctuation and spaces from a captured timezone string."""
    return re.sub(r"[^A-Za-z/_]", "", raw)


def _parse_usage(text: str) -> dict:
    pcts = PCT_RE.findall(text)
    result = {}

    if len(pcts) >= 1:
        result["session_pct"] = int(pcts[0])
    if len(pcts) >= 2:
        result["week_pct"] = int(pcts[1])

    m = SESSION_RESET_RE.search(text)
    if m:
        result["session_reset_time"] = re.sub(r"\s+", "", m.group(1))  # "6:39pm"
        result["session_reset_tz"] = _clean_tz(m.group(2))             # "America/Toronto"

    m = WEEK_RESET_RE.search(text)
    if m:
        result["week_reset_str"] = re.sub(r"\s+", " ", m.group(1)).strip()
        result["week_reset_tz"] = _clean_tz(m.group(2))

    return result


def parse_reset_datetime(time_str: str, tz_str: str) -> datetime:
    try:
        tz = ZoneInfo(tz_str)
    except (ZoneInfoNotFoundError, Exception):
        tz = ZoneInfo("UTC")
    now = datetime.now(tz)
    t = datetime.strptime(time_str.upper().replace(" ", ""), "%I:%M%p")
    reset = now.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
    if reset <= now:
        reset += timedelta(days=1)
    return reset


def format_countdown(reset_dt: datetime) -> str:
    secs = (reset_dt - datetime.now(reset_dt.tzinfo)).total_seconds()
    if secs <= 0:
        return "soon"
    h, m = int(secs // 3600), int((secs % 3600) // 60)
    return f"{h}h {m}m" if h else f"{m}m"



def is_blocked(config_dir: str = DEFAULT_CONFIG_DIR) -> tuple[bool, str, str]:
    """Check daemon job state files for a *recent* blocked session."""
    import json
    now = time.time()
    for path in glob.glob(jobs_pattern(config_dir)):
        try:
            # Skip stale state files
            if now - os.path.getmtime(path) > STALE_BLOCKED_SECS:
                continue
            with open(path) as f:
                state = json.load(f)
            if state.get("state") == "blocked" or state.get("tempo") == "blocked":
                # Also verify updatedAt is recent
                updated = state.get("updatedAt", "")
                if updated:
                    try:
                        from datetime import timezone
                        dt = datetime.fromisoformat(updated.replace("Z", "+00:00"))
                        if (datetime.now(timezone.utc) - dt).total_seconds() > STALE_BLOCKED_SECS:
                            continue
                    except Exception:
                        pass
                detail = state.get("detail", "") or state.get("needs", "")
                m = re.search(r"resets (\d+:\d+(?:am|pm)) \(([^)]+)\)", detail, re.I)
                if m:
                    return True, m.group(1), m.group(2)
                return True, "", ""
        except Exception:
            continue
    return False, "", ""


def _applescript_input(title: str, message: str, default: str = "") -> str | None:
    """Show a native macOS input dialog via osascript. Returns text or None if cancelled."""
    script = (
        f'display dialog "{message}" '
        f'with title "{title}" '
        f'default answer "{default}" '
        f'buttons {{"Cancel", "Save"}} '
        f'default button "Save"'
    )
    result = subprocess.run(
        ["osascript", "-e", script],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        return None
    for part in result.stdout.strip().split(", "):
        if part.startswith("text returned:"):
            return part[len("text returned:"):]
    return None


def _active_account(cfg: dict) -> tuple[str, str]:
    """Return (claude_cmd, config_dir) from config, with sensible defaults."""
    cmd = cfg.get("claude_cmd") or "claude"
    # Config dir: explicit setting > CLAUDE_CONFIG_DIR env var > ~/.claude
    config_dir = (
        cfg.get("claude_config_dir")
        or os.environ.get("CLAUDE_CONFIG_DIR")
        or DEFAULT_CONFIG_DIR
    )
    return cmd, os.path.expanduser(config_dir)


def _account_label(cmd: str, config_dir: str) -> str:
    name = os.path.basename(config_dir.rstrip("/"))
    return f"{cmd}  ({name})"


class ClaudeMonitorApp(rumps.App):
    def __init__(self):
        super().__init__("◆ …", quit_button=None)

        self.session_item = rumps.MenuItem("Session: loading…")
        self.week_item = rumps.MenuItem("Week:    loading…")
        self.account_item = rumps.MenuItem("Account: …")
        self.switch_item = rumps.MenuItem("Switch Account…", callback=self.switch_account)
        self.refresh_item = rumps.MenuItem("Refreshing…")

        self.menu = [
            self.session_item,
            self.week_item,
            None,
            self.account_item,
            self.switch_item,
            None,
            self.refresh_item,
            rumps.MenuItem("Quit", callback=rumps.quit_application),
        ]

        self._usage: dict = {}
        self._lock = threading.Lock()
        self._last_fetch = 0.0
        self._fetch_done = False
        self._load_account()

        # Countdown ticker (fast)
        self._tick_timer = rumps.Timer(self._tick, DISPLAY_INTERVAL)
        self._tick_timer.start()

        # Background usage fetcher
        self._start_fetch()

    def _load_account(self):
        cfg = read_config()
        self._cmd, self._config_dir = _active_account(cfg)
        self.account_item.title = f"Account: {_account_label(self._cmd, self._config_dir)}"

    def switch_account(self, _):
        cfg = read_config()
        current_cmd = cfg.get("claude_cmd", "claude")
        current_dir = cfg.get("claude_config_dir", "")
        default_text = f"{current_cmd} {current_dir}".strip()

        text = _applescript_input(
            title="Claude Monitor — Switch Account",
            message="Enter: <command> [config-dir]\\n\\nExamples:\\n  claude\\n  claude ~/.claude-work\\n  claude-something ~/.claude-something",
            default=default_text,
        )
        if text is None:
            return

        parts = text.strip().split(None, 1)
        if not parts:
            return
        cmd = parts[0]
        config_dir = os.path.expanduser(parts[1]) if len(parts) > 1 else ""

        cfg["claude_cmd"] = cmd
        if config_dir:
            cfg["claude_config_dir"] = config_dir
        else:
            cfg.pop("claude_config_dir", None)
        write_config(cfg)
        self._load_account()
        self._last_fetch = 0.0
        self._start_fetch()

    # ── background fetch ──────────────────────────────────────────────────

    def _start_fetch(self):
        self.refresh_item.title = "Refreshing…"   # main thread — safe
        t = threading.Thread(target=self._fetch_worker, daemon=True)
        t.start()


    def _fetch_worker(self):
        data = fetch_usage_from_cli(self._cmd, self._config_dir)
        with self._lock:
            self._usage = data
            self._last_fetch = time.time()
            self._fetch_done = True   # signal main thread to redraw

    def _schedule_next_fetch(self):
        """Called by the tick timer; re-fetches when REFRESH_INTERVAL has elapsed."""
        if time.time() - self._last_fetch >= REFRESH_INTERVAL:
            self._start_fetch()

    # ── display update ────────────────────────────────────────────────────

    def _tick(self, _):
        # Everything here runs on the main thread via the rumps timer
        self._schedule_next_fetch()
        with self._lock:
            if self._fetch_done:
                self.refresh_item.title = "Last updated just now"
                self._fetch_done = False
        self._update_display()

    def _update_display(self):
        blocked, reset_time, reset_tz = is_blocked(self._config_dir)

        if blocked:
            if reset_time and reset_tz:
                try:
                    dt = parse_reset_datetime(reset_time, reset_tz)
                    cd = format_countdown(dt)
                    self.title = f"100% · resets {cd}"
                    self.session_item.title = f"Session: 100% used · resets in {cd}"
                except Exception:
                    self.title = f"100% · {reset_time}"
                    self.session_item.title = f"Session: 100% used · resets {reset_time}"
            else:
                self.title = "100% used"
                self.session_item.title = "Session: 100% used"
            self.week_item.title = "Week:    —"
            return

        with self._lock:
            data = dict(self._usage)

        spct = data.get("session_pct")
        wpct = data.get("week_pct")
        sreset = data.get("session_reset_time", "")
        stz = data.get("session_reset_tz", "")
        wreset = data.get("week_reset_str", "")

        if spct is not None:
            # Subscription account — show percentage + countdown
            countdown = ""
            if sreset and stz:
                try:
                    dt = parse_reset_datetime(sreset, stz)
                    countdown = format_countdown(dt)
                except Exception:
                    pass
            self.title = f"{spct}% · {countdown}" if countdown else f"{spct}%"
            self.session_item.title = f"Session: {spct}% used · resets in {countdown}" if countdown else f"Session: {spct}% used"
            if wpct is not None:
                wreset_disp = f" · resets {wreset}" if wreset else ""
                self.week_item.title = f"Week:    {wpct}% used{wreset_disp}"
            else:
                self.week_item.title = "Week:    —"
        else:
            # API key account — fall back to today's output tokens from JSONL
            tokens = read_today_output_tokens(self._config_dir)
            if tokens is not None:
                self.title = f"◆ {fmt_tokens(tokens)}"
                self.session_item.title = f"Today:   {fmt_tokens(tokens)} output tokens"
            else:
                self.title = "◆ …"
                self.session_item.title = "Today:   no data"
            self.week_item.title = "Week:    (API key — no limit)"


if __name__ == "__main__":
    ClaudeMonitorApp().run()
