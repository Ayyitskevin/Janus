"""A REPLACE cannot reach a row through its hidden rowid (migration 0010).

0007 refuses an insert that conflicts on a table's declared key. gates,
gate_options, rulings and schema_migrations are rowid tables whose declared
key is not the rowid, so `INSERT OR REPLACE` naming an existing rowid and a new
key deleted the row under that rowid. Two statements turned an approved ruling
into `refused ... FORGED`, and `doctor` and `verify-export` passed
(independent re-review R1). These tests write through a raw SQLite connection
without recursive_triggers, the foreign writer the guards exist for, and
through Janus's own connection.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from janus import core
from janus import export as stable_export

ROOT = Path(__file__).resolve().parents[1]


def _ledger(tmp_path: Path) -> tuple[Path, str]:
    """A ledger holding a row in every append-only table, the gate approved."""
    db = tmp_path / "ledger.db"
    with closing(core.connect(db)) as conn:
        gid = core.raise_gate(
            conn, question="Ship release 1.2?", kind="authority",
            decay="the release slips", consumer="ci: ships on approve, holds on refuse",
            actor="tester", decay_check="true",
            options=[{"id": "ship", "label": "Ship", "recommended": True},
                     {"id": "hold", "label": "Hold"}],
        )
        core.revise_check(conn, gid, "decay", "false", "tester", "measures the release")
        core.observe(conn, gid, "decay", "tester")
        core.close_gate(conn, gid, state="approved", reason="tests pass",
                        actor="tester", option_id="ship")
    return db, gid


def _raw(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    return conn


def _rows(db: Path, table: str) -> list[tuple]:
    with closing(_raw(db)) as conn:
        return [tuple(r) for r in conn.execute(f"SELECT rowid, * FROM {table} ORDER BY rowid")]


# Each case keeps the row's rowid and changes its declared key, so 0007's key
# check sees a new row and only the rowid conflict is left to refuse it.
CASES = [
    ("rulings", "gate_id = ?", {"gate_id": "decoy", "state": "refused", "reason": "FORGED"}),
    ("gates", "id = ?", {"id": "decoy", "question": "Delete the production database?"}),
    ("gate_options", "gate_id = ? AND option_id = 'hold'", {"gate_id": "decoy"}),
    ("schema_migrations", "version = '0008_migration_history_append_only'",
     {"version": "0099_decoy", "checksum": "forged"}),
]


def _replace_by_rowid(conn, table: str, where: str, params, changes, *, alias="rowid"):
    row = conn.execute(f"SELECT rowid AS r, * FROM {table} WHERE {where}", params).fetchone()
    values = {key: row[key] for key in row.keys() if key != "r"}
    values.update(changes)
    columns = ", ".join([alias, *values])
    marks = ", ".join("?" for _ in range(len(values) + 1))
    conn.execute(f"INSERT OR REPLACE INTO {table} ({columns}) VALUES ({marks})",
                 [row["r"], *values.values()])


@pytest.mark.parametrize("table,where,changes", CASES, ids=[c[0] for c in CASES])
@pytest.mark.parametrize("alias", ["rowid", "_rowid_", "oid"])
def test_a_replace_by_rowid_cannot_rewrite_a_ledger_row(tmp_path, table, where, changes,
                                                        alias):
    db, gid = _ledger(tmp_path)
    params = (gid,) if "?" in where else ()
    before = _rows(db, table)

    for opener in (_raw, core.connect):
        with closing(opener(db)) as conn:
            with pytest.raises(sqlite3.DatabaseError, match="^janus: "):
                _replace_by_rowid(conn, table, where, params, changes, alias=alias)
            conn.rollback()

    assert _rows(db, table) == before


def test_the_reviewed_attack_leaves_the_approval_standing(tmp_path):
    """The re-review's two statements: replace the ruling's rowid with a decoy,
    then insert a forged refusal for the gate."""
    db, gid = _ledger(tmp_path)
    with closing(_raw(db)) as conn:
        assert conn.execute("PRAGMA recursive_triggers").fetchone()[0] == 0
        rowid = conn.execute("SELECT rowid FROM rulings WHERE gate_id = ?", (gid,)).fetchone()[0]
        with pytest.raises(sqlite3.DatabaseError, match="ruling is terminal and append-only"):
            conn.execute(
                "INSERT OR REPLACE INTO rulings (rowid, gate_id, state, ruled_at, ruled_by,"
                " reason) VALUES (?, 'decoy', 'withdrawn', '2026-01-01T00:00:00Z', 'x', 'x')",
                (rowid,))
        with pytest.raises(sqlite3.DatabaseError, match="ruling is terminal and append-only"):
            conn.execute(
                "INSERT INTO rulings (gate_id, state, ruled_at, ruled_by, reason)"
                " VALUES (?, 'refused', '2026-01-01T00:00:00Z', 'x', 'FORGED')", (gid,))
        conn.rollback()

    with closing(core.connect(db)) as conn:
        gate = core.get_gate(conn, gid)
        assert (gate["state"], gate["ruling"]["reason"]) == ("approved", "tests pass")
        assert core.closing_findings(conn) == []


def _copy(conn, table: str, where: str, params=(), *, drop=("id",), **changes) -> dict:
    """An existing row as a new one: its own id dropped, `changes` applied."""
    row = conn.execute(f"SELECT * FROM {table} WHERE {where}", params).fetchone()
    values = {key: row[key] for key in row.keys() if key not in drop}
    values.update(changes)
    return values


def _planted(conn, table: str, gid: str, open_gid: str) -> dict:
    """A row every other guard accepts, so only the rowid guard can refuse it."""
    if table == "gates":
        return _copy(conn, "gates", "id = ?", (gid,), drop=(), id="planted")
    if table == "gate_options":
        # Options for a gate with no `raise` event yet, as raise_gate writes them.
        gate = _copy(conn, "gates", "id = ?", (gid,), drop=(), id="planted")
        conn.execute(f"INSERT INTO gates ({', '.join(gate)}) VALUES "
                     f"({', '.join('?' for _ in gate)})", list(gate.values()))
        return _copy(conn, "gate_options", "gate_id = ? AND option_id = 'ship'", (gid,),
                     drop=(), gate_id="planted")
    if table == "rulings":
        return {"gate_id": open_gid, "state": "withdrawn", "ruled_at": core.now(),
                "ruled_by": "tester", "reason": "taken back"}
    if table == "schema_migrations":
        return _copy(conn, table, "version = '0001_initial'", drop=(),
                     version="0098_planted")
    return _copy(conn, table, "gate_id = ? ORDER BY id LIMIT 1", (gid,))


@pytest.mark.parametrize("table", ["gates", "gate_options", "rulings", "schema_migrations",
                                   "audit_events", "observations", "check_revisions"])
@pytest.mark.parametrize("rowid", [0, -1])
def test_no_row_is_stored_below_rowid_one(tmp_path, table, rowid):
    """SQLite presents -1 for an insert that names no rowid; a row planted
    there would make every later insert into its table read as a REPLACE, and
    the append-only guards would keep it forever."""
    db, gid = _ledger(tmp_path)
    with closing(core.connect(db)) as conn:
        open_gid = core.raise_gate(conn, question="Ship 1.3?", kind="authority",
                                   decay="it slips", consumer="ci", actor="tester")
    before = _rows(db, table)
    with closing(_raw(db)) as conn:
        values = _planted(conn, table, gid, open_gid)
        columns = ", ".join(["rowid", *values])
        marks = ", ".join("?" for _ in range(len(values) + 1))
        statement = f"INSERT INTO {table} ({columns}) VALUES ({marks})"
        # The same row at an ordinary rowid is accepted, so the guard is what refuses.
        conn.execute("SAVEPOINT ordinary")
        conn.execute(statement, [10_000, *values.values()])
        conn.execute("ROLLBACK TO ordinary")
        with pytest.raises(sqlite3.DatabaseError, match="never stored below rowid 1"):
            conn.execute(statement, [rowid, *values.values()])
        conn.rollback()
    assert _rows(db, table) == before


def test_ordinary_writes_still_land(tmp_path):
    db, gid = _ledger(tmp_path)
    with closing(core.connect(db)) as conn:
        other = core.raise_gate(
            conn, question="Ship release 1.3?", kind="authority", decay="it slips",
            consumer="ci: ships on approve", actor="tester")
        core.close_gate(conn, other, state="refused", reason="not yet", actor="tester")
        assert core.get_gate(conn, other)["state"] == "refused"
        assert core.closing_findings(conn) == []
        assert core.trigger_findings(conn) == []


# ----------------------------------------- a rewrite made before 0010 ------
def _doctor(db: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "janus.cli", "--db", str(db), "doctor"],
        capture_output=True, text=True, stdin=subprocess.DEVNULL,
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(ROOT / "src"),
             "HOME": str(db.parent), "USER": "tester"},
    )


def _forged_before_0010(tmp_path: Path, monkeypatch) -> tuple[Path, str]:
    """A ledger forged with the re-review's attack under 0009, then upgraded."""
    before = tmp_path / "migrations-0009"
    before.mkdir()
    for path in sorted(core.MIGRATIONS_DIR.glob("*.sql")):
        if path.name < "0010":
            shutil.copy(path, before / path.name)
    real = core.MIGRATIONS_DIR
    monkeypatch.setattr(core, "MIGRATIONS_DIR", before)
    db, gid = _ledger(tmp_path)
    with closing(_raw(db)) as conn:
        rowid = conn.execute("SELECT rowid FROM rulings WHERE gate_id = ?", (gid,)).fetchone()[0]
        conn.execute(
            "INSERT OR REPLACE INTO rulings (rowid, gate_id, state, ruled_at, ruled_by,"
            " reason) VALUES (?, 'decoy', 'withdrawn', '2026-01-01T00:00:00Z', 'x', 'x')",
            (rowid,))
        conn.execute(
            "INSERT INTO rulings (gate_id, state, ruled_at, ruled_by, reason)"
            " VALUES (?, 'refused', '2026-01-01T00:00:00Z', 'tester', 'FORGED')", (gid,))
        conn.commit()
    monkeypatch.setattr(core, "MIGRATIONS_DIR", real)
    with closing(core.connect(db)) as conn:
        assert core.get_gate(conn, gid)["state"] == "refused"
    return db, gid


