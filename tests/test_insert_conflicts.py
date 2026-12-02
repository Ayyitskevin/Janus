"""An insert can never stand in for an update or a delete (migration 0007).

The append-only triggers of 0001 and 0002 refuse UPDATE and DELETE. SQLite's
REPLACE conflict resolution deletes a conflicting row without firing DELETE
triggers unless recursive triggers are on, so `INSERT OR REPLACE` rewrote an
approved ruling as refused, and `doctor` still passed. These tests write
through a raw SQLite connection that does not set recursive_triggers — the
foreign writer the triggers exist for — and through Janus's own connection.
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from janus import cli, core  # noqa: E402


def _ledger(tmp_path: Path) -> tuple[Path, str]:
    """A ledger holding one row in every append-only table."""
    db = tmp_path / "ledger.db"
    conn = core.connect(db)
    gid = core.raise_gate(
        conn, question="Ship release 1.2?", kind="authority", decay="the release slips",
        consumer="ci: ships on approve, holds on refuse", actor="tester",
        decay_check="true",
        options=[{"id": "ship", "label": "Ship", "recommended": True},
                 {"id": "hold", "label": "Hold"}],
    )
    core.revise_check(conn, gid, "decay", "false", "tester", "measures the release, not CI")
    core.observe(conn, gid, "decay", "tester")
    core.close_gate(conn, gid, state="approved", reason="tests pass", actor="tester",
                    option_id="ship")
    conn.close()
    return db, gid


def _raw(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    return conn


def _replace_existing(conn: sqlite3.Connection, table: str, where: str, params, changes):
    row = dict(conn.execute(f"SELECT * FROM {table} WHERE {where}", params).fetchone())
    row.update(changes)
    columns = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    conn.execute(f"INSERT OR REPLACE INTO {table} ({columns}) VALUES ({marks})",
                 list(row.values()))


CASES = [
    ("rulings", "gate_id = ?", lambda gid: (gid,), {"state": "refused", "reason": "forged"}),
    ("gates", "id = ?", lambda gid: (gid,), {"question": "Delete the production database?"}),
    ("gate_options", "gate_id = ? AND option_id = 'hold'", lambda gid: (gid,),
     {"label": "Ship to everyone"}),
    ("audit_events", "verb = 'raise' AND gate_id = ?", lambda gid: (gid,),
     {"detail": "Delete the production database?"}),
    ("observations", "gate_id = ?", lambda gid: (gid,), {"exit_code": 0}),
    ("check_revisions", "gate_id = ?", lambda gid: (gid,), {"command": "true"}),
]


@pytest.mark.parametrize("table,where,params,changes", CASES, ids=[c[0] for c in CASES])
def test_insert_or_replace_cannot_rewrite_a_ledger_row(tmp_path, table, where, params, changes):
    db, gid = _ledger(tmp_path)
    before = [tuple(r) for r in _raw(db).execute(f"SELECT * FROM {table} ORDER BY rowid")]

    for opener in (_raw, lambda path: core.connect(path)):
        conn = opener(db)
        with pytest.raises(sqlite3.DatabaseError, match="janus:"):
            _replace_existing(conn, table, where, params(gid), changes)
        conn.rollback()
        conn.close()

    after = [tuple(r) for r in _raw(db).execute(f"SELECT * FROM {table} ORDER BY rowid")]
    assert after == before


def test_a_raised_gate_takes_no_new_option(tmp_path):
    db, gid = _ledger(tmp_path)
    conn = _raw(db)
    with pytest.raises(sqlite3.DatabaseError, match="janus: a raised gate's options are fixed"):
        conn.execute(
            "INSERT INTO gate_options (gate_id, option_id, position, label) VALUES (?,?,?,?)",
            (gid, "rewrite", 9, "Something nobody saw at raise time"),
        )


def test_janus_connections_fire_delete_refusals_on_replace(tmp_path):
    """recursive_triggers is on, so even a REPLACE that only a DELETE trigger
    could catch is refused through Janus's own connection."""
    db, _ = _ledger(tmp_path)
    conn = core.connect(db)
    assert conn.execute("PRAGMA recursive_triggers").fetchone()[0] == 1


def _doctor(db: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "janus.cli", "--db", str(db), "doctor"],
        capture_output=True, text=True, stdin=subprocess.DEVNULL,
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(ROOT / "src"),
             "HOME": str(db.parent), "USER": "tester"},
    )


