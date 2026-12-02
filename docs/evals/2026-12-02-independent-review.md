# Independent review — integrity, security, agent use, code and tests

Date: 2026-12-02
Commit reviewed: `54f7feb` (main)
Reviewer: Claude Code (a non-author seat; Codex wrote most of the reviewed code)

## Why this exists

Janus's guarantees are the product: a gate is open or closed, a ruling binds
the bytes reviewed, human and machine provenance never blur, and the history is
append-only. This review tried to break each guarantee through the interface a
caller uses and, where relevant, through the ledger file itself. Four
independent reviewers took one lens each; every finding listed below as
**reproduced** was then re-run by the lead reviewer on a throwaway ledger
before being recorded here. No live ledger was read or touched; all ledgers
were synthetic and lived in a scratch directory.

## Scores

| Lens | Score | One-line justification |
| --- | ---: | --- |
| Ledger integrity | 4/10 | Terminal exclusivity and concurrent closing hold; append-only, human provenance and ruling-time byte binding can each be defeated by ordinary tool behaviour. |
| Security | 6/10 | Storage, export and rollout plumbing is unusually careful; the two guarantees the product exists for are not enforced against the agents it serves. |
| Agent usability | 6/10 | The raise → board → show → decide → export loop is coherent; unvalidated input, tracebacks, invisible seat defaults and decay-check polarity trip a cold agent. |
| Code quality | 6/10 | Strong error-handling discipline; forgeable identity, option-like git revisions and uncaught SQLite errors. |
| Test quality | 6/10 | 33 of 50 mutations killed; export verification, delegation eligibility and several triggers rest on assertions that would pass without them. |
| **Overall** | **5/10** | Well-built plumbing around three core guarantees that are weaker than the documents say. |

## What held

- **One terminal state under concurrency.** 25 gates each raced by approve,
  refuse and supersede processes: every gate got exactly one ruling and one
  terminal audit event; losers got clean refusals.
- **UPDATE and DELETE are refused** on real rows of the append-only tables, and
  an edited migration file is refused by its checksum.
- **Learning-event triggers** refuse contexts after a ruling, feedback that
  impersonates the ruler, and predictions on a closed gate. Shadow predictions
  never write to `rulings`.
- **Stored-check preview** is escaped with `ascii()`, and consent binds the
  displayed command; a revision made in between invalidates it.
- **Storage privacy**: a new ledger is 0700/0600 even under umask 000;
  symlinks, hard links and a 0750 directory are refused.
- **Export**: written atomically at 0600; a forged export is refused when
  verified against a trusted receipt.
- **The model adapter is loopback-only** with no proxy or redirect, and model
  output cannot close a gate.

## Findings

Severity is relative to the supported shape: one operator, local ledger, agents
running as the same OS user. "Reproduced" means re-run by the lead reviewer.

### High

**H1. Append-only falls to `INSERT OR REPLACE`.** Reproduced.
`migrations/0001_initial.sql` (and 0002) refuse UPDATE and DELETE only. A
REPLACE conflict deletes the old row without firing DELETE triggers (SQLite
fires them only with `recursive_triggers` on). On a synthetic ledger an
approved ruling became `refused by kevin` with a forged reason via
`INSERT OR REPLACE INTO rulings`; `show` displayed the forgery and `doctor`
exited 0. The same mechanism rewrites `gates`, `audit_events`, `observations`
and `check_revisions`. `doctor`'s append-only proof probes only UPDATE and
DELETE on `audit_events`, and still passes after `DROP TRIGGER`.
0006 already guards `raise_requests` against exactly this, so the mechanism
was known. *Fix:* a `BEFORE INSERT … WHEN EXISTS (same key) RAISE` trigger per
append-only table, `PRAGMA recursive_triggers=ON` in `connect`, refuse new
`gate_options` once a gate is raised, and have `doctor` compare the trigger set
in `sqlite_master` against the expected one.

**H2. "Human ruling" is a label any caller can write.** Reproduced.
`core.seat_actor` (core.py:78) takes identity from `$USER`, whose docstring
calls it "an OS identity the caller could not forge locally". `USER=ceo janus
decide <id> --approve` records `ruled_by=ceo`. A ruling recorded with
`--seat codex` is still exported as `"type": "human_ruling"`, printed as "This
records that a human ruled", and counted by `shadow-report` as a human label.
THREAT_MODEL admits that any same-user process can write rulings; the README,
ADR 0006 ("only attributed human rulings are labels") and the docstring claim
more than that. *Fix:* identity from `pwd.getpwuid(os.geteuid())`; rulings
made under a declared seat recorded and exported as non-human and kept out of
labels. Whether `decide` should also require human presence (a TTY and a typed
gate id) is a product decision for the operator, because agents currently
record rulings relayed from the operator.

**H3. A ruling can bind bytes nobody reviewed.** Reproduced in code; raced in
review (6 of 60 and 3 of 60 approvals bound swapped bytes in two runs).
`decide` reads the artifact once for the drift warning (`cli.py:623`) and again
to record the digest (`core.py:1054`). A change between the reads is approved
with no warning and no `--yes`, and a consumer re-verifying against the ruling
digest accepts the unreviewed bytes. *Fix:* hash once, pass that digest into
`close_gate`, refuse a mismatch inside the same transaction, and accept an
`--expect-sha256` for the digest the human actually reviewed.

### Medium

