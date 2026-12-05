"""Daemon watchdog: restart a daemon stuck in ``state: error`` (D12).

The daemon doesn't recover from a lost motor connection (e.g. the robot's USB
re-enumerating): it stays up, answers HTTP and reports ``state: error`` until it is
restarted. Its process doesn't exit, so a service manager's restart-on-failure
never fires. The watchdog runs the configured command (``watchdog.restart_command``)
once the error has lasted ``watchdog.after``, then backs off.

Pure and clock-driven like presence.py (callers pass ``now``, monotonic seconds).
The reactor thread asks :meth:`Watchdog.due` when to check, does the daemon call and
runs the command. An unreachable daemon is left alone: that's a stopped process,
which the service manager restarts by itself, or a deliberate stop.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .settings import Settings

CHECK_EVERY = 30.0  # seconds between daemon status checks
COMMAND_TIMEOUT = 60.0  # the restart command must finish within this

# What :meth:`Watchdog.observe` asks for.
RESTART = "restart"  # in error long enough: run the command
RECOVERED = "recovered"  # was in error, now running: a restart happened (ours or not)


@dataclass
class Watchdog:
    next_check: float = 0.0
    error_since: float | None = None  # first check that saw state error, this run
    error: str = ""  # the daemon's own error message
    attempts: int = 0  # restarts during the current error run
    next_restart: float = 0.0  # backoff: no restart before this
    last: dict[str, Any] | None = None  # the last restart, for status

    @staticmethod
    def enabled(settings: Settings) -> bool:
        return bool(settings.watchdog.restart_command)

    def due(self, settings: Settings, now: float) -> bool:
        """True when the daemon's state should be checked now."""
        return self.enabled(settings) and now >= self.next_check

    def next_wakeup(self, settings: Settings) -> float | None:
        return self.next_check if self.enabled(settings) else None

    def observe(self, state: str | None, error: str, settings: Settings, now: float) -> str | None:
        """The daemon's ``state`` (None = unreachable): ``RESTART``, ``RECOVERED`` or None.

        ``RECOVERED`` is the end of an error run. The daemon doesn't leave ``error``
        without a restart, so this is when the restarted daemon is up (and has woken
        the robot), whether the restart was ours, finished after our command timed
        out, or was done by hand.
        """
        self.next_check = now + CHECK_EVERY
        if state == "running":
            recovered = self.error_since is not None
            self.error_since, self.error, self.attempts, self.next_restart = None, "", 0, 0.0
            return RECOVERED if recovered else None
        if state != "error":
            # Unreachable or starting (e.g. right after a restart): keep the current
            # run and its backoff, decide at the next check.
            return None
        if self.error_since is None:
            self.error_since = now
        self.error = error
        due = now - self.error_since >= settings.watchdog.after and now >= self.next_restart
        return RESTART if due else None

    def restarted(self, settings: Settings, now: float, outcome: str, **extra: Any) -> None:
        """Record a restart attempt and back off: ``after`` doubled per attempt, capped."""
        self.attempts += 1
        w = settings.watchdog
        self.next_restart = now + min(w.after * 2**self.attempts, w.max_interval)
        self.next_check = now + CHECK_EVERY
        self.last = {"at": now, "outcome": outcome, "attempt": self.attempts, **extra}

    def summary(self, settings: Settings, now: float) -> dict[str, Any]:
        out: dict[str, Any] = {"enabled": self.enabled(settings)}
        if self.error_since is not None:
            out["error_for"] = round(now - self.error_since, 1)
            out["error"] = self.error
            out["attempts"] = self.attempts
            if out["enabled"]:
                start = max(self.error_since + settings.watchdog.after, self.next_restart)
                out["restart_in"] = round(max(0.0, start - now), 1)
        if self.last:
            last = dict(self.last)
            last["ago"] = round(now - last.pop("at"), 1)
            out["last"] = last
        return out
