-- Janus 0007 — an insert can never stand in for an update or a delete.
--
-- 0001 and 0002 refuse UPDATE and DELETE on every append-only table. SQLite's
-- REPLACE conflict resolution (INSERT OR REPLACE, REPLACE INTO, an upsert on a
-- key) deletes the conflicting row WITHOUT firing DELETE triggers unless
-- recursive triggers are enabled, so one keyword rewrote a ruling, a gate's
-- question, an audit event, an observation or a check revision in place, and
-- `doctor` still passed. 0006 already closed this for raise_requests; this
-- closes it for every other append-only table, and fixes a raised gate's
-- options: the options a human rules on cannot grow once the gate's `raise`
-- audit event exists (core.raise_gate writes the gate, then its options, then
-- that event, in one transaction).
--
-- core._connect_existing_path also enables recursive_triggers, so a REPLACE
-- that deletes a conflicting row fires the DELETE refusals too. These triggers
-- hold for a writer that does not set that pragma.

-- The migrator records this migration's checksum and commits the transaction.
BEGIN IMMEDIATE;

CREATE TRIGGER gates_no_replace BEFORE INSERT ON gates
WHEN EXISTS (SELECT 1 FROM gates WHERE id = NEW.id)
BEGIN SELECT RAISE(ABORT, 'janus: a gate is append-only'); END;

CREATE TRIGGER rulings_no_replace BEFORE INSERT ON rulings
WHEN EXISTS (SELECT 1 FROM rulings WHERE gate_id = NEW.gate_id)
BEGIN SELECT RAISE(ABORT, 'janus: a ruling is terminal and append-only'); END;

CREATE TRIGGER options_no_replace BEFORE INSERT ON gate_options
WHEN EXISTS (SELECT 1 FROM gate_options
             WHERE gate_id = NEW.gate_id AND option_id = NEW.option_id)
BEGIN SELECT RAISE(ABORT, 'janus: gate options are append-only'); END;

CREATE TRIGGER options_fixed_once_raised BEFORE INSERT ON gate_options
WHEN EXISTS (SELECT 1 FROM audit_events
             WHERE gate_id = NEW.gate_id AND verb = 'raise')
BEGIN SELECT RAISE(ABORT, 'janus: a raised gate''s options are fixed'); END;

CREATE TRIGGER audit_no_replace BEFORE INSERT ON audit_events
WHEN EXISTS (SELECT 1 FROM audit_events WHERE id = NEW.id)
BEGIN SELECT RAISE(ABORT, 'janus: the audit log is append-only'); END;

CREATE TRIGGER observations_no_replace BEFORE INSERT ON observations
WHEN EXISTS (SELECT 1 FROM observations WHERE id = NEW.id)
BEGIN SELECT RAISE(ABORT, 'janus: observations are append-only'); END;

CREATE TRIGGER check_revisions_no_replace BEFORE INSERT ON check_revisions
WHEN EXISTS (SELECT 1 FROM check_revisions WHERE id = NEW.id)
BEGIN SELECT RAISE(ABORT, 'janus: check revisions are append-only'); END;
