import random
import threading

import pytest
from helpers import free_port

from reachy_signals.bridge import Bridge, make_server
from reachy_signals.eventlog import EventLog
from reachy_signals.reactor import Reactor
from reachy_signals.watch import SettingsWatcher


@pytest.fixture(autouse=True)
def isolated_paths(tmp_path, monkeypatch):
    """Never touch the real settings file or event log from tests."""
    monkeypatch.setenv("REACHY_SIGNALS_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.setenv("REACHY_SIGNALS_LOG_DIR", str(tmp_path / "logs"))


@pytest.fixture
def bridge_server(tmp_path):
    """A real bridge on a free localhost port. Yields (bridge, port, config_path)."""
    cfg = tmp_path / "config.toml"
    bridge = Bridge(SettingsWatcher(cfg), EventLog(tmp_path / "logs" / "events.jsonl"))
    server = make_server(bridge, 0)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
    thread.start()
    try:
        yield bridge, server.server_address[1], cfg
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.fixture
def fake_daemon():
    """A fake daemon on a free port. Yields (FakeDaemon, base_url)."""
    from fake_daemon import FakeDaemon, _Server

    fake = FakeDaemon()
    server = _Server(fake)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
    thread.start()
    try:
        yield fake, f"http://127.0.0.1:{server.server_address[1]}/api"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.fixture
def live(fake_daemon, tmp_path, monkeypatch):
    """Bridge + reactor + watcher thread, wired to the fake daemon like `serve` does."""
    fake, url = fake_daemon
    port = free_port()
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'# my comment\nenabled = true\n\n[bridge]\nport = {port}\ndaemon_url = "{url}"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("REACHY_SIGNALS_CONFIG", str(cfg))
    watcher = SettingsWatcher(cfg, interval=0.1)
    log = EventLog(tmp_path / "logs" / "events.jsonl")
    reactor = Reactor(watcher.current, log, rng=random.Random(1))
    bridge = Bridge(watcher, log, reactor)
    server = make_server(bridge, port)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
    thread.start()
    reactor.start()
    watcher.start()
    try:
        yield fake, bridge, cfg
    finally:
        watcher.stop()
        reactor.stop()
        server.shutdown()
        server.server_close()
        thread.join()
