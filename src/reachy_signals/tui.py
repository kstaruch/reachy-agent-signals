"""``reachy-signals tui``: a full-screen control panel (Textual, the ``tui`` extra; D13).

A thin client over the same bridge requests and settings changes as the CLI
(control.py): it never talks to the daemon. Every request runs in a thread worker,
so a slow bridge or a long move never freezes the screen. Polls never overlap, and
only one move plays at a time.

Tabs: Status (with the on/off, quiet and presence toggles), Signals (which moves each
signal plays), Moves (the libraries: preview a move, assign it to a signal), Log.
"""

from __future__ import annotations

import functools
import threading
import time
from collections.abc import Callable
from typing import Any

from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import (
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    Log,
    OptionList,
    Static,
    TabbedContent,
    TabPane,
)
from textual.widgets.option_list import Option

from . import control, edit
from .control import BridgeDown
from .settings import PRESENCE_MODES, SettingsError

STATUS_EVERY = 3.0  # seconds
LOG_EVERY = 5.0
LOG_RECORDS = 200
# After a change the bridge's /status shows the old settings until its hot reload
# (~1 s): keep the settings the change returned for this long.
SETTINGS_HOLD = 2.5
PRESENCE_HELP = {
    "off": "presence ignored, the robot reacts as before",
    "auto": "awake while your phone is near, asleep after it's away a while",
    "awake": "kept awake whatever the phone does",
    "asleep": "kept asleep (sleeps now)",
}
SIGNALS = ("started", "done", "blocked", "missed", "escalation")
SIGNAL_HELP = {
    "started": "the agent began a task",
    "done": "the agent finished",
    "blocked": "the agent needs you",
    "missed": "after waking, if something was missed",
    "escalation": "still blocked after a while",
}
# DataTable columns of the Signals tab that hold a reaction list → the list's name.
LIST_COLUMNS = {1: "reactions", 2: "quiet"}


def background(method: Callable[..., None]) -> Callable[..., None]:
    """Run the method on a daemon thread: an HTTP request never blocks the screen, and
    quitting never waits for one (a bridge that doesn't answer can hang for seconds).
    Textual's thread workers are waited for on exit, so they aren't used here."""

    @functools.wraps(method)
    def start(self: Any, *args: Any, **kwargs: Any) -> None:
        threading.Thread(
            target=method, args=(self, *args), kwargs=kwargs, daemon=True, name=method.__name__
        ).start()

    return start


def parse_moves(text: str) -> list[str]:
    """``"a, b c"`` → ``["a", "b", "c"]``: commas or spaces between names."""
    return [m for m in text.replace(",", " ").split() if m]


def list_label(list_name: str, kind: str) -> str:
    if list_name == "escalation":
        return "escalation (still blocked)"
    return f"{'quiet ' if list_name == 'quiet' else ''}{kind}"


class EditMoves(ModalScreen[list[str] | None]):
    """Edit one reaction list as text. Enter saves, Escape cancels."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, title: str, moves: list[str]) -> None:
        super().__init__()
        self._title, self._moves = title, moves

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(f"Moves for {self._title}", markup=False)
            yield Input(", ".join(self._moves), id="moves")
            yield Label(
                "Comma or space separated. Several = random pick. Empty = no reaction.\n"
                "Enter saves, Escape cancels.",
                classes="hint",
            )

    @on(Input.Submitted)
    def save(self, event: Input.Submitted) -> None:
        self.dismiss(parse_moves(event.value))

    def action_cancel(self) -> None:
        self.dismiss(None)


class PickSignal(ModalScreen[tuple[str, str] | None]):
    """Choose the reaction list a move is added to."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, move: str) -> None:
        super().__init__()
        self._move = move

    def compose(self) -> ComposeResult:
        options = [Option(f"{k}  ({SIGNAL_HELP[k]})", id=f"reactions:{k}") for k in SIGNALS[:4]]
        options.append(
            Option(f"escalation  ({SIGNAL_HELP['escalation']})", id="escalation:blocked")
        )
        options += [Option(f"quiet {k}", id=f"quiet:{k}") for k in SIGNALS[:4]]
        with Vertical(id="dialog"):
            yield Label(f"Add {self._move} to which signal?", markup=False)
            yield OptionList(*options)
            yield Label("Enter adds it, Escape cancels.", classes="hint")

    @on(OptionList.OptionSelected)
    def pick(self, event: OptionList.OptionSelected) -> None:
        list_name, kind = (event.option.id or "").split(":")
        self.dismiss((list_name, kind))

    def action_cancel(self) -> None:
        self.dismiss(None)