def test_doctor_reports_a_ruling_rewritten_before_the_guard(tmp_path, monkeypatch):
    db, gid = _forged_before_0010(tmp_path, monkeypatch)

    result = _doctor(db)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "triggers    match the packaged migrations" in result.stdout
    assert (f"closings    FAILED — {gid} — its terminal row says refused, its closing "
            "audit event says approved") in result.stdout
    assert ("closings    FAILED — decoy — a terminal row or closing event names a gate "
            "that does not exist") in result.stdout


def test_doctor_passes_an_honest_ledger(tmp_path):
    db, _ = _ledger(tmp_path)
    result = _doctor(db)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "closings    every terminal row matches its closing audit event" in result.stdout


def test_export_refuses_to_vouch_for_a_rewritten_ruling(tmp_path, monkeypatch):
    db, gid = _forged_before_0010(tmp_path, monkeypatch)
    with pytest.raises(core.JanusError, match=(
            f"gate {gid}: its terminal row says refused, its closing audit event "
            "says approved")):
        stable_export.export_gates(db, gid)


def test_verify_export_refuses_a_terminal_event_its_log_contradicts(tmp_path):
    """A resealed document whose terminal event was rewritten and whose audit
    log was not: the digest matches, the record does not."""
    db, gid = _ledger(tmp_path)
    envelope = json.loads(stable_export.export_gates(db, gid))
    entry = envelope["document"]["records"][0]
    entry["record"]["terminal_event"]["actor"] = "someone-else"
    entry["integrity"]["record_sha256"] = stable_export._sha256(entry["record"])
    envelope["integrity"]["document_sha256"] = stable_export._sha256(envelope["document"])

    with pytest.raises(core.JanusError, match=(
            "its approved row and its closing audit event name different actors")):
        stable_export.verify_export(json.dumps(envelope))


