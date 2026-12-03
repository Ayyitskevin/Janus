"""Export v2: a ruling relayed by a seat is typed as relayed, never as a human ruling."""

from __future__ import annotations

import hashlib
import json
import sys
from contextlib import closing
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from janus import cli, core
from janus import export as stable_export
from janus.core import JanusError

FIXTURES = Path(__file__).parent / "fixtures"
GOLDEN_V1 = FIXTURES / "export-v1.golden.json"
GOLDEN_V2 = FIXTURES / "export-v2.golden.json"
GOLDEN_V2_PIN = "116987afd61e0838c4cc2fa65e0cacde248bc08d6d6dbd59d69d1119691aa3bd"
V1_SEMANTICS = {
    "rulings": "evidence_not_authority",
    "binding_verification": "not_performed",
    "stored_checks": "not_executed",
    "missing_binding_evidence": "invalid_record",
}
V2_SEMANTICS = {**V1_SEMANTICS, "relayed_rulings": "not_human_labels"}


@pytest.fixture()
def ledger(tmp_path: Path):
    db = tmp_path / "janus.db"
    artifact = tmp_path / "candidate.txt"
    artifact.write_text("candidate bytes")
    options = [
        {"id": "ship", "label": "Ship", "recommended": True},
        {"id": "hold", "label": "Hold", "recommended": False},
    ]
    gates: dict[str, str] = {}
    with closing(core.connect(db)) as conn:

        def raise_gate(name: str, **extra) -> str:
            gates[name] = core.raise_gate(
                conn, question=f"{name}?", kind="authority", decay="the candidate diverges",
                consumer="reader: re-verify before acting", actor="operator", **extra,
            )
            return gates[name]

        bound = {"options": options, "binding": core.resolve_binding("file", str(artifact))}
        core.close_gate(conn, raise_gate("human", **bound), state="approved",
                        reason="reviewed", actor="operator", option_id="ship")
        core.close_gate(conn, raise_gate("relayed", **bound), state="approved",
                        reason="relayed from the operator", actor="operator+codex",
                        option_id="hold")
        core.close_gate(conn, raise_gate("relayed_refusal"), state="refused",
                        reason="relayed refusal", actor="operator+claude")
        core.close_gate(conn, raise_gate("closure"), state="superseded",
                        reason="a newer candidate", actor="operator+codex")
        raise_gate("open")
    return db, gates, artifact


def _schema(version: str) -> dict:
    path = Path(__file__).parents[1] / "docs" / "spec" / f"export-{version}.schema.json"
    return json.loads(path.read_text())


def _record(document: dict, gate_id: str) -> dict:
    return next(
        entry["record"] for entry in document["records"] if entry["record"]["id"] == gate_id
    )


def _sha256(value) -> str:
    return hashlib.sha256(stable_export.canonical_json(value)).hexdigest()


def _resign(envelope: dict) -> None:
    for entry in envelope["document"]["records"]:
        entry["integrity"]["record_sha256"] = _sha256(entry["record"])
    envelope["integrity"]["document_sha256"] = _sha256(envelope["document"])


def _refused_after_reseal(envelope: dict, message: str) -> None:
    # Valid digests: only a semantic check can refuse what follows.
    _resign(envelope)
    raw = json.dumps(envelope)
    for verifier in (stable_export.verify_export, stable_export.verify_export_receipt):
        with pytest.raises(JanusError, match=message):
            verifier(raw)


def test_v2_types_each_terminal_event_by_state_and_relaying_seat(ledger):
    db, gates, _ = ledger
    raw = stable_export.export_gates(db, format="v2")
    envelope = json.loads(raw)
    document = stable_export.verify_export(raw)
    Draft202012Validator(_schema("v2")).validate(envelope)

    assert (envelope["schema"], document["schema"]) == ("janus.export.v2", "janus.gates.v2")
    assert document["semantics"] == V2_SEMANTICS
    assert {entry["record"]["schema"] for entry in document["records"]} == {"janus.gate.v2"}
    types = {
        name: (_record(document, gate_id)["terminal_event"] or {}).get("type")
        for name, gate_id in gates.items()
    }
    assert types == {
        "human": "human_ruling",
        "relayed": "relayed_ruling",
        "relayed_refusal": "relayed_ruling",
        "closure": "non_ruling_closure",
        "open": None,
    }
    # A relayed ruling still records the bytes and the option, like a human one.
    human = _record(document, gates["human"])["terminal_event"]
    relayed = _record(document, gates["relayed"])["terminal_event"]
    assert relayed["option_id"] == "hold" and relayed["actor"] == "operator+codex"
    assert relayed["binding_evidence"] == human["binding_evidence"]
    assert relayed["binding_evidence"]["status"] == "recorded"