def test_doctor_proves_replace_is_refused_and_leaves_no_row(tmp_path):
    db, _ = _ledger(tmp_path)
    count = "SELECT COUNT(*) FROM audit_events"
    before = _raw(db).execute(count).fetchone()[0]

    result = _doctor(db)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "append-only enforced (INSERT OR REPLACE" in result.stdout
    assert "triggers    match the packaged migrations" in result.stdout
    assert _raw(db).execute(count).fetchone()[0] == before


def test_doctor_notices_a_dropped_trigger(tmp_path):
    db, _ = _ledger(tmp_path)
    conn = _raw(db)
    conn.execute("DROP TRIGGER rulings_no_delete")
    conn.commit()

    result = _doctor(db)

    assert result.returncode == 1
    assert "trigger rulings_no_delete is missing" in result.stdout


def test_doctor_notices_a_rewritten_trigger(tmp_path):
    db, _ = _ledger(tmp_path)
    conn = _raw(db)
    conn.execute("DROP TRIGGER gates_no_update")
    conn.execute("CREATE TRIGGER gates_no_update BEFORE UPDATE ON gates BEGIN SELECT 1; END")
    conn.commit()

    result = _doctor(db)

    assert result.returncode == 1
    assert "trigger gates_no_update differs from its migration" in result.stdout


def test_doctor_does_not_count_a_lock_as_enforcement(tmp_path):
    """Only a Janus refusal proves append-only; a busy ledger proves nothing."""
    db, _ = _ledger(tmp_path)
    conn = core.connect_existing(db)
    conn.execute("PRAGMA busy_timeout = 0")
    holder = sqlite3.connect(db, isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        results = cli._append_only_probe(conn, "tester")
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert results and all(outcome is not None for _, outcome in results)


# ---------------------------------------------------------- migrations ------
def _migrations(tmp_path: Path, monkeypatch, files: dict[str, str]) -> Path:
    directory = tmp_path / "migrations"
    directory.mkdir(exist_ok=True)
    for name, sql in files.items():
        (directory / name).write_text(sql)
    monkeypatch.setattr(core, "MIGRATIONS_DIR", directory)
    return directory


def test_a_failed_migration_leaves_no_half_applied_schema(tmp_path, monkeypatch):
    directory = _migrations(tmp_path, monkeypatch, {
        "0001_a.sql": "CREATE TABLE a (x INTEGER);",
        "0002_b.sql": "CREATE TABLE b (x INTEGER);\nCREATE TABLE b (x INTEGER);",
    })
    conn = sqlite3.connect(tmp_path / "m.db")
    conn.row_factory = sqlite3.Row

    with pytest.raises(sqlite3.OperationalError, match="already exists"):
        core.migrate(conn)

    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "a" in tables and "b" not in tables
    assert [r[0] for r in conn.execute("SELECT version FROM schema_migrations")] == ["0001_a"]

    # The failed migration recorded nothing, so a corrected file applies cleanly.
    (directory / "0002_b.sql").write_text("CREATE TABLE b (x INTEGER);")
    assert core.migrate(conn) == ["0002_b"]


def test_a_migration_another_process_applied_first_is_success(tmp_path, monkeypatch):
    """The applied set is read before the write lock. When another process
    applies the same migration in between, its row with the same checksum is
    success, not an "already exists" failure."""
    _migrations(tmp_path, monkeypatch, {"0001_a.sql": "CREATE TABLE a (x INTEGER);"})
    db = tmp_path / "race.db"
    first = sqlite3.connect(db)
    first.row_factory = sqlite3.Row
    second = sqlite3.connect(db)
    second.row_factory = sqlite3.Row
    second.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        " version TEXT PRIMARY KEY, applied_at TEXT NOT NULL, checksum TEXT NOT NULL)"
    )

    real_glob = Path.glob
    applied_meanwhile: list[list[str]] = []
    raced = []

    def glob_then_race(self, pattern):
        found = list(real_glob(self, pattern))
        if self == core.MIGRATIONS_DIR and not raced:
            raced.append(True)
            applied_meanwhile.append(core.migrate(second))
        return iter(found)

    monkeypatch.setattr(Path, "glob", glob_then_race)
    assert core.migrate(first) == []
    assert applied_meanwhile == [["0001_a"]]
    assert [r[0] for r in first.execute("SELECT version FROM schema_migrations")] == ["0001_a"]
