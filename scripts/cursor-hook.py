#!/usr/bin/env python3
"""Cursor beforeSubmitPrompt hook adapter for claude-speaker.

Translates Cursor's beforeSubmitPrompt JSON on stdin into repeat-hook.py's
expected payload so `rr`, `rr full`, `rr inverse`, `rr 3`, `rr 5m`, `rr all`,
`rr status`, `shh`, `hush`, and `stop` work with zero model tokens in Cursor
(including inside T3 Code).
"""
import json
import os
import subprocess
import sys

CLAUDE_DIR = os.environ.get("CLAUDE_DIR") or os.path.expanduser("~/.claude")
REPEAT_HOOK = os.path.join(CLAUDE_DIR, "scripts", "repeat-hook.py")


def main():
    try:
        raw = json.load(sys.stdin)
        if not isinstance(raw, dict):
            raw = {}
    except (json.JSONDecodeError, ValueError):
        raw = {}

    if not os.path.exists(REPEAT_HOOK):
        sys.stdout.write(json.dumps({"continue": True}))
        sys.stdout.flush()
        return 0

    ws = raw.get("workspace_roots") or []
    cwd = ws[0] if isinstance(ws, list) and ws else ""
    payload = {
        "prompt": raw.get("prompt") or "",
        "session_id": raw.get("conversation_id") or "",
        "transcript_path": raw.get("transcript_path") or "",
        "cwd": cwd,
    }
    try:
        res = subprocess.run(
            [sys.executable, REPEAT_HOOK],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        sys.stdout.write(json.dumps({"continue": True}))
        sys.stdout.flush()
        return 0

    if res.returncode == 2:
        msg = (res.stderr or res.stdout or "repeat: done").strip()
        sys.stdout.write(json.dumps({"continue": False, "user_message": msg}))
        sys.stdout.flush()
        return 0

    sys.stdout.write(json.dumps({"continue": True}))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        sys.stdout.write(json.dumps({"continue": True}))
        sys.stdout.flush()
        sys.exit(0)
