# ADR 0001: The gate model

- Status: Accepted (2026-08-24; M0 exit review completed in `3a0e907`)
- Date: 2026-08-23
- Amended: 2026-08-24 (open questions resolved against a real corpus);
  2026-08-29 (delivery evidence generalized after live-ledger measurement)

## Context

An AI fleet operating under a rule that a human approves anything irreversible
produces a continuous stream of pending decisions. On the fleet this was built
for, 416 of 558 handoff documents contained such a gate, spread across five
surfaces that each hold it incidentally: handoff `open:` sections, an issue
tracker, a chat channel, a rules file, and per-agent memory files.

None of those surfaces is wrong; none of them owns the thing. An issue tracker
models work, and a decision is not work. A chat channel models discussion, and
a decision is not a message. A handoff models a session boundary, and a decision
outlives the session that raised it.

The specific failures this causes are observable:

- **Silent expiry.** A decision that mattered on Monday is irrelevant by Friday,
  and nothing says so; the human re-derives the context to discover it is moot.
- **Approval drift.** An approval given for "the PR" is later treated as
  covering a changed PR. This fleet has already paid for this once, in an
  execution module whose manifest binding compared a caller-supplied digest to
  a caller-supplied object.
- **Unrankable queues.** Every raiser believes its own gate is urgent, so a
  self-declared priority field sorts by insistence rather than by risk.
- **Orphan gates.** A gate is raised, the raising session ends, and no consumer
  exists to act on the answer. The human answers into a void.

## Decision

Janus models exactly one entity — the **gate** — and one terminal event per
gate, the **ruling**.

### The gate

A gate is one decision that only a human can make. It carries:

- `id`, `raised_by` (seat), `raised_at`
- `question` — one sentence a tired human can answer
- `kind` — which category of irreversibility makes this a human's call
- `binding` — optional; `{artifact_kind, locator, sha256}`
- `decay` — what worsens while it waits, with an optional re-runnable check
- `consumer` — who acts on the answer, and what they do with each outcome
- `horizon` — optional; the date the answer is needed by. Once it passes, the
  board marks an open gate overdue. Nothing closes the gate: expiry is the
  explicit `janus expire`
- `options` — optional ordered alternatives; empty means approve/refuse
- `state` — `open`, `approved`, `refused`, `expired`, `withdrawn`, `superseded`

`question`, `kind`, `decay`, and `consumer` are required. A gate without a
consumer is a note; a gate without decay has no claim on attention; a gate whose
question cannot be answered in one sentence has not been thought through. The
schema refuses all three rather than accepting a degraded record.

### The ruling

A ruling is `approved` or `refused`, carries a reason and the digest it was
bound to at the moment of ruling, and is terminal. When the gate carries
`options`, an `approved` ruling must also name exactly one option id. Only an
approval names one: a refusal chooses nothing, and neither do the three
outcomes below (enforced at write time since migration 0009).

Three terminal outcomes are not rulings, because nobody ruled: `expired` (the
gate was closed unanswered, normally once its horizon passed), `withdrawn`
(the question was taken back; any seat may withdraw, and who withdrew is
recorded), and `superseded` (the world moved past it — see the resolved open
questions below, where the corpus shows this is the most common outcome of
all).

The record is append-only. A reversal is a **new gate** that cites the prior
gate, never an edit. This mirrors the correction discipline already used
elsewhere in the fleet: the record extends, it does not rewrite.

### Binding is the load-bearing rule

A ruling approves specific bytes. `sha256` is computed over the artifact
content, and the ruling stores the digest observed at ruling time. A consumer
must re-verify that digest against the live artifact before acting.

*Implementation note (2026-12-05):* an inline `text` binding stores the
SHA-256 of the text and not the text, since Janus never stores the artifact
under decision. No Janus surface can show such a gate's bytes, so an approval
must be given the text itself by the approver; the digest is printed by Janus,
so it proves nothing. Janus refuses an approval that is not given the bound
text (independent re-review R2). A file
binding stays the way to let anyone re-read the bytes later.

Janus records the binding. Janus does not enforce it. Enforcement in Janus would
put it in the permission path, which is the one place it must never be — an
approval record is evidence that a human ruled, and evidence does not confer
authority.

### Decay replaces priority

There is no priority field. `decay` is prose describing what the delay costs,
plus an optional `check` command whose exit status indicates whether the decay
has occurred. A board sorted by observed decay is sorted by risk of loss.

This is continuous with the fleet's existing rule that priority means risk of
loss rather than effort; decay makes that rule temporal and checkable.

## Consequences

**Accepted:**

