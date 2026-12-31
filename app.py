"""
Claude Code IDE — Main Application
===================================
A local web IDE that wraps Claude Code's CLI with project
and session management. Runs on localhost, serves a browser
UI with an interactive terminal powered by xterm.js.

Usage:
    python app.py
    Then open http://localhost:5000 in your browser.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from flask import Flask, render_template, request, jsonify, send_from_directory, Response
from flask_socketio import SocketIO, emit

# ─── Admin Elevation (Windows) ──────────────────────────────────────────────

def _is_admin():
    """Check if the current process is running with admin privileges."""
    if sys.platform != "win32":
        return os.geteuid() == 0  # Unix: check root
    try:
        import ctypes
        return ctypes.windll.shell32.IsUserAnAdmin() != 0
    except Exception:
        return False


def _relaunch_as_admin():
    """Relaunch this script with admin privileges via UAC prompt."""
    if sys.platform != "win32":
        print("ERROR: Not running as root. Please relaunch with sudo.")
        sys.exit(1)
    try:
        import ctypes
        # ShellExecuteW with "runas" verb triggers UAC elevation
        params = " ".join([f'"{arg}"' for arg in sys.argv])
        result = ctypes.windll.shell32.ShellExecuteW(
            None,           # hwnd
            "runas",        # lpOperation — triggers UAC
            sys.executable, # lpFile — python.exe
            params,         # lpParameters — this script + args
            None,           # lpDirectory
            1               # nShowCmd — SW_SHOWNORMAL
        )
        if result <= 32:
            print("ERROR: UAC elevation was denied or failed.")
            sys.exit(1)
        sys.exit(0)  # Exit the non-elevated instance
    except Exception as e:
        print(f"ERROR: Failed to relaunch as admin: {e}")
        print("Please right-click your terminal and 'Run as Administrator'.")
        sys.exit(1)


# Auto-elevate on startup
if not _is_admin():
    print("Not running as admin — requesting elevation...")
    _relaunch_as_admin()

# ─── Configuration ──────────────────────────────────────────────────────────

BASE_DIR = Path(__file__).parent
DATA_DIR = Path(os.getenv("CLAUDE_IDE_DATA", BASE_DIR / "data"))
PROJECTS_DIR = DATA_DIR / "projects"
PROJECTS_DIR.mkdir(parents=True, exist_ok=True)
ARCHIVED_DIR = DATA_DIR / "archived_projects"

# Default shell and Claude Code command
if sys.platform == "win32":
    DEFAULT_SHELL = os.getenv("CLAUDE_IDE_SHELL", "powershell.exe")
    CLAUDE_CMD = os.getenv("CLAUDE_IDE_CMD", "claude")
else:
    DEFAULT_SHELL = os.getenv("CLAUDE_IDE_SHELL", "/bin/bash")
    CLAUDE_CMD = os.getenv("CLAUDE_IDE_CMD", "claude")

# ─── Flask App ──────────────────────────────────────────────────────────────

app = Flask(__name__)
# Re-read templates/index.html on change. Without this Flask caches the template
# until restart while app.js is served fresh from disk, so a frontend change that
# adds elements can leave the live page running new JS against old HTML.
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.config["SECRET_KEY"] = os.getenv("CLAUDE_IDE_SECRET", "claude-code-ide-dev-key")
socketio = SocketIO(app, cors_allowed_origins="*", async_mode="threading")

# Track active terminal sessions: sid -> session_info
active_terminals = {}


# ─── Terminal Management ────────────────────────────────────────────────────

# ── Billing slots ──
#
# Two generic slots, edited in Settings > Billing accounts:
#   primary   (account name "Default")   - every new tab starts here. No key
#             = the user's normal Claude Code login (claude.ai subscription);
#             a key = ANTHROPIC_API_KEY.
#   secondary (account name "Secondary") - offered by the per-tab toggle only
#             once it has an API key.
# settings.json keeps only {label, api_key_file, key_hint} per slot. Keys
# pasted in Settings are written to KEYS_DIR (outside data/, which may be
# mirrored to a backup repo) and never returned by the API.
PRIMARY_ACCOUNT = "Default"
SECONDARY_ACCOUNT = "Secondary"
BILLING_SLOTS = {PRIMARY_ACCOUNT: "primary", SECONDARY_ACCOUNT: "secondary"}
KEYS_DIR = Path.home() / ".claude-ide" / "keys"


def _read_key_file(path):
    if not path:
        return ""
    try:
        return Path(path).expanduser().read_text(encoding="utf-8").strip()
    except OSError as e:
        print(f"[IDE] Cannot read API key file {path}: {e}")
        return ""


def _slot_key(account_name, settings=None):
    """API key for a billing slot ("" = none / the Claude login)."""
    slot = BILLING_SLOTS.get(account_name or PRIMARY_ACCOUNT)
    if not slot:
        return ""
    cfg = (settings or load_settings()).get("billing", {}).get(slot, {})
    return _read_key_file(cfg.get("api_key_file"))


def _store_slot_key(slot, key):
    """Write a pasted key to KEYS_DIR/<slot>.key, readable only by this user."""
    KEYS_DIR.mkdir(parents=True, exist_ok=True)
    path = KEYS_DIR / f"{slot}.key"
    path.write_text(key, encoding="utf-8")
    if os.name == "nt":
        user = os.environ.get("USERNAME", "")
        if user:
            subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r",
                            f"{user}:F", "SYSTEM:F", "Administrators:F"],
                           capture_output=True)
    else:
        os.chmod(path, 0o600)
    return str(path)


def _account_available(account_name):
    """False when the secondary slot is chosen but has no key - spawning
    then would silently bill the primary login instead."""
    if account_name == SECONDARY_ACCOUNT:
        return bool(_slot_key(SECONDARY_ACCOUNT))
    return True


def _account_env(account_name):
    """Resolve an account name to the env overrides that select it.

    "Default" / "Secondary" are the two billing slots above. Other names are
    legacy entries in settings.json "accounts": [{name, config_dir, api_key,
    api_key_file}] - a config dir makes Claude Code use that directory's
    credentials (CLAUDE_CONFIG_DIR, logged in separately via /login); a key
    sets ANTHROPIC_API_KEY. Kept so sessions created under them still resume.
    """
    if not account_name or account_name in BILLING_SLOTS:
        key = _slot_key(account_name or PRIMARY_ACCOUNT)
        if not key:
            return {}
        _ensure_api_key_approved(key)
        return {"ANTHROPIC_API_KEY": key}
    for acct in load_settings().get("accounts", []):
        if acct.get("name") == account_name:
            env = {}
            if acct.get("config_dir"):
                env["CLAUDE_CONFIG_DIR"] = acct["config_dir"]
            key = acct.get("api_key") or ""
            if not key and acct.get("api_key_file"):
                try:
                    key = Path(acct["api_key_file"]).expanduser().read_text(encoding="utf-8").strip()
                except OSError as e:
                    print(f"[IDE] Account '{account_name}': cannot read api_key_file ({e})")
            if key:
                env["ANTHROPIC_API_KEY"] = key
                _ensure_api_key_approved(key, acct.get("config_dir"))
            return env
    print(f"[IDE] Unknown account '{account_name}' - spawning with default identity")
    return {}


def _ensure_api_key_approved(key, config_dir=None):
    """Pre-approve an env API key in Claude Code's global config.

    When ANTHROPIC_API_KEY is set and the config dir also holds a claude.ai
    login, interactive Claude Code asks once whether to use the key, with
    "No" pre-selected - one stray Enter would bill the session to the
    subscription instead. Claude Code records the answer by the key's last
    20 characters in customApiKeyResponses.approved; adding it here skips the
    prompt. Writes only when the key is missing (Claude Code rewrites this
    file constantly, so keep writes rare), atomically via a temp file.
    """
    cfg = (Path(config_dir) / ".claude.json") if config_dir else (Path.home() / ".claude.json")
    tail = key[-20:]
    try:
        data = json.loads(cfg.read_text(encoding="utf-8")) if cfg.exists() else {}
        resp = data.setdefault("customApiKeyResponses", {"approved": [], "rejected": []})
        approved = resp.setdefault("approved", [])
        rejected = resp.setdefault("rejected", [])
        if tail in approved and tail not in rejected:
            return
        if tail not in approved:
            approved.append(tail)
        if tail in rejected:
            rejected.remove(tail)
        tmp = cfg.with_suffix(".json.ide-tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, cfg)
        print(f"[IDE] Pre-approved API key ...{key[-4:]} in {cfg}")
    except (OSError, ValueError) as e:
        print(f"[IDE] Could not pre-approve API key in {cfg}: {e}")


def _spawn_terminal(sid, project_path=None, cmd=None, claude_session_id=None, term_id=None, account=None):
    """
    Spawn a Claude Code process in a PTY and wire it to the WebSocket.

    On Windows, uses pywinpty. On Unix, uses pty module.
    Falls back to subprocess if PTY is unavailable.

    Terminals are keyed by term_id (not socket sid) so one browser page can
    hold several concurrent sessions; the owning sid is stored for routing
    output and for cleanup on disconnect. Returns the term_id, or None.
    """
    import threading

    term_id = term_id or uuid.uuid4().hex

    # A tab id being reused while its previous terminal entry still exists
    # (e.g. the old process was orphaned by a reconnect, or exited without
    # cleanup) must not overwrite that entry - the old PTY would keep
    # emitting output under this id (two sessions interleaved in one tab)
    # and its session record would be lost. Kill and save the old one first.
    if term_id in active_terminals:
        old = _kill_terminal(term_id)
        if old:
            save_session(old, old.get("project"))
            print(f"[IDE] Terminal id {term_id} reused - previous session saved before respawn")

    cwd = project_path or str(Path.home())
    cmd = cmd or CLAUDE_CMD

    # Make sure the project's CLAUDE.md carries the Project Context Log
    # section before Claude Code starts (it reads CLAUDE.md at startup) -
    # retrofits projects created before the section existed.
    if project_path:
        _ensure_claude_md_context(project_path)

    env = {**os.environ, "TERM": "xterm-256color", **_account_env(account)}

    # Session recording buffer
    session_record = {
        "id": f"sess_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}",
        "created": datetime.now().isoformat(),
        "working_directory": cwd,
        "project": None,
        "claude_session_id": claude_session_id,
        "account": account or "Default",
        "raw_output": [],
        "raw_input": [],
    }

    def record_output(data):
        """Append PTY output to the session buffer, keeping only the most
        recent MAX_RAW_CHARS. Claude Code's TUI redraws constantly, so an
        unbounded buffer on a long-running session grows to hundreds of MB -
        which then gets saved to disk and chokes session listing/viewing."""
        MAX_RAW_CHARS = 10_000_000
        buf = session_record["raw_output"]
        buf.append(data)
        session_record["raw_len"] = session_record.get("raw_len", 0) + len(data)
        if session_record["raw_len"] > MAX_RAW_CHARS:
            target = MAX_RAW_CHARS * 9 // 10
            while buf and session_record["raw_len"] > target:
                session_record["raw_len"] -= len(buf[0])
                del buf[0]

    if sys.platform == "win32":
        try:
            from winpty import PtyProcess
            # Spawn Claude Code in a Windows PTY
            proc = PtyProcess.spawn(cmd, cwd=cwd, env=env)

            def read_output():
                """Read PTY output and send to browser via WebSocket."""
                try:
                    while proc.isalive():
                        try:
                            data = proc.read(4096)
                            if data:
                                record_output(data)
                                # Look up the CURRENT owner - reattach after a page
                                # refresh rebinds the terminal to a new socket
                                dest = _current_sid(term_id)
                                if dest:
                                    socketio.emit("terminal_output", {"terminal_id": term_id, "data": data}, to=dest)
                        except EOFError:
                            break
                        except Exception:
                            time.sleep(0.05)
                except Exception:
                    pass
                finally:
                    dest = _current_sid(term_id)
                    if dest:
                        socketio.emit("terminal_exit", {"terminal_id": term_id, "code": 0}, to=dest)
                    _finalize_exited_terminal(term_id, session_record)

            thread = threading.Thread(target=read_output, daemon=True)
            active_terminals[term_id] = {
                "proc": proc,
                "thread": thread,
                "record": session_record,
                "type": "winpty",
                "sid": sid,
            }
            thread.start()
            return term_id

        except ImportError:
            # pywinpty not available, fall back to subprocess
            pass

    # Unix PTY or fallback subprocess approach
    try:
        import pty
        import select
        import subprocess

        master_fd, slave_fd = pty.openpty()
        proc = subprocess.Popen(
            cmd if isinstance(cmd, list) else cmd.split(),
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            cwd=cwd,
            env=env,
        )
        os.close(slave_fd)

        def read_output():
            try:
                while proc.poll() is None:
                    r, _, _ = select.select([master_fd], [], [], 0.1)
                    if r:
                        data = os.read(master_fd, 4096).decode("utf-8", errors="replace")
                        if data:
                            record_output(data)
                            dest = _current_sid(term_id)
                            if dest:
                                socketio.emit("terminal_output", {"terminal_id": term_id, "data": data}, to=dest)
            except (OSError, ValueError):
                pass
            finally:
                os.close(master_fd)
                dest = _current_sid(term_id)
                if dest:
                    socketio.emit("terminal_exit", {"terminal_id": term_id, "code": proc.returncode or 0}, to=dest)
                _finalize_exited_terminal(term_id, session_record)

        thread = threading.Thread(target=read_output, daemon=True)
        active_terminals[term_id] = {
            "proc": proc,
            "master_fd": master_fd,
            "thread": thread,
            "record": session_record,
            "type": "pty",
            "sid": sid,
        }
        thread.start()
        return term_id

    except (ImportError, OSError):
        # No PTY available — use basic subprocess
        import subprocess

        proc = subprocess.Popen(
            cmd if isinstance(cmd, list) else cmd.split(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            cwd=cwd,
            env=env,
        )

        def read_output():
            try:
                for line in iter(proc.stdout.readline, b""):
                    data = line.decode("utf-8", errors="replace")
                    record_output(data)
                    dest = _current_sid(term_id)
                    if dest:
                        socketio.emit("terminal_output", {"terminal_id": term_id, "data": data}, to=dest)
            except Exception:
                pass
            finally:
                dest = _current_sid(term_id)
                if dest:
                    socketio.emit("terminal_exit", {"terminal_id": term_id, "code": proc.returncode or 0}, to=dest)
                _finalize_exited_terminal(term_id, session_record)

        thread = threading.Thread(target=read_output, daemon=True)
        active_terminals[term_id] = {
            "proc": proc,
            "thread": thread,
            "record": session_record,
            "type": "subprocess",
            "sid": sid,
        }
        thread.start()
        return term_id


def _current_sid(term_id):
    """The socket currently attached to a terminal (None while orphaned)."""
    info = active_terminals.get(term_id)
    return info.get("sid") if info else None


def _terminal_ids_for_sid(sid):
    """All terminal ids owned by a socket connection."""
    return [tid for tid, info in list(active_terminals.items()) if info.get("sid") == sid]


def _resolve_terminal_id(sid, data, allow_orphaned=False):
    """Find the terminal a client event refers to.

    Prefers an explicit terminal_id (validated against ownership); falls back
    to the connection's only terminal so an older cached frontend that sends
    no id keeps working in single-session mode.

    allow_orphaned lets stop/discard target a terminal whose sid is None
    (orphaned by a reconnect the client has not reattached yet) - otherwise
    a Stop & Save right after a network blip would silently do nothing.
    """
    tid = (data or {}).get("terminal_id")
    if tid:
        info = active_terminals.get(tid)
        if not info:
            return None
        owner = info.get("sid")
        if owner == sid or (allow_orphaned and owner is None):
            return tid
        return None
    owned = _terminal_ids_for_sid(sid)
    return owned[0] if len(owned) == 1 else None


def _write_to_terminal(term_id, data):
    """Send keyboard input to the terminal process."""
    info = active_terminals.get(term_id)
    if not info:
        return

    # Record input
    info["record"]["raw_input"].append(data)

    if info["type"] == "winpty":
        info["proc"].write(data)
    elif info["type"] == "pty":
        os.write(info["master_fd"], data.encode("utf-8"))
    elif info["type"] == "subprocess":
        if info["proc"].stdin:
            info["proc"].stdin.write(data.encode("utf-8"))
            info["proc"].stdin.flush()


def _kill_terminal(term_id):
    """Terminate the terminal process and return the session record."""
    info = active_terminals.pop(term_id, None)
    if not info:
        return None

    timer = info.pop("orphan_timer", None)
    if timer:
        timer.cancel()

    record = info["record"]
    record["ended"] = datetime.now().isoformat()

    try:
        if info["type"] == "winpty":
            info["proc"].close()
        elif info["type"] == "pty":
            info["proc"].terminate()
        elif info["type"] == "subprocess":
            info["proc"].terminate()
    except Exception:
        pass

    return record


def _finalize_exited_terminal(term_id, session_record):
    """The terminal process ended on its own - save the session and clean up.

    Called from the PTY reader thread's finally block. Stop/discard/reap all
    pop the entry via _kill_terminal BEFORE the process dies, so the identity
    check makes this a no-op for those paths. It only fires for a natural
    exit (user typed /exit, Claude crashed). Without it the entry stayed in
    active_terminals forever: the session was never saved, resuming it was
    refused as "already open", and starting a new session in the same tab
    overwrote (lost) the record.
    """
    info = active_terminals.get(term_id)
    if not info or info.get("record") is not session_record:
        return
    active_terminals.pop(term_id, None)
    timer = info.pop("orphan_timer", None)
    if timer:
        timer.cancel()
    record = info["record"]
    record["ended"] = datetime.now().isoformat()
    try:
        filepath = save_session(record, record.get("project"))
        print(f"[IDE] Terminal {term_id} exited on its own - session saved to {filepath}")
    except Exception as e:
        print(f"[IDE] Terminal {term_id} exited but saving failed: {e}")
        return
    dest = info.get("sid")
    if dest:
        socketio.emit("session_saved",
                      {"terminal_id": term_id, "filepath": filepath, "id": record["id"]},
                      to=dest)


# ─── Session Persistence ───────────────────────────────────────────────────

def _project_for_workdir(working_directory):
    """Return the project folder name whose working_directory matches, or None."""
    if not working_directory:
        return None
    target = os.path.normcase(os.path.normpath(working_directory)).rstrip("\\/")
    for d in PROJECTS_DIR.iterdir():
        if not d.is_dir():
            continue
        meta = _read_project_meta(d.name)
        if meta is None:
            continue
        wd = meta.get("working_directory", "")
        if not wd:
            continue
        if os.path.normcase(os.path.normpath(wd)).rstrip("\\/") == target:
            return d.name
    return None


def save_session(record, project_name=None):
    """Save a session record to disk.

    The destination project is determined by the session's working_directory
    when it matches a project, regardless of what the UI passed in. This
    prevents sessions from being filed under whichever project happened to
    be selected in the sidebar at save time.
    """
    correct = _project_for_workdir(record.get("working_directory", ""))
    if correct and correct != project_name:
        print(f"[IDE] save_session: routing to '{correct}' based on working_directory (UI passed '{project_name}')")
        project_name = correct
    if project_name:
        session_dir = PROJECTS_DIR / project_name / "sessions"
    else:
        session_dir = DATA_DIR / "unsorted_sessions"
    session_dir.mkdir(parents=True, exist_ok=True)

    filepath = session_dir / f"{record['id']}.json"

    # Cap the stored transcript - list_sessions() json.loads every session
    # file in the project, so one oversized record makes the whole sidebar
    # (and the transcript viewer) unusably slow.
    raw_transcript = "".join(record.get("raw_output", []))
    MAX_SAVED_CHARS = 5_000_000
    if len(raw_transcript) > MAX_SAVED_CHARS:
        raw_transcript = ("[...earlier output trimmed at save...]\r\n"
                          + raw_transcript[-MAX_SAVED_CHARS:])

    # Build a clean record for storage
    save_data = {
        "id": record["id"],
        "project": project_name,
        "claude_session_id": record.get("claude_session_id", ""),
        "created": record["created"],
        "ended": record.get("ended", datetime.now().isoformat()),
        "working_directory": record.get("working_directory", ""),
        "summary": record.get("summary", ""),
        "tags": record.get("tags", []),
        "cols": record.get("cols"),
        "rows": record.get("rows"),
        "account": record.get("account", "Default"),
        "raw_transcript": raw_transcript,
    }

    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(save_data, f, indent=2, ensure_ascii=False)

    return str(filepath)


def _clean_transcript(raw_text, cols=None, rows=None):
    """Render raw PTY output through a virtual terminal to get readable text.

    The virtual screen MUST be at least as wide as the terminal that produced
    the output - anything narrower clips every screen row at the boundary and
    wraps the remainder into shredded fragments. Sessions record their actual
    size on resize; older records without one get a generous default (wider
    than the real terminal is harmless, the excess is stripped as trailing
    whitespace).
    """
    import pyte

    # pyte is pure Python - feeding it tens of MB takes minutes and GBs of
    # RAM, and the request never returns. Replay only the most recent output;
    # older saved sessions (pre-cap) can far exceed this.
    MAX_CLEAN_CHARS = 2_000_000
    if len(raw_text) > MAX_CLEAN_CHARS:
        raw_text = raw_text[-MAX_CLEAN_CHARS:]

    width = int(cols) if cols else 240
    height = int(rows) if rows else 50

    screen = pyte.HistoryScreen(width, height, history=100000)
    stream = pyte.Stream(screen)
    stream.feed(raw_text)

    # Collect scrollback history + current screen
    lines = []
    for hist_line in screen.history.top:
        chars = ''
        for col in range(width):
            if col in hist_line:
                chars += hist_line[col].data
            else:
                chars += ' '
        lines.append(chars.rstrip())

    for row in screen.display:
        lines.append(row.rstrip())

    # TUI apps redraw the same content frame after frame - drop consecutive
    # identical non-blank lines so the transcript reads as prose, not frames
    deduped = []
    for line in lines:
        if deduped and line and line == deduped[-1]:
            continue
        deduped.append(line)

    text = '\n'.join(deduped)

    # Collapse excessive blank lines
    text = re.compile(r'\n{4,}').sub('\n\n\n', text)

    return text.strip()


def load_session(project_name, session_id):
    """Load a saved session."""
    filepath = PROJECTS_DIR / project_name / "sessions" / f"{session_id}.json"
    if not filepath.exists():
        return None
    with open(filepath, "r", encoding="utf-8") as f:
        return json.load(f)


def list_sessions(project_name):
    """List all sessions for a project."""
    session_dir = PROJECTS_DIR / project_name / "sessions"
    if not session_dir.exists():
        return []

    sessions = []
    for fp in session_dir.glob("*.json"):
        try:
            with open(fp, "r", encoding="utf-8") as f:
                data = json.load(f)
                sessions.append({
                    "id": data["id"],
                    "created": data["created"],
                    "ended": data.get("ended", ""),
                    "summary": data.get("summary", ""),
                    "tags": data.get("tags", []),
                    "claude_session_id": data.get("claude_session_id", ""),
                    "working_directory": data.get("working_directory", ""),
                    "account": data.get("account", "Default"),
                })
        except Exception:
            continue
    # Newest SAVE first - a long-running session saved just now should top
    # the list even though it was created hours ago
    sessions.sort(key=lambda s: s.get("ended") or s.get("created") or "", reverse=True)
    return sessions


# ─── Project Management ────────────────────────────────────────────────────

def _safe_project_name(name):
    """Reject names that could escape the projects directory."""
    return bool(name) and "/" not in name and "\\" not in name and ".." not in name


def _read_project_meta(name, base_dir=None):
    """Read a project's metadata. Returns None if missing or unreadable."""
    meta_path = (base_dir or PROJECTS_DIR) / name / "project.json"
    if not meta_path.exists():
        return None
    try:
        with open(meta_path, encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[IDE] Failed to read {meta_path}: {e}")
        return None


def _write_project_meta(name, meta):
    """Write a project's metadata."""
    with open(PROJECTS_DIR / name / "project.json", "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2, ensure_ascii=False)


def list_projects():
    """List all projects."""
    projects = []
    for d in sorted(PROJECTS_DIR.iterdir()):
        if d.is_dir():
            meta = _read_project_meta(d.name) or {}

            sessions_dir = d / "sessions"
            session_files = list(sessions_dir.glob("*.json")) if sessions_dir.exists() else []
            session_count = len(session_files)
            last_session_mtime = max((f.stat().st_mtime for f in session_files), default=0.0)

            projects.append({
                "name": d.name,
                "display_name": meta.get("display_name", d.name),
                "created": meta.get("created", ""),
                "description": meta.get("description", ""),
                "pinned": meta.get("pinned", False),
                "work_related": meta.get("work_related", False),
                "urls": meta.get("urls", []),
                "session_count": session_count,
                "last_session_mtime": last_session_mtime,
            })
    # Pinned first, then projects with most recent sessions on top, then name.
    projects.sort(key=lambda p: (not p["pinned"], -p["last_session_mtime"], p["name"].lower()))
    return projects


# Claude Code loads every CLAUDE.md in the folders above a session's working
# folder, so a project rooted at the home folder (or above it: C:\Users, C:\)
# pushes its CLAUDE.md into every other project. That happened once: a
# hand-made "System Maintenance" project pointed at C:\Users\gregg from
# 2026-08-24 until it was moved on 2026-12-31. Refuse such folders as a
# project's working folder, and never write a CLAUDE.md there.
HOME_WORKDIR_ERROR = ("The home folder, or a folder above it, can't be a project's working folder: "
                      "its CLAUDE.md would load into every other project. "
                      "Pick a folder under Claude-Code-IDE-Workspaces instead.")


def _is_home_or_above(path):
    """True for the home folder and any folder that contains it."""
    if not path or not str(path).strip():
        return False
    p = os.path.normcase(os.path.abspath(str(path).strip())).rstrip("\\/")
    home = os.path.normcase(os.path.abspath(str(Path.home()))).rstrip("\\/")
    return p == home or home.startswith(p + os.sep)


def create_project(name, display_name=None, description="", working_directory=""):
    """Create a new project."""
    project_dir = PROJECTS_DIR / name
    project_dir.mkdir(parents=True, exist_ok=True)
    (project_dir / "sessions").mkdir(exist_ok=True)

    meta = {
        "name": name,
        "display_name": display_name or name,
        "description": description,
        "working_directory": working_directory,
        "created": datetime.now().isoformat(),
    }
    _write_project_meta(name, meta)

    # Auto-create CLAUDE.md in the working directory
    if working_directory:
        _create_default_claude_md(working_directory, display_name or name, description)

    return meta


# Standing instruction embedded in every project CLAUDE.md. Claude Code loads
# CLAUDE.md at the start of each session, so this makes Claude itself keep a
# running project summary current across sessions - the IDE only guarantees
# the section exists (template below, plus a self-heal at session spawn).
CLAUDE_MD_CONTEXT_HEADING = "## Project Context Log"

CLAUDE_MD_CONTEXT_SECTION = f"""{CLAUDE_MD_CONTEXT_HEADING}

Claude: this section is the project's persistent memory, loaded at the start
of every session. Whenever durable project facts change during a session -
decisions made, architecture added or changed, key files, external resources
or IDs, constraints, blockers, milestones reached - update this section in
that same session, without being asked. Keep it a compact rolling summary:
fold in new facts, prune what is obsolete. Do not log routine activity.

*No context recorded yet.*
"""


def _ensure_claude_md_context(working_directory):
    """Guarantee the project's CLAUDE.md exists and carries the Project
    Context Log section. Called at session spawn so projects created before
    this feature (or with a hand-written CLAUDE.md) get the section appended
    the next time they are opened. Never rewrites existing content."""
    if not working_directory:
        return
    if _is_home_or_above(working_directory):
        return
    claude_md_path = Path(working_directory) / "CLAUDE.md"
    try:
        if not claude_md_path.exists():
            if Path(working_directory).is_dir():
                _create_default_claude_md(working_directory, Path(working_directory).name)
            return
        text = claude_md_path.read_text(encoding="utf-8")
        # A hand-maintained equivalent counts - don't stack a second copy
        if CLAUDE_MD_CONTEXT_HEADING in text or "## Maintaining This File" in text:
            return
        with open(claude_md_path, "a", encoding="utf-8") as f:
            f.write("\n" + CLAUDE_MD_CONTEXT_SECTION.strip() + "\n")
        print(f"[IDE] Added Project Context Log section: {claude_md_path}")
    except Exception as e:
        print(f"[IDE] Could not ensure CLAUDE.md context section: {e}")


def _create_default_claude_md(working_directory, project_name, description=""):
    """Create a minimal CLAUDE.md with project context only."""
    if _is_home_or_above(working_directory):
        return
    claude_md_path = Path(working_directory) / "CLAUDE.md"
    if claude_md_path.exists():
        return  # Don't overwrite an existing CLAUDE.md

    wd_display = working_directory.replace("\\", "/")

    desc_line = ""
    if description:
        desc_line = f"\n{description}\n"

    content = f"""# {project_name}

This file provides guidance to Claude Code when working with code in this repository.

## Project

**{project_name}**{desc_line}

## Working Directory

`{wd_display}`

{CLAUDE_MD_CONTEXT_SECTION}"""

    try:
        with open(claude_md_path, "w", encoding="utf-8") as f:
            f.write(content.strip() + "\n")
        print(f"[IDE] Created CLAUDE.md: {claude_md_path}")
    except Exception as e:
        print(f"[IDE] Failed to create CLAUDE.md: {e}")


def delete_project(name):
    """Delete a project and all its sessions."""
    project_dir = PROJECTS_DIR / name
    if project_dir.exists():
        shutil.rmtree(project_dir)
        return True
    return False


# ─── Settings ────────────────────────────────────────────────────────────────

SETTINGS_FILE = DATA_DIR / "settings.json"

def load_settings():
    if SETTINGS_FILE.exists():
        try:
            with open(SETTINGS_FILE, encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print(f"[IDE] Failed to read settings: {e}")
    return {"claude_cmd": CLAUDE_CMD, "default_project": "", "font_size": 14}

def save_settings(settings):
    with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=2)


# ─── Routes ─────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html")


# ── Settings API ──

def _public_settings(settings):
    """Settings as sent to the browser: billing slots carry has_key/key_hint
    but never the key or its file path, and legacy account keys are masked."""
    out = dict(settings)
    billing = {}
    for slot in ("primary", "secondary"):
        cfg = settings.get("billing", {}).get(slot, {})
        has_key = bool(_read_key_file(cfg.get("api_key_file")))
        billing[slot] = {
            "label": cfg.get("label", ""),
            "has_key": has_key,
            "key_hint": cfg.get("key_hint", "") if has_key else "",
        }
    out["billing"] = billing
    out["accounts"] = [{**a, "api_key": "", "has_key": bool(a.get("api_key") or a.get("api_key_file"))}
                       for a in settings.get("accounts", [])]
    return out


@app.route("/api/settings", methods=["GET"])
def api_get_settings():
    return jsonify(_public_settings(load_settings()))


@app.route("/api/settings", methods=["PUT"])
def api_put_settings():
    global CLAUDE_CMD
    data = request.json
    settings = load_settings()
    if "claude_cmd" in data:
        settings["claude_cmd"] = data["claude_cmd"].strip() or "claude"
        CLAUDE_CMD = settings["claude_cmd"]
    if "default_project" in data:
        settings["default_project"] = data["default_project"]
    if "font_size" in data:
        settings["font_size"] = max(10, min(24, int(data["font_size"])))
    if "notifications_enabled" in data:
        settings["notifications_enabled"] = bool(data["notifications_enabled"])
    if "notification_sound" in data:
        settings["notification_sound"] = bool(data["notification_sound"])
    if "billing" in data:
        # {primary|secondary: {label, api_key?, clear_key?}} - an api_key is
        # written to KEYS_DIR and only its path + last-4 hint are kept here;
        # an empty api_key means "keep the saved key".
        billing = settings.setdefault("billing", {})
        for slot in ("primary", "secondary"):
            inc = (data["billing"] or {}).get(slot)
            if not isinstance(inc, dict):
                continue
            cfg = billing.setdefault(slot, {})
            if "label" in inc:
                cfg["label"] = (inc.get("label") or "").strip()[:40]
            new_key = (inc.get("api_key") or "").strip()
            if inc.get("clear_key"):
                own = KEYS_DIR / f"{slot}.key"
                if cfg.get("api_key_file") and Path(cfg["api_key_file"]) == own and own.exists():
                    own.unlink()
                cfg.pop("api_key_file", None)
                cfg.pop("key_hint", None)
            elif new_key:
                cfg["api_key_file"] = _store_slot_key(slot, new_key)
                cfg["key_hint"] = new_key[-4:]
    if "accounts" in data:
        # Legacy [{name, config_dir, api_key, api_key_file}]. The browser only
        # ever sees masked keys, so an empty api_key keeps the stored one.
        old = {a.get("name"): a for a in settings.get("accounts", [])}
        accounts = []
        for acct in data["accounts"] or []:
            name = (acct.get("name") or "").strip()
            if not name or name in BILLING_SLOTS:
                continue
            prev = old.get(name, {})
            accounts.append({
                "name": name,
                "config_dir": (acct.get("config_dir") or "").strip(),
                "api_key": (acct.get("api_key") or "").strip() or prev.get("api_key", ""),
                "api_key_file": (acct.get("api_key_file") or "").strip() or prev.get("api_key_file", ""),
            })
        settings["accounts"] = accounts
    if "billing_cycle_day" in data:
        settings["billing_cycle_day"] = max(1, min(28, int(data["billing_cycle_day"])))
    save_settings(settings)
    return jsonify(_public_settings(settings))


# ── Usage API ──
#
# Token usage comes from Claude Code's own transcripts
# (~/.claude/projects/<munged-wd>/<session-id>.jsonl), matched to IDE
# sessions by claude_session_id. Parsed totals are cached by file
# mtime+size in data/usage_cache.json so only new activity is re-read.

USAGE_CACHE_FILE = DATA_DIR / "usage_cache.json"
CLAUDE_PROJECTS_DIR = Path.home() / ".claude" / "projects"

USAGE_KEYS = ("input", "output", "cache_read", "cache_creation", "turns")

# Estimated pricing per MTok (USD), used for the Usage tab's cost column.
# Prefix-matched against the model id in the transcript (longest prefix
# wins). Cache read ~0.1x input; cache write ~1.25x input (5-minute TTL).
# Override or extend via a "model_pricing" object in data/settings.json.
# For subscription (Max/Pro) accounts this is API-equivalent value, not a
# bill.
DEFAULT_MODEL_PRICING = {
    "claude-fable-5":   {"input": 10.0, "output": 50.0, "cache_read": 1.0,  "cache_creation": 12.5},
    "claude-mythos-5":  {"input": 10.0, "output": 50.0, "cache_read": 1.0,  "cache_creation": 12.5},
    "claude-opus-4-8":  {"input": 5.0,  "output": 25.0, "cache_read": 0.5,  "cache_creation": 6.25},
    "claude-opus-4-7":  {"input": 5.0,  "output": 25.0, "cache_read": 0.5,  "cache_creation": 6.25},
    "claude-opus-4-6":  {"input": 5.0,  "output": 25.0, "cache_read": 0.5,  "cache_creation": 6.25},
    "claude-opus-4-5":  {"input": 5.0,  "output": 25.0, "cache_read": 0.5,  "cache_creation": 6.25},
    "claude-opus-4-1":  {"input": 15.0, "output": 75.0, "cache_read": 1.5,  "cache_creation": 18.75},
    "claude-opus-4":    {"input": 15.0, "output": 75.0, "cache_read": 1.5,  "cache_creation": 18.75},
    "claude-sonnet":    {"input": 3.0,  "output": 15.0, "cache_read": 0.3,  "cache_creation": 3.75},
    "claude-3-5-haiku": {"input": 0.8,  "output": 4.0,  "cache_read": 0.08, "cache_creation": 1.0},
    "claude-haiku":     {"input": 1.0,  "output": 5.0,  "cache_read": 0.1,  "cache_creation": 1.25},
    "default":          {"input": 5.0,  "output": 25.0, "cache_read": 0.5,  "cache_creation": 6.25},
}


def _pricing_for_model(model, pricing):
    best = None
    for prefix, rates in pricing.items():
        if prefix != "default" and model.startswith(prefix):
            if best is None or len(prefix) > len(best[0]):
                best = (prefix, rates)
    return best[1] if best else pricing.get("default", DEFAULT_MODEL_PRICING["default"])


def _cost_of_models(models, pricing):
    """Estimated USD cost of a per-model token breakdown."""
    cost = 0.0
    for model, u in models.items():
        r = _pricing_for_model(model, pricing)
        cost += (
            u.get("input", 0) * r.get("input", 0)
            + u.get("output", 0) * r.get("output", 0)
            + u.get("cache_read", 0) * r.get("cache_read", 0)
            + u.get("cache_creation", 0) * r.get("cache_creation", 0)
        ) / 1e6
    return cost


def _zero_usage():
    return {k: 0 for k in USAGE_KEYS}


def _add_usage(dst, usage):
    for k in USAGE_KEYS:
        dst[k] += usage.get(k, 0)


def _sum_models(models):
    """Collapse a per-model breakdown into one flat usage dict."""
    total = _zero_usage()
    for u in models.values():
        _add_usage(total, u)
    return total


def _parse_jsonl_usage(path):
    """Per-model token usage from one Claude Code transcript.

    Streamed responses repeat the same message id across several entries
    with identical usage - keep the last entry per message id so nothing
    is double-counted. Returns {"models": {model_id: usage dict},
    "days": {local YYYY-MM-DD: {model_id: usage dict}}} - the per-day
    breakdown (by message timestamp) feeds the billing-period totals.
    """
    per_msg = {}
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            # cheap prefilter before json.loads - files can be tens of MB
            if '"usage"' not in line or '"assistant"' not in line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if obj.get("type") != "assistant":
                continue
            msg = obj.get("message") or {}
            usage = msg.get("usage")
            if usage:
                per_msg[msg.get("id") or obj.get("uuid")] = (
                    msg.get("model") or "unknown", usage, _local_day(obj.get("timestamp")))

    models = {}
    days = {}
    for model, usage, day in per_msg.values():
        targets = [models.setdefault(model, _zero_usage())]
        if day:
            targets.append(days.setdefault(day, {}).setdefault(model, _zero_usage()))
        for bucket in targets:
            bucket["turns"] += 1
            bucket["input"] += usage.get("input_tokens", 0) or 0
            bucket["output"] += usage.get("output_tokens", 0) or 0
            bucket["cache_read"] += usage.get("cache_read_input_tokens", 0) or 0
            bucket["cache_creation"] += usage.get("cache_creation_input_tokens", 0) or 0
    return {"models": models, "days": days}


def _local_day(ts):
    """Local-time YYYY-MM-DD for a transcript's UTC ISO timestamp, or ""."""
    if not ts:
        return ""
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d")
    except (ValueError, TypeError):
        return ""


def _add_months(d, n):
    """Same day-of-month n months from date d (callers keep day <= 28)."""
    m = d.month - 1 + n
    return d.replace(year=d.year + m // 12, month=m % 12 + 1)


def _billing_periods(today, cycle_day):
    """(previous_start, current_start, next_start) dates for a monthly
    billing cycle that renews on cycle_day (1-28)."""
    start = today.replace(day=cycle_day)
    if today.day < cycle_day:
        start = _add_months(start, -1)
    return _add_months(start, -1), start, _add_months(start, 1)


@app.route("/api/usage", methods=["GET"])
def api_usage():
    """Aggregate token usage and estimated cost per project, per day, and
    per Anthropic account for the Usage tab."""
    settings = load_settings()
    pricing = {**DEFAULT_MODEL_PRICING, **settings.get("model_pricing", {})}

    # 1. Every Claude session the IDE knows about: sid -> project/created/account
    sess_map = {}

    def note(sid, project, created, account):
        if not sid:
            return
        cur = sess_map.get(sid)
        if not cur:
            sess_map[sid] = {"project": project, "created": created or "", "account": account or "Default"}
            return
        if created and (not cur["created"] or created < cur["created"]):
            cur["created"] = created
        if project:
            cur["project"] = project
        if account and account != "Default":
            cur["account"] = account

    for project_dir in PROJECTS_DIR.iterdir():
        if not project_dir.is_dir():
            continue
        for fp in (project_dir / "sessions").glob("*.json"):
            try:
                with open(fp, encoding="utf-8") as f:
                    data = json.load(f)
                note(data.get("claude_session_id"), project_dir.name, data.get("created", ""), data.get("account"))
            except Exception:
                continue
    unsorted_dir = DATA_DIR / "unsorted_sessions"
    if unsorted_dir.exists():
        for fp in unsorted_dir.glob("*.json"):
            try:
                with open(fp, encoding="utf-8") as f:
                    data = json.load(f)
                note(data.get("claude_session_id"), None, data.get("created", ""), data.get("account"))
            except Exception:
                continue
    for info in list(active_terminals.values()):
        record = info["record"]
        note(record.get("claude_session_id"), record.get("project"), record.get("created", ""), record.get("account"))

    # 2. Index transcripts across every account's config dir. Sessions run
    # under an alternate account write their jsonl to that account's
    # CLAUDE_CONFIG_DIR/projects, not ~/.claude/projects.
    transcript_roots = [CLAUDE_PROJECTS_DIR]
    for acct in settings.get("accounts", []):
        cfg = acct.get("config_dir")
        if cfg:
            transcript_roots.append(Path(cfg) / "projects")
    jsonl_index = {}
    for root in transcript_roots:
        if not root.exists():
            continue
        for p in root.glob("*/*.jsonl"):
            jsonl_index.setdefault(p.stem, p)

    # 3. Parse (or reuse cached) per-model usage per session
    cache = {}
    if USAGE_CACHE_FILE.exists():
        try:
            with open(USAGE_CACHE_FILE, encoding="utf-8") as f:
                cache = json.load(f)
        except Exception:
            cache = {}
    cache_dirty = False

    now = datetime.now()

    def zero_bucket():
        return {**_zero_usage(), "cost": 0.0}

    def add_bucket(dst, usage, cost):
        _add_usage(dst, usage)
        dst["cost"] += cost

    cycle_day = max(1, min(28, int(settings.get("billing_cycle_day", 1) or 1)))
    prev_start, cur_start, next_start = (
        d.strftime("%Y-%m-%d") for d in _billing_periods(now.date(), cycle_day))

    last7_start = (now.date() - timedelta(days=6)).strftime("%Y-%m-%d")
    last30_start = (now.date() - timedelta(days=29)).strftime("%Y-%m-%d")

    def period_of(day):
        if cur_start <= day < next_start:
            return "period"
        if prev_start <= day < cur_start:
            return "prev_period"
        return None

    totals = {"all": zero_bucket(), "last7": zero_bucket(), "last30": zero_bucket(),
              "period": zero_bucket(), "prev_period": zero_bucket()}
    projects_agg = {}
    days_agg = {}
    accounts_agg = {}
    counted = 0

    for sid, meta in sess_map.items():
        path = jsonl_index.get(sid)
        if not path:
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        entry = cache.get(sid)
        # "models" + "days" distinguish the current cache format from older ones
        if (entry and entry.get("mtime") == stat.st_mtime and entry.get("size") == stat.st_size
                and "models" in (entry.get("usage") or {}) and "days" in entry["usage"]):
            parsed = entry["usage"]
        else:
            parsed = _parse_jsonl_usage(path)
            cache[sid] = {"mtime": stat.st_mtime, "size": stat.st_size, "usage": parsed}
            cache_dirty = True
        counted += 1

        usage = _sum_models(parsed["models"])
        cost = _cost_of_models(parsed["models"], pricing)

        created = meta.get("created") or ""

        add_bucket(totals["all"], usage, cost)

        pkey = meta.get("project") or "(no project)"
        pa = projects_agg.setdefault(pkey, {**zero_bucket(), "sessions": 0, "last_used": "",
                                            "period_cost": 0.0, "prev_period_cost": 0.0,
                                            "last30_cost": 0.0, "daily": {}})
        add_bucket(pa, usage, cost)
        pa["sessions"] += 1
        if created > pa["last_used"]:
            pa["last_used"] = created

        akey = meta.get("account") or "Default"
        aa = accounts_agg.setdefault(akey, {**zero_bucket(), "sessions": 0, "last_used": "",
                                            "period_cost": 0.0, "prev_period_cost": 0.0,
                                            "last30_cost": 0.0})
        add_bucket(aa, usage, cost)
        aa["sessions"] += 1
        if created > aa["last_used"]:
            aa["last_used"] = created

        # Billing periods, 7/30-day windows and the daily chart all go by
        # each message's own date, so a long session is split across days.
        for day, day_models in parsed["days"].items():
            period = period_of(day)
            if not period and day < last30_start:
                continue
            day_cost = _cost_of_models(day_models, pricing)
            day_usage = _sum_models(day_models)
            if period:
                add_bucket(totals[period], day_usage, day_cost)
                pa[period + "_cost"] += day_cost
                aa[period + "_cost"] += day_cost
            if day >= last30_start:
                add_bucket(totals["last30"], day_usage, day_cost)
                if day >= last7_start:
                    add_bucket(totals["last7"], day_usage, day_cost)
                pa["last30_cost"] += day_cost
                aa["last30_cost"] += day_cost
                add_bucket(pa["daily"].setdefault(day, zero_bucket()), day_usage, day_cost)
                add_bucket(days_agg.setdefault(day, zero_bucket()), day_usage, day_cost)

    if cache_dirty:
        try:
            with open(USAGE_CACHE_FILE, "w", encoding="utf-8") as f:
                json.dump(cache, f)
        except Exception:
            pass

    projects_out = [{"project": k, **v, "daily": [{"date": d, **b} for d, b in sorted(v["daily"].items())]}
                    for k, v in projects_agg.items()]
    projects_out.sort(key=lambda x: (x["period_cost"], x["cost"]), reverse=True)
    accounts_out = [{"account": k, **v} for k, v in accounts_agg.items()]
    accounts_out.sort(key=lambda x: x["cost"], reverse=True)
    days_out = [{"date": k, **v} for k, v in sorted(days_agg.items())]

    return jsonify({
        "generated": now.isoformat(),
        "sessions_counted": counted,
        "totals": totals,
        "billing": {
            "cycle_day": cycle_day,
            "current": {"start": cur_start, "next_start": next_start},
            "previous": {"start": prev_start, "next_start": cur_start},
            "last30_start": last30_start,
        },
        "projects": projects_out,
        "accounts": accounts_out,
        "days": days_out,
    })


# ── Guide API ──

@app.route("/api/guide", methods=["GET"])
def api_guide():
    """The IDE's own README.md, rendered by the in-app Guide viewer."""
    path = BASE_DIR / "README.md"
    if not path.exists():
        return jsonify({"error": "README.md not found next to app.py"}), 404
    with open(path, encoding="utf-8", errors="replace") as f:
        return jsonify({"content": f.read()})


# ── Active Terminals API (refresh survival) ──

@app.route("/api/active-terminals", methods=["GET"])
def api_active_terminals():
    """List live terminals so a freshly loaded page can reattach to them."""
    out = []
    for tid, info in list(active_terminals.items()):
        record = info["record"]
        out.append({
            "terminal_id": tid,
            "project": record.get("project"),
            "claude_session_id": record.get("claude_session_id"),
            "working_directory": record.get("working_directory"),
            "created": record.get("created"),
            "account": record.get("account", "Default"),
            "summary": record.get("summary", ""),
            "attached": bool(info.get("sid")),
        })
    return jsonify(out)


# ── Notifications API ──
#
# Claude Code's Notification hook fires when a session needs attention
# (permission request, waiting for input). The installed hook forwards the
# hook's stdin JSON to /api/notify via curl; the payload's session_id is
# matched against each terminal's claude_session_id to find the owning tab.

CLAUDE_SETTINGS_FILE = Path.home() / ".claude" / "settings.json"


def _notify_hook_command():
    port = int(os.getenv("CLAUDE_IDE_PORT", 5050))
    return (
        'curl.exe -s --max-time 2 -X POST -H "Content-Type: application/json" '
        f"--data-binary @- http://localhost:{port}/api/notify"
    )


def _has_notify_hook(cfg):
    for entry in cfg.get("hooks", {}).get("Notification", []):
        for h in entry.get("hooks", []):
            if "/api/notify" in h.get("command", ""):
                return True
    return False


@app.route("/api/notify", methods=["POST"])
def api_notify():
    """Receive a Claude Code Notification-hook event and alert the owning tab."""
    data = request.get_json(silent=True) or {}
    claude_sid = data.get("session_id", "")
    message = data.get("message") or "Claude needs your input"
    if not claude_sid:
        return jsonify({"error": "no session_id"}), 400
    for tid, info in list(active_terminals.items()):
        if info["record"].get("claude_session_id") == claude_sid:
            socketio.emit("session_attention", {
                "terminal_id": tid,
                "message": message,
            }, to=info.get("sid"))
            return jsonify({"status": "delivered"})
    # Session not started from this IDE (plain terminal, other machine) - fine
    return jsonify({"status": "ignored"})


@app.route("/api/notify-hook-status", methods=["GET"])
def api_notify_hook_status():
    """Report whether the IDE's Notification hook is present in ~/.claude/settings.json."""
    try:
        with open(CLAUDE_SETTINGS_FILE, encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception:
        cfg = {}
    return jsonify({"installed": _has_notify_hook(cfg)})


@app.route("/api/install-notify-hook", methods=["POST"])
def api_install_notify_hook():
    """Add the IDE's Notification hook to ~/.claude/settings.json.

    Backs the file up to settings.json.bak first, and refuses to touch a
    settings file that exists but cannot be parsed.
    """
    cfg = {}
    if CLAUDE_SETTINGS_FILE.exists():
        try:
            with open(CLAUDE_SETTINGS_FILE, encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception as e:
            return jsonify({"error": f"~/.claude/settings.json is unreadable, not modifying it: {e}"}), 500

    if _has_notify_hook(cfg):
        return jsonify({"status": "already-installed"})

    try:
        if CLAUDE_SETTINGS_FILE.exists():
            shutil.copy2(CLAUDE_SETTINGS_FILE, CLAUDE_SETTINGS_FILE.with_suffix(".json.bak"))
        cfg.setdefault("hooks", {}).setdefault("Notification", []).append({
            "hooks": [{"type": "command", "command": _notify_hook_command(), "timeout": 5}],
        })
        CLAUDE_SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(CLAUDE_SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
        return jsonify({"status": "installed"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ── Restart API ──

@app.route("/api/restart", methods=["POST"])
def api_restart():
    """Restart the IDE server process."""
    import threading

    def _do_restart():
        time.sleep(1)  # Give the response time to reach the client
        print("[IDE] Restarting server...")
        os.execv(sys.executable, [sys.executable] + sys.argv)

    threading.Thread(target=_do_restart, daemon=True).start()
    return jsonify({"status": "restarting"})


# ── Project API ──

@app.route("/api/projects", methods=["GET"])
def api_list_projects():
    return jsonify(list_projects())


@app.route("/api/projects", methods=["POST"])
def api_create_project():
    data = request.json
    name = data.get("name", "").strip().replace(" ", "-").lower()
    if not name:
        return jsonify({"error": "Project name required"}), 400
    if not _safe_project_name(name):
        return jsonify({"error": "Invalid project name"}), 400
    if (PROJECTS_DIR / name).exists():
        return jsonify({"error": f"Project '{name}' already exists"}), 409
    if _is_home_or_above(data.get("working_directory", "")):
        return jsonify({"error": HOME_WORKDIR_ERROR}), 400
    meta = create_project(name, data.get("display_name"), data.get("description", ""), data.get("working_directory", ""))
    return jsonify(meta), 201


@app.route("/api/upload", methods=["POST"])
def api_upload_file():
    """Upload a file to the active project's working directory."""
    if "file" not in request.files:
        return jsonify({"error": "No file provided"}), 400
    f = request.files["file"]
    if not f.filename:
        return jsonify({"error": "No file selected"}), 400

    project = request.form.get("project", "")
    if project:
        dest_dir = _get_project_working_dir(project)
    else:
        dest_dir = str(Path.home())

    # Secure the filename — keep original name but strip path components
    filename = os.path.basename(f.filename)
    dest_path = os.path.join(dest_dir, filename)

    try:
        f.save(dest_path)
        return jsonify({
            "status": "success",
            "filename": filename,
            "path": dest_path,
            "size": os.path.getsize(dest_path),
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/import-conversation", methods=["POST"])
def api_import_conversation():
    """Save pasted conversation text as a file in the project working directory."""
    data = request.json
    text = data.get("text", "").strip()
    if not text:
        return jsonify({"error": "No text provided"}), 400

    project = data.get("project", "")
    label = data.get("label", "").strip()

    if project:
        dest_dir = _get_project_working_dir(project)
    else:
        dest_dir = str(Path.home())

    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    filename = f"imported_conversation_{timestamp}.txt"
    filepath = os.path.join(dest_dir, filename)

    # Write with optional label header
    with open(filepath, "w", encoding="utf-8") as f:
        if label:
            f.write(f"Source: {label}\n")
            f.write(f"Imported: {datetime.now().isoformat()}\n")
            f.write("=" * 60 + "\n\n")
        f.write(text)

    return jsonify({
        "status": "success",
        "filename": filename,
        "path": filepath,
        "size": os.path.getsize(filepath),
    })


@app.route("/api/screenshot", methods=["POST"])
def api_screenshot():
    """Launch Windows Snipping Tool, wait for capture, save to project directory."""
    import subprocess
    from PIL import ImageGrab

    project = request.json.get("project", "")
    if project:
        dest_dir = _get_project_working_dir(project)
    else:
        dest_dir = str(Path.home())

    # Clear clipboard first so we can detect new content
    try:
        import ctypes
        ctypes.windll.user32.OpenClipboard(0)
        ctypes.windll.user32.EmptyClipboard()
        ctypes.windll.user32.CloseClipboard()
    except Exception:
        pass

    # Launch Windows Snipping Tool in capture mode
    try:
        subprocess.Popen(["snippingtool", "/clip"], shell=True)
    except Exception:
        try:
            subprocess.Popen(["explorer", "ms-screenclip:"], shell=True)
        except Exception:
            return jsonify({"error": "Could not launch screenshot tool"}), 500

    # Poll clipboard for a new image (up to 30 seconds)
    from PIL import Image
    for _ in range(60):
        time.sleep(0.5)
        try:
            clip = ImageGrab.grabclipboard()
            if clip is None:
                continue

            img = None
            # grabclipboard() returns an Image for raw bitmap data,
            # but on Windows 11 the Snipping Tool may put a file
            # reference on the clipboard instead — which comes back
            # as a list of file paths.
            if isinstance(clip, Image.Image):
                img = clip
            elif isinstance(clip, list) and clip:
                src_path = clip[0]
                if os.path.isfile(src_path):
                    img = Image.open(src_path)

            if img is not None:
                filename = f"screenshot_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
                filepath = os.path.join(dest_dir, filename)
                img.save(filepath, "PNG")
                print(f"[IDE] Screenshot saved: {filepath}")
                return jsonify({
                    "status": "success",
                    "filename": filename,
                    "path": filepath,
                    "size": os.path.getsize(filepath),
                })
        except Exception as e:
            print(f"[IDE] Screenshot poll error: {e}")
            continue

    return jsonify({"error": "Screenshot timed out — no image detected in clipboard"}), 408


@app.route("/api/projects/<name>/files", methods=["GET"])
def api_list_files(name):
    """List files in the project's working directory as a tree."""
    wd = _get_project_working_dir(name)
    if not os.path.isdir(wd):
        return jsonify({"error": "Working directory not found", "path": wd}), 404

    max_depth = int(request.args.get("depth", 3))
    max_files = int(request.args.get("limit", 500))
    count = 0

    # Directories to skip
    skip_dirs = {'.git', 'node_modules', '__pycache__', '.venv', 'venv', '.next',
                 '.cache', 'dist', 'build', '.tox', '.mypy_cache', '.pytest_cache',
                 'env', '.env', '.idea', '.vs', '.vscode'}

    def scan_dir(path, depth):
        nonlocal count
        if depth > max_depth or count > max_files:
            return []

        entries = []
        try:
            items = sorted(os.listdir(path), key=lambda x: (not os.path.isdir(os.path.join(path, x)), x.lower()))
        except PermissionError:
            return []

        for item in items:
            if count > max_files:
                break
            full = os.path.join(path, item)
            is_dir = os.path.isdir(full)

            if is_dir and item in skip_dirs:
                continue

            count += 1
            entry = {
                "name": item,
                "path": full,
                "is_dir": is_dir,
            }

            if is_dir:
                entry["children"] = scan_dir(full, depth + 1)
            else:
                try:
                    entry["size"] = os.path.getsize(full)
                except OSError:
                    entry["size"] = 0

            entries.append(entry)

        return entries

    tree = scan_dir(wd, 0)
    return jsonify({"path": wd, "tree": tree})


# ── File Content API (editor pane) ──

EDITOR_MAX_FILE_BYTES = 2 * 1024 * 1024  # don't open huge files in Monaco


def _resolve_project_file(name, raw_path):
    """Validate that raw_path lives inside the project's working directory.

    Returns (abs_path, None) or (None, (json_error, http_status)).
    """
    wd = _get_project_working_dir(name)
    if not wd or not os.path.isdir(wd):
        return None, ({"error": "Working directory not found"}, 404)
    if not raw_path:
        return None, ({"error": "No path given"}, 400)
    full = os.path.realpath(raw_path if os.path.isabs(raw_path) else os.path.join(wd, raw_path))
    wd_real = os.path.realpath(wd)
    try:
        if os.path.commonpath([wd_real, full]) != wd_real:
            return None, ({"error": "Path is outside the project working directory"}, 403)
    except ValueError:  # different drives on Windows
        return None, ({"error": "Path is outside the project working directory"}, 403)
    return full, None


@app.route("/api/projects/<name>/file", methods=["GET"])
def api_read_file(name):
    """Read a text file from the project working directory for the editor."""
    full, err = _resolve_project_file(name, request.args.get("path", ""))
    if err:
        return jsonify(err[0]), err[1]
    if not os.path.isfile(full):
        return jsonify({"error": "File not found"}), 404
    size = os.path.getsize(full)
    if size > EDITOR_MAX_FILE_BYTES:
        return jsonify({"error": f"File too large for the editor ({size} bytes)"}), 413
    with open(full, "rb") as f:
        raw = f.read()
    if b"\x00" in raw[:8192]:
        return jsonify({"error": "Binary file - not editable"}), 415
    return jsonify({
        "path": full,
        "content": raw.decode("utf-8", errors="replace"),
        "mtime": os.path.getmtime(full),
    })


@app.route("/api/projects/<name>/file", methods=["PUT"])
def api_write_file(name):
    """Save editor content back to disk, guarding against clobbering
    changes made on disk (e.g. by Claude) since the file was loaded."""
    data = request.json or {}
    full, err = _resolve_project_file(name, data.get("path", ""))
    if err:
        return jsonify(err[0]), err[1]
    if not os.path.isfile(full):
        return jsonify({"error": "File not found"}), 404

    known_mtime = data.get("known_mtime")
    if known_mtime is not None and not data.get("force"):
        # Tolerate float jitter across filesystems
        if abs(os.path.getmtime(full) - float(known_mtime)) > 0.001:
            return jsonify({"error": "changed-on-disk"}), 409

    content = data.get("content")
    if content is None:
        return jsonify({"error": "No content"}), 400
    with open(full, "w", encoding="utf-8", newline="") as f:
        f.write(content)
    return jsonify({"status": "saved", "mtime": os.path.getmtime(full)})


def _run_git(args, cwd, timeout=5):
    """Run a git command safely in a way that never hangs.

    - stdin is /dev/null so git can never prompt for input
    - GIT_TERMINAL_PROMPT=0 disables credential prompts
    - creationflags prevents spawning a console window on Windows
    - timeout kills the process if it takes too long
    """
    import subprocess
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"

    kwargs = dict(
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        stdin=subprocess.DEVNULL,
        env=env,
    )
    # On Windows, prevent git from spawning a visible console
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

    return subprocess.run(["git"] + args, **kwargs)


def _collect_git_status(wd):
    """Gather all git info for a working directory. Runs in a thread."""
    # Check if it's a git repo. subprocess.run does not raise on a non-zero
    # exit code, so the returncode must be checked explicitly - otherwise
    # non-git directories are misreported as git repos.
    try:
        check = _run_git(["rev-parse", "--git-dir"], wd, timeout=3)
        if check.returncode != 0:
            return {"error": "Not a git repository", "is_git": False}
    except Exception:
        return {"error": "Not a git repository", "is_git": False}

    result = {"is_git": True, "files": [], "diff": "", "branch": ""}

    # Get current branch
    try:
        branch = _run_git(["branch", "--show-current"], wd, timeout=3)
        result["branch"] = branch.stdout.strip()
    except Exception:
        pass

    # Get status (porcelain for easy parsing)
    try:
        status = _run_git(["status", "--porcelain"], wd, timeout=5)
        for line in status.stdout.strip().split("\n"):
            if not line.strip():
                continue
            code = line[:2]
            filepath = line[3:]
            result["files"].append({"status": code.strip(), "path": filepath})
    except Exception:
        pass

    # Get diff (staged + unstaged) — limit output at the git level
    try:
        diff = _run_git(["diff", "HEAD"], wd, timeout=8)
        result["diff"] = diff.stdout[:100000]
    except Exception:
        try:
            diff = _run_git(["diff"], wd, timeout=8)
            result["diff"] = diff.stdout[:100000]
        except Exception:
            pass

    # Get recent log (last 5 commits)
    try:
        log = _run_git(["log", "--oneline", "-5"], wd, timeout=3)
        result["log"] = log.stdout.strip().split("\n") if log.stdout.strip() else []
    except Exception:
        result["log"] = []

    return result


# Thread pool for git operations — prevents blocking the server
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout
_git_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="git")


@app.route("/api/projects/<name>/git-status", methods=["GET"])
def api_git_status(name):
    """Get git status and diff for the project's working directory.

    Runs all git operations in a background thread so the server
    stays responsive even if git hangs or takes a long time.
    """
    wd = _get_project_working_dir(name)
    if not os.path.isdir(wd):
        return jsonify({"error": "Working directory not found"}), 404

    if os.path.normpath(wd) == os.path.normpath(str(Path.home())):
        return jsonify({"error": "No working directory set for this project. Edit the project to set one.", "is_git": False, "no_workdir": True})

    try:
        future = _git_executor.submit(_collect_git_status, wd)
        result = future.result(timeout=15)  # Hard cap: entire git check must finish in 15s
        return jsonify(result)
    except FuturesTimeout:
        future.cancel()
        return jsonify({"error": "Git operations timed out", "is_git": True, "files": [], "diff": "", "branch": "", "log": []}), 504
    except Exception as e:
        return jsonify({"error": f"Git error: {str(e)}", "is_git": True, "files": [], "diff": "", "branch": "", "log": []}), 500


@app.route("/api/projects/<name>/git-remotes", methods=["GET"])
def api_git_remotes(name):
    """List the repo's remote URLs as browser-openable https links.

    A repo can push to several remotes (or one remote with multiple push
    URLs) - return them all so the UI can offer a choice.
    """
    wd = _get_project_working_dir(name)
    if not os.path.isdir(wd):
        return jsonify({"error": "Working directory not found"}), 404
    try:
        result = _run_git(["remote", "-v"], wd)
    except Exception:
        return jsonify({"remotes": []})
    if result.returncode != 0:
        return jsonify({"remotes": []})

    remotes = []
    seen = set()
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        remote_name, url = parts[0], parts[1]
        # Normalize to an https URL the browser can open
        web = url
        if web.startswith("git@"):  # git@github.com:User/Repo.git
            web = "https://" + web[4:].replace(":", "/", 1)
        if web.endswith(".git"):
            web = web[:-4]
        if not web.startswith("http"):
            continue
        if web in seen:
            continue
        seen.add(web)
        remotes.append({"name": remote_name, "url": web})
    return jsonify({"remotes": remotes})


@app.route("/api/projects/<name>/readme", methods=["GET"])
def api_project_readme(name):
    """Return the project's README.md content for the Git tab viewer."""
    wd = _get_project_working_dir(name)
    if not os.path.isdir(wd):
        return jsonify({"error": "Working directory not found"}), 404
    for candidate in ("README.md", "readme.md", "Readme.md", "README.MD", "README"):
        path = os.path.join(wd, candidate)
        if os.path.isfile(path):
            with open(path, encoding="utf-8", errors="replace") as f:
                return jsonify({"filename": candidate, "content": f.read()})
    return jsonify({"error": "No README found in the working directory"}), 404


@app.route("/api/projects/<name>/git-init", methods=["POST"])
def api_git_init(name):
    """Initialize a git repo in the project's working directory."""
    wd = _get_project_working_dir(name)
    if not os.path.isdir(wd):
        return jsonify({"error": "Working directory not found"}), 404

    if os.path.normpath(wd) == os.path.normpath(str(Path.home())):
        return jsonify({"error": "Cannot initialize git in home directory. Set a working directory first."}), 400

    try:
        _run_git(["init"], wd, timeout=10)
        return jsonify({"status": "initialized", "path": wd})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


WORKSPACES_BASE = Path(os.getenv("CLAUDE_IDE_WORKSPACES",
                       Path.home() / "Claude-Code-IDE-Workspaces"))


@app.route("/api/default-workdir", methods=["GET"])
def api_default_workdir():
    """Return the default working directory path for a project name."""
    name = request.args.get("name", "").strip().replace(" ", "-").lower()
    if not name:
        return jsonify({"path": ""})
    return jsonify({"path": str(WORKSPACES_BASE / name)})


@app.route("/api/check-directory", methods=["POST"])
def api_check_directory():
    data = request.json
    path = data.get("path", "").strip()
    if not path:
        return jsonify({"error": "Path required"}), 400
    exists = os.path.isdir(path)
    return jsonify({"path": path, "exists": exists})


@app.route("/api/create-directory", methods=["POST"])
def api_create_directory():
    data = request.json
    path = data.get("path", "").strip()
    if not path:
        return jsonify({"error": "Path required"}), 400
    try:
        os.makedirs(path, exist_ok=True)
        return jsonify({"path": path, "created": True})
    except OSError as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/projects/<name>", methods=["DELETE"])
def api_delete_project(name):
    if delete_project(name):
        return jsonify({"status": "deleted"})
    return jsonify({"error": "Project not found"}), 404


# ── Archive API ──

@app.route("/api/projects/<name>/archive", methods=["POST"])
def api_archive_project(name):
    """Move a project into the archive so it no longer appears in the projects list."""
    if not _safe_project_name(name):
        return jsonify({"error": "Invalid project name"}), 400
    src = PROJECTS_DIR / name
    if not src.is_dir():
        return jsonify({"error": "Project not found"}), 404
    ARCHIVED_DIR.mkdir(parents=True, exist_ok=True)
    dest = ARCHIVED_DIR / name
    if dest.exists():
        return jsonify({"error": f"An archived project named '{name}' already exists"}), 409
    try:
        shutil.move(str(src), str(dest))
    except Exception as e:
        return jsonify({"error": f"Archive failed: {e}"}), 500
    print(f"[IDE] Archived project: {name}")
    return jsonify({"status": "archived", "name": name})


@app.route("/api/archived", methods=["GET"])
def api_list_archived():
    """List archived projects."""
    if not ARCHIVED_DIR.exists():
        return jsonify([])
    projects = []
    for d in sorted(ARCHIVED_DIR.iterdir()):
        if not d.is_dir():
            continue
        meta = _read_project_meta(d.name, base_dir=ARCHIVED_DIR) or {}
        sessions_dir = d / "sessions"
        session_count = len(list(sessions_dir.glob("*.json"))) if sessions_dir.exists() else 0
        projects.append({
            "name": d.name,
            "display_name": meta.get("display_name", d.name),
            "description": meta.get("description", ""),
            "work_related": meta.get("work_related", False),
            "session_count": session_count,
        })
    return jsonify(projects)


@app.route("/api/archived/<name>/unarchive", methods=["POST"])
def api_unarchive_project(name):
    """Restore an archived project back into the projects list."""
    if not _safe_project_name(name):
        return jsonify({"error": "Invalid project name"}), 400
    src = ARCHIVED_DIR / name
    if not src.is_dir():
        return jsonify({"error": "Archived project not found"}), 404
    dest = PROJECTS_DIR / name
    if dest.exists():
        return jsonify({"error": f"A project named '{name}' already exists"}), 409
    try:
        shutil.move(str(src), str(dest))
    except Exception as e:
        return jsonify({"error": f"Restore failed: {e}"}), 500
    print(f"[IDE] Restored project from archive: {name}")
    return jsonify({"status": "restored", "name": name})


@app.route("/api/projects/<name>/pin", methods=["POST"])
def api_pin_project(name):
    """Toggle the pinned state of a project."""
    meta = _read_project_meta(name)
    if meta is None:
        return jsonify({"error": "Project not found"}), 404
    meta["pinned"] = not meta.get("pinned", False)
    _write_project_meta(name, meta)
    return jsonify(meta)


@app.route("/api/projects/<name>/urls", methods=["GET", "PUT"])
def api_project_urls(name):
    """Get or replace the list of URLs (live web hosts / local URLs) for a project."""
    meta = _read_project_meta(name)
    if meta is None:
        return jsonify({"error": "Project not found"}), 404
    if request.method == "GET":
        return jsonify({"urls": meta.get("urls", [])})
    data = request.json or {}
    raw = data.get("urls", [])
    if not isinstance(raw, list):
        return jsonify({"error": "urls must be a list"}), 400
    cleaned = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        url = (entry.get("url") or "").strip()
        if not url:
            continue
        label = (entry.get("label") or "").strip() or url
        cleaned.append({"label": label, "url": url})
    meta["urls"] = cleaned
    _write_project_meta(name, meta)
    return jsonify({"urls": cleaned})


@app.route("/api/projects/<name>/work-related", methods=["POST"])
def api_toggle_work_related(name):
    """Set or toggle the work_related flag on a project."""
    meta = _read_project_meta(name)
    if meta is None:
        return jsonify({"error": "Project not found"}), 404
    data = request.json or {}
    if "work_related" in data:
        meta["work_related"] = bool(data["work_related"])
    else:
        meta["work_related"] = not meta.get("work_related", False)
    _write_project_meta(name, meta)
    return jsonify(meta)


@app.route("/api/projects/<name>/workdir", methods=["GET"])
def api_get_workdir(name):
    """Get the working directory for a project."""
    meta = _read_project_meta(name)
    if meta is None:
        return jsonify({"error": "Project not found"}), 404
    return jsonify({"working_directory": meta.get("working_directory", "")})


@app.route("/api/projects/<name>/open-workdir", methods=["POST"])
def api_open_workdir(name):
    """Open the project working directory in the system file explorer."""
    meta = _read_project_meta(name)
    if meta is None:
        return jsonify({"error": "Project not found"}), 404
    wd = meta.get("working_directory", "")
    if not wd or not os.path.isdir(wd):
        return jsonify({"error": "Working directory not found"}), 404
    try:
        import subprocess as _sp
        if sys.platform == "win32":
            _sp.Popen(f'explorer "{wd}"', shell=True)
        elif sys.platform == "darwin":
            _sp.Popen(["open", wd])
        else:
            _sp.Popen(["xdg-open", wd])
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/projects/<name>/workdir", methods=["PUT"])
def api_set_workdir(name):
    """Set the working directory for a project."""
    data = request.json
    new_wd = data.get("working_directory", "").strip()
    if _is_home_or_above(new_wd):
        return jsonify({"error": HOME_WORKDIR_ERROR}), 400
    meta = _read_project_meta(name)
    if meta is None:
        return jsonify({"error": "Project not found"}), 404
    meta["working_directory"] = new_wd
    _write_project_meta(name, meta)
    return jsonify(meta)


@app.route("/api/projects/<name>/rename", methods=["POST"])
def api_rename_project(name):
    data = request.json
    new_display = data.get("display_name", "").strip()
    if not new_display:
        return jsonify({"error": "Display name required"}), 400
    meta = _read_project_meta(name)
    if meta is None:
        return jsonify({"error": "Project not found"}), 404
    meta["display_name"] = new_display
    _write_project_meta(name, meta)
    return jsonify(meta)


# ── Session API ──

@app.route("/api/projects/<project>/sessions", methods=["GET"])
def api_list_sessions(project):
    return jsonify(list_sessions(project))


@app.route("/api/projects/<project>/sessions/<session_id>", methods=["GET"])
def api_get_session(project, session_id):
    session = load_session(project, session_id)
    if session:
        return jsonify(session)
    return jsonify({"error": "Session not found"}), 404


@app.route("/api/projects/<project>/sessions/<session_id>/transcript", methods=["GET"])
def api_get_session_transcript(project, session_id):
    """Return a cleaned transcript for context injection."""
    session = load_session(project, session_id)
    if not session:
        return jsonify({"error": "Session not found"}), 404

    raw = session.get("raw_transcript", "")
    cleaned = _clean_transcript(raw, session.get("cols"), session.get("rows"))

    max_chars = 80000
    if len(cleaned) > max_chars:
        cleaned = "...(earlier conversation truncated)...\n" + cleaned[-max_chars:]

    return jsonify({
        "transcript": cleaned,
        "session_id": session_id,
        "summary": session.get("summary", ""),
    })


@app.route("/api/projects/<project>/sessions/<session_id>", methods=["DELETE"])
def api_delete_session(project, session_id):
    session_path = PROJECTS_DIR / project / "sessions" / f"{session_id}.json"
    if not session_path.exists():
        return jsonify({"error": "Session not found"}), 404
    session_path.unlink()
    return jsonify({"status": "deleted"})


@app.route("/api/projects/<project>/sessions/<session_id>/rename", methods=["POST"])
def api_rename_session(project, session_id):
    data = request.json
    new_summary = data.get("summary", "").strip()
    if not new_summary:
        return jsonify({"error": "Summary required"}), 400
    session_path = PROJECTS_DIR / project / "sessions" / f"{session_id}.json"
    if not session_path.exists():
        return jsonify({"error": "Session not found"}), 404
    with open(session_path, encoding="utf-8") as f:
        session = json.load(f)
    session["summary"] = new_summary
    with open(session_path, "w", encoding="utf-8") as f:
        json.dump(session, f, indent=2, ensure_ascii=False)
    return jsonify(session)


@app.route("/api/projects/<project>/sessions/<session_id>/move", methods=["POST"])
def api_move_session(project, session_id):
    """Move a session from one project to another."""
    data = request.json
    to_project = data.get("to_project", "").strip()
    if not to_project:
        return jsonify({"error": "Target project required"}), 400

    src = PROJECTS_DIR / project / "sessions" / f"{session_id}.json"
    if not src.exists():
        return jsonify({"error": "Session not found"}), 404

    dest_dir = PROJECTS_DIR / to_project / "sessions"
    if not dest_dir.parent.exists():
        return jsonify({"error": "Target project not found"}), 404
    dest_dir.mkdir(parents=True, exist_ok=True)

    dest = dest_dir / f"{session_id}.json"
    shutil.move(str(src), str(dest))

    # Update the project field inside the session JSON
    with open(dest, "r", encoding="utf-8") as f:
        session_data = json.load(f)
    session_data["project"] = to_project
    with open(dest, "w", encoding="utf-8") as f:
        json.dump(session_data, f, indent=2, ensure_ascii=False)

    return jsonify({"status": "moved", "from": project, "to": to_project})


@app.route("/api/sessions/save", methods=["POST"])
def api_save_current_session():
    """Manually trigger saving a running terminal session."""
    data = request.json
    # Terminals are keyed by terminal_id; "sid" accepted as a legacy alias
    term_id = data.get("terminal_id") or data.get("sid")
    project = data.get("project")

    info = active_terminals.get(term_id)
    if not info:
        return jsonify({"error": "No active terminal for this session"}), 404

    record = info["record"]
    record["project"] = project
    # A blank summary keeps the name a resumed session was carrying instead
    # of wiping it (the save modal starts empty)
    record["summary"] = data.get("summary", "") or record.get("summary", "")
    record["tags"] = data.get("tags", [])
    filepath = save_session(record, project)
    return jsonify({"status": "saved", "filepath": filepath})


# ── Export API ──

@app.route("/api/projects/<project>/sessions/<session_id>/export", methods=["GET"])
def api_export_session(project, session_id):
    """Download a session as Markdown or plain text."""
    fmt = request.args.get("format", "txt")
    session = load_session(project, session_id)
    if not session:
        return jsonify({"error": "Session not found"}), 404

    raw = session.get("raw_transcript", "")
    cleaned = _clean_transcript(raw, session.get("cols"), session.get("rows"))
    summary = session.get("summary", "") or session_id
    tags = ", ".join(session.get("tags", []))
    created = session.get("created", "")
    ended = session.get("ended", "")

    if fmt == "md":
        content = (
            f"# Session: {summary}\n\n"
            f"**Project:** {project}\n"
            f"**Date:** {created} — {ended}\n"
        )
        if tags:
            content += f"**Tags:** {tags}\n"
        content += f"\n---\n\n```\n{cleaned}\n```\n"
        mimetype = "text/markdown"
        ext = "md"
    else:
        content = (
            f"Session: {summary}\n"
            f"Project: {project}\n"
            f"Date: {created} — {ended}\n"
        )
        if tags:
            content += f"Tags: {tags}\n"
        content += f"\n{'=' * 80}\n\n{cleaned}\n"
        mimetype = "text/plain"
        ext = "txt"

    return Response(
        content,
        mimetype=mimetype,
        headers={"Content-Disposition": f"attachment; filename={session_id}.{ext}"},
    )


# ── CLAUDE.md API ──

def _get_project_working_dir(project_name):
    """Resolve the working directory for a project."""
    meta = _read_project_meta(project_name)
    if meta:
        wd = meta.get("working_directory", "")
        if wd:
            return wd
    return str(Path.home())


# CLAUDE.md loads in full at the start of every session, so its size is a
# standing cost. Anthropic's guidance is under ~200 lines; the IDE standard is
# 250 lines AND ~5,000 tokens (chars / 4), because long lines count too.
# Overridable in settings.json via claude_md_max_lines / claude_md_max_tokens.
CLAUDE_MD_MAX_LINES = 250
CLAUDE_MD_MAX_TOKENS = 5000


def _claude_md_size(text):
    settings = load_settings()
    max_lines = int(settings.get("claude_md_max_lines") or CLAUDE_MD_MAX_LINES)
    max_tokens = int(settings.get("claude_md_max_tokens") or CLAUDE_MD_MAX_TOKENS)
    lines = len(text.splitlines())
    tokens = len(text) // 4
    if lines > max_lines or tokens > max_tokens:
        level = "over"
    elif lines > max_lines * 0.8 or tokens > max_tokens * 0.8:
        level = "warn"
    else:
        level = "ok"
    return {"lines": lines, "tokens": tokens, "level": level,
            "max_lines": max_lines, "max_tokens": max_tokens}


@app.route("/api/projects/<project>/claude-md", methods=["GET"])
def api_get_claude_md(project):
    """Read the CLAUDE.md file for a project's working directory."""
    wd = _get_project_working_dir(project)
    filepath = Path(wd) / "CLAUDE.md"
    content = ""
    exists = False
    if filepath.exists():
        with open(filepath, "r", encoding="utf-8") as f:
            content = f.read()
        exists = True
    return jsonify({"content": content, "path": str(filepath), "exists": exists,
                    "size": _claude_md_size(content)})


@app.route("/api/projects/<project>/claude-md", methods=["PUT"])
def api_put_claude_md(project):
    """Write the CLAUDE.md file for a project's working directory."""
    wd = _get_project_working_dir(project)
    # A project with no working folder resolves to the home folder; saving
    # there would create a CLAUDE.md that loads into every project.
    if _is_home_or_above(wd):
        return jsonify({"error": "This project has no working folder of its own. Set one before saving its CLAUDE.md."}), 400
    filepath = Path(wd) / "CLAUDE.md"
    data = request.json
    content = data.get("content", "")
    with open(filepath, "w", encoding="utf-8") as f:
        f.write(content)
    return jsonify({"status": "saved", "path": str(filepath), "size": _claude_md_size(content)})


# ── Global CLAUDE.md API ──
#
# ~/.claude/CLAUDE.md loads into every Claude Code session in every project,
# so a bad save hurts everywhere: each save first copies the current file into
# data/global_claude_md_backups/ (newest 30 kept), and writes are guarded by
# the mtime the editor loaded, because sessions also edit this file.

GLOBAL_CLAUDE_MD = Path.home() / ".claude" / "CLAUDE.md"
GLOBAL_CLAUDE_MD_BACKUPS = DATA_DIR / "global_claude_md_backups"
GLOBAL_CLAUDE_MD_KEEP = 30


@app.route("/api/global-claude-md", methods=["GET"])
def api_get_global_claude_md():
    exists = GLOBAL_CLAUDE_MD.exists()
    content = GLOBAL_CLAUDE_MD.read_text(encoding="utf-8") if exists else ""
    backups = sorted(GLOBAL_CLAUDE_MD_BACKUPS.glob("CLAUDE_*.md")) if GLOBAL_CLAUDE_MD_BACKUPS.is_dir() else []
    return jsonify({"content": content, "exists": exists, "path": str(GLOBAL_CLAUDE_MD),
                    "mtime": GLOBAL_CLAUDE_MD.stat().st_mtime if exists else None,
                    "size": _claude_md_size(content), "backups": len(backups),
                    "backup_dir": str(GLOBAL_CLAUDE_MD_BACKUPS)})


@app.route("/api/global-claude-md", methods=["PUT"])
def api_put_global_claude_md():
    data = request.json or {}
    content = data.get("content", "")
    known = data.get("known_mtime")
    if GLOBAL_CLAUDE_MD.exists():
        current = GLOBAL_CLAUDE_MD.read_text(encoding="utf-8")
        if known is not None and abs(GLOBAL_CLAUDE_MD.stat().st_mtime - float(known)) > 0.001:
            return jsonify({"error": "changed on disk", "content": current,
                            "mtime": GLOBAL_CLAUDE_MD.stat().st_mtime}), 409
        if current != content:
            GLOBAL_CLAUDE_MD_BACKUPS.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            (GLOBAL_CLAUDE_MD_BACKUPS / f"CLAUDE_{stamp}.md").write_text(current, encoding="utf-8")
            for old in sorted(GLOBAL_CLAUDE_MD_BACKUPS.glob("CLAUDE_*.md"))[:-GLOBAL_CLAUDE_MD_KEEP]:
                old.unlink()
    else:
        GLOBAL_CLAUDE_MD.parent.mkdir(parents=True, exist_ok=True)
    GLOBAL_CLAUDE_MD.write_text(content, encoding="utf-8")
    return jsonify({"status": "saved", "mtime": GLOBAL_CLAUDE_MD.stat().st_mtime,
                    "size": _claude_md_size(content)})


# ── Memory API ──
#
# Claude Code's auto memory lives outside the project, in
# <config>/projects/<munged cwd>/memory/: one fact per *.md file plus a
# MEMORY.md index. Only the index loads at session start, and only its first
# 200 lines / 25 KB; files reach a session through the index. "Retire" moves a
# file into memory/_archived/ and drops its index line (kept so restore can
# put it back). Review marks live in the IDE's data dir, never in the files.

MEMORY_INDEX_MAX_LINES = 200
MEMORY_INDEX_MAX_BYTES = 25 * 1024
MEMORY_REVIEWS_FILE = DATA_DIR / "memory_reviews.json"
_MEMORY_FILE_RE = re.compile(r"^[A-Za-z0-9._\-]+\.md$")
_INDEX_LINK_RE = re.compile(r"\]\(([^)\s]+\.md)\)")


def _load_memory_reviews():
    try:
        data = json.loads(MEMORY_REVIEWS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = {}
    data.setdefault("reviews", {})
    data.setdefault("archived", [])
    return data


def _save_memory_reviews(data):
    MEMORY_REVIEWS_FILE.write_text(json.dumps(data, indent=1), encoding="utf-8")


# Pseudo-project for the Memory tab's "Home folder" view: memories of sessions
# run in the user's home folder (a plain terminal running `claude`, or an IDE
# tab started with no project selected). No IDE project points there on
# purpose - the IDE would create a CLAUDE.md in it, and Claude Code loads
# parent-folder CLAUDE.md files into every workspace beneath the home folder.
HOME_MEMORY_SCOPE = "__home__"


def _memory_dirs(project):
    """(account, memory dir) for the project's working dir in every config root."""
    wd = str(Path.home()) if project == HOME_MEMORY_SCOPE else _get_project_working_dir(project)
    if not wd:
        return []
    munged = _claude_project_dirname(wd)
    return [(account, root / munged / "memory") for account, root in _transcript_roots()]


def _resolve_memory_file(project, account, filename, archived=False):
    """Validated path of one memory file, or None. Never accepts a free path."""
    if not filename or not _MEMORY_FILE_RE.match(filename):
        return None
    for acct, mdir in _memory_dirs(project):
        if acct == (account or "Default"):
            return (mdir / "_archived" / filename) if archived else (mdir / filename)
    return None


def _parse_memory_frontmatter(text):
    meta = {"name": "", "description": "", "type": ""}
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n", text, re.S)
    if not m:
        return meta
    for line in m.group(1).splitlines():
        km = re.match(r"^\s*(name|description|type)\s*:\s*(.*)$", line)
        if km and not meta[km.group(1)]:
            val = km.group(2).strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                val = val[1:-1].replace('\\"', '"')
            meta[km.group(1)] = val
    return meta


def _memory_sha(text):
    import hashlib
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@app.route("/api/projects/<project>/memory", methods=["GET"])
def api_project_memory(project):
    """List the project's memory files with review state and index health."""
    reviews = _load_memory_reviews()
    files, indexes, dirs = [], [], []
    for account, mdir in _memory_dirs(project):
        if not mdir.is_dir():
            continue
        dirs.append({"account": account, "path": str(mdir)})
        index_path = mdir / "MEMORY.md"
        index_text = index_path.read_text(encoding="utf-8", errors="replace") if index_path.exists() else ""
        index_lines = index_text.splitlines()
        linked = {}
        for n, line in enumerate(index_lines, start=1):
            for target in _INDEX_LINK_RE.findall(line):
                linked.setdefault(Path(target).name, n)
        on_disk = set()
        for f in sorted(mdir.glob("*.md")):
            if f.name == "MEMORY.md":
                continue
            on_disk.add(f.name)
            text = f.read_text(encoding="utf-8", errors="replace")
            meta = _parse_memory_frontmatter(text)
            rev = reviews["reviews"].get(str(f))
            index_line = linked.get(f.name)
            files.append({
                "file": f.name, "account": account, "path": str(f),
                "name": meta["name"] or f.stem, "description": meta["description"],
                "type": meta["type"] or "unknown",
                "modified": datetime.fromtimestamp(f.stat().st_mtime).isoformat(timespec="seconds"),
                "lines": len(text.splitlines()), "size": len(text.encode("utf-8")),
                "in_index": index_line is not None,
                "past_index_cutoff": bool(index_line and index_line > MEMORY_INDEX_MAX_LINES),
                "reviewed_at": rev.get("reviewed_at") if rev else None,
                "changed_since_review": bool(rev and rev.get("sha") != _memory_sha(text)),
            })
        indexes.append({
            "account": account, "exists": index_path.exists(),
            "lines": len(index_lines), "bytes": len(index_text.encode("utf-8")),
            "over_limit": len(index_lines) > MEMORY_INDEX_MAX_LINES
                          or len(index_text.encode("utf-8")) > MEMORY_INDEX_MAX_BYTES,
            "dangling": sorted(name for name in linked if name not in on_disk),
        })
    my_dirs = {str(d) for _, d in _memory_dirs(project)}
    archived = [a for a in reviews.get("archived", []) if a.get("memory_dir") in my_dirs and not a.get("restored_at")]
    return jsonify({"files": files, "indexes": indexes, "dirs": dirs, "archived": archived,
                    "limits": {"index_lines": MEMORY_INDEX_MAX_LINES, "index_bytes": MEMORY_INDEX_MAX_BYTES}})


@app.route("/api/memory/file", methods=["GET"])
def api_memory_file_get():
    p = request.args
    path = _resolve_memory_file(p.get("project"), p.get("account"), p.get("file"), p.get("archived") == "1")
    if not path or not path.exists():
        return jsonify({"error": "memory file not found"}), 404
    return jsonify({"content": path.read_text(encoding="utf-8", errors="replace"),
                    "mtime": path.stat().st_mtime, "path": str(path)})


@app.route("/api/memory/file", methods=["PUT"])
def api_memory_file_put():
    data = request.json or {}
    path = _resolve_memory_file(data.get("project"), data.get("account"), data.get("file"))
    if not path or not path.exists():
        return jsonify({"error": "memory file not found"}), 404
    known = data.get("known_mtime")
    if known is not None and abs(path.stat().st_mtime - float(known)) > 0.001:
        # A session in this project may have rewritten the file while it was open
        return jsonify({"error": "changed on disk", "content": path.read_text(encoding="utf-8", errors="replace"),
                        "mtime": path.stat().st_mtime}), 409
    path.write_text(data.get("content", ""), encoding="utf-8")
    return jsonify({"status": "saved", "mtime": path.stat().st_mtime})


@app.route("/api/memory/review", methods=["POST"])
def api_memory_review():
    data = request.json or {}
    path = _resolve_memory_file(data.get("project"), data.get("account"), data.get("file"))
    if not path or not path.exists():
        return jsonify({"error": "memory file not found"}), 404
    reviews = _load_memory_reviews()
    stamp = datetime.now().isoformat(timespec="seconds")
    reviews["reviews"][str(path)] = {"reviewed_at": stamp,
                                     "sha": _memory_sha(path.read_text(encoding="utf-8", errors="replace"))}
    _save_memory_reviews(reviews)
    return jsonify({"status": "reviewed", "reviewed_at": stamp})


@app.route("/api/memory/archive", methods=["POST"])
def api_memory_archive():
    """Retire a memory: move it to memory/_archived/ and remove its index line."""
    data = request.json or {}
    path = _resolve_memory_file(data.get("project"), data.get("account"), data.get("file"))
    if not path or not path.exists():
        return jsonify({"error": "memory file not found"}), 404
    mdir = path.parent
    arch_dir = mdir / "_archived"
    arch_dir.mkdir(exist_ok=True)
    dest = arch_dir / path.name
    if dest.exists():
        dest = arch_dir / f"{path.stem}.{datetime.now().strftime('%Y%m%d_%H%M%S')}.md"
    removed_lines = []
    index_path = mdir / "MEMORY.md"
    if index_path.exists():
        kept = []
        for line in index_path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True):
            if any(Path(t).name == path.name for t in _INDEX_LINK_RE.findall(line)):
                removed_lines.append(line.rstrip("\r\n"))
            else:
                kept.append(line)
        if removed_lines:
            index_path.write_text("".join(kept), encoding="utf-8")
    shutil.move(str(path), str(dest))
    reviews = _load_memory_reviews()
    reviews.setdefault("archived", []).append({
        "file": path.name, "archived_file": dest.name, "account": data.get("account") or "Default",
        "memory_dir": str(mdir), "index_lines": removed_lines,
        "archived_at": datetime.now().isoformat(timespec="seconds")})
    reviews["reviews"].pop(str(path), None)
    _save_memory_reviews(reviews)
    return jsonify({"status": "archived", "archived_file": dest.name, "index_lines_removed": len(removed_lines)})


@app.route("/api/memory/restore", methods=["POST"])
def api_memory_restore():
    """Undo a retire: move the file back and re-add its index line(s)."""
    data = request.json or {}
    reviews = _load_memory_reviews()
    my_dirs = {str(d) for _, d in _memory_dirs(data.get("project"))}
    rec = next((a for a in reviews.get("archived", [])
                if a.get("archived_file") == data.get("archived_file") and a.get("memory_dir") in my_dirs
                and not a.get("restored_at")), None)
    if not rec or not _MEMORY_FILE_RE.match(rec["archived_file"]):
        return jsonify({"error": "archived memory not found"}), 404
    mdir = Path(rec["memory_dir"])
    src, dest = mdir / "_archived" / rec["archived_file"], mdir / rec["file"]
    if not src.exists():
        return jsonify({"error": "archived file is missing on disk"}), 404
    if dest.exists():
        return jsonify({"error": f"{rec['file']} already exists; rename or retire it first"}), 409
    shutil.move(str(src), str(dest))
    if rec.get("index_lines"):
        index_path = mdir / "MEMORY.md"
        existing = index_path.read_text(encoding="utf-8", errors="replace") if index_path.exists() else ""
        sep = "" if (not existing or existing.endswith("\n")) else "\n"
        index_path.write_text(existing + sep + "\n".join(rec["index_lines"]) + "\n", encoding="utf-8")
    rec["restored_at"] = datetime.now().isoformat(timespec="seconds")
    _save_memory_reviews(reviews)
    return jsonify({"status": "restored", "file": rec["file"]})


# ── Search API ──

@app.route("/api/search", methods=["GET"])
def api_search():
    query = request.args.get("q", "").lower()
    if not query:
        return jsonify([])

    results = []
    for project_dir in PROJECTS_DIR.iterdir():
        if not project_dir.is_dir():
            continue
        sessions_dir = project_dir / "sessions"
        if not sessions_dir.exists():
            continue
        for fp in sessions_dir.glob("*.json"):
            try:
                with open(fp, "r", encoding="utf-8") as f:
                    data = json.load(f)
                transcript = data.get("raw_transcript", "").lower()
                summary = data.get("summary", "").lower()
                if query in transcript or query in summary:
                    # Find snippet around match; fall back to the summary
                    # when the match is only in the summary (find() = -1
                    # would otherwise slice a meaningless snippet).
                    idx = transcript.find(query)
                    if idx >= 0:
                        start = max(0, idx - 100)
                        end = min(len(transcript), idx + len(query) + 100)
                        snippet = transcript[start:end]
                    else:
                        snippet = data.get("summary", "")

                    results.append({
                        "project": project_dir.name,
                        "session_id": data["id"],
                        "created": data["created"],
                        "summary": data.get("summary", ""),
                        "snippet": f"...{snippet}...",
                    })
            except Exception:
                continue

    return jsonify(results[:50])


# ── Import External Session API ──

@app.route("/api/local-sessions", methods=["GET"])
def api_list_local_sessions():
    """List all Claude Code sessions found in ~/.claude/history.jsonl."""
    history_file = Path.home() / ".claude" / "history.jsonl"
    if not history_file.exists():
        return jsonify([])

    sessions = {}
    try:
        with open(history_file, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                sid = entry.get("sessionId", "")
                if not sid:
                    continue
                ts = entry.get("timestamp", 0)
                if sid not in sessions:
                    sessions[sid] = {
                        "sessionId": sid,
                        "project": entry.get("project", ""),
                        "first_prompt": entry.get("display", "")[:120],
                        "timestamp": ts,
                        "prompt_count": 0,
                    }
                sessions[sid]["prompt_count"] += 1
                sessions[sid]["last_timestamp"] = ts
    except Exception as e:
        print(f"[IDE] Error reading history.jsonl: {e}")
        return jsonify([])

    # Sort by last activity, newest first
    result = sorted(sessions.values(),
                    key=lambda s: s.get("last_timestamp", 0), reverse=True)
    return jsonify(result)


def _claude_project_dirname(workdir):
    """Folder name Claude Code uses under <config>/projects for a given cwd.

    Claude Code munges the absolute cwd by replacing every non-alphanumeric
    character with "-" (C:/Users/gregg -> C--Users-gregg) and only looks
    for --resume transcripts under the folder for the CURRENT cwd.
    """
    return re.sub(r"[^A-Za-z0-9]", "-", os.path.normpath(str(workdir)))


def _transcript_roots():
    """(account, <config>/projects) for the default identity and every account."""
    roots = [("Default", CLAUDE_PROJECTS_DIR)]
    for acct in load_settings().get("accounts", []):
        cfg = acct.get("config_dir")
        if cfg:
            roots.append((acct.get("name") or "Default", Path(cfg) / "projects"))
    return roots


def _find_transcript(session_id):
    """Locate <session_id>.jsonl in any account's projects dir -> (path, account)."""
    for account, root in _transcript_roots():
        if not root.exists():
            continue
        for path in root.glob(f"*/{session_id}.jsonl"):
            return path, account
    return None, None


def _place_transcript_for_workdir(src, workdir):
    """Make `claude --resume` launched from workdir find the transcript at src.

    Copies it into workdir's munged folder (same config root) unless it is
    already there. The original is left untouched; the copy becomes the live
    transcript once resumed from workdir. Returns the path resume will use.
    """
    dest_dir = src.parent.parent / _claude_project_dirname(workdir)
    dest = dest_dir / src.name
    if dest_dir.name == src.parent.name or dest.exists():
        return dest
    dest_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dest)
    print(f"[IDE] Copied transcript {src.name} -> {dest_dir.name}/ so it resumes from {workdir}")
    return dest


@app.route("/api/import-session", methods=["POST"])
def api_import_session():
    """Import an external Claude Code session as a new IDE project.

    Claude Code only resumes a session from the cwd it was recorded under, so
    when the IDE project runs somewhere else the transcript is copied into
    that directory's projects folder before the record is written.
    """
    data = request.json
    session_id = data.get("session_id", "").strip()
    project_name = data.get("project_name", "").strip().replace(" ", "-").lower()
    display_name = data.get("display_name", "").strip() or project_name
    original_dir = data.get("working_directory", "").strip()

    # Clean up session_id — user might paste "claude --resume <uuid>" instead of just the UUID
    if session_id.startswith("claude"):
        parts = session_id.split()
        session_id = parts[-1]  # Take the last part (the UUID)

    if not session_id or not project_name:
        return jsonify({"error": "Session ID and project name are required"}), 400

    # Check if project already exists
    project_dir = PROJECTS_DIR / project_name
    if project_dir.exists():
        return jsonify({"error": f"Project '{project_name}' already exists"}), 409

    # A record without a transcript can never be resumed - refuse up front
    transcript, account = _find_transcript(session_id)
    if not transcript:
        return jsonify({"error": f"No Claude Code transcript found for session {session_id} "
                                 "(searched ~/.claude/projects and every configured account)"}), 404

    # Determine working directory for the IDE project
    # For resume to work, we must track the ORIGINAL directory where the session ran
    if original_dir and os.path.isdir(original_dir):
        working_directory = original_dir
    else:
        working_directory = str(WORKSPACES_BASE / project_name)
        os.makedirs(working_directory, exist_ok=True)

    # Put the transcript where --resume will look from working_directory.
    # Done before create_project so a copy failure leaves nothing half-made.
    try:
        _place_transcript_for_workdir(transcript, working_directory)
    except OSError as e:
        return jsonify({"error": f"Could not copy the transcript into the workspace: {e}"}), 500

    # Create the IDE project
    meta = create_project(project_name, display_name, "", working_directory)

    # Create a session record so it appears in the project's session list.
    # working_directory is where resume runs; account is where the transcript
    # lives (resume must use the same identity that recorded it).
    session_record = {
        "id": f"sess_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}",
        "project": project_name,
        "claude_session_id": session_id,
        "created": datetime.now().isoformat(),
        "ended": "",
        "working_directory": working_directory,
        "account": account,
        "summary": data.get("summary", "Imported session"),
        "tags": ["imported"],
        "raw_transcript": "",
    }

    session_dir = project_dir / "sessions"
    session_dir.mkdir(parents=True, exist_ok=True)
    session_path = session_dir / f"{session_record['id']}.json"
    with open(session_path, "w", encoding="utf-8") as f:
        json.dump(session_record, f, indent=2, ensure_ascii=False)

    print(f"[IDE] Imported session {session_id} as project '{project_name}'")

    return jsonify({
        "status": "imported",
        "project": project_name,
        "session_id": session_record["id"],
        "claude_session_id": session_id,
        "working_directory": working_directory,
    }), 201


# ─── WebSocket Events ──────────────────────────────────────────────────────

@socketio.on("connect")
def on_connect():
    print(f"[IDE] Client connected: {request.sid}")


# How long a terminal survives without a browser attached (refresh, tab
# close, navigation) before it is auto-saved and killed. A page refresh
# reattaches within a second or two; the grace period is the safety net.
ORPHAN_GRACE_SECONDS = int(os.getenv("CLAUDE_IDE_ORPHAN_GRACE", "90"))


def _reap_orphan(term_id):
    """Grace period expired with nobody reattached - save and kill."""
    info = active_terminals.get(term_id)
    if not info or info.get("sid"):
        return  # gone already, or reattached in time
    record = _kill_terminal(term_id)
    if record:
        save_session(record, record.get("project"))
        print(f"[IDE] Orphaned terminal {term_id} auto-saved and killed after {ORPHAN_GRACE_SECONDS}s")


@socketio.on("disconnect")
def on_disconnect():
    import threading
    sid = request.sid
    print(f"[IDE] Client disconnected: {sid}")
    # Don't kill sessions on disconnect - orphan them with a grace timer so
    # a page refresh (or accidental navigation) can reattach and keep them.
    for tid in _terminal_ids_for_sid(sid):
        info = active_terminals.get(tid)
        if not info:
            continue
        info["sid"] = None
        info["orphaned_at"] = time.time()
        timer = threading.Timer(ORPHAN_GRACE_SECONDS, _reap_orphan, args=(tid,))
        timer.daemon = True
        info["orphan_timer"] = timer
        timer.start()
        print(f"[IDE] Terminal {tid} orphaned - reattach within {ORPHAN_GRACE_SECONDS}s or it auto-saves")


@socketio.on("reattach_terminal")
def on_reattach_terminal(data):
    """Rebind an orphaned terminal to a new socket (page refresh survival)."""
    sid = request.sid
    tid = (data or {}).get("terminal_id")
    info = active_terminals.get(tid)
    if not info:
        emit("terminal_error", {"terminal_id": tid, "code": "not_running",
                                "message": "Session is no longer running"})
        return
    if info.get("sid"):
        emit("terminal_error", {"terminal_id": tid, "code": "attached_elsewhere",
                                "message": "Session is attached to another window"})
        return

    timer = info.pop("orphan_timer", None)
    if timer:
        timer.cancel()
    info.pop("orphaned_at", None)
    info["sid"] = sid

    record = info["record"]
    # Replay the output tail so the screen isn't blank; the client then sends
    # a resize nudge which makes the TUI repaint itself at the current size.
    tail = "".join(record.get("raw_output", []))[-200000:]
    if tail:
        emit("terminal_output", {"terminal_id": tid, "data": tail})
    emit("terminal_ready", {
        "status": "reattached",
        "terminal_id": tid,
        "claude_session_id": record.get("claude_session_id"),
        "working_directory": record.get("working_directory"),
    })
    print(f"[IDE] Terminal {tid} reattached to {sid}")


def _permission_mode_flags(mode):
    """Map a permission mode name to Claude Code CLI flags.

    CLI flags override the user's settings.json, so "default" must send
    NO flags - that is what lets the user's own defaultMode (e.g.
    bypassPermissions in ~/.claude/settings.json) take effect.
    "askPermissions" sends an explicit --permission-mode manual so it
    forces prompting even when the user's global default is permissive.
    """
    if mode == "autoAcceptEdits":
        return " --permission-mode acceptEdits"
    elif mode == "planMode":
        return " --permission-mode plan"
    elif mode == "bypassPermissions":
        return " --dangerously-skip-permissions"
    elif mode == "askPermissions":
        return " --permission-mode manual"
    # "default": no extra flags - the user's settings.json decides
    return ""


@socketio.on("start_terminal")
def on_start_terminal(data):
    """Start a new Claude Code terminal session."""
    sid = request.sid
    project = data.get("project")
    term_id = data.get("terminal_id") or uuid.uuid4().hex
    # Fall back to "default" (no CLI flags) when the field is missing, e.g. a
    # stale cached frontend - never force prompting unless explicitly chosen.
    permission_mode = data.get("permission_mode", "default")
    project_path = None

    if project:
        meta = _read_project_meta(project)
        if meta:
            wd = meta.get("working_directory", "")
            if wd and os.path.isdir(wd):
                project_path = wd

    # Generate a Claude session ID so we can resume later via claude --resume
    claude_session_id = str(uuid.uuid4())
    cmd = f"{CLAUDE_CMD} --session-id {claude_session_id}{_permission_mode_flags(permission_mode)}"

    if not _account_available(data.get("account")):
        emit("terminal_error", {"terminal_id": term_id,
                                "message": "The secondary billing account has no API key. Add one in Settings > Billing accounts."})
        return
    spawned = _spawn_terminal(sid, project_path, cmd=cmd, claude_session_id=claude_session_id,
                              term_id=term_id, account=data.get("account"))
    if spawned:
        active_terminals[spawned]["record"]["project"] = project
        emit("terminal_ready", {
            "status": "ok",
            "terminal_id": spawned,
            "claude_session_id": claude_session_id,
            "working_directory": project_path or str(Path.home()),
        })
    else:
        emit("terminal_error", {"terminal_id": term_id, "message": "Failed to spawn terminal"})


@socketio.on("resume_session")
def on_resume_session(data):
    """Resume a previous session using Claude Code's native --resume flag."""
    sid = request.sid
    project = data.get("project")
    term_id = data.get("terminal_id") or uuid.uuid4().hex
    claude_session_id = data.get("claude_session_id", "")
    permission_mode = data.get("permission_mode", "default")
    session_wd = data.get("working_directory", "")
    project_path = None

    # Clean up session ID — strip "claude --resume" prefix if present
    if claude_session_id.startswith("claude"):
        claude_session_id = claude_session_id.split()[-1]

    if not claude_session_id:
        emit("terminal_error", {"terminal_id": term_id, "message": "No Claude session ID found for this session"})
        return

    # Refuse to open the same Claude session twice - two processes would be
    # writing the same conversation transcript.
    for other in active_terminals.values():
        if other["record"].get("claude_session_id") == claude_session_id:
            emit("terminal_error", {
                "terminal_id": term_id,
                "code": "already_open",
                "message": "This session is already open in another tab",
            })
            return

    # Prefer the session's original working directory (where Claude stored the
    # conversation), then fall back to the project's configured directory.
    if session_wd and os.path.isdir(session_wd):
        project_path = session_wd
    elif project:
        meta = _read_project_meta(project)
        if meta:
            wd = meta.get("working_directory", "")
            if wd and os.path.isdir(wd):
                project_path = wd

    # A resumed session must run under the account that created it - the
    # conversation transcript lives in that account's config dir.
    cmd = f"{CLAUDE_CMD} --resume {claude_session_id}{_permission_mode_flags(permission_mode)}"
    if not _account_available(data.get("account")):
        emit("terminal_error", {"terminal_id": term_id,
                                "message": "This session was billed to the secondary account, which has no API key now. Add one in Settings > Billing accounts."})
        return
    spawned = _spawn_terminal(sid, project_path, cmd=cmd, claude_session_id=claude_session_id,
                              term_id=term_id, account=data.get("account"))
    if spawned:
        active_terminals[spawned]["record"]["project"] = project
        # Carry the saved session's display name into the live record so tab
        # tooltips (and reattach after a page refresh) can show it.
        active_terminals[spawned]["record"]["summary"] = data.get("summary", "")
        emit("terminal_ready", {
            "status": "ok",
            "terminal_id": spawned,
            "claude_session_id": claude_session_id,
            "working_directory": project_path or str(Path.home()),
        })
    else:
        emit("terminal_error", {"terminal_id": term_id, "message": "Failed to spawn terminal"})


@socketio.on("terminal_input")
def on_terminal_input(data):
    """Receive keyboard input from the browser terminal."""
    tid = _resolve_terminal_id(request.sid, data)
    if tid:
        _write_to_terminal(tid, data.get("data", ""))


@socketio.on("resize_terminal")
def on_resize(data):
    """Handle terminal resize events."""
    tid = _resolve_terminal_id(request.sid, data)
    info = active_terminals.get(tid) if tid else None
    if not info:
        return
    rows = data.get("rows", 24)
    cols = data.get("cols", 80)
    # Remember the terminal size so transcript cleaning can replay the raw
    # output through a virtual screen of the SAME width (see _clean_transcript)
    info["record"]["cols"] = cols
    info["record"]["rows"] = rows
    try:
        if info["type"] == "winpty":
            info["proc"].setwinsize(rows, cols)
        elif info["type"] == "pty":
            import struct
            import fcntl
            import termios
            winsize = struct.pack("HHHH", rows, cols, 0, 0)
            fcntl.ioctl(info["master_fd"], termios.TIOCSWINSZ, winsize)
    except Exception:
        pass


@socketio.on("stop_terminal")
def on_stop_terminal(data):
    """Stop a terminal and save its session."""
    sid = request.sid
    project = data.get("project")
    tid = _resolve_terminal_id(sid, data, allow_orphaned=True)
    record = _kill_terminal(tid) if tid else None
    if record:
        record["summary"] = data.get("summary", "")
        record["tags"] = data.get("tags", [])
        filepath = save_session(record, project)
        emit("session_saved", {"terminal_id": tid, "filepath": filepath, "id": record["id"]})
    else:
        # Never fail silently - the user just clicked Stop & Save and needs
        # to know nothing was there to save (e.g. the process already exited
        # and was auto-saved by _finalize_exited_terminal).
        emit("terminal_error", {
            "terminal_id": (data or {}).get("terminal_id"),
            "code": "not_running",
            "message": "Session already ended - nothing left to save",
        })


@socketio.on("discard_terminal")
def on_discard_terminal(data):
    """Stop a terminal without saving."""
    sid = request.sid
    tid = _resolve_terminal_id(sid, data, allow_orphaned=True)
    if tid:
        _kill_terminal(tid)  # Kill process, discard the record
        print(f"[IDE] Session discarded by user: {sid} terminal {tid}")


# ─── Entry Point ────────────────────────────────────────────────────────────

if __name__ == "__main__":
    # Werkzeug prints a "development server" warning on startup; this server is
    # localhost-only by design, so drop that one message (request logs still show)
    import logging
    logging.getLogger("werkzeug").addFilter(
        lambda record: "development server" not in record.getMessage()
    )
    print("=" * 50)
    print("  Claude Code IDE")
    print(f"  Running as admin: {_is_admin()}")
    port = int(os.getenv("CLAUDE_IDE_PORT", 5050))
    print(f"  Open http://localhost:{port} in your browser")
    print(f"  Data directory: {DATA_DIR}")
    print("=" * 50)
    socketio.run(app, host="127.0.0.1", port=port, debug=False, allow_unsafe_werkzeug=True)
