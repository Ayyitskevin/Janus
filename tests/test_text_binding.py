"""An approval of a text-bound gate needs the text (independent re-review R2).

`--bind-kind text` keeps the SHA-256 of the text and never the text: Janus does
not store the artifact under decision (AGENTS.md). So no Janus surface could
show what such a gate would approve, and `decide --approve` approved it anyway.
In the re-review a gate asking to publish "Release ships Friday, no data
migration" was bound to text announcing a migration that drops a table, `show`
printed `text:inline` and a digest prefix, and `decide` recorded that a human
ruled. An approval now carries the text the approver was given, or its digest,
and Janus refuses anything that is not the bound text.
"""

from __future__ import annotations

import hashlib
import io
import json
import sys
from contextlib import closing
from pathlib import Path

import pytest

from janus import cli, core

QUESTION = "Publish the release note: Release ships Friday, no data migration?"
BOUND = ("Release 1.2 ships Friday. It includes a data migration that drops the "
         "legacy table.")
SHOWN = "Release ships Friday, no data migration."


def _run(db: Path, capsys, *argv: str) -> tuple[int, str, str]:
    rc = cli.main(["--db", str(db), *argv])
    out = capsys.readouterr()
    return rc, out.out, out.err


@pytest.fixture()
def ledger(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("JANUS_SEAT", raising=False)
    db = tmp_path / "janus.db"
    rc, out, err = _run(db, capsys, "raise", QUESTION, "--kind", "authority",
                        "--decay", "the note misses the release",
                        "--consumer", "release bot: publishes the bound text on approve",
                        "--bind-kind", "text", "--bind", BOUND)
    assert rc == 0, err
    with closing(core.connect(db)) as conn:
        [gate] = core.list_gates(conn, state="open")
    return db, gate["id"]


def _gate(db: Path, gid: str) -> dict:
    with closing(core.connect(db)) as conn:
        return core.get_gate(conn, gid)


def test_the_reviewed_scenario_cannot_approve_unseen_text(ledger, capsys):
    db, gid = ledger
    rc, out, err = _run(db, capsys, "decide", gid, "--approve", "--reason", "looks right")

    assert rc == 2, out
    assert "Janus keeps only its SHA-256, not the text" in err
    assert "--expect-text" in err and "The gate remains open." in err
    assert _gate(db, gid)["state"] == "open"


def test_the_text_the_raiser_showed_is_refused(ledger, capsys):
    """The human is handed the reassuring sentence; it is not what was bound."""
    db, gid = ledger
    rc, _, err = _run(db, capsys, "decide", gid, "--approve", "--reason", "ok",
                      "--expect-text", SHOWN)

    assert rc == 2
    assert "the text you gave is not the text gate" in err
    assert _gate(db, gid)["state"] == "open"


def test_the_bound_text_approves_and_is_printed_with_the_ruling(ledger, capsys):
    db, gid = ledger
    rc, out, err = _run(db, capsys, "decide", gid, "--approve", "--reason", "read it all",
                        "--expect-text", BOUND)

    assert rc == 0, err
    assert f"    | {BOUND}" in out
    gate = _gate(db, gid)
    assert gate["state"] == "approved"
    assert gate["ruling"]["bound_sha256"] == hashlib.sha256(BOUND.encode()).hexdigest()


def test_the_digest_of_the_bound_text_approves(ledger, capsys):
    db, gid = ledger
    digest = hashlib.sha256(BOUND.encode()).hexdigest()
    rc, _, err = _run(db, capsys, "decide", gid, "--approve", "--reason", "ok",
                      "--expect-sha256", digest)
    assert rc == 0, err
    assert _gate(db, gid)["state"] == "approved"


def test_a_text_file_approves_and_a_trailing_line_break_is_named(ledger, capsys, tmp_path):
    db, gid = ledger
    note = tmp_path / "note.txt"
    note.write_text(BOUND + "\n")
    rc, _, err = _run(db, capsys, "decide", gid, "--approve", "--reason", "ok",
                      "--expect-text-file", str(note))
    assert rc == 2
    assert "It would match without the line break at its end" in err

    note.write_text(BOUND)
    rc, out, err = _run(db, capsys, "decide", gid, "--approve", "--reason", "ok",
                        "--expect-text-file", str(note))
    assert rc == 0, err
    assert f"    | {BOUND}" in out


def test_the_text_can_come_from_stdin(ledger, capsys, monkeypatch):
    db, gid = ledger
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(BOUND.encode())))
    rc, _, err = _run(db, capsys, "decide", gid, "--approve", "--reason", "ok",
                      "--expect-text-file", "-")
    assert rc == 0, err
    assert _gate(db, gid)["state"] == "approved"


