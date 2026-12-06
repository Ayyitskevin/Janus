-- Janus 0010 — no REPLACE can delete a ledger row, through any key.
--
-- SQLite's REPLACE conflict resolution deletes the row an insert conflicts
-- with, and fires DELETE triggers only when the writer enables
-- recursive_triggers. 0007 refused an insert that conflicts on a table's
-- declared key. Two other keys were left (independent re-review R1, and the
-- adversarial review of its fix):
--
-- * The hidden rowid. gates, gate_options, rulings and schema_migrations are
--   rowid tables whose declared key is not the rowid, so an `INSERT OR
--   REPLACE` naming an existing rowid and a new key deleted the row under it.
--   Two statements turned an approved ruling into a refusal, and `doctor`
--   and `verify-export` passed.
-- * An index the writer adds. `CREATE UNIQUE INDEX` on any columns gives a
--   REPLACE a conflict no trigger checks; drop the index afterwards and no
--   trace is left.
--
-- A BEFORE INSERT trigger sees NEW.rowid as the rowid the insert names, or -1
-- when it names none. *_no_rowid_replace refuses an insert naming a rowid of
-- 1 or more that is taken. *_rowid_positive refuses a row stored below rowid
-- 1, which SQLite never assigns itself, so an insert naming a lower rowid
-- fails whatever it would replace, and no row can sit at the -1 an ordinary
-- insert presents. *_no_foreign_index refuses every insert while the table
-- carries an index no migration created; the expected index text is the
-- exact text 0001 and 0002 stored, and a migration that adds an index must
-- also replace these triggers.
--
-- audit_closing_beside_its_row: a closing audit event (verb = a terminal
-- state) is written once, after the terminal row it records, with the same
-- state, actor and the first 120 characters of the reason, as close_gate has
-- always written it. `doctor` and the exporter compare the two, so an
-- appended stray closing event would otherwise have made every later export
-- of the ledger fail.
--
-- audit_events, observations and check_revisions key on their rowid
-- (INTEGER PRIMARY KEY), so 0007 already refuses a REPLACE through any of
-- its names. raise_requests has no rowid. Rows written earlier are not
-- rewritten.

-- The migrator records this migration's checksum and commits the transaction.
BEGIN IMMEDIATE;

CREATE TRIGGER gates_no_rowid_replace BEFORE INSERT ON gates
WHEN NEW.rowid >= 1 AND EXISTS (SELECT 1 FROM gates WHERE rowid = NEW.rowid)
BEGIN SELECT RAISE(ABORT, 'janus: a gate is append-only'); END;

CREATE TRIGGER options_no_rowid_replace BEFORE INSERT ON gate_options
WHEN NEW.rowid >= 1 AND EXISTS (SELECT 1 FROM gate_options WHERE rowid = NEW.rowid)
BEGIN SELECT RAISE(ABORT, 'janus: gate options are append-only'); END;

CREATE TRIGGER rulings_no_rowid_replace BEFORE INSERT ON rulings
WHEN NEW.rowid >= 1 AND EXISTS (SELECT 1 FROM rulings WHERE rowid = NEW.rowid)
BEGIN SELECT RAISE(ABORT, 'janus: a ruling is terminal and append-only'); END;

CREATE TRIGGER schema_migrations_no_rowid_replace BEFORE INSERT ON schema_migrations
WHEN NEW.rowid >= 1 AND EXISTS (SELECT 1 FROM schema_migrations WHERE rowid = NEW.rowid)
BEGIN SELECT RAISE(ABORT, 'janus: migration history is append-only'); END;

CREATE TRIGGER gates_rowid_positive AFTER INSERT ON gates
WHEN NEW.rowid < 1
BEGIN SELECT RAISE(ABORT, 'janus: a row is never stored below rowid 1'); END;

CREATE TRIGGER options_rowid_positive AFTER INSERT ON gate_options
WHEN NEW.rowid < 1
BEGIN SELECT RAISE(ABORT, 'janus: a row is never stored below rowid 1'); END;

CREATE TRIGGER rulings_rowid_positive AFTER INSERT ON rulings
WHEN NEW.rowid < 1
BEGIN SELECT RAISE(ABORT, 'janus: a row is never stored below rowid 1'); END;

CREATE TRIGGER schema_migrations_rowid_positive AFTER INSERT ON schema_migrations
WHEN NEW.rowid < 1
BEGIN SELECT RAISE(ABORT, 'janus: a row is never stored below rowid 1'); END;

CREATE TRIGGER audit_rowid_positive AFTER INSERT ON audit_events
WHEN NEW.rowid < 1
BEGIN SELECT RAISE(ABORT, 'janus: a row is never stored below rowid 1'); END;

CREATE TRIGGER observations_rowid_positive AFTER INSERT ON observations
WHEN NEW.rowid < 1
BEGIN SELECT RAISE(ABORT, 'janus: a row is never stored below rowid 1'); END;

