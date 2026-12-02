"""A human ruling is the OS user's own; a ruling a seat relayed is never a label.

Independent review H2 (docs/evals/2026-12-02-independent-review.md):
- `core.seat_actor` took identity from `$USER`, so `USER=ceo janus decide`
  recorded `ruled_by=ceo`.
- A ruling recorded under `--seat codex` printed "This records that a human
  ruled" and was counted by `shadow-report` and `stats` as a human label,
  although ADR 0006 says only attributed human rulings are labels.

Identity now comes from the effective uid's account. A ruling recorded as
`<user>+<seat>` was relayed by that seat: Janus cannot tell whether a human
made it, so it says so and never counts it as a label.
"""

from __future__ import annotations

import json
import os
import pwd
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from janus import cli, core, decision_engine  # noqa: E402

ME = pwd.getpwuid(os.geteuid()).pw_name


def _gate(conn, question="Merge this exact candidate?") -> str:
    return core.raise_gate(
        conn, question=question, kind="authority", decay="the branch diverges",
        consumer="ci: merges on approve, holds on refuse", actor="tester",
    )


def _janus(db: Path, *argv: str, **env: str) -> subprocess.CompletedProcess:
    base = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "PYTHONPATH": str(ROOT / "src"), "HOME": str(db.parent)}
    return subprocess.run(
        [sys.executable, "-m", "janus.cli", "--db", str(db), *argv],
        capture_output=True, text=True, stdin=subprocess.DEVNULL, env={**base, **env},
    )


# -------------------------------------------------------------- identity ----
def test_the_environment_cannot_name_the_ruler(tmp_path):
    db = tmp_path / "ledger.db"
    conn = core.connect(db)
    gid = _gate(conn)
    conn.close()

    result = _janus(db, "decide", gid, "--approve", "--reason", "ship it",
                    USER="ceo", LOGNAME="ceo")

    assert result.returncode == 0, result.stderr
    conn = core.connect(db)
    assert core.get_gate(conn, gid)["ruling"]["ruled_by"] == ME
    assert "ceo" not in result.stdout


def test_seat_actor_ignores_user_and_logname(monkeypatch):
    monkeypatch.setenv("USER", "ceo")
    monkeypatch.setenv("LOGNAME", "ceo")
    monkeypatch.delenv("JANUS_SEAT", raising=False)
    assert core.seat_actor() == ME
    assert core.seat_actor("codex") == f"{ME}+codex"


def test_an_account_without_a_name_is_named_by_its_uid(monkeypatch):
    def nameless(uid):
        raise KeyError(uid)

    monkeypatch.setattr(core.pwd, "getpwuid", nameless)
    assert core.os_identity() == f"uid{os.geteuid()}"


@pytest.mark.parametrize("actor,seat", [
    ("kevin", None), ("kevin+codex", "codex"), ("kevin+claude.code", "claude.code"),
    # Seats Janus would never write still mean "not a human label".
    ("kevin+NOT A SEAT", "NOT A SEAT"), ("kevin+codex\n", "codex\n"),
    ("kevin+Codex", "Codex"), ("kevin+", "(unnamed)"),
    (None, None), ("", None),
])
def test_relaying_seat(actor, seat):
    assert core.relaying_seat(actor) == seat


@pytest.mark.parametrize("actor", ["kevin+codex\n", "kevin+Codex", "kevin+", "a+b+c"])
def test_any_seat_marker_keeps_a_ruling_out_of_human_labels(actor):
    assert not core.is_human_label({"state": "approved", "ruled_by": actor})


# --------------------------------------------------------------- display ----
def test_a_seat_ruling_says_it_was_relayed(tmp_path, capsys):
    db = tmp_path / "ledger.db"
    conn = core.connect(db)
    gid = _gate(conn)
    conn.close()

    assert cli.main(["--db", str(db), "--seat", "codex", "decide", gid,
                     "--approve", "--reason", "Kevin said ship it"]) == 0
    out = capsys.readouterr().out
    assert "relayed by seat codex" in out
    assert "a human ruled" not in out
    assert "relayed rulings are not labels" in out

    assert cli.main(["--db", str(db), "show", gid]) == 0
    shown = capsys.readouterr().out
    assert f"RULED     approved by {ME}+codex" in shown
    assert "relayed by seat codex" in shown


