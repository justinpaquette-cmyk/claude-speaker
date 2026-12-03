#!/bin/bash
# claude-speaker installer — free, on-device TTS for Claude Code on macOS.
# Idempotent: safe to re-run after updates.
#
#   ./install.sh           copy the managed files into ~/.claude (default)
#   ./install.sh --link    symlink them instead — for working ON this repo
#   ./install.sh --check   report whether what's running is what's committed
#
# The hooks never run this repo; they run whatever is at
# ~/.claude/scripts/*.py. With `cp` that is a SECOND COPY, and an edit to
# the one that runs is invisible to git — which is how ~290 lines of
# unversioned work once accumulated in the installed speak-response.py,
# one `install.sh` run from deletion. `--link` removes the second copy
# altogether: there is one file, edits are live on the next hook
# invocation, and anything uncommitted shows up in `git status`.
set -euo pipefail

if [[ "$(uname)" != "Darwin" ]]; then
  echo "claude-speaker uses macOS's built-in \`say\` — macOS only." >&2
  exit 1
fi

REPO_DIR="$(cd "$(dirname "$0")" && pwd)"

# Every file the installer owns, repo-relative. ~/.claude/scripts also
# holds unrelated tooling, so these are handled one file at a time and
# the directory itself is never linked or replaced.
MANAGED=(
  scripts/speak-response.py
  scripts/tts-recap.py
  scripts/repeat-hook.py
  scripts/t3-watcher.py
  scripts/cursor-hook.py
  scripts/agy-hook.py
  commands/tts.md
  commands/spoken-recap.md
  commands/tts-wizard.md
)
PY_MANAGED=(
  scripts/speak-response.py
  scripts/tts-recap.py
  scripts/repeat-hook.py
  scripts/t3-watcher.py
  scripts/cursor-hook.py
  scripts/agy-hook.py
)
# Compiled helpers, as "source:binary". These are the one part of the
# install that --link cannot keep live: linking a .py makes edits current
# the instant they are saved, but a .c or .swift still has to be built,
# so pulling a fix to either one leaves the old behavior running with
# nothing to show for it. speak-response.py self-heals av-status at
# runtime (rebuild_av_if_stale); the badge has no such hook, so for it
# this report is the only warning you get.
BUILT=(
  "scripts/av-status.c:scripts/av-status"
  "scripts/speaking-badge.swift:scripts/speaking-badge"
)

LINK=0
CHECK=0
for arg in "$@"; do
  case "$arg" in
    --link)  LINK=1 ;;
    --check) CHECK=1 ;;
    -h|--help)
      sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//'
      exit 0 ;;
    *)
      echo "install.sh: unknown option '$arg' (try --help)" >&2
      exit 2 ;;
  esac
done

# Syntax-check one file without leaving a .pyc next to it — under --link
# that directory is the repo, and a stray cache file is noise in
# `git status`. Compiles to a temp path instead of __pycache__.
py_check() {
  python3 - "$1" <<'PY'
import os, py_compile, sys, tempfile
fd, tmp = tempfile.mkstemp(suffix=".pyc")
os.close(fd)
try:
    py_compile.compile(sys.argv[1], cfile=tmp, doraise=True)
except py_compile.PyCompileError as e:
    print(e.msg.strip(), file=sys.stderr)
    sys.exit(1)
finally:
    os.unlink(tmp)
PY
}