def test_v1_stays_the_default_and_v2_differs_only_where_its_spec_says(ledger):
    db, gates, _ = ledger
    raw_v1 = stable_export.export_gates(db)
    assert stable_export.export_gates(db, format="v1") == raw_v1
    v1 = stable_export.verify_export(raw_v1)
    Draft202012Validator(_schema("v1")).validate(json.loads(raw_v1))
    assert v1["semantics"] == V1_SEMANTICS
    # v1 cannot say it: the relayed ruling stays human_ruling, its seat only in actor.
    relayed = _record(v1, gates["relayed"])["terminal_event"]
    assert (relayed["type"], relayed["actor"]) == ("human_ruling", "operator+codex")

    # Undo exactly the documented v2 differences and v1 comes back.
    v2 = stable_export.verify_export(stable_export.export_gates(db, format="v2"))
    v2["schema"] = "janus.gates.v1"
    del v2["semantics"]["relayed_rulings"]
    for entry in v2["records"]:
        record = entry["record"]
        record["schema"] = "janus.gate.v1"
        if (record["terminal_event"] or {}).get("type") == "relayed_ruling":
            record["terminal_event"]["type"] = "human_ruling"
        entry["integrity"]["record_sha256"] = _sha256(record)
    assert stable_export.canonical_json(v2) == stable_export.canonical_json(v1)


def test_v2_golden_fixture_verifies_against_codec_and_published_schema():
    raw = GOLDEN_V2.read_bytes()
    envelope = json.loads(raw)
    document = stable_export.verify_export(raw)
    assert envelope["integrity"]["document_sha256"] == GOLDEN_V2_PIN
    assert document["selection"] == {"gate_id": None}
    assert document["semantics"] == V2_SEMANTICS
    assert [
        (entry["record"]["id"], entry["record"]["terminal_event"]["type"])
        for entry in document["records"]
    ] == [
        ("g00000000001", "human_ruling"),
        ("g00000000002", "relayed_ruling"),
        ("g00000000003", "non_ruling_closure"),
    ]
    relayed = document["records"][1]["record"]["terminal_event"]
    assert relayed["option_id"] == "hold"
    assert relayed["binding_evidence"] == {"status": "recorded", "sha256": "4" * 64}
    # The human ruling is the v1 golden record under the v2 record schema.
    v1_record = json.loads(GOLDEN_V1.read_bytes())["document"]["records"][0]["record"]
    assert document["records"][0]["record"] == {**v1_record, "schema": "janus.gate.v2"}

    schema = _schema("v2")
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema).validate(envelope)
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema["additionalProperties"] is False
    # Each published schema admits only its own version.
    assert not Draft202012Validator(_schema("v1")).is_valid(envelope)
    assert not Draft202012Validator(schema).is_valid(json.loads(GOLDEN_V1.read_bytes()))


@pytest.mark.parametrize(
    ("gate_id", "forged_type", "schema_can_tell"),
    [
        ("g00000000002", "human_ruling", False),  # relayed ruling passed off as human
        ("g00000000001", "relayed_ruling", False),  # human ruling disowned as relayed
        ("g00000000003", "relayed_ruling", True),  # a closure is never a ruling
    ],
    ids=["relayed-as-human", "human-as-relayed", "closure-as-relayed"],
)
def test_resealed_v2_cannot_relabel_who_made_a_ruling(gate_id, forged_type, schema_can_tell):
    envelope = json.loads(GOLDEN_V2.read_bytes())
    event = _record(envelope["document"], gate_id)["terminal_event"]
    assert event["type"] != forged_type
    event["type"] = forged_type
    _resign(envelope)
    # Whether an actor names a relaying seat is a cross-field rule: the
    # reference codec is normative where JSON Schema cannot state it.
    assert Draft202012Validator(_schema("v2")).is_valid(envelope) is not schema_can_tell

    _refused_after_reseal(envelope, r"terminal_event\.type is incompatible")


