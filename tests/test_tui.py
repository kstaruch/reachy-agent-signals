"""The TUI against a real bridge, reactor and fake daemon (Textual's test pilot)."""

import asyncio
import time

import pytest
from helpers import free_port, until  # noqa: F401

pytest.importorskip("textual")

from textual.widgets import DataTable, Input, Static  # noqa: E402

from reachy_signals.tui import (  # noqa: E402
    EditMoves,
    PickPresence,
    PickSignal,
    ReachyApp,
    parse_moves,
)


def test_parse_moves():
    assert parse_moves(" a, b  c,,") == ["a", "b", "c"]
    assert parse_moves("") == []


async def wait_for(pilot, pred, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        await pilot.pause()
        if pred():
            return True
        await asyncio.sleep(0.05)
    return False


def status_text(app):
    return str(app.query_one("#status", Static).render())


@pytest.mark.asyncio
async def test_status_and_toggles(live):
    _, bridge, _ = live
    app = ReachyApp()
    async with app.run_test(size=(120, 40)) as pilot:
        assert await wait_for(pilot, lambda: "awake, free" in status_text(app))
        await pilot.press("o")
        assert await wait_for(pilot, lambda: bridge.watcher.current().enabled is False)
        await pilot.press("u")
        assert await wait_for(pilot, lambda: bridge.watcher.current().quiet.enabled)
        await pilot.press("m")
        assert await wait_for(pilot, lambda: isinstance(app.screen, PickPresence))
        await pilot.press("down", "enter")  # off → auto, without passing other modes
        assert await wait_for(pilot, lambda: bridge.watcher.current().presence.mode == "auto")
        await pilot.press("m")
        assert await wait_for(pilot, lambda: isinstance(app.screen, PickPresence))
        await pilot.press("up", "enter")  # straight back to off: never through asleep
        assert await wait_for(pilot, lambda: bridge.watcher.current().presence.mode == "off")
        app.poll_status()
        assert await wait_for(pilot, lambda: "reactions: off" in status_text(app))


@pytest.mark.asyncio
async def test_edit_a_signal(live):
    _, bridge, _ = live
    app = ReachyApp()
    async with app.run_test(size=(120, 40)) as pilot:
        table = app.query_one("#signals", DataTable)
        assert await wait_for(pilot, lambda: table.row_count == 5)
        app.query_one("TabbedContent").active = "tab-signals"
        table.focus()
        table.move_cursor(row=1, column=1)  # done, normal list
        await pilot.press("enter")
        assert await wait_for(pilot, lambda: isinstance(app.screen, EditMoves))
        app.screen.query_one(Input).value = "attentive1, simple_nod"
        await pilot.press("enter")
        assert await wait_for(
            pilot, lambda: bridge.watcher.current().reactions.done == ("attentive1", "simple_nod")
        )
        assert await wait_for(
            pilot, lambda: "attentive1, simple_nod" in str(table.get_cell("done", "reactions"))
        )


@pytest.mark.asyncio
async def test_unknown_move_is_refused(live):
    _, bridge, _ = live
    app = ReachyApp()
    async with app.run_test(size=(120, 40)) as pilot:
        table = app.query_one("#signals", DataTable)
        assert await wait_for(pilot, lambda: table.row_count == 5)
        app.set_reaction("reactions", "done", ["moonwalk"])
        await asyncio.sleep(0.5)
        await pilot.pause()
        assert bridge.watcher.current().reactions.done == ("cheerful1",)


@pytest.mark.asyncio
async def test_preview_and_assign_a_move(live):
    fake, bridge, _ = live
    app = ReachyApp()
    async with app.run_test(size=(120, 40)) as pilot:
        moves = app.query_one("#moves", DataTable)
        assert await wait_for(pilot, lambda: moves.row_count > 3)
        app.query_one("TabbedContent").active = "tab-moves"
        app.query_one("#filter", Input).value = "attent"
        assert await wait_for(pilot, lambda: moves.row_count == 1)
        moves.focus()
        await pilot.press("enter")
        assert await wait_for(pilot, lambda: fake.played == ["attentive1"])
        assert await wait_for(pilot, lambda: app.status and "blocked" in str(status_text(app)))
        await pilot.press("a")
        assert await wait_for(pilot, lambda: isinstance(app.screen, PickSignal))
        await pilot.press("down", "enter")  # second option: done
        assert await wait_for(
            pilot, lambda: bridge.watcher.current().reactions.done == ("cheerful1", "attentive1")
        )


@pytest.mark.asyncio
async def test_log_tab_shows_records(live):
    fake, _, _ = live
    app = ReachyApp()
    async with app.run_test(size=(120, 40)) as pilot:
        assert await wait_for(pilot, lambda: app.status is not None)
        app.play("/play", {"move": "simple_nod"}, "simple_nod")
        assert await wait_for(pilot, lambda: fake.played == ["simple_nod"])
        await pilot.press("3", "4")  # Moves (focus in its table), then Log: it must stay on Log
        assert await wait_for(pilot, lambda: app.query_one("TabbedContent").active == "tab-log")
        await pilot.pause()
        assert app.query_one("TabbedContent").active == "tab-log"
        app.poll_log()
        log = app.query_one("#log")
        assert await wait_for(pilot, lambda: any("simple_nod" in line for line in log.lines))


@pytest.mark.asyncio
async def test_bridge_down(tmp_path, monkeypatch):
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"[bridge]\nport = {free_port()}\n", encoding="utf-8")
    monkeypatch.setenv("REACHY_SIGNALS_CONFIG", str(cfg))
    app = ReachyApp()
    async with app.run_test(size=(120, 40)) as pilot:
        assert await wait_for(pilot, lambda: "bridge not reachable" in status_text(app))
        await pilot.press("o")  # no status yet: a warning, not a crash
        await pilot.pause()


