"""Daemon watchdog (D12): settings, the pure policy, the reactor against a fake daemon."""

import random
import subprocess
import sys
import time

import pytest

from reachy_signals.control import _robot_line, _watchdog_line
from reachy_signals.eventlog import EventLog
from reachy_signals.events import Event
from reachy_signals.reactor import Reactor, run_command
from reachy_signals.settings import SettingsError, parse
from reachy_signals.watchdog import CHECK_EVERY, RECOVERED, RESTART, Watchdog

CMD = ["systemctl", "--user", "restart", "reachy-daemon"]


def wset(**w):
    return parse({"watchdog": {"restart_command": CMD, "after": "60s", **w}})


# --- settings -----------------------------------------------------------------


def test_watchdog_off_by_default():
    s = parse({})
    assert s.watchdog.restart_command == ()
    assert (s.watchdog.after, s.watchdog.max_interval) == (60.0, 1800.0)
    assert not Watchdog.enabled(s)


def test_watchdog_settings_parse():
    s = parse({"watchdog": {"restart_command": CMD, "after": "2m", "max_interval": "1h"}})
    assert s.watchdog.restart_command == tuple(CMD)
    assert (s.watchdog.after, s.watchdog.max_interval) == (120.0, 3600.0)


@pytest.mark.parametrize(
    "w",
    [
        {"restart_command": "systemctl --user restart reachy-daemon"},  # a string, not argv
        {"restart_command": ["systemctl", ""]},
        {"restart_command": ["systemctl", 1]},
        {"after": "0s"},
        {"after": "10m", "max_interval": "5m"},
    ],
)
def test_bad_watchdog_settings_rejected(w):
    with pytest.raises(SettingsError):
        parse({"watchdog": w})


# --- policy ---------------------------------------------------------------------


def test_disabled_watchdog_never_checks():
    w, s = Watchdog(), parse({})
    assert not w.due(s, 0.0) and w.next_wakeup(s) is None


def test_restart_only_after_error_lasted_after():
    w, s = Watchdog(), wset()
    assert w.due(s, 0.0)
    assert not w.observe("error", "Motor communication error!", s, 0.0)
    assert not w.due(s, 1.0) and w.due(s, CHECK_EVERY)
    assert not w.observe("error", "x", s, 30.0)
    assert w.observe("error", "x", s, 60.0)


def test_running_and_unreachable_dont_restart():
    w, s = Watchdog(), wset()
    for t in (0.0, 100.0, 1000.0):
        assert not w.observe("running", "", s, t)
        assert not w.observe(None, "", s, t + 1)
    assert w.error_since is None


def test_backoff_doubles_and_is_capped():
    w, s = Watchdog(), wset(max_interval="5m")
    w.observe("error", "x", s, 0.0)
    assert w.observe("error", "x", s, 60.0) == RESTART
    w.restarted(s, 60.0, "done")  # next no sooner than 60 + 120
    assert not w.observe("error", "x", s, 170.0)
    assert w.observe("error", "x", s, 180.0)
    w.restarted(s, 180.0, "done")  # + 240
    assert not w.observe("error", "x", s, 400.0) and w.observe("error", "x", s, 420.0)
    w.restarted(s, 420.0, "done")  # + 480, capped to 300
    assert w.observe("error", "x", s, 720.0)


def test_unreachable_after_restart_keeps_the_backoff():
    w, s = Watchdog(), wset()
    w.observe("error", "x", s, 0.0)
    w.observe("error", "x", s, 60.0)
    w.restarted(s, 60.0, "done")
    w.observe(None, "", s, 70.0)  # daemon still starting
    assert w.attempts == 1 and w.error_since == 0.0
    assert not w.observe("error", "x", s, 100.0)


def test_running_ends_the_run():
    w, s = Watchdog(), wset()
    assert w.observe("running", "", s, 0.0) is None  # no run: nothing recovered
    w.observe("error", "x", s, 0.0)
    w.observe("error", "x", s, 60.0)
    w.restarted(s, 60.0, "done")
    assert w.observe("running", "", s, 90.0) == RECOVERED
    assert w.observe("running", "", s, 120.0) is None
    assert (w.error_since, w.attempts, w.next_restart) == (None, 0, 0.0)
    w.observe("error", "x", s, 100.0)  # a new run waits `after` again
    assert not w.observe("error", "x", s, 150.0) and w.observe("error", "x", s, 160.0)


def test_summary_and_status_lines():
    w, s = Watchdog(), wset()
    assert w.summary(s, 0.0) == {"enabled": True}
    assert _watchdog_line(w.summary(s, 0.0)) == "on"
    w.observe("error", "Motor communication error!", s, 0.0)
    summary = w.summary(s, 20.0)
    assert summary["error_for"] == 20.0 and summary["restart_in"] == 40.0
    assert _watchdog_line(summary) == "daemon in error for 20s, restart in 40s"
    w.restarted(s, 60.0, "error", error="exit code 1")
    line = _watchdog_line(w.summary(s, 90.0))
    assert "last restart 30s ago: error (exit code 1)" in line
    assert _watchdog_line({"enabled": False}).startswith("off")
    robot = {"reachable": True, "state": "error", "error": "x", "version": "1.14.0"}
    assert "the watchdog restarts" in _robot_line(robot, None, {"enabled": True})
    assert "once the cause is fixed" in _robot_line(robot, None, {"enabled": False})


# --- reactor end to end (fake daemon) ---------------------------------------------


