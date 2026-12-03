#!/usr/bin/env python3
"""UserPromptSubmit hook: replay a spoken summary for free.

Missed what a terminal just said? Type `rr` and it speaks again — with
no model turn at all. The hook recognizes the trigger, plays the summary
itself, and exits 2, which tells Claude Code to erase the prompt and
never call the model. Nothing enters the conversation, so nothing is
added to context and no tokens are spent, the same way /context costs
nothing to look at.

Five names do the same thing — `rr`, `repeat`, `replay`, `recap`, `tts` —
so it works with whichever one you reach for. `<name>` below is any of them:

  <name>                 this session's most recent summary again
  <name> all             every session's unplayed summaries (all terminals)
  <name> full            this turn again IN FULL — the whole response, not
                         the one-line summary
  <name> inverse         this turn in whichever rendering you did NOT get:
                         full if you are in summary mode, summary if full
  <name> 3               pop the last 3 updates off the stack (any number)
  <name> 5m              pop everything from the last 5 minutes (s/m/h)
  <name> status          list this session's queue, speak nothing
  <name> stop / shh      shut the voice up right now
  stop                   same, but only while the voice is actually
                         talking — otherwise it is your prompt, not ours

`recap` and `tts` shadow the bare words only — the slash commands
`/spoken-recap`, `/recap` and `/tts` are untouched, since a slash prompt is
never the bare word. `tts off` and friends are not triggers either, so
configuring the voice still reaches Claude normally.

`full` and `inverse` cost nothing either: the hook payload carries this
session's transcript path, so the response is re-rendered from the
transcript with speak-response.py's own sanitizer. Nothing is sent to
the model, so a full re-read is as free as a summary.

`rr` is the least typing; the rest are there so you never have to recall
which one it was. Any other prompt falls through untouched (exit 0) and goes to Claude
normally — the triggers are exact matches, so a real prompt that merely
begins with "repeat" ("repeat the migration for the other table") is
never swallowed. Deliberately NOT a trigger: "again", which far more
often means "do that again" than "say that again".
"""
import json
import os
import re
import subprocess
import sys

# Overridable so the three scripts can be exercised against a scratch
# directory instead of the live queue and the real terminals. All three
# read the same variable, so one export isolates the whole tool.
CLAUDE_DIR = os.environ.get("CLAUDE_DIR") or os.path.expanduser("~/.claude")
RECAP = os.path.join(CLAUDE_DIR, "scripts", "tts-recap.py")
PID_FILE = os.path.join(CLAUDE_DIR, "scripts", ".speak-response.pid")


def busy():
    """True while another summary is being read — don't talk over it."""
    try:
        with open(PID_FILE) as f:
            pid = int(f.read().strip())
        out = subprocess.run(["ps", "-p", str(pid), "-o", "comm="],
                             capture_output=True, text=True).stdout.strip()
        return out.endswith("say")
    except (OSError, ValueError):
        return False


# Exact prompts that mean "say that again" rather than "do that again".
#
# Every name takes the WHOLE verb family, so the replay you get never
# depends on which name you happened to remember: `rr full`, `replay full`
# and `recap full` are one command. The names are deliberately redundant —
# a replay you cannot remember the word for is a replay you do not use, and
# the cost of an extra alias is one dict entry.
REPLAY_NAMES = ("rr", "repeat", "replay", "recap", "tts")
# suffix -> action. "" is the bare name: this session's latest.
REPLAY_VERBS = {"": "latest", " all": "all", " status": "status",
                " full": "full", " inverse": "inverse", " stop": "stop"}
TRIGGERS = {name + suffix: action
            for name in REPLAY_NAMES
            for suffix, action in REPLAY_VERBS.items()}
TRIGGERS.update({
            # One-word kill switch. Deliberately NOT bound to Esc: Esc
            # already interrupts the agent, and a key that sometimes
            # cancels your work and sometimes just silences audio is a
            # key you stop trusting. "shh" is three characters and can
            # never be mistaken for a real prompt.
            "shh": "stop", "hush": "stop",
            # Bare "stop" is ambiguous — it is also a perfectly normal
            # thing to say to Claude. So it only silences the voice WHEN
            # THE VOICE IS TALKING; otherwise it falls through and is
            # handled as the instruction it plainly was.
            "stop": "stop-if-speaking"})
SPEAKER = os.path.join(CLAUDE_DIR, "scripts", "speak-response.py")


