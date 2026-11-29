#!/usr/bin/env python3
"""Antigravity (agy) hook adapter for claude-speaker.

Translates Antigravity camelCase hook payloads on stdin into the Claude Code
hook JSON expected by ~/.claude/scripts/speak-response.py and repeat-hook.py,
then emits Antigravity's expected JSON response on stdout.
"""
import json
import os
import re
import subprocess
import sys

CLAUDE_DIR = os.environ.get("CLAUDE_DIR") or os.path.expanduser("~/.claude")
SPEAKER = os.path.join(CLAUDE_DIR, "scripts", "speak-response.py")
REPEAT_HOOK = os.path.join(CLAUDE_DIR, "scripts", "repeat-hook.py")


def extract_user_prompt(raw_input: str) -> str:
    text = (raw_input or "").strip()
    m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", text, flags=re.DOTALL)
    if m:
        return m.group(1).strip()
    return text


def normalize_questions(questions):
    out = []
    if not isinstance(questions, list):
        return out
    for q in questions:
        if not isinstance(q, dict):
            continue
        q_text = str(q.get("question") or "").strip()
        header = str(q.get("header") or "").strip()
        if not header and q_text:
            words = q_text.rstrip("?.!").split()
            header = " ".join(words[:4])
        opts = []
        for o in (q.get("options") or []):
            if isinstance(o, dict):
                opts.append({"label": str(o.get("label") or "").strip()})
            elif isinstance(o, str) and o.strip():
                opts.append({"label": o.strip()})
        item = dict(q)
        item["question"] = q_text
        item["header"] = header
        item["options"] = opts
        out.append(item)
    return out


def normalize_payload(raw: dict, mode: str) -> dict:
    ws = raw.get("workspacePaths") or []
    cwd = raw.get("cwd") or (ws[0] if ws else "")
    tool_args = dict((raw.get("toolCall") or {}).get("args") or {})
    if mode == "ask-open":
        tool_args["questions"] = normalize_questions(tool_args.get("questions"))
    return {
        "session_id": raw.get("conversationId") or "",
        "transcript_path": raw.get("transcriptPath") or "",
        "cwd": cwd,
        "prompt": extract_user_prompt(raw.get("lastUserInput") or ""),
        "tool_input": tool_args,
    }


def owning_tty_pid():
    pid = os.getpid()
    for _ in range(12):
        try:
            out = subprocess.run(
                ["ps", "-o", "ppid=,tty=", "-p", str(pid)],
                capture_output=True, text=True,
            ).stdout.split()
        except OSError:
            return None, None
        if len(out) != 2:
            return None, None
        ppid, tty = out
        if tty != "??":
            return (tty if tty.startswith("/dev/") else "/dev/" + tty), pid
        try:
            pid = int(ppid)
        except ValueError:
            return None, None
        if pid <= 1:
            return None, None
    return None, None


def spawn_speaker(args, payload: dict):
    if not os.path.exists(SPEAKER):
        return
    env = os.environ.copy()
    tty, owner_pid = owning_tty_pid()
    if tty:
        env["CLAUDE_SPEAKER_TTY"] = tty
    if owner_pid is not None:
        env["CLAUDE_SPEAKER_OWNER_PID"] = str(owner_pid)
    try:
        proc = subprocess.Popen(
            [sys.executable, SPEAKER] + args,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )
        if proc.stdin:
            proc.stdin.write(json.dumps(payload).encode("utf-8"))
            proc.stdin.close()
    except OSError:
        pass


def _in_t3_code():
    return bool(os.environ.get("T3CODE_DESKTOP_HOST_SCOPE")
                or os.environ.get("__CFBundleIdentifier") == "com.t3tools.t3code")


def handle_stop(raw: dict):
    if _in_t3_code():
        return {}
    reason = str(raw.get("terminationReason") or "")
    if reason in ("USER_CANCELED", "TERMINAL_CUSTOM_HOOK", "INJECTED_RESPONSE"):
        return {}
    spawn_speaker([], normalize_payload(raw, "stop"))
    return {}


def handle_ask_open(raw: dict):
    if _in_t3_code():
        return {"decision": "allow"}
    spawn_speaker(["--ask-open"], normalize_payload(raw, "ask-open"))
    return {"decision": "allow"}


def handle_plan_open(raw: dict):
    if _in_t3_code():
        return {"decision": "allow"}
    spawn_speaker(["--plan-open"], normalize_payload(raw, "plan-open"))
    return {"decision": "allow"}


def handle_ask_close(raw: dict):
    if _in_t3_code():
        return {}
    spawn_speaker(["--ask-close"], normalize_payload(raw, "ask-close"))
    return {}


def handle_repeat(raw: dict):
    if raw.get("invocationNum", 1) != 1:
        return {}
    if not os.path.exists(REPEAT_HOOK):
        return {}
    norm = normalize_payload(raw, "repeat")
    try:
        res = subprocess.run(
            [sys.executable, REPEAT_HOOK],
            input=json.dumps(norm),
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if res.returncode == 2:
        msg = (res.stderr or res.stdout or "repeat: done").strip()
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": "",
                        "metadata": {"user_markdown": msg},
                    }
                }
            ],
            "terminationBehavior": "terminate",
        }
    return {}


def main():
    try:
        raw = json.load(sys.stdin)
        if not isinstance(raw, dict):
            raw = {}
    except (json.JSONDecodeError, ValueError):
        raw = {}

    if "--stop" in sys.argv:
        out = handle_stop(raw)
    elif "--ask-open" in sys.argv:
        out = handle_ask_open(raw)
    elif "--plan-open" in sys.argv:
        out = handle_plan_open(raw)
    elif "--ask-close" in sys.argv:
        out = handle_ask_close(raw)
    elif "--repeat" in sys.argv:
        out = handle_repeat(raw)
    else:
        out = {}

    sys.stdout.write(json.dumps(out))
    sys.stdout.flush()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.stdout.write("{}")
        sys.stdout.flush()
    sys.exit(0)
