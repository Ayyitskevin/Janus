"""Janus core — the ledger, seat attribution, and bindings.

> Janus records decision authority; it does not grant execution authority.

Nothing in this module answers "is this authorized?". It answers "did a human
rule, on what bytes, and when". Keeping that line is the whole point: an
approval record is evidence, and evidence does not confer authority.
"""

from __future__ import annotations

import hashlib
import json
import os
import pwd
import re
import signal
import sqlite3
import stat
import subprocess
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

KINDS = ("irreversible", "authority", "taste", "resource")
RULED_STATES = ("approved", "refused")
TERMINAL_STATES = ("approved", "refused", "expired", "withdrawn", "superseded")
MIGRATIONS_DIR = Path(__file__).parent / "migrations"
DEFAULT_DB = Path(os.environ.get("JANUS_DB", Path.home() / ".janus" / "janus.db"))
_SEAT_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")
_REQUEST_ID_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,127}")
_CONTEXT_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_REASON_CODE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

# Text a human reads must not be able to repaint, reorder or split what they
# see: C0 and C1 controls (ESC starts every terminal escape; CR and line
# breaks fake a line), DEL, bidi controls and Unicode line/paragraph
# separators. Independent review M1 (docs/evals/2026-12-02-independent-review.md)
# rewrote a question in place with ESC[2K and printed a fake ruling line from
# a consumer carrying a newline. Prose may span lines where noted; nothing
# may carry the rest.
_BIDI_AND_SEPARATORS = "\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069\u2028\u2029"
UNSAFE_LINE_TEXT = re.compile(f"[\x00-\x1f\x7f-\x9f{_BIDI_AND_SEPARATORS}]")
UNSAFE_TEXT = re.compile(f"[\x00-\x08\x0b-\x1f\x7f-\x9f{_BIDI_AND_SEPARATORS}]")


def refuse_control_text(field: str, value: str | None, *, multiline: bool = False) -> None:
    """Refuse text a terminal would act on instead of show.

    `multiline` allows line feeds and tabs (a reason or an option's detail);
    everything else, carriage returns included, is refused in every field.
    """
    if value is None:
        return
    found = (UNSAFE_TEXT if multiline else UNSAFE_LINE_TEXT).search(value)
    if found:
        raise JanusError(
            f"{field} contains the control character {ascii(found.group())[1:-1]}. "
            "Text a human reads may not carry terminal controls, bidi controls"
            + (" or carriage returns." if multiline else " or line breaks.")
        )
DECISION_CONTEXT_SCHEMA = "janus.decision-context.v1"
DECISION_CONTEXT_EVENT_SCHEMA = "janus.decision-context-event.v1"
DECISION_FEEDBACK_SCHEMA = "janus.decision-feedback.v1"
DECISION_ENVIRONMENTS = ("local", "test", "production", "unknown")
DECISION_FACTS = (
    "reversible",
    "rollback_verified",
    "tests_passed",
    "non_author_reviewed",
    "security_sensitive",
    "money",
    "legal",
    "live_data",
    "public_effect",
    "infrastructure",
)
PRIVATE_DIRECTORY_MODE = 0o700
PRIVATE_FILE_MODE = 0o600


class JanusError(RuntimeError):
    """A refusal the operator should read, not a stack trace."""


class GitUnavailableError(JanusError):
    """git itself could not be run: missing, not executable, or not answering.

    Kept apart from a revision that does not resolve. When git cannot run, the
    bound commit may be perfectly intact, so a reader must be told that git is
    the problem, never to restore the artifact or that it "cannot bind".
    """


class StorageBoundaryError(JanusError):
    """A storage refusal, with the unadorned finding retained for diagnostics."""

    def __init__(self, message: str, *, finding: str | None = None) -> None:
        super().__init__(message)
        self.finding = finding or message


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- seat ----
def os_identity() -> str:
    """The account this process runs as, from the effective uid, not `$USER`.

    `$USER` is whatever the caller's environment says: `USER=ceo janus decide`
    recorded `ruled_by=ceo` (independent review H2,
    docs/evals/2026-12-02-independent-review.md).
    """
    uid = _effective_uid()
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return f"uid{uid}"


_EMPTY_SEAT = {
    "--seat": (
        "--seat is empty. Name the seat relaying this command (a lowercase "
        "label: a-z0-9._-, max 32), or leave --seat out to use JANUS_SEAT or, "
        "with neither, the OS user alone. An empty seat is refused because it "
        "would record an agent's command as the OS user's own."
    ),
    "JANUS_SEAT": (
        "JANUS_SEAT is set but empty. Set it to the seat's label (a-z0-9._-, "
        "max 32), or unset it to write as the OS user alone. An empty seat is "
        "refused because it would record an agent's command as the OS user's own."
    ),
}


def seat_actor(declared: str | None = None) -> str:
    """Attribution is `<os_user>` or `<os_user>+<seat>` — never the seat alone.

    The OS user is the effective uid's account name, which the caller cannot
    change without another account's credentials. It names the account that
    wrote the row, not the person who decided: every process running as that
    user, agents included, writes under it. A declared seat is a claim appended
    to it, so it adds detail and never replaces the identity. A ruling recorded
    under a seat was relayed by that seat (see `relaying_seat`): Janus cannot
    tell whether a human made it. M1 has no remote caller by design; if one
    ever exists it must not reach this function.

    `declared` (the `--seat` flag) wins over `JANUS_SEAT`; with neither, the
    actor is the OS user alone. An empty or blank seat is refused from either
    source, never read as "no seat": `--seat ""` silently replaced a correct
    `JANUS_SEAT=codex`, and the agent's ruling was recorded, exported and
    counted as the OS user's own human ruling (usability review U1). A
    wrapper passing `--seat "$SEAT"` or `JANUS_SEAT="$SEAT"` with SEAT unset
    is the ordinary way to get there. To write as the OS user alone, leave
    `--seat` out and unset `JANUS_SEAT`.
    """
    user = os_identity()
    if declared is not None:
        source, seat = "--seat", declared
    else:
        source, seat = "JANUS_SEAT", os.environ.get("JANUS_SEAT")
        if seat is None:
            return user
    if not seat.strip():
        raise JanusError(_EMPTY_SEAT[source])
    seat = seat.strip().lower()
    if not _SEAT_RE.match(seat):
        raise JanusError(
            f"seat {seat!r} is not a plain lowercase label (a-z0-9._-, max 32)"
        )
    return f"{user}+{seat}"


def relaying_seat(actor: str | None) -> str | None:
    """The seat that relayed a ruling, or None for a ruling with no seat.

    A ruling recorded as `<os_user>+<seat>` was written by a declared agent
    seat. Janus cannot tell whether a human made that decision and the agent
    relayed it, or the agent made it, so it is shown as relayed and never
    counted as a human label. A ruling with no seat is the OS user's own.

    Any `+` in the actor means relayed, whether or not the text after it is a
    valid seat label. `seat_actor` never writes a malformed seat, so one can
    only come from another writer, and the safe reading of an actor Janus did
    not write is "not a human label". (Validating the seat instead let
    `kevin+codex\n` read as relayed and `kevin+Codex` as human.) An OS account
    whose own name contains `+` therefore records no human labels.
    """
    if not actor or "+" not in actor:
        return None
    return actor.rpartition("+")[2] or "(unnamed)"


def is_human_label(ruling: dict | None) -> bool:
    """An approved or refused ruling recorded without a relaying seat."""
    return (
        ruling is not None
        and ruling["state"] in RULED_STATES
        and relaying_seat(ruling["ruled_by"]) is None
    )


# ------------------------------------------------------------- binding ----
@dataclass(frozen=True)
class Binding:
    kind: str
    locator: str
    sha256: str
    # The revision text a git binding was asked for ("feature/x"), so a reader
    # can later see where that name points now. It is never part of the
    # locator, which stays `<repo>@<full commit id>` because exports and
    # verifiers read it, and it never takes part in comparing bindings.
    requested_rev: str | None = field(default=None, compare=False)


def digest_file(path: str | Path) -> str:
    # The messages here and in `git_commit_sha` describe the read, not its
    # purpose: the same read serves raise ("cannot bind"), `show` and `decide`
    # ("CANNOT VERIFY"), so `resolve_binding` adds its own prefix.
    #
    # Every read, the is_file() check included, sits inside the try: an
    # over-long path or an unreadable directory raised OSError from is_file()
    # and crashed raise, show, decide and doctor with a traceback (re-review
    # R13). The path is ledger text, so it is quoted inert (R6).
    p = Path(path).expanduser()
    h = hashlib.sha256()
    try:
        if not p.is_file():
            raise JanusError(f"{_inert(p)} is not a readable file")
        with p.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
    except OSError as e:
        detail = e.strerror or type(e).__name__
        raise JanusError(f"{_inert(p)} is not readable ({detail})") from e
    return h.hexdigest()


_GIT_OBJECT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")
_HEX_PREFIX = re.compile(r"[0-9a-fA-F]{4,64}")


def _git_environment() -> dict[str, str]:
    """The caller's environment without GIT_*, and with replace objects off.

    A GIT_DIR, GIT_OBJECT_DIRECTORY or GIT_ALTERNATE_OBJECT_DIRECTORIES left in
    the caller's environment overrides `git -C <repo>`: a gate naming one
    repository bound a commit from another. GIT_REPLACE_REF_BASE moved the
    replace namespace. None of them are Janus's to inherit.
    """
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    return env


def _git(repo: Path, *argv: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["git", "-C", str(repo), *argv],
            capture_output=True,
            text=True,
            timeout=30,
            env=_git_environment(),
        )
    except subprocess.TimeoutExpired as e:
        raise GitUnavailableError(f"git did not answer within 30s in {_inert(repo)}") from e
    except OSError as e:
        # A missing git reached the caller as a FileNotFoundError traceback
        # (independent review L4); `show` must read CANNOT VERIFY instead.
        detail = e.strerror or type(e).__name__
        raise GitUnavailableError(f"could not run git ({detail})") from e


def git_commit_sha(repo: str | Path, rev: str) -> str:
    """The full commit id a revision names right now, or a JanusError.

    `--verify` makes git answer with exactly one object id or fail, and
    `--end-of-options` makes a revision that looks like an option a revision.
    Without them `rev-parse` echoes an unknown option such as `--git-dir^{commit}`
    and exits 0, so a gate bound the digest of that text, not of a commit. The
    answer must also be a full hex object id, so nothing else is ever bound.

    A repository with replace refs is refused. `git replace` makes `git show
    <commit>` display another object's bytes, so the human reviewed one tree
    while the bound commit, in any clone without the ref, holds another
    (re-review R4). Janus reads with replace objects off, and will not bind or
    verify while a ref under refs/replace/ exists.
    """
    repo = Path(repo).expanduser()
    replaced = _git(repo, "for-each-ref", "--format=%(refname)", "refs/replace/")
    if replaced.returncode == 0 and replaced.stdout.strip():
        raise JanusError(
            f"{_inert(repo)} has replace refs (git replace), so `git show` there can "
            "display bytes other than the commit holds. Janus binds and verifies a "
            "commit only where none exist: remove them with `git replace -d`, or use "
            "a clone without them"
        )
    p = _git(repo, "rev-parse", "--verify", "--quiet", "--end-of-options",
             f"{rev}^{{commit}}")
    sha = p.stdout.strip()
    if p.returncode != 0 or not _GIT_OBJECT_ID.fullmatch(sha):
        raise JanusError(f"git could not resolve {rev!r} to a commit in {repo}")
    return sha


def git_locator(locator: str) -> tuple[str, str]:
    """Split a stored git locator into its repository and revision."""
    repo, at, rev = locator.rpartition("@")
    if not at or not repo or not rev:
        raise JanusError(f"git binding locator {locator!r} is not '<repo>@<rev>'")
    return repo, rev