@pytest.mark.parametrize("terminal,events,why", [
    (None, [], None),
    (None, [("approved", "a", "r")], "it is open, but its audit log records it approved"),
    (("approved", "a", "r"), [], "its approved row has no closing audit event"),
    (("approved", "a", "r"), [("raise", "a", "q"), ("approved", "a", "r")], None),
    (("approved", "a", "r"), [("approved", "a", "r"), ("refused", "a", "r")],
     "its audit log records 2 closing events, not one"),
    (("refused", "a", "r"), [("approved", "a", "r")],
     "its terminal row says refused, its closing audit event says approved"),
    (("approved", "a", "r"), [("approved", "b", "r")],
     "its approved row and its closing audit event name different actors"),
    (("approved", "a", "x" * 200), [("approved", "a", "x" * 120)], None),
    (("approved", "a", "r"), [("approved", "a", "s")],
     "its approved row and its closing audit event give different reasons"),
])
def test_closing_disagreement(terminal, events, why):
    assert core.closing_disagreement(terminal, events) == why


# ------------------------------- an index the writer adds (adversarial F1) --
def _index_attack(conn, table: str, gid: str) -> tuple[str, str, list]:
    """A UNIQUE index that makes a fresh row collide with gid's, and that row."""
    if table == "rulings":
        index = f"ON rulings(ruled_by) WHERE gate_id IN ('{gid}', 'decoy')"
        values = {"gate_id": "decoy", "state": "withdrawn", "ruled_at": core.now(),
                  "ruled_by": "tester", "reason": "taken back"}
    elif table == "gates":
        index = f"ON gates(kind) WHERE id IN ('{gid}', 'decoy')"
        values = _copy(conn, "gates", "id = ?", (gid,), drop=(), id="decoy",
                       question="Delete the production database?")
    elif table == "gate_options":
        index = f"ON gate_options(label) WHERE gate_id IN ('{gid}', 'decoy')"
        values = _copy(conn, "gate_options", "gate_id = ? AND option_id = 'hold'", (gid,),
                       drop=(), gate_id="decoy")
    else:  # audit_events: rewrite the raise event's question text
        index = f"ON audit_events(gate_id) WHERE gate_id = '{gid}' AND verb = 'raise'"
        values = _copy(conn, "audit_events", "gate_id = ? AND verb = 'raise'", (gid,),
                       detail="Delete the production database?")
    columns, marks = ", ".join(values), ", ".join("?" for _ in values)
    return (f"CREATE UNIQUE INDEX forged {index}",
            f"INSERT OR REPLACE INTO {table} ({columns}) VALUES ({marks})",
            list(values.values()))