- Raising a gate costs more than writing a line in a handoff, because four
  fields are mandatory. This is deliberate, and it is also the largest adoption
  risk. It is mitigated by making the cheapest correct path the documented
  default, not by relaxing the fields.
- Janus cannot answer "is this authorized?" — only "did a human rule, on what
  bytes, and when." Consumers keep their own checks.
- A gate can expire while still mattering. That is a real outcome and it is
  recorded as one, rather than being hidden by an indefinite queue.

**Rejected:**

- *Auto-approval or risk scoring that skips the human.* The record's entire
  value is that a person decided.
- *Storing the artifact.* Digest and locator only; the artifact lives where it
  lives.
- *A priority integer.* It measures the raiser's feelings.
- *Cross-module write seams in milestone 1.* Every sibling in this fleet that
  built a seam before it had a proven consumer closed it again.

## Open questions — resolved 2026-08-24

Settled against twelve real gates from one session rather than by taste. The
corpus is `docs/evidence/2026-08-24-gate-corpus.md`; two of the three answers
came out differently than the leaning recorded when this ADR was written.

### `kind` is a fixed enum, but NOT the irreversibility list

The obvious enum was the fleet's RED categories. Measured against the corpus it
covers **3 of 12**. The rest are perfectly reversible design and policy calls
that need a human because the human owns the taste, the authority, or the
resource. `kind` therefore answers *why this needs a person*, not *how
dangerous it is*:

- `irreversible` — cannot be undone once done
- `authority` — only the owner may rule: doctrine, legal, process
- `taste` — a design choice with no dominant answer
- `resource` — only the human can supply it: a credential, money, hardware

Four values covered all twelve with nothing left over and nothing forced. No
`other`: an escape hatch would absorb exactly the gates worth noticing. A gate
that fits none of these is evidence the enum is wrong, and that is a finding to
raise, not a value to add casually.

#### Stated limitation: this enum has never been tested out of sample

Recorded 2026-08-24 after the M0 non-author review (codex; full text in
`shared/handoffs/2026-08-24_janus-m0-pr1-review-codex.md`), which returned HOLD
on exactly this claim. The objection is accepted as accurate and is written down
here rather than acted on. Kevin's call, same day.

The evidence for "four values cover the space" is circular in a way worth being
blunt about: twelve items, from one session, raised by one operator, and three
of the twelve are Janus's own design questions. `resource` rests on a single
example — gate #2 — which this ADR elsewhere argues is not a decision at all.
"Nothing was forced" is what a well-fitted model and an overfitted one both look
like from inside the training set.

The review offered a candidate counterexample: an epistemic or
evidence-sufficiency gate, such as whether conflicting measurements justify
declaring a safety claim established. Its argument is that `taste` can only
absorb this by becoming a catch-all and `authority` only by making the boundary
non-operational. That specific case is arguable — "only the owner may declare
this established" reads as `authority` without much strain — but the structural
point does not depend on the example landing, and the structural point stands.

What was decided, and why it is not "we disagree": the enum stays at four
because no real gate has yet failed to classify. The trigger for revisiting is
an observed failure, not a further argument — the first gate a seat cannot honestly
place in one of the four is the finding, and per the paragraph above it should be
raised as such rather than forced. That trigger is cheaper and more honest than
guessing at a fifth value now, and it is deliberately falsifiable: if this enum
is wrong, using it is what will show that.

### Multi-option gates: YES, and they are the majority

Six of twelve gates present two or three named alternatives with costed
trade-offs, including both of the highest-stakes ones. Approve/refuse alone
would flatten half the corpus into prose.

A gate carries an optional ordered `options` list. Empty means approve/refuse.
Non-empty means the ruling selects exactly one option id, and a ruling that
names no option — or an unknown one — is refused at write time. The raiser
states the recommended option; a queue that offers choices without a
recommendation just moves the work.

### `horizon` is OPTIONAL

Six of twelve carry a real deadline, and every one of those is a gate blocking
work already in flight. The other six have no honest date. Making it mandatory
would manufacture six invented dates to get six real ones, and invented dates
are what teach an operator to ignore the field.

### Two things the corpus surfaced that this ADR had not considered

**A terminal `superseded` outcome is required.** Gate #1 — a review requested
at 18:17, its PR merged at 22:10 without it — was neither decided, refused, nor
expired. Nothing timed out, nobody retracted, nobody ruled: the world moved past
the question. This is the most common decay mode observed, and a state machine
lacking it accumulates open gates whose subjects already shipped. A board that
lies once stops being read. `superseded` records what overtook the gate, and is
set by whoever observes it, not only by the raiser.