# --check: one command that answers "is what's running what's committed?"
# Under --link that is a tautology and every file reports `linked`; the
# compile pass is the part that still earns its keep there, since a syntax
# error in the repo is live the instant it is saved.
if [[ "$CHECK" == 1 ]]; then
  bad=0
  for rel in "${MANAGED[@]}"; do
    src="$REPO_DIR/$rel"
    dest="$HOME/.claude/$rel"
    if [[ -L "$dest" ]]; then
      target="$(readlink "$dest")"
      if [[ ! -e "$dest" ]]; then
        # Dangling: the repo moved, was renamed, or the file was deleted.
        # The hook fails silently in this state, so it must not read as OK.
        printf '  %-28s BROKEN LINK -> %s (gone)\n' "$rel" "$target"
        bad=1
      elif [[ "$target" == "$src" ]]; then
        printf '  %-28s linked\n' "$rel"
      else
        printf '  %-28s LINKED ELSEWHERE -> %s\n' "$rel" "$target"
        bad=1
      fi
    elif [[ ! -e "$dest" ]]; then
      printf '  %-28s MISSING (not installed)\n' "$rel"
      bad=1
    elif cmp -s "$src" "$dest"; then
      printf '  %-28s identical\n' "$rel"
    else
      printf '  %-28s DRIFTED (installed copy differs from the repo)\n' "$rel"
      bad=1
    fi
  done
  echo
  for rel in "${PY_MANAGED[@]}"; do
    # Compile what actually RUNS, not the repo copy — under --link they
    # are the same file, and under `cp` a drifted install is exactly when
    # you want to know its copy is broken.
    target="$HOME/.claude/$rel"
    [[ -e "$target" ]] || target="$REPO_DIR/$rel"
    if py_check "$target"; then
      printf '  %-28s compiles\n' "$rel"
    else
      printf '  %-28s DOES NOT COMPILE\n' "$rel"
      bad=1
    fi
  done
  echo
  for pair in "${BUILT[@]}"; do
    src="$REPO_DIR/${pair%%:*}"
    bin="$HOME/.claude/${pair##*:}"
    name="${pair##*:}"
    if [[ ! -e "$bin" ]]; then
      printf '  %-28s NOT BUILT\n' "$name"
      bad=1
    elif [[ "$src" -nt "$bin" ]]; then
      # Not fatal for av-status, which rebuilds itself on next use, but
      # still worth surfacing: until something triggers that, the running
      # binary is older than the source it came from.
      printf '  %-28s STALE (source is newer — rebuild)\n' "$name"
      bad=1
    else
      printf '  %-28s built\n' "$name"
    fi
  done
  echo
  if [[ -x "$HOME/.claude/scripts/speaking-badge" ]]; then
    if [[ "$(launchctl list com.claude-speaker.hotkeys 2>/dev/null || true)" == *'"PID"'* ]]; then
      printf '  %-28s running\n' "hotkeys menu-bar agent"
    else
      printf '  %-28s NOT RUNNING (re-run install.sh)\n' "hotkeys menu-bar agent"
      bad=1
    fi
  fi
  if [[ -d "$HOME/.t3/userdata" ]]; then
    if [[ "$(launchctl list com.claude-speaker.t3 2>/dev/null || true)" == *'"PID"'* ]]; then
      printf '  %-28s running\n' "t3-watcher LaunchAgent"
    else
      printf '  %-28s NOT RUNNING (re-run install.sh)\n' "t3-watcher LaunchAgent"
      bad=1
    fi
    if [[ -f "$HOME/.claude/tts-t3-focus.json" ]]; then
      ax_ok="$(python3 -c 'import json, os; d=json.load(open(os.path.expanduser("~/.claude/tts-t3-focus.json"))); print("yes" if d.get("ax_trusted") else "no")' 2>/dev/null || echo "no")"
      if [[ "$ax_ok" == "yes" ]]; then
        printf '  %-28s trusted\n' "t3-code focus (AX)"
      else
        printf '  %-28s NEEDS ACCESSIBILITY (menu bar -> Enable T3 Focus Tracking)\n' "t3-code focus (AX)"
      fi
    fi
    if [[ -f "$HOME/.t3/userdata/themes/claude-speaker.json" ]]; then
      printf '  %-28s installed\n' "t3-code sidebar theme"
    else
      printf '  %-28s MISSING (re-run install.sh)\n' "t3-code sidebar theme"
      bad=1
    fi
    if [[ -d "$HOME/.cursor" ]]; then
      if [[ -f "$HOME/.cursor/skills/claude-speaker/SKILL.md" ]]; then
        printf '  %-28s installed\n' "cursor global skill rule"
      else
        printf '  %-28s MISSING (re-run install.sh)\n' "cursor global skill rule"
        bad=1
      fi
    fi
    echo
  fi
  if [[ "$bad" == 1 ]]; then
    echo "Not clean." >&2
    echo "  DRIFTED  an edit is live that git has never seen. Reconcile it" >&2
    echo "           (git merge-file) BEFORE re-running install.sh, which" >&2
    echo "           overwrites the installed copy." >&2
    echo "  BROKEN / LINKED ELSEWHERE / MISSING  the hook is not running this" >&2
    echo "           repo at all. Re-run install.sh (or --link) to repair." >&2
    echo "  STALE / NOT BUILT  a compiled helper is older than its source." >&2
    echo "           av-status rebuilds itself the next time speech checks" >&2
    echo "           for a call; the badge needs install.sh. Linking cannot" >&2
    echo "           fix these — a .c is never live the way a .py is." >&2
    exit 1
  fi
  echo "Clean — the installed files match the repo, all scripts compile, and"
  echo "the compiled helpers are newer than their sources."
  exit 0
