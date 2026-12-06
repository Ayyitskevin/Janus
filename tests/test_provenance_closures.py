"""Who closed a gate, whether anyone ruled, and what a ruling chose.

Usability review, 2026-12-03 (lane A):
- U1: an empty `--seat ""` silently replaced `JANUS_SEAT`, so an agent's
  ruling was recorded, exported and counted as the OS user's own.
- U2: a refusal could name an option; `show` printed it as `chose:` and the
  verifier's receipt reported it as the selected option.
- U3: the default (v1) verification receipt never said who ruled, or that a
  seat relayed it; `stats` called a relayed ruling "a human actually ruled".
- U6: withdrawn, expired and superseded gates were printed under RULED with
  bytes and authority lines, refusals called them "ruled", and the closing
  notes assumed the raiser withdrew and that time ran out.
- U10: an empty reason or a missing option reached the operator as raw
  constraint text, with a "janus: janus refused this ruling: janus:" stutter.
"""

from __future__ import annotations

import json
import os
import pwd
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from janus import cli, core
from janus import export as stable_export
from janus.core import JanusError

ME = pwd.getpwuid(os.geteuid()).pw_name
OPTIONS = [
    {"id": "split", "label": "Split hero", "recommended": True},
    {"id": "stacked", "label": "Stacked hero"},
]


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


def _receipt(db: Path, gid: str) -> dict:
    return stable_export.verify_export_receipt(stable_export.export_gates(db, gid))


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


# ------------------------------------------------------------------ U2 -----
def test_the_cli_refuses_an_option_on_a_refusal(ledger, capsys):
    with closing(core.connect(ledger)) as conn:
        gid = _gate(conn, options=OPTIONS)

    rc, out, err = _janus(capsys, ledger, "decide", gid, "--refuse",
                          "--reason", "neither; rethink", "--option", "split")

    assert rc == 2 and not out
    assert "--option goes with --approve only" in err
    assert _state(ledger, gid) == "open"


@pytest.mark.parametrize("state", ["refused", "withdrawn", "expired", "superseded"])
def test_core_refuses_an_option_on_anything_but_an_approval(ledger, state):
    with closing(core.connect(ledger)) as conn:
        gid = _gate(conn, options=OPTIONS)
        with pytest.raises(JanusError, match="names no option"):
            core.close_gate(conn, gid, state=state, reason="because", actor="tester",
                            option_id="split")
        assert core.get_gate(conn, gid)["state"] == "open"
        # An approval still names one.
        core.close_gate(conn, gid, state="approved", reason="split it", actor="tester",
                        option_id="split")
        assert core.get_gate(conn, gid)["ruling"]["option_id"] == "split"


@pytest.mark.parametrize("state", ["refused", "withdrawn", "expired", "superseded"])
def test_the_migration_refuses_an_option_on_anything_but_an_approval_for_every_writer(
    ledger, state
):
    with closing(core.connect(ledger)) as conn:
        gid = _gate(conn, options=OPTIONS)
        with pytest.raises(sqlite3.IntegrityError, match="only an approval names an option"):
            conn.execute(
                "INSERT INTO rulings (gate_id, state, ruled_at, ruled_by, reason, option_id)"
                " VALUES (?, ?, ?, 'writer', 'raw insert', 'split')", (gid, state, core.now()))
        conn.rollback()
        conn.execute(
            "INSERT INTO rulings (gate_id, state, ruled_at, ruled_by, reason, option_id)"
            " VALUES (?, 'approved', ?, 'writer', 'raw insert', 'split')", (gid, core.now()))
        conn.commit()
        assert core.trigger_findings(conn) == []


def _as_janus_wrote_it(conn, gid: str, state: str, actor: str, reason: str,
                       option_id: str | None = None) -> None:
    """A terminal row and its closing audit event, as every Janus writer stored them."""
    conn.execute(
        "INSERT INTO rulings (gate_id, state, ruled_at, ruled_by, reason, option_id)"
        " VALUES (?, ?, ?, ?, ?, ?)", (gid, state, core.now(), actor, reason, option_id))
    core.audit(conn, actor, state, gid, reason[:120])


def _legacy_refusal_with_option(db: Path) -> str:
    """A refused ruling naming an option, as a writer from before 0009 stored it."""
    with closing(core.connect(db)) as conn:
        gid = _gate(conn, options=OPTIONS)
        conn.execute("DROP TRIGGER IF EXISTS ruling_option_only_on_approval")
        _as_janus_wrote_it(conn, gid, "refused", ME, "neither; rethink", option_id="split")
        conn.commit()
    return gid