def digest_git_object(repo: str | Path, rev: str) -> str:
    """Bind a git revision by the commit's own object id, resolved to full sha.

    Binding a *commit* rather than a worktree digest is deliberate: the artifact
    under decision is usually "this exact commit", and a dirty worktree must not
    silently change what was approved.
    """
    # A git object id is sha-1 (40) today; the column wants a 64-char digest, so
    # we store the sha256 OF the object id. It still pins exact bytes, and it
    # keeps one digest column honest instead of two half-used ones.
    return hashlib.sha256(git_commit_sha(repo, rev).encode()).hexdigest()


def resolve_binding(kind: str | None, locator: str | None) -> Binding | None:
    if kind is None and locator is None:
        return None
    if kind is None or locator is None:
        raise JanusError("a binding needs both --bind-kind and --bind (or neither)")
    if kind in ("file", "git"):
        # A bound path is ledger text that show, doctor and every refusal
        # quote. A line break in it printed a fake ruling line once the file
        # was gone (re-review R6); readers escape, and new paths are refused.
        refuse_control_text("binding path", locator.rsplit("@", 1)[0]
                            if kind == "git" and "@" in locator else locator)
    if kind == "file":
        # ABSOLUTE, resolved at raise time. A relative locator is meaningless to
        # every reader but the one process that raised the gate: the first gate
        # raised by another seat (2026-08-24) bound "docs/adr/0054-....md" and
        # reads CANNOT VERIFY to anyone whose cwd differs. A binding exists to be
        # re-checked by someone else later, so it must not depend on where the
        # raiser happened to be standing.
        return Binding(kind, str(Path(locator).expanduser().resolve()),
                       _bind_read(digest_file, locator))
    if kind == "git":
        if "@" not in locator:
            raise JanusError("git binding locator must be '<repo>@<rev>'")
        repo, rev = locator.rsplit("@", 1)
        # The revision text is now kept (as `requested_rev`), so it is ledger
        # text a human reads, refused like every other field.
        refuse_control_text("git revision", rev)
        # Resolved at raise time in BOTH dimensions, and for two different
        # reasons. The repo path is made absolute for the same reason the file
        # branch above is. The revision is pinned to a concrete commit because
        # "<repo>@HEAD" binds a NAME, and invariant 2 is that a ruling binds a
        # digest and not a name: every later commit moves HEAD, so such a gate
        # reads BINDING NO LONGER MATCHES because the world moved at all, not
        # because the reviewed bytes changed. Drift that fires on unrelated
        # commits teaches the reader to ignore drift, which is worse than no
        # drift check. Found by adoption: gate g55daf244a78 bound "<repo>@HEAD"
        # and went void one unrelated commit later.
        #
        # The name itself is still worth keeping, beside the binding rather
        # than in it: "feature/x moved since you bound it" is the first thing a
        # consumer acting on a branch needs to hear (usability review U4).
        repo_abs = Path(repo).expanduser().resolve()
        sha = _bind_read(git_commit_sha, repo_abs, rev)
        names_commit = _HEX_PREFIX.fullmatch(rev) and sha.startswith(rev.lower())
        return Binding(kind, f"{repo_abs}@{sha}", hashlib.sha256(sha.encode()).hexdigest(),
                       requested_rev=None if names_commit else rev)
    if kind == "text":
        if locator == "":
            raise JanusError("cannot bind: a text binding needs the exact text, and it is "
                             "empty")
        try:
            data = locator.encode("utf-8")
        except UnicodeEncodeError as e:
            raise JanusError("cannot bind: the text is not valid UTF-8, so no approver "
                             "could give it back byte for byte") from e
        return Binding(kind, "inline", hashlib.sha256(data).hexdigest())
    raise JanusError(f"unknown binding kind {kind!r} (file | git | text)")


def _bind_read(read, *args) -> str:
    """Run a raise-time read, saying that the failure stops the binding."""
    try:
        return read(*args)
    except JanusError as e:
        # Same class, so a caller can still tell "git could not run" apart.
        raise type(e)(f"cannot bind: {e}") from e


def verify_binding(kind: str, locator: str, expected: str) -> tuple[bool | None, str]:
    """Re-derive a binding. Returns (matches, human sentence).

    `None` means "cannot tell" — which must never read as "fine". `janus show`
    prints this verbatim; Janus states the drift and stops there, because
    enforcing it would put Janus in the permission path.
    """
    matches, sentence, _live = _verify_binding(kind, locator, expected)
    return matches, sentence


# An inline text binding keeps the SHA-256 of the text and never the text:
# Janus does not store the artifact under decision (AGENTS.md). So nothing
# Janus prints can show a human what such a gate would approve, and before
# re-review R2 `decide` approved it anyway: a gate asking to publish "no data
# migration" approved text announcing one. An approval of a text-bound gate
# therefore carries the text the approver was given (close_gate's
# presented_text; the CLI's --expect-text and --expect-text-file). The digest
# is not enough: Janus prints it itself, so giving it back proves nothing.
TEXT_KEPT_AS_DIGEST = (
    "inline text — Janus keeps its SHA-256, not the text, so there is nothing "
    "live to re-check"
)


def _verify_binding(
    kind: str, locator: str, expected: str
) -> tuple[bool | None, str, str | None]:
    """`verify_binding`, plus the live digest when Janus could read one."""
    if kind == "text":
        return None, TEXT_KEPT_AS_DIGEST, None
    if kind not in {"file", "git"}:
        return None, f"unknown binding kind {kind!r}", None
    try:
        if kind == "git":
            commit = git_commit_sha(*git_locator(locator))
            actual = hashlib.sha256(commit.encode()).hexdigest()
        else:
            commit, actual = None, live_digest(kind, locator, expected)
    except JanusError as e:
        return None, f"CANNOT VERIFY — {e}", None
    if commit is not None and actual == expected:
        # A commit id names immutable bytes, so "the bound bytes are the live
        # bytes" was true and useless: the branch the consumer will act on can
        # have moved on while the bound commit still exists (review U4).
        return True, git_match_sentence(commit), actual
    matches, sentence = compare_binding(expected, actual)
    return matches, sentence, actual


def git_match_sentence(commit: str) -> str:
    return (
        f"bound commit {commit[:12]} is unchanged — the consumer must act on "
        "exactly that commit, not on a branch name"
    )


BINDING_STATUSES = ("match", "drift", "cannot_verify", "unbound")


@dataclass(frozen=True)
class BindingCheck:
    """One re-check of a gate's binding, in the words and the data `show` uses.

    `status` is one of BINDING_STATUSES. `basis` names the recorded digest the
    live one was compared with: the raise-time one, or the ruling-time one once
    a ruling recorded bytes. `live_sha256` is None when nothing could be read,
    and always for inline text, which has nothing live to re-read.
    """

    status: str
    basis: str | None
    expected_sha256: str | None
    live_sha256: str | None
    sentence: str


def check_binding(gate: dict) -> BindingCheck:
    if not gate.get("binding_sha256"):
        return BindingCheck("unbound", None, None, None,
                            "no binding — a ruling on this gate binds no bytes")
    expected, basis = binding_basis(gate)
    matches, sentence, live = _verify_binding(
        gate["binding_kind"], gate["binding_locator"], expected)
    status = {True: "match", False: "drift", None: "cannot_verify"}[matches]
    return BindingCheck(status, basis, expected, live, sentence)


BINDING_DRIFT = (
    "BINDING NO LONGER MATCHES — the artifact changed since it was bound. "
    "The binding still identifies the earlier bytes; it does not follow "
    "later changes."
)


def compare_binding(expected: str, actual: str) -> tuple[bool, str]:
    """Compare a digest already read with the one a binding expects."""
    if actual == expected:
        return True, "binding matches: the bound bytes are the live bytes"
    return False, BINDING_DRIFT


def live_digest(kind: str, locator: str, stored: str) -> str:
    """The digest the bound artifact has right now, in the form a ruling records.

    Raises JanusError when the artifact cannot be read or the kind is unknown.
    An inline text binding has nothing live to re-read, so its digest is the
    one stored at raise time.
    """
    if kind == "file":
        return digest_file(locator)
    if kind == "git":
        return digest_git_object(*git_locator(locator))
    if kind == "text":
        return stored
    raise JanusError(f"unknown binding kind {kind!r}")


# The revision a git binding was asked for travels beside the binding, as a
# typed audit event written in the raise transaction. The locator keeps its
# `<repo>@<full commit id>` shape, which exports and verifiers read, so no
# column, migration or export shape changes, and an older ledger simply has no
# such event. Export v1 already carries every gate's audit events as data.
BINDING_REF_VERB = "binding_ref"
BINDING_REF_SCHEMA = "janus.binding-ref.v1"


def _binding_ref_detail(binding: Binding) -> str:
    _repo, commit = git_locator(binding.locator)
    return json.dumps(
        {"schema": BINDING_REF_SCHEMA, "requested": binding.requested_rev, "commit": commit},
        sort_keys=True, separators=(",", ":"),
    )


def requested_git_ref(conn: sqlite3.Connection, gate: dict) -> str | None:
    """The revision text the raiser bound a git gate with, if Janus recorded it.

    Advisory only: it explains where the bound commit came from and is never
    used to find the bound bytes. An event that does not describe this gate's
    own binding, as recorded by its raiser, is ignored rather than shown.
    """
    if gate.get("binding_kind") != "git" or not gate.get("binding_locator"):
        return None
    row = conn.execute(
        "SELECT actor, detail FROM audit_events WHERE gate_id = ? AND verb = ?"
        " ORDER BY id LIMIT 1", (gate["id"], BINDING_REF_VERB)).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(row["detail"])
        _repo, commit = git_locator(gate["binding_locator"])
    except (TypeError, ValueError, JanusError):
        return None
    if (
        not isinstance(payload, dict)
        or set(payload) != {"schema", "requested", "commit"}
        or payload["schema"] != BINDING_REF_SCHEMA
        or payload["commit"] != commit
        or not isinstance(payload["requested"], str)
        or not payload["requested"]
        or row["actor"] != gate["raised_by"]
    ):
        return None
    return payload["requested"]


def git_binding_detail(conn: sqlite3.Connection, gate: dict) -> dict | None:
    """For a git binding: the bound commit, the name it was asked for, and
    where that name points now.

    `requested_ref_state` is `unchanged` (the name still points at the bound
    commit), `moved`, `gone` (it no longer resolves), `unknown` (git could not
    run), or None when no name was recorded. The name is re-resolved only
    through `git_commit_sha`, whose `--verify --end-of-options` keeps a stored
    name from ever being read as an option.
    """
    if gate.get("binding_kind") != "git" or not gate.get("binding_locator"):
        return None
    try:
        repo, rev = git_locator(gate["binding_locator"])
    except JanusError:
        return None
    commit = rev if _GIT_OBJECT_ID.fullmatch(rev) else None
    ref = requested_git_ref(conn, gate)
    now, state = None, None
    if ref is not None:
        try:
            now = git_commit_sha(repo, ref)
            state = "unchanged" if now == commit else "moved"
        except GitUnavailableError:
            state = "unknown"
        except JanusError:
            state = "gone"
    return {
        "commit": commit,
        "requested_ref": ref,
        "requested_ref_now": now,
        "requested_ref_state": state,
    }


def binding_basis(gate: dict) -> tuple[str | None, str]:
    """Return the digest current applicability is compared with, and its basis.

    An open gate names the bytes present when it was raised.  A ruled gate names
    the bytes present when the human actually ruled, which may be different.
    Confusing those two makes a legitimate pre-ruling edit look like post-ruling
    drift and is especially misleading once delivery evidence exists.
    """
    ruling = gate.get("ruling")
    if ruling and ruling["state"] in RULED_STATES and ruling["bound_sha256"]:
        return ruling["bound_sha256"], "ruling"
    return gate.get("binding_sha256"), "raise"


