"""Who wrote a ruling: an empty seat is refused, never read as "no seat".

Usability review, 2026-12-03 (lane A):
- U1: an empty `--seat ""` silently replaced `JANUS_SEAT`, so an agent's
  ruling was recorded, exported and counted as the OS user's own.
"""

from __future__ import annotations

import os
import pwd
from contextlib import closing
from pathlib import Path

import pytest

from janus import cli, core
from janus.core import JanusError

ME = pwd.getpwuid(os.geteuid()).pw_name


def _gate(conn, *, actor="tester", question="Which hero layout?", **fields) -> str:
    return core.raise_gate(
        conn, question=question, kind="taste", decay="the docs launch slips",
        consumer="builder: implements the chosen layout", actor=actor, **fields,
    )


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.delenv("JANUS_SEAT", raising=False)
    return tmp_path / "janus.db"


def _janus(capsys, db: Path, *argv: str) -> tuple[int, str, str]:
    rc = cli.main(["--db", str(db), *argv])
    out = capsys.readouterr()
    return rc, out.out, out.err


def _state(db: Path, gid: str) -> str:
    with closing(core.connect(db)) as conn:
        return core.get_gate(conn, gid)["state"]


# ------------------------------------------------------------------ U1 -----
@pytest.mark.parametrize("flag", ["", " ", "\t"])
def test_an_empty_seat_flag_is_refused_and_never_overrides_janus_seat(
    ledger, capsys, monkeypatch, flag
):
    with closing(core.connect(ledger)) as conn:
        gid = _gate(conn, actor=f"{ME}+codex")
    monkeypatch.setenv("JANUS_SEAT", "codex")

    rc, out, err = _janus(capsys, ledger, "--seat", flag, "decide", gid,
                          "--approve", "--reason", "relaying ok from chat")

    assert rc == 2 and not out
    assert "--seat is empty" in err and "Traceback" not in err
    assert _state(ledger, gid) == "open"
    with pytest.raises(JanusError, match="--seat is empty"):
        core.seat_actor(flag)


@pytest.mark.parametrize("value", ["", "  "])
def test_an_empty_janus_seat_is_refused_not_read_as_no_seat(
    ledger, capsys, monkeypatch, value
):
    with closing(core.connect(ledger)) as conn:
        gid = _gate(conn)
    monkeypatch.setenv("JANUS_SEAT", value)

    rc, out, err = _janus(capsys, ledger, "decide", gid, "--approve", "--reason", "ok")

    assert rc == 2 and not out
    assert "JANUS_SEAT is set but empty" in err and "unset it" in err
    assert _state(ledger, gid) == "open"


def test_a_seat_from_either_source_still_attributes_and_the_flag_wins(monkeypatch):
    monkeypatch.delenv("JANUS_SEAT", raising=False)
    assert core.seat_actor() == ME
    monkeypatch.setenv("JANUS_SEAT", "codex")
    assert core.seat_actor() == f"{ME}+codex"
    assert core.seat_actor("claude-code") == f"{ME}+claude-code"