fi

# Never `cp`/`ln` onto an existing destination: if it is already a symlink
# into the repo, `cp` writes THROUGH it onto the source file (or aborts as
# "identical file" under set -e). Removing first makes both paths safe
# regardless of what the previous install left behind.
install_one() {
  local rel="$1"
  local src="$REPO_DIR/$rel"
  local dest="$HOME/.claude/$rel"

  if [[ "$LINK" == 1 ]]; then
    rm -f "$dest"
    ln -s "$src" "$dest"
    return
  fi

  # Copy path only: keep whatever is about to be overwritten. `-f` follows
  # symlinks, so `! -L` is what restricts this to a real second copy.
  if [[ -f "$dest" && ! -L "$dest" ]] && ! cmp -s "$src" "$dest"; then
    local bak="$dest.bak-$(date +%Y%m%d-%H%M%S)"
    cp -p "$dest" "$bak"
    echo "  kept the installed $rel (it differed) at $bak"
  fi
  rm -f "$dest"
  cp "$src" "$dest"
  chmod +x "$dest" 2>/dev/null || true
}

mkdir -p ~/.claude/scripts ~/.claude/commands
for rel in "${MANAGED[@]}"; do
  install_one "$rel"
done
if [[ "$LINK" == 1 ]]; then
  # No chmod here on purpose: it would follow the link and change the
  # repo's own file modes as a side effect. The scripts are committed 755.
  echo "Linked scripts into ~/.claude/scripts and commands into ~/.claude/commands"
else
  echo "Installed scripts to ~/.claude/scripts and commands to ~/.claude/commands"
fi

# Build the mic/camera detector (call suppression). Optional: without it,
# speech simply always plays.
if command -v cc >/dev/null 2>&1; then
  if cc -O2 -o ~/.claude/scripts/av-status "$REPO_DIR/scripts/av-status.c" \
       -framework CoreAudio -framework CoreMediaIO -framework CoreFoundation; then
    echo "Built ~/.claude/scripts/av-status (speech pauses while mic/camera are in use)"
  else
    echo "WARNING: av-status failed to build — speech will play even during calls" >&2
  fi
else
  echo "WARNING: no C compiler (install Xcode Command Line Tools) — speech will play even during calls" >&2
fi

# Build the menu-bar indicator + 0-token global hotkey controller + T3 focus tracker
# as a lightweight .app bundle (ClaudeSpeaker.app) so macOS Accessibility shows a
# clean "Claude Speaker" entry and preserves trust across installs.
if command -v swiftc >/dev/null 2>&1; then
  APP_DIR="$HOME/.claude/scripts/ClaudeSpeaker.app"
  APP_BIN="$APP_DIR/Contents/MacOS/speaking-badge"
  mkdir -p "$APP_DIR/Contents/MacOS"
  cat > "$APP_DIR/Contents/Info.plist" <<'APPPLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleIdentifier</key>
  <string>com.claude-speaker.agent</string>
  <key>CFBundleName</key>
  <string>Claude Speaker</string>
  <key>CFBundleDisplayName</key>
  <string>Claude Speaker</string>
  <key>CFBundleExecutable</key>
  <string>speaking-badge</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleVersion</key>
  <string>1</string>
  <key>CFBundleShortVersionString</key>
  <string>1.0</string>
  <key>LSUIElement</key>
  <true/>
