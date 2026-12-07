# Threat model

Janus holds decision *metadata* for one trusted OS user on a loopback host. Its
contents are often more sensitive than the artifacts they point at, and its
worst failures are not breaches — they are a queue that quietly stops being
true.

## Trust boundary

One OS user, one machine, loopback bind. Loopback is not authentication and does
not isolate mutually untrusted processes running as that user. Any process able
to reach the database can read every gate and write rulings; the boundary is the
bind and the file permissions, nothing more.

The filesystem half of this boundary requires POSIX ownership and mode
semantics. Janus refuses on platforms where it cannot prove them.

Janus therefore creates every missing ledger directory as `0700` and reserves a
new database as `0600` before SQLite opens it. A new path must have a
symlink-free, replacement-safe ancestor chain; a pre-existing ledger directory
must already be private. `doctor` checks the active database family—including
WAL, shared-memory, and rollback-journal sidecars—for owner, regular-file type,
exact mode, symlinks, and hard links. It does not repair an existing path:
changing live filesystem state inside a diagnostic would hide an operational
migration. Broad database-family modes, a containing directory other than
`0700`, and other identity hazards are refused before open. Sticky protection is
not sufficient for the containing directory because SQLite may create a sidecar
whose name did not exist during inspection. A failed storage line is a
deliberate operator action, not permission for Janus to chmod the world it
found.

Stable export is read-only at the ledger-content boundary, not physically
side-effect-free. SQLite may create or update private WAL/SHM coordination
files to obtain a safe `mode=ro` snapshot. Export never creates the main
database or changes logical rows, and it post-checks the resulting family so
that coordination cannot silently weaken the owner-only boundary.

Upgrade preparation is the one narrower maintenance exception for legacy
storage that predates this contract. It may read a broader existing family to
make the private backup needed to leave that state, but ordinary Janus commands
remain blocked. Preparation still refuses world-writable directories/files,
group-writable entries when that group contains another non-root account,
extended POSIX ACLs it cannot interpret, symlinks, hard links, wrong owners,
and replaceable ancestors. A private primary group with no other account may
therefore explain legacy `0775`/`0644`; those modes are recorded, never repaired
or accepted as the normal ledger boundary. Same-OS-user and root replacement
remain outside the stated threat model.

Receipt-bound rollout is the mutating half of that exception. Its preparation
bundle is untrusted local input, not an authorization token: the rollout script
requires a closed schema, owner-controlled paths, exact file modes and hashes,
one clean source commit, the installed rollback commit, and a newly coherent
snapshot equal to the backup's migration history, counts, and canonical content
digests. It repeats freshness after redirecting the active CLI to a fail-closed
maintenance environment and uses `lsof` to refuse while another process still
holds the database family open. Only then may it repair the family to
`0700`/`0600` and run the exact rehearsed migration. The migration history
those checks compare is itself append-only from migration 0008: an applied
version's row cannot be updated, deleted or replaced, and `doctor` reports a
removed guard.

`apply --yes` acknowledges displayed filesystem and database effects; it is not
proof of authority, and the rollout never reads Janus to decide whether it may
run. Candidate and rollback code are staged before maintenance, activation is
an atomic pointer replacement, and a durable in-progress journal prevents a
crash from being mistaken for success. Handled failures before a matching
success receipt restore the prior code entry point and provenance. Once exact
receipt bytes and matching candidate state exist, publication or journal-cleanup
errors preserve them; rolling code backward around an already-migrated database
would create a false rollback. The coherent database backup is retained but
never restored automatically, because that could delete legitimate decisions
written after it was taken.

Crash recovery treats the journal as untrusted local input. The repository
accepts only the closed journal schema from the exact clean candidate checkout,
then constrains every mutable pathname to its fixed install-root location,
checks release markers and the preserved directory inode, and compares the live
`INSTALLED` bytes and mode with the two journaled states. A recorded receipt is
opened only as a direct child of the private receipts directory and must match
both its journaled digest and the closed receipt schema. An invalid or unknown
state remains in maintenance for inspection; recovery never guesses, follows a
journal path outside the install root for mutation, or restores database bytes.

This is inherited, not chosen, and it is why Janus must never become sufficient
permission to act. A system that treats a Janus read as sufficient grounds to
act would be trusting a store that a same-OS-user process can rewrite.

## What is actually at risk

**Gate text leaks before the thing it describes is public.** This is the sharpest
risk and it is not obvious. An artifact can be private while its *existence* is
the secret: "approve disclosure of the auth bypass in X", "approve the
termination letter", "approve the acquisition NDA". A gate title can leak an
incident, a negotiation, or a person before any of them are public, and it leaks
in the one place designed to be scanned quickly. Treat titles as disclosable to
anyone who can read the database, and never put the finding in the question.

