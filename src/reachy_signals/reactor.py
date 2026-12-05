"""The one thread that moves the robot (spec → Bridge behaviour, steps 2-7).

Events come in from HTTP handler threads via :meth:`Reactor.submit`; a single
worker takes jobs from the Scheduler and plays them, one gesture at a time.
Every outcome goes to the event log.
"""

from __future__ import annotations

import logging
import random
import subprocess
import threading
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

from . import policy
from .daemon import DaemonClient, DaemonError, DaemonUnavailable, MoveNotFound
from .eventlog import EventLog
from .events import Event, now_iso
from .presence import RETRY, SLEEP, Presence
from .scheduler import Job, Scheduler
from .settings import Settings, quiet_active
from .watchdog import COMMAND_TIMEOUT, RECOVERED, RESTART, Watchdog

log = logging.getLogger(__name__)

POLL = 0.1  # seconds between checks while a gesture plays
MOVE_TIMEOUT = 30.0  # longest library move is ~15 s

# Outcomes written to the event log.
PLAYED = "played"
INTERRUPTED = "interrupted"
NO_REACTION = "no-reaction"  # empty reaction list
LOCKED = "locked"  # an app or remote session holds the robot
DAEMON_DOWN = "daemon-unavailable"
UNKNOWN_MOVE = "unknown-move"
ERROR = "error"
ASLEEP = policy.ASLEEP  # presence has the robot asleep: not played, maybe `missed` later
DONE = "done"  # a presence sleep/wake, or a watchdog restart, that happened

# Runs the watchdog's restart command: (argv, timeout) -> (exit code, output).
Runner = Callable[[list[str], float], tuple[int, str]]


def run_command(argv: list[str], timeout: float) -> tuple[int, str]:
    """No shell (D4: the same on macOS, Windows and Linux). Raises OSError or
    subprocess.TimeoutExpired."""
    p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    return p.returncode, (p.stdout + p.stderr).strip()[-500:]


