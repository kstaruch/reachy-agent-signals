"""``reachy-signals`` command line.

``emit`` is dispatched before anything else is imported or parsed: it runs on every
agent hook and must start fast and always exit 0 (see emit.py).
"""

from __future__ import annotations

import sys


def _version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("reachy-agent-signals")
    except PackageNotFoundError:
        return "unknown"


def build_parser():
    import argparse

    from .bridge import TRY_KINDS
    from .events import EVENT_NAMES
    from .settings import MODES, PRESENCE_MODES

    parser = argparse.ArgumentParser(
        prog="reachy-signals",
        description="Make a Reachy Mini react to coding-agent sessions.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {_version()}")
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    serve = sub.add_parser("serve", help="run the bridge (Ctrl+C to stop)")
    serve.add_argument("-v", "--verbose", action="store_true", help="debug logging")

    emit = sub.add_parser(
        "emit", help="send an event to the bridge (used by hooks; reads hook JSON from stdin)"
    )
    emit.add_argument("event", choices=EVENT_NAMES)

    sub.add_parser("on", help="master switch on: the robot reacts")
    sub.add_parser("off", help="master switch off: events are logged, the robot stays still")
    quiet = sub.add_parser("quiet", help="show quiet mode, or turn it on or off")
    quiet.add_argument("state", nargs="?", choices=("on", "off"))
    source = sub.add_parser("source", help="set how a source's events are used")
    source.add_argument("name", help="e.g. claude-code, herdr")
    source.add_argument("mode", choices=MODES, help="drive | shadow (log only) | off")
    status = sub.add_parser(
        "status", help="settings, robot state, blocked sessions (via the bridge)"
    )
    status.add_argument("--json", action="store_true", help="machine-readable output")
    try_ = sub.add_parser("try", help="play the configured reaction now (via the bridge)")
    try_.add_argument("event", choices=TRY_KINDS)

    presence = sub.add_parser(
        "presence", help="show presence, or set it: robot awake only while your phone is near"
    )
    presence.add_argument("mode", nargs="?", choices=PRESENCE_MODES)
    watch = sub.add_parser(
        "presence-watch",
        help="run the Bluetooth presence detector (Linux, on the bridge host)",
    )
    watch.add_argument(
        "--calibrate",
        action="store_true",
        help="print live signal strength; tell the bridge nothing",
    )
    watch.add_argument("-v", "--verbose", action="store_true", help="debug logging")

    from .control import REACTION_KINDS

    reaction = sub.add_parser(
        "reaction", help="show or set the moves a signal plays (several = random pick)"
    )
    reaction.add_argument(
        "kind", choices=REACTION_KINDS, help="escalation = still-blocked reminder"
    )
    reaction.add_argument("moves", nargs="*", help="move names (reachy-signals moves lists them)")
    reaction.add_argument("--quiet", action="store_true", help="the list used in quiet mode")
    reaction.add_argument("--none", action="store_true", help="no reaction for this signal")
    moves = sub.add_parser("moves", help="list the moves in the robot's libraries (via the bridge)")
    moves.add_argument("--json", action="store_true", help="machine-readable output")
    play = sub.add_parser("play", help="play one move now to see it (via the bridge)")
    play.add_argument("move")
    log = sub.add_parser("log", help="recent events and reactions (via the bridge)")
    log.add_argument("-n", type=int, default=20, help="how many records (default 20)")
    log.add_argument("--json", action="store_true", help="machine-readable output")
    sub.add_parser("tui", help="full-screen control panel (needs the `tui` extra)")

    sub.add_parser("paths", help="show the settings file and event log locations")
    return parser


def _logging(verbose: bool) -> None:
    import logging

    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )


def _serve(verbose: bool) -> int:
    from .bridge import serve
    from .eventlog import log_dir
    from .settings import config_path

    _logging(verbose)
    return serve(config_path(), log_dir() / "events.jsonl")


def _presence_watch(calibrate: bool, verbose: bool) -> int:
    from .presence_watch import run
    from .settings import config_path

    _logging(verbose)
    return run(config_path(), calibrate=calibrate)


def _paths() -> int:
    from .eventlog import log_dir
    from .settings import config_path

    cfg = config_path()
    print(f"settings:  {cfg}{'' if cfg.exists() else '  (not created yet: defaults in use)'}")
    print(f"event log: {log_dir() / 'events.jsonl'}")
    return 0


def _tui() -> int:
    try:
        import textual  # noqa: F401
    except ImportError:
        print(
            "The TUI needs Textual: reinstall with the `tui` extra. From the checkout:\n"
            '  uv tool install --reinstall --editable ".[tui]"'
        )
        return 1
    from .tui import run

    return run()


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "emit":
        from .emit import main as emit_main

        return emit_main(argv[1:])

    args = build_parser().parse_args(argv)
    if args.command == "serve":
        return _serve(args.verbose)
    if args.command == "paths":
        return _paths()
    if args.command == "presence-watch":
        return _presence_watch(args.calibrate, args.verbose)
    if args.command == "tui":
        return _tui()
    if args.command in ("reaction", "moves", "play", "log"):
        from . import control

        if args.command == "reaction":
            if args.quiet and args.kind == "escalation":
                print(
                    "error: escalation has no quiet list (an empty quiet `blocked` list mutes it)"
                )
                return 2
            if args.none and args.moves:
                print("error: give move names or --none, not both")
                return 2
            return control.reaction(args.kind, args.moves, args.quiet, args.none)
        if args.command == "moves":
            return control.moves(args.json)
        if args.command == "play":
            return control.play(args.move)
        return control.log(args.n, args.json)
    if args.command in ("on", "off", "quiet", "source", "status", "try", "presence"):
        from . import control

        if args.command in ("on", "off"):
            return control.set_enabled(args.command == "on")
        if args.command == "quiet":
            return control.quiet(None if args.state is None else args.state == "on")
        if args.command == "source":
            return control.source(args.name, args.mode)
        if args.command == "status":
            return control.status(args.json)
        if args.command == "presence":
            return control.presence(args.mode)
        return control.try_reaction(args.event)
    build_parser().print_help()
    return 0
