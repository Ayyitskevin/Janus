-- Janus 0011 — decision feedback is written with its human ruling, never after.
--
-- THREAT_MODEL promises that feedback "is written atomically with the human
-- ruling and binds the latest earlier context digest; existing rulings cannot
-- be backfilled". 0004 only required the cited context to belong to the gate
-- and the ruling to exist, so a raw insert made after the ruling, citing an
-- older context, was accepted and `doctor` passed; and feedback was recorded
-- for a ruling relayed by a seat, which never counts as a human label
-- (independent re-review L1).
--
-- close_gate writes the ruling, then its closing audit event, then the
-- feedback, on one connection in one transaction. A trigger sees, through
-- last_insert_rowid(), the row the same connection inserted just before, so
-- feedback must follow the gate's closing event directly on the connection
-- that wrote it, with no audit event after that one. A later writer on
-- another connection is refused. Rows written earlier are not rewritten.

-- The migrator records this migration's checksum and commits the transaction.
BEGIN IMMEDIATE;

CREATE TRIGGER decision_feedback_with_its_ruling BEFORE INSERT ON audit_events
WHEN NEW.verb = 'decision_feedback'
 AND (last_insert_rowid() IS NOT (SELECT id FROM audit_events
                                  WHERE gate_id = NEW.gate_id
                                    AND verb IN ('approved', 'refused'))
      OR (SELECT MAX(id) FROM audit_events) IS NOT last_insert_rowid())
BEGIN SELECT RAISE(ABORT, 'janus: decision feedback is written with its ruling, never afterwards'); END;

CREATE TRIGGER decision_feedback_cites_latest_context BEFORE INSERT ON audit_events
WHEN NEW.verb = 'decision_feedback'
 AND json_valid(NEW.detail) = 1
 AND json_extract(NEW.detail, '$.context_event_id') IS NOT
     (SELECT MAX(id) FROM audit_events
      WHERE gate_id = NEW.gate_id AND verb = 'decision_context')
BEGIN SELECT RAISE(ABORT, 'janus: decision feedback cites the latest context snapshot before the ruling'); END;

CREATE TRIGGER decision_feedback_human_only BEFORE INSERT ON audit_events
WHEN NEW.verb = 'decision_feedback' AND instr(NEW.actor, '+') > 0
BEGIN SELECT RAISE(ABORT, 'janus: decision feedback labels a human ruling; a ruling relayed by a seat is not one'); END;
