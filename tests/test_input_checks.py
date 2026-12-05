"""Plausible input gets a named refusal, never a traceback or a silent no-op.

Independent review (docs/evals/2026-12-02-independent-review.md):
- L4: an empty `--consumer`, an unknown `--cites` and a locked ledger each
  reached the caller as a Python traceback.
- L5: `--horizon tomorrow` was stored, and the board, which compares a
  horizon's first ten characters with today's date, never marked it overdue.
- L7: `verify-export` read its input without a bound.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from janus import cli, core  # noqa: E402
from janus.core import JanusError  # noqa: E402

GATE = dict(question="Renew the certificate?", kind="authority",
            decay="the certificate expires", consumer="ops: renews on approve",
            actor="tester")


def _janus(db: Path, *argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "janus.cli", "--db", str(db), *argv],
        capture_output=True, text=True, stdin=subprocess.DEVNULL,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
             "PYTHONPATH": str(ROOT / "src"), "HOME": str(db.parent), "USER": "tester"},
    )


# ------------------------------------------------------------------ L4 ------
@pytest.mark.parametrize("field", ["question", "decay", "consumer"])
@pytest.mark.parametrize("blank", ["", "   "], ids=["empty", "spaces"])
def test_a_blank_mandatory_field_is_refused_by_name(tmp_path, field, blank):
    conn = core.connect(tmp_path / "ledger.db")
    with pytest.raises(JanusError, match=f"^{field} is empty"):
        core.raise_gate(conn, **{**GATE, field: blank})
    assert conn.execute("SELECT COUNT(*) FROM gates").fetchone()[0] == 0


@pytest.mark.parametrize("option", [
    {"id": "", "label": "Ship", "recommended": True},
    {"id": "ship", "label": "  ", "recommended": True},
], ids=["blank-id", "blank-label"])
def test_a_blank_option_is_refused(tmp_path, option):
    conn = core.connect(tmp_path / "ledger.db")
    with pytest.raises(JanusError, match="non-empty id and label"):
        core.raise_gate(conn, **GATE, options=[option])


def test_an_unknown_citation_is_refused_by_name(tmp_path):
    conn = core.connect(tmp_path / "ledger.db")
    with pytest.raises(JanusError, match="cites names no gate in this ledger: 'g000000000ff'"):
        core.raise_gate(conn, **GATE, cites="g000000000ff")
    cited = core.raise_gate(conn, **GATE)
    assert core.get_gate(conn, core.raise_gate(conn, **GATE, cites=cited))["cites"] == cited


def test_the_cli_reports_bad_input_without_a_traceback(tmp_path):
    db = tmp_path / "ledger.db"
    for argv in (
        ("raise", "Renew?", "--kind", "authority", "--decay", "it expires", "--consumer", ""),
        ("raise", "Renew?", "--kind", "authority", "--decay", "it expires",
         "--consumer", "ops", "--cites", "g000000000ff"),
    ):
        result = _janus(db, *argv)
        assert result.returncode == 2, result.stderr
        assert "Traceback" not in result.stderr
        assert result.stderr.startswith("janus: ")


def test_a_locked_ledger_is_an_answer_not_a_crash(tmp_path):
    db = tmp_path / "ledger.db"
    core.connect(db).close()
    holder = sqlite3.connect(db, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        result = subprocess.run(
            [sys.executable, "-c",
             "import sqlite3, sys; from janus import cli, core;"
             "real = sqlite3.connect;"
             "sqlite3.connect = lambda *a, **k: real(*a, **{**k, 'timeout': 0.1});"
             "sys.exit(cli.main(sys.argv[1:]))",
             "--db", str(db), "raise", "Renew?", "--kind", "authority",
             "--decay", "it expires", "--consumer", "ops"],
            capture_output=True, text=True, stdin=subprocess.DEVNULL,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                 "PYTHONPATH": str(ROOT / "src"), "HOME": str(tmp_path), "USER": "tester"},
        )
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    # Busy is not refused: EX_TEMPFAIL tells an agent to retry (usability U9).
    assert result.returncode == 75, result.stderr
    assert "Traceback" not in result.stderr
    assert "database is locked" in result.stderr
    assert "another process holds its write lock" in result.stderr


# ------------------------------------------------------------------ L5 ------
@pytest.mark.parametrize("horizon", ["tomorrow", "next week", "20261231", "2026-13-01",
                                     "31/12/2026", "2026-12-31 noon"])
def test_a_horizon_must_be_an_iso_date(tmp_path, horizon):
    conn = core.connect(tmp_path / "ledger.db")
    with pytest.raises(JanusError, match="is not an ISO date"):
        core.raise_gate(conn, **GATE, horizon=horizon)


@pytest.mark.parametrize("horizon,stored", [
    ("2026-12-31", "2026-12-31"),
    (" 2026-12-31 ", "2026-12-31"),
    ("2026-12-31T17:00:00Z", "2026-12-31T17:00:00Z"),
])
def test_an_iso_horizon_is_stored(tmp_path, horizon, stored):
    conn = core.connect(tmp_path / "ledger.db")
    gid = core.raise_gate(conn, **GATE, horizon=horizon)
    assert core.get_gate(conn, gid)["horizon"] == stored


def test_a_past_horizon_is_marked_overdue(tmp_path):
    conn = core.connect(tmp_path / "ledger.db")
    gid = core.raise_gate(conn, **GATE, horizon="2020-01-01")
    assert cli._overdue(core.get_gate(conn, gid))


# ------------------------------------------------------------------ L7 ------
def test_verify_export_stops_reading_at_its_limit(tmp_path, monkeypatch, capsys):
    """Standard input larger than the limit is refused once the limit is passed.

    The stream is finite (2 MiB) so that running this against the unbounded
    reader fails instead of exhausting memory.
    """
    monkeypatch.setattr(cli, "MAX_EXPORT_BYTES", 1024)
    remaining = [2 * 1024 * 1024]
    reads = []

    class Oversized:
        def read(self, size):
            size = min(size, remaining[0])
            remaining[0] -= size
            reads.append(size)
            return b"{" * size

    monkeypatch.setattr(sys, "stdin", type("Stdin", (), {"buffer": Oversized()})())
    assert cli.main(["verify-export", "-"]) == 2
    assert "standard input is larger than 1024 bytes" in capsys.readouterr().err
    assert sum(reads) <= 1024 + 64 * 1024


def test_verify_export_of_an_oversized_file_is_refused(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "MAX_EXPORT_BYTES", 1024 * 1024)
    big = tmp_path / "export.json"
    big.write_bytes(b"{" * (2 * 1024 * 1024))
    assert cli.main(["verify-export", str(big)]) == 2
    assert "the export file is larger than" in capsys.readouterr().err


def test_a_trusted_receipt_is_read_with_a_bound(tmp_path, monkeypatch, capsys):
    receipt = tmp_path / "receipt.json"
    receipt.write_bytes(b" " * (cli.MAX_RECEIPT_BYTES + 1))
    assert cli.main(["verify-export", "-", "--trusted-receipt", str(receipt)]) == 2
    assert "the trusted receipt is larger than" in capsys.readouterr().err
