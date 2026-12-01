CREATE TABLE IF NOT EXISTS demo_milestones (
    id SERIAL PRIMARY KEY,
    thread_id UUID NOT NULL REFERENCES threads(thread_id) ON DELETE CASCADE,
    milestone_key TEXT NOT NULL,
    simulated_elapsed_label TEXT NOT NULL,
    outcome_hint TEXT,
    reminder_message_id UUID NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS agent_near_misses (
    id UUID PRIMARY KEY,
    thread_id UUID REFERENCES threads(thread_id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    actor_role TEXT NOT NULL,
    summary TEXT NOT NULL,
    hops INT NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
