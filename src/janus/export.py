"""The stable, logically read-only Janus interchange surface.

An export reports ledger evidence. It never verifies live bindings, executes
stored checks, changes ledger content, or answers whether a consumer may act.
SQLite may materialize private WAL coordination sidecars for a safe snapshot.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import core
from .canonical import CANONICALIZER, canonical_json
from .core import JanusError

ENVELOPE_SCHEMA = "janus.export.v1"
DOCUMENT_SCHEMA = "janus.gates.v1"
RECORD_SCHEMA = "janus.gate.v1"
BINDING_KINDS = ("file", "git", "text")
SEMANTICS = {
    "rulings": "evidence_not_authority",
    "binding_verification": "not_performed",
    "stored_checks": "not_executed",
    "missing_binding_evidence": "invalid_record",
}

# Export v2 (docs/spec/export-v2.md) is v1 with its own schema ids, one more
# semantics entry, and a ruling relayed by a seat typed `relayed_ruling`
# instead of `human_ruling` (independent review H2). v1 never changes.
ENVELOPE_SCHEMA_V2 = "janus.export.v2"
DOCUMENT_SCHEMA_V2 = "janus.gates.v2"
RECORD_SCHEMA_V2 = "janus.gate.v2"
SEMANTICS_V2 = {**SEMANTICS, "relayed_rulings": "not_human_labels"}


@dataclass(frozen=True)
class _Format:
    envelope_schema: str
    document_schema: str
    record_schema: str
    semantics: dict[str, str]
    types_relayed_rulings: bool


_FORMATS = {
    "v1": _Format(ENVELOPE_SCHEMA, DOCUMENT_SCHEMA, RECORD_SCHEMA, SEMANTICS, False),
    "v2": _Format(ENVELOPE_SCHEMA_V2, DOCUMENT_SCHEMA_V2, RECORD_SCHEMA_V2, SEMANTICS_V2, True),
}
FORMATS = tuple(_FORMATS)
_FORMAT_BY_ENVELOPE = {fmt.envelope_schema: fmt for fmt in _FORMATS.values()}

STATE_VOCABULARY = (
    {"word": "open", "terminal": False, "human_ruled": False},
    {"word": "approved", "terminal": True, "human_ruled": True},
    {"word": "refused", "terminal": True, "human_ruled": True},
    {"word": "expired", "terminal": True, "human_ruled": False},
    {"word": "withdrawn", "terminal": True, "human_ruled": False},
    {"word": "superseded", "terminal": True, "human_ruled": False},
)
_STATE_BY_WORD = {entry["word"]: entry for entry in STATE_VOCABULARY}


def _sha256(value: Any) -> str:
    return hashlib.sha256(canonical_json(value)).hexdigest()


def _connect_read_only(path: Path) -> sqlite3.Connection:
    try:
        path.lstat()
    except FileNotFoundError:
        raise JanusError(f"no Janus ledger at {path}")
    except OSError as exc:
        detail = exc.strerror or type(exc).__name__
        raise JanusError(f"cannot inspect ledger {path}: {detail}") from exc
    blocker = core.storage_open_blocker(path)
    if blocker:
        raise JanusError(f"refusing unsafe ledger path: {blocker}")
    try:
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA query_only = ON")
        return conn
    except sqlite3.Error as exc:
        raise JanusError(f"cannot open {path} read-only: {exc}") from exc


def _expected_migrations() -> list[dict[str, str]]:
    return [
        {"version": path.stem, "checksum": core._checksum(path.read_text())}
        for path in sorted(core.MIGRATIONS_DIR.glob("*.sql"))
    ]


def _validated_migrations(conn: sqlite3.Connection) -> list[dict[str, str]]:
    expected = _expected_migrations()
    try:
        actual = [
            {"version": row["version"], "checksum": row["checksum"]}
            for row in conn.execute(
                "SELECT version, checksum FROM schema_migrations ORDER BY version"
            )
        ]
    except sqlite3.Error as exc:
        raise JanusError(
            "this ledger has no readable Janus migration history"
        ) from exc
    if actual != expected:
        raise JanusError(
            "ledger migrations do not exactly match this Janus build; "
            "run a matching ordinary Janus command to migrate, or use the matching Janus build"
        )
    return actual


def _group_rows(
    conn: sqlite3.Connection,
    table: str,
    order_by: str,
    gate_id: str | None,
) -> dict[str, list[dict[str, Any]]]:
    where = " WHERE gate_id = ?" if gate_id else ""
    params = (gate_id,) if gate_id else ()
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in conn.execute(f"SELECT * FROM {table}{where} ORDER BY {order_by}", params):
        grouped[row["gate_id"]].append(dict(row))
    return grouped


def _effective_check(
    original: str | None,
    revisions: list[dict[str, Any]],
    kind: str,
) -> str | None:
    matching = [revision for revision in revisions if revision["kind"] == kind]
    return matching[-1]["command"] if matching else original


def _event_type(fmt: _Format, *, human_ruled: bool, actor: Any) -> str:
    """The terminal event type a state and, in v2, its recorded actor imply.

    v2 types a ruling whose actor names a relaying seat (`core.relaying_seat`)
    `relayed_ruling`: Janus cannot tell whether a human made it. v1 cannot.
    """
    if not human_ruled:
        return "non_ruling_closure"
    if (
        fmt.types_relayed_rulings
        and isinstance(actor, str)
        and core.relaying_seat(actor) is not None
    ):
        return "relayed_ruling"
    return "human_ruling"


def _terminal_event(
    row: dict[str, Any] | None, *, gate_is_bound: bool, fmt: _Format
) -> dict[str, Any] | None:
    if row is None:
        return None
    state = row["state"]
    descriptor = _STATE_BY_WORD.get(state)
    if descriptor is None or state == "open":
        raise JanusError(f"cannot export: unknown terminal state {state!r}")
    human_ruled = bool(descriptor["human_ruled"])
    if not human_ruled and row["option_id"] is not None:
        raise JanusError(
            f"cannot export: non-ruling closure {state!r} names option {row['option_id']!r}"
        )
    bound_sha256 = row["bound_sha256"]
    if human_ruled and gate_is_bound:
        binding_status = "recorded" if bound_sha256 is not None else "invalid_missing"
    else:
        binding_status = "not_applicable"
        bound_sha256 = None
    return {
        "state": state,
        "type": _event_type(fmt, human_ruled=human_ruled, actor=row["ruled_by"]),
        "at": row["ruled_at"],
        "actor": row["ruled_by"],
        "reason": row["reason"],
        "option_id": row["option_id"],
        "binding_evidence": {"status": binding_status, "sha256": bound_sha256},
    }


def _record(
    gate: dict[str, Any],
    ruling: dict[str, Any] | None,
    options: list[dict[str, Any]],
    observations: list[dict[str, Any]],
    revisions: list[dict[str, Any]],
    audit_events: list[dict[str, Any]],
    fmt: _Format,
) -> dict[str, Any]:
    state = ruling["state"] if ruling else "open"
    if state not in _STATE_BY_WORD:
        raise JanusError(f"cannot export: unknown gate state {state!r}")
    if gate["kind"] not in core.KINDS:
        raise JanusError(f"cannot export: unknown gate kind {gate['kind']!r}")
    if gate["binding_kind"] not in (None, *BINDING_KINDS):
        raise JanusError(f"cannot export: unknown binding kind {gate['binding_kind']!r}")

    record = {
        "schema": fmt.record_schema,
        "id": gate["id"],
        "state": state,
        "question": gate["question"],
        "kind": gate["kind"],
        "raised_at": gate["raised_at"],
        "raised_by": gate["raised_by"],
        "decay": gate["decay"],
        "consumer": gate["consumer"],
        "horizon": gate["horizon"],
        "cites": gate["cites"],
        "binding": (
            {
                "kind": gate["binding_kind"],
                "locator": gate["binding_locator"],
                "raised_sha256": gate["binding_sha256"],
            }
            if gate["binding_kind"] is not None
            else None
        ),
        "terminal_event": _terminal_event(
            ruling, gate_is_bound=gate["binding_kind"] is not None, fmt=fmt
        ),
        "options": [
            {
                "option_id": row["option_id"],
                "position": row["position"],
                "label": row["label"],
                "detail": row["detail"],
                "recommended": bool(row["recommended"]),
            }
            for row in options
        ],
        "checks": {
            "decay": {
                "original": gate["decay_check"],
                "effective": _effective_check(gate["decay_check"], revisions, "decay"),
            },
            "delivery": {
                "original": gate["delivery_check"],
                "effective": _effective_check(
                    gate["delivery_check"], revisions, "delivery"
                ),
            },
            "revisions": [
                {
                    "id": row["id"],
                    "kind": row["kind"],
                    "command": row["command"],
                    "at": row["at"],
                    "revised_by": row["revised_by"],
                    "reason": row["reason"],
                }
                for row in revisions
            ],
        },
        "observations": [
            {
                "id": row["id"],
                "at": row["at"],
                "kind": row["kind"],
                "command": row["command"],
                "exit_code": row["exit_code"],
                "note": row["note"],
            }
            for row in observations
        ],
        "audit_events": [
            {
                "id": row["id"],
                "at": row["at"],
                "actor": row["actor"],
                "verb": row["verb"],
                "detail": row["detail"],
            }
            for row in audit_events
        ],
    }
    _validate_record(record, f"gate {gate['id']}", fmt)
    return record


@contextmanager
def read_snapshot(
    db_path: Path | None, *, operation: str
) -> Iterator[tuple[sqlite3.Connection, list[dict[str, str]]]]:
    """Read a current ledger in one transaction. Publish results only after exit."""
    # Capture the absolute lexical identity once. A caller can change the
    # process CWD while the snapshot is open; both boundary checks must still
    # name the same ledger family.
    path = core.storage_path(db_path)
    try:
        conn = _connect_read_only(path)
    except JanusError as exc:
        raise JanusError(f"cannot {operation}: {exc}") from exc
    primary_error: BaseException | None = None
    try:
        conn.execute("BEGIN")
        try:
            migrations = _validated_migrations(conn)
        except JanusError as exc:
            raise JanusError(f"cannot {operation}: {exc}") from exc
        yield conn, migrations
    except sqlite3.Error as exc:
        primary_error = JanusError(f"cannot {operation} this ledger: {exc}")
        primary_error.__cause__ = exc
    except BaseException as exc:
        primary_error = exc

    try:
        conn.close()
    except sqlite3.Error as exc:
        if primary_error is None:
            primary_error = JanusError(
                f"cannot {operation}: could not close the read-only SQLite snapshot: {exc}"
            )
            primary_error.__cause__ = exc
        else:
            primary_error.add_note(
                f"SQLite snapshot cleanup also failed while closing the connection: {exc}"
            )

    # WAL readers may create -wal/-shm coordination files even in mode=ro.
    # Re-check after close so the documented physical side effect cannot weaken
    # the same exact storage boundary that admitted the snapshot.
    try:
        blocker = core.storage_open_blocker(path)
    except JanusError as exc:
        if primary_error is None:
            primary_error = exc
        else:
            primary_error.add_note(
                f"Post-{operation} storage inspection also failed: {exc}"
            )
        blocker = None
    if blocker:
        boundary_error = JanusError(
            f"cannot {operation}: SQLite coordination storage became unsafe: {blocker}"
        )
        if primary_error is None:
            primary_error = boundary_error
        else:
            primary_error.add_note(str(boundary_error))
    if primary_error is not None:
        raise primary_error


def export_gates(
    db_path: Path | None = None,
    gate_id: str | None = None,
    *,
    request_id: str | None = None,
    format: str = "v1",
) -> bytes:
    """Export gates without changing logical content or creating the main DB.

    `format` is `v1` (the default) or `v2`, which types relayed rulings.
    """
    fmt = _FORMATS.get(format) if isinstance(format, str) else None
    if fmt is None:
        raise JanusError(f"unknown export format {format!r}; choose one of: {', '.join(FORMATS)}")
    if request_id is not None:
        if gate_id is not None:
            raise JanusError("choose either a gate ID or a request ID for export")
        core.validate_request_id(request_id)
    if gate_id == "":
        raise JanusError("gate ID must not be empty")

    with read_snapshot(db_path, operation="export") as (conn, migrations):
        if request_id is not None:
            row = conn.execute(
                "SELECT gate_id FROM raise_requests WHERE request_id = ?", (request_id,)
            ).fetchone()
            if row is None:
                raise JanusError(f"no gate for request ID {request_id!r}")
            gate_id = row["gate_id"]
            if not isinstance(gate_id, str) or not _GATE_ID_RE.fullmatch(gate_id):
                raise JanusError(f"request ID {request_id!r} maps to an invalid gate ID")
        where = " WHERE id = ?" if gate_id else ""
        params = (gate_id,) if gate_id else ()
        gates = [
            dict(row)
            for row in conn.execute(
                f"SELECT * FROM gates{where} ORDER BY raised_at, id", params
            )
        ]
        if gate_id and not gates:
            raise JanusError(f"no such gate: {gate_id}")

        rulings = {
            row["gate_id"]: dict(row)
            for row in conn.execute(
                "SELECT * FROM rulings"
                + (" WHERE gate_id = ?" if gate_id else "")
                + " ORDER BY gate_id",
                params,
            )
        }
        options = _group_rows(conn, "gate_options", "gate_id, position, option_id", gate_id)
        observations = _group_rows(conn, "observations", "gate_id, at, id", gate_id)
        revisions = _group_rows(conn, "check_revisions", "gate_id, id", gate_id)
        audit_events = _group_rows(conn, "audit_events", "gate_id, id", gate_id)

        records = []
        for gate in gates:
            gid = gate["id"]
            record = _record(
                gate,
                rulings.get(gid),
                options.get(gid, []),
                observations.get(gid, []),
                revisions.get(gid, []),
                audit_events.get(gid, []),
                fmt,
            )
            records.append(
                {
                    "record": record,
                    "integrity": {
                        "algorithm": "sha256",
                        "canonicalizer": CANONICALIZER,
                        "record_sha256": _sha256(record),
                    },
                }
            )

        document = {
            "schema": fmt.document_schema,
            "source": {"module": "janus", "migrations": migrations},
            "selection": {"gate_id": gate_id},
            "semantics": fmt.semantics,
            "vocabulary": {
                "gate_states": list(STATE_VOCABULARY),
                "gate_kinds": list(core.KINDS),
                "binding_kinds": list(BINDING_KINDS),
            },
            "records": records,
        }
        envelope = {
            "schema": fmt.envelope_schema,
            "document": document,
            "integrity": {
                "algorithm": "sha256",
                "canonicalizer": CANONICALIZER,
                "document_sha256": _sha256(document),
            },
        }
        return canonical_json(envelope)


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise JanusError(f"cannot verify export: duplicate JSON key {key!r}")
        value[key] = item
    return value


def _reject_float(value: str) -> None:
    raise JanusError(f"cannot verify export: {CANONICALIZER} refuses float {value}")


_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_GATE_ID_RE = re.compile(r"^g[0-9a-f]{11}$")
_UTC_RE = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$"
)


def _exact_object(value: Any, keys: set[str], path: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise JanusError(f"cannot verify export: {path} must be an object")
    actual = set(value)
    if actual != keys:
        missing = ", ".join(sorted(keys - actual)) or "none"
        extra = ", ".join(sorted(actual - keys)) or "none"
        raise JanusError(
            f"cannot verify export: {path} keys are incompatible "
            f"(missing: {missing}; extra: {extra})"
        )
    return value


def _string(value: Any, path: str, *, nullable: bool = False, nonempty: bool = False) -> None:
    if value is None and nullable:
        return
    if not isinstance(value, str) or (nonempty and not value):
        suffix = " or null" if nullable else ""
        raise JanusError(f"cannot verify export: {path} must be a string{suffix}")


def _integer(value: Any, path: str, *, minimum: int | None = None) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise JanusError(f"cannot verify export: {path} must be an integer")
    if minimum is not None and value < minimum:
        raise JanusError(f"cannot verify export: {path} must be at least {minimum}")


def _sha256_string(value: Any, path: str, *, nullable: bool = False) -> None:
    if value is None and nullable:
        return
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        suffix = " or null" if nullable else ""
        raise JanusError(f"cannot verify export: {path} must be lowercase SHA-256{suffix}")


def _utc_string(value: Any, path: str) -> None:
    if not isinstance(value, str) or not _UTC_RE.fullmatch(value):
        raise JanusError(f"cannot verify export: {path} must be a normalized UTC instant")


def _validate_source(value: Any) -> None:
    source = _exact_object(value, {"module", "migrations"}, "document.source")
    if source["module"] != "janus":
        raise JanusError("cannot verify export: source module must be janus")
    migrations = source["migrations"]
    if not isinstance(migrations, list) or not migrations:
        raise JanusError("cannot verify export: source migrations must be a non-empty array")
    versions: list[str] = []
    for index, item in enumerate(migrations):
        migration = _exact_object(
            item, {"version", "checksum"}, f"document.source.migrations[{index}]"
        )
        _string(migration["version"], f"migration[{index}].version", nonempty=True)
        _sha256_string(migration["checksum"], f"migration[{index}].checksum")
        versions.append(migration["version"])
    if versions != sorted(set(versions)):
        raise JanusError("cannot verify export: source migrations are not unique and ordered")


def _validate_option(value: Any, path: str) -> None:
    option = _exact_object(
        value,
        {"option_id", "position", "label", "detail", "recommended"},
        path,
    )
    _string(option["option_id"], f"{path}.option_id", nonempty=True)
    _integer(option["position"], f"{path}.position", minimum=0)
    _string(option["label"], f"{path}.label", nonempty=True)
    _string(option["detail"], f"{path}.detail", nullable=True)
    if not isinstance(option["recommended"], bool):
        raise JanusError(f"cannot verify export: {path}.recommended must be boolean")


def _validate_checks(value: Any, path: str) -> None:
    checks = _exact_object(value, {"decay", "delivery", "revisions"}, path)
    for kind in ("decay", "delivery"):
        check = _exact_object(checks[kind], {"original", "effective"}, f"{path}.{kind}")
        _string(check["original"], f"{path}.{kind}.original", nullable=True)
        _string(check["effective"], f"{path}.{kind}.effective", nullable=True)
    revisions = checks["revisions"]
    if not isinstance(revisions, list):
        raise JanusError(f"cannot verify export: {path}.revisions must be an array")
    for index, revision_value in enumerate(revisions):
        revision_path = f"{path}.revisions[{index}]"
        revision = _exact_object(
            revision_value,
            {"id", "kind", "command", "at", "revised_by", "reason"},
            revision_path,
        )
        _integer(revision["id"], f"{revision_path}.id", minimum=1)
        if revision["kind"] not in ("decay", "delivery"):
            raise JanusError(f"cannot verify export: {revision_path}.kind is incompatible")
        _string(revision["command"], f"{revision_path}.command", nonempty=True)
        _utc_string(revision["at"], f"{revision_path}.at")
        _string(revision["revised_by"], f"{revision_path}.revised_by", nonempty=True)
        _string(revision["reason"], f"{revision_path}.reason", nonempty=True)


def _validate_observation(value: Any, path: str) -> None:
    observation = _exact_object(
        value, {"id", "at", "kind", "command", "exit_code", "note"}, path
    )
    _integer(observation["id"], f"{path}.id", minimum=1)
    _utc_string(observation["at"], f"{path}.at")
    if observation["kind"] not in ("decay", "delivery"):
        raise JanusError(f"cannot verify export: {path}.kind is incompatible")
    _string(observation["command"], f"{path}.command", nonempty=True)
    _integer(observation["exit_code"], f"{path}.exit_code")
    _string(observation["note"], f"{path}.note", nullable=True)


def _validate_audit_event(value: Any, path: str) -> None:
    event = _exact_object(value, {"id", "at", "actor", "verb", "detail"}, path)
    _integer(event["id"], f"{path}.id", minimum=1)
    _utc_string(event["at"], f"{path}.at")
    _string(event["actor"], f"{path}.actor", nonempty=True)
    _string(event["verb"], f"{path}.verb", nonempty=True)
    _string(event["detail"], f"{path}.detail", nullable=True)


def _validate_binding(value: Any, path: str) -> dict[str, Any] | None:
    if value is None:
        return None
    binding = _exact_object(value, {"kind", "locator", "raised_sha256"}, path)
    if binding["kind"] not in BINDING_KINDS:
        raise JanusError(f"cannot verify export: {path}.kind is incompatible")
    _string(binding["locator"], f"{path}.locator", nonempty=True)
    _sha256_string(binding["raised_sha256"], f"{path}.raised_sha256")
    return binding


def _validate_terminal_event(
    value: Any,
    *,
    state: str,
    human_ruled: bool,
    gate_is_bound: bool,
    path: str,
    fmt: _Format,
) -> None:
    if state == "open":
        if value is not None:
            raise JanusError(f"cannot verify export: {path} must be null for an open gate")
        return
    event = _exact_object(
        value,
        {"state", "type", "at", "actor", "reason", "option_id", "binding_evidence"},
        path,
    )
    if event["state"] != state:
        raise JanusError(f"cannot verify export: {path}.state does not match the gate")
    expected_type = _event_type(fmt, human_ruled=human_ruled, actor=event["actor"])
    if event["type"] != expected_type:
        raise JanusError(f"cannot verify export: {path}.type is incompatible")
    _utc_string(event["at"], f"{path}.at")
    _string(event["actor"], f"{path}.actor", nonempty=True)
    _string(event["reason"], f"{path}.reason", nonempty=True)
    _string(event["option_id"], f"{path}.option_id", nullable=True)
    if not human_ruled and event["option_id"] is not None:
        raise JanusError(f"cannot verify export: {path}.option_id must be null")
    evidence = _exact_object(
        event["binding_evidence"], {"status", "sha256"}, f"{path}.binding_evidence"
    )
    expected_status = "not_applicable"
    if human_ruled and gate_is_bound:
        expected_status = "recorded" if evidence["sha256"] is not None else "invalid_missing"
    if evidence["status"] != expected_status:
        raise JanusError(f"cannot verify export: {path}.binding_evidence status is incompatible")
    if expected_status == "recorded":
        _sha256_string(evidence["sha256"], f"{path}.binding_evidence.sha256")
    elif evidence["sha256"] is not None:
        raise JanusError(f"cannot verify export: {path}.binding_evidence.sha256 must be null")


def _validate_record(record: dict[str, Any], path: str, fmt: _Format) -> tuple[str, str]:
    _exact_object(
        record,
        {
            "schema",
            "id",
            "state",
            "question",
            "kind",
            "raised_at",
            "raised_by",
            "decay",
            "consumer",
            "horizon",
            "cites",
            "binding",
            "terminal_event",
            "options",
            "checks",
            "observations",
            "audit_events",
        },
        path,
    )
    if record["schema"] != fmt.record_schema:
        raise JanusError(f"cannot verify export: expected record {fmt.record_schema}")
    gate_id = record["id"]
    if not isinstance(gate_id, str) or not _GATE_ID_RE.fullmatch(gate_id):
        raise JanusError(f"cannot verify export: {path}.id is incompatible")
    state = record["state"]
    _string(state, f"{path}.state")
    descriptor = _STATE_BY_WORD.get(state)
    if descriptor is None:
        raise JanusError(f"cannot verify export: unknown gate state {state!r}")
    _string(record["question"], f"{path}.question", nonempty=True)
    if record["kind"] not in core.KINDS:
        raise JanusError(f"cannot verify export: gate {gate_id} has unknown kind")
    _utc_string(record["raised_at"], f"{path}.raised_at")
    _string(record["raised_by"], f"{path}.raised_by", nonempty=True)
    _string(record["decay"], f"{path}.decay", nonempty=True)
    _string(record["consumer"], f"{path}.consumer", nonempty=True)
    _string(record["horizon"], f"{path}.horizon", nullable=True)
    _string(record["cites"], f"{path}.cites", nullable=True)
    if record["cites"] is not None and not _GATE_ID_RE.fullmatch(record["cites"]):
        raise JanusError(f"cannot verify export: {path}.cites is incompatible")
    binding = _validate_binding(record["binding"], f"{path}.binding")
    terminal_event = record["terminal_event"]
    _validate_terminal_event(
        terminal_event,
        state=state,
        human_ruled=bool(descriptor["human_ruled"]),
        gate_is_bound=binding is not None,
        path=f"{path}.terminal_event",
        fmt=fmt,
    )
    options = record["options"]
    if not isinstance(options, list):
        raise JanusError(f"cannot verify export: {path}.options must be an array")
    option_ids: set[str] = set()
    for index, option in enumerate(options):
        _validate_option(option, f"{path}.options[{index}]")
        if option["position"] != index:
            raise JanusError(
                f"cannot verify export: {path}.options must use contiguous position order"
            )
        if option["option_id"] in option_ids:
            raise JanusError(
                f"cannot verify export: duplicate option id {option['option_id']!r}"
            )
        option_ids.add(option["option_id"])
    if terminal_event is not None and bool(descriptor["human_ruled"]):
        ruled_option = terminal_event["option_id"]
        if ruled_option is not None and ruled_option not in option_ids:
            raise JanusError(
                f"cannot verify export: {path}.terminal_event names an option "
                "the gate does not offer"
            )
        if state == "approved" and options and ruled_option is None:
            raise JanusError(
                f"cannot verify export: {path}.terminal_event must name one offered option"
            )
    _validate_checks(record["checks"], f"{path}.checks")
    observations = record["observations"]
    if not isinstance(observations, list):
        raise JanusError(f"cannot verify export: {path}.observations must be an array")
    for index, observation in enumerate(observations):
        _validate_observation(observation, f"{path}.observations[{index}]")
    audit_events = record["audit_events"]
    if not isinstance(audit_events, list):
        raise JanusError(f"cannot verify export: {path}.audit_events must be an array")
    for index, event in enumerate(audit_events):
        _validate_audit_event(event, f"{path}.audit_events[{index}]")
    # The terminal event and the closing audit event are written together, so a
    # record whose two disagree carries a rewritten row (re-review R1).
    why = core.closing_disagreement(
        None if terminal_event is None else (
            terminal_event["state"], terminal_event["actor"], terminal_event["reason"]),
        ((event["verb"], event["actor"], event["detail"]) for event in audit_events),
    )
    if why is not None:
        raise JanusError(f"cannot verify export: {path}: {why}")
    return record["raised_at"], gate_id


def _verified_envelope(raw: bytes | str) -> dict[str, Any]:
    try:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        envelope = json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_float=_reject_float,
            parse_constant=_reject_float,
        )
        return _validate_envelope(envelope)
    except (ValueError, RecursionError) as exc:
        raise JanusError(f"cannot verify export: invalid UTF-8 JSON: {exc}") from exc


def _validate_envelope(envelope: Any) -> dict[str, Any]:
    envelope = _exact_object(envelope, {"schema", "document", "integrity"}, "envelope")
    schema = envelope["schema"]
    fmt = _FORMAT_BY_ENVELOPE.get(schema) if isinstance(schema, str) else None
    if fmt is None:
        raise JanusError(
            f"cannot verify export: expected schema {ENVELOPE_SCHEMA} or {ENVELOPE_SCHEMA_V2}"
        )
    document = _exact_object(
        envelope["document"],
        {"schema", "source", "selection", "semantics", "vocabulary", "records"},
        "document",
    )
    integrity = _exact_object(
        envelope["integrity"],
        {"algorithm", "canonicalizer", "document_sha256"},
        "envelope.integrity",
    )
    # One version per document: the envelope's schema decides every member's.
    if document["schema"] != fmt.document_schema:
        raise JanusError(f"cannot verify export: expected document {fmt.document_schema}")
    if integrity["algorithm"] != "sha256" or integrity["canonicalizer"] != CANONICALIZER:
        raise JanusError("cannot verify export: unsupported document integrity method")
    _sha256_string(integrity["document_sha256"], "envelope.integrity.document_sha256")
    if integrity["document_sha256"] != _sha256(document):
        raise JanusError("cannot verify export: document digest does not match")
    _validate_source(document["source"])
    selection = _exact_object(document["selection"], {"gate_id"}, "document.selection")
    selected_gate = selection["gate_id"]
    if selected_gate is not None and (
        not isinstance(selected_gate, str) or not _GATE_ID_RE.fullmatch(selected_gate)
    ):
        raise JanusError("cannot verify export: selected gate id is incompatible")
    if document["semantics"] != fmt.semantics:
        raise JanusError("cannot verify export: authority semantics are incompatible")
    vocabulary = document["vocabulary"]
    expected_vocabulary = {
        "gate_states": list(STATE_VOCABULARY),
        "gate_kinds": list(core.KINDS),
        "binding_kinds": list(BINDING_KINDS),
    }
    # Python equality conflates 0/1 with false/true in the state descriptors.
    if canonical_json(vocabulary) != canonical_json(expected_vocabulary):
        raise JanusError("cannot verify export: vocabulary is incompatible")
    records = document["records"]
    if not isinstance(records, list):
        raise JanusError("cannot verify export: records must be an array")
    seen_ids: set[str] = set()
    record_order: list[tuple[str, str]] = []
    for entry in records:
        entry = _exact_object(entry, {"record", "integrity"}, "record envelope")
        record = entry["record"]
        record_integrity = _exact_object(
            entry["integrity"],
            {"algorithm", "canonicalizer", "record_sha256"},
            "record integrity",
        )
        if not isinstance(record, dict):
            raise JanusError("cannot verify export: record must be an object")
        if (
            record_integrity["algorithm"] != "sha256"
            or record_integrity["canonicalizer"] != CANONICALIZER
        ):
            raise JanusError("cannot verify export: unsupported record integrity method")
        _sha256_string(record_integrity["record_sha256"], "record integrity digest")
        if record_integrity["record_sha256"] != _sha256(record):
            raise JanusError(f"cannot verify export: record {record.get('id')} digest mismatch")
        order_key = _validate_record(record, f"record {record.get('id')}", fmt)
        gate_id = order_key[1]
        if gate_id in seen_ids:
            raise JanusError(f"cannot verify export: duplicate gate id {gate_id}")
        seen_ids.add(gate_id)
        record_order.append(order_key)
    if record_order != sorted(record_order):
        raise JanusError("cannot verify export: records are not in canonical order")
    if selected_gate is not None and seen_ids != {selected_gate}:
        raise JanusError("cannot verify export: exact-gate selection does not match its record")
    return envelope


def verify_export(raw: bytes | str) -> dict[str, Any]:
    """Verify an export's schemas and digests, returning its document.

    Successful verification proves content integrity only. It does not prove
    who produced the bytes, whether they are fresh, or whether any action is
    authorized.
    """
    return _verified_envelope(raw)["document"]


def publication_receipt_pins(raw: bytes) -> tuple[str, str]:
    """Read the two independent expectations from an export --receipt-json record."""
    try:
        pins = json.loads(raw.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys)
    except (ValueError, RecursionError) as exc:
        raise JanusError("cannot verify export: trusted receipt must be valid UTF-8 JSON") from exc
    pins = _exact_object(pins, {"gate_id", "document_sha256"}, "trusted receipt")
    gate = pins["gate_id"]
    if not isinstance(gate, str) or not _GATE_ID_RE.fullmatch(gate):
        raise JanusError("cannot verify export: trusted receipt requires a Janus gate ID")
    digest = pins["document_sha256"]
    _sha256_string(digest, "trusted receipt.document_sha256")
    return gate, digest


def verify_export_receipt(
    raw: bytes | str,
    *,
    expect_gate: str | None = None,
    expect_document_sha256: str | None = None,
    expect_bound_file_sha256: str | None = None,
) -> dict[str, Any]:
    """Summarize verified evidence after comparing any independent expectations."""
    envelope = _verified_envelope(raw)
    document = envelope["document"]
    gate_id = document["selection"]["gate_id"]
    digest = envelope["integrity"]["document_sha256"]
    if expect_gate is not None:
        if not isinstance(expect_gate, str) or not _GATE_ID_RE.fullmatch(expect_gate):
            raise JanusError("cannot verify export: --expect-gate requires a Janus gate ID")
        if gate_id != expect_gate:
            raise JanusError(
                f"cannot verify export: expected gate {expect_gate}, "
                f"export selects {gate_id or 'the complete ledger'}"
            )
    if expect_document_sha256 is not None:
        _sha256_string(expect_document_sha256, "--expect-document-sha256")
        if digest != expect_document_sha256:
            raise JanusError(
                "cannot verify export: document digest does not match expected SHA-256"
            )

    records = document["records"]
    record = records[0]["record"] if gate_id is not None else None
    if expect_bound_file_sha256 is not None:
        _sha256_string(expect_bound_file_sha256, "--expect-bound-file-sha256")
        if record is None:
            raise JanusError("cannot verify export: a bound file comparison requires one gate")
        binding = record["binding"]
        event = record["terminal_event"]
        if (
            binding is None
            or binding["kind"] != "file"
            or event is None
            or event["binding_evidence"]["status"] != "recorded"
        ):
            raise JanusError("cannot verify export: no recorded ruling-time file digest")
        if event["binding_evidence"]["sha256"] != expect_bound_file_sha256:
            raise JanusError("cannot verify export: ruling-time file digest does not match")

    decision = None
    if record is not None:
        event = record["terminal_event"]
        selected_option = None
        # Only an approval selects an option (ADR 0001). A refusal written
        # before migration 0009 may still name one: it verifies, and is never
        # reported as a choice a consumer could build (usability review U2).
        if (
            event is not None
            and record["state"] == "approved"
            and event["option_id"] is not None
        ):
            option = next(
                item for item in record["options"] if item["option_id"] == event["option_id"]
            )
            selected_option = {"id": option["option_id"], "label": option["label"]}
        actor = event["actor"] if event is not None else None
        decision = {
            "question": record["question"],
            "state": record["state"],
            "consumer": record["consumer"],
            "selected_option": selected_option,
            "binding_evidence": event["binding_evidence"]["status"] if event is not None else None,
            # Who wrote the terminal event, and whether a seat relayed it, in
            # v1 as in v2: a v1 export types a relayed ruling `human_ruling`
            # and carries its seat only in `actor` (usability review U3).
            # Additive; the export document itself is unchanged.
            "actor": actor,
            "relayed": core.relaying_seat(actor) is not None if event is not None else None,
        }
        if _FORMAT_BY_ENVELOPE[envelope["schema"]].types_relayed_rulings:
            # v2 only: a v1 terminal event types every ruling `human_ruling`,
            # so reporting its type would repeat the claim `relayed` corrects.
            decision["terminal_event_type"] = event["type"] if event is not None else None
    receipt = {
        "gate_id": gate_id,
        "record_count": len(records),
        "document_sha256": digest,
        "decision": decision,
    }
    if expect_bound_file_sha256 is not None:
        receipt["matched_bound_file_sha256"] = expect_bound_file_sha256
    return receipt