</dict>
</plist>
APPPLIST

  BADGE_OK=0
  if [[ -x "$APP_BIN" && ! "$REPO_DIR/scripts/speaking-badge.swift" -nt "$APP_BIN" ]]; then
    BADGE_OK=1
    echo "Kept existing ~/.claude/scripts/ClaudeSpeaker.app (source unchanged — preserves Accessibility trust)"
  else
    BADGE_TMP="$APP_DIR/Contents/MacOS/speaking-badge.new.$$"
    if swiftc -O -framework AppKit -framework Carbon -framework ApplicationServices -o "$BADGE_TMP" "$REPO_DIR/scripts/speaking-badge.swift"; then
      mv -f "$BADGE_TMP" "$APP_BIN"
      codesign --force --sign - --identifier com.claude-speaker.agent "$APP_DIR" 2>/dev/null || true
      BADGE_OK=1
      echo "Built ~/.claude/scripts/ClaudeSpeaker.app (menu-bar indicator + hotkeys + T3 focus tracker)"
    else
      rm -f "$BADGE_TMP"
      echo "WARNING: speaking-badge failed to build — no menu-bar indicator or global hotkeys" >&2
    fi
  fi

  if [[ "$BADGE_OK" == "1" ]]; then
    ln -snf "$APP_BIN" "$HOME/.claude/scripts/speaking-badge"
    mkdir -p "$HOME/Library/LaunchAgents"
    HK_PLIST="$HOME/Library/LaunchAgents/com.claude-speaker.hotkeys.plist"
    UID_NUM="$(id -u)"
    cat > "$HK_PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.claude-speaker.hotkeys</string>
  <key>ProgramArguments</key>
  <array>
    <string>${HOME}/.claude/scripts/ClaudeSpeaker.app/Contents/MacOS/speaking-badge</string>
    <string>--daemon</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>ProcessType</key>
  <string>Interactive</string>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>ThrottleInterval</key>
  <integer>5</integer>
  <key>StandardErrorPath</key>
  <string>/tmp/claude-speaker-hotkeys.log</string>
  <key>StandardOutPath</key>
  <string>/tmp/claude-speaker-hotkeys.log</string>
</dict>
</plist>
PLIST
    launchctl bootout "gui/$UID_NUM/com.claude-speaker.hotkeys" 2>/dev/null || true
    pkill -f 'speaking-badge' 2>/dev/null || true
    for _ in 1 2 3 4 5 6; do
      pgrep -qf 'speaking-badge' || break
      sleep 0.2
    done
    if launchctl bootstrap "gui/$UID_NUM" "$HK_PLIST" 2>/dev/null; then
      echo "Loaded LaunchAgent com.claude-speaker.hotkeys (0-token hotkeys + T3 focus tracker)"
    else
      echo "WARNING: could not load $HK_PLIST — load it manually with: launchctl bootstrap gui/$UID_NUM $HK_PLIST" >&2
    fi
  fi
else
  echo "WARNING: no swiftc — no menu-bar indicator or global hotkeys (everything else works)" >&2
fi

# Register the hooks in ~/.claude/settings.json (merge, never clobber).
python3 - <<'PY'
import json, os

path = os.path.expanduser("~/.claude/settings.json")
try:
    with open(path) as f:
        settings = json.load(f)
except (OSError, ValueError):
    settings = {}

hooks = settings.setdefault("hooks", {})
changed = False


def register(event, script, entry, matcher=None, label=None):
    """Add one hook, unless an equivalent one is already there.

    Matched on the FULL command AND the matcher, not the script name:
    several hooks share speak-response.py and differ only by flag
    (--ask-open, --ask-close), so a name match would register the first
    and silently skip the rest — and two of them differ only by matcher
    (--ask-close closes an AskUserQuestion and an ExitPlanMode alike), so
    a command-only match would register one tool's and skip the other's.
    """
    global changed
    groups = hooks.setdefault(event, [])
    name = label or script
    if any(h.get("command", "") == entry["command"]
           and (group.get("matcher") or None) == (matcher or None)
           for group in groups for h in group.get("hooks", [])):
        print(f"{name} hook already registered — leaving it as it is")
        return
    group = {"hooks": [entry]}
    if matcher:
        group["matcher"] = matcher
    groups.append(group)
    changed = True
    print(f"{name} hook registered in ~/.claude/settings.json")


cmd = lambda name: "python3 " + os.path.expanduser(f"~/.claude/scripts/{name}")
# Speaks the summary. Async so it never delays the session.
register("Stop", "speak-response.py",
         {"type": "command", "command": cmd("speak-response.py"),
          "timeout": 15, "async": True})
# Catches `rr` and replays a summary without a model turn. Must be
# synchronous: it blocks the prompt (exit 2) so no tokens are spent.
register("UserPromptSubmit", "repeat-hook.py",
         {"type": "command", "command": cmd("repeat-hook.py"), "timeout": 25})