def test_an_unreadable_text_file_is_a_sentence(ledger, capsys, tmp_path):
    db, gid = ledger
    rc, _, err = _run(db, capsys, "decide", gid, "--approve", "--reason", "ok",
                      "--expect-text-file", str(tmp_path / "missing.txt"))
    assert rc == 2
    assert "cannot read --expect-text-file" in err and "Traceback" not in err


def test_a_refusal_needs_no_text(ledger, capsys):
    """Refusing what you cannot see is a judgement, and it tells the consumer
    to do nothing."""
    db, gid = ledger
    rc, _, err = _run(db, capsys, "decide", gid, "--refuse", "--reason", "show me the text")
    assert rc == 0, err
    assert _gate(db, gid)["state"] == "refused"


def test_expect_text_is_for_text_bindings_only(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("JANUS_SEAT", raising=False)
    db = tmp_path / "janus.db"
    artifact = tmp_path / "a.txt"
    artifact.write_text("v1")
    rc, out, err = _run(db, capsys, "raise", "Ship it?", "--kind", "authority",
                        "--decay", "x", "--consumer", "ops", "--quiet",
                        "--bind-kind", "file", "--bind", str(artifact))
    gid = out.strip()
    rc, _, err = _run(db, capsys, "decide", gid, "--approve", "--reason", "ok",
                      "--expect-text", "v1")
    assert rc == 2
    assert "--expect-text is for a gate bound to inline text" in err
    assert "--expect-sha256" in err


def test_show_says_how_to_approve_a_text_gate(ledger, capsys):
    db, gid = ledger
    rc, out, _ = _run(db, capsys, "show", gid)
    assert rc == 0
    assert "Janus keeps its SHA-256, not the text" in out
    assert "to approve, give the exact text you reviewed" in out

    rc, out, _ = _run(db, capsys, "show", gid, "--json")
    assert json.loads(out)["binding_status"] == "cannot_verify"


def test_raise_tells_the_raiser_to_hand_over_the_text(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("JANUS_SEAT", raising=False)
    db = tmp_path / "janus.db"
    rc, out, err = _run(db, capsys, "raise", "Ship it?", "--kind", "authority",
                        "--decay", "x", "--consumer", "ops", "--quiet",
                        "--bind-kind", "text", "--bind", "the exact words")
    assert rc == 0
    assert "text binding — Janus keeps only the text's SHA-256" in err


def test_the_core_refuses_a_text_approval_without_a_digest(tmp_path):
    """Every caller, not only the CLI, must say which text the approver had."""
    with closing(core.connect(tmp_path / "janus.db")) as conn:
        gid = core.raise_gate(conn, question="Ship it?", kind="authority", decay="x",
                              consumer="ops", actor="tester",
                              binding=core.resolve_binding("text", BOUND))
        with pytest.raises(core.JanusError, match="an approval must carry the digest"):
            core.close_gate(conn, gid, state="approved", reason="ok", actor="tester")
        assert core.get_gate(conn, gid)["state"] == "open"

        wrong = hashlib.sha256(SHOWN.encode()).hexdigest()
        with pytest.raises(core.JanusError, match="changed after it was checked"):
            core.close_gate(conn, gid, state="approved", reason="ok", actor="tester",
                            checked_sha256=wrong)
        assert core.get_gate(conn, gid)["state"] == "open"

        right = hashlib.sha256(BOUND.encode()).hexdigest()
        gate = core.close_gate(conn, gid, state="approved", reason="ok", actor="tester",
                               checked_sha256=right)
        assert gate["ruling"]["bound_sha256"] == right
