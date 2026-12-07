"""janus — the CLI. Every gate, both faces.

Design note: refusals are sentences, not tracebacks. This tool exists to be
reached for by a tired human at 23:00 and by an agent mid-task; both need to be
told what is wrong and what to do instead.
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import statistics
import subprocess
import sys
import unicodedata
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path

from . import __version__, core, decision_engine
from . import export as stable_export
from .core import JanusError

KIND_HELP = (
    "why a human is needed: irreversible (cannot be undone) | authority (only "
    "the owner may rule) | taste (design call with no dominant answer) | "
    "resource (only the human can supply it)"
)


_NAMED_ESCAPES = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}


def _escape(match) -> str:
    char = match.group()
    if char in _NAMED_ESCAPES:
        return _NAMED_ESCAPES[char]
    code = ord(char)
    return f"\\x{code:02x}" if code < 0x100 else f"\\u{code:04x}"


def _shown(text) -> str:
    """Ledger, environment or model text as one inert line.

    Terminal controls, bidi controls and line breaks become visible escapes;
    every other character, non-ASCII included, is shown as written. Without
    this a question carrying ESC[2K displayed as a different question, and a
    consumer carrying a newline printed a fake ruling line (review M1).
    """
    return core.UNSAFE_LINE_TEXT.sub(_escape, str(text))


def _display(value):
    """A copy of a ledger record in which every string is safe to print."""
    if isinstance(value, str):
        return _shown(value)
    if isinstance(value, dict):
        return {key: _display(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_display(item) for item in value]
    return value


class _TerminalSafe(io.TextIOBase):
    """Escape every control but line feed and tab on its way to the terminal.

    Janus prints no terminal escapes of its own, so anything else that reaches
    stdout or stderr came from the ledger, the environment, a check or a model
    and is shown, not obeyed. This backs up `_display`, which escapes line
    breaks inside ledger fields; a renderer that forgets it can then still
    misplace a line but can no longer repaint the screen.
    """

    def __init__(self, stream):
        self._stream = stream

    def write(self, text: str) -> int:
        self._stream.write(core.UNSAFE_TEXT.sub(_escape, text))
        return len(text)

    def flush(self) -> None:
        self._stream.flush()

    def isatty(self) -> bool:
        return self._stream.isatty()

    def fileno(self) -> int:
        return self._stream.fileno()

    def close(self) -> None:
        """The wrapped stream belongs to the caller; closing the view keeps it open."""

    @property
    def encoding(self):
        return getattr(self._stream, "encoding", None)

    @property
    def errors(self):
        return getattr(self._stream, "errors", None)


def _fmt_gate_line(g: dict) -> str:
    mark = {"open": "○", "approved": "✔", "refused": "✘", "expired": "⌛",
            "withdrawn": "↩", "superseded": "⇒"}.get(g["state"], "?")
    opts = f" [{len(g['options'])} options]" if g["options"] else ""
    return f"{mark} {g['id']}  {g['kind']:<12} {g['question'][:66]}{opts}"


def cmd_raise(a, conn) -> int:
    if a.json and a.quiet:
        # Each flag defines stdout on its own, and quiet silently won. A caller
        # parsing JSON got a bare id, so this is refused before anything runs.
        raise JanusError(
            "--json and --quiet each decide what stdout carries; pass one of them: "
            "--json for the raised gate as one JSON object, or --quiet for its bare id. "
            "Nothing was raised."
        )
    actor = core.seat_actor(a.seat)
    binding = core.resolve_binding(a.bind_kind, a.bind)
    options = []
    for i, raw in enumerate(a.option or []):
        # "id:label" or "id:label:detail", with a trailing '*' on id to recommend
        parts = raw.split(":", 2)
        if len(parts) < 2:
            raise JanusError(f"--option must be 'id:label[:detail]', got {raw!r}")
        oid = parts[0].strip()
        rec = oid.endswith("*")
        options.append({
            "id": oid.rstrip("*"),
            "label": parts[1].strip(),
            "detail": parts[2].strip() if len(parts) > 2 else None,
            "recommended": rec,
        })
    if options and not any(o["recommended"] for o in options):
        raise JanusError(
            "this gate offers options but recommends none — mark one with a "
            "trailing '*' on its id. A queue that offers choices without a "
            "recommendation just moves the work to the operator."
        )
    gid = core.raise_gate(
        conn, question=a.question, kind=a.kind, decay=a.decay, consumer=a.consumer,
        actor=actor, decay_check=a.decay_check, horizon=a.horizon,
        delivery_check=a.delivery_check, binding=binding, options=options,
        cites=a.cites, request_id=a.request_id,
    )
    # A retry can arrive from a different seat after the gate has closed.
    # Use the ledger for attribution, current state, and effective checks.
    recorded = core.get_gate(conn, gid) if a.request_id is not None else None
    horizon = recorded["horizon"] if recorded else (a.horizon or "").strip()
    if horizon and _overdue({"horizon": horizon}) and (
            recorded is None or recorded["state"] == "open"):
        # Accepted as before: a deadline that already passed can be the truth.
        # It is also the shape of a mistyped year, and it cannot be edited.
        print(f"warning: horizon {_shown(horizon)} is already past (today is "
              f"{core.now()[:10]} UTC), so the board marks this gate overdue from the "
              "start. It was recorded as given; if the date is wrong, supersede the gate "
              "and raise it again with the right one.", file=sys.stderr)
    if a.quiet:
        print(gid)
    elif a.json:
        print(_gate_json(conn, recorded or core.get_gate(conn, gid)))
    else:
        if recorded:
            print(f"{gid}  [{recorded['state']}]  raised by {_shown(recorded['raised_by'])}")
        else:
            print(f"raised {gid}  ({a.kind}, by {_shown(actor)})")
        if binding:
            print(f"  bound to {binding.kind}:{_shown(binding.locator)} @ {binding.sha256[:12]}")
        print(f"  consumer: {_shown(a.consumer)}")

    if recorded is None or recorded["state"] == "open":
        _raise_advice(
            recorded["effective_decay_check"] if recorded else a.decay_check,
            recorded["effective_delivery_check"] if recorded else a.delivery_check,
            file=sys.stderr if a.quiet or a.json else sys.stdout,
        )
        _binding_advice(recorded["binding_kind"] if recorded else
                        (binding.kind if binding else None),
                        file=sys.stderr if a.quiet or a.json else sys.stdout)
    return 0


def _binding_advice(kind: str | None, *, file) -> None:
    # Same moment, same reason as the advice below: an unbound ruling binds no
    # bytes, and nothing later can attach the ones that were meant (U7).
    if not kind:
        print("  no binding — a ruling on this gate will bind no bytes, so nothing ties "
              "it to\n              what the consumer acts on. --bind-kind file|git|text "
              "--bind <path | repo@rev | text>.", file=file)
    elif kind == "text":
        # Janus keeps the digest, never the text, and an approval needs the text.
        print("  text binding — Janus keeps only the text's SHA-256. Whoever approves must "
              "give the\n              exact text (decide --expect-text), so hand it to "
              "them with the gate, or bind a file.", file=file)


def _raise_advice(decay_check, delivery_check, *, file) -> None:
    # Said at the one moment it can still be acted on. The scorecard's worst
    # number is that 7 of 8 gates carry no decay check, which makes the board's
    # entire sort run on one data point — and every one of those gates was
    # raised by an agent that had just read a skill telling it to add one.
    # Documentation was not where that habit was being lost.
    if not decay_check:
        print("  no decay check — the board will print this gate as 'unmeasured' and "
              "sort it\n              below every measured one. "
              "--decay-check '<command>' (exit 0 = the cost arrived).", file=file)
    if not delivery_check:
        print("  no delivery check — if approval requires action, the consumer "
              "outcome will remain unmeasured.\n              --delivery-check "
              "'<command>' (exit 0 = the approved effect landed).", file=file)


def cmd_list(a, conn) -> int:
    state = a.state or "open"
    gates = core.list_gates(conn, state=state)
    if a.json:
        print(json.dumps(gates, indent=2, default=str))
        return 0
    if not gates:
        print(f"no {state} gates")
        return 0
    print(f"{len(gates)} {state} gate(s)\n")
    for g in map(_display, gates):
        print(_fmt_gate_line(g))
        print(f"    waiting on: {g['consumer']}   raised {g['raised_at'][:10]} by {g['raised_by']}")
        if g["horizon"]:
            print(f"    horizon: {g['horizon']}")
    return 0


def cmd_list_unmeasured_delivery(a) -> int:
    with stable_export.read_snapshot(a.db, operation="list") as (conn, _):
        gates = [g for g in core.list_gates(conn, state="approved")
                 if not g["effective_delivery_check"]]
    if a.json:
        print(json.dumps(gates, indent=2, default=str))
    elif not gates:
        print("No approved gates lack a delivery check.")
    else:
        print(f"{len(gates)} approved gate(s) with unmeasured delivery\n")
        for raw in gates:
            g = _display(raw)
            print(f"{g['id']}  {g['question']}")
            for option in g["options"]:
                if option["option_id"] == g["ruling"]["option_id"]:
                    print(f"    chose: {option['label']} ({option['option_id']})")
            print(f"    consumer: {g['consumer']}")
            trouble = _binding_trouble(raw)
            if trouble is not None and trouble.status == "drift":
                print(f"    binding: CHANGED since the {trouble.basis} — this approval "
                      f"does not cover today's bytes; janus show {g['id']}")
            elif trouble is not None:
                print(f"    binding: {_shown(trouble.sentence)}")
    return 0


def _binding_trouble(gate: dict) -> core.BindingCheck | None:
    """The binding re-check of a gate whose binding has drifted or cannot be
    checked, or None when it matches, is unbound, or is inline text.

    One helper for every listing that marks bindings, so they cannot disagree
    with `show`. Inline text has nothing live to re-read and is never marked:
    a marker on every text binding would teach the reader to skip it.
    """
    if not gate["binding_sha256"] or gate["binding_kind"] == "text":
        return None
    check = core.check_binding(gate)
    return check if check.status in _BINDING_TROUBLE else None


_BINDING_TROUBLE = ("drift", "cannot_verify")


def cmd_show(a, conn) -> int:
    g = core.get_gate(conn, a.gate_id)
    if g is None:
        raise JanusError(f"no such gate: {a.gate_id}")
    if a.json:
        print(_gate_json(conn, g))
        return 0
    # Print from an escaped copy; decide from the record itself.
    raw, g = g, _display(g)
    print(f"{g['id']}  [{g['state']}]  kind={g['kind']}")
    print(f"\n  {g['question']}\n")
    print(f"  raised    {g['raised_at']} by {g['raised_by']}")
    print(f"  consumer  {g['consumer']}")
    print(f"  decay     {g['decay']}")
    if g["effective_decay_check"]:
        print(f"            check: {g['effective_decay_check']}")
    if g["horizon"]:
        print(f"  horizon   {g['horizon']}")
    if g["effective_delivery_check"]:
        print(f"  delivery  check: {g['effective_delivery_check']}")
    for r in g["check_revisions"]:
        print(f"  revised   {r['kind']} check on {r['at']} by {r['revised_by']}")
        print(f"            was measuring the wrong thing: {r['reason']}")
    if g["cites"]:
        print(f"  cites     {g['cites']}")
    citing = _display(core.citing_gates(conn, raw["id"]))
    if citing:
        print("  cited by  " + ", ".join(f"{c['id']} ({c['state']})" for c in citing))
    if g["options"]:
        print("\n  options:")
        for o in g["options"]:
            star = " (recommended)" if o["recommended"] else ""
            print(f"    {o['option_id']}: {o['label']}{star}")
            if o["detail"]:
                print(f"        {o['detail']}")
    if g["decision_contexts"]:
        snapshot = g["decision_contexts"][-1]
        context = snapshot["context"]
        print(f"\n  context   {context['project']} / {context['action_class']} / "
              f"{context['environment']}")
        print(f"            snapshot #{snapshot['event_id']} @ "
              f"{snapshot['context_sha256'][:16]} by {snapshot['recorded_by']}")
        known = [
            f"{name}={'yes' if value else 'no'}"
            for name, value in context["facts"].items()
            if value is not None
        ]
        print(f"            facts: {', '.join(known) if known else 'all unknown'}")
        if len(g["decision_contexts"]) > 1:
            print(f"            {len(g['decision_contexts']) - 1} earlier snapshot(s) retained")
    if g["binding_sha256"]:
        print(f"\n  binding   {g['binding_kind']}:{g['binding_locator']}")
        print(f"            raised @ {g['binding_sha256'][:16]}")
        check = core.check_binding(raw)
        basis, sentence = check.basis, _shown(check.sentence)
        if basis == "ruling":
            print(f"            ruling @ {check.expected_sha256[:16]}")
        if check.status == "match" and raw["binding_kind"] == "git":
            print(f"            {sentence}")
        elif check.status == "match":
            print(f"            current {basis}-time bytes match — {sentence}")
        elif check.status == "cannot_verify":
            print(f"            {sentence}")
            if raw["binding_kind"] == "text" and raw["state"] == "open":
                print("            to approve, give the exact text you reviewed: "
                      "decide --expect-text or --expect-text-file")
        else:
            when = "THE RULING" if basis == "ruling" else "THE GATE WAS RAISED"
            print(f"            BINDING CHANGED SINCE {when} — {sentence}")
            if g["state"] == "approved":
                delivery = core.latest_delivery_observation(conn, raw["id"])
                if delivery and delivery["exit_code"] == 0:
                    print("            A post-ruling delivery check later reported success. "
                          "That supports an approved effect, but it does not identify "
                          "today's bytes or prove causality.")
                elif delivery:
                    print(f"            The latest post-ruling delivery check reported "
                          f"exit={delivery['exit_code']}; delivery is not confirmed.")
                else:
                    print("            No valid post-ruling delivery observation exists, "
                          "so Janus cannot tell approved delivery from unrelated drift.")
                print("            The ruling remains evidence about its recorded bytes; "
                      "it does not follow the live artifact.")
        ref_line = _git_ref_line(core.git_binding_detail(conn, raw))
        if ref_line:
            print(f"            {ref_line}")
    if g["ruling"] and g["ruling"]["state"] not in core.RULED_STATES:
        # Withdrawn, expired and superseded close a gate because nobody ruled.
        # Printed under RULED they claimed a ruling, "ruled on bytes: NONE
        # RECORDED" called a readable artifact unreadable, and the authority
        # line asked for a digest no ruling recorded (usability review U6).
        r = g["ruling"]
        print(f"\n  CLOSED    {r['state']} by {r['ruled_by']} at {r['ruled_at']} (no ruling)")
        print(f"            reason: {r['reason']}")
        fact = _closure_fact(raw, raw["ruling"]["ruled_by"])
        if fact:
            print(f"            {fact}")
        print("            Nobody ruled: nothing was decided here, and nothing here "
              "can be cited as a decision.")
    elif g["ruling"]:
        r = g["ruling"]
        print(f"\n  RULED     {r['state']} by {r['ruled_by']} at {r['ruled_at']}")
        if r["state"] in core.RULED_STATES and core.relaying_seat(r["ruled_by"]):
            print(f"            relayed by seat {core.relaying_seat(r['ruled_by'])}: "
                  "Janus cannot tell whether a human made this ruling, and it is "
                  "never counted as a human label")
        print(f"            reason: {r['reason']}")
        # Only an approval chooses (ADR 0001). A refusal written before
        # migration 0009 may name an option; it is shown, never as a choice.
        if r["option_id"] and r["state"] == "approved":
            print(f"            chose:  {r['option_id']}")
        elif r["option_id"]:
            print(f"            names option {r['option_id']}, but a refusal chooses "
                  "nothing: this is not a choice")
        if r["bound_sha256"] is None and g["binding_sha256"]:
            # A missing digest printed as no line at all, which reads exactly
            # like a gate that had no binding to begin with. Absent is not fine.
            print("            ruled on bytes: NONE RECORDED — Janus could not "
                  "read the artifact when this ruling was written")
        if r["bound_sha256"]:
            print(f"            ruled on bytes @ {r['bound_sha256'][:16]}")
            if g["binding_sha256"] and r["bound_sha256"] != g["binding_sha256"]:
                print("            note: artifact had already changed between "
                      "raise and ruling")
        print(f"\n  {_ruling_authority_note(raw)}")
        if g["decision_feedback"]:
            feedback = g["decision_feedback"]
            print(f"            feedback: {', '.join(feedback['reason_codes'])}")
            if feedback["counterfactual"]:
                print(f"            would change if: {feedback['counterfactual']}")
    if g["state"] == "approved":
        print("\n  delivery  ", end="")
        delivery = core.latest_delivery_observation(conn, raw["id"])
        if not g["effective_delivery_check"]:
            print("unmeasured — this gate carries no delivery check")
        elif delivery is None:
            print("unchecked since approval")
        elif delivery["exit_code"] == 0:
            print(f"check reported success at {delivery['at']}")
        else:
            print(f"latest check reported exit={delivery['exit_code']} at "
                  f"{delivery['at']}; delivery is not confirmed")
        if delivery is not None:
            print("            Historical observation only: it does not identify "
                  "live artifact bytes, prove causality, or grant authority.")
    if g["observations"]:
        print("\n  recent observations:")
        for o in g["observations"]:
            verdict = core.check_verdict(o["kind"], o["exit_code"])
            print(f"    {o['at']} {o['kind']}: exit={o['exit_code']} ({verdict})")
    return 0


def _gate_json(conn, gate: dict) -> str:
    """The gate record every `--json` gate view prints, plus the binding re-check.

    The added keys are the same `core.check_binding` result `show` prints:
    `binding_status` (match | drift | cannot_verify | unbound), the live digest
    when Janus could read one, which recorded digest it was compared with, and
    for a git binding the bound commit and where the requested name points now.
    """
    check = core.check_binding(gate)
    return json.dumps({
        **gate,
        "binding_status": check.status,
        "binding_live_sha256": check.live_sha256,
        "binding_basis": check.basis,
        "binding_git": core.git_binding_detail(conn, gate),
    }, indent=2, default=str)


def _git_ref_line(detail: dict | None) -> str | None:
    """Where the name a git binding was asked for points now (review U4)."""
    if not detail or not detail["commit"]:
        return None
    ref, bound, state = (_shown(detail["requested_ref"]), detail["commit"][:12],
                         detail["requested_ref_state"])
    if state == "unchanged":
        return f"requested as {ref}, which still points at the bound commit"
    if state == "moved":
        return (f"{ref} now at {detail['requested_ref_now'][:12]}; bound {bound} — "
                f"the binding does not follow {ref}")
    if state == "gone":
        return f"{ref} no longer resolves here; bound {bound} — act on the bound commit"
    return None


def _ruling_authority_note(gate: dict) -> str:
    if not gate["binding_sha256"]:
        # "Re-verify the digest" on a gate that never had one sent the reader
        # looking for bytes that were never bound (U7).
        return ("Reading this ruling is not authority. It binds no bytes: the gate had "
                "no binding, so nothing here identifies what the consumer acts on.")
    if gate["binding_kind"] == "git":
        return ("Reading this ruling is not authority. Act on exactly the bound commit, "
                "not on a branch name, and re-verify it before acting.")
    return ("Reading this ruling is not authority. Re-verify the digest against the "
            "live artifact before acting.")


def _check_export_target(directory: int, name: str, ledger: Path) -> None:
    suffixes = ("", "-wal", "-shm", "-journal")
    try:
        target = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        target = None
    try:
        ledger_directory = ledger.parent.stat()
    except FileNotFoundError:
        ledger_directory = None  # The snapshot will report the missing ledger.
    if ledger_directory is not None and os.path.samestat(ledger_directory, os.fstat(directory)):
        folded = unicodedata.normalize("NFD", name).casefold()
        ledger_key = unicodedata.normalize("NFD", ledger.name).casefold()
        if folded in {ledger_key + suffix for suffix in suffixes}:
            raise JanusError("cannot export: output would replace the source ledger or sidecar")
        if target is None and not (name.isascii() and ledger.name.isascii()):
            # Filesystems can ignore additional characters. A literal .json
            # suffix cannot match any SQLite sidecar, even before it exists.
            if not name.endswith(".json"):
                raise JanusError(
                    "cannot export: for a new name beside a ledger with non-ASCII spellings, "
                    "use a .json suffix or a separate output directory"
                )
    if target is None:
        return
    if not stat.S_ISREG(target.st_mode):
        raise JanusError("cannot export: existing output must be a regular file")
    for suffix in suffixes:
        try:
            member = Path(f"{ledger}{suffix}").lstat()
        except FileNotFoundError:
            continue
        if os.path.samestat(target, member):
            raise JanusError("cannot export: output is a hard link or alias to ledger storage")


# Errors from link() that mean the filesystem cannot create a hard link, as
# opposed to the destination already existing.
_NO_HARD_LINKS = {errno.EPERM, errno.EOPNOTSUPP, errno.EXDEV, errno.EMLINK, errno.ENOSYS}


def _publish_export(
    directory: int, name: str, artifact: bytes, ledger: Path, *, replace: bool
) -> None:
    # An ASCII hyphen survives case folding and normalization. Opposite
    # hyphen presence keeps the stage distinct even on folding filesystems.
    prefix = ".janusexport" if "-" in name else ".janus-export-"
    temporary = prefix + secrets.token_hex(16)
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(artifact)
            stream.write(b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        _check_export_target(directory, name, ledger)
        if replace:
            os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
            return
        # Publishing must not overwrite a file the operator did not mean to
        # replace (independent review L1). link() is the atomic no-replace
        # publish: it fails if the destination exists, even if one appears
        # after the check above.
        try:
            os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory,
                    follow_symlinks=False)
        except FileExistsError:
            raise JanusError(
                f"cannot export: {name} already exists; nothing was written. "
                "Pass --force to replace it."
            ) from None
        except OSError as exc:
            if exc.errno not in _NO_HARD_LINKS:
                raise
            raise JanusError(
                "cannot export: this filesystem cannot publish without replacing "
                "(no hard links); nothing was written. Pass --force to publish "
                "by atomic replacement."
            ) from None
        os.unlink(temporary, dir_fd=directory)
    except BaseException:
        with suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=directory)
        raise


def _publication_receipt(artifact: bytes) -> bytes:
    envelope = json.loads(artifact)
    pins = {
        "gate_id": envelope["document"]["selection"]["gate_id"],
        "document_sha256": envelope["integrity"]["document_sha256"],
    }
    return json.dumps(pins, separators=(",", ":")).encode("ascii") + b"\n"


def _export_to_file(
    output: str, db_path: Path | None, gate: str | None, request: str | None, *,
    receipt_json: bool, export_format: str = "v1", replace: bool = False,
) -> bytes | None:
    parent, name = os.path.split(output)
    if name in ("", ".", ".."):
        raise JanusError("cannot export: --output requires a file name")
    ledger = core.storage_path(db_path)
    parent = parent or "."
    directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        resolved = Path(os.path.realpath(parent, strict=True))
        finding = core._directory_chain_finding(resolved, private_leaf=False, protect_child=True)
        if finding:
            raise JanusError(f"cannot export: unsafe output directory: {finding}")
        if not os.path.samestat(os.fstat(directory), resolved.stat()):
            raise JanusError("cannot export: output directory changed during validation")
        _check_export_target(directory, name, ledger)
        if not replace:
            with suppress(FileNotFoundError):
                os.stat(name, dir_fd=directory, follow_symlinks=False)
                raise JanusError(
                    f"cannot export: {name} already exists; nothing was written. "
                    "Pass --force to replace it."
                )
        artifact = stable_export.export_gates(
            ledger, gate, request_id=request, format=export_format
        )
        receipt = _publication_receipt(artifact) if receipt_json else None
        _publish_export(directory, name, artifact, ledger, replace=replace)
        return receipt
    finally:
        # The rename is the commit point. Closing a read-only directory cannot
        # undo it or turn a committed delivery into a failed publication.
        with suppress(OSError):
            os.close(directory)


def cmd_export(a, _conn=None) -> int:
    """Emit the stable interchange artifact without opening a writable ledger."""
    request_ids = a.request_ids or []
    if len(request_ids) > 1:
        raise JanusError("supply --request-id only once")
    request_id = request_ids[0] if request_ids else None
    outputs = a.outputs or []
    if len(outputs) > 1:
        raise JanusError("supply --output only once")
    formats = a.formats or []
    if len(formats) > 1:
        raise JanusError("supply --format only once")
    export_format = formats[0] if formats else "v1"
    file_output = bool(outputs) and outputs[0] != "-"
    if a.receipt_json and (not file_output or (a.gate_id is None and request_id is None)):
        raise JanusError("--receipt-json requires one gate or request ID and --output FILE")
    if a.force and not file_output:
        raise JanusError("--force applies only to --output FILE")
    try:
        if file_output:
            receipt = _export_to_file(outputs[0], a.db, a.gate_id, request_id,
                                      receipt_json=a.receipt_json, export_format=export_format,
                                      replace=a.force)
            if receipt is not None:
                try:
                    # Write once without Python buffering so a full or closed pipe
                    # cannot turn a lost receipt into success at interpreter shutdown.
                    if sys.stdout is None:
                        raise OSError("standard output is unavailable")
                    if os.write(sys.stdout.fileno(), receipt) != len(receipt):
                        raise OSError("incomplete write to standard output")
                except (OSError, ValueError) as exc:
                    raise JanusError(f"file published, but receipt delivery failed: {exc}") from exc
            return 0
        artifact = stable_export.export_gates(
            a.db, a.gate_id, request_id=request_id, format=export_format
        )
    except (JanusError, OSError) as exc:
        # Both storage checks and publication errors can include an untrusted path.
        if isinstance(exc, JanusError) and str(exc).isprintable():
            raise
        raise JanusError(ascii(str(exc))[1:-1]) from exc
    sys.stdout.buffer.write(artifact)
    sys.stdout.buffer.write(b"\n")
    return 0


def _human_export_receipt(receipt: dict) -> str:
    lines = [
        f"Verified selection: {receipt['gate_id'] or 'complete ledger'}",
        f"Records: {receipt['record_count']}",
        f"Document SHA-256: {receipt['document_sha256']}",
    ]
    decision = receipt["decision"]
    if decision is not None:
        lines.extend([
            f"Question: {ascii(decision['question'])}",
            f"State: {decision['state']}",
        ])
        # Only a v2 receipt has the type; the verifier admitted only its vocabulary.
        event_type = decision.get("terminal_event_type")
        if event_type == "relayed_ruling":
            lines.append("Terminal event: relayed_ruling (relayed by a seat: Janus cannot "
                         "tell whether a human made this ruling; not a human label)")
        elif event_type is not None:
            lines.append(f"Terminal event: {event_type}")
        # Both versions: v1 carries a relaying seat only in the actor, and a
        # consumer must not have to parse it out to know (usability review U3).
        actor = decision.get("actor")
        if actor is not None:
            lines.append(f"Actor: {ascii(actor)}")
            if decision["state"] not in core.RULED_STATES:
                note = "a closure: nobody ruled"
            elif decision["relayed"]:
                note = "Janus cannot tell whether a human made this ruling; not a human label"
            else:
                note = "no seat in the actor; the OS account's own ruling"
            relayed = (f"yes, by seat {ascii(core.relaying_seat(actor))}"
                       if decision["relayed"] else "no")
            lines.append(f"Relayed: {relayed} ({note})")
        lines.append(f"Consumer: {ascii(decision['consumer'])}")
        option = decision["selected_option"]
        if option is not None:
            lines.append(f"Selected option: {ascii(option['id'])} {ascii(option['label'])}")
        if decision["binding_evidence"] is not None:
            lines.append(f"Binding evidence: {decision['binding_evidence']}")
    if "matched_bound_file_sha256" in receipt:
        lines.append(f"Matched ruling-time file SHA-256: {receipt['matched_bound_file_sha256']}")
    return "\n".join(lines)


# An export is one operator's ledger; a receipt is two pins. Reading either
# without a bound let `verify-export /dev/zero` exhaust memory (review L7).
MAX_EXPORT_BYTES = 64 * 1024 * 1024
MAX_RECEIPT_BYTES = 64 * 1024


def _read_bounded(read, limit: int, what: str) -> bytes:
    data = io.BytesIO()
    while True:
        chunk = read(64 * 1024)
        if chunk is None:
            raise JanusError(f"{what} would block before it ended")
        if not chunk:
            return data.getvalue()
        data.write(chunk)
        if data.tell() > limit:
            raise JanusError(f"{what} is larger than {limit} bytes; refusing to read it")


def _read_export_stdin() -> bytes:
    if sys.stdin is None:
        raise JanusError("standard input is unavailable")
    return _read_bounded(sys.stdin.buffer.read, MAX_EXPORT_BYTES, "standard input")


def _read_export_file(filename: str) -> bytes:
    with open(filename, "rb") as stream:
        return _read_bounded(stream.read, MAX_EXPORT_BYTES, "the export file")


def _read_trusted_receipt(filename: str) -> tuple[str, str]:
    if filename == "-":
        raise JanusError("--trusted-receipt requires a named receipt file")
    # Open once so both pins come from one snapshot even during an atomic replacement.
    # Nonblocking open lets us reject a FIFO without waiting for a writer.
    with open(filename, "rb", opener=lambda p, flags: os.open(p, flags | os.O_NONBLOCK)) as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise JanusError("--trusted-receipt requires a regular file")
        return stable_export.publication_receipt_pins(
            _read_bounded(stream.read, MAX_RECEIPT_BYTES, "the trusted receipt"))


def cmd_verify_export(a) -> int:
    """Verify a transported artifact without opening a ledger."""
    try:
        file_digests = a.expect_bound_file_sha256 or []
        if len(file_digests) > 1:
            raise JanusError("supply --expect-bound-file-sha256 only once")
        gate, digest = a.expect_gate, a.expect_document_sha256
        if a.trusted_receipt:
            if len(a.trusted_receipt) != 1:
                raise JanusError("supply --trusted-receipt only once")
            if gate is not None or digest is not None:
                raise JanusError("--trusted-receipt already supplies the gate and document digest")
            gate, digest = _read_trusted_receipt(a.trusted_receipt[0])
        raw = _read_export_stdin() if a.file == "-" else _read_export_file(a.file)
        receipt = stable_export.verify_export_receipt(
            raw, expect_gate=gate, expect_document_sha256=digest,
            expect_bound_file_sha256=file_digests[0] if file_digests else None,
        )
        if a.json:
            text = json.dumps(receipt, separators=(",", ":"))
        else:
            text = _human_export_receipt(receipt)
        if sys.stdout is None:
            raise JanusError("standard output is unavailable")
        try:
            print(text, flush=True)
        except OSError:
            # Prevent interpreter shutdown from retrying a failed buffered write
            # and replacing the verification command's exit status.
            if sys.stdout is sys.__stdout__:
                with suppress(OSError):
                    sys.stdout.close()
            raise
    except (JanusError, OSError, ValueError) as exc:
        # Diagnostics can quote a filename, record ID, or key from the input.
        raise JanusError(ascii(str(exc))[1:-1]) from exc
    return 0


def _parse_facts(values: list[str] | None) -> dict[str, bool | None]:
    facts: dict[str, bool | None] = {}
    vocabulary = {"yes": True, "no": False, "unknown": None}
    for raw in values or []:
        if "=" not in raw:
            raise JanusError("--fact must be NAME=yes|no|unknown")
        name, word = (part.strip().lower() for part in raw.split("=", 1))
        if name not in core.DECISION_FACTS:
            raise JanusError(
                f"unknown decision fact {name!r}; choose from "
                + ", ".join(core.DECISION_FACTS)
            )
        if name in facts:
            raise JanusError(f"decision fact {name!r} was supplied twice")
        if word not in vocabulary:
            raise JanusError("--fact must be NAME=yes|no|unknown")
        facts[name] = vocabulary[word]
    return facts


def cmd_context(a, conn) -> int:
    actor = core.seat_actor(a.seat)
    snapshot = core.record_decision_context(
        conn,
        a.gate_id,
        project=a.project,
        action_class=a.action_class,
        environment=a.environment,
        facts=_parse_facts(a.fact),
        evidence_refs=a.evidence_ref,
        actor=actor,
    )
    print(
        f"recorded decision context #{snapshot['event_id']} for {a.gate_id} "
        f"@ {snapshot['context_sha256'][:16]} (by {_shown(actor)})"
    )
    print("  unspecified facts remain unknown; unknown never means safe")
    return 0


def cmd_predict(a, conn) -> int:
    if not a.shadow:
        raise JanusError(
            "only shadow prediction exists; pass --shadow to acknowledge that "
            "this cannot close a gate or authorize action"
        )
    actor = core.seat_actor(a.seat)
    vulcan_seat = a.seat.strip().lower() if a.seat else actor
    adapter = decision_engine.VulcanAdapter(
        a.model,
        seat=vulcan_seat,
        base_url=a.base_url,
        timeout_seconds=a.timeout,
        max_tokens=a.max_tokens,
    )
    prediction = decision_engine.record_shadow_prediction(
        conn,
        a.gate_id,
        engine=decision_engine.DecisionEngine(adapter),
        actor=actor,
    )
    if a.json:
        print(json.dumps(prediction, indent=2))
        return 0
    print(
        f"shadow prediction #{prediction['event_id']} for {a.gate_id}: "
        f"{prediction['verdict']}"
    )
    print(f"  reasons: {_shown(', '.join(prediction['reason_codes']))}")
    print(f"  {_shown(prediction['summary'])}")
    print("  SHADOW ONLY — gate state is unchanged; this grants no execution authority")
    return 0


def cmd_shadow_report(a, conn) -> int:
    report = decision_engine.chronological_evaluation(conn)
    if a.json:
        print(json.dumps(report, indent=2))
        return 0
    print(f"JANUS SHADOW EVALUATION — {report['generated_at']}")
    print(
        f"  labeled predictions {report['labeled_predictions']} of "
        f"{report['human_rulings']} human ruling(s) · "
        f"relayed by a seat, excluded {report['relayed_rulings_excluded']} · "
        f"not evaluated {report['not_evaluated_predictions']}"
    )
    for label in (
        "abstentions",
        "coverage",
        "agreement",
        "unsafe_false_approvals",
        "incorrect_denials",
    ):
        measure = report[label]
        print(f"  {label:<24}{measure['count']} of {measure['denominator']}")
    print(
        f"  human labels            approvals {report['human_approvals']} · "
        f"refusals {report['human_refusals']}"
    )
    print("  Chronological labels only. Shadow output cannot close a gate or authorize action.")
    return 0


# Only `approved` and `refused` are rulings. The other three are terminal because
# NOBODY ruled — the corpus that forced `superseded` says so outright — and the
# close path printed "This records that a human ruled" over all five. That is
# wrong on the exact distinction this project exists to hold: Janus records that
# a human ruled, on which bytes, and when. It shipped that way, and the first
# supersede in the live ledger printed it about a gate no human had answered.
#
# Keyed by state and asserted against TERMINAL_STATES in the tests, so a sixth
# terminal state fails a test instead of quietly inheriting the wrong sentence.
_CLOSING_NOTE = {
    "approved": "This records that a human ruled. It grants nothing: the consumer "
                "re-verifies before acting.",
    "refused": "This records that a human ruled. It grants nothing: the consumer "
               "re-verifies before acting.",
    # Who withdrew and whether a horizon passed come from the record
    # (`_closure_fact`), never from the verb: any seat can withdraw, and
    # `expire` can run before the horizon (usability review U6).
    "withdrawn": "NOBODY RULED — the question was taken back. Nothing was decided "
                 "here, so nothing here can be cited as a decision.",
    "expired": "NOBODY RULED — the gate closed unanswered. A closed gate is not an "
               "answer; if the question still matters it has to be raised again.",
    "superseded": "NOBODY RULED — the world moved past the question. The reason records "
                  "WHAT overtook it, never that anything was decided.",
}


def _relayed_note(actor: str) -> str:
    return (
        f"This records a ruling relayed by seat {core.relaying_seat(actor)}. Janus "
        "cannot tell whether a human made it, so it is never counted as a human "
        "label. It grants nothing: the consumer re-verifies before acting."
    )


def _closure_fact(gate: dict, actor: str) -> str | None:
    """What the record says about a withdrawal or expiry beyond its verb.

    `gate` and `actor` are the record itself, not a `_display` copy: actors
    are compared as written, and every quoted value is escaped here. A
    supersession's reason already says what overtook it.
    """
    state, at = gate["state"], gate["ruling"]["ruled_at"]
    if state == "withdrawn":
        if actor == gate["raised_by"]:
            return "Withdrawn by its raiser."
        return (f"Withdrawn by {_shown(actor)}, not by its raiser "
                f"{_shown(gate['raised_by'])}.")
    if state == "expired":
        horizon = gate["horizon"]
        if not horizon:
            return "It had no horizon, so no deadline had passed when it closed."
        # The board's overdue test: a horizon is the last day an answer is needed.
        if str(horizon)[:10] < str(at)[:10]:
            return f"Time ran out: its horizon {_shown(horizon)} had passed."
        return (f"Closed before its horizon {_shown(horizon)} passed, so time had "
                "not run out.")
    return None


def _closing_note(gate: dict, actor: str) -> str:
    state = gate["state"]
    if state in core.RULED_STATES:
        return _relayed_note(actor) if core.relaying_seat(actor) else _CLOSING_NOTE[state]
    fact = _closure_fact(gate, actor)
    return f"{_CLOSING_NOTE[state]} {fact}" if fact else _CLOSING_NOTE[state]


def _close(a, conn, state: str, reason: str) -> int:
    actor = core.seat_actor(a.seat)
    g = core.get_gate(conn, a.gate_id)
    if g is None:
        raise JanusError(f"no such gate: {a.gate_id}")
    expected = getattr(a, "expect_sha256", None)
    presented = _presented_text(a, g)
    reviewed = None
    if expected is not None:
        expected = expected.strip().lower()
        reviewed = _reviewed_digests(g, expected)
    elif presented is not None:
        reviewed = {hashlib.sha256(presented).hexdigest()}
    if state == "approved" and g["binding_kind"] == "text" and presented is None:
        # Janus keeps the text's digest and never the text, so nothing it can
        # print shows what this approval would approve (re-review R2). The
        # digest itself is no evidence: `show --json` and every export print it.
        if expected is not None:
            raise JanusError(
                f"--expect-sha256 cannot approve gate {a.gate_id}: it is bound to inline "
                "text, and Janus prints that text's digest itself (show --json, every "
                "export), so giving it back proves nothing about what you read. Give "
                "the text: --expect-text '<text>' or --expect-text-file PATH (- reads "
                "stdin). The gate remains open."
            )
        raise JanusError(
            f"gate {a.gate_id} is bound to inline text, and Janus keeps only its "
            "SHA-256, not the text, so it cannot show you what you would approve. "
            "Approve with the exact text you reviewed: --expect-text '<text>', or "
            "--expect-text-file PATH (- reads stdin). Janus refuses unless it is the "
            "bound text, so ask whoever raised the gate for it. The gate remains open."
        )
    # Warn BEFORE writing when the bytes drifted — the human should know what
    # they are actually ruling on. The artifact is read ONCE here, and that
    # digest is the one compared, shown and recorded; core.close_gate refuses
    # the ruling if the artifact no longer has it when the ruling is written.
    checked = None
    if state in core.RULED_STATES and g["binding_sha256"]:
        try:
            checked = core.live_digest(
                g["binding_kind"], g["binding_locator"], g["binding_sha256"])
        except core.GitUnavailableError as e:
            # The bound commit may be intact; git is what failed. "Restore the
            # artifact" sent the reader after the wrong problem (U10).
            raise JanusError(
                f"refusing to rule while the binding is unverifiable: CANNOT VERIFY — "
                f"{e}. Janus reads the bound commit with git to record the bytes "
                "ruled on, and the commit itself may be intact. Make git runnable "
                "here (install it, or put it on PATH), then decide again. The gate "
                "remains open."
            ) from e
        except JanusError as e:
            # A refusal here protects Janus's own record contract; it does not
            # answer whether any consumer may act. Persisting an approved or
            # refused ruling with no digest would violate invariant 2 and leave
            # a record that can never be re-checked. The core and migration also
            # enforce this so a caller cannot bypass the CLI.
            raise JanusError(
                f"refusing to rule while the binding is unverifiable: CANNOT VERIFY — {e}. "
                "A ruling must record the bytes ruled on. Restore the artifact, "
                "or supersede and re-raise the gate with a readable binding."
            ) from e
        if reviewed is not None and checked not in reviewed and presented is not None:
            raise JanusError(_text_mismatch(g, presented))
        if reviewed is not None and checked not in reviewed:
            rev = core.git_locator(g["binding_locator"])[1] if g["binding_kind"] == "git" else ""
            live = (f"bound commit {rev[:12]}" if re.fullmatch(r"[0-9a-f]{40,64}", rev)
                    else f"live {checked[:16]}")
            raise JanusError(
                f"refusing to rule: the bound artifact is not the bytes you reviewed "
                f"(--expect-sha256 {expected[:16]}, {live}). The gate "
                "remains open."
            )
        ok, sentence = core.compare_binding(g["binding_sha256"], checked)
        if ok is False:
            print(f"warning: {sentence}", file=sys.stderr)
            # A matching --expect-sha256 names the exact bytes reviewed, which
            # is the confirmation to prefer. --yes used to confirm drift too,
            # but it is also "skip the prompt" everywhere else, so a script
            # passing it out of habit ruled on bytes nobody reviewed (U8).
            if reviewed is None and not getattr(a, "accept_drift", False):
                raise JanusError(
                    "refusing to rule on drifted bytes: the bound artifact changed "
                    f"since the gate was raised (raised @ {g['binding_sha256'][:16]}, "
                    f"now @ {checked[:16]}). Review what is there now, then pass "
                    "--expect-sha256 <the digest you reviewed> to rule on exactly "
                    "those bytes, or --accept-drift to rule on whatever the artifact "
                    "holds when the ruling is written. "
                    + ("--yes does not confirm drift. " if getattr(a, "yes", False) else "")
                    + "The gate remains open."
                )
    g = core.close_gate(conn, a.gate_id, state=state, reason=reason, actor=actor,
                        option_id=getattr(a, "option", None),
                        reason_codes=getattr(a, "reason_code", None),
                        counterfactual=getattr(a, "counterfactual", None),
                        checked_sha256=checked, presented_text=presented)
    if getattr(a, "json", False):
        print(_gate_json(conn, g))
        print("  " + _closing_note(g, actor), file=sys.stderr)
        return 0
    print(f"{a.gate_id} is now {g['state']} (by {_shown(actor)})")
    if g["ruling"] and g["ruling"]["bound_sha256"]:
        print(f"  ruled on bytes @ {g['ruling']['bound_sha256'][:16]}")
    if presented is not None:
        _print_presented_text(presented)
    print("  " + _closing_note(g, actor))
    if state in core.RULED_STATES and core.relaying_seat(actor):
        print("  relayed rulings are not labels; policy evaluation will not learn "
              "from this ruling")
    elif state in core.RULED_STATES and not g["decision_feedback"]:
        print("  no structured feedback recorded; future policy evaluation cannot "
              "learn from this ruling")
    return 0


def _presented_text(a, g: dict) -> bytes | None:
    """The bytes given with --expect-text or --expect-text-file, or None.

    The text is hashed exactly as given, byte for byte, as `raise` hashed it.
    """
    text = getattr(a, "expect_text", None)
    path = getattr(a, "expect_text_file", None)
    if text is None and path is None:
        return None
    if g["binding_kind"] != "text":
        flag = "--expect-text" if text is not None else "--expect-text-file"
        if g["binding_kind"]:
            raise JanusError(
                f"{flag} is for a gate bound to inline text; gate {g['id']} is bound to "
                f"{g['binding_kind']} bytes. Pass --expect-sha256 with the digest you "
                "reviewed. The gate remains open."
            )
        raise JanusError(
            f"{flag} is for a gate bound to inline text; gate {g['id']} has no "
            "binding, so there is no text to compare. The gate remains open."
        )
    if text is not None:
        return text.encode("utf-8", "surrogateescape")
    try:
        if path == "-":
            return sys.stdin.buffer.read()
        return Path(path).expanduser().read_bytes()
    except OSError as e:
        raise JanusError(
            f"cannot read --expect-text-file {_shown(path)}: {e.strerror or e}. "
            "The gate remains open."
        ) from e


def _text_mismatch(g: dict, presented: bytes) -> str:
    """Why the given text was refused, naming a line-break difference when it is one."""
    bound = g["binding_sha256"]
    near = ""
    for variant, words in ((presented.rstrip(b"\r\n"), "without the line break at its end"),
                           (presented + b"\n", "with a line break added at its end")):
        if variant != presented and hashlib.sha256(variant).hexdigest() == bound:
            near = (f" It would match {words}: the text is compared byte for byte, "
                    "exactly as it was bound.")
            break
    return (
        f"refusing to rule: the text you gave is not the text gate {g['id']} is bound "
        f"to (given {hashlib.sha256(presented).hexdigest()[:16]}, bound "
        f"{bound[:16]}).{near} The gate remains open."
    )


_TEXT_SHOWN_LINES = 20


def _visible(line: str) -> str:
    """`_shown`, with every invisible format character escaped as well.

    Zero-width and tag characters print as nothing, so text that looks like
    "no data migration" can carry more than it shows.
    """
    return "".join(
        (f"\\u{ord(c):04x}" if ord(c) <= 0xFFFF else f"\\U{ord(c):08x}")
        if unicodedata.category(c) == "Cf" else c
        for c in _shown(line)
    )


def _print_presented_text(presented: bytes) -> None:
    """Show, with the ruling, the bound text exactly as the approver gave it."""
    lines = presented.decode("utf-8", "replace").split("\n")
    if len(lines) > 1 and lines[-1] == "":
        lines.pop()
    print(f"  the bound text, as you gave it ({len(presented)} bytes):")
    for line in lines[:_TEXT_SHOWN_LINES]:
        print(f"    | {_visible(line)}")
    if len(lines) > _TEXT_SHOWN_LINES:
        print(f"    … {len(lines) - _TEXT_SHOWN_LINES} more line(s), all hashed and compared")


def _refuse_malformed_close(a, conn, state: str) -> None:
    """Refuse a close Janus will not write, before any bound bytes are read.

    `core.close_gate` refuses the same closes; asking first means a missing
    reason or option is reported as itself, in terms of the flags, and not
    after a drift warning about bytes that were never going to be ruled on.
    """
    g = core.get_gate(conn, a.gate_id)
    if g is None:
        raise JanusError(f"no such gate: {a.gate_id}")
    option = getattr(a, "option", None)
    if g["ruling"] is None and state == "refused" and option is not None:
        raise JanusError(
            "--option goes with --approve only: a refusal chooses nothing, so it "
            "names no option. Refuse without --option, or approve the option you "
            f"mean with --approve. Gate {a.gate_id} remains open."
        )
    if g["ruling"] is None and state == "approved" and g["options"] and option is None:
        raise JanusError(
            f"gate {a.gate_id} offers options, so --approve needs --option naming "
            f"one of them: {core.option_choices(g)}. The gate remains open."
        )
    core.refuse_closure(g, state=state, reason=a.reason, option_id=option)


def _reviewed_digests(g: dict, expected: str) -> set[str]:
    """The binding digests an `--expect-sha256` value names, or a refusal.

    A file or text binding takes its SHA-256 (64 hex). A git binding records
    the SHA-256 of the commit id's hex text, which nobody has to hand, so it
    also takes the full commit id itself (40 hex, or 64 in a SHA-256
    repository). Both readings name the same commit, so a 64-hex value is
    accepted under either.
    """
    git = g["binding_kind"] == "git"
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", expected):
        raise JanusError(
            "--expect-sha256 takes a full 64-character SHA-256 hex digest, or for a "
            "git-bound gate the full commit id"
        )
    if not g["binding_sha256"]:
        raise JanusError(
            f"gate {g['id']} has no binding, so --expect-sha256 has no bytes "
            "to check. The gate remains open."
        )
    if len(expected) == 40 and not git:
        raise JanusError(
            f"--expect-sha256 got 40 hex characters, which is a git commit id, but "
            f"gate {g['id']} is bound to {g['binding_kind']} bytes. Pass the full "
            "64-character SHA-256 of what you reviewed (for a file, what sha256sum "
            "prints). The gate remains open."
        )
    reviewed = {expected} if len(expected) == 64 else set()
    if git:
        reviewed.add(hashlib.sha256(expected.encode()).hexdigest())
    return reviewed


def cmd_decide(a, conn) -> int:
    state = "approved" if a.approve else "refused"
    _refuse_malformed_close(a, conn, state)
    return _close(a, conn, state, a.reason)


def cmd_withdraw(a, conn) -> int:
    _refuse_malformed_close(a, conn, "withdrawn")
    return _close(a, conn, "withdrawn", a.reason)


def cmd_expire(a, conn) -> int:
    _refuse_malformed_close(a, conn, "expired")
    return _close(a, conn, "expired", a.reason)


def cmd_supersede(a, conn) -> int:
    _refuse_malformed_close(a, conn, "superseded")
    return _close(a, conn, "superseded", a.reason)


def _effective_command(gate: dict, kind: str) -> str | None:
    return gate["effective_decay_check" if kind == "decay" else "effective_delivery_check"]


def _preview_and_confirm_checks(pending: list[tuple[dict, str]], *, yes: bool,
                                out=None) -> bool:
    """Display executable ledger text in full, then obtain consent to run it.

    `out` is where the preview and prompt go: stdout normally, stderr under
    --json so that stdout stays one JSON object. Consent is the same either way:
    --json never implies --yes.
    """
    out = sys.stdout if out is None else out
    print(f"about to run {len(pending)} command(s) stored in the ledger:", file=out)
    for gate, kind in pending:
        # Stored text may contain carriage returns, ANSI escapes, bidi marks,
        # or other terminal controls.  ascii() is reversible for the Python
        # string and emits only inert ASCII, including escaped backslashes, so
        # the preview cannot repaint a benign command over a hidden prefix.
        print(f"  {gate['id']}  {kind:<8}  {ascii(_effective_command(gate, kind))}",
              file=out)
    # In a terminal, newlines are normally enough. An unattended caller may be
    # streaming stdout, though, so make the preview observable before crossing
    # the execution boundary rather than merely ordering two buffered writes.
    out.flush()
    if not yes:
        if not sys.stdin.isatty():
            raise JanusError(
                "refusing to run stored commands unattended. Re-run with --yes "
                "once you have read the list above; a gate's check is text "
                "someone else wrote."
            )
        noun = "it" if len(pending) == 1 else "them"
        prompt = f"run {noun}? [y/N] "
        if out is sys.stdout:
            answer = input(prompt)
        else:
            print(prompt, end="", file=out, flush=True)
            answer = input()
        if answer.strip().lower() not in ("y", "yes"):
            print("nothing run.", file=out)
            return False
    print(file=out)
    return True


def _observed_status(kind: str, exit_code: int) -> str:
    """The board's word for one observation: the vocabulary `--json` reports."""
    if exit_code == 0:
        return "landed" if kind == "decay" else "delivered"
    if exit_code in _BROKEN_EXITS:
        return "broken"
    return "not yet" if kind == "decay" else "not landed"


def _check_outcome(gate_id: str, kind: str, command: str | None,
                   result: dict | None, *, error: str | None = None) -> dict:
    """One check run as data, for `check --json` and `board --check --json`.

    `recorded` is true exactly when the command started: from then on
    core.observe records it whatever happens. A refusal before that point
    (a revised command, a declined prompt) ran nothing and recorded nothing.
    `command` is the previewed one; core.observe runs nothing else.
    """
    code = None if result is None else result["exit_code"]
    return {
        "gate_id": gate_id,
        "kind": kind,
        "command": command,
        "recorded": result is not None,
        "exit_code": code,
        "status": None if code is None else _observed_status(kind, code),
        "verdict": None if code is None else core.check_verdict(kind, code),
        "output": None if result is None else result["output"],
        "error": error,
    }


def cmd_check(a, conn) -> int:
    gate = core.get_gate(conn, a.gate_id)
    if gate is None:
        raise JanusError(f"no such gate: {a.gate_id}")
    if a.kind == "delivery" and gate["state"] != "approved":
        raise JanusError(
            "a delivery check is post-action evidence and can run only after "
            f"an approved ruling; gate {a.gate_id} is {gate['state']}. Nothing ran."
        )
    command = _effective_command(gate, a.kind)
    if not command:
        raise JanusError(f"gate {a.gate_id} carries no {a.kind} check")
    as_json = getattr(a, "json", False)
    if not _preview_and_confirm_checks([(gate, a.kind)], yes=a.yes,
                                       out=sys.stderr if as_json else None):
        if as_json:
            print(json.dumps(_check_outcome(
                a.gate_id, a.kind, command, None,
                error="the prompt was declined; nothing ran"), indent=2))
        return 0
    result = core.observe(
        conn,
        a.gate_id,
        a.kind,
        core.seat_actor(a.seat),
        expected_command=command,
    )
    # The exit status stays 0 whatever the check reported: it describes this
    # command (the check ran and was recorded), not the check's answer. Read the
    # answer from `exit_code` and `status`.
    if as_json:
        print(json.dumps(_check_outcome(a.gate_id, a.kind, command, result), indent=2))
        return 0
    verdict = core.check_verdict(a.kind, result["exit_code"])
    print(f"{a.kind} check: exit={result['exit_code']} ({verdict})")
    if result["output"]:
        print(f"  {_shown(result['output'].strip())[:180]}")
    print("  Recorded as an observation. Observations never change a gate's state.")
    return 0


# ---------------------------------------------------------------- board ----
# M2. The one screen answering: what is waiting, how long, and what worsens.
#
# ADR 0001: "A board sorted by observed decay is sorted by risk of loss." Every
# term in the sort is therefore something OBSERVED — a decay check that fired,
# a horizon the clock has passed, how long the gate has actually waited. None of
# it is a priority field, which this project rejects at every maturity level.

# Rank by what is KNOWN, and note that evidence of slack demotes while absence
# of evidence does not promote. "not yet" is the only row with a measurement
# saying there is time; unmeasured is unknown, and unknown is not the same as
# fine — so it sorts above the gate that proved it can wait.
_DECAY_RANK = {"landed": 0, "broken": 1, "unchecked": 1, "unmeasured": 1, "not yet": 2}

# A check that timed out, could not be found or run, or was interrupted did not
# measure anything. Each would otherwise land in "not yet", the ONE tier that
# means "measured, and there is still slack" — turning a broken check into
# evidence of safety, which is the most expensive possible way to be wrong
# here. core.BROKEN_EXITS names them.
_BROKEN_EXITS = tuple(core.BROKEN_EXITS)


def _decay_evidence(conn, g: dict) -> tuple[str, dict | None]:
    """Return what is known about decay and the observation that supports it.

    `unmeasured` and `unchecked` are printed rather than left blank on purpose.
    A decay sentence with no re-runnable check is a claim, and a board that
    renders a claim identically to an observation flatters the prose. Returning
    the status and observation together also prevents the board from deriving a
    verdict from one query and its freshness from another.
    """
    obs = core.latest_decay_observation(conn, g["id"])
    if obs:
        return _observed_status("decay", obs["exit_code"]), obs
    status = "unchecked" if g["effective_decay_check"] else "unmeasured"
    return status, None


def _delivery_evidence(conn, g: dict) -> tuple[str, dict | None]:
    """Return valid delivery evidence and the observation that supports it.

    A ruling closes the DECISION; it does not make a token, edit, or other
    consumer effect exist. `unchecked` is therefore a real answer and must not
    be rendered as delivered.  The returned label describes the stored check,
    not causality or the identity of today's artifact bytes. Its observation is
    returned from the same query so the board cannot misstate evidence age.
    """
    obs = core.latest_delivery_observation(conn, g["id"])
    if obs:
        return _observed_status("delivery", obs["exit_code"]), obs
    return "unchecked", None


def _age(iso: str) -> tuple[int, str]:
    t = datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    secs = max(int((datetime.now(timezone.utc) - t).total_seconds()), 0)
    if secs < 3600:
        return secs, f"{secs // 60}m"
    if secs < 86400:
        return secs, f"{secs // 3600}h"
    return secs, f"{secs // 86400}d"


def _overdue(g: dict) -> bool:
    """A horizon is the raiser's own stated deadline; the clock observes it."""
    if not g["horizon"]:
        return False
    return g["horizon"][:10] < core.now()[:10]


def _clip(text: str, width: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= width else text[: width - 1] + "…"


def _visible_board_rows(total: int, budget: int) -> int:
    """Fit two-line rows plus an honest one-line fold notice in a line budget."""
    for visible in range(total, 0, -1):
        cost = visible * 2 + (visible < total)
        if cost <= budget:
            return visible
    return 0


def _evidence_document(kind: str, status: str, observation: dict | None) -> dict:
    """What the board knows about one gate's decay or delivery, as data."""
    if observation is None:
        return {"status": status, "exit_code": None, "verdict": None,
                "observed_at": None, "observation_age_seconds": None}
    return {
        "status": status,
        "exit_code": observation["exit_code"],
        "verdict": core.check_verdict(kind, observation["exit_code"]),
        "observed_at": observation["at"],
        "observation_age_seconds": _age(observation["at"])[0],
    }


def _board_document(rows: list[dict], promised: list[dict], unwatched: list[dict],
                    checks: list[dict] | None) -> dict:
    """`board --json`: every gate the board accounts for, in the board's order.

    Open gates first, sorted exactly as the text board sorts them; then approved
    gates whose delivery check has not yet succeeded (`promised`); then approved
    gates with no delivery check (`unmeasured`), which the text board counts and
    points at `list --unmeasured-delivery`. A gate whose delivery check
    succeeded has left the board in both views. Nothing is folded.
    """
    def entry(g: dict, row: dict | None) -> dict:
        item = {
            "id": g["id"],
            "state": g["state"],
            "kind": g["kind"],
            "question": g["question"],
            "decay": g["decay"],
            "consumer": g["consumer"],
            "raised_by": g["raised_by"],
            "raised_at": g["raised_at"],
            "ruled_at": g["ruling"]["ruled_at"] if g["ruling"] else None,
            "horizon": g["horizon"],
            "overdue": False,
            "waiting_seconds": None,
            "since_approval_seconds": None,
            "decay_evidence": None,
            "delivery_state": None,
            "delivery_evidence": None,
        }
        # Binding status is computed where the text board computes its drift
        # marker; when a row carries one, JSON reports the same value.
        if row is not None and "binding_status" in row:
            item["binding_status"] = row["binding_status"]
        return item

    gates = []
    for r in rows:
        item = entry(r["g"], r)
        item.update(overdue=r["overdue"], waiting_seconds=r["secs"],
                    decay_evidence=_evidence_document("decay", r["status"], r["observation"]))
        gates.append(item)
    for r in promised:
        item = entry(r["g"], r)
        evidence = _evidence_document("delivery", r["status"], r["observation"])
        evidence["check"] = r["g"]["effective_delivery_check"]
        item.update(since_approval_seconds=r["secs"], delivery_state="promised",
                    delivery_evidence=evidence)
        gates.append(item)
    for g in unwatched:
        item = entry(g, None)
        item.update(since_approval_seconds=_age(g["ruling"]["ruled_at"])[0],
                    delivery_state="unmeasured")
        gates.append(item)
    return {
        "generated_at": core.now(),
        "counts": {"waiting": len(rows), "promised": len(promised),
                   "unmeasured_delivery": len(unwatched)},
        "gates": gates,
        "checks": checks,
    }


def cmd_board(a, conn) -> int:
    seat = core.seat_actor(a.seat)
    as_json = getattr(a, "json", False)
    # Under --json, stdout carries one object and everything else goes to stderr.
    notes = sys.stderr if as_json else sys.stdout
    checks = None  # the outcome of each check --check ran; None without --check

    def run(gate, kind):
        command = _effective_command(gate, kind)
        try:
            result = core.observe(
                conn,
                gate["id"],
                kind,
                seat,
                expected_command=command,
            )
        except (JanusError, OSError) as e:
            print(f"{kind} check failed to run for {gate['id']}: {e}", file=sys.stderr)
            return _check_outcome(gate["id"], kind, command, None, error=str(e))
        return _check_outcome(gate["id"], kind, command, result)

    if a.check:
        checks = []
        # On demand, never on a timer (M2). An observation records an exit
        # status; it never changes a gate's state — which is exactly why it is
        # safe to run these against gates that are already closed.
        #
        # THREAT_MODEL: "A gate that ships a `check` ships executable text...
        # Checks must never run automatically on write, never run as part of
        # listing gates, and must be visible in full before they are invoked."
        # The first build of this flag broke the third clause: it ran every
        # stored command without the operator ever seeing one. They are printed
        # in full first now, and a non-interactive caller must pass --yes, so
        # nothing here executes text nobody chose to run.
        pending = [(g, "decay") for g in core.list_gates(conn, state="open")
                   if g["effective_decay_check"]]
        pending += [(g, "delivery") for g in core.list_gates(conn, state="approved")
                    if g["effective_delivery_check"]]
        if not pending:
            print("no checks to run — no open gate carries one.\n", file=notes)
        elif _preview_and_confirm_checks(pending, yes=a.yes, out=notes):
            checks = [run(g, kind) for g, kind in pending]
        elif not as_json:
            return 0

    rows = []
    for g in core.list_gates(conn, state="open"):
        secs, age = _age(g["raised_at"])
        status, observation = _decay_evidence(conn, g)
        rows.append({"g": g, "secs": secs, "age": age,
                     "status": status, "observation": observation,
                     "overdue": _overdue(g)})
    rows.sort(key=lambda r: (_DECAY_RANK[r["status"]], 0 if r["overdue"] else 1, -r["secs"]))

    # ADR 0001 promised this section and the first build of the board did not
    # ship it. An approved gate has left the decision queue while its consumer
    # effect may never have arrived, and nothing else in the fleet was watching
    # that gap. Resource delivery forced the feature; live adoption showed the
    # same gap on authority gates whose approved edits were not observable.
    promised, unwatched, unwatched_gates = [], 0, []
    for g in core.list_gates(conn, state="approved"):
        if not g["effective_delivery_check"]:
            # An approved gate without a check cannot ever be shown to have
            # landed. Counted, not listed: a row nothing can clear would sit
            # there forever and train the reader to skip the section.
            unwatched += 1
            unwatched_gates.append(g)
            continue
        status, observation = _delivery_evidence(conn, g)
        if status == "delivered":
            continue
        secs, age = _age(g["ruling"]["ruled_at"])
        promised.append({"g": g, "secs": secs, "age": age, "status": status,
                         "observation": observation})
    promised.sort(key=lambda r: (r["status"] != "not landed", -r["secs"]))
    # One binding re-check per gate feeds both the text marker and `--json`,
    # so the two views cannot disagree (U5). Every gate on the board whose
    # binding no longer holds is named in one line.
    binding_trouble = []
    for r in rows + promised:
        r["binding_status"] = core.check_binding(r["g"]).status
        # Same rule as `_binding_trouble`, without re-checking the binding.
        if r["g"]["binding_kind"] != "text" and r["binding_status"] in _BINDING_TROUBLE:
            binding_trouble.append((r["g"]["id"], r["binding_status"]))

    if as_json:
        # Built from the same sorted rows the text renders below, so the two
        # views cannot disagree; JSON is never folded.
        print(json.dumps(_board_document(rows, promised, unwatched_gates, checks), indent=2))
        return 0

    unwatched_hint = f"  Unmeasured approvals: {unwatched} · janus list --unmeasured-delivery"
    if not rows and not promised:
        print("Nothing is waiting on a human." if not unwatched else
              "No decision is waiting on a human.")
        if unwatched:
            print(f"\n{unwatched_hint}")
        return 0

    term = shutil.get_terminal_size(fallback=(100, 24))
    width = min(max(term.columns, 80), 120)
    head = 2 + 10 + 2 + 5 + 2 + 12 + 2 + 12 + 2      # indent + the five columns
    body = width - head

    if rows:
        landed = sum(1 for r in rows if r["status"] == "landed")
        unmeasured = sum(1 for r in rows if r["status"] in ("unmeasured", "unchecked"))
        # Longest wait comes from the SECONDS, not the rendered age. Taking max() of
        # "6m" and "1h" is a string comparison that answers "6m", which is how the
        # first build of this line shipped a header that contradicted its own rows.
        longest = max(rows, key=lambda r: r["secs"])["age"]
        summary = f"{len(rows)} waiting on a human — longest wait {longest}"
        if landed:
            summary += f" · {landed} with decay observed to have landed"
        if unmeasured:
            summary += f" · {unmeasured} whose decay has never been checked"
    else:
        summary = "No decision is waiting on a human."
    # One screen or it is wrong (ROADMAP M2). When it does not fit, say so —
    # a board that silently drops rows is exactly the surface it replaces. The
    # two sections share the budget so neither can hide the other. `--all` is
    # deliberately unbounded: it is the escape hatch from the one-screen view.
    height = max(term.lines, 12)
    compact_footer = [
        "Reading is not authority to act. --all shows hidden rows; --check observes."
    ]
    full_footer = [
        "",
        "Sorted by observed decay, horizon (!), then longest wait.",
        "'observed <age>' is evidence age; Janus invents no freshness threshold.",
        "'unmeasured' means no re-runnable check; --check runs checks that exist.",
        "Approval is not delivery; show <id> gives full context.",
        "Reading this board is not authority to act.",
    ]
    footer = full_footer if a.all or height >= 18 else compact_footer
    fixed_lines = (2 + len(footer) + bool(promised) + bool(unwatched)
                   + bool(binding_trouble))
    row_budget = max(height - fixed_lines, 0)

    if a.all:
        shown, shown_p = len(rows), len(promised)
    elif rows and promised:
        candidates = [
            (visible, visible_p)
            for visible in range(1, len(rows) + 1)
            for visible_p in range(1, len(promised) + 1)
            if (
                visible * 2 + (visible < len(rows))
                + visible_p * 2 + (visible_p < len(promised))
            ) <= row_budget
        ]
        shown, shown_p = max(
            candidates,
            key=lambda pair: (sum(pair), min(pair), -abs(pair[0] - pair[1])),
            default=(0, 0),
        )
    elif rows:
        shown, shown_p = _visible_board_rows(len(rows), row_budget), 0
    else:
        shown, shown_p = 0, _visible_board_rows(len(promised), row_budget)

    output = [summary, ""]
    for r in rows[:shown]:
        g = _display(r["g"])
        age = r["age"] + ("!" if r["overdue"] else "")
        observed = "observed" if r["observation"] else ""
        observed_age = _age(r["observation"]["at"])[1] if r["observation"] else ""
        output.append(
            f"  {r['status']:<10}  {age:<5}  {g['id']:<12}  {g['kind']:<12}  "
            f"{_clip(g['question'], body)}"
        )
        output.append(
            f"  {observed:<10}  {observed_age:<5}  {'':<12}  {'worsens →':<12}  "
            f"{_clip(g['decay'], body)}"
        )

    hidden = len(rows) - shown
    if hidden > 0:
        output.append(
            f"  {hidden} more below the fold; janus board --all shows every gate."
        )

    if promised:
        output.append(
            f"  PROMISED, NOT DELIVERED — {len(promised)} approved, still waiting to land"
        )
        for r in promised[:shown_p]:
            g = _display(r["g"])
            observed = "observed" if r["observation"] else ""
            observed_age = _age(r["observation"]["at"])[1] if r["observation"] else ""
            output.append(
                f"  {r['status']:<10}  {r['age']:<5}  {g['id']:<12}  {g['kind']:<12}  "
                f"{_clip(g['question'], body)}"
            )
            output.append(
                f"  {observed:<10}  {observed_age:<5}  {'':<12}  {'check →':<12}  "
                f"{_clip(g['effective_delivery_check'], body)}"
            )
        hidden_p = len(promised) - shown_p
        if hidden_p > 0:
            output.append(
                f"  {hidden_p} more promise(s) below the fold; janus board --all shows all."
            )

    if binding_trouble:
        output.append(f"  BINDING NOT HOLDING — {len(binding_trouble)}: " + ", ".join(
            f"{_shown(gid)} {'changed' if status == 'drift' else 'unverifiable'}"
            for gid, status in binding_trouble))
    if unwatched:
        output.append(unwatched_hint)

    output.extend(footer)
    fitted = [line if len(line) <= width else line[: width - 1] + "…" for line in output]
    print("\n".join(fitted))
    return 0


# ---------------------------------------------------------------- stats ----
# M4. "Publish the numbers even when they are bad. A pillar nobody uses is a
# finding." The exit is a dated scorecard with NO BLANK MEASURES, which is the
# whole difficulty: the easy way to avoid an embarrassing number is to leave the
# measure out, and that is the one thing this milestone forbids.
#
# Three rules hold the scorecard honest, and each has a test:
#   - every measure prints a number, including zero;
#   - every rate prints its denominator, because a percentage over n=2 is a lie
#     with a decimal point;
#   - nothing is extrapolated. A per-week rate over a 54-minute ledger is
#     invention, so the window is stated and the rate is refused by name.


def _fmt_duration(secs: int) -> str:
    if secs < 3600:
        return f"{secs // 60}m"
    if secs < 86400:
        return f"{secs // 3600}h"
    return f"{secs // 86400}d"


def _pct(part: int, whole: int) -> str:
    """A share always carries its denominator. Never a bare percentage."""
    if whole == 0:
        return f"{part} of 0"
    return f"{part} of {whole} ({round(100 * part / whole)}%)"


def _scorecard(conn) -> dict:
    gates = core.list_gates(conn, state="all")
    total = len(gates)
    rows = conn.execute(
        "SELECT MIN(raised_at) lo, MAX(raised_at) hi FROM gates").fetchone()
    window = 0
    if rows["lo"]:
        window = int(
            (datetime.strptime(rows["hi"], "%Y-%m-%dT%H:%M:%SZ")
             - datetime.strptime(rows["lo"], "%Y-%m-%dT%H:%M:%SZ")).total_seconds())

    by_seat = {r["raised_by"]: r["n"] for r in conn.execute(
        "SELECT raised_by, COUNT(*) n FROM gates GROUP BY raised_by ORDER BY n DESC")}
    by_state = {r["state"]: r["n"] for r in conn.execute(
        "SELECT state, COUNT(*) n FROM rulings GROUP BY state")}
    closed = sum(by_state.values())

    to_ruling = []
    for g in gates:
        r = g["ruling"]
        if r and r["state"] in core.RULED_STATES:
            to_ruling.append(int(
                (datetime.strptime(r["ruled_at"], "%Y-%m-%dT%H:%M:%SZ")
                 - datetime.strptime(g["raised_at"], "%Y-%m-%dT%H:%M:%SZ")).total_seconds()))

    # "The share of gates whose consumer actually acted" is the measure this
    # milestone cannot take directly: nothing records that a consumer acted. The
    # only observable proxy is a delivery check, so the number is split into what
    # is measurable and what is not, and UNKNOWN IS NEVER COUNTED AS ACTED.
    eligible = core.list_gates(conn, state="approved")
    measurable = [g for g in eligible if g["effective_delivery_check"]]
    confirmed = sum(
        1 for g in measurable
        if (o := core.latest_delivery_observation(conn, g["id"])) and o["exit_code"] == 0)

    fields = {
        "decay check": sum(1 for g in gates if g["effective_decay_check"]),
        "delivery check": sum(1 for g in gates if g["effective_delivery_check"]),
        "binding": sum(1 for g in gates if g["binding_sha256"]),
        "options": sum(1 for g in gates if g["options"]),
        "horizon": sum(1 for g in gates if g["horizon"]),
    }
    checked = conn.execute(
        "SELECT COUNT(*) obs, COUNT(DISTINCT gate_id) g FROM observations").fetchone()
    human_rulings = [gate for gate in gates if core.is_human_label(gate["ruling"])]
    relayed_rulings = sum(
        1 for gate in gates
        if gate["ruling"] and gate["ruling"]["state"] in core.RULED_STATES
        and not core.is_human_label(gate["ruling"])
    )
    with_context = sum(bool(gate["decision_contexts"]) for gate in human_rulings)
    with_feedback = sum(gate["decision_feedback"] is not None for gate in human_rulings)

    return {
        "generated_at": core.now(),
        "window_seconds": window,
        "window_from": rows["lo"], "window_to": rows["hi"],
        "raised": total, "raised_by_seat": by_seat,
        "closed": closed, "open": total - closed, "closed_by_state": by_state,
        "ruled": sum(by_state.get(k, 0) for k in core.RULED_STATES),
        "time_to_ruling_seconds": sorted(to_ruling),
        "consumer_acted": {"eligible": len(eligible), "measurable": len(measurable),
                           "confirmed": confirmed,
                           "unknown": len(eligible) - len(measurable)},
        "fields": fields,
        "observations": checked["obs"], "gates_ever_checked": checked["g"],
        "decision_learning": {
            "eligible_human_rulings": len(human_rulings),
            "relayed_rulings_excluded": relayed_rulings,
            "with_pre_ruling_context": with_context,
            "with_structured_feedback": with_feedback,
            "approvals": sum(
                gate["ruling"]["state"] == "approved" for gate in human_rulings
            ),
            "refusals": sum(
                gate["ruling"]["state"] == "refused" for gate in human_rulings
            ),
        },
    }


def cmd_stats(a, conn) -> int:
    d = _scorecard(conn)
    if a.json:
        print(json.dumps(d, indent=2, default=str))
        return 0

    print(f"JANUS SCORECARD — {d['generated_at']}")
    if d["raised"] == 0:
        print("\nraised      0 gates. The ledger is empty, so every measure below "
              "would be 0 of 0.")
        print("            That is the honest scorecard, not a missing one.")
        return 0

    print(f"window      {d['window_from']} → {d['window_to']}"
          f"  ({_fmt_duration(d['window_seconds'])} of ledger)")
    print(f"\nRAISED      {d['raised']}")
    for seat, n in d["raised_by_seat"].items():
        print(f"  {_shown(seat):<24}{_pct(n, d['raised'])}")
    # No extrapolation. Refused BY NAME so the absence reads as a decision.
    if d["window_seconds"] < 7 * 86400:
        print("  per week                not reported — the ledger is "
              f"{_fmt_duration(d['window_seconds'])} old, shorter than the week "
              "this measure is defined over")

    print(f"\nCLOSED      {_pct(d['closed'], d['raised'])}   ·   open {d['open']}")
    # Only a ruling that passes core.is_human_label earns "a human actually
    # ruled". A ruling relayed by a seat was annotated the same way, so a
    # ledger whose only ruling was relayed read "100% ← a human actually
    # ruled" (usability review U3). Both figures cover every gate.
    human = {"approved": d["decision_learning"]["approvals"],
             "refused": d["decision_learning"]["refusals"]}
    for state in core.TERMINAL_STATES:
        n = d["closed_by_state"].get(state, 0)
        tail = ""
        if state in core.RULED_STATES and n:
            relayed = n - human[state]
            if not relayed:
                tail = "  ← a human actually ruled"
            elif not human[state]:
                tail = "  ← relayed by a seat; not counted as a human ruling"
            else:
                tail = (f"  ← a human actually ruled {human[state]} · relayed by a "
                        f"seat {relayed}")
        print(f"  {state:<24}{_pct(n, d['closed'])}{tail}")

    t = d["time_to_ruling_seconds"]
    if t:
        print(f"\nTIME TO RULING            n={len(t)} · median "
              f"{_fmt_duration(int(statistics.median(t)))} · fastest "
              f"{_fmt_duration(t[0])} · slowest {_fmt_duration(t[-1])}")
    else:
        print("\nTIME TO RULING            n=0 — no gate has been ruled on yet")
    print("  Rulings only. A superseded or expired gate was never ruled and is not "
          "a fast ruling.")

    c = d["consumer_acted"]
    print(f"\nCONSUMER ACTED            eligible {c['eligible']} approved gate(s) · "
          f"measurable {_pct(c['measurable'], c['eligible'])}"
          f" · confirmed {c['confirmed']} · unknown {c['unknown']}")
    print("  A gate states what its consumer will do; only a delivery check reports "
          "whether it happened.")
    print("  Unknown is never counted as acted.")

    learning = d["decision_learning"]
    eligible_rulings = learning["eligible_human_rulings"]
    print(f"\nDECISION LEARNING         eligible {eligible_rulings} human ruling(s) · "
          f"context {_pct(learning['with_pre_ruling_context'], eligible_rulings)} · "
          f"feedback {_pct(learning['with_structured_feedback'], eligible_rulings)}")
    print(f"  labels                  approvals {learning['approvals']} · "
          f"refusals {learning['refusals']}")
    print(f"  relayed by a seat       {learning['relayed_rulings_excluded']} ruling(s), "
          "never counted as human labels")
    print("  Missing context stays missing; old rulings are never hindsight-backfilled.")

    print("\nFIELDS THE BOARD DEPENDS ON")
    for name, n in d["fields"].items():
        note = ""
        if name == "decay check" and n < d["raised"]:
            note = f"  ← the board reads 'unmeasured' for the other {d['raised'] - n}"
        if name == "horizon" and n == 0:
            note = "  ← the overdue marker has never fired"
        print(f"  {name:<24}{_pct(n, d['raised'])}{note}")

    print(f"\nCHECKS RUN                {d['observations']} observation(s) across "
          f"{_pct(d['gates_ever_checked'], d['raised'])} gates")
    return 0


def _code_origin(module_path: Path) -> dict:
    """Where the running code lives, and whether it can move under the fleet.

    The `janus` on every seat's PATH was an EDITABLE install of a working tree,
    so whatever branch that tree happened to be checked out to was, silently,
    the fleet's production CLI — a reviewer's `git switch` changed the binary
    every other seat was running. Reporting it is not the fix, but an
    undiagnosable hazard is worse than a diagnosed one, and `doctor` is where a
    reader already goes to ask whether the tool can be trusted.
    """
    parts = set(module_path.parts)
    installed = bool(parts & {"site-packages", "dist-packages"})
    info = {"path": str(module_path), "installed": installed,
            "branch": None, "dirty": None}
    if installed:
        return info
    for cmd, key in ((["rev-parse", "--abbrev-ref", "HEAD"], "branch"),
                     (["status", "--porcelain"], "dirty")):
        r = subprocess.run(["git", "-C", str(module_path), *cmd],
                           capture_output=True, text=True, timeout=10)
        if r.returncode == 0:
            info[key] = r.stdout.strip() if key == "branch" else bool(r.stdout.strip())
    return info


def cmd_revise_check(a, conn) -> int:
    # Read the predecessor BEFORE inserting, and read the EFFECTIVE one. The
    # gate's base `decay_check`/`delivery_check` is immutable, so after the first
    # revision it is no longer what this revision replaced — a second revision
    # reported the original as `was` and lied about its own predecessor. Found by
    # a non-author review, in the one command whose entire purpose is correcting
    # a check that measured the wrong thing.
    before = core.get_gate(conn, a.gate_id)
    if before is None:
        raise JanusError(f"no such gate: {a.gate_id}")
    prior = before[f"effective_{a.kind}_check"]
    g = core.revise_check(conn, a.gate_id, a.kind, a.command,
                          core.seat_actor(a.seat), a.reason)
    print(f"{a.gate_id}: {a.kind} check revised (by {_shown(core.seat_actor(a.seat))})")
    print(f"  now: {_shown(g[f'effective_{a.kind}_check'])}")
    print(f"  was: {_shown(prior) if prior else '(none — this gate had no check)'}")
    print("  Nothing was overwritten. The original stays on the gate, this "
          "revision is a new row,\n  and `janus show` prints both. A revision "
          "changes no state and touches no ruling.")
    return 0


def _append_only_probe(conn, actor: str) -> list[tuple[str, str | None]]:
    """Try UPDATE, DELETE and INSERT OR REPLACE on a fresh audit row.

    Each result is ``(label, None)`` when a Janus trigger refused it, or
    ``(label, why)`` when it did not. Only a Janus refusal counts as
    enforcement: a lock or a full disk is a failure to prove, not a proof.
    """
    results: list[tuple[str, str | None]] = []
    try:
        if conn.in_transaction:
            conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        probe_id = core.audit(conn, actor, "doctor", None, "append-only probe")
        attempts = (
            ("UPDATE", "UPDATE audit_events SET verb = 'tampered' WHERE id = ?"),
            ("DELETE", "DELETE FROM audit_events WHERE id = ?"),
            ("INSERT OR REPLACE",
             "INSERT OR REPLACE INTO audit_events (id, at, actor, verb)"
             " VALUES (?, 'tampered', 'tampered', 'tampered')"),
        )
        for label, sql in attempts:
            try:
                conn.execute(sql, (probe_id,))
            except sqlite3.DatabaseError as exc:
                refused_by_janus = "janus:" in str(exc)
                results.append((label, None if refused_by_janus else
                                f"{label} on audit_events failed for another reason: {exc}"))
            else:
                results.append((label, f"an {label} on audit_events was accepted"))
    except sqlite3.Error as exc:
        results.append(("probe", f"could not run the append-only probe: {exc}"))
    finally:
        if conn.in_transaction:
            conn.rollback()
    return results


def cmd_doctor(a, conn, *, open_blocker: str | None = None) -> int:
    problems = 0
    origin = _code_origin(Path(core.__file__).resolve().parent)
    if origin["installed"]:
        print(f"code        {origin['path']} (installed copy)")
    else:
        where = f" on branch {origin['branch']}" if origin["branch"] else ""
        dirty = ", with uncommitted changes" if origin["dirty"] else ""
        print(f"code        {origin['path']} (EDITABLE working tree{where}{dirty})")
        print("            whatever is checked out here is what every seat on this "
              "host runs")
    print(f"db          {core.DEFAULT_DB if not a.db else a.db}")
    storage_findings = core.storage_privacy_findings(a.db)
    if open_blocker and open_blocker not in storage_findings:
        storage_findings.append(open_blocker)
    if storage_findings:
        problems += 1
        for finding in storage_findings:
            print(f"storage     FAILED — {finding}")
        print("storage     no permissions were changed; restrict or relocate the "
              "ledger deliberately")
    else:
        print("storage     private (directory 0700; database family 0600; owner only)")
    if conn is None:
        print("ledger      checks skipped — storage is unavailable or unsafe to open")
        return 1
    versions = [r["version"] for r in conn.execute(
        "SELECT version FROM schema_migrations ORDER BY version")]
    print(f"migrations  {', '.join(versions) or 'none'}")
    # Append-only must be PROVEN, not documented — and the proof must not be
    # able to pass vacuously. An UPDATE matching zero rows never fires a BEFORE
    # UPDATE trigger, so on an empty ledger the naive check "no exception means
    # broken" silently proves nothing. Write a probe row first, then attempt to
    # mutate that exact row — inside a transaction that is always rolled back,
    # so the proof leaves nothing behind in the ledger it is checking.
    for label, outcome in _append_only_probe(conn, core.seat_actor(getattr(a, "seat", None))):
        if outcome is None:
            print(f"append-only enforced ({label} on a real row refused by trigger)")
        else:
            print(f"append-only FAILED — {outcome}")
            problems += 1
    # The probe touches one table; the triggers guard all of them. A dropped
    # or rewritten trigger is invisible to the probe, so compare the trigger set
    # with the packaged migrations that created it.
    trigger_findings = core.trigger_findings(conn)
    for finding in trigger_findings:
        print(f"triggers    FAILED — {finding}")
    problems += len(trigger_findings)
    if not trigger_findings:
        print("triggers    match the packaged migrations")
    # An added UNIQUE index gives a REPLACE a conflict that deletes a row with
    # no trigger firing, and a row planted below rowid 1 before 0010 makes
    # every insert into its table read as a REPLACE. Both are printed by name.
    schema_findings = core.index_findings(conn) + core.rowid_findings(conn)
    for finding in schema_findings:
        print(f"indexes     FAILED — {finding}")
    problems += len(schema_findings)
    if not schema_findings:
        print("indexes     match the packaged migrations")
    # Guards refuse a rewrite from now on; they cannot show one made while a
    # guard was missing. A terminal row and its closing audit event are written
    # together, so a rewrite of one of them leaves the pair disagreeing.
    closing_findings = core.closing_findings(conn)
    for finding in closing_findings:
        print(f"closings    FAILED — {finding}")
    problems += len(closing_findings)
    if not closing_findings:
        print("closings    every terminal row matches its closing audit event")
    reference_findings = core.foreign_key_findings(conn)
    for finding in reference_findings:
        print(f"references  FAILED — {finding}")
    problems += len(reference_findings)
    if not reference_findings:
        print("references  every row points at a gate the ledger holds")
    # A renamed column or a malformed value passed every check above, then
    # crashed `show`, `board` and `stats` and broke `export` (re-review L3).
    schema_findings = core.schema_findings(conn)
    for finding in schema_findings:
        print(f"schema      FAILED — {finding}")
    problems += len(schema_findings)
    if not schema_findings:
        print("schema      every table matches the packaged migrations")
    if storage_findings or schema_findings:
        print("rows        not checked: fix the storage and schema findings first")
    else:
        try:
            stable_export.export_gates(a.db)
        except JanusError as e:
            problems += 1
            print(f"rows        FAILED — the exporter refuses this ledger: {_shown(e)}. "
                  "It stops at the first such row; run doctor again once it is fixed")
        else:
            print("rows        every record passes the exporter's validation")
    open_gates = core.list_gates(conn, state="open")
    print(f"open gates  {len(open_gates)}")
    drifted = 0
    unverifiable = 0
    # Drift is only worth reporting where it can still mislead someone into
    # acting: a gate still waiting, or one a human actually RULED on, whose
    # consumer may yet act on that ruling. A superseded, withdrawn or expired
    # gate drifting is noise — nobody ruled and nobody will act — and printing it
    # indented under "open gates" read as though it were still open, which is
    # how this line first shipped. A doctor that cries wolf stops being read.
    actionable = open_gates + [g for st in core.RULED_STATES
                               for g in core.list_gates(conn, state=st)]
    for g in actionable:
        if g["binding_sha256"]:
            if (g["state"] in core.RULED_STATES and g["ruling"]
                    and g["ruling"]["bound_sha256"] is None):
                print(f"integrity   {g['id']} ({g['state']}) — bound ruling has "
                      "no ruling-time digest")
                problems += 1
            expected, _basis = core.binding_basis(g)
            ok, sentence = core.verify_binding(
                g["binding_kind"], g["binding_locator"], expected)
            if ok is False:
                drifted += 1
                print(f"drift       {g['id']} ({g['state']}) — bound artifact no longer matches")
            elif ok is None and g["binding_kind"] != "text":
                # "Changed" and "cannot be checked" are different facts and only
                # the first was counted, so a binding Janus cannot read at all
                # produced no doctor line — indistinguishable from a clean one.
                unverifiable += 1
                print(f"unverifiable {g['id']} ({g['state']}) — {_shown(sentence)}")
    if drifted:
        print(f"drift       {drifted} actionable gate(s) bound to changed artifacts")
    if unverifiable:
        print(f"unverifiable {unverifiable} actionable gate(s) whose binding cannot be "
              "checked at all — unknown, which is not the same as fine")
    seat = core.seat_actor(getattr(a, "seat", None))
    print(f"attribution writes will be attributed to {_shown(seat)}")
    print("\nJanus records decision authority; it does not grant execution authority.")
    return 1 if problems else 0


_DB_HELP = ("ledger path (default: $JANUS_DB if set, else ~/.janus/janus.db); "
            "accepted before or after the subcommand")
_SEAT_HELP = ("declared seat, appended to your OS user (default: $JANUS_SEAT; an empty "
              "seat is refused); a ruling recorded under a seat is relayed by it. "
              "Accepted before or after the subcommand")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="janus",
        description="A local-first ledger of accountable decisions. "
                    "Janus records decision authority; it does not grant execution authority.")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("--db", type=Path, help=_DB_HELP)
    p.add_argument("--seat", help=_SEAT_HELP)
    sub = p.add_subparsers(dest="cmd")

    r = sub.add_parser("raise", help="raise a gate")
    r.add_argument("question",
                   help="one sentence a tired human can answer, at most 280 characters")
    r.add_argument("--kind", required=True, choices=core.KINDS, help=KIND_HELP)
    r.add_argument("--decay", required=True, help="what worsens while this waits")
    r.add_argument("--consumer", required=True, help="who acts on the answer, and how")
    r.add_argument("--decay-check", help="re-runnable command; exit 0 = decay occurred")
    r.add_argument("--delivery-check",
                   help="post-approval check: did the consumer's promised effect land")
    r.add_argument("--horizon",
                   help="ISO date (YYYY-MM-DD) the answer is needed by; the board marks "
                        "the gate overdue after it, and nothing closes it. A date already "
                        "past is recorded with a warning. Omit rather than invent one")
    r.add_argument("--bind-kind", choices=("file", "git", "text"))
    r.add_argument("--bind", help="file path | <repo>@<rev> | inline text")
    r.add_argument("--option", action="append",
                   help="a named alternative, as id[*]:label[:detail]. A '*' after the "
                        "id marks the recommended option; one must be marked. The label "
                        "ends at the second colon and the detail is the rest, so text "
                        "with a colon belongs in the detail: 'wide*:Wide margin:keeps the "
                        "3:2 crop'. Each id once. Repeatable")
    r.add_argument("--cites", help="prior gate id this re-raises")
    r.add_argument("--request-id", metavar="ID",
                   help="reuse the original gate when retrying this decision on this ledger")
    r.add_argument("--json", action="store_true",
                   help="print the raised gate as JSON (the shape `show --json` prints); "
                        "advice goes to stderr so stdout is one object. Not with --quiet")
    r.add_argument("--quiet", action="store_true",
                   help="print the gate's id and nothing else on stdout, for "
                        "`$(...)` capture; advice goes to stderr. Not with --json")
    r.set_defaults(fn=cmd_raise)

    ls = sub.add_parser("list", help="list gates")
    selection = ls.add_mutually_exclusive_group()
    selection.add_argument("--state", choices=("open", "all", *core.TERMINAL_STATES),
                           help="gate state to list (default: open)")
    selection.add_argument("--unmeasured-delivery", action="store_true",
                           help="list approved gates without an effective delivery check")
    ls.add_argument("--json", action="store_true")
    ls.set_defaults(fn=cmd_list)

    sh = sub.add_parser(
        "show",
        help="show one gate, and re-check its binding now: match, drift, or cannot "
             "verify (a git binding: whether the bound commit is still there)",
    )
    sh.add_argument("gate_id")
    sh.add_argument("--json", action="store_true",
                    help="the gate record plus binding_status (match | drift | "
                         "cannot_verify | unbound) and the live digest when known")
    sh.set_defaults(fn=cmd_show)

    ex = sub.add_parser(
        "export",
        help="stable digest-verified JSON (read-only; evidence, never authority)",
    )
    select = ex.add_mutually_exclusive_group()
    select.add_argument("gate_id", nargs="?", help="one gate by generated ID")
    select.add_argument("--request-id", metavar="ID", dest="request_ids", action="append",
                        help="one gate by its saved raise request ID on this ledger")
    ex.add_argument("--output", metavar="FILE", dest="outputs", action="append",
                    help="atomically publish to FILE on success (default or -: stdout); "
                         "refuses an existing FILE unless --force")
    ex.add_argument("--force", action="store_true",
                    help="with --output FILE, atomically replace an existing FILE")
    ex.add_argument("--receipt-json", action="store_true",
                    help="after publishing one decision to FILE, print its gate ID and "
                         "canonical document SHA-256 as JSON")
    ex.add_argument("--format", dest="formats", action="append",
                    choices=stable_export.FORMATS,
                    help="export format (default: v1); v2 types a ruling relayed by a "
                         "seat as relayed_ruling, never human_ruling")
    ex.epilog = "Omit both selectors to export the complete ledger."
    ex.set_defaults(fn=cmd_export)

    ve = sub.add_parser("verify-export", help="verify an exported decision offline")
    ve.add_argument("file", metavar="FILE|-", help="export file, or - for standard input")
    ve.add_argument("--expect-gate", metavar="ID", help="require this exact gate selection")
    ve.add_argument("--expect-document-sha256", metavar="HEX",
                    help="require this canonical document SHA-256 from a trusted handoff")
    ve.add_argument("--trusted-receipt", metavar="FILE", action="append",
                    help="read both expectations from the issuer's separately trusted "
                         "export --receipt-json file")
    ve.add_argument("--expect-bound-file-sha256", metavar="HEX", action="append",
                    help="compare a file SHA-256 you measured with the ruling-time digest")
    ve.add_argument("--json", action="store_true", help="emit the verified receipt as JSON")
    ve.set_defaults(fn=cmd_verify_export)

    ctx = sub.add_parser(
        "context",
        help="append the facts a future policy may evaluate (never a decision)",
    )
    ctx.add_argument("gate_id")
    ctx.add_argument("--project", required=True,
                     help="stable lowercase project label")
    ctx.add_argument("--action-class", required=True,
                     help="stable lowercase action label, such as merge or deploy")
    ctx.add_argument("--environment", required=True,
                     choices=core.DECISION_ENVIRONMENTS)
    ctx.add_argument(
        "--fact",
        action="append",
        help="NAME=yes|no|unknown; repeatable; omitted facts stay unknown",
    )
    ctx.add_argument(
        "--evidence-ref",
        action="append",
        help="identifier or locator only, not raw evidence or secret content; repeatable",
    )
    ctx.set_defaults(fn=cmd_context)

    pred = sub.add_parser(
        "predict",
        help="append a non-terminal shadow prediction through loopback Vulcan",
    )
    pred.add_argument("gate_id")
    pred.add_argument("--shadow", action="store_true",
                      help="acknowledge the prediction cannot decide or authorize")
    pred.add_argument("--model", default="simple",
                      help="local Ollama-backed Vulcan alias (default: simple)")
    pred.add_argument("--base-url", default="http://127.0.0.1:8140",
                      help="Vulcan origin: unix:/path/vulcan.sock (a socket you own in a "
                           "0700 directory, which no other account can impersonate), or "
                           "an explicit loopback http origin, which reaches whatever "
                           "process holds the port")
    pred.add_argument("--timeout", type=float, default=90.0,
                      help="single-call timeout in seconds (max 120)")
    pred.add_argument("--max-tokens", type=int, default=2048,
                      help="completion cap (128-8192; default: 2048)")
    pred.add_argument("--json", action="store_true")
    pred.set_defaults(fn=cmd_predict)

    report = sub.add_parser(
        "shadow-report",
        help="chronologically compare shadow predictions with later human rulings",
    )
    report.add_argument("--json", action="store_true")
    report.set_defaults(fn=cmd_shadow_report)

    d = sub.add_parser("decide", help="rule on a gate (the human's verb)")
    d.add_argument("gate_id")
    g = d.add_mutually_exclusive_group(required=True)
    g.add_argument("--approve", action="store_true")
    g.add_argument("--refuse", action="store_true")
    d.add_argument("--reason", required=True)
    d.add_argument(
        "--reason-code",
        action="append",
        help="stable lowercase policy reason; repeatable; requires pre-ruling context, "
             "and a human ruling: a ruling relayed by a seat takes no feedback",
    )
    d.add_argument(
        "--counterfactual",
        help="what fact would have changed the ruling (max 500 chars; needs a reason code)",
    )
    d.add_argument("--option", help="required when the gate offers options")
    d.add_argument("--yes", action="store_true",
                   help="accepted for compatibility; it does not confirm drifted bytes "
                        "(use --expect-sha256 or --accept-drift)")
    reviewed = d.add_mutually_exclusive_group()
    reviewed.add_argument(
        "--expect-sha256",
        metavar="DIGEST",
        help="the bound bytes you reviewed: a file's SHA-256 (what sha256sum prints), "
             "or for a git binding the full commit id (its binding digest, the SHA-256 "
             "of the commit id's hex text, also works). Refuses unless the artifact "
             "still has them; a match also confirms bytes that drifted since raise. It "
             "cannot approve inline text, whose digest Janus prints itself: give the text",
    )
    reviewed.add_argument(
        "--expect-text",
        metavar="TEXT",
        help="for a gate bound to inline text: the exact text you reviewed. Janus keeps "
             "only the text's digest, so approving such a gate needs this, "
             "--expect-text-file or --expect-sha256; Janus refuses unless it is the "
             "bound text, byte for byte, and prints it with the ruling",
    )
    reviewed.add_argument(
        "--expect-text-file",
        metavar="PATH",
        help="--expect-text, read from PATH (- reads stdin). A line break at the end "
             "of the file is part of the text",
    )
    d.add_argument(
        "--accept-drift",
        action="store_true",
        help="rule even though the bound bytes changed since the gate was raised, on "
             "whatever the artifact holds when the ruling is written. Prefer "
             "--expect-sha256, which names the bytes you reviewed",
    )
    d.add_argument("--json", action="store_true",
                   help="print the closed gate as JSON; the closing note goes to stderr")
    d.set_defaults(fn=cmd_decide)

    for name, fn, helptext in (
        ("withdraw", cmd_withdraw, "take the question back; nobody ruled. Any seat may "
                                   "withdraw, and who withdrew is recorded"),
        ("expire", cmd_expire, "close it unanswered, usually once its horizon has "
                               "passed; nobody ruled"),
        ("supersede", cmd_supersede, "the world moved past it"),
    ):
        s = sub.add_parser(name, help=helptext)
        s.add_argument("gate_id")
        s.add_argument("--reason", required=True)
        # Accepted so existing scripts keep working; it never did anything here.
        s.add_argument("--yes", action="store_true", help=argparse.SUPPRESS)
        s.add_argument("--json", action="store_true",
                       help="print the closed gate as JSON; the closing note goes to stderr")
        s.set_defaults(fn=fn)

    c = sub.add_parser("check", help="run a decay or delivery check (observation only)")
    c.add_argument("gate_id")
    c.add_argument("--kind", default="decay", choices=("decay", "delivery"))
    c.add_argument("--yes", action="store_true",
                   help="run the displayed command without confirming")
    c.add_argument("--json", action="store_true",
                   help="print the outcome as one JSON object (exit code, status, verdict, "
                        "whether it was recorded); the preview and any prompt go to "
                        "stderr, and --yes is still required unattended. The exit status "
                        "is 0 whatever the check reported")
    c.set_defaults(fn=cmd_check)

    b = sub.add_parser("board", help="the one screen: what is waiting, how long, what worsens")
    b.add_argument("--check", action="store_true",
                   help="run every decay check first (on demand; observations only)")
    b.add_argument("--all", action="store_true", help="show every gate, past the one-screen fold")
    b.add_argument("--yes", action="store_true",
                   help="with --check: run the listed commands without confirming")
    b.add_argument("--json", action="store_true",
                   help="print the board as one JSON object, every row in board order and "
                        "nothing folded; with --check it includes each check's outcome, "
                        "and the preview and any prompt go to stderr")
    b.set_defaults(fn=cmd_board)

    st = sub.add_parser("stats", help="the dated scorecard: is anyone actually using this")
    st.add_argument("--json", action="store_true")
    st.set_defaults(fn=cmd_stats)

    rv = sub.add_parser("revise-check",
                        help="correct a decay/delivery check that measured the wrong thing")
    rv.add_argument("gate_id")
    rv.add_argument("--kind", required=True, choices=("decay", "delivery"))
    rv.add_argument("--command", required=True, help="the check that measures the actual question")
    rv.add_argument("--reason", required=True,
                    help="what the old check measured INSTEAD of the question")
    rv.set_defaults(fn=cmd_revise_check)

    doc = sub.add_parser("doctor", help="ledger health, append-only proof, drift")
    doc.set_defaults(fn=cmd_doctor)

    # --db and --seat also work after the subcommand, where an agent appending
    # flags puts them. They land in their own names, so that _merge_global_flags
    # can refuse two different values instead of silently preferring one: a
    # seat is attribution.
    for subparser in sub.choices.values():
        subparser.add_argument("--db", type=Path, dest="db_after",
                               default=argparse.SUPPRESS, help=_DB_HELP)
        subparser.add_argument("--seat", dest="seat_after",
                               default=argparse.SUPPRESS, help=_SEAT_HELP)

    # The board is Janus's primary operator surface, so the cheapest invocation
    # reaches the same implementation as the explicit `janus board` command.
    p.set_defaults(cmd="board", fn=cmd_board, check=False, all=False, yes=False, json=False)
    return p


def _merge_global_flags(args) -> None:
    """Fold --db and --seat given after the subcommand into the global ones."""
    for name in ("db", "seat"):
        after = getattr(args, f"{name}_after", None)
        if after is None:
            continue
        delattr(args, f"{name}_after")
        before = getattr(args, name, None)
        if before is not None and before != after:
            raise JanusError(
                f"--{name} was given twice with different values, before and after the "
                f"subcommand ({_shown(before)} and {_shown(after)}); give it once. "
                "Nothing ran."
            )
        setattr(args, name, after)


# Commands that only read the ledger. Inside a stored check (core.READ_ONLY_ENV)
# every other command is refused: a check observes, and must not be able to
# record a ruling under the operator's name (independent review L2).
_READ_COMMANDS = frozenset(
    {"list", "show", "export", "verify-export", "board", "stats", "shadow-report"}
)


def _refuse_writes_inside_a_check(args) -> None:
    if not os.environ.get(core.READ_ONLY_ENV):
        return
    if args.cmd in _READ_COMMANDS and not getattr(args, "check", False):
        return
    raise JanusError(
        f"refusing to run `{args.cmd}` inside a stored check ({core.READ_ONLY_ENV} "
        "is set). A check observes; it never writes to the ledger."
    )


def main(argv: list[str] | None = None) -> int:
    streams = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = (
        None if stream is None else _TerminalSafe(stream) for stream in streams
    )
    try:
        args = build_parser().parse_args(argv)
        if args.cmd in ("export", "verify-export"):
            # Their output is byte-exact evidence; it is written unaltered.
            sys.stdout, sys.stderr = streams
        return _run(args)
    finally:
        sys.stdout, sys.stderr = streams


# sysexits.h EX_TEMPFAIL: the ledger was busy, nothing was refused, and the same
# command can be retried. Every refusal exits 2, so an agent can tell "try
# again" from "do something different" without parsing a sentence.
EX_TEMPFAIL = 75
_SQLITE_BUSY, _SQLITE_LOCKED = 5, 6


def _ledger_busy(exc: BaseException) -> sqlite3.OperationalError | None:
    """The lock contention behind `exc`, if that is what it is.

    Janus wraps some SQLite errors in a JanusError `from` the original (a raise
    with a request ID, ledger setup), so the explicit cause chain is followed.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, sqlite3.OperationalError):
            code = getattr(current, "sqlite_errorcode", None)
            if code is not None and code & 0xFF in (_SQLITE_BUSY, _SQLITE_LOCKED):
                return current
            text = str(current)
            if "locked" in text or "busy" in text:
                return current
        current = current.__cause__
    return None


def _before_retrying(args) -> str:
    """What to do before retrying a write that did not complete."""
    if args.cmd == "raise":
        if args.request_id is not None:
            return (f"Retry with the same --request-id {_shown(args.request_id)}: if this "
                    "attempt was recorded after all, the retry returns that gate instead "
                    "of raising a second one.")
        return ("To make the retry safe to repeat, pass --request-id ID, the same ID on "
                "every attempt: a retry then returns the gate already recorded under it "
                "instead of raising a second one.")
    gate_id = getattr(args, "gate_id", None)
    if gate_id and args.cmd not in _READ_COMMANDS:
        return f"Run `janus show {_shown(gate_id)}` before retrying a write."
    return ""


def _report_busy(args, busy: sqlite3.OperationalError) -> int:
    detail = ascii(str(busy))[1:-1]
    advice = _before_retrying(args)
    print(f"janus: the ledger is busy ({detail}); another process holds its write lock. "
          f"Retry when it finishes: exit {EX_TEMPFAIL} means try again, not refused."
          + (f" {advice}" if advice else ""), file=sys.stderr)
    return EX_TEMPFAIL


def _run(args) -> int:
    try:
        _merge_global_flags(args)
        _refuse_writes_inside_a_check(args)
        if args.cmd in ("export", "verify-export"):
            return args.fn(args)
        if args.cmd == "list" and args.unmeasured_delivery:
            return cmd_list_unmeasured_delivery(args)
        if args.cmd == "doctor":
            try:
                conn = core.connect_existing(args.db)
            except core.StorageBoundaryError as e:
                return args.fn(args, None, open_blocker=e.finding)
            return args.fn(args, conn)
        conn = core.connect(args.db)
        return args.fn(args, conn)
    except JanusError as e:
        busy = _ledger_busy(e)
        if busy is not None:
            return _report_busy(args, busy)
        # Refusals quote ledger text (paths, commands, ids), and no message is
        # meant to span lines, so the whole sentence is printed inert (R6).
        print(f"janus: {_shown(e)}", file=sys.stderr)
        return 2
    except sqlite3.Error as e:
        # A busy or damaged ledger is an answer, not a crash (review L4).
        busy = _ledger_busy(e)
        if busy is not None:
            return _report_busy(args, busy)
        detail = ascii(str(e))[1:-1]
        if detail.startswith("janus: "):
            # A Janus guard refused the write; retrying cannot change that, so
            # the retry advice would send the caller the wrong way.
            print(f"janus: the ledger refused this command, and nothing was recorded: "
                  f"{detail.removeprefix('janus: ')}. Run `janus doctor` to see why.",
                  file=sys.stderr)
            return 2
        advice = _before_retrying(args) or "Run `janus doctor` to check the ledger."
        print(f"janus: the ledger could not complete this command: {detail}. {advice}",
              file=sys.stderr)
        return 2
    except UnicodeError as e:
        # A UnicodeError is a ValueError, but it is about this command's own
        # text (an argument that is not valid UTF-8), not about the ledger.
        print(f"janus: text in this command is not valid UTF-8 ({_shown(e.reason)}); "
              "nothing was recorded.", file=sys.stderr)
        return 2
    except (KeyError, ValueError) as e:
        # A row no Janus writer produced (a malformed timestamp, a renamed
        # column) crashed `board`, `stats` and `show` with a traceback
        # (re-review L3). It is an answer about the ledger, not a crash.
        print(f"janus: a ledger row is malformed and this command cannot read it "
              f"({type(e).__name__}: {_shown(e)}). Run `janus doctor` to find it.",
              file=sys.stderr)
        return 2
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    sys.exit(main())