def speaker_module():
    """Import speak-response.py so a replay renders text exactly the way
    the hook that spoke it would — same sanitizer, same cap, same naming.
    Re-deriving any of that here would drift the moment one side changed."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("speak_response", SPEAKER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def stop_speaking():
    """Kill the readout in progress — mostly for a `repeat full` you've
    heard enough of."""
    try:
        with open(PID_FILE) as f:
            pid = int(f.read().strip())
    except (OSError, ValueError):
        return "repeat: nothing is speaking"
    try:
        out = subprocess.run(["ps", "-p", str(pid), "-o", "comm="],
                             capture_output=True, text=True).stdout.strip()
        if not out.endswith("say"):
            return "repeat: nothing is speaking"
        os.kill(pid, 15)
    except (OSError, ValueError):
        return "repeat: nothing is speaking"
    try:
        import time
        for _ in range(10):
            try:
                os.kill(pid, 0)
            except OSError:
                break
            time.sleep(0.03)
        module = speaker_module()
        module.restore_stale()
        if not module.pending_by_tty():
            module.badge(None)
    except Exception:
        pass
    return "repeat: stopped"


def _clean_prompt(raw):
    """Strip T3 Code / Antigravity XML wrappers around the user's actual prompt."""
    text = (raw or "").strip()
    m = re.search(r"<user_request>\s*(.*?)\s*</user_request>",
                  text, flags=re.DOTALL | re.IGNORECASE)
    if m:
        return m.group(1).strip()
    for tag in ("t3_code_orchestration_instructions", "runtime_info",
                "pull_request_linking", "system_reminder", "assistant_citations"):
        text = re.sub(rf"<{tag}\b[^>]*>.*?</{tag}>", "",
                      text, flags=re.DOTALL | re.IGNORECASE)
    return text.strip()


def _t3_thread_context(module, thread_id=None):
    """If running inside T3 Code (or given an explicit T3 thread_id),
    return (thread_id, title, last_assistant_text)."""
    tid = thread_id
    if not tid:
        if not module._in_t3_code():
            return None, None, None
        target = module.t3_focused_thread()
        if not target or not target.startswith("t3:"):
            return None, None, None
        tid = target[3:]
    if not os.path.exists(module.T3_DB):
        return tid, None, None
    import sqlite3
    con = None
    try:
        con = sqlite3.connect(f"file:{module.T3_DB}?mode=ro", uri=True, timeout=1.0)
        trow = con.execute(
            "SELECT title FROM orchestration_v2_projection_threads WHERE thread_id = ?",
            (tid,),
        ).fetchone()
        title = trow[0] if trow and trow[0] else None
        mrows = con.execute(
            """
            SELECT payload_json
            FROM orchestration_v2_projection_messages
            WHERE thread_id = ? AND role = 'assistant'
            ORDER BY created_at DESC
            LIMIT 10
            """,
            (tid,),
        ).fetchall()
        last_text = None
        for (mpj,) in mrows:
            try:
                txt = (json.loads(mpj).get("text") or "").strip()
            except (ValueError, TypeError):
                txt = ""
            if txt:
                last_text = txt
                break
        return tid, title, last_text
    except sqlite3.Error:
        return tid, None, None
    finally:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass


def replay_turn(payload, kind):
    """Re-read this session's last response, in full or in the mode you
    are not configured for. Free: the text comes from the transcript on
    disk (or T3 Code's SQLite DB), so the model is never involved."""
    try:
        module = speaker_module()
    except (OSError, ValueError, ImportError, AttributeError) as exc:
        return f"repeat: could not load speaker module ({exc})"
    t3_tid, t3_title, t3_text = _t3_thread_context(
        module, thread_id=payload.get("t3_thread_id"))
    text = t3_text
    if not text:
        transcript = payload.get("transcript_path")
        if not transcript or not os.path.exists(transcript):
            return "repeat: no transcript for this session"
        try:
            text, _ = module.last_assistant_text(transcript)
        except (OSError, ValueError, ImportError, AttributeError) as exc:
            return f"repeat: could not read the last response ({exc})"
    if not text:
        return "repeat: nothing said in this session yet"
    session_id = t3_tid or payload.get("session_id")
    mode = module.resolve_mode(session_id)
    if kind == "summary":
        target = "summary"
    elif kind == "inverse":
        target = "summary" if mode == "full" else "full"
    else:
        target = "full"
    spoken = module.pick_speech(
        text, target, module.resolve_summary_cap(session_id, text),
        fallback="on")
    if not spoken:
        return "repeat: nothing to say"
    title = t3_title or module.session_name(session_id)
    name = (module.humanize(title) if title
            else module.speak_name(payload.get("project")
                                   or os.path.basename(payload.get("cwd") or "")))
    module.badge("🔊 " + name, session_id)
    proc = module.start_say(session_id, f"{name}: {spoken}")
    tty = payload.get("tty") or (f"t3:{t3_tid}" if t3_tid else module.owning_tty())
    term = payload.get("term") or ("T3Code" if t3_tid else (os.environ.get("TERM_PROGRAM") or ""))
    if module.tint_start(tty, term, module.resolve_tab_color(session_id), proc.pid):
        module.spawn_untinter(tty)
    else:
        module.spawn_badge_clear(proc.pid)
    words = len(spoken.split())
    return (f"repeat: reading the {target} version (~{words} words)"
            + (" — `repeat stop` to cut it off" if words > 120 else ""))


