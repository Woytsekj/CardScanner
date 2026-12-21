-- Security audit log: append-only, hash-chained (see docs/AUDIT_LOGGING.md).
-- Timestamps and details are stored as text exactly as hashed, so the chain
-- can be re-verified byte for byte.
CREATE TABLE app.audit_log (
    id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    occurred_at     TEXT NOT NULL,
    event_type      TEXT NOT NULL,
    outcome         TEXT NOT NULL CHECK (outcome IN ('success', 'failure', 'denied')),
    actor_username  TEXT,
    target_username TEXT,
    client_ip       TEXT,
    user_agent      TEXT,
    details         TEXT NOT NULL DEFAULT '{}',
    key_id          TEXT NOT NULL,
    prev_hash       TEXT NOT NULL,
    row_hash        TEXT NOT NULL
);

CREATE INDEX idx_audit_log_time   ON app.audit_log (occurred_at);
CREATE INDEX idx_audit_log_event  ON app.audit_log (event_type, occurred_at);
CREATE INDEX idx_audit_log_actor  ON app.audit_log (lower(actor_username));
CREATE INDEX idx_audit_log_target ON app.audit_log (lower(target_username));

-- Rows can never be edited. They can only be removed by the retention job,
-- which sets app.audit_retention for its own transaction.
CREATE FUNCTION app.audit_log_guard() RETURNS trigger
LANGUAGE plpgsql AS $audit$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        RAISE EXCEPTION 'audit_log rows are append-only';
    END IF;
    IF TG_OP = 'TRUNCATE' THEN
        RAISE EXCEPTION 'audit_log cannot be truncated';
    END IF;
    IF coalesce(current_setting('app.audit_retention', true), '') <> 'on' THEN
        RAISE EXCEPTION 'audit_log rows can only be removed by the retention job';
    END IF;
    RETURN OLD;
END;
$audit$;

CREATE TRIGGER audit_log_row_guard
    BEFORE UPDATE OR DELETE ON app.audit_log
    FOR EACH ROW EXECUTE FUNCTION app.audit_log_guard();

CREATE TRIGGER audit_log_truncate_guard
    BEFORE TRUNCATE ON app.audit_log
    FOR EACH STATEMENT EXECUTE FUNCTION app.audit_log_guard();

COMMENT ON TABLE app.audit_log IS
    'Append-only security audit trail; row_hash chains to the previous row.';