**Rulings are evidence about a person.** The record says what the operator
approved, when, and how long they took. That is an audit trail with real
consequences, and it is append-only by design — a bad ruling cannot be quietly
removed, only reversed by a new gate. That is the correct trade and it should be
a conscious one.

*How this is honoured, and where it was broken.* Every append-only table
refuses UPDATE and DELETE, and an insert that would replace a row: through its
declared key (migration 0007), through its hidden rowid, or through a UNIQUE
index a writer adds (0010), which is refused by refusing every insert into a
table while it carries an index no migration created. This holds for any
writer, whether or not it enables recursive triggers. Until 0010 an
`INSERT OR REPLACE` naming an existing rowid with a new key deleted the row
under it, so two statements turned an approval into a refusal and `doctor`
passed (independent re-review R1); a temporary unique index did the same and
left no trace. A closing audit event can only be written once, beside the
terminal row it records. `doctor` names an added index and checks that every
terminal row matches its closing audit event (state, actor and the first 120
characters of the reason, which is what the event records), and export refuses
a record whose two disagree, so a ruling rewritten while a guard was missing is
reported. `doctor` compares each guard with its migration as SQL, reading
string literals as SQLite does: it once cut `--` out of a literal too, so a guard
rewritten never to fire could pass as its packaged text (re-review R3). It also
reports rows that point at a gate the ledger does not hold, which Janus, with
foreign keys on since its first release, never writes. A process that drops a
guard and recreates it exactly after editing rows, or rewrites both rows of a
ruling together, is a hostile same-OS-user process (out of scope below); only
an earlier export or backup shows that.

**Decay and delivery checks are commands.** A gate that ships a `check` ships
executable text. Anyone who can write a gate can propose a command that a later
operator or process runs. Checks must never run automatically on write, never
run as part of listing gates, and must be visible in full before they are
invoked. On-demand only, by explicit act.

*How this is honoured, and where it was broken.* `janus check <id>` runs one
check against one gate. `janus board --check` runs every stored check at once.
Each path initially shipped a version that ran stored text without first making
the operator read it: the board was corrected first, while the single-check path
remained an unguarded execution path. Both now share one boundary that prints
every effective command in full as an unambiguous, terminal-safe escaped string,
flushes the preview before execution, and asks for confirmation. This rendering
escapes carriage returns, ANSI escapes, bidi marks, literal backslashes, and all
non-ASCII text instead of letting stored bytes repaint the operator's terminal;
it does not change the command that executes. A non-interactive caller must pass
`--yes`; that skips the prompt, not the preview. Consent binds the exact
displayed command. A revision visible when execution loads the gate invalidates
that consent; one committed after the final load cannot replace the displayed
command held locally and becomes effective on the next run. Janus therefore
does not hold SQLite's global writer lock across an arbitrary shell timeout
merely to freeze the revision table. A check that hangs is killed and recorded
as exit `124` rather than escaping as an exception, because an unrecorded check
is indistinguishable from one never run. The same holds on every path once a
check has started: output is captured as bytes and decoded with replacement, an
interrupted check is recorded as exit `130`, and a timeout or interrupt kills
the check's whole process group, not only its shell. Exits `124`, `126`, `127`,
`128` and `130` read as "check broken", never as "not yet": `128` is git's exit
when it dies before answering (a moved repository, an unknown revision), and a
stored check is very often a git command.

A check is executable text running as the operator, so it could call Janus.
Checks run without `JANUS_SEAT` and with `JANUS_READ_ONLY=1`, under which the
CLI refuses every command that writes to the ledger; a check can read the
ledger but cannot record a ruling, context or observation through Janus. A
check that unsets the variable is not stopped: this guards against a check
writing by accident or through a naive script, not against a hostile one.

**Display injection.** Every question, consumer, option and reason is text an
agent wrote and a human reads before ruling. Until 2026-12 only check commands
were escaped: a question carrying `ESC[2K` displayed as a different question, a
consumer carrying a newline printed a fake `RULED approved` line under an open
gate, and an OSC 52 clipboard write reached `list`, `board` and `show`. Janus now
refuses C0 and C1 controls, DEL, bidi controls and Unicode line separators in
prose at write time (line feeds and tabs are allowed only in multi-line prose:
decay, option detail, reasons). Readers print ledger records from a copy in
which those characters and every line break are visible escapes, so rows
written earlier or by a foreign writer stay inert, and every command but
`export` and `verify-export`, whose bytes are evidence, escapes any control but
line feed and tab on stdout and stderr. Error sentences, which quote bound paths
and commands, are printed with every line break escaped, and so are the
commands `revise-check` echoes: a bound path carrying a line break once printed
a fake ruling line in `doctor` and the `decide` refusal after the file was gone
(re-review R6). New bound paths may not carry controls or line breaks at all.
Other non-ASCII text is shown as written.