# Colors (and, outside `hold`, announces) a terminal that is blocked on an
# AskUserQuestion. PreToolUse blocks the question from rendering until it
# returns, so it only writes a marker and hands the slow part to a child.
register("PreToolUse", "speak-response.py",
         {"type": "command", "command": cmd("speak-response.py") + " --ask-open",
          "timeout": 10},
         matcher="AskUserQuestion", label="ask-open")
register("PostToolUse", "speak-response.py",
         {"type": "command", "command": cmd("speak-response.py") + " --ask-close",
          "timeout": 10},
         matcher="AskUserQuestion", label="ask-close")
# A plan waiting for approval is the same state as an open question — the
# session has stopped and the next move is yours — so it gets the same
# purple tab and the same click-to-talk, and closes the same way.
register("PreToolUse", "speak-response.py",
         {"type": "command", "command": cmd("speak-response.py") + " --plan-open",
          "timeout": 10},
         matcher="ExitPlanMode", label="plan-open")
register("PostToolUse", "speak-response.py",
         {"type": "command", "command": cmd("speak-response.py") + " --ask-close",
          "timeout": 10},
         matcher="ExitPlanMode", label="plan-close")

if changed:
    with open(path, "w") as f:
        json.dump(settings, f, indent=2)
        f.write("\n")
PY

# Teach Claude the spoken-summary convention (skip if already present).
CLAUDE_MD=~/.claude/CLAUDE.md
touch "$CLAUDE_MD"
if grep -qF "## Spoken Summary (TTS)" "$CLAUDE_MD"; then
  echo "Spoken-summary convention already in ~/.claude/CLAUDE.md"
else
  cat "$REPO_DIR/claude-md-snippet.md" >> "$CLAUDE_MD"
  echo "Spoken-summary convention appended to ~/.claude/CLAUDE.md"
fi

# --- Optional: Cursor hooks + rule (~/.cursor) ---
if [[ -d "$HOME/.cursor" ]]; then
  python3 - <<'PY'
import json, os

path = os.path.expanduser("~/.cursor/hooks.json")
base = "python3 " + os.path.expanduser("~/.claude/scripts/cursor-hook.py")
try:
    with open(path) as f:
        cfg = json.load(f)
    if not isinstance(cfg, dict):
        cfg = {}
except (OSError, ValueError):
    cfg = {}

cfg.setdefault("version", 1)
hooks = cfg.setdefault("hooks", {})
changed = False

desired = [
    ("beforeSubmitPrompt", base, 20),
    ("afterAgentResponse", f"{base} --after-response", 10),
    ("stop", f"{base} --stop", 15),
]
for event, cmd, timeout in desired:
    entries = hooks.setdefault(event, [])
    found = False
    for entry in entries:
        if isinstance(entry, dict) and "cursor-hook.py" in str(entry.get("command", "")):
            if entry.get("command") != cmd:
                entry["command"] = cmd
                entry.setdefault("timeout", timeout)
                changed = True
            found = True
            break
    if not found:
        entries.append({"command": cmd, "timeout": timeout})
        changed = True

if changed:
    with open(path, "w") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")
    print("Cursor hooks (beforeSubmitPrompt, afterAgentResponse, stop) registered in ~/.cursor/hooks.json")
else:
    print("Cursor hooks already registered — leaving them as they are")
PY

  mkdir -p "$HOME/.cursor/rules"
  CURSOR_RULE="$HOME/.cursor/rules/claude-speaker.mdc"
  if [[ ! -f "$CURSOR_RULE" ]]; then
    {
      printf -- "---\ndescription: Spoken one-line summary convention for claude-speaker\nalwaysApply: true\n---\n"
      cat "$REPO_DIR/claude-md-snippet.md"
    } > "$CURSOR_RULE"
    echo "Installed Cursor spoken-summary rule at $CURSOR_RULE"
  else
    echo "Cursor spoken-summary rule already present at $CURSOR_RULE"
  fi

  # T3 Code's embedded Cursor SDK restricts LocalCursorRulesService to workspace roots
  # (stripping ~/.cursor/rules/*.mdc), but promotes user-global skills with `alwaysApply: true`
  # in ~/.cursor/skills/<name>/SKILL.md to global always-applied rules across every workspace.
  mkdir -p "$HOME/.cursor/skills/claude-speaker"
  CURSOR_SKILL_RULE="$HOME/.cursor/skills/claude-speaker/SKILL.md"
  if [[ ! -f "$CURSOR_SKILL_RULE" ]]; then
    {
      printf -- "---\nname: claude-speaker\ndescription: Spoken one-line summary convention for claude-speaker\nalwaysApply: true\n---\n"
      cat "$REPO_DIR/claude-md-snippet.md"
    } > "$CURSOR_SKILL_RULE"
    echo "Installed Cursor global always-apply skill rule at $CURSOR_SKILL_RULE"
  else
    echo "Cursor global always-apply skill rule already present at $CURSOR_SKILL_RULE"
  fi