class Reactor:
    def __init__(
        self,
        settings: Callable[[], Settings],
        event_log: EventLog,
        clock: Callable[[], float] = time.monotonic,
        rng: random.Random | None = None,
        client_factory: Callable[[str], DaemonClient] = DaemonClient,
        runner: Runner = run_command,
    ) -> None:
        self._settings = settings
        self._log = event_log
        self._clock = clock
        self._rng = rng or random.Random()
        self._client_factory = client_factory
        self._clients: dict[str, DaemonClient] = {}
        self._sched = Scheduler()
        self._presence = Presence()
        self._watchdog = Watchdog()
        self._runner = runner
        self._cond = threading.Condition()
        self._stopping = False
        self._thread: threading.Thread | None = None
        self.current: dict[str, Any] | None = None  # what's playing, for /health
        self.woke_robot = False

    # --- input --------------------------------------------------------------

    def try_reaction(self, kind: str, timeout: float = 45.0) -> dict[str, Any]:
        """Play the configured reaction for ``kind`` now and wait for the outcome.

        ``kind`` is an event name or ``escalation``. Ignores the master switch and
        source modes (it's an explicit request) but uses quiet reactions when quiet
        mode is on, and leaves a robot held by another app alone.
        """
        return self._manual(kind, None, timeout)

    def play_move(self, move: str, timeout: float = 45.0) -> dict[str, Any]:
        """Play one library move now (a preview) and wait for the outcome. Same rules
        as :meth:`try_reaction`: serialised with everything else, app lock respected,
        a sleeping robot is woken for it and put back to sleep."""
        return self._manual("preview", move, timeout)

    def _manual(self, kind: str, move: str | None, timeout: float) -> dict[str, Any]:
        done = threading.Event()
        box: dict[str, Any] = {}

        def on_done(record: dict[str, Any]) -> None:
            box.update(record)
            done.set()

        escalation, missed = kind == "escalation", kind == "missed"
        # A preview plays at `done` priority: it doesn't interrupt a blocked alert.
        name = "blocked" if escalation else "done" if missed or move else kind
        event = Event(source="cli", event=name, session="try", detail="preview" if move else "try")
        with self._cond:
            self._sched.submit_manual(event, self._clock(), escalation, on_done, missed, move)
            self._cond.notify_all()
        if not done.wait(timeout):
            return {"outcome": "timeout", "reaction": kind}
        return box

    def submit(self, event: Event, decision: str) -> None:
        with self._cond:
            if decision == ASLEEP:
                self._presence.note(event.event, self._settings())
            dropped = self._sched.submit(event, decision, self._clock())
            self._cond.notify_all()
        for job, reason in dropped:
            self._record(job, reason)

    def on_presence(self, event: Event) -> bool:
        """A ``near``/``away`` event from presence-watch. True if it changed anything."""
        with self._cond:
            changed = self._presence.observe(event.event, self._clock())
            self._cond.notify_all()
        return changed

    def asleep(self) -> bool:
        """True while presence has the robot asleep: reactions are not played."""
        with self._cond:
            return self._presence.asleep(self._settings())

    # --- lifecycle ----------------------------------------------------------

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="reactor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        with self._cond:
            self._stopping = True
            self._cond.notify_all()
        if self._thread:
            self._thread.join(timeout=5)

    def status(self) -> dict[str, Any]:
        with self._cond:
            now = self._clock()
            return {
                "playing": self.current,
                "pending": [j.kind for j in self._sched.pending],
                "blocked_sessions": self._sched.blocked_sessions(now),
                "presence": self._presence.summary(self._settings(), now),
                "watchdog": self._watchdog.summary(self._settings(), now),
            }

    # --- worker -------------------------------------------------------------

    def _run(self) -> None:
        while True:
            with self._cond:
                if self._stopping:
                    return
                settings = self._settings()
                now = self._clock()
                # The watchdog goes first: while the daemon is in error nothing else works.
                check = self._watchdog.due(settings, now)
                action = None if check else self._presence.due(settings, now)
                job, dropped = (None, []) if check or action else self._sched.pop(settings, now)
                if not check and action is None and job is None:
                    wakes = [
                        w
                        for w in (
                            self._sched.next_wakeup(settings),
                            self._presence.next_wakeup(settings),
                            self._watchdog.next_wakeup(settings),
                        )
                        if w is not None
                    ]
                    wake = min(wakes, default=None)
                    timeout = 1.0 if wake is None else max(0.0, min(1.0, wake - now))
                    if not dropped:
                        self._cond.wait(timeout)
            for d, reason in dropped:
                self._record(d, reason)
            if check:
                try:
                    self._watchdog_check(settings)
                except Exception:  # never let the worker die
                    log.exception("watchdog check failed")
            if action is not None:
                try:
                    self._presence_action(action, settings)
                except Exception as e:  # never let the worker die
                    log.exception("presence %s failed", action)
                    self._presence_failed(action, ERROR, error=str(e))
            if job is not None:
                try:
                    self._execute(job, settings)
                except Exception as e:  # never let the worker die
                    log.exception("reaction failed")
                    self._record(job, ERROR, error=str(e))

    def _execute(self, job: Job, settings: Settings) -> None:
        # Settings may have changed while the job waited: check drop/pass again.
        if job.manual:
            decision = policy.PASS
        elif job.missed:
            decision = policy.PASS if settings.enabled else policy.DISABLED
        else:
            decision = policy.drop_or_pass(settings, job.event)
        if decision != policy.PASS:
            self._record(job, decision)
            return
        with self._cond:
            asleep = self._presence.asleep(settings)
            if asleep and not job.manual:
                # Went to sleep while this waited. `try` still plays, then sleeps again.
                if not job.missed:
                    self._presence.note(job.event.event, settings)
                self._record(job, ASLEEP)
                return

        names = self._reaction_names(job, settings)
        if not names:
            self._record(job, NO_REACTION)
            return
        move = self._rng.choice(names)
        client = self._client(settings.bridge.daemon_url)
        try:
            lock = client.lock_status()
            if not lock.free:
                self._record(job, LOCKED, move=move, holder=lock.holder or lock.state)
                return
            woke = client.ensure_ready()
            self.woke_robot |= woke
            if not client.wait_idle(MOVE_TIMEOUT):
                self._record(job, ERROR, move=move, error="robot still busy")
                return
            started = self._clock()
            uuid = client.play(move)
        except DaemonUnavailable as e:
            self._record(job, DAEMON_DOWN, move=move, error=str(e))
            return
        except MoveNotFound as e:
            self._record(job, UNKNOWN_MOVE, move=move, error=str(e))
            return
        except DaemonError as e:
            self._record(job, ERROR, move=move, error=str(e))
            return

        with self._cond:
            self.current = {"move": move, "kind": job.kind, "session": job.event.session}
        try:
            outcome = self._wait(client, uuid, job, settings)
        finally:
            with self._cond:
                self.current = None
        extra: dict[str, Any] = {"woke": woke, "seconds": round(self._clock() - started, 2)}
        if asleep:
            try:
                client.wait_idle(MOVE_TIMEOUT)
                client.sleep()
                extra["slept_again"] = True
            except DaemonError as e:
                extra["slept_again"] = False
                extra["error"] = str(e)
        self._record(job, outcome, move=move, **extra)

    def _presence_action(self, action: str, settings: Settings) -> None:
        """Put the robot to sleep or wake it up (presence). Runs on the worker thread."""
        client = self._client(settings.bridge.daemon_url)
        try:
            lock = client.lock_status()
            if not lock.free:
                self._presence_failed(action, LOCKED, holder=lock.holder or lock.state)
                return
            if action == SLEEP:
                if not client.wait_idle(MOVE_TIMEOUT):
                    raise DaemonError("robot still busy")
                client.sleep()
            else:
                client.ensure_ready()
        except DaemonUnavailable as e:
            self._presence_failed(action, DAEMON_DOWN, error=str(e))
            return
        except DaemonError as e:
            self._presence_failed(action, ERROR, error=str(e))
            return

        dropped: list[tuple[Job, str]] = []
        with self._cond:
            failing = self._presence.failing
            missed = self._presence.done(action)
            if action == SLEEP:
                dropped = self._sched.drop_all(ASLEEP)
                for job, _ in dropped:
                    self._presence.note("blocked" if job.escalation else job.event.event, settings)
                if self._sched.silence_blocked():
                    self._presence.note("blocked", settings)
            elif missed:
                event = Event(source="presence", event="near", session="presence")
                self._sched.submit_missed(event, self._clock())
            self._cond.notify_all()
        for job, reason in dropped:
            self._record(job, reason)
        extra: dict[str, Any] = {"missed": missed} if action != SLEEP else {}
        if failing:
            extra["after_failures"] = failing["attempts"]
        self._record_presence(action, DONE, **extra)

    def _watchdog_check(self, settings: Settings) -> None:
        """Check the daemon; restart it if it has been in error long enough (D12).

        Runs on the worker thread, so no gesture or sleep/wake overlaps a restart.
        """
        client = self._client(settings.bridge.daemon_url)
        try:
            st = client.status()
            state = st.get("state")
            error = str(st.get("error") or (st.get("backend_status") or {}).get("error") or "")
        except DaemonError:
            state, error = None, ""  # unreachable: not the watchdog's case
        with self._cond:
            outcome = self._watchdog.observe(state, error, settings, self._clock())
            if outcome == RECOVERED:
                # The restarted daemon has woken the robot: presence starts afresh
                # and puts it back to sleep if it should be.
                self._presence.daemon_restarted()
                self._cond.notify_all()
        if outcome == RECOVERED:
            log.info("watchdog: daemon running again")
        if outcome != RESTART:
            return
        argv = list(settings.watchdog.restart_command)
        extra: dict[str, Any] = {"daemon_error": error}
        try:
            # A restart moves the robot. Leave it alone while an app holds it.
            lock = client.lock_status()
            if not lock.free:
                self._watchdog_done(settings, LOCKED, holder=lock.holder or lock.state, **extra)
                return
        except DaemonError:
            pass  # an errored daemon may not answer this; the error is the reason to restart
        log.warning("watchdog: daemon in error (%s), running %s", error, argv)
        try:
            code, output = self._runner(argv, COMMAND_TIMEOUT)
        except subprocess.TimeoutExpired:
            self._watchdog_done(
                settings, ERROR, error=f"timed out after {COMMAND_TIMEOUT:.0f}s", **extra
            )
            return
        except OSError as e:
            self._watchdog_done(settings, ERROR, error=f"can't run {argv[0]!r}: {e}", **extra)
            return
        if code != 0:
            self._watchdog_done(settings, ERROR, error=f"exit code {code}", output=output, **extra)
            return
        self._watchdog_done(settings, DONE, **extra)

    def _watchdog_done(self, settings: Settings, outcome: str, **extra: Any) -> None:
        with self._cond:
            self._watchdog.restarted(settings, self._clock(), outcome, **extra)
            attempt = self._watchdog.attempts
        self._log.append(
            {
                "received": now_iso(),
                "kind": "watchdog",
                "action": "restart",
                "outcome": outcome,
                "attempt": attempt,
                **extra,
            }
        )
        log.log(
            logging.INFO if outcome == DONE else logging.WARNING,
            "watchdog restart -> %s %s",
            outcome,
            " ".join(f"{k}={v}" for k, v in extra.items()),
        )

    def _presence_failed(self, action: str, outcome: str, **extra: Any) -> None:
        """Retry later; log and record only the first failure of a run (status shows the rest)."""
        error = str(extra.get("error") or extra.get("holder") or "")
        with self._cond:
            new = self._presence.failed(self._clock(), action, outcome, error)
        if new:
            self._record_presence(action, outcome, **extra, retrying_every=f"{RETRY:.0f}s")

    def _wait(self, client: DaemonClient, uuid: str, job: Job, settings: Settings) -> str:
        """Wait for the move to finish; stop it if a higher-priority job arrives."""
        deadline = self._clock() + MOVE_TIMEOUT
        while self._clock() < deadline:
            with self._cond:
                if self._stopping:
                    client.stop(uuid)
                    return INTERRUPTED
                if self._sched.preempts(job.priority, self._settings(), self._clock()):
                    preempt = True
                else:
                    preempt = False
                    self._cond.wait(POLL)
            if preempt:
                client.stop(uuid)
                return INTERRUPTED
            try:
                if uuid not in client.running():
                    return PLAYED
            except DaemonError:
                return DAEMON_DOWN
        return ERROR

    # --- helpers ------------------------------------------------------------

    def _reaction_names(self, job: Job, settings: Settings) -> tuple[str, ...]:
        if job.move:
            return (job.move,)
        quiet = quiet_active(settings, datetime.now())
        if job.missed:
            return (settings.quiet.reactions if quiet else settings.reactions).missed
        if job.escalation:
            # In quiet mode, an empty quiet `blocked` list silences the reminder too.
            if quiet and not settings.quiet.reactions.blocked:
                return ()
            return settings.escalation.blocked
        reactions = settings.quiet.reactions if quiet else settings.reactions
        return reactions.for_event(job.event.event)

    def _client(self, url: str) -> DaemonClient:
        if url not in self._clients:
            self._clients[url] = self._client_factory(url)
        return self._clients[url]

    def _record_presence(self, action: str, outcome: str, **extra: Any) -> None:
        self._log.append(
            {
                "received": now_iso(),
                "kind": "presence",
                "action": action,
                "outcome": outcome,
                **extra,
            }
        )
        level = logging.INFO if outcome == DONE else logging.WARNING
        log.log(
            level,
            "presence %s -> %s %s",
            action,
            outcome,
            " ".join(f"{k}={v}" for k, v in extra.items()),
        )

    def _record(self, job: Job, outcome: str, **extra: Any) -> None:
        ev = job.event
        record = {
            "received": now_iso(),
            "kind": "reaction",
            "reaction": job.kind,
            "source": ev.source,
            "session": ev.session,
            "cwd": ev.cwd,
            "outcome": outcome,
            **extra,
        }
        self._log.append(record)
        if job.on_done is not None:
            job.on_done(record)
        level = logging.INFO if outcome in (PLAYED, INTERRUPTED, NO_REACTION) else logging.WARNING
        log.log(
            level,
            "%s %s session=%s -> %s %s",
            ev.source,
            job.kind,
            ev.session[:8],
            outcome,
            " ".join(f"{k}={v}" for k, v in extra.items()),
        )
