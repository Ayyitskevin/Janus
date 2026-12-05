-- Janus 0010 — a REPLACE cannot reach a row through its hidden rowid.
--
-- 0007 refuses an insert that conflicts on a table's declared key. gates,
-- gate_options, rulings and schema_migrations are rowid tables whose declared
-- key is not the rowid, so an `INSERT OR REPLACE` naming an existing rowid
-- and a new key deleted the row under that rowid without firing any guard on
-- a connection without recursive_triggers. Two such statements turned an
-- approved ruling into a refusal, and `doctor` and `verify-export` passed
-- (independent re-review R1, docs/evals/2026-12-03-independent-re-review.md).
--
-- A BEFORE INSERT trigger sees NEW.rowid as the rowid the insert names, or -1
-- when it names none. The *_no_rowid_replace triggers refuse an insert whose
-- rowid is already taken. The *_rowid_positive triggers refuse a row stored
-- under a rowid below 1, which SQLite never assigns itself, so no row can sit
-- at the -1 an ordinary insert presents. Without them one planted row at -1
-- would make every later insert into its table read as a REPLACE, here and in
-- 0007's id checks, and the append-only guards would keep that row forever.
--
-- audit_events, observations and check_revisions key on their rowid
-- (INTEGER PRIMARY KEY), so 0007 already refuses a REPLACE through any of its
-- names; they gain only the positive-rowid guard. raise_requests has no rowid.
-- Rows written earlier are not rewritten.

-- The migrator records this migration's checksum and commits the transaction.
BEGIN IMMEDIATE;

CREATE TRIGGER gates_no_rowid_replace BEFORE INSERT ON gates
WHEN EXISTS (SELECT 1 FROM gates WHERE rowid = NEW.rowid)
BEGIN SELECT RAISE(ABORT, 'janus: a gate is append-only'); END;

CREATE TRIGGER options_no_rowid_replace BEFORE INSERT ON gate_options
WHEN EXISTS (SELECT 1 FROM gate_options WHERE rowid = NEW.rowid)
BEGIN SELECT RAISE(ABORT, 'janus: gate options are append-only'); END;

CREATE TRIGGER rulings_no_rowid_replace BEFORE INSERT ON rulings
WHEN EXISTS (SELECT 1 FROM rulings WHERE rowid = NEW.rowid)
BEGIN SELECT RAISE(ABORT, 'janus: a ruling is terminal and append-only'); END;

CREATE TRIGGER schema_migrations_no_rowid_replace BEFORE INSERT ON schema_migrations
WHEN EXISTS (SELECT 1 FROM schema_migrations WHERE rowid = NEW.rowid)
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