fi

# --- Optional: Codex spoken-summary convention (~/.codex/AGENTS.md) ---
if [[ -d "$HOME/.codex" ]]; then
  CODEX_MD="$HOME/.codex/AGENTS.md"
  touch "$CODEX_MD"
  if grep -qF "## Spoken Summary (TTS)" "$CODEX_MD"; then
    echo "Spoken-summary convention already in ~/.codex/AGENTS.md"
  else
    cat "$REPO_DIR/claude-md-snippet.md" >> "$CODEX_MD"
    echo "Spoken-summary convention appended to ~/.codex/AGENTS.md"
  fi
fi

# --- Optional: Antigravity / Gemini hooks (~/.gemini) ---
if [[ -d "$HOME/.gemini" || -d "$HOME/.t3/userdata/providers/antigravity" ]]; then
  mkdir -p "$HOME/.gemini/config"
  python3 - <<'PY'
import json, os

path = os.path.expanduser("~/.gemini/config/hooks.json")
cmd = "python3 " + os.path.expanduser("~/.claude/scripts/agy-hook.py")
try:
    with open(path) as f:
        cfg = json.load(f)
    if not isinstance(cfg, dict):
        cfg = {}
except (OSError, ValueError):
    cfg = {}

desired = {
    "PreInvocation": [
        {"type": "command", "command": f"{cmd} --repeat", "timeout": 25},
    ],
    "PreToolUse": [
        {
            "matcher": "ask_question",
            "hooks": [{"type": "command", "command": f"{cmd} --ask-open", "timeout": 10}],
        },
        {
            "matcher": "exit_plan_mode",
            "hooks": [{"type": "command", "command": f"{cmd} --plan-open", "timeout": 10}],
        },
    ],
    "PostToolUse": [
        {
            "matcher": "ask_question|exit_plan_mode",
            "hooks": [{"type": "command", "command": f"{cmd} --ask-close", "timeout": 10}],
        },
    ],
    "Stop": [
        {"type": "command", "command": f"{cmd} --stop", "timeout": 10},
    ],
}

if cfg.get("claude-speaker") != desired:
    cfg["claude-speaker"] = desired
    with open(path, "w") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")
    print("Antigravity/Gemini hooks registered in ~/.gemini/config/hooks.json")
else:
    print("Antigravity/Gemini hooks already registered — leaving them as they are")