@pytest.mark.asyncio
async def test_quick_changes_build_on_each_other(live, monkeypatch):
    """A second change right after the first starts from the first's result, not from a
    /status that predates the bridge's reload."""
    _, bridge, _ = live
    monkeypatch.setattr("reachy_signals.tui.STATUS_EVERY", 60.0)  # no help from polling
    app = ReachyApp()
    async with app.run_test(size=(120, 40)) as pilot:
        moves = app.query_one("#moves", DataTable)
        assert await wait_for(pilot, lambda: moves.row_count > 3)
        await pilot.press("3")
        for name in ("attentive1", "simple_nod"):
            moves.move_cursor(row=moves.get_row_index(name))
            await pilot.press("a")
            assert await wait_for(pilot, lambda: isinstance(app.screen, PickSignal))
            await pilot.press("down", "enter")  # done
            assert await wait_for(pilot, lambda n=name: n in app._current("reactions", "done"))
        expected = ("cheerful1", "attentive1", "simple_nod")
        assert await wait_for(pilot, lambda: bridge.watcher.current().reactions.done == expected)
        await pilot.press("o")
        assert await wait_for(pilot, lambda: bridge.watcher.current().enabled is False)
        await pilot.press("o")
        assert await wait_for(pilot, lambda: bridge.watcher.current().enabled is True)


@pytest.mark.asyncio
async def test_typing_goes_to_inputs_not_bindings(live):
    _, bridge, _ = live
    before = bridge.watcher.current()
    app = ReachyApp()
    async with app.run_test(size=(120, 40)) as pilot:
        moves = app.query_one("#moves", DataTable)
        assert await wait_for(pilot, lambda: moves.row_count > 3)
        await pilot.press("2")  # Signals tab, then `/` jumps to the filter on Moves
        await pilot.press("slash")
        filt = app.query_one("#filter", Input)
        assert await wait_for(pilot, lambda: app.focused is filt)
        await pilot.press(*"oumq1at")
        assert filt.value == "oumq1at"
        assert app.query_one("TabbedContent").active == "tab-moves"
        await pilot.press("ctrl+u")  # clear the filter (Input: delete to start)
        await pilot.press("down")
        assert await wait_for(pilot, lambda: app.focused is moves)
        await pilot.press("2")
        table = app.query_one("#signals", DataTable)
        table.move_cursor(row=1, column=1)
        await pilot.press("enter")
        assert await wait_for(pilot, lambda: isinstance(app.screen, EditMoves))
        box = app.screen.query_one(Input)
        await pilot.press("ctrl+u", *"oumq1at")
        assert box.value == "oumq1at"
        await pilot.press("escape")
        assert await wait_for(pilot, lambda: not isinstance(app.screen, EditMoves))
        await pilot.pause()
        after = bridge.watcher.current()
        assert (after.enabled, after.quiet.enabled, after.presence.mode) == (
            before.enabled,
            before.quiet.enabled,
            before.presence.mode,
        )
        assert after.reactions == before.reactions


@pytest.mark.asyncio
async def test_older_bridge(tmp_path, monkeypatch):
    """A bridge from before the TUI: no reaction lists, 404 on /moves and /log."""
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from reachy_signals.bridge import settings_summary
    from reachy_signals.settings import Settings

    settings = settings_summary(Settings(), tmp_path / "config.toml")
    for key in ("reaction_lists", "escalation_after", "watchdog"):
        settings.pop(key)
    status = {
        "ok": True,
        "started_at": "2026-12-05T03:25:01.000Z",
        "events": {},
        "settings": settings,
        "robot": {
            "reachable": True,
            "state": "running",
            "motors": "enabled",
            "lock": "free",
            "version": "1.14.0",
            "daemon_url": "x",
        },
        "presence": {"mode": "off", "phone": None, "robot": "awake", "missed": False},
        "blocked_sessions": [],
    }

    class Old(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            found = self.path == "/status"
            data = json.dumps(status if found else {"error": "not found"}).encode()
            self.send_response(200 if found else 404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Old)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}).start()
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"[bridge]\nport = {server.server_address[1]}\n", encoding="utf-8")
    monkeypatch.setenv("REACHY_SIGNALS_CONFIG", str(cfg))
    try:
        app = ReachyApp()
        async with app.run_test(size=(120, 40)) as pilot:
            assert await wait_for(pilot, lambda: "awake, free" in status_text(app))
            signals = app.query_one("#signals", DataTable)
            assert await wait_for(pilot, lambda: signals.row_count == 1)
            assert "older version" in str(signals.get_row_at(0)[0])
            moves = app.query_one("#moves", DataTable)
            assert await wait_for(pilot, lambda: moves.row_count == 1)
            assert "older version" in str(moves.get_row_at(0)[0])
            log = app.query_one("#log")
            assert await wait_for(pilot, lambda: any("older version" in x for x in log.lines))
            await pilot.press("2", "enter")  # editing a signal: a warning, not a crash
            await pilot.pause()
            assert not isinstance(app.screen, EditMoves)
    finally:
        server.shutdown()
        server.server_close()
