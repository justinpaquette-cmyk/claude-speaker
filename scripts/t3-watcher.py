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
LOCK_FILE = os.path.join(CLAUDE_DIR, "scripts", ".tts-t3-watch.lock")
STATE_FILE = os.path.join(CLAUDE_DIR, "tts-t3-state.json")
T3_DB = os.environ.get("T3_DB") or os.path.expanduser("~/.t3/userdata/statev2.sqlite")

POLL_SECS = 0.5
STREAM_SETTLE_SECS = 4.0
MAX_SEEN_RUNS = 1000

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
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        seen = data.get("seen_runs")
        if isinstance(seen, list):
            return [str(x) for x in seen]
    except (OSError, ValueError):
        pass
    return []


def _save_state(seen_list):
    trimmed = seen_list[-MAX_SEEN_RUNS:]
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = f"{STATE_FILE}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"seen_runs": trimmed, "updated_at": int(time.time())}, f)
    os.replace(tmp, STATE_FILE)


def _parse_iso_ts(iso_str):
    if not iso_str:
        return None
    try:
        s = iso_str.replace("Z", "+00:00")
        return datetime.datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


def _seed_existing(db_path):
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
        _save_state(seen)
        _log(f"cold start: seeded {len(seen)} completed runs")
        return seen
    except sqlite3.Error as exc:
        _log(f"cold start db error: {exc}")
        return None
    finally:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass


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


def scan_once(db_path, seen_list):
    """Check for newly completed top-level T3 runs and deliver each one.

    Returns (updated_seen_list, delivered_count, deferred_bool).
    """
    seen_set = set(seen_list)
    delivered = 0
    deferred = False
    con = None
    try:
        con = _open_ro(db_path)
        projects = {}
        try:
            for pid, name, root in con.execute(
                "SELECT project_id, title, workspace_root FROM projection_projects"
            ):
                projects[pid] = name or (os.path.basename(root.rstrip("/")) if root else "")
        except sqlite3.Error:
            pass

        rows = con.execute(
            """
            SELECT r.run_id, r.thread_id, r.provider, r.completed_at,
                   t.title, t.project_id, t.payload_json
            FROM orchestration_v2_projection_runs r
            JOIN orchestration_v2_projection_threads t ON r.thread_id = t.thread_id
            WHERE r.status = 'completed'
              AND t.deleted_at IS NULL
              AND t.archived_at IS NULL
              AND r.thread_id NOT LIKE 'thread:delegated-task:%'
              AND json_extract(t.payload_json, '$.lineage.parentThreadId') IS NULL
            ORDER BY r.completed_at DESC
            LIMIT 50
            """
        ).fetchall()

        unseen = [row for row in reversed(rows) if row[0] not in seen_set]
        now = time.time()
        for run_id, thread_id, provider, completed_at, title, project_id, tpj in unseen:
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

            seen_list.append(run_id)
            seen_set.add(run_id)
            _save_state(seen_list)

            if not final_text:
                continue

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
            })
            delivered += 1
    except sqlite3.Error as exc:
        _log(f"db scan error: {exc}")
    finally:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass
    return seen_list, delivered, deferred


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

    seen_list = _load_state()
    if seen_list is None:
        if os.path.exists(T3_DB):
            seen_list = _seed_existing(T3_DB)
        if seen_list is None:
            seen_list = []
            _save_state(seen_list)

    if once:
        if os.path.exists(T3_DB):
            scan_once(T3_DB, seen_list)
        return 0

    last_sig = None
    deferred = False
    _log(f"watching {T3_DB}")
    while not _STOP:
        if os.path.exists(T3_DB):
            sig = _db_signature(T3_DB)
            if sig != last_sig or deferred:
                seen_list, _n, deferred = scan_once(T3_DB, seen_list)
                last_sig = sig
        time.sleep(POLL_SECS)
    return 0


if __name__ == "__main__":
    sys.exit(main())