def until(pred, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


def test_run_command_runs_without_a_shell():
    code, out = run_command([sys.executable, "-c", "print('hi'); raise SystemExit(3)"], 10.0)
    assert (code, out) == (3, "hi")


def restarted_daemon(fake):
    """What a real restart leaves: running again, robot woken on start."""
    fake.error = None
    fake.motor_mode = "enabled"


class Runner:
    """Stands in for the restart command: records calls, can fix the fake daemon."""

    def __init__(self, fake, fixes=True, code=0, raises=None):
        self.fake, self.fixes, self.code, self.raises = fake, fixes, code, raises
        self.calls = []

    def __call__(self, argv, timeout):
        self.calls.append(argv)
        if self.raises:
            raise self.raises
        if self.fixes:
            restarted_daemon(self.fake)
        return self.code, "output"


@pytest.fixture
def make(fake_daemon, tmp_path, monkeypatch):
    monkeypatch.setattr("reachy_signals.watchdog.CHECK_EVERY", 0.05)
    monkeypatch.setattr("reachy_signals.presence.RETRY", 0.05)
    fake, url = fake_daemon
    reactors = []

    def factory(runner, **extra):
        cfg = {
            "s": parse(
                {
                    "bridge": {"daemon_url": url},
                    "watchdog": {"restart_command": CMD, "after": "0.1s"},
                    **extra,
                }
            )
        }
        log = EventLog(tmp_path / "events.jsonl")
        r = Reactor(lambda: cfg["s"], log, rng=random.Random(1), runner=runner)
        r.start()
        reactors.append(r)
        return r, log, cfg

    yield fake, factory
    for r in reactors:
        r.stop()


def watchdog_records(log):
    return [x for x in log.tail(200) if x.get("kind") == "watchdog"]


def test_daemon_in_error_is_restarted_once(make):
    fake, factory = make
    fake.error = "Motor communication error! Check connections and power supply."
    runner = Runner(fake)
    r, log, _ = factory(runner)
    assert until(lambda: watchdog_records(log))
    assert until(lambda: "error_for" not in r.status()["watchdog"])
    time.sleep(0.3)
    assert runner.calls == [CMD]
    (rec,) = watchdog_records(log)
    assert rec["outcome"] == "done" and rec["daemon_error"].startswith("Motor communication")


def test_running_daemon_is_never_restarted(make):
    fake, factory = make
    runner = Runner(fake)
    r, _, _ = factory(runner)
    time.sleep(0.4)
    assert runner.calls == []


def test_off_without_a_command(make):
    fake, factory = make
    fake.error = "boom"
    runner = Runner(fake)
    r, _, _ = factory(runner, watchdog={})
    time.sleep(0.4)
    assert runner.calls == [] and r.status()["watchdog"] == {"enabled": False}


def test_failed_restart_is_recorded_and_backs_off(make):
    fake, factory = make
    fake.error = "boom"
    runner = Runner(fake, fixes=False, code=1)
    r, log, _ = factory(runner)
    assert until(lambda: len(runner.calls) >= 2)
    recs = watchdog_records(log)
    assert recs[0]["outcome"] == "error" and recs[0]["error"] == "exit code 1"
    assert recs[0]["output"] == "output"
    assert [x["attempt"] for x in recs[:2]] == [1, 2]


@pytest.mark.parametrize(
    "exc", [FileNotFoundError("no such file"), subprocess.TimeoutExpired(CMD, 60)]
)
def test_command_that_cant_run_doesnt_kill_the_worker(make, exc):
    fake, factory = make
    fake.error = "boom"
    r, log, _ = factory(Runner(fake, raises=exc))
    assert until(lambda: watchdog_records(log))
    assert watchdog_records(log)[0]["outcome"] == "error"
    fake.error = None  # the worker is still alive and reacts
    r.submit(Event(source="claude-code", event="done", session="s1"), "pass")
    assert until(lambda: "cheerful1" in fake.played)


def test_robot_held_by_an_app_isnt_restarted(make):
    fake, factory = make
    fake.error = "boom"
    fake.lock = {"state": "local_app", "holder_name": "some app"}
    runner = Runner(fake)
    r, log, _ = factory(runner)
    assert until(lambda: watchdog_records(log))
    assert runner.calls == [] and watchdog_records(log)[0]["outcome"] == "locked"


@pytest.mark.parametrize("how", ["timed-out", "by-hand"])
def test_recovery_puts_a_sleeping_robot_back_to_sleep(make, how):
    """The restarted daemon wakes the robot; presence must notice and sleep it again,
    also when the command timed out but the restart went through, or it was done by hand."""
    fake, factory = make
    runner = Runner(fake, fixes=False, raises=subprocess.TimeoutExpired(CMD, 60))
    # by hand: the watchdog is on but slow, and the owner restarts first
    slow = {"restart_command": CMD, "after": "1h", "max_interval": "2h"}
    extra = {} if how == "timed-out" else {"watchdog": slow}
    r, log, _ = factory(runner, presence={"mode": "asleep"}, **extra)
    assert until(lambda: r.asleep() and fake.motor_mode == "disabled")
    fake.error = "boom"
    assert until(lambda: "error_for" in r.status()["watchdog"])
    if how == "timed-out":
        assert until(lambda: runner.calls)
    restarted_daemon(fake)
    assert until(lambda: fake.motor_mode == "disabled" and r.asleep())
    sleeps = [x for x in log.tail(200) if x.get("kind") == "presence" and x["action"] == "sleep"]
    assert len(sleeps) == 2
    assert "failing" not in r.status()["presence"]
