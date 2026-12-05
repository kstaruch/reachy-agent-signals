"""CLI control commands: on/off, quiet, source, presence, reaction, status, try, play,
moves, log. The TUI (tui.py) uses the same functions and requests.

Settings changes edit the file (edit.py); the bridge picks them up by hot reload.
With ``bridge.url`` set the bridge runs on another machine: changes are sent to it
(``POST /settings``) and it edits its own file the same way.
``status`` and ``try`` ask the bridge: the CLI never calls the daemon itself.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from datetime import datetime
from typing import Any

from . import edit
from .settings import BridgeSettings, SettingsError, config_path, load

STATUS_TIMEOUT = 8.0  # the bridge asks the daemon, with 2 s timeouts
TRY_TIMEOUT = 60.0  # may wait behind a long gesture, then wake the robot, then play
MOVES_TIMEOUT = 130.0  # the bridge may download both libraries from Hugging Face first
# `reaction` kinds: the four reaction lists, plus the reminder for a session still blocked.
REACTION_KINDS = ("started", "done", "blocked", "missed", "escalation")


class BridgeDown(Exception):
    pass


def _bridge() -> BridgeSettings:
    try:
        return load().bridge
    except SettingsError:
        return BridgeSettings()


def bridge_request(path: str, body: Any = None, timeout: float = STATUS_TIMEOUT) -> dict[str, Any]:
    bridge = _bridge()
    url = bridge.client_url
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        f"{url}{path}",
        data=data,
        headers={"Content-Type": "application/json"} if data else {},
        method="POST" if data else "GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise BridgeDown(
                "the running bridge is an older version: restart `reachy-signals serve`"
            ) from e
        try:
            msg = json.loads(e.read()).get("error", "")
        except ValueError:
            msg = ""
        raise BridgeDown(f"bridge answered HTTP {e.code} {msg}".strip()) from e
    except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
        hint = (
            "is the bridge machine on and on the network?"
            if bridge.remote
            else "start it with `reachy-signals serve`"
        )
        raise BridgeDown(f"bridge not reachable at {url} ({hint})") from e


# --- settings changes ---------------------------------------------------------


def _summary(s: Any) -> dict[str, Any]:
    from .bridge import settings_summary

    return settings_summary(s, config_path())


def apply_change(key: str, value: Any, change: Any) -> dict[str, Any]:
    """Make one settings change: in the local file, or on a remote bridge. Returns the
    resulting settings summary. Raises SettingsError or BridgeDown."""
    if _bridge().remote:
        return bridge_request("/settings", {key: value})["settings"]
    return _summary(edit.update(change))


def _apply(key: str, value: Any, change: Any) -> dict[str, Any] | None:
    """:func:`apply_change`, or None after printing the error."""
    try:
        return apply_change(key, value, change)
    except (SettingsError, BridgeDown) as e:
        print(f"error: {e}")
        return None


def set_enabled(value: bool) -> int:
    if _apply("enabled", value, edit.set_enabled(value)) is None:
        return 1
    if value:
        print("Reactions on: the robot reacts to agent events.")
    else:
        print("Reactions off: events are still logged, the robot stays still.")
    return 0


def quiet(value: bool | None) -> int:
    if value is None:
        try:
            s = bridge_request("/status")["settings"] if _bridge().remote else _summary(load())
        except (SettingsError, BridgeDown) as e:
            print(f"error: {e}")
            return 1
    else:
        try:
            change = edit.set_quiet(value)
        except SettingsError as e:  # pragma: no cover - set_quiet takes any bool
            print(f"error: {e}")
            return 1
        s = _apply("quiet", value, change)
        if s is None:
            return 1
    print(f"Quiet mode: {_quiet_line(s['quiet'])}")
    if value is False and s["quiet"]["active"]:
        print("(still on: the current time is inside a quiet.schedule range)")
    return 0


def source(name: str, mode: str) -> int:
    try:
        change = edit.set_source(name, mode)
    except SettingsError as e:
        print(f"error: {e}")
        return 1
    if _apply("source", {"name": name, "mode": mode}, change) is None:
        return 1
    print(f"Source {name}: {mode}")
    return 0


def presence(mode: str | None) -> int:
    if mode is not None:
        try:
            change = edit.set_presence(mode)
        except SettingsError as e:  # pragma: no cover - argparse limits the choices
            print(f"error: {e}")
            return 1
        if _apply("presence", mode, change) is None:
            return 1
        print(f"Presence: {mode}  ({_PRESENCE_HELP[mode]})")
    try:
        st = bridge_request("/status")
        # The bridge picks a changed file up within ~1 s (hot reload): wait for it.
        deadline = time.monotonic() + 3.0
        while mode is not None and (st.get("presence") or {}).get("mode") not in (mode, None):
            if time.monotonic() > deadline:
                break
            time.sleep(0.25)
            st = bridge_request("/status")
    except BridgeDown as e:
        if mode is None:
            print(f"error: {e}")
            return 1
        return 0
    print(f"Now:      {_presence_line(st.get('presence'))}")
    return 0


_PRESENCE_HELP = {
    "off": "presence ignored, the robot reacts as before",
    "auto": "awake while your phone is near, asleep after it has been away a while",
    "awake": "kept awake whatever the phone does",
    "asleep": "kept asleep; missed events get one reaction when it wakes",
}


def _presence_line(p: dict[str, Any] | None) -> str:
    """``p`` is the ``presence`` part of the bridge's /status."""
    if not p:
        return "unknown (the bridge is an older version)"
    if p["mode"] == "off":
        return "off"
    phone = {"near": "phone near", "away": "phone away"}.get(p["phone"], "phone not seen yet")
    parts = [p["mode"], phone, f"robot {p['robot']}"]
    if "sleep_in" in p:
        parts.append(f"sleeps in {p['sleep_in']:.0f}s")
    if p.get("missed"):
        parts.append("missed something")
    line = ", ".join(parts)
    f = p.get("failing")
    if f:
        line += (
            f"\n           can't {f['action']}: {f['outcome']} for {_ago(f['for'])}"
            f" ({f['attempts']} tries): {f['error']}"
        )
    return line


