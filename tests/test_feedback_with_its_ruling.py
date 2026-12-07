"""Decision feedback is written with its human ruling, never after (migration 0011).

Independent re-review L1: a raw insert made after the ruling, citing an older
context snapshot, was accepted and `doctor` passed; and feedback was recorded
for a ruling relayed by a seat, which never counts as a human label. THREAT_MODEL
promised neither could happen.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from janus import core
from janus.canonical import canonical_json

CONTEXT = dict(project="janus", action_class="merge", environment="local",
               facts={"tests_passed": True}, evidence_refs=["ci:run-1"])


def _gate_with_contexts(conn, actor: str = "kevin") -> str:
    gid = core.raise_gate(conn, question="Ship release 1.2?", kind="authority",
                          decay="the release slips", consumer="ci", actor=actor)
    core.record_decision_context(conn, gid, actor=actor, **CONTEXT)
    core.record_decision_context(conn, gid, actor=actor,
                                 **{**CONTEXT, "facts": {"tests_passed": False}})
    return gid


def _feedback(context: dict, outcome: str = "approved") -> str:
    return canonical_json({
        "schema": core.DECISION_FEEDBACK_SCHEMA,
        "context_event_id": context["event_id"],
        "context_sha256": context["context_sha256"],
        "outcome": outcome, "reason_codes": ["tests_pass"], "counterfactual": None,
    }).decode()


def _insert_feedback(db: Path, gid: str, context: dict, actor: str = "kevin") -> None:
    with closing(sqlite3.connect(db)) as raw:
        raw.execute("INSERT INTO audit_events (at, actor, verb, gate_id, detail)"
                    " VALUES (?, ?, 'decision_feedback', ?, ?)",
                    (core.now(), actor, gid, _feedback(context)))
        raw.commit()


def test_feedback_written_with_its_ruling_is_kept(tmp_path):
    with closing(core.connect(tmp_path / "janus.db")) as conn:
        gid = _gate_with_contexts(conn)
        gate = core.close_gate(conn, gid, state="approved", reason="tests pass",
                               actor="kevin", reason_codes=["tests_pass"])
    assert gate["decision_feedback"]["reason_codes"] == ["tests_pass"]
    latest = gate["decision_contexts"][-1]
    assert gate["decision_feedback"]["context_event_id"] == latest["event_id"]


@pytest.mark.parametrize("which", ["latest", "older"])
def test_feedback_cannot_be_backfilled_after_the_ruling(tmp_path, which):
    db = tmp_path / "janus.db"
    with closing(core.connect(db)) as conn:
        gid = _gate_with_contexts(conn)
        core.close_gate(conn, gid, state="approved", reason="tests pass", actor="kevin")
        contexts = core.get_gate(conn, gid)["decision_contexts"]
    context = contexts[-1] if which == "latest" else contexts[0]

    with pytest.raises(sqlite3.DatabaseError, match="^janus: decision feedback"):
        _insert_feedback(db, gid, context)

    with closing(core.connect(db)) as conn:
        assert core.get_gate(conn, gid)["decision_feedback"] is None


def test_feedback_must_cite_the_latest_context(tmp_path):
    """Even on the ruling's own connection, an older snapshot is refused."""
    db = tmp_path / "janus.db"
    with closing(core.connect(db)) as conn:
        gid = _gate_with_contexts(conn)
        older = core.get_gate(conn, gid)["decision_contexts"][0]
        conn.execute("INSERT INTO rulings (gate_id, state, ruled_at, ruled_by, reason)"
                     " VALUES (?, 'approved', ?, 'kevin', 'ok')", (gid, core.now()))
        core.audit(conn, "kevin", "approved", gid, "ok")
        with pytest.raises(sqlite3.DatabaseError, match="cites the latest context snapshot"):
            core.audit(conn, "kevin", "decision_feedback", gid, _feedback(older))
        conn.rollback()


def test_a_relayed_ruling_takes_no_feedback(tmp_path):
    db = tmp_path / "janus.db"
    with closing(core.connect(db)) as conn:
        gid = _gate_with_contexts(conn, actor="kevin+codex")
        with pytest.raises(core.JanusError, match="relayed by seat codex"):
            core.close_gate(conn, gid, state="approved", reason="ok", actor="kevin+codex",
                            reason_codes=["tests_pass"])
        assert core.get_gate(conn, gid)["state"] == "open"

        # The ledger refuses it from any writer, not only through close_gate.
        latest = core.get_gate(conn, gid)["decision_contexts"][-1]
        conn.execute("INSERT INTO rulings (gate_id, state, ruled_at, ruled_by, reason)"
                     " VALUES (?, 'approved', ?, 'kevin+codex', 'ok')", (gid, core.now()))
        core.audit(conn, "kevin+codex", "approved", gid, "ok")
        with pytest.raises(sqlite3.DatabaseError, match="a ruling relayed by a seat"):
            core.audit(conn, "kevin+codex", "decision_feedback", gid, _feedback(latest))
        conn.rollback()


def test_a_relayed_ruling_without_feedback_is_recorded(tmp_path):
    with closing(core.connect(tmp_path / "janus.db")) as conn:
        gid = _gate_with_contexts(conn, actor="kevin+codex")
        gate = core.close_gate(conn, gid, state="approved", reason="ok",
                               actor="kevin+codex")
    assert gate["state"] == "approved" and gate["decision_feedback"] is None
