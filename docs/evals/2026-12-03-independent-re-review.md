# Independent re-review after the repairs

Date: 2026-12-03
Commit reviewed: `f60d764` (main)
Previous review: [2026-12-02](2026-12-02-independent-review.md), at `54f7feb`
Reviewer: Claude Code

## Why this exists, and its bias

The [2026-12-02 review](2026-12-02-independent-review.md) scored Janus 5/10 and recommended a series of repairs. Those repairs merged as #69–#79. The lead reviewer of this re-review also wrote most of them, and had graded the result 7.5/10 before this review began. A self-grade is not evidence, so this review uses the same method as the first one, with three changes meant to keep the author's view out of it.

- **Five reviewers, one lens each.** Each worked in a fresh context, in its own checkout and virtual environment.
- **No anchoring.** Four reviewers (integrity, security, agent usability, code and tests) were not given the repair list, the self-grade, or the previous findings, and were asked not to read the previous review. The fifth reviewer re-ran every previous finding. It was told to judge from code and behaviour only, not from commit messages or PR text.
- **Lead re-run.** Every finding below marked **reproduced** was re-run by the lead on a throwaway ledger before it was recorded. Findings that only the reviewer ran are marked **reviewer-reproduced**.

All ledgers, repositories, gateways and rollout installs were synthetic and lived in scratch directories. No live ledger was read or touched.

Limits:
- Creating a second OS account was refused in this environment. The security and code reviewers ran their cross-account repros under unused numeric uids with `setpriv`. The integrity and regression reviewers ran everything as the same user, which is the supported shape.
- Only Python 3.11 was exercised.

## Scores

| Lens | 2026-12-02 | Now | One-line justification |
| --- | ---: | ---: | --- |
| Ledger integrity | 4/10 | 5/10 | One terminal state holds under 960-process races, and every keyed rewrite is refused. Append-only still falls to a REPLACE on the hidden rowid, and text and git bindings can bind bytes the human never saw. |
| Security | 6/10 | 7/10 | Storage, the Unix-socket gateway check and check consent held against another account. Fake ruling lines, unrecorded check runs and an unverified rollout wheel remain. |
| Agent usability | 6/10 | 6/10 | About 60 error paths produced no traceback. Receipts, `show --json` and closure wording still omit or misstate the fact an agent needs before it acts. |
| Code quality | 6/10 | 6/10 | Invariants are enforced in the database. Two 1,800-line modules mix concerns, the same rule is written up to five ways, and several exceptions still escape as tracebacks. |
| Test quality | 6/10 | 7/10 | 39 of 50 mutants were killed (previously 33 of 50), and every earlier test-gap mutant is now killed. No test covers the rowid bypass, signal-killed checks or newlines in a locator. |
| **Overall** | **5/10** | **6/10** | The repairs are real and mostly hold, but two High findings remain, and several repairs have a hole on the path next to the one that was fixed. |