def _ago(seconds: float) -> str:
    if seconds < 90:
        return f"{seconds:.0f}s"
    if seconds < 5400:
        return f"{seconds / 60:.0f} min"
    return f"{seconds / 3600:.1f} h"


def _quiet_line(q: dict[str, Any]) -> str:
    """``q`` is the ``quiet`` part of a settings summary."""
    state = "on (manual)" if q["enabled"] else "on (schedule)" if q["active"] else "off"
    sched = f"  schedule {', '.join(q['schedule'])}" if q["schedule"] else ""
    return f"{state}{sched}"


# --- through the bridge ---------------------------------------------------------


def status(as_json: bool = False) -> int:
    file_error = None
    try:
        local = load()
    except SettingsError as e:
        local, file_error = None, str(e)
    remote = local is not None and local.bridge.remote
    try:
        st = bridge_request("/status")
    except BridgeDown as e:
        if as_json:
            print(json.dumps({"ok": False, "error": str(e), "settings_error": file_error}))
            return 1
        print(f"bridge:    {e}")
        if local is not None and not remote:
            print(f"reactions: {'on' if local.enabled else 'off'}  (from the settings file)")
            print(f"quiet:     {_quiet_line(_summary(local)['quiet'])}")
            print(f"sources:   {_sources_line(local.sources)}")
        _print_settings_file(file_error)
        return 1
    if as_json:
        print(json.dumps({**st, "settings_error": file_error}, indent=2))
        return 0
    for line in status_lines(st, local.bridge.url if remote else ""):
        print(line)
    if remote:
        s = st["settings"]
        print(f"settings:  {s['path']}  (on the bridge machine)")
    _print_settings_file(file_error)
    return 0


def status_lines(st: dict[str, Any], url: str = "") -> list[str]:
    """``status`` for a bridge's /status answer (also the TUI's status view). ``url``:
    the remote bridge's address, shown when set."""
    s = st["settings"]
    counts = ", ".join(f"{k} {v}" for k, v in sorted(st.get("events", {}).items())) or "none yet"
    where = f"  at {url}" if url else ""
    lines = [
        f"bridge:    running since {st['started_at'][11:19]} UTC{where}  (events: {counts})",
        f"reactions: {'on' if s['enabled'] else 'off  (turn on: reachy-signals on)'}",
        f"quiet:     {_quiet_line(s['quiet'])}",
        f"sources:   {_sources_line(s['sources'])}",
        f"presence:  {_presence_line(st.get('presence'))}",
        f"robot:     {_robot_line(st['robot'], st.get('presence'), st.get('watchdog'))}",
    ]
    if st.get("watchdog") is not None:
        lines.append(f"watchdog:  {_watchdog_line(st['watchdog'])}")
    if st.get("playing"):
        p = st["playing"]
        lines.append(f"playing:   {p['move']} ({p['kind']})")
    blocked = st.get("blocked_sessions") or []
    if blocked:
        lines.append(f"blocked:   {len(blocked)} session(s)")
        for b in blocked:
            esc = ", reminded" if b["escalated"] else ""
            lines.append(
                f"           {b['cwd'] or b['session']}  {b['seconds']:.0f}s ({b['detail']}{esc})"
            )
    else:
        lines.append("blocked:   none")
    return lines