# ------------------------------------------------------------ database ----
def storage_path(db_path: Path | None = None) -> Path:
    """Return one absolute, lexically normalized path without following links."""
    expanded = Path(db_path or DEFAULT_DB).expanduser()
    return Path(os.path.abspath(expanded))


def _checksum(sql: str) -> str:
    return hashlib.sha256(sql.encode()).hexdigest()


def _lstat(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        detail = exc.strerror or type(exc).__name__
        raise StorageBoundaryError(
            f"cannot inspect storage path {path}: {detail}"
        ) from exc


def _effective_uid() -> int:
    try:
        return os.geteuid()
    except AttributeError as exc:
        raise StorageBoundaryError(
            "ledger privacy requires POSIX ownership and mode semantics"
        ) from exc


def _directory_chain_finding(
    leaf: Path, *, private_leaf: bool, protect_child: bool = False
) -> str | None:
    """Explain why another OS user could replace an entry in ``leaf``'s path."""
    entries: list[tuple[Path, os.stat_result]] = []
    cursor = leaf
    while True:
        info = _lstat(cursor)
        if info is None:
            return f"directory does not exist: {cursor}"
        if stat.S_ISLNK(info.st_mode):
            return f"directory path contains a symbolic link: {cursor}"
        if not stat.S_ISDIR(info.st_mode):
            return f"directory path contains a non-directory: {cursor}"
        entries.append((cursor, info))
        if cursor == cursor.parent:
            break
        cursor = cursor.parent

    expected_uid = _effective_uid()
    for target, info in entries:
        if info.st_uid not in {0, expected_uid}:
            return (
                f"directory owner uid {info.st_uid} is neither root nor process uid "
                f"{expected_uid}: {target}"
            )

    leaf_mode = stat.S_IMODE(entries[0][1].st_mode)
    if private_leaf:
        if entries[0][1].st_uid != expected_uid:
            return f"ledger directory is not owned by process uid {expected_uid}: {leaf}"
        if leaf_mode != PRIVATE_DIRECTORY_MODE:
            return (
                f"ledger directory mode {leaf_mode:04o} (expected 0700): {leaf}"
            )

    # A writable parent controls the name of its child. Sticky directories such
    # as /tmp are the exception: another unprivileged user cannot replace a
    # child owned by this user (or root). This turns the pathname reopen between
    # os.open and SQLite into a same-user/root race, both inside the threat model.
    if protect_child and (leaf_mode & 0o022) and not (leaf_mode & stat.S_ISVTX):
        return f"directory permits another OS user to replace a child entry: {leaf}"
    for (child, child_info), (parent, parent_info) in zip(entries, entries[1:]):
        parent_mode = stat.S_IMODE(parent_info.st_mode)
        if not (parent_mode & 0o022):
            continue
        if parent_mode & stat.S_ISVTX and child_info.st_uid in {0, expected_uid}:
            continue
        return f"directory permits another OS user to replace {child.name}: {parent}"
    return None


def _missing_parents(parent: Path) -> tuple[list[Path], Path]:
    missing: list[Path] = []
    cursor = parent
    while _lstat(cursor) is None:
        missing.append(cursor)
        if cursor == cursor.parent:
            break
        cursor = cursor.parent
    return missing, cursor


def _new_storage_parent_finding(parent: Path) -> str | None:
    missing, anchor = _missing_parents(parent)
    finding = _directory_chain_finding(
        anchor,
        private_leaf=not missing,
        protect_child=bool(missing),
    )
    return finding


def _create_private_parents(parent: Path) -> None:
    """Create every missing parent privately without changing existing paths.

    ``Path.mkdir(parents=True, mode=...)`` deliberately ignores ``mode`` for
    intermediate parents, so using it here would expose a nested ledger when
    the caller has a permissive umask.
    Source: https://docs.python.org/3.11/library/pathlib.html#pathlib.Path.mkdir
    """
    missing, _ = _missing_parents(parent)
    finding = _new_storage_parent_finding(parent)
    if finding:
        raise StorageBoundaryError(
            f"cannot create a private ledger: {finding}", finding=finding
        )
    for directory in reversed(missing):
        try:
            directory.mkdir(mode=PRIVATE_DIRECTORY_MODE)
        except FileExistsError:
            info = _lstat(directory)
            if (
                info is None
                or not stat.S_ISDIR(info.st_mode)
                or stat.S_ISLNK(info.st_mode)
                or info.st_uid != _effective_uid()
                or stat.S_IMODE(info.st_mode) != PRIVATE_DIRECTORY_MODE
            ):
                finding = f"unsafe directory appeared: {directory}"
                raise StorageBoundaryError(
                    f"cannot create a private ledger: {finding}", finding=finding
                )
            continue
        except OSError as exc:
            detail = exc.strerror or type(exc).__name__
            raise StorageBoundaryError(
                f"cannot create ledger directory {directory}: {detail}"
            ) from exc
        # mkdir combines mode with umask. Widen only the directory this process
        # just created to the exact owner-only contract; existing paths are never
        # repaired as a side effect of opening Janus.
        try:
            directory.chmod(PRIVATE_DIRECTORY_MODE)
        except OSError as exc:
            detail = exc.strerror or type(exc).__name__
            raise StorageBoundaryError(
                f"cannot secure new ledger directory {directory}: {detail}"
            ) from exc
    finding = _directory_chain_finding(parent, private_leaf=True)
    if finding:
        raise StorageBoundaryError(
            f"cannot create a private ledger: {finding}", finding=finding
        )


def _unlink_created_file(path: Path, created: os.stat_result) -> bool:
    """Remove only the directory entry that still names our exact new inode."""
    try:
        current = _lstat(path)
    except StorageBoundaryError:
        # Cleanup uncertainty must preserve both the entry and the primary
        # hardening refusal. It can never justify unlinking an unverified name.
        return False
    if current is None:
        return True
    if (
        not stat.S_ISREG(current.st_mode)
        or current.st_dev != created.st_dev
        or current.st_ino != created.st_ino
        or current.st_nlink != 1
    ):
        return False
    try:
        path.unlink()
    except OSError:
        return False
    return True


def _create_private_database(path: Path) -> None:
    """Reserve a new ledger as owner-only before SQLite can create it broadly."""
    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags, PRIVATE_FILE_MODE)
    except FileExistsError as exc:
        finding = f"database path appeared during private creation: {path}"
        raise StorageBoundaryError(
            f"{finding}; inspect and retry", finding=finding
        ) from exc
    except OSError as exc:
        detail = exc.strerror or type(exc).__name__
        raise StorageBoundaryError(
            f"cannot create ledger file {path}: {detail}"
        ) from exc

    def close_descriptor() -> OSError | None:
        nonlocal descriptor
        current = descriptor
        descriptor = -1
        try:
            os.close(current)
        except OSError as exc:
            return exc
        return None

    try:
        created = os.fstat(descriptor)
    except OSError as exc:
        close_error = close_descriptor()
        detail = exc.strerror or type(exc).__name__
        close_detail = ""
        if close_error:
            close_detail = f"; descriptor close also failed: {close_error}"
        raise StorageBoundaryError(
            f"cannot inspect newly created ledger {path}: {detail}{close_detail}; "
            "the private entry was retained for operator inspection"
        ) from exc

    # os.open applies umask to its mode. fchmod operates on the descriptor that
    # won O_EXCL, avoiding a close/reopen pathname race and making the new file
    # exactly 0600 even under an over-restrictive ambient umask.
    # Sources: https://docs.python.org/3.11/library/os.html#os.open
    #          https://docs.python.org/3.11/library/os.html#os.fchmod
    hardening_error: BaseException | None = None
    close_error: OSError | None = None
    try:
        os.fchmod(descriptor, PRIVATE_FILE_MODE)
    except (AttributeError, OSError) as exc:
        hardening_error = exc
    finally:
        close_error = close_descriptor()

    if hardening_error:
        removed = _unlink_created_file(path, created)
        suffix = "" if removed else "; the created entry could not be safely removed"
        if close_error:
            suffix += f"; descriptor close also failed: {close_error}"
        raise StorageBoundaryError(
            f"cannot secure new ledger {path}{suffix}"
        ) from hardening_error
    if close_error:
        detail = close_error.strerror or type(close_error).__name__
        raise StorageBoundaryError(
            f"cannot finalize new ledger {path}: {detail}; "
            "the private entry was retained for operator inspection"
        ) from close_error

    current = _lstat(path)
    if (
        current is None
        or not stat.S_ISREG(current.st_mode)
        or current.st_dev != created.st_dev
        or current.st_ino != created.st_ino
        or current.st_uid != _effective_uid()
        or current.st_nlink != 1
        or stat.S_IMODE(current.st_mode) != PRIVATE_FILE_MODE
    ):
        removed = _unlink_created_file(path, created)
        suffix = "" if removed else "; the created entry could not be safely removed"
        raise StorageBoundaryError(
            f"new ledger failed its identity check: {path}{suffix}"
        )


def storage_open_blocker(db_path: Path | None = None) -> str | None:
    """Return a path-identity reason SQLite must not open, without repairing it."""
    path = storage_path(db_path)
    info = _lstat(path)
    if info is None:
        return f"database is missing: {path}"
    if stat.S_ISLNK(info.st_mode):
        return f"database is a symbolic link: {path}"
    if not stat.S_ISREG(info.st_mode):
        return f"database is not a regular file: {path}"
    expected_uid = _effective_uid()
    if info.st_uid != expected_uid:
        return (
            f"database owner uid {info.st_uid} does not match process uid "
            f"{expected_uid}: {path}"
        )
    if info.st_nlink != 1:
        return f"database has {info.st_nlink} hard links (expected 1): {path}"
    database_mode = stat.S_IMODE(info.st_mode)
    if database_mode != PRIVATE_FILE_MODE:
        return f"database mode {database_mode:04o} (expected 0600): {path}"
    chain_finding = _directory_chain_finding(
        path.parent,
        private_leaf=True,
    )
    if chain_finding:
        return chain_finding
    for suffix, label in (
        ("-wal", "WAL"),
        ("-shm", "shared memory"),
        ("-journal", "rollback journal"),
    ):
        sidecar = Path(f"{path}{suffix}")
        sidecar_info = _lstat(sidecar)
        if sidecar_info is None:
            continue
        if stat.S_ISLNK(sidecar_info.st_mode):
            return f"{label} is a symbolic link: {sidecar}"
        if not stat.S_ISREG(sidecar_info.st_mode):
            return f"{label} is not a regular file: {sidecar}"
        if sidecar_info.st_uid != expected_uid:
            return (
                f"{label} owner uid {sidecar_info.st_uid} does not match process uid "
                f"{expected_uid}: {sidecar}"
            )
        if sidecar_info.st_nlink != 1:
            return f"{label} has {sidecar_info.st_nlink} hard links (expected 1): {sidecar}"
        sidecar_mode = stat.S_IMODE(sidecar_info.st_mode)
        if sidecar_mode != PRIVATE_FILE_MODE:
            return f"{label} mode {sidecar_mode:04o} (expected 0600): {sidecar}"
    return None