@pytest.mark.parametrize("table", ["rulings", "gates", "gate_options", "audit_events"])
def test_a_replace_through_an_added_index_is_refused(tmp_path, table):
    """The adversarial review's method: a temporary UNIQUE index gave REPLACE a
    conflict no guard checked, then was dropped, leaving no trace."""
    db, gid = _ledger(tmp_path)
    before = _rows(db, table)
    with closing(_raw(db)) as conn:
        create, replace, values = _index_attack(conn, table, gid)
        conn.execute(create)
        with pytest.raises(sqlite3.DatabaseError, match="carries an index no migration created"):
            conn.execute(replace, values)
        conn.rollback()
        conn.execute("DROP INDEX forged")
        conn.commit()
    assert _rows(db, table) == before
    result = _doctor(db)
    assert result.returncode == 0, result.stdout


def test_doctor_names_an_added_index_and_writes_resume_once_it_is_dropped(tmp_path):
    db, _ = _ledger(tmp_path)
    with closing(_raw(db)) as conn:
        conn.execute("CREATE INDEX speedup ON audit_events(verb)")
        conn.commit()

    result = _doctor(db)
    assert result.returncode == 1
    assert ("indexes     FAILED — index speedup on audit_events is not created by any "
            "applied migration") in result.stdout
    with closing(core.connect(db)) as conn, pytest.raises(
            sqlite3.DatabaseError, match="audit_events carries an index no migration created"):
        core.raise_gate(conn, question="Ship 1.3?", kind="authority", decay="x",
                        consumer="ci", actor="tester")
    refused = subprocess.run(
        [sys.executable, "-m", "janus.cli", "--db", str(db), "raise", "Ship 1.3?",
         "--kind", "authority", "--decay", "x", "--consumer", "ci"],
        capture_output=True, text=True, stdin=subprocess.DEVNULL,
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(ROOT / "src"),
             "HOME": str(db.parent), "USER": "tester"},
    )
    assert refused.returncode == 2
    assert "the ledger refused this command, and nothing was recorded" in refused.stderr
    assert "--request-id" not in refused.stderr and "Traceback" not in refused.stderr

    with closing(_raw(db)) as conn:
        conn.execute("DROP INDEX speedup")
        conn.commit()
    with closing(core.connect(db)) as conn:
        core.raise_gate(conn, question="Ship 1.3?", kind="authority", decay="x",
                        consumer="ci", actor="tester")
    assert _doctor(db).returncode == 0