def _sources_line(sources: dict[str, str]) -> str:
    return ", ".join(f"{k} {v}" for k, v in sources.items())


def _watchdog_line(w: dict[str, Any]) -> str:
    """``w`` is the ``watchdog`` part of the bridge's /status."""
    if w.get("enabled"):
        if "error_for" in w:
            line = f"daemon in error for {_ago(w['error_for'])}"
            if w.get("restart_in"):
                line += f", restart in {_ago(w['restart_in'])}"
            elif "restart_in" in w:
                line += ", restarting at the next check"
        else:
            line = "on"
    else:
        line = "off  (set watchdog.restart_command in the bridge's settings file)"
    last = w.get("last")
    if last:
        why = last.get("error") or last.get("holder") or ""
        line += (
            f"\n           last restart {_ago(last['ago'])} ago: {last['outcome']}"
            f"{f' ({why})' if why else ''}"
        )
    return line


def _robot_line(
    r: dict[str, Any],
    presence: dict[str, Any] | None = None,
    watchdog: dict[str, Any] | None = None,
) -> str:
    if not r.get("reachable"):
        return f"daemon not reachable at {r['daemon_url']}"
    state = r.get("state")
    if state and state != "running":
        # The daemon's backend has stopped (e.g. lost the motors): nothing moves until
        # the daemon restarts. It doesn't recover by itself.
        why = f": {r['error']}" if r.get("error") else ""
        line = f"daemon {state}{why}  daemon {r.get('version')}"
        if state == "error":
            if watchdog and watchdog.get("enabled"):
                line += "\n           nothing can move; the watchdog restarts the daemon"
            else:
                line += "\n           nothing can move; restart the daemon once the cause is fixed"
        return line
    parts = []
    if r.get("simulation"):
        parts.append("simulation")
    motors = r.get("motors")
    if motors == "enabled":
        parts.append("awake")
    elif presence and presence.get("mode") != "off" and presence.get("robot") == "asleep":
        parts.append("asleep (presence)")
    else:
        parts.append(f"motors {motors} (the next reaction wakes it)")
    if r.get("lock") == "free":
        parts.append("free")
    else:
        parts.append(f"held by {r.get('lock_holder') or r.get('lock')} (reactions skipped)")
    return ", ".join(parts) + f"  daemon {r.get('version')}"


def _print_settings_file(error: str | None) -> None:
    path = config_path()
    label = "client:   " if _bridge().remote else "settings: "
    print(f"{label} {path}{'' if path.exists() else '  (not created yet: defaults)'}")
    if error:
        print(f"           error: {error}")
        print("           the bridge keeps using the last valid settings")


def try_reaction(kind: str) -> int:
    print(f"Asking the bridge to play the {kind} reaction...", flush=True)
    try:
        r = bridge_request("/try", {"event": kind}, timeout=TRY_TIMEOUT)
    except BridgeDown as e:
        print(f"error: {e}")
        return 1
    return _print_outcome({**r, "reaction": r.get("reaction") or kind})


# --- reactions, moves, preview, log --------------------------------------------


def reaction_target(kind: str, quiet: bool) -> tuple[str, str]:
    """(list, kind) for edit.set_reaction / POST /settings."""
    if kind == "escalation":
        return "escalation", "blocked"
    return ("quiet" if quiet else "reactions"), kind


def known_moves() -> set[str] | None:
    """Every move name the bridge's daemon knows, or None if it can't say right now."""
    try:
        libs = bridge_request("/moves", timeout=MOVES_TIMEOUT)["libraries"]
    except (BridgeDown, KeyError):
        return None
    return {m for names in libs.values() for m in names}


def set_reaction(kind: str, quiet: bool, moves: list[str]) -> dict[str, Any] | None:
    """Change one reaction list; returns the settings summary or raises SettingsError /
    BridgeDown. A remote bridge checks the names itself; locally they're checked
    through the bridge when it's running."""
    list_name, k = reaction_target(kind, quiet)
    change = edit.set_reaction(list_name, k, moves)
    if _bridge().remote:
        body = {"list": list_name, "kind": k, "moves": moves}
        return bridge_request("/settings", {"reactions": body})["settings"]
    known = known_moves()
    unknown = sorted(set(moves) - known) if known is not None else []
    if unknown:
        raise SettingsError(f"not in the move libraries: {', '.join(unknown)}")
    return _summary(edit.update(change))