def test_show_never_prints_a_refusals_option_as_a_choice(ledger, capsys):
    gid = _legacy_refusal_with_option(ledger)

    rc, out, _ = _janus(capsys, ledger, "show", gid)

    assert rc == 0
    assert "RULED     refused" in out
    assert "chose:" not in out
    assert "names option split, but a refusal chooses nothing" in out


def test_a_legacy_refusal_with_an_option_verifies_but_selects_nothing(ledger):
    gid = _legacy_refusal_with_option(ledger)

    receipt = _receipt(ledger, gid)
    assert receipt["decision"]["state"] == "refused"
    assert receipt["decision"]["selected_option"] is None
    # The record itself is unchanged: the option is still there for whoever reads it.
    document = stable_export.verify_export(stable_export.export_gates(ledger, gid))
    assert document["records"][0]["record"]["terminal_event"]["option_id"] == "split"


def test_upgrading_a_ledger_keeps_a_legacy_refusal_readable(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("JANUS_SEAT", raising=False)
    before = tmp_path / "migrations-0008"
    before.mkdir()
    for path in sorted(core.MIGRATIONS_DIR.glob("*.sql")):
        if path.name < "0009":
            shutil.copy(path, before / path.name)
    db = tmp_path / "janus.db"
    real = core.MIGRATIONS_DIR
    monkeypatch.setattr(core, "MIGRATIONS_DIR", before)
    with closing(core.connect(db)) as conn:
        gid = _gate(conn, options=OPTIONS)
        _as_janus_wrote_it(conn, gid, "refused", ME, "neither", option_id="split")
        conn.commit()
    monkeypatch.setattr(core, "MIGRATIONS_DIR", real)

    with closing(core.connect(db)) as conn:
        versions = [r[0] for r in conn.execute("SELECT version FROM schema_migrations")]
        assert "0009_only_approvals_name_an_option" in versions
        assert core.get_gate(conn, gid)["ruling"]["option_id"] == "split"
        assert core.trigger_findings(conn) == []

    stable_export.verify_export(stable_export.export_gates(db))  # complete ledger
    assert _receipt(db, gid)["decision"]["selected_option"] is None
    rc, out, _ = _janus(capsys, db, "show", gid)
    assert rc == 0 and "chose:" not in out


# ------------------------------------------------------------------ U3 -----
def test_the_v1_receipt_names_the_actor_and_whether_a_seat_relayed_it(ledger, capsys):
    artifact = ledger.parent / "build.txt"
    artifact.write_text("build 42\n")
    binding = core.resolve_binding("file", str(artifact))
    with closing(core.connect(ledger)) as conn:
        relayed = _gate(conn, question="Deploy build 42?", binding=binding)
        human = _gate(conn, question="Deploy build 43?")
        closure = _gate(conn, question="Deploy build 44?")
        still_open = _gate(conn, question="Deploy build 45?")
    assert _janus(capsys, ledger, "--seat", "claude-code", "decide", relayed,
                  "--approve", "--reason", "user said ok in chat")[0] == 0
    assert _janus(capsys, ledger, "decide", human, "--approve", "--reason", "ok")[0] == 0
    assert _janus(capsys, ledger, "--seat", "codex", "supersede", closure,
                  "--reason", "build 45 replaced it")[0] == 0

    def decision(gid):
        d = _receipt(ledger, gid)["decision"]
        return d["actor"], d["relayed"]

    assert decision(relayed) == (f"{ME}+claude-code", True)
    assert decision(human) == (ME, False)
    assert decision(closure) == (f"{ME}+codex", True)
    assert decision(still_open) == (None, None)

    path = ledger.parent / "decision.json"
    path.write_bytes(stable_export.export_gates(ledger, relayed))
    rc, out, err = _janus(capsys, ledger, "verify-export", str(path))
    assert rc == 0 and not err
    assert f"Actor: '{ME}+claude-code'\n" in out
    assert "Relayed: yes, by seat 'claude-code' (Janus cannot tell whether a human" in out
    rc, out, _ = _janus(capsys, ledger, "verify-export", str(path), "--json")
    assert json.loads(out)["decision"]["relayed"] is True


def test_the_receipt_actor_is_quoted_inert(ledger, capsys):
    with closing(core.connect(ledger)) as conn:
        gid = _gate(conn)
        _as_janus_wrote_it(conn, gid, "approved", "kevin+codex\x1b[2J", "foreign writer")
        conn.commit()
    path = ledger.parent / "decision.json"
    path.write_bytes(stable_export.export_gates(ledger, gid))
    rc, out, _ = _janus(capsys, ledger, "verify-export", str(path))
    assert rc == 0 and "\x1b" not in out
    assert "Actor: 'kevin+codex\\x1b[2J'" in out and "Relayed: yes" in out


def test_stats_says_a_human_ruled_only_about_human_labels(ledger, capsys):
    with closing(core.connect(ledger)) as conn:
        relayed = _gate(conn, question="Ship build 7?")
        core.close_gate(conn, relayed, state="approved", reason="relayed", actor=f"{ME}+codex")

    rc, out, _ = _janus(capsys, ledger, "stats")
    assert rc == 0
    assert "a human actually ruled" not in out
    assert "relayed by a seat; not counted as a human ruling" in out

    with closing(core.connect(ledger)) as conn:
        human = _gate(conn, question="Ship build 8?")
        core.close_gate(conn, human, state="approved", reason="mine", actor=ME)
    rc, out, _ = _janus(capsys, ledger, "stats")
    assert "← a human actually ruled 1 · relayed by a seat 1" in out


# ------------------------------------------------------------------ U6 -----
def test_show_prints_a_non_ruling_close_as_closed_not_ruled(ledger, capsys):
    draft = ledger.parent / "draft.md"
    draft.write_text("draft\n")
    with closing(core.connect(ledger)) as conn:
        gid = _gate(conn, question="Publish draft.md?",
                    binding=core.resolve_binding("file", str(draft)))
    assert _janus(capsys, ledger, "--seat", "claude-code", "supersede", gid,
                  "--reason", "note rewritten")[0] == 0

    rc, out, _ = _janus(capsys, ledger, "show", gid)

    assert rc == 0
    assert f"CLOSED    superseded by {ME}+claude-code" in out and "(no ruling)" in out
    assert "\n  RULED" not in out
    assert "ruled on bytes" not in out
    assert "Reading this ruling is not authority" not in out
    assert "Nobody ruled" in out


def test_an_already_closed_refusal_does_not_call_a_closure_a_ruling(ledger, capsys):
    with closing(core.connect(ledger)) as conn:
        gid = _gate(conn)
        core.close_gate(conn, gid, state="superseded", reason="moved on", actor="tester")

    rc, _, err = _janus(capsys, ledger, "--seat", "claude-code", "withdraw", gid,
                        "--reason", "x")

    assert rc == 2
    assert "already superseded (closed" in err and "nobody ruled" in err
    assert "(ruled" not in err


def test_a_withdrawal_names_who_withdrew_without_assuming_the_raiser(ledger, capsys):
    with closing(core.connect(ledger)) as conn:
        theirs = _gate(conn, actor=f"{ME}+claude-code", question="Merge the branch?")
        mine = _gate(conn, actor=f"{ME}+codex", question="Rename the module?")

    rc, out, _ = _janus(capsys, ledger, "--seat", "codex", "withdraw", theirs,
                        "--reason", "asked the wrong question")
    assert rc == 0
    assert "the raiser took the question back" not in out
    assert f"Withdrawn by {ME}+codex, not by its raiser {ME}+claude-code." in out
    assert "NOBODY RULED" in out and "relayed" not in out

    rc, out, _ = _janus(capsys, ledger, "--seat", "codex", "withdraw", mine,
                        "--reason", "no longer needed")
    assert rc == 0 and "Withdrawn by its raiser." in out


def test_expire_says_time_ran_out_only_once_the_horizon_has_passed(ledger, capsys):
    with closing(core.connect(ledger)) as conn:
        early = _gate(conn, question="Book the venue?", horizon="2999-01-01")
        unset = _gate(conn, question="Book the caterer?")
        late = _gate(conn, question="Book the band?", horizon="2001-01-01")

    rc, out, _ = _janus(capsys, ledger, "expire", early, "--reason", "closing the queue")
    assert rc == 0 and "time ran out" not in out.lower()
    assert "Closed before its horizon 2999-01-01 passed" in out

    rc, out, _ = _janus(capsys, ledger, "expire", unset, "--reason", "closing the queue")
    assert rc == 0 and "time ran out" not in out.lower()
    assert "no horizon" in out

    rc, out, _ = _janus(capsys, ledger, "expire", late, "--reason", "nobody answered")
    assert rc == 0 and "Time ran out: its horizon 2001-01-01 had passed." in out

    rc, out, _ = _janus(capsys, ledger, "show", early)
    assert "CLOSED    expired" in out and "Closed before its horizon" in out


def test_show_json_types_whether_the_terminal_event_is_a_ruling(ledger, capsys):
    with closing(core.connect(ledger)) as conn:
        closed = _gate(conn, question="Publish the note?")
        ruled = _gate(conn, question="Publish the post?")
        core.close_gate(conn, closed, state="withdrawn", reason="moot", actor="tester")
        core.close_gate(conn, ruled, state="refused", reason="not yet", actor="tester")

    for gid, is_ruling in ((closed, False), (ruled, True)):
        rc, out, _ = _janus(capsys, ledger, "show", gid, "--json")
        ruling = json.loads(out)["ruling"]
        assert rc == 0 and ruling["is_ruling"] is is_ruling
        # Existing keys stay for compatibility.
        assert {"state", "ruled_at", "ruled_by", "reason", "option_id",
                "bound_sha256"} <= set(ruling)


def test_show_points_a_cited_gate_at_the_gates_that_cite_it(ledger, capsys):
    with closing(core.connect(ledger)) as conn:
        old = _gate(conn, question="Ship v1 of the layout?")
        core.close_gate(conn, old, state="superseded", reason="v2 replaced it",
                        actor="tester")
        new = _gate(conn, question="Ship v2 of the layout?", cites=old)

    rc, out, _ = _janus(capsys, ledger, "show", old)
    assert rc == 0 and f"cited by  {new} (open)" in out
    rc, out, _ = _janus(capsys, ledger, "show", new)
    assert f"cites     {old}" in out and "cited by" not in out


# ----------------------------------------------------------------- U10 -----
@pytest.mark.parametrize(("verb", "flags", "sentence"), [
    ("decide", ("--approve",), "an approval needs a reason"),
    ("decide", ("--refuse",), "a refusal needs a reason"),
    ("withdraw", (), "a withdrawal needs a reason"),
    ("expire", (), "an expiry needs a reason"),
    ("supersede", (), "a supersession needs a reason"),
])
@pytest.mark.parametrize("reason", ["", "   "])
def test_an_empty_reason_is_refused_with_a_sentence_for_its_verb(
    ledger, capsys, verb, flags, sentence, reason
):
    with closing(core.connect(ledger)) as conn:
        gid = _gate(conn)

    rc, out, err = _janus(capsys, ledger, verb, gid, *flags, "--reason", reason)

    assert rc == 2 and not out
    assert sentence in err and "remains open" in err
    assert "CHECK constraint" not in err
    if verb != "decide":
        assert "ruling" not in err
    assert _state(ledger, gid) == "open"


def test_a_missing_option_lists_the_options_without_a_stutter(ledger, capsys):
    with closing(core.connect(ledger)) as conn:
        gid = _gate(conn, options=OPTIONS)

    rc, out, err = _janus(capsys, ledger, "decide", gid, "--approve", "--reason", "ok")

    assert rc == 2 and not out
    assert "janus: janus" not in err and err.count("janus:") == 1
    assert "--approve needs --option" in err
    assert "'split' (recommended), 'stacked'" in err

    rc, out, err = _janus(capsys, ledger, "decide", gid, "--approve", "--reason", "ok",
                          "--option", "ghost")
    assert rc == 2 and "does not offer option 'ghost'" in err and "'stacked'" in err


def test_core_names_the_offered_options_too(ledger):
    with closing(core.connect(ledger)) as conn:
        gid = _gate(conn, options=OPTIONS)
        with pytest.raises(JanusError, match=r"one of them: 'split' \(recommended\), 'stacked'"):
            core.close_gate(conn, gid, state="approved", reason="ok", actor="tester")


def test_a_trigger_refusal_reads_as_one_sentence(ledger, monkeypatch):
    """When a trigger, not Python, refuses the write, its text is not stuttered."""
    monkeypatch.setattr(core, "refuse_closure", lambda *args, **kwargs: None, raising=False)
    with closing(core.connect(ledger)) as conn:
        gid = _gate(conn, options=OPTIONS)
        with pytest.raises(JanusError) as refused:
            core.close_gate(conn, gid, state="approved", reason="ok", actor="tester")
        assert core.get_gate(conn, gid)["state"] == "open"
    message = str(refused.value)
    assert message.startswith("the ledger refused this ruling, and nothing was recorded: ")
    assert "janus:" not in message