*Where this becomes remote code execution.* Everything above holds only while a
gate can be written solely by a process already running as this user — writing a
gate is already equivalent to running a command as them, so a check adds no
privilege. **M3 must not change that.** A read-only HTTP surface is safe; the
moment any remote or lower-trust caller can *write* a gate, its `check` field is
an arbitrary command that a later `--check` will run as this user. If ingest is
ever built, checks from a remote origin must be refused at write time, not
filtered at run time.

## Failure modes that matter more than attackers

**A queue that lies.** The corpus finding: a gate whose subject already shipped
sitting `open` forever. Trust in a board is lost once and not regained; the
`superseded` state exists for exactly this. Equally, an `approved` resource gate
whose thing never arrived reads as progress while the consumer is still blocked —
hence the delivery check.

**A relayed ruling read as a human one.** Every process running as the
operator's OS user can record a ruling, agents included. Until 2026-12 the
recorded identity came from `$USER`, so `USER=ceo janus decide` recorded
`ruled_by=ceo`, and a ruling recorded under `--seat codex` was printed as "a
human ruled" and counted by `shadow-report` and `stats` as a human label
(independent review H2). Identity now comes from the effective uid's account,
which a caller cannot change without another account's credentials. A ruling
recorded as `<user>+<seat>` was relayed by that seat: `decide` and `show` say
so, and it is never counted as a human label. Any `+` in the recorded actor
counts, even after a malformed seat another writer stored. A ruling with no seat is the OS
user's own. Janus still cannot tell a person at a terminal from an agent that
runs as the same user without declaring a seat; attribution names the account
that wrote the row, not who decided. An empty seat opened that gap by accident:
`--seat ""` from a wrapper whose variable was unset replaced a correct
`JANUS_SEAT` and recorded the agent's ruling as the OS user's own, so an empty
or blank seat from either source is now refused (usability review U1).
Export v1 marks every approved or refused ruling `human_ruling` and carries the
seat only in `actor`, and v1 cannot change. `janus export --format v2` types a
ruling relayed by a seat `relayed_ruling`, and `verify-export` refuses a v2
export that types it otherwise, even with recomputed digests. v1 stays the
default until consumers accept v2, so a consumer that reads v1 must still treat
a seat in `actor` as relayed ([export v2](spec/export-v2.md)). Until 2026-12
the v1 verification receipt, which the handoff flow tells a consumer to rely
on, carried no actor at all (usability review U3). `verify-export` now reports
the terminal event's `actor` and a `relayed` flag, true when that actor carries
a seat, for v1 and v2 alike; the export document itself is unchanged, and an
existing trusted receipt still verifies because it pins only the gate and the
document digest.

**Silent wrong supersession.** `superseded` was designed as the only terminal
state settable by someone who is neither raiser nor ruler, so it is the easiest
to get wrong or abuse. The code is broader: any seat can also withdraw or
expire a gate. Every such close records who made it, and `show` and the closing
note name that closer instead of assuming the raiser. Mitigation is
attribution and append-only history rather than restriction: a wrong close is
visible, answerable, and cheap to re-raise. A digest would not help — it proves
what overtook a gate, never that it did.

**A revised check that lies.** Migration 0002 lets a check be corrected, because
one written at raise time can measure something adjacent to the question and
append-only meant it could never be fixed — a delivered promise read as
outstanding forever, which is the "queue that lies" failure occurring inside the
section built to prevent it. The obvious abuse is revising a check to `true` so a
gate reports whatever the reviser wants. Mitigation is the one `superseded`
already relies on, and for the same reason: attribution plus append-only history.
A revision is a new row that cannot alter the original, `janus show` prints every
revision with who made it and why, and a bad one is visible, answerable, and
cheap to correct with another. Restricting who may revise would buy less than it
costs, and would put Janus in the business of judging its own records. Note the
revised command is executable text like any other check, so it inherits the
visible-before-invoked rule above.