class PickPresence(ModalScreen[str | None]):
    """Choose the presence mode: one choice, one change (cycling through `asleep` on
    the way to `off` would put the robot to sleep)."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, current: str) -> None:
        super().__init__()
        self._current = current

    def compose(self) -> ComposeResult:
        options = [
            Option(f"{m}{'  (now)' if m == self._current else ''}  {PRESENCE_HELP[m]}", id=m)
            for m in PRESENCE_MODES
        ]
        with Vertical(id="dialog"):
            yield Label("Presence mode")
            yield OptionList(*options)
            yield Label("Enter sets it, Escape cancels.", classes="hint")

    def on_mount(self) -> None:
        self.query_one(OptionList).highlighted = PRESENCE_MODES.index(self._current)

    @on(OptionList.OptionSelected)
    def pick(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option.id)

    def action_cancel(self) -> None:
        self.dismiss(None)


class ReachyApp(App[None]):
    TITLE = "Reachy signals"
    CSS = """
    #status { padding: 1 2; }
    #signals-help, #moves-help { padding: 0 1; color: $text-muted; }
    #filter { margin: 0 1; height: 3; }
    EditMoves, PickSignal, PickPresence { align: center middle; }
    #dialog {
        width: 72; height: auto; max-height: 90%;
        padding: 1 2; border: thick $accent; background: $surface;
    }
    #dialog OptionList { height: auto; max-height: 14; }
    .hint { color: $text-muted; margin-top: 1; }
    """
    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("1", "show_tab('tab-status')", "Status", show=False),
        Binding("2", "show_tab('tab-signals')", "Signals", show=False),
        Binding("3", "show_tab('tab-moves')", "Moves", show=False),
        Binding("4", "show_tab('tab-log')", "Log", show=False),
        Binding("slash", "filter", "Filter moves", show=False),
        Binding("o", "toggle_enabled", "Reactions on/off"),
        Binding("u", "toggle_quiet", "Quiet"),
        Binding("m", "pick_presence", "Presence mode"),
        Binding("r", "refresh", "Refresh"),
        Binding("t", "try_signal", "Play signal", show=False),
        Binding("a", "assign_move", "Add to signal", show=False),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.status: dict[str, Any] | None = None
        self.libraries: dict[str, list[str]] | None = None
        self._polling = threading.Lock()  # one /status request at a time
        self._log_polling = threading.Lock()
        self._busy = threading.Lock()  # one move or settings change at a time
        self._last_log: Any = None
        self._held: tuple[float, dict[str, Any]] | None = None  # (until, settings)
        self._filter_next = False  # `/`: focus the filter, not the table, on Moves
        self._moves_requested = False
        self._quitting = False

    # --- layout ---------------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Header()
        with TabbedContent(initial="tab-status"):
            with TabPane("Status", id="tab-status"):
                yield Static("Asking the bridge...", id="status", markup=False)
            with TabPane("Signals", id="tab-signals"):
                yield Label(
                    "Enter: edit the moves in the selected cell   t: play this signal's reaction",
                    id="signals-help",
                )
                yield DataTable(id="signals", cursor_type="cell", zebra_stripes=True)
            with TabPane("Moves", id="tab-moves"):
                yield Input(placeholder="filter moves (/), Enter or Down to the list", id="filter")
                yield Label(
                    "Enter: play the move on the robot   a: add it to a signal   /: filter",
                    id="moves-help",
                )
                yield DataTable(id="moves", cursor_type="row", zebra_stripes=True)
            with TabPane("Log", id="tab-log"):
                yield Log(id="log", max_lines=1000)
        yield Footer()

    def on_mount(self) -> None:
        bridge = control._bridge()
        self.sub_title = bridge.client_url
        signals = self.query_one("#signals", DataTable)
        signals.add_column("signal", key="signal")
        signals.add_column("moves", key="reactions")
        signals.add_column("moves in quiet mode", key="quiet")
        self.query_one("#moves", DataTable).add_columns("move", "library")
        self.poll_status()  # the move list loads after the bridge first answers
        self.poll_log()
        self.set_interval(STATUS_EVERY, self.poll_status)
        self.set_interval(LOG_EVERY, self.poll_log)

    def _ui(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        """From a background thread: run ``fn`` on the UI thread, unless the app quit."""
        if self._quitting:
            return
        try:
            self.call_from_thread(fn, *args, **kwargs)
        except Exception:
            # Quitting while the request was out: the loop may be gone, the call
            # cancelled, or the widgets already removed. Otherwise it's a real error.
            loop = self._loop
            if not (self._quitting or loop is None or loop.is_closed()):
                raise

    def exit(self, *args: Any, **kwargs: Any) -> None:
        self._quitting = True
        super().exit(*args, **kwargs)

    # --- tabs -------------------------------------------------------------------

    # The widget that gets focus when a tab is shown. Focus left in a hidden pane
    # would pull the view back to that pane.
    TAB_FOCUS = {"tab-signals": "#signals", "tab-moves": "#moves", "tab-log": "#log"}

    def action_show_tab(self, tab: str) -> None:
        self.query_one(TabbedContent).active = tab

    @on(TabbedContent.TabActivated)
    def focus_tab(self, event: TabbedContent.TabActivated) -> None:
        target = self.TAB_FOCUS.get(event.pane.id or "")
        if target == "#moves" and self._filter_next:
            self._filter_next = False
            target = "#filter"
        if target:
            self.query_one(target).focus()
        else:
            self.set_focus(None)

    def action_filter(self) -> None:
        tabs = self.query_one(TabbedContent)
        if tabs.active == "tab-moves":
            self.query_one("#filter", Input).focus()
        else:
            self._filter_next = True
            tabs.active = "tab-moves"

    @on(Input.Submitted, "#filter")
    def filter_done(self) -> None:
        self.query_one("#moves", DataTable).focus()

    def on_key(self, event: Any) -> None:
        if event.key == "down" and self.focused is self.query_one("#filter", Input):
            self.query_one("#moves", DataTable).focus()
            event.stop()

    # --- status -----------------------------------------------------------------

    @background
    def poll_status(self) -> None:
        if not self._polling.acquire(blocking=False):
            return
        try:
            try:
                st, error = control.bridge_request("/status"), None
            except BridgeDown as e:
                st, error = None, str(e)
        finally:
            self._polling.release()
        self._ui(self.show_status, st, error)

    def show_status(self, st: dict[str, Any] | None, error: str | None) -> None:
        if st is not None and self._held is not None:
            until, settings = self._held
            if time.monotonic() < until:
                st = {**st, "settings": settings}  # this poll may predate the reload
            else:
                self._held = None
        self.status = st
        view = self.query_one("#status", Static)
        if st is None:
            view.update(f"bridge:    {error}")
            return
        bridge = control._bridge()
        lines = control.status_lines(st, bridge.url if bridge.remote else "")
        lines += ["", "o: reactions on/off   u: quiet on/off   m: presence mode"]
        view.update("\n".join(lines))
        self.show_signals(st["settings"])
        if not self._moves_requested:
            # Only now: a /moves request may wait up to MOVES_TIMEOUT, so don't start
            # one against a bridge that isn't answering.
            self._moves_requested = True
            self.load_moves()

    def show_signals(self, settings: dict[str, Any]) -> None:
        table = self.query_one("#signals", DataTable)
        lists = settings.get("reaction_lists")
        if lists is None:
            if table.row_count == 0:
                old = "the bridge is an older version: update it to edit signals"
                table.add_row(Text(old), Text(""), Text(""))
            return

        def cell(names: list[str]) -> Text:
            return Text(", ".join(names) if names else "(no reaction)")

        rows = {
            kind: (
                Text(f"{kind}  ({SIGNAL_HELP[kind]})"),
                cell(lists["reactions"][kind]),
                cell(lists["quiet"][kind]),
            )
            for kind in SIGNALS[:4]
        }
        after = settings.get("escalation_after")
        rows["escalation"] = (
            Text(f"escalation  (still blocked after {after:.0f}s)" if after else "escalation"),
            cell(lists["escalation"]["blocked"]),
            Text("(same; muted if quiet blocked is empty)", style="dim"),
        )
        if table.row_count != len(rows):
            table.clear()
            for kind, cells in rows.items():
                table.add_row(*cells, key=kind)
            return
        for kind, cells in rows.items():
            for col, value in zip(("signal", "reactions", "quiet"), cells, strict=True):
                table.update_cell(kind, col, value)

    # --- signals ------------------------------------------------------------------

    def _selected_list(self) -> tuple[str, str] | None:
        """(list, kind) under the Signals cursor, or None for a cell that isn't a list."""
        table = self.query_one("#signals", DataTable)
        if table.row_count == 0 or table.cursor_column not in LIST_COLUMNS:
            return None
        kind = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        if kind not in SIGNALS:
            return None
        if kind == "escalation":
            return ("escalation", "blocked") if table.cursor_column == 1 else None
        return LIST_COLUMNS[table.cursor_column], kind

    def _current(self, list_name: str, kind: str) -> list[str]:
        lists = ((self.status or {}).get("settings") or {}).get("reaction_lists") or {}
        return list((lists.get(list_name) or {}).get(kind, []))

    @on(DataTable.CellSelected, "#signals")
    def edit_signal(self) -> None:
        target = self._selected_list()
        if target is None:
            self.notify("Pick a cell in a moves column.", severity="warning")
            return
        list_name, kind = target

        def save(moves: list[str] | None) -> None:
            if moves is not None:
                self.set_reaction(list_name, kind, moves)

        self.push_screen(EditMoves(list_label(list_name, kind), self._current(*target)), save)

    def action_try_signal(self) -> None:
        if self.query_one(TabbedContent).active != "tab-signals":
            return
        table = self.query_one("#signals", DataTable)
        if table.row_count == 0:
            return
        kind = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        if kind in SIGNALS:
            self.play("/try", {"event": kind}, f"the {kind} reaction")

    @background
    def set_reaction(self, list_name: str, kind: str, moves: list[str]) -> None:
        def change() -> str:
            quiet = list_name == "quiet"
            k = "escalation" if list_name == "escalation" else kind
            summary = control.set_reaction(k, quiet, moves)
            shown = ", ".join(moves) if moves else "no reaction"
            return f"{list_label(list_name, kind)}: {shown}", summary

        self._change(change)

    # --- moves ----------------------------------------------------------------------

    @background
    def load_moves(self) -> None:
        try:
            libs = control.bridge_request("/moves", timeout=control.MOVES_TIMEOUT)["libraries"]
        except (BridgeDown, KeyError) as e:
            self._ui(self._moves_failed, str(e))
            return
        self._ui(self._moves_loaded, libs)

    def _moves_failed(self, error: str) -> None:
        self._moves_requested = False  # try again after the next good status
        table = self.query_one("#moves", DataTable)
        table.clear()
        table.add_row(Text(f"can't list moves: {error}"), Text(""))

    def _moves_loaded(self, libs: dict[str, list[str]]) -> None:
        self.libraries = libs
        self.show_moves(self.query_one("#filter", Input).value)

    @on(Input.Changed, "#filter")
    def filter_moves(self, event: Input.Changed) -> None:
        self.show_moves(event.value)

    def show_moves(self, text: str) -> None:
        if self.libraries is None:
            return
        table = self.query_one("#moves", DataTable)
        table.clear()
        needle = text.strip().lower()
        seen: set[str] = set()
        for dataset, names in self.libraries.items():
            short = dataset.rsplit("/", 1)[-1].removeprefix("reachy-mini-").removesuffix("-library")
            for name in names:
                # A name in both libraries plays from the first (daemon.DATASETS order).
                if needle in name.lower() and name not in seen:
                    seen.add(name)
                    table.add_row(Text(name), Text(short), key=name)

    def _selected_move(self) -> str | None:
        table = self.query_one("#moves", DataTable)
        if table.row_count == 0 or self.libraries is None:
            return None
        return table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value

    @on(DataTable.RowSelected, "#moves")
    def preview_move(self) -> None:
        move = self._selected_move()
        if move:
            self.play("/play", {"move": move}, move)

    def action_assign_move(self) -> None:
        if self.query_one(TabbedContent).active != "tab-moves":
            return
        move = self._selected_move()
        if not move:
            return

        def add(target: tuple[str, str] | None) -> None:
            if target is None:
                return
            current = self._current(*target)
            if move in current:
                self.notify(f"{move} is already in {list_label(*target)}.")
                return
            self.set_reaction(*target, [*current, move])

        self.push_screen(PickSignal(move), add)

    # --- playing ----------------------------------------------------------------------

    @background
    def play(self, path: str, body: dict[str, Any], what: str) -> None:
        if not self._busy.acquire(blocking=False):
            self._ui(self.notify, "Busy: wait for the current request.")
            return
        try:
            self._ui(self.notify, f"Playing {what}...")
            try:
                r = control.bridge_request(path, body, timeout=control.TRY_TIMEOUT)
            except BridgeDown as e:
                self._ui(self.notify, str(e), severity="error")
                return
            ok = r.get("outcome") in ("played", "interrupted", "no-reaction")
            line = control.play_line(r)
            self._ui(self.notify, line, severity="information" if ok else "error")
        finally:
            self._busy.release()
        self._ui(self.poll_status)

    # --- toggles ------------------------------------------------------------------------

    def _settings(self) -> dict[str, Any] | None:
        s = (self.status or {}).get("settings")
        if s is None:
            self.notify("No answer from the bridge yet.", severity="warning")
        return s

    def action_toggle_enabled(self) -> None:
        s = self._settings()
        if s is not None:
            value = not s["enabled"]
            label = f"Reactions: {'on' if value else 'off'}"
            self.change_setting("enabled", value, edit.set_enabled(value), label)

    def action_toggle_quiet(self) -> None:
        s = self._settings()
        if s is not None:
            value = not s["quiet"]["enabled"]
            label = f"Quiet mode: {'on' if value else 'off'}"
            if not value and s["quiet"]["active"] and s["quiet"]["schedule"]:
                label += " (still on while the quiet schedule is active)"
            self.change_setting("quiet", value, edit.set_quiet(value), label)

    def action_pick_presence(self) -> None:
        s = self._settings()
        if s is None:
            return

        def pick(mode: str | None) -> None:
            if mode is not None and mode != s["presence"]["mode"]:
                self.change_setting("presence", mode, edit.set_presence(mode), f"Presence: {mode}")

        self.push_screen(PickPresence(s["presence"]["mode"]), pick)

    @background
    def change_setting(self, key: str, value: Any, change: Any, message: str) -> None:
        def do() -> tuple[str, dict[str, Any]]:
            return message, control.apply_change(key, value, change)

        self._change(do)

    def _change(self, do: Callable[[], tuple[str, dict[str, Any] | None]]) -> None:
        """Run one settings change on a worker thread, report it, show its result at
        once (the next poll may not have it yet), refresh the status."""
        if not self._busy.acquire(blocking=False):
            self._ui(self.notify, "Busy: wait for the current request.")
            return
        try:
            message, summary = do()
            if summary is not None:
                self._ui(self._apply_settings, summary)
        except (SettingsError, BridgeDown) as e:
            self._ui(self.notify, str(e), severity="error")
            return
        finally:
            self._busy.release()
        self._ui(self.notify, message)
        self._ui(self.poll_status)

    def _apply_settings(self, settings: dict[str, Any]) -> None:
        """The settings a change answered with: what the next action must start from."""
        self._held = (time.monotonic() + SETTINGS_HOLD, settings)
        if self.status is not None:
            self.status = {**self.status, "settings": settings}
            self.show_signals(settings)

    def action_refresh(self) -> None:
        self.poll_status()
        self.poll_log()

    # --- log ------------------------------------------------------------------------------

    @background
    def poll_log(self) -> None:
        if not self._log_polling.acquire(blocking=False):
            return
        try:
            try:
                records = control.bridge_request(f"/log?n={LOG_RECORDS}")["records"]
            except (BridgeDown, KeyError) as e:
                self._ui(self._show_log, None, str(e))
                return
        finally:
            self._log_polling.release()
        self._ui(self._show_log, records, None)

    def _show_log(self, records: list[dict[str, Any]] | None, error: str | None) -> None:
        log = self.query_one("#log", Log)
        key = records[-1] if records else error
        if key == self._last_log:
            return
        self._last_log = key
        log.clear()
        if records is None:
            log.write_line(f"can't read the log: {error}")
            return
        log.write_lines([control.log_line(r) for r in records] or ["(no events yet)"])


def run() -> int:
    ReachyApp().run()
    return 0