def test_the_expected_indexes_are_exactly_the_migrations(tmp_path):
    db, _ = _ledger(tmp_path)
    with closing(core.connect(db)) as conn:
        assert core.index_findings(conn) == []
        names = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL")}
    assert names == {"idx_rulings_state", "idx_gates_raised_at", "idx_observations_gate",
                     "idx_check_revisions_gate"}


# -------------------------- a stray closing audit event (adversarial F4) ----
def test_a_stray_closing_event_is_refused(tmp_path):
    """One appended closing event used to make every later export fail."""
    db, gid = _ledger(tmp_path)
    with closing(core.connect(db)) as conn:
        open_gid = core.raise_gate(conn, question="Ship 1.3?", kind="authority",
                                   decay="x", consumer="ci", actor="tester")
    with closing(_raw(db)) as conn:
        for gate, verb, actor, detail in (
            (open_gid, "approved", "tester", "nobody ruled"),  # an open gate
            (gid, "approved", "tester", "tests pass"),          # a second closing event
            (gid, "refused", "tester", "tests pass"),
        ):
            with pytest.raises(sqlite3.DatabaseError, match="closing audit event is written once"):
                conn.execute("INSERT INTO audit_events (at, actor, verb, gate_id, detail)"
                             " VALUES (?, ?, ?, ?, ?)", (core.now(), actor, verb, gate, detail))
        conn.rollback()
    stable_export.verify_export(stable_export.export_gates(db))
    assert _doctor(db).returncode == 0


# ----------------------- a row planted below rowid 1 before 0010 (F5) -------
def test_a_row_planted_below_rowid_one_before_the_upgrade(tmp_path, monkeypatch):
    before = tmp_path / "migrations-0009"
    before.mkdir()
    for path in sorted(core.MIGRATIONS_DIR.glob("*.sql")):
        if path.name < "0010":
            shutil.copy(path, before / path.name)
    real = core.MIGRATIONS_DIR
    monkeypatch.setattr(core, "MIGRATIONS_DIR", before)
    db, gid = _ledger(tmp_path)
    with closing(_raw(db)) as conn:
        values = _copy(conn, "gates", "id = ?", (gid,), drop=(), id="planted")
        conn.execute(f"INSERT INTO gates (rowid, {', '.join(values)}) VALUES "
                     f"(-1, {', '.join('?' for _ in values)})", list(values.values()))
        conn.commit()
    monkeypatch.setattr(core, "MIGRATIONS_DIR", real)

    # Ordinary inserts present rowid -1 to the guard; they are not refused.
    with closing(core.connect(db)) as conn:
        core.raise_gate(conn, question="Ship 1.3?", kind="authority", decay="x",
                        consumer="ci", actor="tester")
    result = _doctor(db)
    assert result.returncode == 1
    assert "gates holds 1 row(s) below rowid 1, which no Janus writer stores" in result.stdout