def reaction(kind: str, moves: list[str], quiet: bool = False, none: bool = False) -> int:
    """Show one reaction list, or set it (``none`` = no reaction)."""
    list_name, k = reaction_target(kind, quiet)
    label = f"{'quiet ' if list_name == 'quiet' else ''}{kind}"
    if moves or none:
        try:
            s = set_reaction(kind, quiet, [] if none else moves)
        except (SettingsError, BridgeDown) as e:
            print(f"error: {e}")
            return 1
    else:
        try:
            s = bridge_request("/status")["settings"] if _bridge().remote else _summary(load())
        except (SettingsError, BridgeDown) as e:
            print(f"error: {e}")
            return 1
    lists = s.get("reaction_lists")
    if lists is None:
        print("error: the bridge is an older version: update it to show reaction lists")
        return 1
    names = lists[list_name][k]
    print(f"{label}: {', '.join(names) if names else '(no reaction)'}")
    return 0


def moves(as_json: bool = False) -> int:
    if not as_json:
        print("Asking the bridge for the move libraries...", flush=True)
    try:
        libs = bridge_request("/moves", timeout=MOVES_TIMEOUT)["libraries"]
    except BridgeDown as e:
        print(f"error: {e}")
        return 1
    if as_json:
        print(json.dumps(libs, indent=2))
        return 0
    for dataset, names in libs.items():
        print(f"\n{dataset} ({len(names)})")
        width = max((len(n) for n in names), default=0) + 2
        per_row = max(1, 96 // width)
        for i in range(0, len(names), per_row):
            print("  " + "".join(n.ljust(width) for n in names[i : i + per_row]).rstrip())
    return 0


def play(move: str) -> int:
    print(f"Asking the bridge to play {move}...", flush=True)
    try:
        r = bridge_request("/play", {"move": move}, timeout=TRY_TIMEOUT)
    except BridgeDown as e:
        print(f"error: {e}")
        return 1
    return _print_outcome(r)


def play_line(r: dict[str, Any]) -> str:
    """One line for a ``try`` / ``play`` result."""
    outcome, move = r.get("outcome"), r.get("move")
    notes = []
    if r.get("quiet"):
        notes.append("quiet reactions")
    if r.get("woke"):
        notes.append("woke the robot first")
    if r.get("slept_again"):
        notes.append("asleep again")
    if r.get("enabled") is False:
        notes.append("reactions are off for real events")
    note = f"  ({', '.join(notes)})" if notes else ""
    if outcome in ("played", "interrupted"):
        return f"{outcome}: {move} in {r.get('seconds')} s{note}"
    if outcome == "no-reaction":
        return f"no reaction configured for {r.get('reaction')}{note}"
    detail = r.get("holder") or r.get("error") or ""
    return f"{outcome}{f': {move}' if move else ''}{f' ({detail})' if detail else ''}{note}"


def _print_outcome(r: dict[str, Any]) -> int:
    print(play_line(r))
    return 0 if r.get("outcome") in ("played", "interrupted", "no-reaction") else 1


def log(n: int = 20, as_json: bool = False) -> int:
    try:
        records = bridge_request(f"/log?n={n}")["records"]
    except BridgeDown as e:
        print(f"error: {e}")
        return 1
    if as_json:
        print(json.dumps(records, indent=2))
        return 0
    for r in records:
        print(log_line(r))
    if not records:
        print("(no events yet)")
    return 0


def _local_time(iso: str | None) -> str:
    if not iso:
        return "--:--:--"
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone().strftime("%H:%M:%S")
    except ValueError:
        return iso[11:19]


def log_line(r: dict[str, Any]) -> str:
    """One event-log record as a line: time, what, outcome."""
    t = _local_time(r.get("received"))
    kind = r.get("kind")
    if kind == "reaction":
        what = f"{r.get('reaction')} -> {r.get('move') or '-'}"
        extra = f"  {r['seconds']} s" if r.get("seconds") is not None else ""
        why = r.get("error") or r.get("holder") or ""
        return f"{t}  reaction  {what}: {r.get('outcome')}{extra}{f'  ({why})' if why else ''}"
    if kind in ("presence", "watchdog"):
        why = r.get("error") or r.get("holder") or ""
        tail = f"  ({why})" if why else ""
        return f"{t}  {kind:<8}  {r.get('action')}: {r.get('outcome')}{tail}"
    where = r.get("cwd") or r.get("session", "")[:8]
    detail = f" {r['detail']}" if r.get("detail") else ""
    return f"{t}  {r.get('source')}  {r.get('event')}{detail} -> {r.get('decision')}  {where}"