def _relabel(envelope: dict, version: str) -> None:
    envelope["schema"] = f"janus.export.{version}"
    envelope["document"]["schema"] = f"janus.gates.{version}"
    for entry in envelope["document"]["records"]:
        entry["record"]["schema"] = f"janus.gate.{version}"


@pytest.mark.parametrize(
    ("golden", "mutate", "message"),
    [
        (
            GOLDEN_V2,
            lambda envelope: envelope["document"].__setitem__("schema", "janus.gates.v1"),
            "expected document janus.gates.v2",
        ),
        (
            GOLDEN_V2,
            lambda envelope: envelope["document"]["records"][0]["record"].__setitem__(
                "schema", "janus.gate.v1"
            ),
            "expected record janus.gate.v2",
        ),
        (
            GOLDEN_V1,
            lambda envelope: envelope["document"].__setitem__("schema", "janus.gates.v2"),
            "expected document janus.gates.v1",
        ),
        (
            GOLDEN_V1,
            lambda envelope: envelope["document"]["records"][0]["record"].__setitem__(
                "schema", "janus.gate.v2"
            ),
            "expected record janus.gate.v1",
        ),
        (
            # A later version is unknown, never read as the nearest known one.
            GOLDEN_V2,
            lambda envelope: _relabel(envelope, "v3"),
            r"expected schema janus\.export\.v1 or janus\.export\.v2",
        ),
    ],
    ids=[
        "v2-with-v1-document", "v2-with-v1-record", "v1-with-v2-document", "v1-with-v2-record",
        "unknown-version",
    ],
)
def test_mixed_version_documents_are_refused(golden, mutate, message):
    envelope = json.loads(golden.read_bytes())
    mutate(envelope)

    _refused_after_reseal(envelope, message)


@pytest.mark.parametrize(
    ("golden", "mutate", "message"),
    [
        (
            GOLDEN_V2,
            lambda envelope: envelope["document"]["semantics"].__setitem__(
                "relayed_rulings", "human_labels"
            ),
            "authority semantics are incompatible",
        ),
        (
            GOLDEN_V2,
            lambda envelope: envelope["document"]["semantics"].pop("relayed_rulings"),
            "authority semantics are incompatible",
        ),
        (
            # A v1 document relabeled as v2 lacks the v2 semantics.
            GOLDEN_V1,
            lambda envelope: _relabel(envelope, "v2"),
            "authority semantics are incompatible",
        ),
        (
            # v1 never admits the v2 semantics entry ...
            GOLDEN_V2,
            lambda envelope: _relabel(envelope, "v1"),
            "authority semantics are incompatible",
        ),
        (
            # ... or the v2 type.
            GOLDEN_V2,
            lambda envelope: (
                _relabel(envelope, "v1"),
                envelope["document"]["semantics"].pop("relayed_rulings"),
            ),
            r"g00000000002\.terminal_event\.type is incompatible",
        ),
        (
            GOLDEN_V2,
            lambda envelope: envelope["document"]["vocabulary"]["gate_states"][1].__setitem__(
                "human_ruled", False
            ),
            "vocabulary is incompatible",
        ),
    ],
    ids=[
        "v2-relayed-as-labels", "v2-without-entry", "v1-relabeled-v2",
        "v2-relabeled-v1", "v2-type-in-v1", "v2-vocabulary",
    ],
)
def test_semantics_and_vocabulary_must_match_their_version_exactly(golden, mutate, message):
    envelope = json.loads(golden.read_bytes())
    mutate(envelope)

    _refused_after_reseal(envelope, message)


def test_export_refuses_an_unknown_format(ledger):
    db, _, _ = ledger
    for unknown in ("v3", "V2", ""):
        with pytest.raises(JanusError, match="unknown export format"):
            stable_export.export_gates(db, format=unknown)


def _run(capfdbinary, *argv: str) -> tuple[int, bytes, bytes]:
    try:
        status = cli.main(list(argv))
    except SystemExit as exc:
        status = exc.code
    out, err = capfdbinary.readouterr()
    return status, out, err


