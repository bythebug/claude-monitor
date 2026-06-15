# Claude Monitor

A macOS menu bar app that shows your Claude Code usage percentage and time until reset — at a glance, without opening a terminal.

## What it shows

**Menu bar:**
```
37% · 3h 52m
```

**Click to expand:**
```
Session: 37% used · resets in 3h 52m
Week:    9% used · resets Jun 17 at 3:59pm
────────────────────────────────────────
Last updated just now
Quit
```

**When you've hit your limit:**
```
100% · resets 1h 23m
```

## How it works

Claude Code already tracks your usage locally. This app reads that data by spawning `claude` in the background, injecting `/usage`, and parsing the output — the same numbers you'd see if you typed `/usage` in an active session. No API keys, no accounts, no network calls beyond what Claude Code itself makes.

Data refreshes every 60 seconds. The reset countdown ticks every 15 seconds.

## Requirements

- macOS
- [Claude Code](https://claude.ai/code) installed and authenticated (`claude` must be in your PATH)
- Python 3.9+

## Install

```bash
git clone https://github.com/your-username/claude-monitor
cd claude-monitor
pip install rumps
```

## Run

```bash
python monitor.py
```

The app appears in your menu bar. To stop it, click the menu bar item → **Quit**.

## Run on login

To have it start automatically when you log in:

1. Create a launch agent plist:

```bash
cat > ~/Library/LaunchAgents/com.claude-monitor.plist << EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.claude-monitor</string>
    <key>ProgramArguments</key>
    <array>
        <string>/usr/bin/python3</string>
        <string>/path/to/claude-monitor/monitor.py</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
</dict>
</plist>
EOF
```

2. Replace `/path/to/claude-monitor` with the actual path, then load it:

```bash
launchctl load ~/Library/LaunchAgents/com.claude-monitor.plist
```
