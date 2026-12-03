#!/usr/bin/env python3
"""Watch T3 Code's statev2.sqlite and deliver completed top-level turns to claude-speaker.

Works uniformly across every T3 Code provider (Claude, Cursor, Antigravity/Gemini,
Codex, etc.) from one place:
  - Uses real T3 thread titles instead of folder names.
  - Skips delegated subagent threads (`lineage.parentThreadId` set).
  - Delivers via `speak-response.py --deliver` with virtual target `t3:<thread_id>`,
    so all claude-speaker features work unchanged: 🔊 extraction, on-call silence,
    one-voice mutex, hold + focus-to-speak when you click the thread in T3 Code,
    chime + notification + menu-bar badge when unfocused, and /spoken-recap replay.
"""
import datetime
import fcntl
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time

CLAUDE_DIR = os.environ.get("CLAUDE_DIR") or os.path.expanduser("~/.claude")
SPEAKER = os.path.join(CLAUDE_DIR, "scripts", "speak-response.py")
REPEAT_HOOK = os.path.join(CLAUDE_DIR, "scripts", "repeat-hook.py")
LOCK_FILE = os.path.join(CLAUDE_DIR, "scripts", ".tts-t3-watch.lock")
STATE_FILE = os.path.join(CLAUDE_DIR, "tts-t3-state.json")
T3_DB = os.environ.get("T3_DB") or os.path.expanduser("~/.t3/userdata/statev2.sqlite")

POLL_SECS = 0.5
STREAM_SETTLE_SECS = 4.0
USER_CMD_WINDOW_SECS = 30.0
MAX_SEEN_RUNS = 1000
MAX_SEEN_USER_MSGS = 1000

_USER_CMD_FIRST = {"shh", "hush", "stop", "rr", "repeat", "replay", "recap", "tts"}

_STOP = False


def _on_signal(_sig, _frame):
    global _STOP
    _STOP = True


def _log(msg):
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    sys.stderr.write(f"[t3-watcher {ts}] {msg}\n")
    sys.stderr.flush()


def _db_signature(db_path):
    sig = []
    for p in (db_path, db_path + "-wal"):
        try:
            st = os.stat(p)
            sig.append((st.st_mtime_ns, st.st_size))
        except OSError:
            sig.append(None)
    return tuple(sig)


def _open_ro(db_path):
    return sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)


def _load_state():
    """Return (seen_runs_or_None, seen_user_msgs_or_None)."""
    if not os.path.exists(STATE_FILE):
        return None, None
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        seen_runs = data.get("seen_runs")
        seen_user = data.get("seen_user_msgs")
        runs = [str(x) for x in seen_runs] if isinstance(seen_runs, list) else []
        users = [str(x) for x in seen_user] if isinstance(seen_user, list) else None
        return runs, users
    except (OSError, ValueError):
        pass
    return [], None


def _save_state(seen_runs, seen_user_msgs):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = f"{STATE_FILE}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({
            "seen_runs": seen_runs[-MAX_SEEN_RUNS:],
            "seen_user_msgs": seen_user_msgs[-MAX_SEEN_USER_MSGS:],
            "updated_at": int(time.time()),
        }, f)
    os.replace(tmp, STATE_FILE)


def _parse_iso_ts(iso_str):
    if not iso_str:
        return None
    try:
        s = iso_str.replace("Z", "+00:00")
        return datetime.datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


def _seed_existing_runs(db_path):
    con = None
    try:
        con = _open_ro(db_path)
        rows = con.execute(
            """
            SELECT run_id
            FROM orchestration_v2_projection_runs
            WHERE status = 'completed'
            ORDER BY completed_at DESC
            LIMIT ?
            """,
            (MAX_SEEN_RUNS,),
        ).fetchall()
        seen = [r[0] for r in reversed(rows) if r and r[0]]
        _log(f"cold start: seeded {len(seen)} completed runs")
        return seen
    except sqlite3.Error as exc:
        _log(f"cold start runs db error: {exc}")
        return None
    finally:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass


