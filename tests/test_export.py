"""Invariant tests for the Janus-owned, stable read boundary."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from janus import cli, core
from janus import export as stable_export
from janus.core import JanusError


def _gate(conn: sqlite3.Connection, **overrides) -> str:
    values = {
        "question": "Ship this exact candidate?",
        "kind": "authority",
        "decay": "the candidate diverges from main",
        "consumer": "beacon: display the evidence; execution re-verifies independently",
        "actor": "tester",
        "decay_check": "false",
    }
    values.update(overrides)
    return core.raise_gate(conn, **values)


@pytest.fixture()
def populated_ledger(tmp_path: Path) -> tuple[Path, str, str]:
    db = tmp_path / "janus.db"
    conn = core.connect(db)
    artifact = tmp_path / "candidate.txt"
    artifact.write_text("candidate-v1")
    ruled = _gate(
        conn,
        binding=core.resolve_binding("file", str(artifact)),
        options=[
            {"id": "ship", "label": "Ship it", "recommended": True},
            {"id": "hold", "label": "Hold", "recommended": False},
        ],
    )
    core.revise_check(
        conn,
        ruled,
        "decay",
        "true",
        "tester",
        "the old check measured the opposite condition",
    )
    for _ in range(7):
        core.observe(conn, ruled, "decay", "tester")
    core.close_gate(
        conn,
        ruled,
        state="approved",
        reason="the exact candidate passed review",
        actor="kevin",
        option_id="ship",
    )
    superseded = _gate(conn, question="A question the world moved past")
    core.close_gate(
        conn,
        superseded,
        state="superseded",
        reason="a newer candidate replaced it",
        actor="tester",
    )
    conn.close()
    return db, ruled, superseded


def _envelope(raw: bytes) -> dict:
    return json.loads(raw)


def _published_schema() -> dict:
    path = Path(__file__).parents[1] / "docs" / "spec" / "export-v1.schema.json"
    return json.loads(path.read_text())


def _record(document: dict, gate_id: str) -> dict:
    return next(
        entry["record"] for entry in document["records"] if entry["record"]["id"] == gate_id
    )


def _resign(envelope: dict) -> None:
    for entry in envelope["document"]["records"]:
        entry["integrity"]["record_sha256"] = hashlib.sha256(
            stable_export.canonical_json(entry["record"])
        ).hexdigest()
    envelope["integrity"]["document_sha256"] = hashlib.sha256(
        stable_export.canonical_json(envelope["document"])
    ).hexdigest()


def _all_keys(value) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {key for child in value.values() for key in _all_keys(child)}
    if isinstance(value, list):
        return {key for child in value for key in _all_keys(child)}
    return set()


def test_export_is_deterministic_complete_and_self_verifying(populated_ledger):
    db, ruled, superseded = populated_ledger

    first = stable_export.export_gates(db)
    second = stable_export.export_gates(db)
    assert first == second, "an unchanged ledger must have one content identity"

    document = stable_export.verify_export(first)
    assert document["semantics"] == {
        "rulings": "evidence_not_authority",
        "binding_verification": "not_performed",
        "stored_checks": "not_executed",
        "missing_binding_evidence": "invalid_record",
    }
    ruled_record = _record(document, ruled)
    assert ruled_record["terminal_event"]["type"] == "human_ruling"
    assert ruled_record["terminal_event"]["binding_evidence"]["status"] == "recorded"
    assert ruled_record["terminal_event"]["binding_evidence"]["sha256"]
    assert ruled_record["checks"]["decay"]["original"] == "false"
    assert ruled_record["checks"]["decay"]["effective"] == "true"
    assert len(ruled_record["observations"]) == 7
    assert _record(document, superseded)["terminal_event"]["type"] == "non_ruling_closure"

    forbidden = {"authorized", "can_act", "binding_matches", "decay_verdict", "overdue"}
    assert not (_all_keys(document) & forbidden)


def test_export_declares_state_semantics_instead_of_making_consumers_copy_them(
    populated_ledger,
):
    db, _, _ = populated_ledger
    states = stable_export.verify_export(stable_export.export_gates(db))["vocabulary"][
        "gate_states"
    ]
    assert {entry["word"] for entry in states} == {
        "open",
        "approved",
        "refused",
        "expired",
        "withdrawn",
        "superseded",
    }
    assert {entry["word"] for entry in states if entry["human_ruled"]} == {
        "approved",
        "refused",
    }
    assert {entry["word"] for entry in states if not entry["terminal"]} == {"open"}


def test_point_and_complete_exports_carry_the_identical_gate_record(populated_ledger):
    db, ruled, _ = populated_ledger
    complete = stable_export.verify_export(stable_export.export_gates(db))
    point = stable_export.verify_export(stable_export.export_gates(db, ruled))
    complete_entry = next(e for e in complete["records"] if e["record"]["id"] == ruled)
    assert point["records"] == [complete_entry]
    assert point["selection"] == {"gate_id": ruled}


def test_missing_point_read_is_distinct_from_an_empty_ledger(populated_ledger):
    db, _, _ = populated_ledger
    with pytest.raises(JanusError, match="no such gate"):
        stable_export.export_gates(db, "g00000000000")


def test_request_id_export_recovers_the_ruled_gate_by_its_saved_key(tmp_path, capsysbinary):
    db = tmp_path / "janus.db"
    proof = tmp_path / "proof.txt"
    proof.write_text("reviewed bytes")
    with closing(core.connect(db)) as conn:
        # The same string may name one gate and be another gate's request ID.
        saved_key = _gate(conn)
        gate_id = _gate(
            conn, request_id=saved_key, binding=core.resolve_binding("file", str(proof)),
            options=[{"id": "ship", "label": "Ship", "recommended": True},
                     {"id": "hold", "label": "Hold for print"}],
        )
        core.close_gate(conn, gate_id, state="approved", reason="Wait for the print.",
                        actor="owner", option_id="hold")
        before = list(conn.iterdump())
        proof.rename(tmp_path / "moved-proof.txt")

        expected = stable_export.export_gates(db, gate_id)
        assert cli.main(["--db", str(db), "export", saved_key]) == 0
        positional = capsysbinary.readouterr()
        assert stable_export.verify_export(positional.out)["selection"] == {"gate_id": saved_key}
        assert positional.out != expected + b"\n" and not positional.err
        assert stable_export.export_gates(db, request_id=saved_key) == expected
        assert cli.main(["--db", str(db), "export", "--request-id", saved_key]) == 0
        output = capsysbinary.readouterr()
        assert output.out == expected + b"\n" and not output.err
        receipt = stable_export.verify_export_receipt(output.out, expect_gate=gate_id)
        assert receipt["record_count"] == 1
        assert receipt["decision"]["state"] == "approved"
        assert receipt["decision"]["selected_option"] == {"id": "hold", "label": "Hold for print"}
        assert receipt["decision"]["binding_evidence"] == "recorded"
        assert list(conn.iterdump()) == before


def test_request_id_export_refuses_missing_invalid_and_conflicting_keys(tmp_path, capsysbinary):
    db = tmp_path / "janus.db"
    with closing(core.connect(db)) as conn:
        gate_id = _gate(conn, request_id="Saved/Proof-1")
        before = list(conn.iterdump())
        for key in ("saved/proof-1", "unknown", "", "a" * 129, "bad\x1bkey"):
            with pytest.raises(JanusError):
                stable_export.export_gates(db, request_id=key)
            assert cli.main(["--db", str(db), "export", "--request-id", key]) == 2
            output = capsysbinary.readouterr()
            assert output.err and not output.out and b"\x1b" not in output.err

        for positional in (gate_id, ""):
            with pytest.raises(JanusError):
                stable_export.export_gates(db, positional, request_id="Saved/Proof-1")
        for selectors in ([""], [gate_id, "--request-id", "Saved/Proof-1"],
                          ["", "--request-id", "Saved/Proof-1"],
                          ["--request-id", "Saved/Proof-1", ""],
                          ["--request-id", "unknown", "--request-id", "Saved/Proof-1"]):
            try:
                rc = cli.main(["--db", str(db), "export", *selectors])
            except SystemExit as exc:
                rc = exc.code
            output = capsysbinary.readouterr()
            assert rc == 2 and output.err and not output.out
        assert list(conn.iterdump()) == before


def test_request_id_export_cannot_expand_a_damaged_mapping_to_the_whole_ledger(tmp_path):
    db = tmp_path / "janus.db"
    with closing(core.connect(db)) as conn:
        _gate(conn)
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("INSERT INTO raise_requests (request_id, gate_id) VALUES ('broken', '')")
        conn.commit()
    with pytest.raises(JanusError):
        stable_export.export_gates(db, request_id="broken")


def test_request_id_export_escapes_storage_diagnostics(tmp_path, capsysbinary):
    missing = tmp_path / "missing\n\x1b[2J.db"
    assert cli.main(["--db", str(missing), "export", "--request-id", "saved"]) == 2
    reply = capsysbinary.readouterr()
    lines = reply.err.decode().splitlines()
    assert not reply.out and len(lines) == 1 and lines[0].isprintable()
    assert "no Janus ledger" in lines[0] and not missing.exists()


def test_request_id_export_resolves_and_reads_in_one_snapshot(tmp_path, monkeypatch):
    db = tmp_path / "janus.db"
    with closing(core.connect(db)) as writer:
        gate_id = _gate(writer, request_id="snapshot")
        open_export = stable_export.export_gates(db, gate_id)
        connect = sqlite3.connect
        connections = []
        rulings = []

        def rule_during_lookup(sql):
            if sql.lstrip().upper().startswith("SELECT") and "raise_requests" in sql.lower():
                rulings.append(core.close_gate(writer, gate_id, state="refused",
                                               actor="owner", reason="Decision changed."))

        def observed_connect(database, *args, **kwargs):
            connections.append(database)
            reader = connect(database, *args, **kwargs)
            reader.set_trace_callback(rule_during_lookup)
            return reader

        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", observed_connect)
            assert stable_export.export_gates(db, request_id="snapshot") == open_export
        assert connections == [db.as_uri() + "?mode=ro"]
        assert [result["state"] for result in rulings] == ["refused"]
        assert stable_export.export_gates(db, request_id="snapshot") != open_export


def test_document_tampering_fails_before_it_can_be_consumed(populated_ledger):
    db, ruled, _ = populated_ledger
    envelope = _envelope(stable_export.export_gates(db))
    _record(envelope["document"], ruled)["question"] = "tampered"
    with pytest.raises(JanusError, match="document digest does not match"):
        stable_export.verify_export(json.dumps(envelope))


def test_record_digest_is_independently_checked(populated_ledger):
    db, ruled, _ = populated_ledger
    envelope = _envelope(stable_export.export_gates(db))
    _record(envelope["document"], ruled)["question"] = "tampered"
    envelope["integrity"]["document_sha256"] = hashlib.sha256(
        stable_export.canonical_json(envelope["document"])
    ).hexdigest()
    with pytest.raises(JanusError, match=f"record {ruled} digest mismatch"):
        stable_export.verify_export(json.dumps(envelope))


def test_a_recomputed_digest_cannot_make_unknown_semantics_compatible(populated_ledger):
    db, ruled, _ = populated_ledger
    envelope = _envelope(stable_export.export_gates(db))
    _record(envelope["document"], ruled)["binding"]["kind"] = "vibes"
    _resign(envelope)
    with pytest.raises(JanusError, match="binding.kind is incompatible"):
        stable_export.verify_export(json.dumps(envelope))

    envelope = _envelope(stable_export.export_gates(db))
    envelope["document"]["semantics"]["rulings"] = "permission_to_act"
    _resign(envelope)
    with pytest.raises(JanusError, match="authority semantics"):
        stable_export.verify_export(json.dumps(envelope))


@pytest.mark.parametrize("mutation, message", [
    (lambda envelope: envelope.__setitem__("can_act", True), "envelope keys"),
    (
        lambda envelope: envelope["document"]["source"].__setitem__("migrations", []),
        "non-empty array",
    ),
    (
        lambda envelope: envelope["document"]["records"][0]["record"].pop("question"),
        "record .* keys",
    ),
    (
        lambda envelope: envelope["document"]["records"][0]["record"].__setitem__(
            "authorized", True
        ),
        "extra: authorized",
    ),
])
def test_v1_is_closed_shape_even_when_an_attacker_recomputes_digests(
    populated_ledger, mutation, message
):
    db, _, _ = populated_ledger
    envelope = _envelope(stable_export.export_gates(db))
    mutation(envelope)
    _resign(envelope)
    with pytest.raises(JanusError, match=message):
        stable_export.verify_export(json.dumps(envelope))


def test_a_bound_ruling_with_no_digest_is_explicitly_invalid(tmp_path: Path):
    db = tmp_path / "invalid.db"
    conn = core.connect(db)
    artifact = tmp_path / "gone.txt"
    artifact.write_text("reviewed once")
    gate_id = _gate(conn, binding=core.resolve_binding("file", str(artifact)))
    conn.execute("DROP TRIGGER IF EXISTS ruling_bound_gate_requires_digest")
    conn.execute(
        "INSERT INTO rulings (gate_id, state, ruled_at, ruled_by, reason, bound_sha256) "
        "VALUES (?, 'approved', ?, 'legacy', 'old invalid row', NULL)",
        (gate_id, core.now()),
    )
    # Every writer stored the closing audit event beside the terminal row.
    core.audit(conn, "legacy", "approved", gate_id, "old invalid row")
    conn.commit()
    conn.close()

    document = stable_export.verify_export(stable_export.export_gates(db, gate_id))
    evidence = document["records"][0]["record"]["terminal_event"]["binding_evidence"]
    assert evidence == {"status": "invalid_missing", "sha256": None}


def test_a_non_ruling_closure_cannot_smuggle_an_option_into_export(tmp_path: Path):
    db = tmp_path / "invalid-option.db"
    conn = core.connect(db)
    gate_id = _gate(
        conn,
        options=[{"id": "a", "label": "A", "recommended": True}],
    )
    # Core and migration 0009 now refuse to write this row; one written by a
    # writer from before 0009 is still refused at export.
    with pytest.raises(JanusError, match="nobody ruled, so nothing was chosen"):
        core.close_gate(conn, gate_id, state="superseded", reason="world moved",
                        actor="tester", option_id="a")
    conn.execute("DROP TRIGGER ruling_option_only_on_approval")
    conn.execute(
        "INSERT INTO rulings "
        "(gate_id, state, ruled_at, ruled_by, reason, option_id, bound_sha256) "
        "VALUES (?, 'superseded', ?, 'tester', 'world moved', 'a', NULL)",
        (gate_id, core.now()),
    )
    conn.commit()
    conn.close()
    with pytest.raises(JanusError, match="non-ruling closure .* names option"):
        stable_export.export_gates(db)


def test_export_refuses_a_stored_ruling_that_names_an_unknown_option(tmp_path: Path):
    db = tmp_path / "invalid-ruling-option.db"
    conn = core.connect(db)
    gate_id = _gate(
        conn,
        options=[{"id": "offered", "label": "Offered", "recommended": True}],
    )
    conn.execute("DROP TRIGGER ruling_option_must_exist")
    conn.execute(
        "INSERT INTO rulings "
        "(gate_id, state, ruled_at, ruled_by, reason, option_id, bound_sha256) "
        "VALUES (?, 'approved', ?, 'legacy', 'invalid old row', 'ghost', NULL)",
        (gate_id, core.now()),
    )
    conn.commit()
    conn.close()

    with pytest.raises(JanusError, match="names an option the gate does not offer"):
        stable_export.export_gates(db)


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (
            lambda record: record["terminal_event"].__setitem__(
                "option_id", "not-offered"
            ),
            "names an option the gate does not offer",
        ),
        (
            lambda record: record["terminal_event"].__setitem__("option_id", None),
            "must name one offered option",
        ),
        (
            lambda record: record["options"][1].__setitem__("option_id", "ship"),
            "duplicate option id",
        ),
        (
            lambda record: record["options"][1].__setitem__("position", 7),
            "contiguous position order",
        ),
    ],
)
def test_recomputed_exports_cannot_break_option_relationships(
    populated_ledger, mutation, message
):
    db, ruled, _ = populated_ledger
    envelope = _envelope(stable_export.export_gates(db, ruled))
    mutation(envelope["document"]["records"][0]["record"])
    _resign(envelope)

    with pytest.raises(JanusError, match=message):
        stable_export.verify_export(json.dumps(envelope))


# The tests below forge a semantic lie and then reseal both digests, so the
# integrity checks pass and only the named semantic check can refuse. A forgery
# refused by a digest check would prove nothing about the semantic one, so each
# expects the semantic message, through both public verification entry points.
def _refused_after_reseal(envelope: dict, message: str) -> None:
    _resign(envelope)
    raw = json.dumps(envelope)
    for verifier in (stable_export.verify_export, stable_export.verify_export_receipt):
        with pytest.raises(JanusError, match=message):
            verifier(raw)


def test_resealed_export_cannot_reorder_records(populated_ledger):
    db, _, _ = populated_ledger
    envelope = _envelope(stable_export.export_gates(db))
    records = envelope["document"]["records"]
    assert len({entry["record"]["id"] for entry in records}) == 2
    records.reverse()

    _refused_after_reseal(envelope, "records are not in canonical order")


@pytest.mark.parametrize(
    ("closed_by", "forged_type"),
    [("ruling", "non_ruling_closure"), ("closure", "human_ruling")],
)
def test_resealed_export_cannot_relabel_who_ended_the_gate(
    populated_ledger, closed_by, forged_type
):
    db, ruled, superseded = populated_ledger
    gate_id = ruled if closed_by == "ruling" else superseded
    envelope = _envelope(stable_export.export_gates(db, gate_id))
    event = envelope["document"]["records"][0]["record"]["terminal_event"]
    assert event["type"] != forged_type
    event["type"] = forged_type

    _refused_after_reseal(envelope, r"terminal_event\.type is incompatible")


@pytest.mark.parametrize("keep_digest", [True, False], ids=["digest-kept", "digest-dropped"])
def test_resealed_export_cannot_downgrade_bound_ruling_evidence(populated_ledger, keep_digest):
    db, ruled, _ = populated_ledger
    envelope = _envelope(stable_export.export_gates(db, ruled))
    evidence = envelope["document"]["records"][0]["record"]["terminal_event"][
        "binding_evidence"
    ]
    assert evidence["status"] == "recorded"
    evidence["status"] = "not_applicable"
    if not keep_digest:
        evidence["sha256"] = None

    _refused_after_reseal(envelope, "binding_evidence status is incompatible")


def test_resealed_export_cannot_give_a_non_ruling_closure_an_option(tmp_path: Path):
    db = tmp_path / "withdrawn.db"
    conn = core.connect(db)
    gate_id = _gate(
        conn,
        options=[
            {"id": "ship", "label": "Ship it", "recommended": True},
            {"id": "hold", "label": "Hold", "recommended": False},
        ],
    )
    core.close_gate(conn, gate_id, state="withdrawn", reason="no longer needed", actor="tester")
    conn.close()
    envelope = _envelope(stable_export.export_gates(db, gate_id))
    event = envelope["document"]["records"][0]["record"]["terminal_event"]
    assert event["type"] == "non_ruling_closure" and event["option_id"] is None
    event["option_id"] = "ship"

    _refused_after_reseal(envelope, r"terminal_event\.option_id must be null")


@pytest.mark.parametrize("forgery", ["other-gate", "extra-record"])
def test_resealed_export_selection_must_equal_its_records(populated_ledger, forgery):
    db, ruled, superseded = populated_ledger
    if forgery == "other-gate":
        envelope = _envelope(stable_export.export_gates(db, ruled))
        envelope["document"]["selection"]["gate_id"] = superseded
    else:
        envelope = _envelope(stable_export.export_gates(db))
        assert len(envelope["document"]["records"]) == 2
        envelope["document"]["selection"]["gate_id"] = ruled

    _refused_after_reseal(envelope, "exact-gate selection does not match its record")


def test_duplicate_json_keys_and_floats_are_not_canonical():
    with pytest.raises(JanusError, match="duplicate JSON key"):
        stable_export.verify_export('{"schema":"one","schema":"two"}')
    with pytest.raises(JanusError, match="refuses floating-point"):
        stable_export.canonical_json({"uncertainty": 0.5})
    with pytest.raises(JanusError, match="invalid Unicode"):
        stable_export.canonical_json({"value": "\ud800"})


def test_export_opens_the_ledger_read_only(monkeypatch, populated_ledger):
    db, _, _ = populated_ledger
    real_connect = stable_export.sqlite3.connect
    calls = []

    def recording_connect(database, *args, **kwargs):
        calls.append((database, kwargs.copy()))
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(stable_export.sqlite3, "connect", recording_connect)
    stable_export.export_gates(db)
    assert len(calls) == 1
    assert calls[0][0].endswith("?mode=ro")
    assert calls[0][1].get("uri") is True


@pytest.mark.parametrize("selectors", [{}, {"request_id": "missing"}], ids=["all", "request-id"])
def test_export_neither_creates_the_main_database_nor_migrates_a_ledger(tmp_path: Path, selectors):
    missing = tmp_path / "missing.db"
    with pytest.raises(JanusError, match="no Janus ledger"):
        stable_export.export_gates(missing, **selectors)
    assert not missing.exists()

    stale = tmp_path / "stale.db"
    conn = core.connect(stale)
    conn.execute("DROP TRIGGER schema_migrations_no_delete")  # a forger's first step (0008)
    conn.execute("DELETE FROM schema_migrations WHERE version = '0002_check_revisions'")
    conn.commit()
    conn.close()
    with pytest.raises(JanusError, match="migrations do not exactly match"):
        stable_export.export_gates(stale, **selectors)
    with sqlite3.connect(stale) as check:
        assert check.execute(
            "SELECT COUNT(*) FROM schema_migrations WHERE version = '0002_check_revisions'"
        ).fetchone()[0] == 0


def test_export_may_materialize_only_private_sqlite_coordination_sidecars(tmp_path: Path):
    db = tmp_path / "janus.db"
    conn = core.connect(db)
    conn.close()
    before_names = {path.name for path in tmp_path.iterdir()}
    before_database = db.read_bytes()

    stable_export.export_gates(db)

    after_names = {path.name for path in tmp_path.iterdir()}
    created = after_names - before_names
    allowed = {f"{db.name}-wal", f"{db.name}-shm"}
    assert created <= allowed
    assert db.read_bytes() == before_database
    for name in created:
        assert (tmp_path / name).stat().st_mode & 0o777 == 0o600


def test_export_postchecks_sqlite_coordination_sidecars(tmp_path: Path, monkeypatch):
    db = tmp_path / "janus.db"
    conn = core.connect(db)
    conn.close()
    real_blocker = core.storage_open_blocker
    blocker_calls = 0

    def broaden_sidecar_before_postcheck(path):
        nonlocal blocker_calls
        blocker_calls += 1
        if blocker_calls == 2:
            Path(f"{db}-wal").chmod(0o644)
        return real_blocker(path)

    monkeypatch.setattr(core, "storage_open_blocker", broaden_sidecar_before_postcheck)
    with pytest.raises(
        JanusError,
        match="SQLite coordination storage became unsafe.*WAL mode 0644",
    ):
        stable_export.export_gates(db)
    assert blocker_calls == 2


def test_export_reuses_one_absolute_path_when_cwd_changes(tmp_path: Path, monkeypatch):
    ledger_directory = tmp_path / "ledger"
    ledger_directory.mkdir(mode=0o700)
    db = ledger_directory / "janus.db"
    conn = core.connect(db)
    conn.close()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(ledger_directory)

    checked_paths = []
    real_blocker = core.storage_open_blocker

    def recording_blocker(path):
        checked_paths.append(path)
        return real_blocker(path)

    real_validated_migrations = stable_export._validated_migrations

    def change_cwd_after_snapshot_opens(connection):
        migrations = real_validated_migrations(connection)
        os.chdir(elsewhere)
        return migrations

    monkeypatch.setattr(core, "storage_open_blocker", recording_blocker)
    monkeypatch.setattr(
        stable_export,
        "_validated_migrations",
        change_cwd_after_snapshot_opens,
    )

    stable_export.export_gates(Path("janus.db"))

    assert checked_paths == [db, db]


class _CloseFailureConnection:
    def __init__(self, connection):
        self._connection = connection

    def __getattr__(self, name):
        return getattr(self._connection, name)

    def close(self):
        self._connection.close()
        raise sqlite3.OperationalError("injected close failure")


def test_export_translates_close_failure_and_still_postchecks(
    monkeypatch, populated_ledger
):
    db, _, _ = populated_ledger
    real_connect = stable_export._connect_read_only
    real_blocker = core.storage_open_blocker
    blocker_calls = 0

    def connect_with_close_failure(path):
        return _CloseFailureConnection(real_connect(path))

    def counting_blocker(path):
        nonlocal blocker_calls
        blocker_calls += 1
        return real_blocker(path)

    monkeypatch.setattr(stable_export, "_connect_read_only", connect_with_close_failure)
    monkeypatch.setattr(core, "storage_open_blocker", counting_blocker)

    with pytest.raises(
        JanusError,
        match="could not close the read-only SQLite snapshot: injected close failure",
    ):
        stable_export.export_gates(db)
    assert blocker_calls == 2


def test_export_close_failure_does_not_mask_primary_error(monkeypatch, populated_ledger):
    db, _, _ = populated_ledger
    real_connect = stable_export._connect_read_only

    def connect_with_close_failure(path):
        return _CloseFailureConnection(real_connect(path))

    monkeypatch.setattr(stable_export, "_connect_read_only", connect_with_close_failure)

    with pytest.raises(JanusError, match="no such gate") as raised:
        stable_export.export_gates(db, "g00000000000")
    assert raised.value.__notes__ == [
        "SQLite snapshot cleanup also failed while closing the connection: "
        "injected close failure"
    ]


def test_export_uses_the_same_storage_identity_boundary(tmp_path: Path):
    directory = tmp_path / "private"
    db = directory / "janus.db"
    conn = core.connect(db)
    conn.close()
    original = db.read_bytes()

    directory.chmod(0o777)
    with pytest.raises(JanusError, match=r"directory mode 0777 \(expected 0700\)"):
        stable_export.export_gates(db)

    directory.chmod(0o1777)
    with pytest.raises(JanusError, match=r"directory mode 1777 \(expected 0700\)"):
        stable_export.export_gates(db)
    directory.chmod(0o700)

    db_link = tmp_path / "database-link.db"
    db_link.symlink_to(db)
    with pytest.raises(JanusError, match="database is a symbolic link"):
        stable_export.export_gates(db_link)

    directory_link = tmp_path / "directory-link"
    directory_link.symlink_to(directory, target_is_directory=True)
    with pytest.raises(JanusError, match="directory path contains a symbolic link"):
        stable_export.export_gates(directory_link / db.name)

    second_name = directory / "second-name.db"
    os.link(db, second_name)
    with pytest.raises(JanusError, match="database has 2 hard links"):
        stable_export.export_gates(db)
    second_name.unlink()

    journal = Path(f"{db}-journal")
    journal.mkdir()
    with pytest.raises(JanusError, match="rollback journal is not a regular file"):
        stable_export.export_gates(db)

    assert db.read_bytes() == original


def test_cli_export_bypasses_the_normal_writable_connector(
    monkeypatch, capsysbinary, populated_ledger
):
    db, ruled, _ = populated_ledger

    def writable_connector_was_used(*_args, **_kwargs):
        raise AssertionError("export reached core.connect, which may create and migrate")

    monkeypatch.setattr(core, "connect", writable_connector_was_used)
    assert cli.main(["--db", str(db), "export", ruled]) == 0
    output = capsysbinary.readouterr().out
    document = stable_export.verify_export(output)
    assert [entry["record"]["id"] for entry in document["records"]] == [ruled]


def test_published_canonicalization_vectors_match_the_reference_codec():
    fixture = Path(__file__).parent / "fixtures" / "canonical-json-v1.json"
    vectors = json.loads(fixture.read_text())
    for vector in vectors["vectors"]:
        encoded = stable_export.canonical_json(vector["value"])
        assert encoded.decode("utf-8") == vector["canonical"]
        assert hashlib.sha256(encoded).hexdigest() == vector["sha256"]


def test_published_full_envelope_is_a_verified_golden_fixture():
    fixtures = Path(__file__).parent / "fixtures"
    raw = (fixtures / "export-v1.golden.json").read_bytes()
    document = stable_export.verify_export(raw)
    assert document["selection"] == {"gate_id": "g00000000001"}
    assert document["records"][0]["record"]["terminal_event"]["binding_evidence"] == {
        "status": "recorded",
        "sha256": "2" * 64,
    }

    schema = _published_schema()
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema).validate(json.loads(raw))
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {"schema", "document", "integrity"}


def test_published_schema_and_reference_verifier_reject_negative_option_positions():
    raw = (Path(__file__).parent / "fixtures" / "export-v1.golden.json").read_bytes()
    envelope = _envelope(raw)
    envelope["document"]["records"][0]["record"]["options"][0]["position"] = -1
    _resign(envelope)

    with pytest.raises(ValidationError):
        Draft202012Validator(_published_schema()).validate(envelope)
    with pytest.raises(JanusError, match="position must be at least 0"):
        stable_export.verify_export(json.dumps(envelope))


def test_published_schema_and_reference_verifier_reject_non_ascii_timestamps():
    raw = (Path(__file__).parent / "fixtures" / "export-v1.golden.json").read_bytes()
    envelope = _envelope(raw)
    envelope["document"]["records"][0]["record"]["raised_at"] = (
        "٢٠٢٦-٠٨-٢٩T١٢:٠٠:٠٠Z"
    )
    _resign(envelope)

    with pytest.raises(ValidationError):
        Draft202012Validator(_published_schema()).validate(envelope)
    with pytest.raises(JanusError, match="raised_at must be a normalized UTC instant"):
        stable_export.verify_export(json.dumps(envelope))


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (
            lambda record: record.__setitem__("raised_at", record["raised_at"] + "\n"),
            "raised_at must be a normalized UTC instant",
        ),
        (
            lambda record: record.__setitem__("id", record["id"] + "\n"),
            "id is incompatible",
        ),
        (
            lambda record: record["binding"].__setitem__(
                "raised_sha256", record["binding"]["raised_sha256"] + "\n"
            ),
            "raised_sha256 must be lowercase SHA-256",
        ),
    ],
)
def test_published_schema_and_reference_verifier_reject_embedded_final_line_feeds(
    mutation, message
):
    raw = (Path(__file__).parent / "fixtures" / "export-v1.golden.json").read_bytes()
    envelope = _envelope(raw)
    mutation(envelope["document"]["records"][0]["record"])
    _resign(envelope)

    with pytest.raises(ValidationError):
        Draft202012Validator(_published_schema()).validate(envelope)
    with pytest.raises(JanusError, match=message):
        stable_export.verify_export(json.dumps(envelope))
