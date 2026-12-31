# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

**Claude Code IDE** - A local web IDE that wraps Claude Code's CLI with real-time terminal emulation, project/session management, file processing, and MCP integration. Built in Python (Flask) and vanilla JavaScript - no frameworks, no Electron, no cloud dependencies.

**Repos (two, always kept identical):**
- https://github.com/Powellga/Claude-Code-IDE.git
- https://github.com/Temark-International/Claude-Code-IDE.git

**Rule: every push must update BOTH repos.** The `origin` remote fetches from Powellga and has both URLs as push targets, so `git push origin master` updates both at once. Never push to only one, never remove either push URL, and after pushing confirm both show the same commit (`git ls-remote <each url> refs/heads/master`).

## Running the Server

```bash
# Activate venv and start (runs backup first)
start-ide.bat

# Or manually:
.venv\Scripts\activate
python app.py
```

Server runs on **http://localhost:5050** (not 5000 despite the docstring in app.py). Requires admin elevation on Windows - `app.py` auto-elevates via UAC on startup. Restart the server to pick up backend changes. Frontend changes (JS/CSS/HTML) reload in the browser.

## Validating Changes

```bash
# Python syntax check
python -c "import ast; ast.parse(open('app.py').read()); print('OK')"

# JavaScript syntax check
node -c static/js/app.js

# Run the backup system
python backup.py
python backup.py --restore      # list backups
python backup.py --restore 0    # restore most recent
```

There are no automated tests or linters configured. The `test_*.py` files are one-off scripts for specific issues (admin inheritance, child processes), not a test suite.

## Development Workflow

- Before each significant build, create a git tag `restore-point-<name>` and push it (it reaches both repos).
- Test on a second server instance (`CLAUDE_IDE_PORT=5051`, optionally a lower `CLAUDE_IDE_ORPHAN_GRACE`) and check the UI with claude-in-chrome. Never restart the live server on 5050 to test: the Claude session doing the work runs inside it. Both servers share `data/`, so test write actions on throwaway data.
- Bump the `?v=` cache-busters on `app.js` and `style.css` in index.html for every frontend change. Flask now reloads index.html on change (`TEMPLATES_AUTO_RELOAD`, added 2026-10-21) but a server started before that setting still caches it, so wire new elements with `getElementById(...)?.` (2026-10-21: new JS against a cached old index.html threw on a missing button during init, which stopped the sidebar from loading).
- **Decided, do not re-propose:** the Compare tab (removed), Telegram notifications (rejected; alerts stay in the browser and IDE), a "changes this session" review panel (rejected; git and restore points cover it), and auto-opening a browser from start-ide.bat (removed on purpose).
- Ideas never scheduled, open only if Gregg asks: @-file and slash-command input helpers, an auth layer for remote or phone access, incremental JSONL parsing to speed up the usage refresh.

## Architecture

Single-page app: Flask backend serves one HTML page. Browser connects via Socket.IO WebSocket for terminal I/O, plus REST API for everything else.

```
Browser (xterm.js + vanilla JS + Socket.IO client)
    |
    v  WebSocket + REST API
    |
Flask/SocketIO Server (app.py)
    |
    +-- PTY process (pywinpty on Windows, pty on Unix, subprocess fallback)
    |       \-- Claude Code CLI (--session-id / --resume)
    |
    +-- pyte (virtual terminal emulator for transcript cleaning)
    |
    +-- JSON file storage (data/projects/, data/settings.json)
```

## Key Files

