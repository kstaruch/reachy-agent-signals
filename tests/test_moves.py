"""Reaction lists, move libraries, previews and the log: edit.py, the bridge, the CLI."""

import json

import pytest
from helpers import free_port, until  # noqa: F401

from reachy_signals import edit
from reachy_signals.cli import main
from reachy_signals.control import log_line
from reachy_signals.eventlog import EventLog
from reachy_signals.settings import SettingsError

# --- edit.set_reaction ---------------------------------------------------------


def test_set_reaction_keeps_comments(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[reactions]\nstarted = ["yeah_nod"]\ndone = ["cheerful1"]  # clearly positive\n',
        encoding="utf-8",
    )
    s = edit.update(edit.set_reaction("reactions", "done", ["proud1", "success1"]), cfg)
    assert s.reactions.done == ("proud1", "success1")
    text = cfg.read_text(encoding="utf-8")
    assert "# clearly positive" in text and 'started = ["yeah_nod"]' in text


def test_set_reaction_creates_quiet_and_escalation_tables(tmp_path):
    cfg = tmp_path / "config.toml"
    edit.update(edit.set_reaction("quiet", "blocked", []), cfg)
    s = edit.update(edit.set_reaction("escalation", "blocked", ["waiting"]), cfg)
    assert s.quiet.reactions.blocked == () and s.escalation.blocked == ("waiting",)
    assert s.quiet.reactions.done == ("cheerful1",)  # the rest keeps its defaults


@pytest.mark.parametrize(
    "args",
    [
        ("loud", "done", ["x"]),
        ("reactions", "finished", ["x"]),
        ("escalation", "done", ["x"]),
        ("reactions", "done", "cheerful1"),
        ("reactions", "done", [""]),
    ],
)
def test_set_reaction_rejects_bad_input(args):
    with pytest.raises(SettingsError):
        edit.set_reaction(*args)


# --- event log tail --------------------------------------------------------------


def test_tail_reads_only_the_end(tmp_path, monkeypatch):
    monkeypatch.setattr("reachy_signals.eventlog.TAIL_BLOCK", 50)  # many small reads
    log = EventLog(tmp_path / "events.jsonl")
    for i in range(300):
        log.append({"i": i, "pad": "x" * (i % 7)})
    assert [r["i"] for r in log.tail(5)] == [295, 296, 297, 298, 299]
    assert len(log.tail(1000)) == 300
    assert log.tail(0) == []
    with log.path.open("a", encoding="utf-8") as f:
        f.write('{"half": ')  # a line being written
    assert [r["i"] for r in log.tail(2)] == [298, 299]


def test_log_lines():
    assert "reaction  done -> cheerful1: played  2.1 s" in log_line(
        {
            "kind": "reaction",
            "reaction": "done",
            "move": "cheerful1",
            "outcome": "played",
            "seconds": 2.1,
            "received": "2026-12-05T10:00:00.000Z",
        }
    )
    line = log_line(
        {"kind": "watchdog", "action": "restart", "outcome": "error", "error": "exit code 1"}
    )
    assert "watchdog  restart: error  (exit code 1)" in line
    line = log_line({"source": "claude-code", "event": "done", "decision": "pass", "cwd": "/p"})
    assert line.endswith("claude-code  done -> pass  /p")


# --- bridge endpoints and CLI (fake daemon) -------------------------------------------


def test_moves_lists_the_libraries(live, capsys):
    assert main(["moves", "--json"]) == 0
    libs = json.loads(capsys.readouterr().out)
    assert "cheerful1" in libs["pollen-robotics/reachy-mini-emotions-library"]
    assert "yeah_nod" in libs["pollen-robotics/reachy-mini-dances-library"]
    assert main(["moves"]) == 0
    assert "simple_nod" in capsys.readouterr().out


def test_play_a_named_move(live, capsys):
    fake, bridge, _ = live
    assert main(["play", "attentive1"]) == 0
    assert "played: attentive1" in capsys.readouterr().out
    assert fake.played == ["attentive1"]
    rec = [r for r in bridge.event_log.tail(10) if r.get("kind") == "reaction"][-1]
    assert rec["reaction"] == "preview" and rec["move"] == "attentive1"


def test_play_unknown_move_is_refused(live, capsys):
    fake, _, _ = live
    assert main(["play", "moonwalk"]) == 1
    assert "not in the move libraries: moonwalk" in capsys.readouterr().out
    assert fake.played == []


def test_reaction_set_and_show(live, capsys):
    _, bridge, cfg = live
    assert main(["reaction", "done", "attentive1", "simple_nod"]) == 0
    assert "done: attentive1, simple_nod" in capsys.readouterr().out
    assert until(lambda: bridge.watcher.current().reactions.done == ("attentive1", "simple_nod"))
    assert "# my comment" in cfg.read_text(encoding="utf-8")
    assert main(["reaction", "blocked", "--quiet", "--none"]) == 0
    assert main(["reaction", "escalation", "curious1"]) == 0
    capsys.readouterr()
    assert until(lambda: bridge.watcher.current().escalation.blocked == ("curious1",))
    assert main(["reaction", "blocked", "--quiet"]) == 0
    assert "quiet blocked: (no reaction)" in capsys.readouterr().out


def test_reaction_refuses_unknown_moves(live, capsys):
    _, bridge, _ = live
    assert main(["reaction", "done", "moonwalk"]) == 1
    assert "moonwalk" in capsys.readouterr().out
    assert bridge.watcher.current().reactions.done == ("cheerful1",)


def test_reaction_bad_combinations(live, capsys):
    assert main(["reaction", "escalation", "--quiet"]) == 2
    assert main(["reaction", "done", "x", "--none"]) == 2


def test_settings_endpoint_changes_reactions(live):
    _, bridge, _ = live
    summary = bridge.change_settings(
        {"reactions": {"list": "quiet", "kind": "done", "moves": ["simple_nod"]}}
    )
    assert summary["reaction_lists"]["quiet"]["done"] == ["simple_nod"]
    assert summary["reaction_lists"]["escalation"] == {"blocked": ["toc-toc-toc"]}
    with pytest.raises(SettingsError):
        bridge.change_settings({"reactions": {"list": "quiet", "kind": "done"}})
    with pytest.raises(SettingsError, match="moonwalk"):
        bridge.change_settings(
            {"reactions": {"list": "reactions", "kind": "done", "moves": ["moonwalk"]}}
        )


def test_log_endpoint_and_command(live, capsys):
    fake, bridge, _ = live
    main(["play", "simple_nod"])
    capsys.readouterr()
    assert main(["log", "-n", "5"]) == 0
    assert "preview -> simple_nod: played" in capsys.readouterr().out
    assert main(["log", "--json", "-n", "1"]) == 0
    assert len(json.loads(capsys.readouterr().out)) == 1


def test_tui_without_textual_prints_a_hint(monkeypatch, capsys):
    monkeypatch.setitem(__import__("sys").modules, "textual", None)  # import fails
    assert main(["tui"]) == 1
    assert 'uv tool install --reinstall --editable ".[tui]"' in capsys.readouterr().out