**M1. Terminal controls and newlines reach what the human reads.**
Reproduced. Only check commands are escaped. A question carrying
`ESC[2K ESC[1G` displays as a different question; a `--consumer` with a newline
prints a fake `RULED approved by kevin` line under a gate that is still open;
an OSC 52 clipboard write reaches `list`, `board` and `show`. *Fix:* one
escaping renderer for all ledger, `$USER` and model text, and refuse C0, C1 and
bidi controls in prose fields at write time.

**M2. A stored command can run without leaving a record.** Reproduced. A check
that prints a non-UTF-8 byte ran (its side effect exists), then Janus raised
`UnicodeDecodeError` and recorded no observation. On timeout only `sh` is
killed; background children survive. *Fix:* capture bytes and decode with
`errors="replace"`, record the run on every path, and kill the process group.

**M3. A broken decay check reads as "not yet".** Reproduced. A check whose
command does not exist (exit 127) is recorded as `not yet` — measured, still has
time — so the board ranks the gate below unchecked ones. *Fix:* treat 126/127
as "check broken" and rank it with `unmeasured`.

**M4. Migrations are not atomic.** Confirmed in code (`core.py:685-687`):
each migration runs through `executescript`, then its `schema_migrations` row
is written separately; only 0006 opens its own transaction. A crash part-way
through 0004 left every command, `doctor` included, failing with "trigger
already exists". *Fix:* run each migration and its ledger row in one
`BEGIN IMMEDIATE … COMMIT`, and re-read applied versions after taking the lock.

**M5. A git binding accepts an option-like revision.** Reproduced.
`--bind repo@--git-dir` binds a digest of something that is not a commit, which
breaks "binds bytes, not names". *Fix:* `rev-parse --verify --end-of-options`
and require a full hex object id.

**M6. Gate text goes to whatever listens on the loopback port.** Confirmed in
code (`decision_engine.py:199-210`): the adapter checks that the address is
loopback, not who is listening. Any local user who binds 127.0.0.1:8140 while
the gateway is down receives the question and context of every predicted gate.
*Fix:* a Unix socket in a 0700 directory, or a shared token.

**M7. Rollout trusts the wheel the bundle vouches for.** Reported with a test
on the suite's own fixtures, not re-run by the lead reviewer:
`apply_upgrade.py` compares HEAD with a commit string in the manifest, but
nothing ties the wheel bytes to that commit. Requires a genuine bundle as a
template. *Fix:* rebuild reproducibly from HEAD and require identical bytes.

### Low

- **L1. `export --output` overwrites an existing file** (reproduced). Refuse an
  existing path without `--force`.
- **L2. A check can call `janus decide`**, so an "observation" can record a
  ruling under the operator's name. Run checks with a read-only flag Janus
  honours, and strip `JANUS_SEAT`.
- **L3. Check output is stored forever**, so a secret printed to stderr stays
  in `observations` and exports; checks inherit the caller's cwd and
  environment.
- **L4. Tracebacks on plausible input** (reproduced): an empty `--consumer`, an
  unknown `--cites`, a locked ledger (`sqlite3.OperationalError`), a missing
  `git`. Validate before INSERT and catch `sqlite3.Error` in `main`.
- **L5. `--horizon` is not validated** (reproduced: `tomorrow` accepted) and
  nothing expires a gate, while the help says it is the date the gate expires.
- **L6. `doctor` writes an audit row on every run** and its probes count any
  exception, including a lock, as "append-only enforced".
- **L7. `verify-export` reads unbounded input.**

### Test gaps (mutation check, 50 mutants)

Surviving mutants with no test failing:

- Export verifier semantic checks: record order, terminal-event type, binding
  evidence status (a human-ruled bound gate whose evidence was changed to
  `not_applicable` verifies), non-ruling option, selection equals records.
- Delegation eligibility: removing the `human_only_gate_kinds` or
  `human_only_environments` blocker fails nothing; no test uses an
  `irreversible` or `resource` kind or a `production` environment.
- Append-only tests accept any `DatabaseError`: removing `gates_no_delete`
  survives (a foreign key also raises), and `gate_options` and the
  one-feedback-per-ruling trigger are not covered.
- Coverage is 72% in-process; CLI paths run in subprocesses are unmeasured, and
  `shadow-report` has no test.

### Documentation drift

- The `core.seat_actor` docstring, the README ("never impersonates a person")
  and ADR 0006 claim provenance the code does not enforce (H2).
- AGENTS.md describes "a delegated verdict, its delegation" as durable records;
  no delegation code exists yet.
- ROADMAP's "20 invariant tests green" is stale.
- The README quickstart's `decide … --reason-code … --counterfactual` fails
  without a prior `janus context`.

## Recommended order of repair

Each item is a separate PR. All but the last touch surfaces AGENTS.md reserves
for human review.

1. **Append-only that holds** (H1, M4, L6): new forward-only migration with
   insert-conflict triggers, atomic migrations, a `doctor` that checks the
   trigger set without writing.
2. **Rulings bind what was reviewed** (H3, M5).
3. **Honest provenance** (H2): real OS identity; seat-attributed rulings are
   not human labels; the human-presence question decided by the operator.
4. **Safe display and checks** (M1, M2, M3, L1, L2, L4, L5, L7).
5. **Test gaps** from the mutation check.

Not recommended before these: advancing ADR 0006 past M6. The record that
would train a model is the record H1 to H3 show is not yet trustworthy, and the
corpus has no refusals.
