CREATE TABLE IF NOT EXISTS relay_meta (
 key text PRIMARY KEY, value_json jsonb NOT NULL, updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS role_definitions (
 role text PRIMARY KEY, definition_json jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS agent_directory (
 agent_id text PRIMARY KEY, participant_id text NOT NULL, role text NOT NULL REFERENCES role_definitions,
 actor_type text NOT NULL, agent_card_json jsonb NOT NULL, jwk_json jsonb NOT NULL,
 kid text NOT NULL UNIQUE, revoked_at timestamptz, created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS threads (
 thread_id uuid PRIMARY KEY, accession text NOT NULL, scenario_id text NOT NULL, patient_ref text NOT NULL,
 category int NOT NULL CHECK (category BETWEEN 1 AND 3), state text NOT NULL,
 discloses_result boolean NOT NULL DEFAULT false, participants_json jsonb NOT NULL, role_registry_hash text NOT NULL,
 clock_offset_seconds bigint NOT NULL DEFAULT 0, cat1_gate_open boolean NOT NULL DEFAULT false,
 cat1_ack_id text, cat2_ack_id text, escalation_level int NOT NULL DEFAULT 0,
 created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE threads ADD COLUMN IF NOT EXISTS circuit_breaker_open boolean NOT NULL DEFAULT false;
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
CREATE INDEX IF NOT EXISTS gate_subject ON open_gates(thread_id, gate_type, target_id, status);
CREATE TABLE IF NOT EXISTS escalation_timers (
 timer_id text PRIMARY KEY, thread_id uuid NOT NULL REFERENCES threads, gate_id text REFERENCES open_gates,
 category int NOT NULL, timer_kind text NOT NULL, level int NOT NULL DEFAULT 0, due_at timestamptz NOT NULL,
 status text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(), fired_at timestamptz
);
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
CREATE INDEX IF NOT EXISTS traces_by_message ON agent_traces(thread_id,message_id,created_at,trace_id);