| File | Lines | Role |
|------|-------|------|
| `app.py` | ~1520 | Entire backend: PTY management, session persistence, project CRUD, all REST endpoints, all WebSocket events |
| `static/js/app.js` | ~1880 | Entire frontend: terminal setup, Socket.IO client, sidebar, tabs, modals, context menus, file tree, git panel |
| `templates/index.html` | ~313 | Single-page layout: tabs, modals, panels (Jinja2 but minimal templating) |
| `static/css/style.css` | ~778 | Dark theme using CSS custom properties |
| `conpty_process.py` | ~430 | EXPERIMENTAL, not imported by app.py. Direct Windows ConPTY API via ctypes, kept as a fallback if pywinpty ever breaks admin inheritance. Has a known blocking-read issue (see its docstring) that must be fixed before wiring it in |
| `backup.py` | ~231 | Local zip snapshots + git push to a separate backup repo |
| `start-ide.bat` | Launcher | Checks admin, activates venv, runs backup, starts server (deliberately does NOT auto-open a browser - stacked-up IDE pages each auto-resume sessions on server restart, which is how duplicate sessions happened) |

## Backend Structure (app.py)

The backend is one file organized into labeled sections:

1. **Admin Elevation** (lines ~25-68) - Auto-elevates to admin via UAC on Windows startup
2. **Configuration** (lines ~70-83) - `BASE_DIR`, `DATA_DIR`, `PROJECTS_DIR`, env vars
3. **Flask App** (lines ~85-92) - App + SocketIO init, `active_terminals` dict keyed by `terminal_id` (NOT socket sid - one browser page can hold up to 8 concurrent session tabs; each entry stores its owning `sid` for output routing and disconnect cleanup)
4. **Terminal Management** (lines ~95-277) - `_spawn_terminal()`, `_write_to_terminal()`, `_kill_terminal()` with three backends: winpty, pty, subprocess
5. **Session Persistence** (lines ~280-373) - Save/load/list sessions, `_clean_transcript()` via pyte
6. **Project Management** (lines ~375-465) - CRUD for projects, auto-creates CLAUDE.md in working dirs
7. **Settings** (lines ~468-482) - Load/save settings JSON
8. **REST Routes** (lines ~483-1372) - All `/api/*` endpoints
9. **WebSocket Events** - `start_terminal`, `resume_session`, `reattach_terminal`, `terminal_input`, `resize_terminal`, `stop_terminal`, `discard_terminal`. Every event carries a `terminal_id` (client-generated for start/resume); `_resolve_terminal_id()` validates ownership and falls back to the connection's only terminal when the field is missing (legacy frontend). Disconnect does NOT kill sessions: it orphans them (`sid = None`) with a grace timer (`CLAUDE_IDE_ORPHAN_GRACE`, default 90s). A reloading page fetches `GET /api/active-terminals` and reattaches via `reattach_terminal`, which cancels the reaper, rebinds the sid, replays the output tail, and the client sends a resize nudge to make the TUI repaint. Only when the grace expires does `_reap_orphan()` auto-save and kill. PTY reader threads resolve the terminal's CURRENT sid per emit (`_current_sid()`) - never capture the spawn-time sid. Session lifecycle invariants: a Claude process that exits on its own is finalized by the reader thread's `_finalize_exited_terminal()` (saves the record, removes the entry, emits `session_saved`) - stop/discard/reap pop the entry via `_kill_terminal()` BEFORE the process dies, so the identity check makes finalize a no-op for them (discards stay discarded). `_spawn_terminal()` kills and saves any existing entry under a reused term_id before spawning (never overwrite - the old PTY would interleave output into the new tab and its record would be lost). Stop/discard resolve with `allow_orphaned=True` so they work right after a reconnect; a stop with nothing to save emits a `terminal_error` instead of silence. Client reconnects REATTACH first and only fall back to `resume_session` when the server answers `code: "not_running"` (`sess.resumeFallback` in app.js) - resuming while the orphaned terminal is still alive gets refused as already-open and the session would die at grace expiry
10. **Usage API** - `/api/usage` parses Claude Code's own jsonl transcripts matched to IDE sessions - scans `~/.claude/projects` PLUS every configured account's `<config_dir>/projects`. Streamed responses repeat identical usage per message id - dedupe by id before summing; tokens are bucketed PER MODEL so estimated cost can be priced from `DEFAULT_MODEL_PRICING` (prefix-matched on model id, overridable via `model_pricing` in settings.json). Cached by mtime+size in `data/usage_cache.json`; entries without a `models` key are the old flat format and re-parse automatically. Billing periods (2026-10-25): the parse also keeps a per-local-day, per-model breakdown (`days`, from each message's timestamp; cache entries without it re-parse) so every cost window splits by message date: This/Last billing period, Last 7/30 days, the daily chart, and per-project/per-account This period / Last period / Last 30 days columns (project sums equal the totals). Renewal day is `billing_cycle_day` in settings.json (1-28, default 1), edited in the Usage toolbar. Each project also carries `daily` (last 30 days, per-day cost); clicking a project row in the Usage tab opens its 30-day cost chart and per-day list (expanded rows kept in `usageExpandedProjects`)
11. **Billing accounts** - two generic slots in settings.json `billing: {primary|secondary: {label, api_key_file, key_hint}}`, edited in Settings > Billing accounts. Account names: `"Default"` = primary (no key = the user's Claude Code login; key = ANTHROPIC_API_KEY), `"Secondary"` = secondary (offered by the toggle only once it has a key). A key pasted in Settings is written by `_store_slot_key()` to `KEYS_DIR` (`~/.claude-ide/keys/<slot>.key`, ACL'd to the user) - never into settings.json (mirrored to the backup repo); `_public_settings()` strips keys and paths from every `/api/settings` response (browser gets `has_key` + `key_hint`), a blank key on PUT keeps the saved one, `clear_key` removes it. `_account_env()` resolves a slot to its key and calls `_ensure_api_key_approved()`, which adds the key's last 20 chars to `customApiKeyResponses.approved` in `~/.claude.json` (writes only if missing) - otherwise Claude Code asks once with "No" preselected and falls back to the subscription. `_account_available()` makes start/resume refuse "Secondary" without a key (it would silently bill the primary). Legacy `accounts: [{name, config_dir, api_key, api_key_file}]` entries still resolve (no UI). The account is chosen PER TAB: `sess.nextAccount` (new tabs = "Default"), set by the `.acct-toggle` overlay on each idle terminal (`renderAccountToggle()`, hidden while `sess.running || sess.starting` or when only one account exists) or the status-bar selector, which acts on the active tab; labels via `accountDisplayName()`. Each session records its `account`; resume MUST use the session's original account, passed from the saved record - never the tab toggle

## Frontend Structure (app.js)

Vanilla JS, no build step. Key patterns:
- All state is in module-level variables (e.g., `activeProject`, `socket`)
- Multi-session tabs: `termSessions` maps `terminal_id` -> session object (own xterm instance, container div, tab element, project, running flag). `activeSess()` returns the active tab's session; toolbar buttons and upload/screenshot/import prompts always target the active tab. A tab captures its project from the sidebar at spawn time - changing the sidebar later never affects a running tab. Never reintroduce a global `terminal`/`isTerminalRunning` singleton. Tab labels are the session UUID (short form) - deliberately, several tabs on one project are otherwise indistinguishable; project/account/full UUID live in the tooltip
- Duplicate-session protection: `resumeInTab()` switches to an existing tab holding that claude_session_id (or reuses an idle one), and the server refuses `resume_session` for an id already live in `active_terminals`. Both layers exist because multiple open IDE pages each auto-resume on server-restart reconnect - keep both
- Refresh survival: the initial tab is NOT created at DOMContentLoaded - `bootstrapSessionTabs()` runs on first socket connect, reattaches any orphaned terminals from `/api/active-terminals` (reusing the server's terminal_id as the tab id), and only falls back to a blank tab. Subsequent reconnects (server restart) use the per-session `wasRunningBeforeDisconnect` auto-resume path instead
- Paste: Ctrl+V goes through `pasteClipboardIntoSession()` - an image on the clipboard is uploaded to the tab's project directory (`pasted_image_YYYYMMDD_HHMMSS.*`) and Claude is prompted to analyze it; text falls through to a terminal paste. Upload, screenshot and Import Conversation also write to the active tab's project via `dropTargetProject()` (fixed 2026-10-31: they used the sidebar project, so the file landed in one workdir and the prompt went to a session in another)
- Editor pane: ONE shared Monaco instance (lazy CDN load) and one pane in the DOM, but open/closed + open-files state lives per session tab in `sess.editor`; `applyEditorPane(sess)` re-renders it on tab switch. Models are cached per file path in `editorModels` and shared across tabs. Saves send `known_mtime` and handle 409 (changed on disk) with an overwrite/reload choice - keep that guard, Claude edits the same files
- Permission mode: persisted in `localStorage` (key `permissionMode`, default `"default"`). Modes become CLI flags only at session spawn via `_permission_mode_flags()` in app.py - `"default"` sends NO flags so the user's settings.json `defaultMode` applies (CLI flags override settings files, so never send flags unless the user explicitly picked a mode). Changing the selector never affects an already-running session; the UI shows a toast saying so
- Socket.IO events for terminal I/O: `terminal_output`, `terminal_input`, `terminal_ready`, `terminal_exit`
- Terminal size: the server spawns every PTY at 80x24, so the `terminal_ready` handler must send the real panel size on start and resume as well as on reattach (fixed 2026-12-22: without it, panels narrower than 80 columns showed garbled, overlapping text until resized)
- REST calls via `fetch()` to `/api/*` endpoints
- Context menus built dynamically on right-click for projects and sessions
- Tabs: Terminal, Session Viewer, CLAUDE.md Editor, Memory, Git (status/diffs + Open Repo button with multi-remote chooser + rendered README viewer), Usage

## Data Storage

```
data/
  settings.json              # IDE settings (claude_cmd, default_project, font_size, notification toggles)
  usage_cache.json           # Parsed token usage per claude_session_id, keyed by jsonl mtime+size
  memory_reviews.json        # Memory tab: review marks (path -> reviewed_at + sha) and retired-memory records (for restore)
  dreams/<run_id>/           # Dream reports: redacted digests, run.json (proposals + decisions), report.md
  global_claude_md_backups/  # Copy of ~/.claude/CLAUDE.md taken before each save from Settings (newest 30)
  projects/
    <project-name>/
      project.json           # Name, display_name, description, working_directory, pinned, created, work_related, urls[]
      sessions/
        sess_YYYYMMDD_HHMMSS_<hex>.json   # Session record with raw_transcript, claude_session_id, tags
  archived_projects/         # Archived projects (same structure); hidden from the projects list
  unsorted_sessions/         # Sessions saved without a project
```

Archiving moves the whole project folder between `projects/` and `archived_projects/` (`POST /api/projects/<name>/archive`, `GET /api/archived`, `POST /api/archived/<name>/unarchive`). All project.json reads/writes go through `_read_project_meta()` / `_write_project_meta()` - always use these helpers (UTF-8, corrupt-file tolerant) instead of opening the file directly.

## Critical Windows Patterns

- **Always use `encoding="utf-8"`** when reading/writing session JSON files. Raw PTY output contains escape sequences that crash Python's default cp1252 codec.
- **Admin elevation is required** - pywinpty needs it to properly spawn Claude Code. Admin token inheritance through pywinpty works correctly in the current setup (verified with `test_admin_inherit.py`); the unused ConPTY module (`conpty_process.py`) is only a fallback in case that ever regresses.
- **Session resume depends on working directory** - Claude Code's `--resume <uuid>` must run from the same directory the session was originally started in. The `working_directory` field in session JSON tracks this.
- **Save destination derived from workdir, not UI** - `save_session()` calls `_project_for_workdir()` to find the project whose `working_directory` matches the session record's, and writes there regardless of the project name the UI passed in. This prevents sessions from being filed under whichever project happened to be selected in the sidebar at save time. The frontend also blocks `selectProject()` while a terminal is running (with a Quick-Resume bypass) as a defense-in-depth UX guardrail.

## Environment Variables

| Variable | Default | Purpose |
|----------|---------|---------|
| `CLAUDE_IDE_DATA` | `./data` | Data storage location |
| `CLAUDE_IDE_SHELL` | `powershell.exe` | Shell for PTY |
| `CLAUDE_IDE_CMD` | `claude` | Claude Code CLI command |
| `CLAUDE_IDE_PORT` | `5050` | Server port |
| `CLAUDE_IDE_ORPHAN_GRACE` | `90` | Seconds a disconnected session survives before auto-save + kill (page refresh reattaches within this window) |
| `CLAUDE_IDE_SECRET` | (dev key) | Flask secret key |

## Project-Specific Instructions

- **AutoSave** - Each time a code update is completed, commit and push to GitHub AUTOMATICALLY, without asking (one `git push origin master` reaches both accounts). Always update the README.md first when features or behavior changed (create it if it does not exist). Never end a session leaving completed work uncommitted; if something must stay unpushed, Gregg will say so explicitly.

## Project Context Log

Claude: this section is the project's persistent memory, loaded at the start
of every session. Whenever durable project facts change during a session -
decisions made, architecture added or changed, key files, external resources
or IDs, constraints, blockers, milestones reached - update this section in
that same session, without being asked. Keep it a compact rolling summary:
fold in new facts, prune what is obsolete. Do not log routine activity.

- **Transcript size caps (2026-08-17):** raw PTY output is bounded at three layers - rolling 10 MB live buffer (`record_output`), 5 MB stored `raw_transcript` at save, 2 MB fed to pyte in `_clean_transcript`. Added after a 386 MB session file drove the server to 8 GB RAM and hung the viewer. Resume context is unaffected (lives in Claude Code's own jsonl).
- **CLAUDE.md Project Context Log (2026-08-17):** every project CLAUDE.md carries this section - included in the new-project template and self-healed at session spawn by `_ensure_claude_md_context()` (skips files already containing the heading or "## Maintaining This File"). A one-time retrofit added it to all 52 existing project workdirs. Claude maintains the content; the IDE only guarantees the section exists.
- **Import-session now copies the transcript (2026-09-04):** Claude Code only finds a `--resume` transcript under `<config>/projects/<munged cwd>/` for the CURRENT cwd (munge = every non-alphanumeric char -> `-`, see `_claude_project_dirname()`). `/api/import-session` used to write a record pointing at the new workspace while the jsonl stayed under the original cwd's folder, so every import whose workdir differed from the original was unresumable. It now 404s if no transcript exists anywhere (`_find_transcript()` searches the default and every account's projects dir), copies the jsonl into the workdir's folder via `_place_transcript_for_workdir()` (never overwrites an existing copy; the original is left in place), and stores `account` on the record. Two pre-existing broken imports (macrium 9c68eed2, file-manager b4e87fca) were repaired by hand the same way.
- **Accounts and billing (updated 2026-10-31):** "Default" = the ~/.claude claude.ai login (gregg@temarkinternational.com, Temark org abca09de..., Team plan, 8 seats). Overage is paid by auto-reloading usage credits (~$538 incl. AZ tax, every 1-2 weeks); per-person spend is at claude.ai/analytics (Members > See all), not the Anthropic Console. This IDE's billing slots (2026-10-31): primary "TEMARK Team plan" = no key (the claude.ai login); secondary "Powellga personal API" = API key for Gregg's individual org (2cea745a...), stored at `~/.claude-ide/keys/secondary.key` (the original is still in Downloads). Sessions share the default config dir, so settings, skills and MCP servers carry over, but claude.ai connectors are disabled in API-key sessions. Verified on 5051: banner shows "API Usage Billing", no approval prompt; sandboxed API tests covered save, keep-on-blank, remove, and a primary key. The old "Temark" key (`sk-ant-api03-SZS...IQAA`) was revoked 2026-09-23; copies in old backups are inert, do not flag them.
- **teams-chat MCP server (2026-09-27):** source in `tools/teams-chat-mcp/` (of record), live install at `~/.claude/tools/teams-chat-mcp/`, registered user-wide (`claude mcp add --scope user teams-chat`), skill at `~/.claude/skills/teams-chat/`. Entra app "TEMARK Teams Chat MCP" (appId 2438bfea-dee0-499b-a345-f9d9e38e79a6, public client, delegated Chat.ReadWrite only - /me 403s by design, handled). Tools: find_chat / read_chat (AZ-local day + topic keywords) / poll_chat / send_chat_message (posts AS Gregg, explicit-ask only) / whoami. Gotchas baked into setup.py: pin `mcp<2` (v2 renamed FastMCP) and install `tzdata` (Windows lacks a tz DB). `token_cache.json` holds live refresh tokens - gitignored, never commit. Also: `temark-email` skill (2026-09-23, `~/.claude/skills/temark-email/`) reads Gregg's work mail via the claude.ai Microsoft 365 connector.
- **CLAUDE.md size standard (2026-10-21):** a project CLAUDE.md should stay under 250 lines AND about 5,000 tokens (characters / 4; long lines count). Eight oversized files were slimmed that day (temark-box, why-believe, hva-soap, sys-spec-check, temark-master-development-project-dashboard, it-client-concern-management-portal, finace-report-data-pulls, network-attack-8oct26): sections moved word for word into each workdir's `docs/`, CLAUDE.md keeps summary, commands, hard rules and a docs map, and the IDE heading stayed exact. Pre-split originals are in `~/.claude/claude-md-backups/2026-10-21/`. The context-engineering plan (`ide-context-engineering` project) was reviewed the same day; Gregg chose this cleanup over building the full dreaming system. The size warning shipped the same day: `_claude_md_size()` in app.py (constants `CLAUDE_MD_MAX_LINES` / `CLAUDE_MD_MAX_TOKENS`, settings override) feeds a badge on the CLAUDE.md tab (`#claudemd-size-badge`, `renderClaudeMdSize()` in app.js; amber above 80% of either limit). The dreaming API key is in SSM `/temarkbox/anthropic/dreaming-key` (us-west-2, SecureString; the Downloads copy was deleted) - pass it only in a dream subprocess env, never system-wide. First dream experiment ran 2026-10-21 on temark-box: `tools/dream_experiment.py <workdir>` (digest JSONL in Python, redact, Sonnet analyst batches, one Opus orchestrator, `claude -p --bare --no-session-persistence --tools ""`, per-call --max-budget-usd). 12 sessions, 39 findings, 13 proposals, $1.11; report in `data/dreams/dream_20261021_102528/report.md`. Report only, it never edits memory. After that run it was changed to read the global ~/.claude/CLAUDE.md as read-only context (the first run proposed rules that already existed there) and every earlier run.json decision for the same workdir, so accepted, modified or rejected proposals are never re-proposed. Gregg decided all 13 first-run proposals on 2026-10-21 (12 accepted, p9 modified: IT audits are a guideline; hard rule only for a new VA who never had a client).
- **Memory tab (2026-10-21):** lists Claude Code's auto memory (`<config>/projects/<munged cwd>/memory/*.md` + `MEMORY.md`, every account's config root) for the active project, oldest-changed first, with index health (not indexed, dangling links, index over 200 lines / 25 KB). One-at-a-time reviewer: Keep (review mark in `data/memory_reviews.json`, keyed by path, stores the file's sha so later edits show 'changed since review'), Edit (PUT with `known_mtime`, 409 if a session rewrote it), Retire (moves to `memory/_archived/`, removes and records the index line; Restore puts both back). Endpoints `/api/projects/<p>/memory`, `/api/memory/file` GET/PUT, `/api/memory/review|archive|restore`; filenames must match `^[A-Za-z0-9._-]+\.md$` and resolve only inside the project's memory dirs. Tested 2026-10-21 on a 5051 test server (13/13 API checks incl. traversal refusal; UI verified in Edge). Restore tag `restore-point-pre-memory-tab`. **Home folder scope (2026-10-21):** pseudo-project key `__home__` (`HOME_MEMORY_SCOPE` in app.py and app.js) makes `_memory_dirs()` use `Path.home()`, so every memory endpoint serves the home-folder memories (sessions whose cwd is `C:\Users\gregg`: plain terminals, and IDE tabs with no project since `_spawn_terminal` falls back to the home folder). UI: a This project / Home folder (system) switch in the Memory toolbar plus an explanatory banner. Never create an IDE project whose workdir is the home folder: `create_project` would write a CLAUDE.md there and Claude Code loads parent-folder CLAUDE.md files into every workspace beneath it. (The one such project, System Maintenance, was moved to `Claude-Code-IDE-Workspaces\Systems-Maintenance` on 2026-12-31 and the home CLAUDE.md removed; backup in `~/.claude/claude-md-backups/2026-12-31-system-maintenance-move/`. Tabs with no project still start in the home folder, but their sessions now save to unsorted.) Enforced since 2026-12-31: `_is_home_or_above()` makes project create and the workdir PUT refuse the home folder or any folder above it (`HOME_WORKDIR_ERROR`, shown as a toast), `_create_default_claude_md()` / `_ensure_claude_md_context()` never write a CLAUDE.md there, and the CLAUDE.md PUT refuses for a project with no workdir (it would resolve to the home folder). Tested on a sandboxed 5051 server (11/11 API checks, toast verified in Edge); restore tag `restore-point-pre-home-workdir-guard`. Cache-busters now on both app.js and style.css (`?v=20261021-1`); bump them on every frontend change.
- **Global CLAUDE.md editor (2026-10-21):** Settings > Global Instructions > Open editor edits `~/.claude/CLAUDE.md` (`GLOBAL_CLAUDE_MD`, `/api/global-claude-md` GET/PUT). PUT takes `known_mtime` (409 if a session changed the file) and backs up the old version to `data/global_claude_md_backups/` before writing, keeping 30. Only the default config dir's file; accounts with their own `CLAUDE_CONFIG_DIR` are not covered. Tested 2026-10-21 against a sandboxed 5051 server (`USERPROFILE` and `CLAUDE_IDE_DATA` pointed at scratch copies): 7/7 API checks, real file's hash unchanged; UI verified in Edge. Use the same sandbox approach for any test that writes outside `data/`.
- **Backup git mirror excludes >95 MB files (2026-09-04):** GitHub rejects pushes whose history contains a 100 MB+ file; the pre-trim 368 MB temark-box session snapshot got committed to the backup repo (Claude-Code-IDE-Backups) on 2026-08-13 and silently blocked every push after. `backup.py` now strips oversized files from the mirror before committing (they stay in data/ and the local zips). History repaired and pushed 2026-09-04 (oversized blob swapped for the trimmed version in the 6 unpushed commits; pre-rewrite history kept on local branch `backup-pre-lfs-rewrite`, safe to delete once a few more backups have pushed). **Second silent failure (found 2026-10-21):** a backup commit pushed to GitHub on 2026-09-09 09:06 from another clone forked the history, and every push after was rejected ("fetch first") for six weeks. Fixed by merging it with `-s ours` (local was a strict superset of it) and pushing; `backup.py` now does that automatically on a non-fast-forward rejection, since the repo is only a mirror of `data/` and local always wins.
