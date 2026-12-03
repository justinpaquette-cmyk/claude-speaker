#!/usr/bin/env python3
"""Cursor hook adapter for claude-speaker (standalone Cursor IDE/CLI + T3 Code).

Handles three Cursor hook events configured in ~/.cursor/hooks.json:
  (default) / --repeat   beforeSubmitPrompt -> repeat-hook.py (`rr`, `shh`, ...)
  --after-response       afterAgentResponse -> cache latest assistant message
  --stop                 stop -> deliver cached message via speak-response.py

When running inside T3 Code with t3-watcher.py alive, --after-response and
--stop yield to t3-watcher.py so turns are never delivered twice.
"""
import fcntl
import json
import os
import re
import subprocess
import sys

CLAUDE_DIR = os.environ.get("CLAUDE_DIR") or os.path.expanduser("~/.claude")
SPEAKER = os.path.join(CLAUDE_DIR, "scripts", "speak-response.py")
REPEAT_HOOK = os.path.join(CLAUDE_DIR, "scripts", "repeat-hook.py")
SESSION_DIR = os.path.join(CLAUDE_DIR, "tts-sessions")
T3_WATCH_LOCK = os.path.join(CLAUDE_DIR, "scripts", ".tts-t3-watch.lock")


def _in_t3_code():
    return bool(os.environ.get("T3CODE_DESKTOP_HOST_SCOPE")
                or os.environ.get("__CFBundleIdentifier") == "com.t3tools.t3code")


def _t3_watcher_alive():
    if not os.path.exists(T3_WATCH_LOCK):
        return False
    try:
        with open(T3_WATCH_LOCK, "r+") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            fcntl.flock(f, fcntl.LOCK_UN)
            return False
    except OSError:
        return False


def _cache_path(conv_id):
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", str(conv_id or "default"))[:120]
    return os.path.join(SESSION_DIR, f"cursor-last-{safe}.txt")


def handle_repeat(raw):
    # Inside T3 Code with t3-watcher.py alive, @cursor/sdk discards
    # beforeSubmitPrompt's {continue: false} anyway and t3-watcher.py already
    # handles typed `rr`/`shh` once from statev2.sqlite. Yield here so typed
    # commands don't double-fire. (Use Ctrl+Opt+R / Shift+R / S for 0-token.)
    if _in_t3_code() and _t3_watcher_alive():
        return {"continue": True}
    if not os.path.exists(REPEAT_HOOK):
        return {"continue": True}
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
        return {"continue": True}

    if res.returncode == 2:
        msg = (res.stderr or res.stdout or "repeat: done").strip()
        return {"continue": False, "user_message": msg}
    return {"continue": True}


def handle_after_response(raw):
    if _in_t3_code() and _t3_watcher_alive():
        return {}
    text = (raw.get("text") or "").strip()
    if not text:
        return {}
    conv_id = raw.get("conversation_id") or "default"
    try:
        os.makedirs(SESSION_DIR, exist_ok=True)
        path = _cache_path(conv_id)
        tmp = f"{path}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except OSError:
        pass
    return {}


def handle_stop(raw):
    if _in_t3_code() and _t3_watcher_alive():
        return {}
    if raw.get("status") not in (None, "", "completed"):
        return {}
    if not os.path.exists(SPEAKER):
        return {}
    conv_id = raw.get("conversation_id") or "default"
    path = _cache_path(conv_id)
    text = ""
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read().strip()
        os.remove(path)
    except OSError:
        return {}
    if not text:
        return {}
    ws = raw.get("workspace_roots") or []
    cwd = ws[0] if isinstance(ws, list) and ws else ""
    project = os.path.basename(cwd.rstrip("/")) if cwd else "Cursor"
    payload = {
        "session_id": conv_id,
        "text": text,
        "project": project,
        "name": project,
        "tty": None,
        "term": "Cursor",
    }
    try:
        proc = subprocess.Popen(
            [sys.executable, SPEAKER, "--deliver"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        if proc.stdin:
            proc.stdin.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            proc.stdin.close()
    except OSError:
        pass
    return {}


def main():
    try:
        raw = json.load(sys.stdin)
        if not isinstance(raw, dict):
            raw = {}
    except (json.JSONDecodeError, ValueError):
        raw = {}

    if "--after-response" in sys.argv:
        out = handle_after_response(raw)
    elif "--stop" in sys.argv:
        out = handle_stop(raw)
    else:
        out = handle_repeat(raw)

    sys.stdout.write(json.dumps(out))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        fallback = {} if ("--after-response" in sys.argv or "--stop" in sys.argv) else {"continue": True}
        sys.stdout.write(json.dumps(fallback))
        sys.stdout.flush()
        sys.exit(0)