def _seed_existing_user_msgs(db_path):
    con = None
    try:
        con = _open_ro(db_path)
        rows = con.execute(
            """
            SELECT message_id
            FROM orchestration_v2_projection_messages
            WHERE role = 'user'
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (MAX_SEEN_USER_MSGS,),
        ).fetchall()
        seen = [r[0] for r in reversed(rows) if r and r[0]]
        _log(f"cold start: seeded {len(seen)} user messages")
        return seen
    except sqlite3.Error as exc:
        _log(f"cold start user msgs db error: {exc}")
        return None
    finally:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass


def _looks_like_user_cmd(text):
    words = (text or "").strip().lower().split()
    return bool(words) and len(words) <= 2 and words[0] in _USER_CMD_FIRST


def _run_repeat_hook(thread_id, prompt):
    if not os.path.exists(REPEAT_HOOK):
        return
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith(("CLAUDE_CODE_", "CLAUDE_PROJECT_DIR", "CLAUDE_PID", "T3CODE_"))
        and k not in ("CLAUDECODE", "AI_AGENT")
    }
    env["CLAUDE_DIR"] = CLAUDE_DIR
    env["T3_DB"] = T3_DB
    payload = {
        "prompt": prompt,
        "session_id": thread_id,
        "t3_thread_id": thread_id,
    }
    try:
        res = subprocess.run(
            [sys.executable, REPEAT_HOOK],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True,
            text=True,
            env=env,
            timeout=20,
        )
        if res.returncode == 2:
            msg = (res.stderr or res.stdout or "").strip()
            _log(f"user cmd {prompt!r} on {thread_id} -> {msg}")
    except (OSError, subprocess.SubprocessError) as exc:
        _log(f"repeat-hook error for {prompt!r}: {exc}")


def _deliver(payload):
    if not os.path.exists(SPEAKER):
        _log(f"speaker missing: {SPEAKER}")
        return
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith(("CLAUDE_CODE_", "CLAUDE_PROJECT_DIR", "CLAUDE_PID", "T3CODE_"))
        and k not in ("CLAUDECODE", "AI_AGENT")
    }
    env["CLAUDE_DIR"] = CLAUDE_DIR
    env["T3_DB"] = T3_DB
    try:
        proc = subprocess.Popen(
            [sys.executable, SPEAKER, "--deliver"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )
        if proc.stdin:
            proc.stdin.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            proc.stdin.close()
    except OSError as exc:
        _log(f"failed to spawn speaker: {exc}")


def _is_top_level_thread(con, thread_id):
    """Return (title, project_id, payload_json) if `thread_id` is a live top-level
    T3 thread, or None if it is deleted, archived, or a delegated subagent."""
    if not thread_id or thread_id.startswith("thread:delegated-task:"):
        return None
    row = con.execute(
        """
        SELECT title, project_id, payload_json
        FROM orchestration_v2_projection_threads
        WHERE thread_id = ?
          AND deleted_at IS NULL
          AND archived_at IS NULL
          AND json_extract(payload_json, '$.lineage.parentThreadId') IS NULL
        """,
        (thread_id,),
    ).fetchone()
    return row


def scan_once(db_path, seen_runs, seen_user_msgs, cursor=None):
    """Check for new user voice commands (shh/rr) and newly completed top-level
    T3 runs, delivering each one.

    `cursor` is an optional mutable dict persisting `last_msg_rowid` across polls
    so the hot path avoids full-table scans when T3 streams tokens to the WAL.

    Returns (seen_runs, seen_user_msgs, delivered_count, deferred_bool).
    """
    seen_set = set(seen_runs)
    seen_user_set = set(seen_user_msgs)
    delivered = 0
    deferred = False
    state_dirty = False
    con = None
    try:
        con = _open_ro(db_path)
        now = time.time()

        # 1. Catch user voice commands (`shh`, `hush`, `stop`, `rr ...`) even
        # for providers whose T3 harness doesn't invoke pre-submit hooks.
        # Uses rowid watermarking (~0.02ms) instead of scanning all messages.
        try:
            max_rowid = con.execute(
                "SELECT COALESCE(MAX(rowid), 0) FROM orchestration_v2_projection_messages"
            ).fetchone()[0]
            last_rowid = cursor.get("last_msg_rowid") if isinstance(cursor, dict) else None
            if last_rowid is None or max_rowid < last_rowid:
                last_rowid = max(0, max_rowid - 30)
            if max_rowid > last_rowid:
                urows = con.execute(
                    """
                    SELECT rowid, message_id, thread_id, created_at,
                           json_extract(payload_json, '$.text'),
                           COALESCE(json_extract(payload_json, '$.createdBy'), 'user')
                    FROM orchestration_v2_projection_messages
                    WHERE rowid > ? AND role = 'user'
                    ORDER BY rowid ASC
                    """,
                    (last_rowid,),
                ).fetchall()
                for _rid, msg_id, thread_id, created_at, text, created_by in urows:
                    if not msg_id or msg_id in seen_user_set:
                        continue
                    seen_user_msgs.append(msg_id)
                    seen_user_set.add(msg_id)
                    state_dirty = True
                    if created_by != "user":
                        continue
                    msg_ts = _parse_iso_ts(created_at)
                    if msg_ts is not None and (now - msg_ts) > USER_CMD_WINDOW_SECS:
                        continue
                    if not (isinstance(text, str) and _looks_like_user_cmd(text)):
                        continue
                    if _is_top_level_thread(con, thread_id) is None:
                        continue
                    _save_state(seen_runs, seen_user_msgs)
                    state_dirty = False
                    _run_repeat_hook(thread_id, text)
            if isinstance(cursor, dict):
                cursor["last_msg_rowid"] = max_rowid
        except sqlite3.Error as exc:
            _log(f"user cmd scan error: {exc}")

        # 2. Deliver newly completed top-level assistant runs.
        # Query runs alone first (no thread join / json_extract on already-seen
        # rows), then resolve thread/project metadata only for unseen runs.
        rows = con.execute(
            """
            SELECT run_id, thread_id, provider, completed_at
            FROM orchestration_v2_projection_runs
            WHERE status = 'completed'
            ORDER BY completed_at DESC
            LIMIT 50
            """
        ).fetchall()

        unseen = [row for row in reversed(rows) if row[0] not in seen_set]
        if unseen:
            projects = None
            now = time.time()
            for run_id, thread_id, provider, completed_at in unseen:
                tinfo = _is_top_level_thread(con, thread_id)
                if tinfo is None:
                    seen_runs.append(run_id)
                    seen_set.add(run_id)
                    state_dirty = True
                    continue
                title, project_id, tpj = tinfo

                msgs = con.execute(
                    """
                    SELECT streaming, payload_json
                    FROM orchestration_v2_projection_messages
                    WHERE run_id = ? AND role = 'assistant'
                    ORDER BY created_at ASC
                    """,
                    (run_id,),
                ).fetchall()

                comp_ts = _parse_iso_ts(completed_at)
                still_streaming = any(m[0] for m in msgs)
                if still_streaming and comp_ts is not None and (now - comp_ts) < STREAM_SETTLE_SECS:
                    deferred = True
                    continue

                final_text = ""
                for _streaming, mpj in msgs:
                    try:
                        txt = (json.loads(mpj).get("text") or "").strip()
                    except (ValueError, TypeError):
                        txt = ""
                    if txt:
                        final_text = txt

                seen_runs.append(run_id)
                seen_set.add(run_id)
                _save_state(seen_runs, seen_user_msgs)
                state_dirty = False

                if not final_text:
                    continue

                if projects is None:
                    projects = {}
                    try:
                        for pid, name, root in con.execute(
                            "SELECT project_id, title, workspace_root FROM projection_projects"
                        ):
                            projects[pid] = name or (os.path.basename(root.rstrip("/")) if root else "")
                    except sqlite3.Error:
                        pass

                project = projects.get(project_id) or ""
                if not project:
                    try:
                        wt = json.loads(tpj).get("worktreePath") or ""
                        project = os.path.basename(wt.rstrip("/")) if wt else "T3"
                    except (ValueError, TypeError):
                        project = "T3"

                _log(f"deliver {provider} | {title!r} | run={run_id} | chars={len(final_text)}")
                _deliver({
                    "session_id": thread_id,
                    "text": final_text,
                    "project": project,
                    "name": (title or project).strip(),
                    "tty": f"t3:{thread_id}",
                    "term": "T3Code",
                    "completed_at": comp_ts,
                })
                delivered += 1

        if state_dirty:
            _save_state(seen_runs, seen_user_msgs)
    except sqlite3.Error as exc:
        _log(f"db scan error: {exc}")
    finally:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass
    return seen_runs, seen_user_msgs, delivered, deferred


def main():
    once = "--once" in sys.argv
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    os.makedirs(os.path.dirname(LOCK_FILE), exist_ok=True)
    lock = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return 0
    lock.write(f"{os.getpid()}\n")
    lock.flush()

    seen_runs, seen_user_msgs = _load_state()
    changed = False
    if seen_runs is None:
        seen_runs = (_seed_existing_runs(T3_DB) if os.path.exists(T3_DB) else None) or []
        changed = True
    if seen_user_msgs is None:
        seen_user_msgs = (_seed_existing_user_msgs(T3_DB) if os.path.exists(T3_DB) else None) or []
        changed = True
    if changed:
        _save_state(seen_runs, seen_user_msgs)

    if once:
        if os.path.exists(T3_DB):
            scan_once(T3_DB, seen_runs, seen_user_msgs)
        return 0

    last_sig = None
    deferred = False
    cursor = {}
    _log(f"watching {T3_DB}")
    while not _STOP:
        if os.path.exists(T3_DB):
            sig = _db_signature(T3_DB)
            if sig != last_sig or deferred:
                seen_runs, seen_user_msgs, _n, deferred = scan_once(
                    T3_DB, seen_runs, seen_user_msgs, cursor=cursor
                )
                last_sig = sig
        time.sleep(POLL_SECS)
    return 0


if __name__ == "__main__":
    sys.exit(main())
