-- Janus 0009 — only an approval names an option.
--
-- ADR 0001 defines option selection for approvals only. 0001 checked a
-- ruling's option on the way in (it must be one the gate offers, and an
-- approval of a gate with options must name one) but let a refusal name one
-- too. `show` then printed `chose: split` under `RULED refused`, and the
-- verifier's receipt reported the refused option as `selected_option`, so a
-- consumer keyed on the selected option could build the alternative the
-- human had just refused (usability review U2). A withdrawal, expiry or
-- supersession that named an option was refused only by the exporter, so one
-- such row made every later complete-ledger export fail.
--
-- core.close_gate refuses both with a sentence before writing; this holds the
-- rule for every writer. Rows written earlier stay as they are, because a
-- migration may not rewrite the append-only ledger: a refused ruling that
-- names an option still exports and verifies, and neither `show` nor the
-- verifier's receipt presents its option as a choice.

-- The migrator records this migration's checksum and commits the transaction.
BEGIN IMMEDIATE;

CREATE TRIGGER ruling_option_only_on_approval BEFORE INSERT ON rulings
WHEN NEW.option_id IS NOT NULL AND NEW.state <> 'approved'
BEGIN SELECT RAISE(ABORT, 'janus: only an approval names an option; a refusal or a closure chooses none'); END;
