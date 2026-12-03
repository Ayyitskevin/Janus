-- Janus 0008 — the migration history is append-only like everything it vouches for.
--
-- `schema_migrations` records which packaged migrations a ledger has applied and
-- each file's checksum. The migrator refuses an edited migration by comparing
-- those checksums, `doctor` compares the ledger's triggers with the applied
-- migrations, and export and the rollout scripts read the history as
-- provenance. Every other table those checks protect already refuses UPDATE,
-- DELETE and an insert over an existing key (0001, 0002, 0006, 0007); the
-- history itself did not, so one UPDATE could make a ledger claim a migration
-- it never ran or hide one it did (independent review, Info item). The
-- migrator only ever inserts a new version, inside the same transaction as
-- the migration it records.

-- The migrator records this migration's checksum and commits the transaction.
BEGIN IMMEDIATE;

CREATE TRIGGER schema_migrations_no_update BEFORE UPDATE ON schema_migrations
BEGIN SELECT RAISE(ABORT, 'janus: migration history is append-only'); END;

CREATE TRIGGER schema_migrations_no_delete BEFORE DELETE ON schema_migrations
BEGIN SELECT RAISE(ABORT, 'janus: migration history is append-only'); END;

CREATE TRIGGER schema_migrations_no_replace BEFORE INSERT ON schema_migrations
WHEN EXISTS (SELECT 1 FROM schema_migrations WHERE version = NEW.version)
BEGIN SELECT RAISE(ABORT, 'janus: migration history is append-only'); END;