**Approval drift.** A ruling that names an artifact loosely can be replayed
against different bytes. Mitigated by binding a SHA-256 at ruling time, recorded
by Janus and enforced by the consumer — never by Janus, which would put it in
the permission path. `decide` reads the artifact once and records the digest it
checked; bytes that change between that check and the write refuse the ruling
rather than bind bytes nobody checked, and `--expect-sha256` ties the ruling to
the digest the human reviewed (for a git binding, the reviewed commit id). Bytes
that drifted since the gate was raised are refused unless `--expect-sha256`
names them or `--accept-drift` explicitly accepts them. `--yes` no longer does:
it means "skip the prompt" everywhere else, so a script passing it out of habit
ruled on bytes nobody reviewed. A git revision must resolve, through
`rev-parse --verify --end-of-options`, to a full commit id, so an option-like
revision cannot bind the digest of git's echoed text. The revision name the
raiser gave is kept only as an advisory `binding_ref` audit event, written by
the raiser in the raise transaction; it is re-resolved through the same
`--end-of-options` path, displayed escaped, and never used to identify the
bound bytes. A branch that moved after binding is reported as moved, not as
drift: the bound commit is unchanged, and the consumer must act on that commit,
not on the branch name. Janus runs git without the caller's `GIT_*` variables
and with replace objects off: a `GIT_DIR` left in the environment once made a
gate naming one repository bind a commit from another. It refuses to bind or
verify a commit in a repository that has replace refs, because `git replace`
makes `git show <commit>` display another object's bytes, so the human would
review one tree while the bound commit holds another (re-review R4).

**Unaccountable decision-making.** ADR 0006 permits a progression toward
delegated machine verdicts, which creates the project's sharpest new threat: a
model infers consent, expands its scope, or is rendered as though Kevin
personally ruled. Delegation eligibility must therefore be deterministic,
closed, expiring, and evaluated outside the model. Predictions, human rulings,
and delegated verdicts have separate provenance. Missing or drifted context,
policy, model, delegation, or artifact identity fails closed to abstention.

**Prompt injection through decision context.** Gate text, evidence summaries,
and artifact metadata can contain instructions aimed at the model. They are
untrusted data even when they originated inside the fleet. The decision engine
passes a minimized closed document, gives the model no tools or credentials,
validates its response against a closed schema, and applies eligibility again
after inference. Stored decay and delivery checks are executable text and are
never sent to or invoked by the model.

The M6 adapter accepts only an explicit loopback origin, disables proxy and
redirect handling, refuses Vulcan's hosted providers before sending a prompt,
and sends no tools or credentials. Loopback is not authentication: over TCP the
adapter reaches whatever process holds the port, so any local account that
binds Vulcan's port while the gateway is down receives every predicted gate's
question and context (independent review M6). `--base-url unix:/path/vulcan.sock`
closes that: before every request the adapter requires a socket owned by its
own uid, inside a 0700 directory owned by its uid, on a path no other account
can rename, and sends nothing otherwise (`gateway.unsafe_socket`). It needs a
Vulcan that serves that socket; until then the TCP default remains exposed.
Model output is a closed three-field JSON document. Raw output is hashed but
not retained; malformed or empty output, service errors, and context drift
become an attributed shadow abstention. The adapter never retries or changes aliases.

**Poisoned learning history.** A prediction agreeing with a later prediction is
not evidence about the operator. Only attributed human rulings label operator
behavior. Synthetic cases can test mechanics but cannot count toward activation
quality, and autonomous outcomes never feed back as human labels.

**Hindsight leakage and secret accumulation.** A context written after the
ruling can make a weak policy look prescient, while copied chats and logs turn
the ledger into a second sensitive-data store. Migration 0004 refuses context
after any terminal event. The v1 context accepts closed categorical facts and
short evidence references, not raw evidence, executable checks, artifacts, or
credentials. Feedback is written atomically with the human ruling and binds the
latest earlier context digest; existing rulings cannot be backfilled as though
their facts were captured prospectively. Until migration 0011 that held only for
Janus's own writer: a raw insert after the ruling, citing an older context, was
accepted, and feedback was recorded for relayed rulings, which never label
anything (re-review L1). Now the ledger refuses feedback that does not directly
follow its gate's closing event on the connection that wrote it, cites anything
but the latest context, or belongs to a ruling relayed by a seat.

**Delegation replay and drift.** A once-valid delegation can expire, be revoked,
or refer to different policy bytes. Every delegated verdict binds the exact
delegation, policy, prompt, model, decision context, and artifact identities.
Any mismatch makes the old verdict historical evidence only.

**Confused-deputy execution.** A valid delegated verdict still does not prove an
action is authorized. Janus never invokes the execution module. Consumers must
verify their own authority and preconditions, so compromising Janus alone is
not enough to execute.

## Explicitly out of scope

Multi-user authorization, remote access, network exposure, encryption at rest,
and protection against a hostile same-OS-user process. Protect the database with
OS permissions and backups; `doctor` makes the first half observable but does
not make a backup policy.
