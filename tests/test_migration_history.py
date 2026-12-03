"""The migration history is append-only like everything it vouches for (0008).

`schema_migrations` is the provenance the migrator, `doctor`, export and the
rollout scripts trust. Before 0008 one UPDATE could make a ledger claim a
migration it never ran, or hide one it did.
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from janus import core

ROOT = Path(__file__).resolve().parents[1]
REFUSED = "janus: migration history is append-only"


@pytest.fixture()
def db(tmp_path):
    path = tmp_path / "ledger.db"
    core.connect(path).close()
    return path


def _raw(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path)


def _history(path: Path) -> list[tuple]:
    return _raw(path).execute(
        "SELECT version, applied_at, checksum FROM schema_migrations ORDER BY version"
    ).fetchall()


@pytest.mark.parametrize("statement", [
    "UPDATE schema_migrations SET checksum = 'tampered' WHERE version = '0001_initial'",
    "DELETE FROM schema_migrations WHERE version = '0006_raise_request_id'",
    "INSERT OR REPLACE INTO schema_migrations (version, applied_at, checksum)"
    " VALUES ('0002_check_revisions', '2026-01-01T00:00:00Z', 'forged')",
    "INSERT INTO schema_migrations (version, applied_at, checksum)"
    " VALUES ('0003_bound_rulings_require_digest', '2026-01-01T00:00:00Z', 'forged')",
], ids=["update", "delete", "replace", "duplicate"])
def test_the_history_refuses_every_rewrite(db, statement):
    before = _history(db)
    conn = _raw(db)
    with pytest.raises(sqlite3.DatabaseError, match=f"^{REFUSED}$"):
        conn.execute(statement)
    conn.rollback()
    assert _history(db) == before


def test_a_new_migration_still_records_itself(tmp_path, monkeypatch):
    """The migrator only inserts new versions, so it is unaffected."""
    db = tmp_path / "ledger.db"
    core.connect(db).close()
    extra = tmp_path / "migrations"
    extra.mkdir()
    for path in sorted(core.MIGRATIONS_DIR.glob("*.sql")):
        (extra / path.name).write_text(path.read_text())
    (extra / "9999_later.sql").write_text("CREATE TABLE later (x INTEGER);")
    monkeypatch.setattr(core, "MIGRATIONS_DIR", extra)

    conn = core.connect(db)

    assert conn.execute(
        "SELECT COUNT(*) FROM schema_migrations WHERE version = '9999_later'"
    ).fetchone()[0] == 1


def test_doctor_notices_a_removed_history_guard(db):
    conn = _raw(db)
    conn.execute("DROP TRIGGER schema_migrations_no_update")
    conn.commit()

    result = subprocess.run(
        [sys.executable, "-m", "janus.cli", "--db", str(db), "doctor"],
        capture_output=True, text=True, stdin=subprocess.DEVNULL,
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(ROOT / "src"),
             "HOME": str(db.parent)},
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert "trigger schema_migrations_no_update is missing" in result.stdout