CREATE TRIGGER check_revisions_rowid_positive AFTER INSERT ON check_revisions
WHEN NEW.rowid < 1
BEGIN SELECT RAISE(ABORT, 'janus: a row is never stored below rowid 1'); END;

CREATE TRIGGER gates_no_foreign_index BEFORE INSERT ON gates
WHEN EXISTS (SELECT 1 FROM sqlite_master WHERE type = 'index'
             AND tbl_name = 'gates' COLLATE NOCASE AND sql IS NOT NULL
             AND sql IS NOT 'CREATE INDEX idx_gates_raised_at ON gates(raised_at)')
BEGIN SELECT RAISE(ABORT, 'janus: gates carries an index no migration created; janus doctor names it'); END;

CREATE TRIGGER options_no_foreign_index BEFORE INSERT ON gate_options
WHEN EXISTS (SELECT 1 FROM sqlite_master WHERE type = 'index'
             AND tbl_name = 'gate_options' COLLATE NOCASE AND sql IS NOT NULL)
BEGIN SELECT RAISE(ABORT, 'janus: gate_options carries an index no migration created; janus doctor names it'); END;

CREATE TRIGGER rulings_no_foreign_index BEFORE INSERT ON rulings
WHEN EXISTS (SELECT 1 FROM sqlite_master WHERE type = 'index'
             AND tbl_name = 'rulings' COLLATE NOCASE AND sql IS NOT NULL
             AND sql IS NOT 'CREATE INDEX idx_rulings_state ON rulings(state)')
BEGIN SELECT RAISE(ABORT, 'janus: rulings carries an index no migration created; janus doctor names it'); END;

CREATE TRIGGER audit_no_foreign_index BEFORE INSERT ON audit_events
WHEN EXISTS (SELECT 1 FROM sqlite_master WHERE type = 'index'
             AND tbl_name = 'audit_events' COLLATE NOCASE AND sql IS NOT NULL)
BEGIN SELECT RAISE(ABORT, 'janus: audit_events carries an index no migration created; janus doctor names it'); END;

CREATE TRIGGER observations_no_foreign_index BEFORE INSERT ON observations
WHEN EXISTS (SELECT 1 FROM sqlite_master WHERE type = 'index'
             AND tbl_name = 'observations' COLLATE NOCASE AND sql IS NOT NULL
             AND sql IS NOT 'CREATE INDEX idx_observations_gate ON observations(gate_id, at)')
BEGIN SELECT RAISE(ABORT, 'janus: observations carries an index no migration created; janus doctor names it'); END;

CREATE TRIGGER check_revisions_no_foreign_index BEFORE INSERT ON check_revisions
WHEN EXISTS (SELECT 1 FROM sqlite_master WHERE type = 'index'
             AND tbl_name = 'check_revisions' COLLATE NOCASE AND sql IS NOT NULL
             AND sql IS NOT 'CREATE INDEX idx_check_revisions_gate ON check_revisions(gate_id, kind, id)')
BEGIN SELECT RAISE(ABORT, 'janus: check_revisions carries an index no migration created; janus doctor names it'); END;

CREATE TRIGGER raise_requests_no_foreign_index BEFORE INSERT ON raise_requests
WHEN EXISTS (SELECT 1 FROM sqlite_master WHERE type = 'index'
             AND tbl_name = 'raise_requests' COLLATE NOCASE AND sql IS NOT NULL)
BEGIN SELECT RAISE(ABORT, 'janus: raise_requests carries an index no migration created; janus doctor names it'); END;

CREATE TRIGGER schema_migrations_no_foreign_index BEFORE INSERT ON schema_migrations
WHEN EXISTS (SELECT 1 FROM sqlite_master WHERE type = 'index'
             AND tbl_name = 'schema_migrations' COLLATE NOCASE AND sql IS NOT NULL)
BEGIN SELECT RAISE(ABORT, 'janus: schema_migrations carries an index no migration created; janus doctor names it'); END;

CREATE TRIGGER audit_closing_beside_its_row BEFORE INSERT ON audit_events
WHEN NEW.verb IN ('approved', 'refused', 'expired', 'withdrawn', 'superseded')
 AND (NOT EXISTS (SELECT 1 FROM rulings
                  WHERE gate_id = NEW.gate_id AND state = NEW.verb
                    AND ruled_by = NEW.actor AND substr(reason, 1, 120) IS NEW.detail)
      OR EXISTS (SELECT 1 FROM audit_events
                 WHERE gate_id = NEW.gate_id
                   AND verb IN ('approved', 'refused', 'expired', 'withdrawn', 'superseded')))
BEGIN SELECT RAISE(ABORT, 'janus: a closing audit event is written once, beside the terminal row it records'); END;