The full terminal set is therefore: `approved`, `refused`, `expired`,
`withdrawn`, `superseded`.

**Not every gate is a decision.** Gate #2 asks the operator to *do* something
only they can do — mint a credential. It has a question, a consumer, decay, and
it blocked three artifacts for hours, but no ruling makes a token exist. It is
admitted under `kind: resource`, and its ruling means "I will" or "I won't" —
which deliberately leaves a gap between the ruling and the effect. That gap is
real and must not be hidden: an `approved` resource gate is a promise, not a
delivery, and the consumer still has to check that the thing arrived.

## The last two, resolved 2026-08-24

### `superseded` takes an OPTIONAL binding and a REQUIRED reason

A ruling's digest is a **security** control: it stops an authorization drifting
onto different bytes. A supersession authorizes nothing, so copying the digest
requirement there would be cargo-culting the pattern rather than reusing it.

It also would not buy what it appears to. A digest proves *what* overtook the
gate, never *that* it did — anyone closing a gate wrongly can attach a perfectly
valid digest of an unrelated artifact. The real protection is that supersession
is attributed and append-only, so a wrong close is visible and answerable, and
re-raising is cheap.

So: `reason` is required, and an optional `binding` records the overtaking
artifact where one exists — a merge commit, a released tag. Required where
available in spirit, unenforceable in schema, and deliberately not a gate on
recording the truth. The honest case is a person noticing something already
shipped; they have a fact, not always a digest. A model that makes the honest
path harder than the careless one gets the careless one.

`superseded` is the only terminal state settable by someone who is neither the
raiser nor the ruler, which is exactly why it carries the strictest attribution
and the loosest binding. (As built, any seat can also withdraw or expire a
gate; each close records who made it, and Janus names that closer rather than
assuming the raiser.)

*Implementation note (2026-12-03):* the optional supersession binding is not
implemented. `janus supersede` takes a required `--reason` and no binding
option, and a supersession records only its reason, actor and time: the
terminal row's `bound_sha256` is the ruling-time digest of the gate's own
artifact and is never written for a supersession. Today the `reason` is where
the overtaking merge commit or tag is named. Recording an overtaking artifact
would change what that digest means, or add a column, and its export, so it is
left for a separate decision.

### A consumer effect needs a delivery check, not a new state

The corpus case is live and still unresolved as this is written. Gate #2 asked
the operator to mint a credential. The operator agreed — and the file still does
not exist, so three downstream artifacts remain blocked. A model that closes the
gate at `approved` would show it done while the consumer is still stuck. That is
the same lie as a stale open gate, merely inverted, and it is the more dangerous
direction because it looks like progress.

Rejected: keeping the gate open until delivery. That conflates the decision with
the act and destroys a genuinely useful distinction — "agreed, not yet done" is
not the same condition as "not yet decided", and an operator needs to tell them
apart.

Rejected: treating it as the consumer's business. Today proves it is not. The
consumer had no way to signal that an approved gate had not landed.

Resolved: a gate may carry an optional `delivery.check` — a command whose exit
status reports whether the promised consumer effect now exists. The resource
case forced the field, but the distinction is not resource-specific: approved
authority edits can also fail to land. The ruling still closes the decision, so
the invariant holds: state stays single-valued and terminal states stay
terminal. The **board** surfaces approved gates whose delivery check still
fails, under their own heading, and counts approved gates with no check as
unmeasured.

Delivery is simply decay pointed the other way. Decay asks what worsens while a
gate waits; delivery asks whether a promise has landed. Both are on-demand
observations that never change state, so this adds a field and a board section,
not a concept.

The 2026-08-29 live-ledger sweep measured all 21 approved gates: 18 were bound,
2 had drifted, and only 2 carried delivery checks. A third check belonged to a
superseded gate and incorrectly inflated the scorecard's old all-state proxy.
The evidence and re-runnable queries are in
`docs/evidence/2026-08-29-delivery-evidence.md`.

A delivery observation is valid only after approval. It is attributed evidence
that the stored command reported success or failure at one moment; it is not a
postimage receipt, does not prove causality, and grants no authority. Binding
and delivery are therefore rendered as separate dimensions. A historical pass
must be run again to detect a later regression unless the command itself checks
an exact expected result. A check revision changes what is being measured, so
observations of its predecessor remain in history but do not count toward the
effective check's delivery status.

Today's gate #2 would read: `approved`, with
`delivery.check: test -f ~/.claude/athena.env`, and the board would show it as
promised-not-delivered — which is precisely the true state of it right now.