def test_a_ruling_with_no_seat_is_still_a_human_ruling(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("JANUS_SEAT", raising=False)
    db = tmp_path / "ledger.db"
    conn = core.connect(db)
    gid = _gate(conn)
    conn.close()

    assert cli.main(["--db", str(db), "decide", gid, "--refuse", "--reason", "not yet"]) == 0
    out = capsys.readouterr().out
    assert "This records that a human ruled" in out
    assert "relayed" not in out


def test_a_non_ruling_closure_by_a_seat_still_says_nobody_ruled(tmp_path, capsys):
    db = tmp_path / "ledger.db"
    conn = core.connect(db)
    gid = _gate(conn)
    conn.close()

    assert cli.main(["--db", str(db), "--seat", "codex", "withdraw", gid,
                     "--reason", "asked the wrong question"]) == 0
    out = capsys.readouterr().out
    assert "NOBODY RULED" in out and "relayed" not in out


# ---------------------------------------------------------------- labels ----
def _predict(conn, gid: str, verdict: str) -> None:
    core.record_decision_context(
        conn, gid, project="janus", action_class="merge", environment="test",
        facts={name: False for name in ("security_sensitive", "money", "legal",
                                        "live_data", "public_effect", "infrastructure")}
        | {"reversible": True, "rollback_verified": True, "tests_passed": True,
           "non_author_reviewed": True},
        evidence_refs=["ci:run-1"], actor="tester",
    )
    output = json.dumps({"verdict": verdict, "reason_codes": ["fixture.case"],
                         "summary": "fixture"})
    decision_engine.record_shadow_prediction(
        conn, gid,
        engine=decision_engine.DecisionEngine(decision_engine.InMemoryAdapter(output)),
        actor="tester",
    )


def test_a_relayed_ruling_is_never_a_shadow_label(tmp_path):
    conn = core.connect(tmp_path / "ledger.db")
    human = _gate(conn, "Merge candidate A?")
    relayed = _gate(conn, "Merge candidate B?")
    _predict(conn, human, "approve")
    _predict(conn, relayed, "approve")
    core.close_gate(conn, human, state="approved", reason="ok", actor="kevin")
    core.close_gate(conn, relayed, state="refused", reason="relayed", actor="kevin+codex")

    report = decision_engine.chronological_evaluation(conn)

    assert report["human_rulings"] == 1
    assert report["relayed_rulings_excluded"] == 1
    assert report["human_refusals"] == 0
    assert report["labeled_predictions"] == 1
    assert report["unsafe_false_approvals"]["count"] == 0
    assert report["not_evaluated_predictions"] == 1


def test_shadow_report_prints_what_it_excluded(tmp_path, capsys):
    db = tmp_path / "ledger.db"
    conn = core.connect(db)
    core.close_gate(conn, _gate(conn), state="approved", reason="ok", actor="kevin+codex")
    conn.close()

    assert cli.main(["--db", str(db), "shadow-report"]) == 0
    assert "relayed by a seat, excluded 1" in capsys.readouterr().out


def test_stats_never_count_a_relayed_ruling_as_a_human_label(tmp_path, capsys):
    db = tmp_path / "ledger.db"
    conn = core.connect(db)
    core.close_gate(conn, _gate(conn, "Merge A?"), state="approved", reason="ok",
                    actor="kevin")
    core.close_gate(conn, _gate(conn, "Merge B?"), state="refused", reason="no",
                    actor="kevin+codex")
    conn.close()

    assert cli.main(["--db", str(db), "stats", "--json"]) == 0
    learning = json.loads(capsys.readouterr().out)["decision_learning"]
    assert learning["eligible_human_rulings"] == 1
    assert learning["relayed_rulings_excluded"] == 1
    assert (learning["approvals"], learning["refusals"]) == (1, 0)