def storage_privacy_findings(db_path: Path | None = None) -> list[str]:
    """Return explicit ownership/type/mode findings for the active DB family.

    Inspection is deliberately non-repairing. Existing storage may be live;
    changing it inside ``doctor`` would turn a diagnostic into a migration.
    """
    path = storage_path(db_path)
    findings: list[str] = []
    expected_uid = _effective_uid()

    def inspect_file(
        label: str,
        target: Path,
        expected_mode: int,
        *,
        required: bool,
    ) -> None:
        try:
            info = _lstat(target)
        except StorageBoundaryError as exc:
            findings.append(exc.finding)
            return
        if info is None:
            if required:
                findings.append(f"{label} is missing: {target}")
            return
        if stat.S_ISLNK(info.st_mode):
            findings.append(f"{label} is a symbolic link: {target}")
            return
        if not stat.S_ISREG(info.st_mode):
            findings.append(f"{label} is not a regular file: {target}")
            return
        if info.st_uid != expected_uid:
            findings.append(
                f"{label} owner uid {info.st_uid} does not match process uid "
                f"{expected_uid}: {target}"
            )
        actual_mode = stat.S_IMODE(info.st_mode)
        if actual_mode != expected_mode:
            findings.append(
                f"{label} mode {actual_mode:04o} (expected {expected_mode:04o}): {target}"
            )
        if info.st_nlink != 1:
            findings.append(f"{label} has {info.st_nlink} hard links (expected 1): {target}")

    try:
        directory_finding = _directory_chain_finding(path.parent, private_leaf=True)
    except StorageBoundaryError as exc:
        findings.append(exc.finding)
    else:
        if directory_finding:
            findings.append(directory_finding)
    inspect_file("database", path, PRIVATE_FILE_MODE, required=True)
    for suffix, label in (
        ("-wal", "WAL"),
        ("-shm", "shared memory"),
        ("-journal", "rollback journal"),
    ):
        inspect_file(
            label,
            Path(f"{path}{suffix}"),
            PRIVATE_FILE_MODE,
            required=False,
        )
    return findings