# <name> <number> pops that many updates off the stack; <name> <number><unit>
# pops a window of time. Anything else after a name is NOT a trigger and
# falls through to Claude, so "repeat 3 times for the other table" is safe.
UNITS = {"s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1,
         "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60,
         "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600}


def parse_trigger(prompt):
    """(action, argument) for a replay prompt, else (None, None).

    Exact word triggers first, then the stack forms: `rr 3` (count) and
    `rr 5m` (window). A count is the primary shape — the queue is a stack
    of updates and you pop the top N — with the time form there for when
    you think in "since I walked away" instead of in updates.
    """
    p = " ".join((prompt or "").strip().lower().split())
    if p in TRIGGERS:
        return TRIGGERS[p], None
    parts = p.split()
    if len(parts) != 2 or parts[0] not in REPLAY_NAMES:
        return None, None
    m = re.fullmatch(r"(\d+)([a-z]*)", parts[1])
    if not m:
        return None, None
    n, unit = int(m.group(1)), m.group(2)
    if n <= 0:
        return None, None
    if not unit:
        return "last", n
    if unit in UNITS:
        return "since", n * UNITS[unit]
    return None, None


def recap_args(kind, session_id, arg=None):
    mine = ["--session", session_id] if session_id else []
    if kind == "latest":
        return ["--latest"] + mine
    if kind == "last":
        return ["--last", str(arg)] + mine
    if kind == "since":
        return ["--since", str(arg)] + mine
    if kind == "all":
        return []
    return ["--status"] + mine


def _find_claude_transcript(session_id):
    """Locate ~/.claude/projects/*/<session_id>.jsonl if it exists."""
    if not session_id:
        return ""
    projects_dir = os.path.join(CLAUDE_DIR, "projects")
    try:
        for entry in os.scandir(projects_dir):
            if not entry.is_dir():
                continue
            cand = os.path.join(entry.path, f"{session_id}.jsonl")
            if os.path.exists(cand):
                return cand
    except OSError:
        pass
    return ""


def _resolve_hotkey_target(module):
    """Pick the best replay target when triggered from a global hotkey or
    menu-bar item (outside any hook):
      1. Focused T3 Code thread (when T3 Code is frontmost)
      2. Focused Terminal.app / iTerm2 tab's most recent queue entry
      3. Most recent queue entry overall (so Ctrl+Opt+R works from any app)
      4. Last opened T3 Code thread if queue is empty
    """
    focused = module.focused_tty()
    entries = module.load_queue()

    if focused and module.is_t3_target(focused):
        tid = focused[3:]
        return {"t3_thread_id": tid, "session_id": tid,
                "tty": focused, "term": "T3Code"}

    if focused:
        for e in reversed(entries):
            if e.get("tty") == focused:
                sid = e.get("session") or ""
                return {"session_id": sid, "tty": focused,
                        "term": e.get("term") or "",
                        "project": e.get("project") or "",
                        "transcript_path": _find_claude_transcript(sid)}

    if entries:
        e = entries[-1]
        tty = e.get("tty") or ""
        sid = e.get("session") or ""
        if module.is_t3_target(tty):
            tid = tty[3:]
            return {"t3_thread_id": tid, "session_id": sid or tid,
                    "tty": tty, "term": "T3Code"}
        return {"session_id": sid, "tty": tty or None,
                "term": e.get("term") or "",
                "project": e.get("project") or "",
                "transcript_path": _find_claude_transcript(sid)}

    t3 = module.t3_focused_thread(allow_fallback=True)
    if t3 and module.is_t3_target(t3):
        tid = t3[3:]
        return {"t3_thread_id": tid, "session_id": tid,
                "tty": t3, "term": "T3Code"}
    return {}


def run_hotkey(action):
    """Execute a 0-token voice command triggered by a global hotkey or
    menu-bar click (`latest`, `full`, `inverse`, `all`, `stop`)."""
    action = (action or "").strip().lower()
    if action == "stop":
        print(stop_speaking())
        return 0

    if busy():
        stop_speaking()

    if action == "all":
        if not os.path.exists(RECAP):
            print("repeat: tts-recap.py is not installed")
            return 1
        out = subprocess.run([sys.executable, RECAP],
                             capture_output=True, text=True, timeout=20)
        print((out.stdout or out.stderr or "repeat: nothing to replay").strip())
        return 0

    try:
        module = speaker_module()
    except (OSError, ValueError, ImportError, AttributeError) as exc:
        print(f"repeat: could not load speaker module ({exc})")
        return 1

    target = _resolve_hotkey_target(module)
    if not target:
        print("repeat: nothing to replay")
        return 0

    if action in ("full", "inverse"):
        print(replay_turn(target, action))
        return 0

    # `latest`: prefer the latest queued summary for this target (marking it
    # spoken + flashing the speaking tint), else read the last turn directly
    # from T3 SQLite / transcript so Ctrl+Opt+R works even when fallback=off.
    entries = module.load_queue()
    sid = target.get("session_id")
    tty = target.get("tty")
    match = None
    for e in reversed(entries):
        if (sid and e.get("session") == sid) or (tty and e.get("tty") == tty):
            match = e
            break
    if match and match.get("text"):
        name = match.get("name") or module.speak_name(match.get("project") or "")
        e_sid = match.get("session") or sid
        e_tty = match.get("tty") or tty
        e_term = match.get("term") or target.get("term") or ""
        module.badge("🔊 " + name, e_sid)
        proc = module.start_say(e_sid, f"{name}: {match['text']}")
        if module.tint_start(e_tty, e_term, module.resolve_tab_color(e_sid), proc.pid):
            module.spawn_untinter(e_tty)
        else:
            module.spawn_badge_clear(proc.pid)
        if not match.get("spoken"):
            match["spoken"] = True
            module.save_queue(entries)
        print(f"replaying latest: [{match.get('project')}] {match['text']}")
        return 0

    print(replay_turn(target, "summary"))
    return 0


def main():
    if "--hotkey" in sys.argv:
        idx = sys.argv.index("--hotkey")
        action = sys.argv[idx + 1] if idx + 1 < len(sys.argv) else "latest"
        return run_hotkey(action)
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        return 0
    kind, arg = parse_trigger(_clean_prompt(payload.get("prompt")))
    if kind is None:
        return 0  # not for us — hand the prompt to Claude untouched
    if kind == "stop-if-speaking":
        if not busy():
            return 0  # nothing talking — you meant it for Claude
        kind = "stop"
    if kind == "stop":
        print(stop_speaking(), file=sys.stderr)
        return 2
    if not os.path.exists(RECAP):
        print("repeat: tts-recap.py is not installed", file=sys.stderr)
        return 2
    if kind != "status" and busy():
        # Speaking now would collide; the queue is still there to replay.
        print("repeat: something is speaking right now — `repeat stop` to cut "
              "it off, or try again in a moment", file=sys.stderr)
        return 2
    if kind in ("full", "inverse"):
        print(replay_turn(payload, kind), file=sys.stderr)
        return 2
    session_id = payload.get("t3_thread_id") or payload.get("session_id")
    if not payload.get("t3_thread_id") and (
            os.environ.get("T3CODE_DESKTOP_HOST_SCOPE")
            or os.environ.get("__CFBundleIdentifier") == "com.t3tools.t3code"):
        try:
            module = speaker_module()
            t3_tid, _, _ = _t3_thread_context(module)
            if t3_tid:
                session_id = t3_tid
        except Exception:
            pass
    try:
        out = subprocess.run(
            [sys.executable, RECAP] + recap_args(kind, session_id, arg),
            capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"repeat: replay failed ({exc})", file=sys.stderr)
        return 2
    # Exit 2 shows stderr to you and nothing to the model, so the recap
    # output has to go out on stderr to be visible at all.
    print((out.stdout or out.stderr or "repeat: nothing to replay").strip(),
          file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