def test_cli_export_format_v2_round_trips_through_verify_export_with_trusted_receipt(
    ledger, tmp_path, capfdbinary
):
    db, gates, artifact = ledger
    gate = gates["relayed"]
    ledger_flag = ("--db", str(db))
    assert _run(capfdbinary, *ledger_flag, "export", gate, "--format", "v2") == (
        0, stable_export.export_gates(db, gate, format="v2") + b"\n", b""
    )
    default = _run(capfdbinary, *ledger_flag, "export", gate)
    assert default == (0, stable_export.export_gates(db, gate) + b"\n", b"")
    assert _run(capfdbinary, *ledger_flag, "export", gate, "--format", "v1") == default
    status, out, err = _run(capfdbinary, *ledger_flag, "export", "--format", "v2",
                            "--format", "v2")
    assert (status, out) == (2, b"") and b"supply --format only once" in err
    status, out, err = _run(capfdbinary, *ledger_flag, "export", "--format", "v3")
    assert (status, out) == (2, b"") and b"invalid choice" in err

    out_dir = tmp_path / "handoff"
    out_dir.mkdir(mode=0o700)
    decision, receipt = out_dir / "decision.json", out_dir / "receipt.json"
    status, pins, err = _run(capfdbinary, *ledger_flag, "export", gate, "--format", "v2",
                             "--output", str(decision), "--receipt-json")
    assert status == 0 and not err
    receipt.write_bytes(pins)
    assert decision.read_bytes() == stable_export.export_gates(db, gate, format="v2") + b"\n"
    assert stable_export.publication_receipt_pins(pins) == (
        gate, json.loads(decision.read_bytes())["integrity"]["document_sha256"]
    )

    checksum = hashlib.sha256(artifact.read_bytes()).hexdigest()
    status, out, err = _run(capfdbinary, "verify-export", str(decision), "--trusted-receipt",
                            str(receipt), "--expect-bound-file-sha256", checksum, "--json")
    assert status == 0 and not err
    assert json.loads(out) == {
        "gate_id": gate,
        "record_count": 1,
        "document_sha256": json.loads(pins)["document_sha256"],
        "decision": {
            "question": "relayed?",
            "state": "approved",
            "consumer": "reader: re-verify before acting",
            "selected_option": {"id": "hold", "label": "Hold"},
            "binding_evidence": "recorded",
            "actor": "operator+codex",
            "relayed": True,
            "terminal_event_type": "relayed_ruling",
        },
        "matched_bound_file_sha256": checksum,
    }
    status, out, err = _run(capfdbinary, "verify-export", str(decision),
                            "--trusted-receipt", str(receipt))
    assert status == 0 and not err
    assert (
        "State: approved\nTerminal event: relayed_ruling (relayed by a seat: Janus cannot "
        "tell whether a human made this ruling; not a human label)\n"
        "Actor: 'operator+codex'\nRelayed: yes, by seat 'codex' (Janus cannot tell "
        "whether a human made this ruling; not a human label)\nConsumer: "
    ) in out.decode()

    # A receipt pins one version: the v1 bytes of the same gate do not match it.
    v1_decision = out_dir / "decision-v1.json"
    assert _run(capfdbinary, *ledger_flag, "export", gate, "--output", str(v1_decision))[0] == 0
    status, out, err = _run(capfdbinary, "verify-export", str(v1_decision),
                            "--trusted-receipt", str(receipt))
    assert (status, out) == (2, b"") and b"document digest does not match" in err


def test_v2_receipt_names_the_type_and_a_v1_receipt_names_the_relaying_seat(
    ledger, capfdbinary
):
    db, gates, _ = ledger
    for name, expected in (("human", "human_ruling"), ("closure", "non_ruling_closure"),
                           ("open", None)):
        receipt = stable_export.verify_export_receipt(
            stable_export.export_gates(db, gates[name], format="v2")
        )
        assert receipt["decision"]["terminal_event_type"] == expected
    v1_receipt = stable_export.verify_export_receipt(
        stable_export.export_gates(db, gates["relayed"])
    )
    # v1 carries no event type, but its receipt says who ruled and that a
    # seat relayed it (usability review U3).
    assert set(v1_receipt["decision"]) == {
        "question", "state", "consumer", "selected_option", "binding_evidence",
        "actor", "relayed",
    }
    assert (v1_receipt["decision"]["actor"], v1_receipt["decision"]["relayed"]) == (
        "operator+codex", True
    )

    path = db.parent / "human-v2.json"
    path.write_bytes(stable_export.export_gates(db, gates["human"], format="v2"))
    status, out, err = _run(capfdbinary, "verify-export", str(path))
    assert status == 0 and not err
    assert ("State: approved\nTerminal event: human_ruling\nActor: 'operator'\n"
            "Relayed: no (no seat in the actor; the OS account's own ruling)\nConsumer: "
            ) in out.decode()