def _connect_existing_path(path: Path) -> sqlite3.Connection:
    """Open and migrate one normalized existing path; never create its database."""
    blocker = storage_open_blocker(path)
    if blocker:
        raise StorageBoundaryError(
            f"refusing unsafe ledger path: {blocker}", finding=blocker
        )
    try:
        conn = sqlite3.connect(f"{path.as_uri()}?mode=rw", uri=True)
    except sqlite3.Error as exc:
        raise StorageBoundaryError(f"cannot open ledger {path}: {exc}") from exc

    def close_after_failed_setup() -> None:
        try:
            conn.close()
        except sqlite3.Error:
            # Preserve the refusal that explains why setup failed. Cleanup must
            # not replace the primary operator-facing diagnosis.
            pass

    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        # A REPLACE that deletes a conflicting row fires DELETE triggers only
        # with recursive triggers on; 0007 also refuses the conflicting insert
        # itself, for writers that do not set this.
        conn.execute("PRAGMA recursive_triggers = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        migrate(conn)
    except JanusError:
        close_after_failed_setup()
        raise
    except sqlite3.Error as exc:
        close_after_failed_setup()
        raise JanusError(f"cannot initialize ledger {path}: {exc}") from exc
    return conn


def connect_existing(db_path: Path | None = None) -> sqlite3.Connection:
    """Open an existing ledger only, preserving absence as a refusal."""
    return _connect_existing_path(storage_path(db_path))


def connect(db_path: Path | None = None) -> sqlite3.Connection:
    """Open (creating if needed) and migrate forward. Never migrates backward."""
    path = storage_path(db_path)
    initially_missing = _lstat(path) is None
    if initially_missing:
        blocker = _new_storage_parent_finding(path.parent)
        if blocker:
            raise StorageBoundaryError(
                f"refusing unsafe new ledger path: {blocker}", finding=blocker
            )
        _create_private_parents(path.parent)
        _create_private_database(path)
    return _connect_existing_path(path)


def migrate(conn: sqlite3.Connection) -> list[str]:
    """Apply pending migrations in order, recording each one's checksum.

    A migration whose recorded checksum no longer matches its file is a hard
    refusal: the migration history is a high-integrity surface, and silently
    accepting an edited migration is how two databases claiming the same version
    end up shaped differently.
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        " version TEXT PRIMARY KEY, applied_at TEXT NOT NULL, checksum TEXT NOT NULL)"
    )
    applied = {r["version"]: r["checksum"] for r in conn.execute(
        "SELECT version, checksum FROM schema_migrations")}
    run: list[str] = []
    for f in sorted(MIGRATIONS_DIR.glob("*.sql")):
        version, sql = f.stem, f.read_text()
        digest = _checksum(sql)
        if version in applied:
            if applied[version] != digest:
                raise JanusError(
                    f"migration {version} has changed since it was applied "
                    f"(recorded {applied[version][:12]}, file {digest[:12]}). "
                    "Migrations are forward-only; add a new one."
                )
            continue
        # One transaction per migration: its statements and its history row
        # commit together or not at all. executescript() autocommits each
        # statement of a script that does not open its own transaction, so a
        # crash part-way through left half a schema and no history row, and
        # every later open failed on "already exists". 0006 and later open
        # the transaction themselves; the migrator opens it for the others and
        # always closes it.
        opens_own = _OPENS_TRANSACTION.search(sql) is not None
        script = (
            ("" if opens_own else "BEGIN IMMEDIATE;\n")
            + sql
            + "\n;\nINSERT INTO schema_migrations (version, applied_at, checksum)"
            + f" VALUES ({_sql_text(version)}, {_sql_text(now())}, {_sql_text(digest)});"
            + "\nCOMMIT;"
        )
        try:
            conn.executescript(script)
        except sqlite3.Error:
            if conn.in_transaction:
                conn.rollback()
            # Another process may have applied this migration between our read
            # and our write lock. Its row, with the same checksum, is success.
            row = conn.execute(
                "SELECT checksum FROM schema_migrations WHERE version = ?", (version,)
            ).fetchone()
            if row is not None and row["checksum"] == digest:
                continue
            raise
        run.append(version)
    return run


# A trigger statement as the packaged migrations write it: CREATE TRIGGER
# through the END that closes its body. Janus's trigger bodies hold no nested
# END, so the first one closes the statement.
_TRIGGER_STATEMENT = re.compile(
    r"CREATE\s+TRIGGER\s+(?:IF\s+NOT\s+EXISTS\s+)?(\w+)\b.*?\bEND\b",
    re.IGNORECASE | re.DOTALL,
)


_SQL_QUOTES = {"'": "'", '"': '"', "`": "`", "[": "]"}


def _normalized_sql(sql: str) -> str:
    """SQL with comments removed and whitespace collapsed, literals untouched.

    It reads the text as SQLite's tokenizer does: a quoted string or
    identifier is copied whole, and only `--` and `/* */` outside one is a
    comment. Stripping `--` to the end of the line wherever it appeared also
    ate code after a `--` inside a string literal, so a guard rewritten never
    to fire normalized to its packaged text and `doctor` reported the
    triggers matching (re-review R3).
    """
    out: list[str] = []

    def space() -> None:
        if out and out[-1] != " ":
            out.append(" ")

    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch in _SQL_QUOTES:
            close, j = _SQL_QUOTES[ch], i + 1
            while j < n:
                if sql[j] == close:
                    if close != "]" and sql.startswith(close * 2, j):
                        j += 2  # a doubled quote is part of the literal
                        continue
                    break
                j += 1
            out.append(sql[i:j + 1])
            i = j + 1
        elif sql.startswith("--", i):
            end = sql.find("\n", i)
            i = n if end < 0 else end
            space()
        elif sql.startswith("/*", i):
            end = sql.find("*/", i + 2)
            i = n if end < 0 else end + 2
            space()
        elif ch.isspace():
            space()
            i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out).strip().rstrip(";").strip()


def expected_triggers() -> dict[str, str]:
    """Every trigger the packaged migrations create, by name, as normalized SQL."""
    found: dict[str, str] = {}
    for f in sorted(MIGRATIONS_DIR.glob("*.sql")):
        for match in _TRIGGER_STATEMENT.finditer(f.read_text()):
            found[match.group(1)] = _normalized_sql(match.group(0))
    return found


def trigger_findings(conn: sqlite3.Connection) -> list[str]:
    """Differences between the ledger's triggers and the packaged migrations'.

    The refusals that make the ledger append-only are triggers; a dropped or
    rewritten one leaves every row writable while the rest of the ledger looks
    healthy. Only migrations this ledger has applied are expected.
    """
    applied = {r["version"] for r in conn.execute("SELECT version FROM schema_migrations")}
    expected: dict[str, str] = {}
    for f in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if f.stem in applied:
            for match in _TRIGGER_STATEMENT.finditer(f.read_text()):
                expected[match.group(1)] = _normalized_sql(match.group(0))
    present = {
        r["name"]: _normalized_sql(r["sql"] or "")
        for r in conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'trigger'")
    }
    findings = [f"trigger {name} is missing" for name in sorted(set(expected) - set(present))]
    findings += [
        f"trigger {name} differs from its migration"
        for name in sorted(set(expected) & set(present))
        if expected[name] != present[name]
    ]
    findings += [
        f"trigger {name} is not created by any applied migration"
        for name in sorted(set(present) - set(expected))
    ]
    return findings


_INDEX_STATEMENT = re.compile(
    r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?(\w+)\s+ON\s+[^;]*",
    re.IGNORECASE,
)


def index_findings(conn: sqlite3.Connection) -> list[str]:
    """Indexes that differ from the packaged migrations'.

    A UNIQUE index a writer adds gives a REPLACE a conflict that deletes a row
    with no trigger firing; 0010 refuses every insert into a table while it
    carries one, and this names it. Indexes SQLite creates for a table's own
    constraints (no SQL text) are not listed.
    """
    applied = {r["version"] for r in conn.execute("SELECT version FROM schema_migrations")}
    expected: dict[str, str] = {}
    for f in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if f.stem in applied:
            # Comments and trigger bodies quote index text; only statements count.
            text = _TRIGGER_STATEMENT.sub(" ", re.sub(r"--[^\n]*", " ", f.read_text()))
            for match in _INDEX_STATEMENT.finditer(text):
                expected[match.group(1)] = _normalized_sql(match.group(0))
    present = {
        r["name"]: (r["tbl_name"], _normalized_sql(r["sql"]))
        for r in conn.execute(
            "SELECT name, tbl_name, sql FROM sqlite_master WHERE type = 'index'"
            " AND sql IS NOT NULL")
    }
    findings = [f"index {name} is missing" for name in sorted(set(expected) - set(present))]
    findings += [
        f"index {_inert(name)} on {_inert(present[name][0])} differs from its migration"
        for name in sorted(set(expected) & set(present))
        if expected[name] != present[name][1]
    ]
    findings += [
        f"index {_inert(name)} on {_inert(present[name][0])} is not created by any "
        "applied migration; Janus refuses writes to that table until it is dropped"
        for name in sorted(set(present) - set(expected))
    ]
    return findings


_ROWID_TABLES = ("gates", "gate_options", "rulings", "schema_migrations",
                 "audit_events", "observations", "check_revisions")


def rowid_findings(conn: sqlite3.Connection) -> list[str]:
    """Rows stored below rowid 1, which SQLite never assigns and 0010 refuses.

    Only a writer that named the rowid before 0010 can have put one there.
    """
    findings = []
    for table in _ROWID_TABLES:
        count = conn.execute(f"SELECT COUNT(*) FROM {table} WHERE rowid < 1").fetchone()[0]
        if count:
            findings.append(f"{table} holds {count} row(s) below rowid 1, which no Janus "
                            "writer stores")
    return findings


def foreign_key_findings(conn: sqlite3.Connection) -> list[str]:
    """Rows that point at a gate the ledger does not hold.

    Janus has enforced foreign keys on every write since its first release,
    so only another writer, with foreign keys off, can leave one: a decoy
    ruling, option, observation or check for a gate that never existed.
    """
    counts: dict[tuple[str, str], int] = {}
    for row in conn.execute("PRAGMA foreign_key_check"):
        key = (row[0], row[2])
        counts[key] = counts.get(key, 0) + 1
    return [
        f"{table} holds {count} row(s) pointing at a missing {parent} row, which no "
        "Janus writer leaves"
        for (table, parent), count in sorted(counts.items())
    ]


def schema_findings(conn: sqlite3.Connection) -> list[str]:
    """Tables that differ from the packaged migrations', and file damage.

    A renamed column, a dropped constraint or a rebuilt table passed `doctor`,
    and `show` then crashed with a KeyError (re-review L3). The expected
    definitions come from applying the packaged migrations to an empty
    in-memory database, compared as SQL, as triggers are.
    """
    findings = []
    damage = [row[0] for row in conn.execute("PRAGMA quick_check")]
    if damage != ["ok"]:
        findings.append("SQLite's quick_check reports damage: "
                        + _inert("; ".join(damage[:3])))
    tables = ("SELECT name, sql FROM sqlite_master WHERE type = 'table'"
              " AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\'")
    reference = sqlite3.connect(":memory:")
    reference.row_factory = sqlite3.Row
    try:
        migrate(reference)
        expected = {r["name"]: _normalized_sql(r["sql"]) for r in reference.execute(tables)}
    finally:
        reference.close()
    present = {r["name"]: _normalized_sql(r["sql"] or "") for r in conn.execute(tables)}
    findings += [f"table {name} is missing" for name in sorted(set(expected) - set(present))]
    findings += [
        f"table {name} differs from the packaged migrations"
        for name in sorted(set(expected) & set(present))
        if expected[name] != present[name]
    ]
    findings += [
        f"table {_inert(name)} is not created by any applied migration"
        for name in sorted(set(present) - set(expected))
    ]
    return findings


def closing_disagreement(
    terminal: tuple[str, str, str] | None,
    events: Iterable[tuple[str, str, str | None]],
) -> str | None:
    """Why a gate's terminal row and its audit log disagree, or None.

    `terminal` is the row's (state, actor, reason), None for an open gate;
    `events` are the gate's audit events as (verb, actor, detail). Every
    writer since the first release has written the terminal row and one audit
    event with verb = state, the same actor and detail = reason[:120], in one
    transaction (close_gate). A row rewritten after that — the REPLACE of
    independent re-review R1 turned an approval into a refusal — no longer
    matches the event beside it, so `doctor` and the exporter both refuse to
    vouch for it. It compares what the audit event records: state, actor and
    the first 120 characters of the reason, not an option or a digest. A
    rewrite of both rows together is not caught here; only an earlier export
    or backup shows it.
    """
    closing = [event for event in events if event[0] in TERMINAL_STATES]
    if terminal is None:
        if closing:
            return f"it is open, but its audit log records it {closing[0][0]}"
        return None
    state, actor, reason = terminal
    if not closing:
        return f"its {state} row has no closing audit event"
    if len(closing) > 1:
        return f"its audit log records {len(closing)} closing events, not one"
    verb, by, detail = closing[0]
    if verb != state:
        return f"its terminal row says {state}, its closing audit event says {verb}"
    if by != actor:
        return f"its {state} row and its closing audit event name different actors"
    if detail != reason[:120]:
        return f"its {state} row and its closing audit event give different reasons"
    return None


def closing_findings(conn: sqlite3.Connection) -> list[str]:
    """Gates whose terminal row disagrees with its closing audit event."""
    terminal: dict[str, tuple[str, str, str]] = {
        r["gate_id"]: (r["state"], r["ruled_by"], r["reason"])
        for r in conn.execute("SELECT gate_id, state, ruled_by, reason FROM rulings")
    }
    events: dict[str, list[tuple[str, str, str | None]]] = {}
    marks = ",".join("?" for _ in TERMINAL_STATES)
    for r in conn.execute(
        f"SELECT gate_id, verb, actor, detail FROM audit_events WHERE verb IN ({marks})"
        " AND gate_id IS NOT NULL ORDER BY id", TERMINAL_STATES,
    ):
        events.setdefault(r["gate_id"], []).append((r["verb"], r["actor"], r["detail"]))
    gates = {r["id"] for r in conn.execute("SELECT id FROM gates")}
    findings = []
    for gate_id in sorted(set(terminal) | set(events)):
        if gate_id not in gates:
            findings.append(f"{_inert(gate_id)} — a terminal row or closing event "
                            "names a gate that does not exist")
            continue
        why = closing_disagreement(terminal.get(gate_id), events.get(gate_id, []))
        if why is not None:
            findings.append(f"{_inert(gate_id)} — {why}")
    return findings


# A migration that opens its own transaction says so on a line of its own
# (0006 onward). Trigger bodies use "BEGIN SELECT ..." or "BEGIN" followed by
# statements, never "BEGIN IMMEDIATE;".
_OPENS_TRANSACTION = re.compile(r"(?im)^\s*BEGIN\s+IMMEDIATE\s*;")


def _sql_text(value: str) -> str:
    """A SQL string literal for a value the migrator itself produced."""
    return "'" + value.replace("'", "''") + "'"


def audit(conn: sqlite3.Connection, actor: str, verb: str,
          gate_id: str | None = None, detail: str | None = None) -> int:
    cursor = conn.execute(
        "INSERT INTO audit_events (at, actor, verb, gate_id, detail) VALUES (?,?,?,?,?)",
        (now(), actor, verb, gate_id, detail),
    )
    return int(cursor.lastrowid)


# ---------------------------------------------------- decision learning ----
def _decision_token(value: str, label: str) -> str:
    if not isinstance(value, str):
        raise JanusError(f"{label} must be a string")
    normalized = value.strip().lower()
    if not _CONTEXT_TOKEN_RE.fullmatch(normalized):
        raise JanusError(
            f"{label} must be a lowercase label (a-z0-9._-, max 64)"
        )
    return normalized


def _decision_context(
    *,
    project: str,
    action_class: str,
    environment: str,
    facts: dict[str, bool | None],
    evidence_refs: list[str] | None,
) -> dict:
    unknown = set(facts) - set(DECISION_FACTS)
    if unknown:
        raise JanusError(f"unknown decision fact(s): {', '.join(sorted(unknown))}")
    normalized_facts = {name: facts.get(name) for name in DECISION_FACTS}
    if any(
        value is not None and not isinstance(value, bool)
        for value in normalized_facts.values()
    ):
        raise JanusError("decision facts must be true, false, or unknown")
    if not isinstance(environment, str):
        raise JanusError("environment must be a string")
    environment = environment.strip().lower()
    if environment not in DECISION_ENVIRONMENTS:
        raise JanusError(
            f"environment must be one of {', '.join(DECISION_ENVIRONMENTS)}"
        )
    refs: list[str] = []
    for value in evidence_refs or []:
        if not isinstance(value, str):
            raise JanusError("evidence references must be strings")
        ref = value.strip()
        if not ref or len(ref) > 280 or any(ord(char) < 32 for char in ref):
            raise JanusError("evidence references must be 1-280 printable characters")
        if ref in refs:
            raise JanusError(f"duplicate evidence reference: {ref}")
        refs.append(ref)
    if len(refs) > 16:
        raise JanusError("a decision context may cite at most 16 evidence references")
    return {
        "schema": DECISION_CONTEXT_SCHEMA,
        "project": _decision_token(project, "project"),
        "action_class": _decision_token(action_class, "action class"),
        "environment": environment,
        "facts": normalized_facts,
        "evidence_refs": refs,
    }


def _decode_json_detail(row: sqlite3.Row | dict, expected_schema: str) -> dict:
    try:
        payload = json.loads(row["detail"])
    except (TypeError, json.JSONDecodeError) as exc:
        raise JanusError(
            f"decision-learning event {row['id']} has invalid JSON"
        ) from exc
    if not isinstance(payload, dict) or payload.get("schema") != expected_schema:
        raise JanusError(
            f"decision-learning event {row['id']} has an incompatible schema"
        )
    return payload


def _decode_context_event(row: sqlite3.Row | dict) -> dict:
    from .canonical import canonical_json

    payload = _decode_json_detail(row, DECISION_CONTEXT_EVENT_SCHEMA)
    if set(payload) != {"schema", "context", "context_sha256"}:
        raise JanusError(f"decision context event {row['id']} has incompatible fields")
    context = payload["context"]
    if not isinstance(context, dict) or set(context) != {
        "schema", "project", "action_class", "environment", "facts", "evidence_refs"
    }:
        raise JanusError(f"decision context event {row['id']} has incompatible context")
    if not isinstance(context.get("facts"), dict) or set(context["facts"]) != set(
        DECISION_FACTS
    ):
        raise JanusError(f"decision context event {row['id']} has incompatible facts")
    if not isinstance(context.get("evidence_refs"), list):
        raise JanusError(f"decision context event {row['id']} has incompatible evidence")
    try:
        normalized = _decision_context(
            project=context["project"],
            action_class=context["action_class"],
            environment=context["environment"],
            facts=context["facts"],
            evidence_refs=context["evidence_refs"],
        )
    except (KeyError, AttributeError, TypeError) as exc:
        raise JanusError(f"decision context event {row['id']} is malformed") from exc
    if normalized != context:
        raise JanusError(f"decision context event {row['id']} is not normalized")
    digest = hashlib.sha256(canonical_json(context)).hexdigest()
    if payload["context_sha256"] != digest:
        raise JanusError(f"decision context event {row['id']} has a digest mismatch")
    return {
        "event_id": row["id"],
        "recorded_at": row["at"],
        "recorded_by": row["actor"],
        "context_sha256": digest,
        "context": context,
    }


def record_decision_context(
    conn: sqlite3.Connection,
    gate_id: str,
    *,
    project: str,
    action_class: str,
    environment: str,
    facts: dict[str, bool | None],
    evidence_refs: list[str] | None,
    actor: str,
) -> dict:
    from .canonical import canonical_json

    gate = get_gate(conn, gate_id)
    if gate is None:
        raise JanusError(f"no such gate: {gate_id}")
    if gate["state"] != "open":
        raise JanusError(
            f"cannot record decision context after gate {gate_id} is {gate['state']}"
        )
    context = _decision_context(
        project=project,
        action_class=action_class,
        environment=environment,
        facts=facts,
        evidence_refs=evidence_refs,
    )
    digest = hashlib.sha256(canonical_json(context)).hexdigest()
    envelope = {
        "schema": DECISION_CONTEXT_EVENT_SCHEMA,
        "context": context,
        "context_sha256": digest,
    }
    try:
        event_id = audit(
            conn,
            actor,
            "decision_context",
            gate_id,
            canonical_json(envelope).decode("utf-8"),
        )
        conn.commit()
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        raise JanusError(f"janus refused this decision context: {exc}") from exc
    row = conn.execute("SELECT * FROM audit_events WHERE id = ?", (event_id,)).fetchone()
    return _decode_context_event(row)


def _decision_contexts(conn: sqlite3.Connection, gate_id: str) -> list[dict]:
    return [
        _decode_context_event(row)
        for row in conn.execute(
            "SELECT * FROM audit_events WHERE gate_id = ? AND verb = 'decision_context' "
            "ORDER BY id",
            (gate_id,),
        )
    ]


def _feedback_values(
    reason_codes: list[str] | None, counterfactual: str | None
) -> tuple[list[str], str | None] | None:
    if not reason_codes and counterfactual is None:
        return None
    if not reason_codes:
        raise JanusError("--counterfactual requires at least one --reason-code")
    codes: list[str] = []
    for value in reason_codes:
        if not isinstance(value, str):
            raise JanusError("reason codes must be strings")
        code = value.strip().lower()
        if not _REASON_CODE_RE.fullmatch(code):
            raise JanusError(
                "reason codes must be lowercase labels (a-z0-9._-, max 64)"
            )
        if code in codes:
            raise JanusError(f"duplicate reason code: {code}")
        codes.append(code)
    if len(codes) > 8:
        raise JanusError("a ruling may carry at most 8 reason codes")
    if counterfactual is not None:
        if not isinstance(counterfactual, str):
            raise JanusError("counterfactual must be a string")
        counterfactual = " ".join(counterfactual.split())
        if not counterfactual or len(counterfactual) > 500:
            raise JanusError("counterfactual must be 1-500 characters")
        refuse_control_text("counterfactual", counterfactual)
    return codes, counterfactual


# --------------------------------------------------------------- gates ----
_HORIZON_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _horizon(value: str | None) -> str | None:
    """An ISO date (or an ISO datetime that starts with one), or a JanusError.

    The board compares a horizon's first ten characters with today's date, so
    anything else was stored and then never marked overdue: `tomorrow` sorted
    after every date (independent review L5).
    """
    if value is None:
        return None
    horizon = value.strip()
    try:
        if not _HORIZON_DATE.fullmatch(horizon[:10]):
            raise ValueError(horizon)
        datetime.fromisoformat(horizon)
    except ValueError:
        raise JanusError(
            f"horizon {value!r} is not an ISO date such as 2026-12-31 (an ISO "
            "datetime starting with one is also accepted). Omit it rather than "
            "guess."
        ) from None
    return horizon


def new_id() -> str:
    return "g" + uuid.uuid4().hex[:11]


def validate_request_id(request_id: str) -> None:
    if not isinstance(request_id, str) or not _REQUEST_ID_RE.fullmatch(request_id):
        raise JanusError("request ID must be 1-128 ASCII letters, digits or ._:/-"
                         " and start with a letter or digit")


def _claim_raise_request(conn: sqlite3.Connection, request_id: str, gate_id: str) -> bool:
    # This one write statement serializes contenders before testing the key.
    # Finish it before reading changes(): PRAGMA count_changes can make an
    # INSERT return a row, with rowcount still zero until that row is consumed.
    conn.execute(
        "INSERT INTO raise_requests (request_id, gate_id) SELECT ?, ?"
        " WHERE NOT EXISTS (SELECT 1 FROM raise_requests WHERE request_id = ?)",
        (request_id, gate_id, request_id),
    ).fetchall()
    return conn.execute("SELECT changes()").fetchone()[0] == 1


def _replayed_gate(conn: sqlite3.Connection, request_id: str,
                   fields: dict, options: list[tuple]) -> str:
    # Compare the immutable inputs stored by the original raise. Later rulings
    # and revisions, and the identity of this caller, do not define a request.
    columns = ", ".join(fields)
    row = conn.execute(
        f"SELECT gates.id, {columns} FROM raise_requests JOIN gates ON gates.id = gate_id"
        " WHERE request_id = ?", (request_id,),
    ).fetchone()
    if row is None:
        raise JanusError(f"request ID {request_id!r} has no associated gate")
    gid = row[0]
    original_options = [tuple(option) for option in conn.execute(
        "SELECT position, option_id, label, detail, recommended FROM gate_options"
        " WHERE gate_id = ? ORDER BY position", (gid,))]
    if tuple(row[1:]) != tuple(fields.values()) or original_options != options:
        raise JanusError(f"request ID {request_id!r} conflicts with the original raise for {gid}")
    return gid


def raise_gate(
    conn: sqlite3.Connection,
    *,
    question: str,
    kind: str,
    decay: str,
    consumer: str,
    actor: str,
    decay_check: str | None = None,
    horizon: str | None = None,
    delivery_check: str | None = None,
    binding: Binding | None = None,
    options: list[dict] | None = None,
    cites: str | None = None,
    request_id: str | None = None,
) -> str:
    if request_id is not None:
        validate_request_id(request_id)
    if kind not in KINDS:
        raise JanusError(
            f"kind must be one of {', '.join(KINDS)} — it answers WHY a human is "
            "needed, not how dangerous the change is. A gate that fits none of "
            "them is evidence the enum is wrong: raise that as a finding."
        )
    question = " ".join(question.split())
    # Refused here, with the field named, rather than by a CHECK or FOREIGN
    # KEY constraint that reached the caller as a traceback (review L4).
    for name, value in (("question", question), ("decay", decay), ("consumer", consumer)):
        if not value or not value.strip():
            raise JanusError(
                f"{name} is empty. A gate needs a question, the decay that worsens "
                "while it waits, and the consumer who acts on the answer."
            )
    for opt in options or ():
        if not str(opt.get("id") or "").strip() or not str(opt.get("label") or "").strip():
            raise JanusError("every option needs a non-empty id and label")
    refuse_control_text("question", question)
    refuse_control_text("decay", decay, multiline=True)
    refuse_control_text("consumer", consumer)
    refuse_control_text("horizon", horizon)
    refuse_control_text("cites", cites)
    for opt in options or ():
        refuse_control_text("option id", opt["id"])
        refuse_control_text("option label", opt["label"])
        refuse_control_text("option detail", opt.get("detail"), multiline=True)
    # Refused here, before any write. The UNIQUE constraint caught it later, as
    # "gate options are append-only. Run `janus show` on the gate", about a
    # gate that did not exist.
    offered: set[str] = set()
    for opt in options or ():
        if opt["id"] in offered:
            raise JanusError(f"option id {opt['id']!r} is given twice; give each option "
                             "its own id. Nothing was raised.")
        offered.add(opt["id"])
    horizon = _horizon(horizon)
    if cites is not None and conn.execute(
        "SELECT 1 FROM gates WHERE id = ?", (cites,)
    ).fetchone() is None:
        raise JanusError(f"cites names no gate in this ledger: {cites!r}")
    if len(question) > 280:
        raise JanusError(
            "question is longer than 280 characters — a gate a tired human "
            "cannot answer in one sentence has not been thought through yet"
        )
    fields = dict(
        question=question, kind=kind, decay=decay, decay_check=decay_check,
        consumer=consumer, horizon=horizon, delivery_check=delivery_check,
        binding_kind=binding.kind if binding else None,
        binding_locator=binding.locator if binding else None,
        binding_sha256=binding.sha256 if binding else None, cites=cites,
    )
    option_rows = [
        (pos, opt["id"], opt["label"], opt.get("detail"), int(bool(opt.get("recommended"))))
        for pos, opt in enumerate(options or ())
    ]
    gid = new_id()
    record = dict(id=gid, raised_at=now(), raised_by=actor, **fields)
    columns = ", ".join(record)
    placeholders = ", ".join("?" for _ in record)
    # A savepoint keeps a failed gate, option or audit insert from consuming the key,
    # including when the caller already has a transaction on this connection.
    conn.execute("SAVEPOINT janus_raise_gate")
    try:
        if request_id is not None and not _claim_raise_request(conn, request_id, gid):
            gid = _replayed_gate(conn, request_id, fields, option_rows)
            conn.execute("RELEASE janus_raise_gate")
            return gid
        conn.execute(f"INSERT INTO gates ({columns}) VALUES ({placeholders})",
                     tuple(record.values())).close()
        for option in option_rows:
            conn.execute(
                "INSERT INTO gate_options (gate_id, position, option_id, label, detail,"
                " recommended) VALUES (?,?,?,?,?,?)", (gid, *option),
            ).close()
        audit(conn, actor, "raise", gid, question[:120])
        if binding is not None and binding.kind == "git" and binding.requested_rev:
            audit(conn, actor, BINDING_REF_VERB, gid, _binding_ref_detail(binding))
        conn.execute("COMMIT")
    except BaseException as exc:
        if conn.in_transaction:
            conn.execute("ROLLBACK TO janus_raise_gate")
            conn.execute("RELEASE janus_raise_gate")
        if request_id is not None and isinstance(exc, sqlite3.Error):
            raise JanusError(f"cannot raise gate: {exc}") from exc
        raise
    return gid


def _inert(text) -> str:
    """Ledger text as one inert line, escaped as the CLI's `_shown` does."""
    return UNSAFE_LINE_TEXT.sub(lambda m: ascii(m.group())[1:-1], str(text))


_CLOSURE_NOUN = {
    "approved": "an approval",
    "refused": "a refusal",
    "withdrawn": "a withdrawal",
    "expired": "an expiry",
    "superseded": "a supersession",
}
_REASON_ASK = {
    "approved": "say why it is approved, in words the consumer can act on",
    "refused": "say why it is refused, so the raiser knows what would change the answer",
    "withdrawn": "say why the question is being taken back",
    "expired": "say why the gate is closing unanswered",
    "superseded": "say what overtook the question",
}


def option_choices(gate: dict) -> str:
    """The option ids a gate offers, for a refusal sentence: `'a' (recommended), 'b'`."""
    return ", ".join(
        f"{o['option_id']!r}" + (" (recommended)" if o["recommended"] else "")
        for o in gate["options"]
    )


def refuse_closure(gate: dict, *, state: str, reason, option_id: str | None) -> None:
    """Refuse, with a sentence, a terminal event Janus will not write.

    `close_gate` calls this before writing, and the CLI before it reads any
    bound bytes. The schema and triggers refuse the same rows from every other
    writer; their raw text reached the operator as "janus: janus refused this
    ruling: CHECK constraint failed: length(trim(reason)) >= 1", called a
    withdrawal a ruling, and never listed the options a gate offers
    (usability review U10).

    Only an approval names an option (ADR 0001): a refusal chooses nothing, and
    a withdrawal, expiry or supersession is not a ruling at all. A refused
    ruling that named one printed `chose:` and reached the verifier's receipt
    as the selected option (usability review U2); migration 0009 refuses it
    for every writer.
    """
    gate_id = gate["id"]
    closed = gate["ruling"]
    if closed is not None:
        by = f"{_inert(closed['ruled_at'])} by {_inert(closed['ruled_by'])}"
        if closed["state"] in RULED_STATES:
            when, next_step = f"ruled {by}", "a reversal is a NEW gate that cites this one."
        else:
            when = f"closed {by}; nobody ruled"
            next_step = "if the question still matters, raise a NEW gate that cites this one."
        raise JanusError(
            f"gate {gate_id} is already {_inert(closed['state'])} ({when}). A gate is "
            f"open or closed and never both — {next_step}"
        )
    noun = _CLOSURE_NOUN[state]
    if not isinstance(reason, str) or not reason.strip():
        raise JanusError(
            f"{noun} needs a reason: {_REASON_ASK[state]}. Gate {gate_id} remains open."
        )
    offered = [o["option_id"] for o in gate["options"]]
    if option_id is not None and state != "approved":
        why = ("a refusal chooses nothing; only an approval names an option"
               if state == "refused" else "nobody ruled, so nothing was chosen")
        raise JanusError(
            f"{noun} names no option, but option {option_id!r} was given: {why}. "
            f"Gate {gate_id} remains open."
        )
    if state == "approved" and option_id is None and offered:
        raise JanusError(
            f"gate {gate_id} offers options, so an approval must name one of them: "
            f"{option_choices(gate)}. The gate remains open."
        )
    if state == "approved" and option_id is not None and option_id not in offered:
        if not offered:
            raise JanusError(
                f"gate {gate_id} offers no options, so an approval names none "
                f"(option {option_id!r} was given). The gate remains open."
            )
        raise JanusError(
            f"gate {gate_id} does not offer option {option_id!r}; name one of "
            f"{option_choices(gate)}. The gate remains open."
        )


def close_gate(
    conn: sqlite3.Connection, gate_id: str, *, state: str, reason: str, actor: str,
    option_id: str | None = None, rebind: bool = True,
    reason_codes: list[str] | None = None, counterfactual: str | None = None,
    checked_sha256: str | None = None, presented_text: bytes | None = None,
) -> dict:
    """Write the one terminal event. The UNIQUE PK on rulings enforces 'never both'.

    `checked_sha256` is the live digest the caller already compared with the
    binding and showed the human. When it is given, the ruling records exactly
    those bytes, and is refused, leaving the gate open, if the artifact no
    longer has them when the ruling is written.

    `presented_text` is the text the approver was given, for a gate bound to
    inline text, and an approval of such a gate requires it. Janus keeps no
    copy of the text, and the digest it keeps is printed by `show --json` and
    every export, so a caller passing the digest back proves nothing about
    what anyone read; the text itself can only come from outside Janus.
    """
    if state not in TERMINAL_STATES:
        raise JanusError(f"state must be one of {', '.join(TERMINAL_STATES)}")
    gate = get_gate(conn, gate_id)
    if gate is None:
        raise JanusError(f"no such gate: {gate_id}")
    if presented_text is not None and gate["ruling"] is None:
        if gate["binding_kind"] != "text":
            raise JanusError(
                f"presented text is for a gate bound to inline text; gate {gate_id} is "
                "not. The gate remains open."
            )
        if hashlib.sha256(presented_text).hexdigest() != gate["binding_sha256"]:
            raise JanusError(
                f"cannot record {state}: the text given is not the text gate {gate_id} "
                "is bound to. The gate remains open."
            )
        checked_sha256 = gate["binding_sha256"]
    if (state == "approved" and gate["ruling"] is None
            and gate["binding_kind"] == "text" and presented_text is None):
        raise JanusError(
            f"cannot record approved: gate {gate_id} is bound to inline text, and "
            "Janus keeps only its SHA-256, which anyone can read back from the ledger, "
            "so an approval must carry the text itself (presented_text). The gate "
            "remains open."
        )
    if checked_sha256 is not None:
        if not (state in RULED_STATES and gate["binding_sha256"]):
            raise JanusError(
                f"cannot record {state} against checked bytes: only an approved "
                f"or refused ruling on a bound gate records bytes. Gate {gate_id} "
                "remains open."
            )
        if not _SHA256_HEX.fullmatch(checked_sha256):
            raise JanusError("checked_sha256 must be a full lowercase SHA-256 hex digest")
    refuse_closure(gate, state=state, reason=reason, option_id=option_id)
    refuse_control_text("reason", reason, multiline=True)
    feedback = _feedback_values(reason_codes, counterfactual)
    if feedback is not None and state not in RULED_STATES:
        raise JanusError("decision feedback belongs only to approved or refused rulings")
    if feedback is not None and relaying_seat(actor):
        # Feedback labels operator behaviour, and only a human ruling does;
        # a relayed ruling is never learned from, so its feedback would be
        # recorded for nothing (re-review L1). Migration 0011 refuses it too.
        raise JanusError(
            f"decision feedback labels a human ruling, and this one is relayed by seat "
            f"{_inert(relaying_seat(actor))}, so nothing would ever learn from it. Rule "
            f"without --reason-code and --counterfactual. Gate {gate_id} remains open."
        )
    contexts = gate["decision_contexts"]
    if feedback is not None and not contexts:
        raise JanusError(
            "cannot record structured feedback without a pre-ruling decision context; "
            f"gate {gate_id} remains open"
        )
    # The digest is re-derived AT RULING TIME so the record says what was true
    # when the human ruled, not what was true when it was raised. If the artifact
    # drifted in between, the ruling honestly records the bytes actually ruled
    # on; the CLI warns before writing, and `show` reports later drift. Janus
    # records the binding and never enforces it.
    #
    # When the caller checked the bytes first, the artifact is hashed again
    # here and must still be those bytes. Recording this second read without
    # the comparison let a ruling bind bytes the drift check never saw: a file
    # swapped between the two reads was approved with no warning (independent
    # review H3, docs/evals/2026-12-02-independent-review.md).
    bound, unread = None, None
    if rebind and state in RULED_STATES and gate["binding_sha256"]:
        try:
            bound = live_digest(gate["binding_kind"], gate["binding_locator"],
                                gate["binding_sha256"])
        except JanusError as e:
            unread = e
    if checked_sha256 is not None and bound is not None and bound != checked_sha256:
        raise JanusError(
            f"cannot record {state}: the bound artifact changed after it was "
            f"checked (checked {checked_sha256[:16]}, now {bound[:16]}). The "
            f"gate {gate_id} remains open. Review what is there now and rule again."
        )
    if state in RULED_STATES and gate["binding_sha256"] and bound is None:
        if not rebind:
            raise JanusError(
                f"cannot record {state}: gate {gate_id} is bound, but ruling-time "
                "rebinding was disabled, so Janus has no digest to record. The "
                "gate remains open. Re-enable rebinding, or supersede and "
                "re-raise the gate."
            )
        if isinstance(unread, GitUnavailableError):
            raise JanusError(
                f"cannot record {state}: gate {gate_id} is bound to a git commit, "
                f"but {unread}, so Janus cannot record the bytes ruled on. The "
                "bound commit itself may be intact. The gate remains open. Make "
                "git runnable here, then rule again."
            )
        raise JanusError(
            f"cannot record {state}: gate {gate_id} is bound, but Janus cannot "
            "read the artifact to record the bytes ruled on. The gate remains "
            "open. Restore the artifact, or supersede and re-raise the gate with "
            "a readable binding."
        )
    ruled_at = now()
    try:
        conn.execute(
            "INSERT INTO rulings (gate_id, state, ruled_at, ruled_by, reason,"
            " option_id, bound_sha256) VALUES (?,?,?,?,?,?,?)",
            (gate_id, state, ruled_at, actor, reason, option_id, bound),
        )
        audit(conn, actor, state, gate_id, reason[:120])
        if feedback is not None:
            from .canonical import canonical_json

            codes, normalized_counterfactual = feedback
            context = contexts[-1]
            payload = {
                "schema": DECISION_FEEDBACK_SCHEMA,
                "context_event_id": context["event_id"],
                "context_sha256": context["context_sha256"],
                "outcome": state,
                "reason_codes": codes,
                "counterfactual": normalized_counterfactual,
            }
            audit(
                conn,
                actor,
                "decision_feedback",
                gate_id,
                canonical_json(payload).decode("utf-8"),
            )
    except sqlite3.IntegrityError as e:
        conn.rollback()
        # Trigger text already starts "janus: ", and the CLI prefixes its own.
        detail = _inert(str(e).removeprefix("janus: "))
        noun = "ruling" if state in RULED_STATES else "closure"
        raise JanusError(
            f"the ledger refused this {noun}, and nothing was recorded: {detail}"
        ) from e
    conn.commit()
    return get_gate(conn, gate_id)


def digest_of_live(gate: dict) -> str | None:
    try:
        return live_digest(gate["binding_kind"], gate["binding_locator"],
                           gate["binding_sha256"])
    except JanusError:
        return None


def get_gate(conn: sqlite3.Connection, gate_id: str) -> dict | None:
    row = conn.execute("SELECT * FROM gates WHERE id = ?", (gate_id,)).fetchone()
    if row is None:
        return None
    gate = dict(row)
    r = conn.execute("SELECT * FROM rulings WHERE gate_id = ?", (gate_id,)).fetchone()
    gate["ruling"] = dict(r) if r else None
    if r:
        # The terminal row is named `ruling` and its actor `ruled_by` for every
        # terminal state; only approved and refused are rulings (ADR 0001).
        # Added beside the existing keys so a JSON reader need not know that.
        gate["ruling"]["is_ruling"] = r["state"] in RULED_STATES
    gate["state"] = r["state"] if r else "open"
    gate["options"] = [dict(o) for o in conn.execute(
        "SELECT * FROM gate_options WHERE gate_id = ? ORDER BY position", (gate_id,))]
    gate["observations"] = [dict(o) for o in conn.execute(
        "SELECT * FROM observations WHERE gate_id = ? ORDER BY at DESC LIMIT 5",
        (gate_id,))]
    gate["check_revisions"] = [dict(r) for r in conn.execute(
        "SELECT * FROM check_revisions WHERE gate_id = ? ORDER BY id", (gate_id,))]
    gate["decision_contexts"] = _decision_contexts(conn, gate_id)
    feedback_row = conn.execute(
        "SELECT * FROM audit_events WHERE gate_id = ? AND verb = 'decision_feedback' "
        "ORDER BY id LIMIT 1",
        (gate_id,),
    ).fetchone()
    gate["decision_feedback"] = None
    if feedback_row is not None:
        payload = _decode_json_detail(feedback_row, DECISION_FEEDBACK_SCHEMA)
        if set(payload) != {
            "schema", "context_event_id", "context_sha256", "outcome",
            "reason_codes", "counterfactual",
        }:
            raise JanusError(
                f"decision feedback event {feedback_row['id']} has incompatible fields"
            )
        matching = next(
            (
                item for item in gate["decision_contexts"]
                if item["event_id"] == payload["context_event_id"]
                and item["context_sha256"] == payload["context_sha256"]
            ),
            None,
        )
        try:
            normalized_feedback = _feedback_values(
                payload["reason_codes"], payload["counterfactual"]
            )
        except (JanusError, KeyError, TypeError) as exc:
            raise JanusError(
                f"decision feedback event {feedback_row['id']} is malformed"
            ) from exc
        if (
            matching is None
            or normalized_feedback != (payload["reason_codes"], payload["counterfactual"])
            or gate["ruling"] is None
            or payload["outcome"] != gate["ruling"]["state"]
            or feedback_row["actor"] != gate["ruling"]["ruled_by"]
        ):
            raise JanusError(
                f"decision feedback event {feedback_row['id']} is inconsistent"
            )
        gate["decision_feedback"] = {
            "event_id": feedback_row["id"],
            "recorded_at": feedback_row["at"],
            "recorded_by": feedback_row["actor"],
            **payload,
        }
    # Callers must never have to remember to ask for the revision. Reading
    # `decay_check` directly is how a corrected check gets quietly ignored, so
    # the effective value is computed here, once, for everyone.
    gate["effective_decay_check"] = effective_check(
        conn, gate_id, "decay", gate["decay_check"])
    gate["effective_delivery_check"] = effective_check(
        conn, gate_id, "delivery", gate["delivery_check"])
    return gate


def citing_gates(conn: sqlite3.Connection, gate_id: str) -> list[dict]:
    """The gates that cite this one, oldest first, each with its current state.

    A gate records only what IT cites, so a superseded gate had no pointer to
    the gate that replaced it (usability review U11). Display only: nothing
    here changes what either gate records.
    """
    return [dict(row) for row in conn.execute(
        "SELECT g.id, COALESCE(r.state, 'open') AS state FROM gates g"
        " LEFT JOIN rulings r ON r.gate_id = g.id"
        " WHERE g.cites = ? ORDER BY g.raised_at, g.id", (gate_id,))]


def latest_observation(conn: sqlite3.Connection, gate_id: str, kind: str) -> dict | None:
    """The most recent observation OF THIS KIND, from a query that cannot truncate.

    `get_gate` attaches the last five observations of any kind, which is right
    for display and wrong for deriving a verdict: five decay checks push an
    older delivery result past the limit, and a caller reading that list would
    report a promise that HAS landed as never checked. Same family as every
    other bug this project has paid for — a check answering "unknown" in a way
    that reads as "fine".

    Ties on `at` are broken by insertion order; the column has second
    granularity and two checks can share a second.
    """
    row = conn.execute(
        "SELECT * FROM observations WHERE gate_id = ? AND kind = ?"
        " ORDER BY at DESC, id DESC LIMIT 1", (gate_id, kind)).fetchone()
    return dict(row) if row else None


def _latest_effective_observation(
    conn: sqlite3.Connection,
    gate_id: str,
    kind: str,
    *,
    required_boundary_verb: str | None = None,
) -> dict | None:
    """Return evidence appended after every boundary for the effective check."""
    if kind not in ("decay", "delivery"):
        raise JanusError("observation kind must be 'decay' or 'delivery'")

    row = conn.execute(
        "SELECT * FROM observations WHERE gate_id = ? AND kind = ?"
        " ORDER BY id DESC LIMIT 1",
        (gate_id, kind),
    ).fetchone()
    if row is None:
        return None
    observation = dict(row)
    gate = conn.execute(
        "SELECT decay_check, delivery_check FROM gates WHERE id = ?", (gate_id,)
    ).fetchone()
    base_command = gate[f"{kind}_check"] if gate else None
    current_command = effective_check(
        conn, gate_id, kind, base_command
    )
    if current_command is None or observation["command"] != current_command:
        return None

    relevant_verbs = [f"observe:{kind}", f"revise:{kind}"]
    if required_boundary_verb:
        relevant_verbs.append(required_boundary_verb)
    latest_audit_ids = {
        audit["verb"]: audit["id"]
        for audit in conn.execute(
            f"SELECT verb, MAX(id) AS id FROM audit_events WHERE gate_id = ?"
            f" AND verb IN ({','.join('?' for _ in relevant_verbs)}) GROUP BY verb",
            (gate_id, *relevant_verbs),
        )
    }
    observed_id = latest_audit_ids.get(f"observe:{kind}")
    if observed_id is None:
        return None

    boundary_ids = [latest_audit_ids.get(f"revise:{kind}", 0)]
    if required_boundary_verb:
        required_boundary_id = latest_audit_ids.get(required_boundary_verb)
        if required_boundary_id is None:
            return None
        boundary_ids.append(required_boundary_id)
    if observed_id <= max(boundary_ids):
        return None
    return observation


def latest_decay_observation(conn: sqlite3.Connection, gate_id: str) -> dict | None:
    """Return the latest decay result eligible for the effective check.

    Revising a check starts a new measurement epoch. The predecessor's result
    remains append-only history, but it cannot describe the replacement even
    when wall clocks move or both commands happen to contain identical text.
    Audit ids provide the transaction order that timestamps cannot.
    """
    return _latest_effective_observation(conn, gate_id, "decay")


def latest_delivery_observation(conn: sqlite3.Connection, gate_id: str) -> dict | None:
    """Return the latest delivery result eligible to explain an approved action.

    Delivery is post-ruling evidence.  Older Janus versions allowed a delivery
    command to run while a gate was still open; letting that result survive a
    later approval would make the future appear to have been observed early.
    A revision likewise replaces what is being measured, so a result from the
    superseded command remains history but cannot answer the effective check.

    Timestamps have second resolution and wall clocks can move. The newest
    observation is therefore selected by its append-only row id, and its place
    across the approval and latest-revision boundaries comes from the audit ids
    written in the same transactions. If that ordering evidence is absent, the
    conservative result is unknown.
    """
    ruling = conn.execute(
        "SELECT state, ruled_at FROM rulings WHERE gate_id = ?", (gate_id,)
    ).fetchone()
    if ruling is None or ruling["state"] != "approved":
        return None
    return _latest_effective_observation(
        conn,
        gate_id,
        "delivery",
        required_boundary_verb="approved",
    )


def list_gates(conn: sqlite3.Connection, *, state: str = "open") -> list[dict]:
    if state == "all":
        rows = conn.execute("SELECT id FROM gates ORDER BY raised_at").fetchall()
    elif state == "open":
        rows = conn.execute(
            "SELECT g.id FROM gates g LEFT JOIN rulings r ON r.gate_id = g.id"
            " WHERE r.gate_id IS NULL ORDER BY g.raised_at").fetchall()
    else:
        rows = conn.execute(
            "SELECT g.id FROM gates g JOIN rulings r ON r.gate_id = g.id"
            " WHERE r.state = ? ORDER BY g.raised_at", (state,)).fetchall()
    return [get_gate(conn, r["id"]) for r in rows]


# The shell's own convention for a command killed by `timeout(1)`. Borrowed
# rather than invented so the number means the same thing to anyone reading the
# ledger with no Janus knowledge.
def revise_check(conn: sqlite3.Connection, gate_id: str, kind: str, command: str,
                 actor: str, reason: str) -> dict:
    """Correct a check without rewriting anything.

    A check is executable text written once, at raise time, by someone guessing
    at a future they have not seen. When it turns out to measure something
    adjacent to the question, the append-only ledger cannot edit it — so a
    correction is a NEW ROW. The original stays on the gate and stays visible;
    this records who replaced it and why.

    Deliberately permitted on a CLOSED gate: the case that forced this was an
    approved resource gate whose delivery check could never pass, so the board
    reported a delivered promise as outstanding forever. A revision changes no
    state and touches no ruling.
    """
    if kind not in ("decay", "delivery"):
        raise JanusError("kind must be 'decay' or 'delivery'")
    if gate_id and get_gate(conn, gate_id) is None:
        raise JanusError(f"no such gate: {gate_id}")
    if not command.strip():
        raise JanusError("a revision needs a command")
    refuse_control_text("reason", reason, multiline=True)
    if not reason.strip():
        raise JanusError(
            "a revision needs a reason, and it should say what the old check "
            "actually measured instead of the question. That sentence is what "
            "makes the gap findable by the next person to write one."
        )
    conn.execute(
        "INSERT INTO check_revisions (gate_id, kind, command, at, revised_by, reason)"
        " VALUES (?,?,?,?,?,?)",
        (gate_id, kind, command, now(), actor, reason))
    audit(conn, actor, f"revise:{kind}", gate_id, reason[:120])
    conn.commit()
    return get_gate(conn, gate_id)


def effective_check(conn: sqlite3.Connection, gate_id: str, kind: str,
                    original: str | None) -> str | None:
    """The newest revision's command, or the gate's original when none exists."""
    row = conn.execute(
        "SELECT command FROM check_revisions WHERE gate_id = ? AND kind = ?"
        " ORDER BY id DESC LIMIT 1", (gate_id, kind)).fetchone()
    return row["command"] if row else original


TIMEOUT_EXIT = 124
GIT_FATAL_EXIT = 128
INTERRUPTED_EXIT = 130

# Exits that mean the check did not measure anything. Read as "not yet" they
# would turn a broken check into evidence of slack (independent review M3).
# 126 and 127 are the shell's "found but not executable" and "not found". 128
# is git's exit when it dies before answering: a moved repository, a deleted
# ref, an unknown revision. Checks are very often git commands, and a
# `merge-base --is-ancestor` whose repository vanished read as "not yet". It is
# not a signal exit (those are 128+n), and a check meaning "not yet" says so
# with 1.
BROKEN_EXITS = {
    TIMEOUT_EXIT: "timed out",
    126: "not executable",
    127: "command not found",
    GIT_FATAL_EXIT: "fatal error (git exits 128 when it cannot run the command)",
    INTERRUPTED_EXIT: "interrupted",
}

# Set in every stored check's environment. A check observes; the CLI refuses
# every command that writes to the ledger while it is set, so a check cannot
# record a ruling, an observation or a context through Janus (review L2). The
# check runs as the operator and could unset it: this keeps a check from
# writing by accident or by a naive script, not from a determined one.
READ_ONLY_ENV = "JANUS_READ_ONLY"


def _check_environment() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key != "JANUS_SEAT"}
    env[READ_ONLY_ENV] = "1"
    return env


