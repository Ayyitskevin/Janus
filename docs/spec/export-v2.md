# Janus export v2

`janus export --format v2` emits the same evidence as [export v1](export-v1.md)
with one change: a ruling relayed by an agent seat is typed `relayed_ruling`,
never `human_ruling`. Everything else in v1 still applies: the safety
boundary, the canonicalizer, both digest levels, record order, binding
evidence, option rules, failure semantics and the transport line feed. v1 does
not change and remains the default.

## Why

A ruling recorded as `<os_user>+<seat>` (`--seat`, `JANUS_SEAT`) was written
by that seat. Janus cannot tell whether a human made the decision and the
agent relayed it, or the agent made it. `decide`, `show`, `stats` and
`shadow-report` already treat such a ruling as relayed and never as a human
label. Export v1 still types every approved or refused ruling `human_ruling`
and carries the seat only in `actor`, so a consumer that trusts `type` reads a
relayed ruling as a human one (independent review H2,
`docs/evals/2026-12-02-independent-review.md`). v1 is closed-shape, so an
unknown enum value is incompatible and v1 cannot gain a new type. The fix
therefore needs a new schema version.

## What differs from v1

| Member | v1 | v2 |
| --- | --- | --- |
| envelope `schema` | `janus.export.v1` | `janus.export.v2` |
| document `schema` | `janus.gates.v1` | `janus.gates.v2` |
| record `schema` | `janus.gate.v1` | `janus.gate.v2` |
| `semantics` | four entries | the same four plus `"relayed_rulings": "not_human_labels"` |
| `terminal_event.type` | `human_ruling`, `non_ruling_closure` | `human_ruling`, `relayed_ruling`, `non_ruling_closure` |

An `approved` or `refused` terminal event is `relayed_ruling` when its `actor`
contains a `+` (`core.relaying_seat(actor)` is not null): the ruling was
recorded under a seat. Any `+` counts, even when the text after it is not a
valid seat label, because Janus never writes such an actor itself. Otherwise
it is `human_ruling`, which still means only that no seat was declared. Attribution
names the OS account that wrote the row, not the person who decided.
`expired`, `withdrawn` and `superseded` remain `non_ruling_closure`, whoever
closed the gate.

A relayed ruling is still a ruling. It records the ruling-time digest of a
bound gate, may name an option, and must name one when an approved gate offers
options. The binding-evidence and option rules are the same as for a human
ruling. The `gate_states` vocabulary is unchanged, including `human_ruled` on
`approved` and `refused`. In v2 that trait marks the states that record a
ruling. Whether a particular ruling is a human label is its
`terminal_event.type`.

The normative closed shape is
[`export-v2.schema.json`](export-v2.schema.json), derived from the v1 schema
with only the changes above. Whether `actor` names a relaying seat is a
cross-field rule that the schema does not state. The reference
`verify_export()` codec enforces it, so a resealed export that retypes a
relayed ruling `human_ruling`, or a human ruling `relayed_ruling`, is refused
even with valid digests. A complete verified envelope with a human ruling, a
relayed ruling and a non-ruling closure is
`tests/fixtures/export-v2.golden.json`. Consumers must pass it and the
canonical-JSON vectors before claiming v2 compatibility.

## Verification

`janus verify-export` and `verify_export()` accept v1 and v2 and select the
rules by the envelope `schema`. v1 rules are unchanged. One document has one
version: a v2 envelope must carry a `janus.gates.v2` document whose records
are all `janus.gate.v2`, and the same holds for v1. Mixed versions, unknown
versions, and semantics or vocabulary that differ from their version's are
refused. A `--receipt-json` receipt pins the gate and the document digest, so
it vouches for exactly one version's bytes. For either version the verified
receipt's `decision` carries the terminal event's `actor` and `relayed`, true
when that actor names a seat (`core.relaying_seat`), and both are null for an
open gate (see [export v1](export-v1.md#verification-receipt)). For a v2
export it also adds `terminal_event_type`. The human-readable receipt prints
the actor and says when a ruling was relayed.

## Compatibility plan

- v1 remains the default and is never changed. A consumer that only knows v1
  refuses a v2 export as an unknown schema rather than misreading it.
- A consumer opts in by accepting `janus.export.v2` and treating
  `relayed_ruling` as not a human decision. A producer then passes
  `--format v2` for that consumer.
- Making v2 the default is a separate, human-reviewed change, made once the
  consumers Janus knows of accept v2. `--format v1` stays available after that.