**Several findings are holes in the repairs themselves:**
- R1 (migration 0007);
- R5 (#75);
- R6 (#71);
- R7 and L4 (#72).

The independent score, 6, is lower than the author's self-grade, 7.5.

## What held

- **One terminal state under concurrency.**
  - 60 gates were each raced by 16 forked processes running every closing command; 40 more gates by 12 shell processes. Every gate got exactly one ruling and one terminal audit event.
  - 308 collisions were caught at the INSERT by triggers, not only by the Python pre-check.
- **Keyed rewrites are refused on every append-only table.** UPDATE, DELETE, `INSERT OR REPLACE`, `REPLACE`, UPSERT and conflicting `INSERT OR IGNORE` are all refused, with `recursive_triggers` on or off. A raised gate takes no new option. Dropping a trigger, renaming a table or editing trigger SQL through `writable_schema` is reported by `doctor`.
- **Atomic migrations.** An injected failure and a SIGKILL during migration 0004 both left the ledger at a clean prior state. 24 concurrent first opens all succeeded.
- **File bindings under a race.** 150 gates were decided while a thread flipped the bound file between A and B: 0 recorded B, and `--expect-sha256 A` recorded A or refused. Drift needs `--yes` or a matching `--expect-sha256`.
- **Git revisions.** Option-like revisions (`--git-dir`, `--output=…`, `--all`, `-h`), trees, blobs and `HEAD:path` are refused, and a 40-hex branch name resolves to the object.
- **Identity.** `USER` and `LOGNAME` no longer name the ruler; the effective uid does. Seat-relayed rulings are labelled in `decide` and `show`, and are excluded from `shadow-report`.
- **Learning records.** Contexts and predictions after a terminal event are refused by the database, and nothing outside `rulings` changes a gate's state.
- **Export.**
  - Round trips verify.
  - With a trusted receipt, every fully resealed tamper was refused: reason, relayed→human, state, v2→v1.
  - `export --output` refuses to overwrite without `--force` and writes 0600.
  - `verify-export` caps input at 64 MiB.
- **Storage against another account.**
  - A new ledger is 0700/0600 under every umask, and WAL and SHM files too.
  - Pre-created directories, symlinks, foreign-owned files and world-writable ancestors are refused, and `doctor` reports each.
- **The Unix-socket gateway.** A socket in another account's directory, in a sticky directory, behind a symlink or via `../` is refused with `gateway.unsafe_socket`, and nothing is sent.
- **Stored checks.**
  - Consent binds the displayed command: a revision while the prompt is open runs nothing.
  - A timeout kills the process group.
  - `JANUS_READ_ONLY` refuses writes from inside a check.
  - A check that cannot run (126/127) reads "broken".
- **Errors and validation.** Gate-id typos, missing or empty fields, bad horizons, a held write lock, missing `git` during `raise`/`decide`, and unsafe directories all produce one-line refusals.
- **Idempotent raises.** A retried `--request-id` returns the same gate, and a conflicting retry is refused.

## Previous findings

The regression reviewer re-ran each 2026-12-02 item; the lead re-ran H1, M2, M3 and M7.

| Item | Verdict | Evidence |
| --- | --- | --- |
| H1 append-only vs REPLACE | partially fixed | Keyed REPLACE, UPSERT and `UPDATE OR REPLACE` are refused on all eight tables. A REPLACE on the hidden rowid is not (R1). |
| H2 forgeable human ruling | partially fixed | Identity is the effective uid, and relayed rulings are typed in v2 and excluded from labels. Gaps remain: empty `--seat ""`, the v1 receipt, and `stats` (R5). |
| H3 ruling binds unreviewed bytes | fixed for files | Hash once, re-compare before the write, `--expect-sha256`. Git and text bindings have new holes (R2, R4). |
| M1 terminal controls | partially fixed | Refused at write time in prose fields and escaped in readers. Binding-error sentences and `revise-check` still pass line breaks (R6). |
| M2 check runs without a record | partially fixed | Bytes are decoded safely, and timeouts kill the group. SIGTERM, SIGHUP, a held lock and huge output still leave no record (R7). |
| M3 broken check reads "not yet" | partially fixed | Exits 124, 126, 127 and 130 read broken. Signal-killed checks still read "not yet" (L4). |
| M4 non-atomic migrations | fixed | Failure injection and SIGKILL mid-migration left a clean state. |
| M5 option-like git revision | fixed | `--end-of-options` plus a full-hex check. |
| M6 loopback listener gets gate text | partially fixed | An opt-in `unix:` socket is verified before every request. The default is still TCP (R9). |
| M7 rollout trusts the bundle's wheel | still present | R8. |
| L1 export overwrites | fixed | |
| L2 check calls `janus decide` | partially fixed | Refused, unless the check unsets `JANUS_READ_ONLY` or sets it empty (L7). Documented. |
| L3 check output stored forever | still present | L5. |
| L4 tracebacks on plausible input | fixed for the listed inputs | New traceback paths: R13, L12. |
| L5 horizon unvalidated | fixed | |
| L6 doctor writes and counts locks | fixed | One branch is untested (see test gaps). |
| L7 verify-export unbounded | fixed | 64 MiB cap. A FIFO argument still blocks (Info). |
| Test gaps (verifier, eligibility, triggers, coverage) | fixed | Every listed mutant is now killed. Coverage is 84% including subprocesses. |
| Doc drift (seat_actor, AGENTS, quickstart) | fixed | The ROADMAP "20 invariant tests" line is a dated milestone and was left alone. |

## Findings

Severity is relative to the supported shape: one operator, one local ledger, agents running as the same OS user.

### High

**R1. Append-only falls to a REPLACE on the hidden rowid.** Reproduced.
- **Mechanism.** Migration 0007 refuses an insert that conflicts on a table's declared key. `gates`, `gate_options`, `rulings` and `schema_migrations` are rowid tables. An `INSERT OR REPLACE` that names an existing `rowid` and a new key deletes the old row without firing any guard on a plain `sqlite3` connection. Janus's own connection sets `recursive_triggers`, so only an outside writer gets through.
- **What the lead saw.** On a synthetic ledger, two statements turned an approved ruling into `refused … reason: FORGED`:
  1. replace the ruling's rowid with a decoy row;
  2. insert a new ruling for the gate.

  `doctor` exited 0, and `verify-export` of a fresh export printed `State: refused` and exited 0.
- **Wider reach** (reviewer-reproduced):
  - the same mechanism rewrote a gate's question;
  - a variant reopened an approved gate;
  - on `schema_migrations` it deleted 0008's history row, after which every command fails.
- **Fix.** A forward-only migration whose `*_no_replace` triggers also refuse `NEW.rowid` matching an existing row (or a rebuild as `WITHOUT ROWID`). A test for the rowid conflict on every table. An export and `doctor` cross-check that each ruling matches its terminal audit event.

**R2. A text binding binds bytes no human can see.** Reproduced.
- **Mechanism.** `--bind-kind text --bind "<text>"` stores the locator `inline` and the SHA-256 of the text, then discards the text. Neither `show`, `decide` nor the export shows it.
- **What the lead saw.** A gate asking to publish "Release ships Friday, no data migration" was bound to text saying the release "includes a data migration that drops the legacy table". `show` printed only `text:inline` and a digest prefix, and `decide` recorded "a human ruled". A consumer hashing the text it is about to publish matched the ruling.
- **Why it is High.** This breaks "a ruling approves specific bytes" (README, VISION, ADR 0001) through the normal CLI, with no tampering.
- **Fix.** Store the bound text (size-limited, control characters refused), print it in `show` and `decide`, and carry it in exports. Until then, refuse a text-bound approval without `--expect-sha256`.

### Medium

**R3. `doctor` certifies a ledger whose guards were neutralized.** Reproduced.
- **The `--` trick.** `_normalized_sql` strips `--…` comments even inside string literals. All 24 append-only triggers were rewritten so that their stored SQL normalizes to the packaged text but their `RAISE` never fires. The question, the ruling (refused → approved) and the audit trail were then edited in place. `doctor` printed "append-only enforced" and "triggers match the packaged migrations", and exited 0.
- **Drop, edit, recreate.** Dropping a guard, editing a row and recreating the guard also passes `doctor`, and nothing cross-checks a ruling against its terminal audit event.
- **Fix.** Compare `sqlite_master.sql` exactly, or with a real tokenizer. Cross-check rulings against audit events. Run `PRAGMA foreign_key_check`. Document that drop-edit-recreate is detectable only against an earlier receipt or backup.

**R4. A git binding binds a commit id, not the bytes the human looked at.** Reproduced.
- **Replace refs.** With a `refs/replace` entry, `git show <bound commit>` displays one tree while the bound commit, in any clone without that ref, holds another. `show` reports "binding matches: the bound bytes are the live bytes" either way.
- **The ref is discarded.** Binding `repo@feature/x` stores only the resolved commit. After `feature/x` gains an unreviewed commit, `show` still says the binding matches, while the consumer's instruction is to merge `feature/x`.
- **`--expect-sha256`** takes the SHA-256 of the commit-id text, which is documented nowhere.
- **Fix.** Run git with `GIT_NO_REPLACE_OBJECTS=1` and a scrubbed `GIT_*` environment, and refuse while `refs/replace/<sha>` exists. Keep the requested ref and show where it now points. Accept a commit id in `--expect-sha256` for git. Document how a consumer re-derives the digest.

**R5. Relayed rulings can still read as human.** Reproduced.
- **Empty seat.** `--seat ""` is accepted, silently overrides `JANUS_SEAT`, and records a plain human ruling that counts as a human label. A wrapper passing `--seat "$SEAT"` with the variable unset does this.
- **The receipt.** The default (v1) verification receipt that the README tells consumers to rely on carries no actor and no type, so a relayed approval verifies as a plain "approved".
- **`stats`.** It prints "approved 1 of 1 ← a human actually ruled" when the only ruling was relayed.
- **Fix.** Refuse an empty `--seat`. Put the actor and a relayed flag in every receipt. Annotate only rulings that pass `is_human_label`.

**R6. Line breaks still reach the terminal and print a fake ruling.** Reproduced.
- **Binding paths.** A bound file whose path contains `\n  RULED approved by …` is escaped on the `binding` line. Once the file is gone, the `CANNOT VERIFY` sentence prints the raw path, and the fake `RULED approved` line appears under an `[open]` gate in `show`, `doctor` and the `decide` refusal.
- **`revise-check`** echoes the previous command raw.
- **Fix.** Pass every sentence and error that quotes ledger data through `_shown()`, and refuse control characters in binding locators at raise time.

**R7. A stored check can run and leave no record.** Reproduced.
- **SIGTERM or SIGHUP.** Janus exits 124 while the check, which runs in its own session, keeps going. Its side effect lands later, and no observation is written.
- **Lock contention.** A write lock held by another process for more than 5 seconds means the check runs, then the observation insert fails. The suggested retry runs it again.
- **Huge output** (reviewer-reproduced). Output is fully buffered before it is truncated, so 1.5 GB of output raised `MemoryError` with no record.
- **Fix.** Treat SIGTERM and SIGHUP like an interrupt (kill the group, record 130). Write a "started" observation first, or hold the write lock across the run. Read output incrementally with a cap.

**R8. Rollout installs bytes not built from the reviewed commit.** Reproduced by the security reviewer on a synthetic install, then confirmed by the lead from the artifacts it left.
- **Mechanism.** A candidate wheel with one added line was swapped into the prepared bundle and its hash rewritten in the bundle's own manifest.
- **What was found.** `apply --yes` succeeded. The installed release for the fixture's candidate commit contains the added line, which that commit does not, and the receipt records the tampered wheel's digest. This is M7 from the previous review, unchanged.
- **Fix.** Print the manifest digest at prepare time and require it at apply. Build with replace objects and local attributes disabled. Compare the wheel's files with the commit's tree.

**R9. The default model transport is still TCP loopback.** Reviewer-reproduced across accounts; the default was confirmed in code by the lead.
- **What happens.** A second account holding `127.0.0.1:8140` received a gate's full question and context, and its `approve` reply was recorded as a shadow prediction, which feeds `shadow-report`.
- **Fix.** The `unix:` transport exists. Make it the default once Vulcan serves the socket, and until then warn on every TCP `predict`.

**R10. A refused ruling can name a chosen option.** Reproduced.
- **What happens.** `decide --refuse --option split` is accepted. `show` prints `RULED refused … chose: split`, and the receipt prints `State: refused` with `Selected option: 'split'`. A consumer told to "implement the chosen layout" builds the refused one.
- **Fix.** Refuse `--option` with `--refuse` (in code and by trigger), and never print a selection on a refusal.

**R11. Binding drift is reported only in prose.** Reproduced.
- **What happens.** After an approved file changed, `show` printed `BINDING NO LONGER MATCHES` but exited 0. `show --json`, which the README points agents to, has no binding-status field. `list --unmeasured-delivery` showed the gate with no warning.
- **Fix.** Add `binding_status` and the live digest to `show --json`, and mark drift in the board and lists.

**R12. Non-ruling closures are printed and typed as rulings.** Reproduced.
- **Supersede.** After `supersede`, `show` prints `RULED superseded by …` and "ruled on bytes: NONE RECORDED — Janus could not read the artifact", which is false, plus "Re-verify the digest against the live artifact before acting".
- **Withdraw.** A withdrawal by a different seat is announced as "the raiser took the question back".
- **JSON.** The key is `ruling.ruled_by` for every terminal state.
- **Fix.** Print a "CLOSED (no ruling)" block with no bytes or authority line, say who closed it, and flag `is_ruling` in JSON.

**R13. Unreadable or over-long bind paths crash with a traceback.** Reproduced (lead: the over-long variant).
- **Mechanism.** `digest_file` calls `Path.is_file()` outside its `try`.
- **What happens.** A 300-character path crashes `raise` with `OSError: File name too long`. The reviewer showed, as an unprivileged uid, that a bound file in a directory that becomes unreadable crashes `show`, `decide` and `doctor` with `PermissionError`, so the health tool cannot report the gate.
- **Fix.** Map `OSError` to a refusal inside `digest_file`.

### Low

- **L1. Learning feedback can be backfilled.** Reproduced. A raw insert after the ruling, citing an older context, is accepted, and `doctor` exits 0. Feedback is also written for relayed rulings. THREAT_MODEL says neither can happen.
- **L2. Any seat can withdraw or expire anyone's gate.** Reproduced. ADR 0001 describes withdrawal as the raiser's act.
- **L3. `doctor` does not see schema or row invalidity.** Reproduced.
  - A renamed `rulings` column passes `doctor`, then `show` crashes with `KeyError`.
  - Reviewer-reproduced: a malformed digest or timestamp passes `doctor` but breaks `export`, `board` and `stats`.
- **L4. A check killed by a signal reads "not yet".** Reproduced (`exit=-9 (not yet)`). It ranks below unchecked gates.
- **L5. Check output is stored forever and exported.** Reproduced. A token the check printed from the inherited environment appears in the export. Checks inherit the caller's full environment and cwd.
- **L6. The check preview can be padded.** Reproduced. A ~4,000-space run pushes the executed prefix off-screen, and the command runs.
- **L7. `JANUS_READ_ONLY=` (empty) disables the in-check write guard.** Reproduced.
- **L8. `export --output` follows a symlink in the named path.** Confirmed in code; reviewer-reproduced across accounts. Ownership is checked only on the resolved target, so another account's symlink can redirect the write.
- **L9. The model adapter's remaining gaps.** Reviewer-reproduced:
  - an invalid gateway provider fails without a recorded abstention, after the gate text was sent;
  - the timeout applies per receive, not in total (59 s against `--timeout 2`);
  - C1 and bidi characters are stored in the summary.
- **L10. `decide --yes` is the drift override.** Reproduced. The same flag means "skip the prompt" elsewhere, and the drift refusal points at `--yes` rather than `--expect-sha256`.
- **L11. The commands an agent polls are not machine-readable.** Reproduced. There is no `board --json`, `check` exits 0 whatever the outcome, and every error exits 2.
- **L12. More traceback paths.** Reproduced: non-UTF-8 arguments (`UnicodeEncodeError`) and `doctor` without `git` (`FileNotFoundError`). Reviewer-reproduced: Ctrl-D at the check prompt (`EOFError`).
- **L13. `predict` refuses seats the rest of Janus accepts.** Reviewer-reproduced: `JANUS_SEAT=codex` or a seat containing `.`.
- **L14. Unbound approvals.** Reproduced. The quickstart gate binds nothing, and `show` still says to re-verify a digest that does not exist.
- **L15. Writer-side invariants enforced only by the exporter.** Reviewer-reproduced. An option on a non-ruling closure, accepted through the core API, makes every later full-ledger export fail.
- **L16. Transaction handling.** Reviewer-reproduced. `raise_gate` commits the caller's open transaction.

### Info

- **Error text that misleads** (reproduced in part):
  - an empty `--reason` leaks the raw CHECK constraint;
  - a duplicate option id says "Run `janus show` on the gate" when no gate exists;
  - a locked `raise` gives no `--request-id` hint;
  - missing `git` on `decide` suggests superseding.
- **Rules scattered across modules.** The same rules are written several ways, and four versions disagree: evidence references accept a bidi override that `--consumer` refuses. SHA-256 patterns appear five times, and exit-code classification and effective-check logic twice each.
- **Small robustness gaps:**
  - `verify-export` on a FIFO blocks;
  - a `setsid` child of a check survives the timeout;
  - a read command inside a check without `--db` creates `~/.janus`.
- **Hotspots.** `cmd_board` (188 lines, 43 branches), `cmd_show`, `close_gate` and `cmd_doctor` are the size hotspots. `core.expected_triggers` and `core.latest_observation` are unused outside tests.

### Test gaps (50 new hand-made mutants)

39 of the 50 mutants were killed (78%), or 39 of 47 excluding three where a second layer still holds. Survivors, each confirmed against the full suite:

- **Options.** `ruling_option_must_exist` without its gate match: approving with another gate's option id is refused only by that trigger, and no test uses a real foreign option.
- **Eligibility.** The two eligibility blockers that depend on a fact's value (a required fact set false, a protected fact set true) can be removed without failing a test.
- **Git peeling.** Dropping the `^{commit}` peel survives.
- **Non-ruling closures** recording bound bytes survive.
- **`is_human_label`** ignoring state survives.
- **Bidi isolates** (U+2066–2069) dropped from the unsafe set survive.
- **`0.0.0.0`** added to the adapter's loopback allowlist survives.
- **No tests at all** for:
  - a rowid-conflict REPLACE;
  - a check killed by a signal or by SIGTERM to Janus;
  - newlines in a locator;
  - the wheel-to-commit link;
  - the `doctor` branch that counts only a `janus:` refusal as enforcement.

Coverage including subprocesses is 84%: `cli` 85, `core` 85, `export` 90, `decision_engine` 75. The adapter's TCP path and response checks are not covered.

### Documentation drift

- **"Refusals are sentences, not tracebacks"** (`cli.py:3`, `core.py:84`) versus R13 and L12.
- **THREAT_MODEL's display promise** that rows "stay inert" with "every line break" visible, versus R6.
- **THREAT_MODEL's check promise** that every started check is recorded, versus R7 and L4.
- **"Never counted as a human label"** (README, THREAT_MODEL) and **ADR 0006's** "no machine record may render as a human ruling", versus R5.
- **THREAT_MODEL's feedback promise** that feedback "binds the latest earlier context … cannot be backfilled", versus L1.
- **Migration 0007's comment and THREAT_MODEL** ("cannot be updated, deleted or replaced"), versus R1.
- **ADR 0001 on digests and closures:**
  - "sha256 is computed over the artifact content" versus git and text digests (R2, R4);
  - "withdrawn (the raiser retracted)" versus L2;
  - supersede "takes an optional binding" versus no such flag.
- **"Every decision binds bytes"** (VISION, AGENTS) versus optional binding and the unbound quickstart (L14).
- **The rollout promise:** README and ADR 0005 say wheels are built "from exact committed trees" and identity is "derived from artifact digests and commits", versus R8.
- **Undocumented environment variables.** `JANUS_DB` is undocumented, and `JANUS_SEAT` is absent from `--help`.

## Recommended order of repair

Each item is a separate PR. The first five touch surfaces AGENTS.md reserves for human review.

1. **Append-only that holds** (R1, R3, L3): a migration closing the rowid path, exact trigger comparison, ruling↔audit cross-checks in `doctor` and export, and rowid tests.
2. **Bindings that bind what the human saw** (R2, R4, R11): store and show bound text; git without replace objects, keeping the ref; binding status in JSON.
3. **Provenance without gaps** (R5, R10, R12, L1, L2): refuse an empty seat, actors in every receipt, honest closure display, no option on a refusal, a tighter feedback trigger.
4. **Every check run leaves a record** (R6, R7, L4–L7): signal handling, a record before or around the run, bounded output, escaped echoes, a stricter read-only guard.
5. **Rollout bound to the commit** (R8).
6. **Model transport** (R9, L9): make `unix:` the default once Vulcan serves it.
7. **Agent-facing polish** (R13, L10–L14, Info): `board --json`, distinct exit codes, traceback paths.
8. **Test gaps** from the mutation check.

Not recommended before items 1–3: real use of Janus as the record of human decisions, or any step of ADR 0006 past shadow predictions. R1 and R2 mean a ruling can still be rewritten, or bound to bytes nobody saw, without any Janus surface noticing.