def _stop_check(process: subprocess.Popen) -> None:
    """Kill the check's whole process group, not only its shell."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        process.kill()
    try:
        process.wait(timeout=5)
    finally:
        for pipe in (process.stdout, process.stderr):
            if pipe is not None:
                pipe.close()


def observe(conn: sqlite3.Connection, gate_id: str, kind: str, actor: str,
            timeout: int = 120, *, expected_command: str | None = None) -> dict:
    """Run a decay or delivery check. An observation NEVER changes state."""
    if kind not in ("decay", "delivery"):
        raise JanusError("kind must be 'decay' or 'delivery'")
    gate = get_gate(conn, gate_id)
    if gate is None:
        raise JanusError(f"no such gate: {gate_id}")
    if kind == "delivery" and gate["state"] != "approved":
        raise JanusError(
            "a delivery check is post-action evidence and can run only after "
            f"an approved ruling; gate {gate_id} is {gate['state']}. Nothing ran."
        )
    cmd = gate["effective_decay_check"] if kind == "decay" else gate["effective_delivery_check"]
    if not cmd:
        raise JanusError(f"gate {gate_id} carries no {kind} check")
    # A CLI confirmation is consent to the command that was DISPLAYED. Check
    # revisions are append-only but can arrive from another process while the
    # operator is reading that preview. A revision visible here invalidates the
    # preview. One committed after this read cannot replace the local `cmd`; it
    # becomes effective on the next run without making this displayed command
    # hold SQLite's global writer lock for the duration of an arbitrary shell
    # timeout.
    if expected_command is not None and cmd != expected_command:
        raise JanusError(
            f"gate {gate_id}'s {kind} check changed after preview; nothing ran. "
            "Review the new command and try again."
        )
    # A check that hangs is a FACT ABOUT THE CHECK and gets recorded as one.
    # Letting TimeoutExpired escape did two bad things: it crashed the caller
    # (it is not an OSError, so the handlers around this did not catch it), and
    # it wrote nothing — leaving a hung check indistinguishable from one that
    # was never run. Unknown must never be reachable by accident.
    #
    # Once the command has started, every path records it. Output is captured
    # as bytes and decoded with replacement: a check that printed one non-UTF-8
    # byte used to run, take its effect, and then fail to decode, so no
    # observation recorded that it ran (independent review M2). The check runs
    # in its own process group so a timeout or an interrupt kills everything it
    # started; killing only `sh` left background children running.
    code, note, interrupted = _run_check(cmd, timeout)
    conn.execute(
        "INSERT INTO observations (gate_id, at, kind, command, exit_code, note)"
        " VALUES (?,?,?,?,?,?)",
        (gate_id, now(), kind, cmd, code, note),
    )
    audit(conn, actor, f"observe:{kind}", gate_id, f"exit={code}")
    conn.commit()
    if interrupted is not None:
        raise interrupted
    return {"kind": kind, "command": cmd, "exit_code": code, "output": note}


def _run_check(command: str, timeout: int) -> tuple[int, str, BaseException | None]:
    """Run one stored check. Once it has started this returns, never raises.

    Returns the exit status, the first 200 characters of its output, and the
    exception that interrupted it, if any, for the caller to re-raise after
    recording the run.
    """
    process = subprocess.Popen(
        command, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL, env=_check_environment(), start_new_session=True,
    )
    try:
        out, err = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _stop_check(process)
        return TIMEOUT_EXIT, f"no result in {timeout}s — the check was killed, not answered", None
    except BaseException as exc:
        _stop_check(process)
        return INTERRUPTED_EXIT, "interrupted before it answered — the check was killed", exc
    return process.returncode, (out or err).decode("utf-8", errors="replace")[:200], None


def check_verdict(kind: str, exit_code: int) -> str:
    """What one observation's exit status says, in the words every reader uses."""
    if exit_code in BROKEN_EXITS:
        return f"check broken: {BROKEN_EXITS[exit_code]}"
    if kind == "delivery":
        return "check reported success" if exit_code == 0 else "not confirmed"
    return "occurred" if exit_code == 0 else "not yet"
