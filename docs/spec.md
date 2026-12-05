# Specification — v1

## Goal

A coding-agent session reaching one of three moments makes the robot react, so the person at the desk notices without watching the terminal:

| Event | Meaning |
|---|---|
| `started` | The agent began working on a task |
| `done` | The agent finished and is waiting for the next prompt |
| `blocked` | The agent cannot continue without the user (permission prompt, question) |

## Scope

**In v1**

- Bridge process that owns the robot.
- Settings file, reloaded on change. Quiet mode by manual toggle and by time schedule.
- `reachy-signals` CLI.
- Claude Code plugin (hooks and a `/reachy` slash command).
- macOS first, then verified on Windows.
- Bridge on another machine than the agents, reached over the tailnet ([D10](decisions.md#d10--the-bridge-can-run-on-another-machine-the-tailnet-is-the-boundary)).
- A full-screen TUI (`reachy-signals tui`, optional extra), see *CLI → TUI* ([D13](decisions.md#d13--a-tui-on-textual-as-an-optional-extra)).
- Presence (M6): the robot sleeps while the owner's phone is away from the desk ([D11](decisions.md#d11--the-robot-sleeps-when-the-phone-isnt-at-the-desk), see *Presence* below).

**Not in v1** (designed for, not built)

- Starting the bridge automatically at login (launchd / Task Scheduler). In v1 you run `reachy-signals serve` yourself.
- herdr event source. Planned next, starting in shadow mode. See [herdr.md](herdr.md).
- Automatic quiet mode from OS focus / do-not-disturb state.
- Voice in either direction.

## Architecture

```
┌──────────────┐  reachy-signals emit   ┌───────────────────────────┐   HTTP    ┌────────────────┐
│ Claude Code  │ ─────────────────────► │ bridge                    │ ────────► │ Reachy Mini    │
│ hooks        │                        │  · settings (hot reload)  │           │ daemon         │
└──────────────┘                        │  · per-source mode        │           │ 127.0.0.1:8000 │
┌──────────────┐  (later)               │  · queue + priority       │           └────────────────┘
│ herdr        │ ─────────────────────► │  · escalation timers      │
└──────────────┘                        │  · presence (awake/asleep)│
┌──────────────┐  POST /events          │  · event log              │
│ presence-    │ ─────────────────────► │                           │
│ watch (BLE)  │  near | away           └───────────────────────────┘
└──────────────┘
```

- **One process drives the robot.** Adapters never call the daemon. The daemon also serves other apps, and two controllers fight over the motors.
- **Bridge listens on localhost TCP.** Not a Unix socket: Windows support. Port is a setting.
- **Bridge on another machine.** When the robot hangs off a separate host, the bridge runs there, still on localhost, published to the tailnet with `tailscale serve`. Clients set `bridge.url`; see *Remote bridge* below.
- **Adapters fail fast and silently.** If the bridge is down, `emit` gives up after a short timeout and exits 0. A robot problem must never hold up an agent session.

## Events in, reactions out

### Event shape

```json
{
  "source": "claude-code",
  "event": "blocked",
  "session": "<session id>",
  "cwd": "/path/to/project",
  "detail": "permission_prompt",
  "ts": "2026-11-14T10:00:00Z",
  "hook": {"hook_event_name": "Notification", "notification_type": "permission_prompt", "permission_mode": "default"}
}
```

`session` and `cwd` identify which session it is: needed for clearing state, escalation and, later, deduplication between sources.

- `event` is `started`, `done`, `blocked`, `observe`, or — from source `presence` only — `near` / `away` (see *Presence*). `observe` is logged and never reacts. The plugin sends it for extra hooks (`PreToolUse`, `PostToolUse`, `PostToolUseFailure`, `PermissionRequest`, `SubagentStop`, `StopFailure`, every `Notification` type) while the open questions below are being settled. `detail` names the hook and tool or type, e.g. `PreToolUse:Bash`.
- `hook` holds selected fields of the hook payload for the event log. Never the prompt text, tool input or messages: a prompt is reduced to its length and leading slash command (e.g. `/loop`).

Bridge HTTP endpoints on `127.0.0.1:<bridge.port>`:
- `POST /events`: one event as JSON. Requires `Content-Type: application/json`, which keeps web pages from posting cross-origin without a preflight. Answers `202 {"decision": ...}`.
- `GET /health`: liveness, counts per decision, event log path, what's playing and pending, blocked sessions.
- `GET /status`: `/health` plus the settings in effect and robot state (daemon reachable, motor mode, app lock). Used by `reachy-signals status`.
- `POST /try`: `{"event": "started" | "done" | "blocked" | "escalation" | "missed"}`. Plays that reaction and answers with the outcome when it's done. Used by `reachy-signals try`.
- `POST /settings`: exactly one of `{"enabled": bool}`, `{"quiet": bool}`, `{"source": {"name": ..., "mode": ...}}`, `{"presence": "off" | "auto" | "awake" | "asleep"}`, `{"reactions": {"list": "reactions" | "quiet" | "escalation", "kind": ..., "moves": [...]}}` (one reaction list; `escalation` has only `blocked`; move names not in the libraries are refused while the daemon can list them). Applies it to the bridge's own settings file with the CLI's validated, atomic edit and answers `200 {"settings": ...}` (the `settings` part of `/status`), or `422 {"error": ...}` for a bad request or an already invalid file. Used by the CLI when `bridge.url` is set. The answer's `settings` also has `reaction_lists` (every list: `reactions`, `quiet`, `escalation`) and `escalation_after`, and `watchdog` (read-only: the watchdog command can't be changed here).
- `GET /moves`: `{"libraries": {"<dataset>": [move names]}}` from the daemon, cached by the bridge (the first call may download a library). `503 {"error": ...}` when the daemon can't say. Used by `reachy-signals moves` and the TUI.
- `POST /play`: `{"move": "<name>"}`. Plays one library move now (a preview) through the reactor, with the same rules as `try`, and answers with the outcome; logged as reaction `preview`. `422` for a name not in the libraries. Used by `reachy-signals play` and the TUI.
- `GET /log?n=50`: `{"records": [...]}`, the last `n` (at most 500) event-log records, oldest first. Read from the end of the file. Used by `reachy-signals log` and the TUI.

Event log: one JSON line per event received, with the bridge's `decision`. macOS `~/Library/Logs/reachy-signals/events.jsonl`, Windows `%LOCALAPPDATA%\reachy-signals\Logs\events.jsonl`. Rotated at 10 MB, keeping one backup.

### Claude Code mapping

| Event | Hook | Notes |
|---|---|---|
| `started` | `UserPromptSubmit` | Fires for every prompt, including `/loop` iterations, background subagent reports and cross-session messages. Reaction should be short |
| `done` | `Stop` | Main agent only; `SubagentStop` ignored. Does **not** fire when the user interrupts (Esc) |
| `blocked` | `Notification` with `notification_type` `permission_prompt` or `elicitation_dialog` | Both fire after ~6 s without a response, so a user already looking at the terminal isn't pinged. `idle_prompt` (~60 s after a response with no typing) is **not** `blocked`: it follows every `done` ([D8](decisions.md#d8--blocked-means-a-prompt-or-a-question-not-idle)) |

Verified against the [hooks reference](https://code.claude.com/docs/en/hooks.md) on 2026-11-14:

- Every hook gets JSON on stdin with `session_id`, `transcript_path`, `cwd`, `permission_mode`, `hook_event_name` (plus `prompt_id`, `effort`, …). `UserPromptSubmit` adds `prompt`; `Stop` adds `stop_hook_active`, `last_assistant_message`; `Notification` adds `message`, `title`, `notification_type`.
- The `Notification` hook `matcher` filters on `notification_type`, so the plugin registers only the types it wants.
- A `Stop` hook exiting 2 **keeps Claude working**, and `UserPromptSubmit` exiting 2 blocks the prompt. `emit` must always exit 0.
- Hooks are registered with `"async": true`: they run in the background and never delay the session, whatever `emit` does.
- No hook fires when a permission is granted. The closest "agent resumed" signals are `PreToolUse` / `PostToolUse`.

### Bridge behaviour

1. **Drop or pass.** Master switch off, source `off` or `shadow` → log the event and stop. `shadow` exists to compare a new source against a trusted one without moving the robot.
2. **Choose the reaction.** `[quiet.reactions]` if quiet mode is on (manual toggle, or the current time is inside a `quiet.schedule` range), else `[reactions]`. Several names → random pick. Empty list → no reaction.
3. **Check the robot is ours.** `GET /api/daemon/robot-app-lock-status`; anything other than `free` (`local_app`, `remote_session`) means something else owns the robot → skip (log it).
4. **Make sure it can move.** If the motor mode is anything other than `enabled` (`disabled`, `gravity_compensation`), enable and wake up first. The daemon accepts moves silently while motors are off, so this check is not optional. **Except while presence has put the robot to sleep:** then the event isn't played at all (see *Presence*).
5. **Serialise.** One gesture at a time. Priority `blocked` > `done` > `started`. A `blocked` arriving during a lower-priority gesture interrupts it (`POST /api/move/stop`). Several `started` events in a burst collapse into one.
6. **Drop stale events.** A reaction that comes late is misleading. An event older than `bridge.max_event_age` when its turn comes is logged and dropped, never replayed. That covers the daemon being down, the robot being locked, or a long queue. A queued event for a session that has since sent a newer event is dropped too.
7. **Track blocked sessions.** A session stays blocked until its next event. If still blocked after `escalation.blocked_after`, play the escalation reaction once. In quiet mode the escalation is skipped when `[quiet.reactions] blocked` is empty, so silencing `blocked` silences its reminder too.
   - **Which events clear it (provisional):** `started`, `done`, a new `blocked`, and the main agent's tool hooks (`PreToolUse`, `PostToolUse`, `PostToolUseFailure`) or `StopFailure`. A tool can't run while the agent waits for the user, so a tool hook after a permission prompt means it was answered. These don't clear it: `PermissionRequest` and `Notification`, which arrive around the block itself, a subagent's tool hooks, and other sessions. Clearing also drops anything still queued for that session. To confirm against real blocked sessions (open question below).

Every outcome is written to the event log as a `"kind": "reaction"` record:
- `played`, `interrupted` (with the move and `seconds`);
- `no-reaction`, `locked` (with the holder), `daemon-unavailable`, `unknown-move`, `error`;
- `stale`, `superseded`, `collapsed`, `cleared`;
- `asleep` (the robot was asleep when its turn came; see *Presence*);
- or the drop/pass decision when settings changed while the event was queued.

At startup `serve` checks that every configured move exists and warns about unknown names.

After a gesture the robot is left awake, even if the bridge woke it (open question below).

**A `/reachy` command's own turn doesn't react.** A `started` whose prompt is `/reachy` or `/reachy-signals:reachy`, and the `done` that ends that session's turn, are logged with decision `control` and don't move the robot.

**`try`** plays the reaction a real event would get right now: quiet reactions in quiet mode, a random pick from the list, the robot left alone if another app holds it. It ignores the master switch and source modes, because it's an explicit request, and it doesn't start a blocked episode or supersede real events. It waits up to 30 s behind other gestures.

The bridge is also the only path to the robot for the CLI: `try` asks the bridge to play a reaction, and `status` asks the bridge for robot state. Neither calls the daemon itself.

## Presence (M6)

The robot is awake only while the owner's phone is within about 2 m of the bridge host. Detector, measurements and pairing: [presence.md](presence.md). Why: [D11](decisions.md#d11--the-robot-sleeps-when-the-phone-isnt-at-the-desk).

**Detector.** `reachy-signals presence-watch` runs on the bridge host, scans for the paired phone over Bluetooth LE, and posts `{"source": "presence", "event": "near" | "away"}` to the bridge on every change, and the current state again every 60 s. It never calls the daemon.

**Bridge state.** Presence events get decision `presence` in the event log; repeats of the state already known are counted but not logged. The bridge keeps:

- the phone: `near`, `away`, or unknown (no presence event since the bridge started);
- the robot: `awake` (assumed at start: the daemon wakes it at boot) or `asleep` (put to sleep by the bridge);
- a `missed` flag.

What the bridge does, by `presence.mode`:

| Mode | Robot |
|---|---|
| `off` (default) | Presence ignored; behaviour as without M6. Events from `presence` are still logged |
| `auto` | Phone `near` → wake now. Phone `away` for `presence.sleep_after` → sleep. Unknown → leave as is |
| `awake` | Wake if asleep, then stay awake |
| `asleep` | Sleep if awake, then stay asleep |

- **Sleep** = wait until idle, `goto_sleep`, then motors `disabled` — the same rest state the daemon leaves the robot in when it stops. Any queued gestures are dropped with outcome `asleep`. Blocked sessions stop escalating; one still blocked sets `missed` if `blocked` is in `missed_events`.
- **Wake** = motors `enabled`, `wake_up`, then the `missed` reaction if the flag is set and the master switch is on, then the flag clears. Escalation doesn't restart for sessions that were blocked before the sleep: `missed` has already said it.
- **While asleep,** an event that would have played (decision `pass`) is logged with decision `asleep` instead and never queued. If its event is in `presence.missed_events`, the `missed` flag is set. Observation events still clear blocked sessions.
- Sleep and wake are done by the reactor thread, like every other robot move: a gesture in progress finishes first. A robot held by another app is left alone, and the bridge tries again 30 s later. So does a sleep or wake the daemon refuses or can't do. A run of identical failures is logged and recorded once; `status` shows the run (what failed, for how long, how many tries), and the `done` record that ends it carries `after_failures`.
- `status` shows a daemon whose backend has stopped (`state: error`, e.g. it lost the motors) with the daemon's own error. The daemon doesn't recover from that by itself: it needs a restart, which the watchdog can do (see *Daemon watchdog*).
- **`try` while asleep** wakes the robot for the gesture, then puts it back to sleep.

Sleep and wake are written to the event log as `"kind": "presence"` records with `action` (`sleep` / `wake`) and `outcome` (`done`, `locked`, `daemon-unavailable`, `error`). The `missed` reaction is a normal `"kind": "reaction"` record with `reaction: "missed"`.

## Daemon watchdog

The daemon doesn't recover from losing the motors (seen when the robot's USB re-enumerated): it stays up in `state: error` and its process doesn't exit, so a service manager's restart-on-failure never fires. Why the bridge restarts it: [D12](decisions.md#d12--the-bridge-restarts-a-daemon-stuck-in-error).

- **Off unless `watchdog.restart_command` is set,** in the bridge's settings file only. It's a program and its arguments, run without a shell, with a 60 s timeout. Not settable through the CLI or `POST /settings`.
- **The reactor thread checks** `GET /api/daemon/status` every 30 s, before presence and gestures, so a restart never overlaps a move.
- **Restart when** the daemon has reported `state: error` for `watchdog.after`. Not when it's unreachable: a stopped process is the service manager's job, or a deliberate stop. Not while another app holds the robot (outcome `locked`): a restart moves the robot.
- **Back off:** the next restart in the same run waits `after` × 2, × 4, …, at most `watchdog.max_interval`. `state: running` ends the run.
- **When the daemon reports `running` again** after an error run, it has been restarted and has woken the robot: by the watchdog, by hand, or by a command that timed out but still worked. Presence then forgets that it put the robot to sleep, and its failing sleep/wake run: if the robot should be asleep, it's put back to sleep. A command that exits 0 counts as `done` but changes nothing else: the next check decides.
- Each restart is written to the event log as a `"kind": "watchdog"` record with `action: "restart"`, `outcome` (`done`, `locked`, `error`), `attempt`, `daemon_error`, and for a failed command `error` and `output`. `status` shows a `watchdog:` line: off, on, or how long the daemon has been in error and when the next restart is, plus the last restart.

## Settings

TOML, one file, location from `platformdirs`:

- macOS: `~/Library/Application Support/reachy-signals/config.toml`
- Windows: `%APPDATA%\reachy-signals\config.toml`

Full sketch: [`config.example.toml`](../config.example.toml). Sections: master `enabled`, `[bridge]`, `[sources.*]` with `mode = drive | shadow | off`, `[quiet]`, `[reactions]`, `[quiet.reactions]`, `[escalation]`, `[presence]`, `[presence.detector]`, `[watchdog]`. `[reactions]` and `[quiet.reactions]` also take `missed`, the reaction after waking up when something was missed.

The bridge reloads the file on change. All control surfaces edit the file through the CLI, so there is one source of truth.

### Remote bridge

`[bridge] url` is read by clients only. Empty (default): the bridge is `http://127.0.0.1:<bridge.port>` and the CLI edits the local file. Set, for example `https://<host>.<tailnet>.ts.net:8765`:

- `emit`, `status` and `try` use that URL.
- `on`, `off`, `quiet [on|off]`, `source` and `presence <mode>` send the change to the bridge (`POST /settings`); the file that changes is the one on the bridge machine. `quiet` alone shows the settings in effect there.
- Nothing else in the client's file is used. A client file is typically just `[bridge]` and `url`.

On the bridge machine: `tailscale serve --bg --https=8765 http://127.0.0.1:8765`. Tailnet only; never Funnel.

## CLI

```
reachy-signals serve                 run the bridge
reachy-signals on | off              master switch
reachy-signals quiet [on|off]        quiet mode
reachy-signals source <name> <mode>  drive | shadow | off
reachy-signals status [--json]       settings, robot state, blocked sessions (asks the bridge)
reachy-signals emit <event> ...      used by adapters; reads hook JSON from stdin
reachy-signals try <event>           play the configured reaction now (through the bridge);
                                     started | done | blocked | escalation | missed
reachy-signals presence [<mode>]     show presence, or set presence.mode: off | auto | awake | asleep
reachy-signals presence-watch        run the Bluetooth presence detector (Linux, bridge host)
         [--calibrate]               print live RSSI and what it would decide; post nothing
reachy-signals reaction <kind> [<move> ...] [--quiet] [--none]
                                     show or set the moves a signal plays; kind = started | done |
                                     blocked | missed | escalation; --quiet = the quiet-mode list
reachy-signals moves [--json]        the moves in the robot's libraries (through the bridge)
reachy-signals play <move>           play one move now, to see it (through the bridge)
reachy-signals log [-n N] [--json]   recent events and reactions (through the bridge)
reachy-signals tui                   full-screen control panel (needs the `tui` extra)
reachy-signals paths                 settings file and event log locations
```

`on`, `off`, `quiet on|off`, `source` and `presence <mode>` edit the settings file with `tomlkit`, keeping comments and layout. A change is validated with the bridge's own parser before it's saved, and saved atomically, so hot reload never sees a broken file. An already invalid file is never edited: fix it by hand first. If the file doesn't exist, it's created with just the changed key. `status` and `try` exit 1 when the bridge isn't running.

`reaction` edits a reaction list the same way. Move names are checked against the libraries through the bridge, when it's running; a remote bridge checks them itself.

### TUI

`reachy-signals tui` ([D13](decisions.md#d13--a-tui-on-textual-as-an-optional-extra)) is a thin client of the same bridge requests and settings changes as the CLI. It never talks to the daemon. Four tabs (keys `1`-`4`):

- **Status**: the `status` lines, refreshed every 3 s. `o` reactions on/off, `u` quiet on/off, `m` next presence mode.
- **Signals**: the move lists of every signal, normal and quiet, and the escalation reminder. Enter edits the selected list; `t` plays that signal's reaction (`try`).
- **Moves**: both libraries, with a filter (`/`). Enter plays the move on the robot (`play`); `a` adds it to a signal's list.
- **Log**: the last 200 event-log records, refreshed every 5 s.

Requests run on background threads: the screen never waits for the bridge, and quitting never waits for a request. The move list is fetched once the bridge has answered `/status`. One poll of each kind at a time, and one move or settings change at a time. Against an older bridge, the tabs that need a new endpoint say so instead of failing.

## Claude Code plugin

- Hooks for `UserPromptSubmit`, `Stop`, `Notification` (matcher `permission_prompt|elicitation_dialog`), each calling `reachy-signals emit` directly with `"async": true`. No bash or `curl`, so the same hook works in zsh and PowerShell. On Windows, shell-form hooks run in Git Bash, or in PowerShell when Git Bash isn't installed. The uv-installed launcher is a real `.exe`, so it runs in either.
- The plugin is laid out as `.claude-plugin/plugin.json`, `hooks/hooks.json` and `skills/reachy/SKILL.md` ([plugin components](https://code.claude.com/docs/en/plugins/components.md)).
- Slash command: the skill `skills/reachy/SKILL.md`, full name `/reachy-signals:reachy`, with arguments `on`, `off`, `quiet [on|off]`, `presence [off|auto|awake|asleep]`, `status`, passed through to the CLI. Because its frontmatter sets `name: reachy`, the bare `/reachy` works too, unless another command already uses that name ([skills](https://code.claude.com/docs/en/skills.md), verified 2026-11-14). `disable-model-invocation: true`: Claude never toggles the robot by itself. `allowed-tools: Bash(reachy-signals *)` runs the command without a permission prompt.
- Claude Code installs a plugin from the marketplace repo's last commit into a cache. A plugin change takes effect after it's committed, the version in `plugin.json` is bumped, and the plugin is updated (`claude plugin update`).
- Installing the plugin never needs to be undone to silence the robot. That is what settings are for.

## Platforms

| Concern | Approach |
|---|---|
| Language | Python 3.12, one package, `uv tool install` |
| Settings path | `platformdirs` |
| Bridge transport | localhost TCP; another machine via `tailscale serve` (D10) |
| Hook commands | the CLI, never a shell script |
| OS-specific features (focus state, later audio) | small per-platform interface with a no-op fallback |

## To settle during implementation

Answer these by watching real sessions (the event log from milestone 2 onwards), not by guessing.

- What clears `blocked` most reliably: the next `UserPromptSubmit`, the next tool run (`PreToolUse` / `PostToolUse`), or `Stop`. Implemented provisionally as "any of these" (Bridge behaviour, step 7); confirm from real blocked sessions.
- What happens when the user presses Esc at a permission prompt. `Stop` doesn't fire, so the session may stay blocked and escalate for nothing.
- How often `blocked` fires at all in `auto` permission mode, which the main user runs in. Permission prompts are rare there, so `elicitation_dialog` may be the main source.

### Observed so far

From a real session on 2026-11-14 (Claude Code 2.1.325, macOS, `permission_mode: auto`):

- **Payload fields match the docs** for `UserPromptSubmit` (`session_id`, `cwd`, `hook_event_name`, `permission_mode`, `prompt`), `Stop` (`stop_hook_active`) and `PreToolUse` / `PostToolUse` (`tool_name`). `Notification` and `PermissionRequest` have not been observed yet, so the `blocked` path is still unverified against real payloads.
- **Esc mid-task sends nothing.** An interrupted turn shows as `started` followed by the next prompt's `started`, with no `done` and no other hook in between. So an interrupt is invisible until the next prompt. That's harmless for `started`/`done`; for `blocked` it's the open question above.
- **Latency:** an event reaches the bridge ~40 ms after the hook fires.
- Whether `started` on every prompt is too much even with a 2-second nod; possibly debounce per session, and ignore `UserPromptSubmit` that isn't a human prompt (e.g. `/loop` iterations). `/reachy` itself is already ignored.
- Whether to put the robot back to sleep after a gesture if the bridge woke it. With presence on (`auto`), presence decides; with it `off`, still open.