PY

  GEMINI_MD="$HOME/.gemini/GEMINI.md"
  touch "$GEMINI_MD"
  if grep -qF "## Spoken Summary (TTS)" "$GEMINI_MD"; then
    echo "Spoken-summary convention already in ~/.gemini/GEMINI.md"
  else
    cat "$REPO_DIR/claude-md-snippet.md" >> "$GEMINI_MD"
    echo "Spoken-summary convention appended to ~/.gemini/GEMINI.md"
  fi

  # Link T3's per-profile Antigravity config dirs to ~/.gemini/{config/hooks.json,GEMINI.md}
  if [[ -d "$HOME/.t3/userdata/providers/antigravity" ]]; then
    for cfg_dir in "$HOME/.t3/userdata/providers/antigravity"/*/config; do
      [[ -d "$cfg_dir" ]] || continue
      if [[ ! -e "$cfg_dir/hooks.json" && ! -L "$cfg_dir/hooks.json" ]]; then
        ln -s "$HOME/.gemini/config/hooks.json" "$cfg_dir/hooks.json"
        echo "Linked $cfg_dir/hooks.json -> ~/.gemini/config/hooks.json"
      fi
      if [[ ! -e "$cfg_dir/GEMINI.md" && ! -L "$cfg_dir/GEMINI.md" ]]; then
        ln -s "$HOME/.gemini/GEMINI.md" "$cfg_dir/GEMINI.md"
        echo "Linked $cfg_dir/GEMINI.md -> ~/.gemini/GEMINI.md"
      fi
    done
  fi
fi

# --- Optional: T3 Code watcher + live sidebar theme (~/.t3/userdata) ---
if [[ -d "$HOME/.t3/userdata" ]]; then
  # 1. Seed the claude-speaker theme file (never clobber active CSS).
  mkdir -p "$HOME/.t3/userdata/themes"
  T3_THEME="$HOME/.t3/userdata/themes/claude-speaker.json"
  if [[ ! -f "$T3_THEME" ]]; then
    cat > "$T3_THEME" <<'JSON'
{
  "version": 1,
  "name": "Claude Speaker",
  "appearance": "dark",
  "colors": {
    "update": "#38bdf8"
  },
  "css": ""
}
JSON
    echo "Installed T3 Code theme at $T3_THEME"
  else
    echo "T3 Code theme already present at $T3_THEME"
  fi

  python3 - <<'PY'
import datetime, json, os

path = os.path.expanduser("~/.t3/userdata/settings.json")
try:
    with open(path) as f:
        cfg = json.load(f)
    if not isinstance(cfg, dict):
        cfg = {}
except (OSError, ValueError):
    cfg = {}

cur = cfg.get("defaultTheme")
if not cur:
    cfg["defaultTheme"] = "claude-speaker"
    cfg["defaultThemeSetAt"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    with open(path, "w") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")
    print("Activated 'Claude Speaker' theme in ~/.t3/userdata/settings.json")
elif cur == "claude-speaker":
    print("T3 Code 'Claude Speaker' theme already active")
else:
    print(f"T3 Code theme is '{cur}' — select 'Claude Speaker' in T3 Settings for live sidebar row tints")
PY

  # 2. Install & load the T3 watcher LaunchAgent (zero-CPU idle poll of statev2.sqlite).
  mkdir -p "$HOME/Library/LaunchAgents"
  # Prefer stable system Python over any active virtualenv so the LaunchAgent
  # never breaks when a temporary venv is removed.
  PYTHON3_BIN=""
  for cand in /usr/bin/python3 /opt/homebrew/bin/python3 /usr/local/bin/python3; do
    if [[ -x "$cand" ]]; then
      PYTHON3_BIN="$cand"
      break
    fi
  done
  [[ -n "$PYTHON3_BIN" ]] || PYTHON3_BIN="$(command -v python3 || echo /usr/bin/python3)"
  T3_PLIST="$HOME/Library/LaunchAgents/com.claude-speaker.t3.plist"
  UID_NUM="$(id -u)"

  cat > "$T3_PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.claude-speaker.t3</string>
  <key>ProgramArguments</key>
  <array>
    <string>${PYTHON3_BIN}</string>
    <string>${HOME}/.claude/scripts/t3-watcher.py</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>ProcessType</key>
  <string>Interactive</string>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>ThrottleInterval</key>
  <integer>5</integer>
  <key>StandardErrorPath</key>
  <string>/tmp/claude-speaker-t3.log</string>
  <key>StandardOutPath</key>
  <string>/tmp/claude-speaker-t3.log</string>
</dict>
</plist>
PLIST

  launchctl bootout "gui/$UID_NUM/com.claude-speaker.t3" 2>/dev/null || true
  # Let the old watcher finish releasing its flock before bootstrapping.
  for _ in 1 2 3 4 5 6; do
    pgrep -qf 't3-watcher\.py' || break
    sleep 0.25
  done
  if launchctl bootstrap "gui/$UID_NUM" "$T3_PLIST" 2>/dev/null; then
    echo "Loaded LaunchAgent com.claude-speaker.t3 (watches T3 Code turns across all providers)"
  else
    echo "WARNING: could not load $T3_PLIST — load it manually with: launchctl bootstrap gui/$UID_NUM $T3_PLIST" >&2
  fi
fi

echo
if [[ "$LINK" == 1 ]]; then
  echo "Linked install: the hooks now run this working tree directly, from"
  echo "  $REPO_DIR"
  echo "Move or rename it and the hooks break silently — \`./install.sh --check\`"
  echo "reports that. Edits are live on the next hook invocation, but a running"
  echo "watcher holds its old code until the queue clears."
  echo
fi
echo "Done. Restart your Claude Code sessions (or open /hooks once in each) to activate."
if [[ "$LINK" != 1 && ! -f "$HOME/.claude/tts-state.json" ]]; then
  say "Claude can talk now."
fi
