CREATE TABLE IF NOT EXISTS relay_meta (
 key text PRIMARY KEY, value_json jsonb NOT NULL, updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS role_definitions (
 role text PRIMARY KEY, definition_json jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS role_definitions_v1_2 (
 role text PRIMARY KEY, definition_json jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS agent_directory (
 agent_id text PRIMARY KEY, participant_id text NOT NULL, role text NOT NULL REFERENCES role_definitions,
 actor_type text NOT NULL, agent_card_json jsonb NOT NULL, jwk_json jsonb NOT NULL,
 kid text NOT NULL UNIQUE, revoked_at timestamptz, created_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE agent_directory DROP CONSTRAINT IF EXISTS agent_directory_role_fkey;
CREATE TABLE IF NOT EXISTS agent_board_assignments (
 participant_id text NOT NULL,
 kid text NOT NULL,
 role text NOT NULL,
 board_ref_hash text NOT NULL,
 active boolean NOT NULL DEFAULT true,
 assigned_at timestamptz NOT NULL DEFAULT now(),
 revoked_at timestamptz,
 PRIMARY KEY (participant_id, kid, board_ref_hash)
);
CREATE INDEX IF NOT EXISTS idx_board_assignments_lookup
 ON agent_board_assignments(participant_id, role, board_ref_hash) WHERE active AND revoked_at IS NULL;
CREATE TABLE IF NOT EXISTS threads (
 thread_id uuid PRIMARY KEY, accession text NOT NULL, scenario_id text NOT NULL, patient_ref text NOT NULL,
 category int NOT NULL CHECK (category BETWEEN 1 AND 3), state text NOT NULL,
 discloses_result boolean NOT NULL DEFAULT false, participants_json jsonb NOT NULL, role_registry_hash text NOT NULL,
 clock_offset_seconds bigint NOT NULL DEFAULT 0, cat1_gate_open boolean NOT NULL DEFAULT false,
 cat1_ack_id text, cat2_ack_id text, escalation_level int NOT NULL DEFAULT 0,
 created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE threads ADD COLUMN IF NOT EXISTS circuit_breaker_open boolean NOT NULL DEFAULT false;
ALTER TABLE threads
 ADD COLUMN IF NOT EXISTS contract_version text NOT NULL DEFAULT '1.1.0',
 ADD COLUMN IF NOT EXISTS thread_kind text NOT NULL DEFAULT 'actionable_finding',
 ADD COLUMN IF NOT EXISTS accession_hash text,
 ADD COLUMN IF NOT EXISTS subject_json jsonb,
 ADD COLUMN IF NOT EXISTS deadline_policy_json jsonb,
 ADD COLUMN IF NOT EXISTS manifest_revision int NOT NULL DEFAULT 0,
 ALTER COLUMN accession DROP NOT NULL,
 ALTER COLUMN patient_ref DROP NOT NULL,
 ALTER COLUMN category DROP NOT NULL;
ALTER TABLE threads ADD COLUMN IF NOT EXISTS withdrawn_at timestamptz;
DO $$
BEGIN
 IF NOT EXISTS (
  SELECT 1 FROM pg_constraint WHERE conrelid = 'threads'::regclass AND conname = 'threads_profile_check'
 ) THEN
  ALTER TABLE threads ADD CONSTRAINT threads_profile_check CHECK (
   (thread_kind = 'actionable_finding' AND contract_version = '1.1.0'
    AND accession IS NOT NULL AND patient_ref IS NOT NULL AND category IS NOT NULL
    AND category BETWEEN 1 AND 3)
   OR (thread_kind = 'tb_case_appearance' AND contract_version = '1.2.0'
    AND accession IS NULL AND patient_ref IS NULL AND category IS NULL AND subject_json IS NOT NULL)
  );
 END IF;
END;
$$;
CREATE OR REPLACE FUNCTION forbid_thread_profile_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF NEW.thread_kind IS DISTINCT FROM OLD.thread_kind
    OR NEW.contract_version IS DISTINCT FROM OLD.contract_version THEN
  RAISE EXCEPTION 'thread contract version and kind are immutable' USING ERRCODE = '23514';
 END IF;
 RETURN NEW;
END;
$$;
CREATE OR REPLACE TRIGGER trg_thread_profile_immutable BEFORE UPDATE ON threads
 FOR EACH ROW EXECUTE FUNCTION forbid_thread_profile_mutation();
CREATE TABLE IF NOT EXISTS thread_messages (
 relay_seq bigserial, thread_id uuid NOT NULL REFERENCES threads, thread_relay_seq int NOT NULL,
 message_id uuid PRIMARY KEY, type text NOT NULL, sender_participant_id text NOT NULL,
 sender_actor_type text NOT NULL, sender_role text NOT NULL, visibility_scope text NOT NULL, visibility_roles jsonb,
 audience text NOT NULL, sequence int NOT NULL, nonce text NOT NULL, idempotency_key text NOT NULL,
 in_reply_to uuid, unsigned_jcs_sha256 text NOT NULL, message_sha256 text NOT NULL,
 envelope_json jsonb NOT NULL, audit_hash text NOT NULL UNIQUE, created_at timestamptz NOT NULL DEFAULT now(),
 receipt_json jsonb, action_hash text,
 UNIQUE(thread_id, thread_relay_seq), UNIQUE(thread_id, sender_participant_id, idempotency_key), UNIQUE(thread_id, nonce)
);
UPDATE threads t
SET withdrawn_at = latest.created_at
FROM (
 SELECT DISTINCT ON (thread_id) thread_id, created_at, envelope_json->'body'->>'action' AS action
 FROM thread_messages
 WHERE type = 'manifest_update'
 ORDER BY thread_id, thread_relay_seq DESC
) latest
WHERE t.thread_id = latest.thread_id
  AND t.thread_kind = 'tb_case_appearance'
  AND t.withdrawn_at IS NULL
  AND latest.action = 'withdraw';
CREATE TABLE IF NOT EXISTS message_sequences (
 thread_id uuid NOT NULL REFERENCES threads, participant_id text NOT NULL, audience text NOT NULL,
 last_sequence int NOT NULL, PRIMARY KEY(thread_id, participant_id, audience)
);
CREATE TABLE IF NOT EXISTS message_nonces (
 thread_id uuid NOT NULL REFERENCES threads, nonce text NOT NULL, PRIMARY KEY(thread_id, nonce)
);
CREATE TABLE IF NOT EXISTS open_gates (
 gate_id text PRIMARY KEY, thread_id uuid NOT NULL REFERENCES threads, gate_type text NOT NULL,
 target_id text NOT NULL, subject_hash text, category int NOT NULL, status text NOT NULL,
 ack_message_id uuid, ack_actor_display text, ack_actor_credential text, ack_actor_role text,
 ack_participant_id text, ack_at timestamptz, created_at timestamptz NOT NULL DEFAULT now(),
 updated_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE open_gates
 ALTER COLUMN category DROP NOT NULL,
 ADD COLUMN IF NOT EXISTS manifest_revision int;
CREATE INDEX IF NOT EXISTS gate_subject ON open_gates(thread_id, gate_type, target_id, status);
CREATE TABLE IF NOT EXISTS escalation_timers (
 timer_id text PRIMARY KEY, thread_id uuid NOT NULL REFERENCES threads, gate_id text REFERENCES open_gates,
 category int NOT NULL, timer_kind text NOT NULL, level int NOT NULL DEFAULT 0, due_at timestamptz NOT NULL,
 status text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(), fired_at timestamptz
);
ALTER TABLE escalation_timers ALTER COLUMN category DROP NOT NULL;
CREATE INDEX IF NOT EXISTS active_timer_due ON escalation_timers(thread_id, due_at) WHERE status='ACTIVE';
CREATE TABLE IF NOT EXISTS enrollments (
 enrollment_id uuid PRIMARY KEY, thread_id uuid NOT NULL REFERENCES threads, party_id text NOT NULL,
 token_hash text NOT NULL UNIQUE, dob_hash text NOT NULL, failed_attempts int NOT NULL DEFAULT 0,
 locked boolean NOT NULL DEFAULT false, status text NOT NULL DEFAULT 'active', created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS consents (
 party_id text PRIMARY KEY, thread_id uuid REFERENCES threads, status text NOT NULL, scope_json jsonb NOT NULL,
 revoked_at timestamptz, updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS relay_audit (
 seq bigserial PRIMARY KEY, prev_hash text NOT NULL, hash text NOT NULL, event_type text NOT NULL,
 thread_id uuid NOT NULL REFERENCES threads, created_at timestamptz NOT NULL, details jsonb NOT NULL,
 event_json jsonb NOT NULL
);
CREATE OR REPLACE FUNCTION forbid_relay_audit_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'relay_audit is append-only'; END;
$$;
CREATE OR REPLACE TRIGGER trg_relay_audit_immutable BEFORE UPDATE OR DELETE ON relay_audit
 FOR EACH ROW EXECUTE FUNCTION forbid_relay_audit_mutation();
CREATE OR REPLACE TRIGGER trg_relay_audit_no_truncate BEFORE TRUNCATE ON relay_audit
 FOR EACH STATEMENT EXECUTE FUNCTION forbid_relay_audit_mutation();
CREATE TABLE IF NOT EXISTS agent_traces (
 trace_id text PRIMARY KEY, thread_id uuid NOT NULL, message_id uuid, in_reply_to uuid,
 role text NOT NULL, kid text, runtime text NOT NULL, model text, tool_name text NOT NULL,
 tool_result_sha256 text NOT NULL, duration_ms int NOT NULL, cited_refs jsonb NOT NULL DEFAULT '[]'::jsonb,
 status text NOT NULL, created_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE agent_traces ADD COLUMN IF NOT EXISTS manifest_revision int;
CREATE INDEX IF NOT EXISTS traces_by_message ON agent_traces(thread_id,message_id,created_at,trace_id);
CREATE OR REPLACE FUNCTION forbid_agent_traces_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'agent_traces is append-only'; END;
$$;
CREATE OR REPLACE FUNCTION guard_agent_traces_update() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF NEW.trace_id IS NOT DISTINCT FROM OLD.trace_id
  AND NEW.thread_id IS NOT DISTINCT FROM OLD.thread_id
  AND NEW.in_reply_to IS NOT DISTINCT FROM OLD.in_reply_to
  AND NEW.role IS NOT DISTINCT FROM OLD.role
  AND NEW.runtime IS NOT DISTINCT FROM OLD.runtime
  AND NEW.model IS NOT DISTINCT FROM OLD.model
  AND NEW.tool_name IS NOT DISTINCT FROM OLD.tool_name
  AND NEW.tool_result_sha256 IS NOT DISTINCT FROM OLD.tool_result_sha256
  AND NEW.duration_ms IS NOT DISTINCT FROM OLD.duration_ms
  AND NEW.cited_refs IS NOT DISTINCT FROM OLD.cited_refs
  AND NEW.status IS NOT DISTINCT FROM OLD.status
  AND NEW.created_at IS NOT DISTINCT FROM OLD.created_at
  AND NEW.manifest_revision IS NOT DISTINCT FROM OLD.manifest_revision
  AND (
   (OLD.message_id IS NULL AND NEW.message_id IS NOT NULL AND (OLD.kid IS NULL OR NEW.kid IS NOT DISTINCT FROM OLD.kid))
   OR (NEW.message_id IS NOT DISTINCT FROM OLD.message_id AND NEW.kid IS NOT DISTINCT FROM OLD.kid)
  )
 THEN
  RETURN NEW;
 END IF;
 RAISE EXCEPTION 'agent_traces is append-only';
END;
$$;
CREATE OR REPLACE TRIGGER trg_agent_traces_no_delete BEFORE DELETE ON agent_traces
 FOR EACH ROW EXECUTE FUNCTION forbid_agent_traces_mutation();
CREATE OR REPLACE TRIGGER trg_agent_traces_no_truncate BEFORE TRUNCATE ON agent_traces
 FOR EACH STATEMENT EXECUTE FUNCTION forbid_agent_traces_mutation();
CREATE OR REPLACE TRIGGER trg_agent_traces_immutable BEFORE UPDATE ON agent_traces
 FOR EACH ROW EXECUTE FUNCTION guard_agent_traces_update();
CREATE OR REPLACE FUNCTION seal_agent_traces_after_accept() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF NEW.message_id IS NOT NULL THEN
  IF current_setting('transaction_isolation') <> 'read committed' THEN
   RAISE EXCEPTION 'agent_traces seal requires read committed isolation';
  END IF;
  -- Share admission's lock and check for acceptance in a separate statement after any wait.
  PERFORM pg_advisory_xact_lock(hashtextextended(NEW.message_id::text, 0));
  IF EXISTS (SELECT 1 FROM thread_messages WHERE message_id = NEW.message_id)
     AND (TG_OP = 'INSERT' OR NEW.message_id IS DISTINCT FROM OLD.message_id) THEN
   RAISE EXCEPTION 'agent_traces sealed for accepted message';
  END IF;
 END IF;
 RETURN NEW;
END;
$$;
CREATE OR REPLACE TRIGGER trg_agent_traces_seal_accepted BEFORE INSERT OR UPDATE ON agent_traces
 FOR EACH ROW EXECUTE FUNCTION seal_agent_traces_after_accept();

