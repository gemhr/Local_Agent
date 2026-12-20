"""个人空间长期任务、受限委托、业务收件箱与轮次历史。"""
from alembic import op
import sqlalchemy as sa

revision = "0064_workspace_missions"
down_revision = "0063_workflow_checkpoints"


def upgrade():
    op.drop_constraint("ck_object_ownership_type", "object_ownership", type_="check")
    op.create_check_constraint("ck_object_ownership_type", "object_ownership",
        "object_type IN ('RUN', 'CONVERSATION', 'MISSION', 'REVIEW', 'TEST_PLAN', 'ARTIFACT', 'GENERATED_CASE_ARTIFACT', 'EXTERNAL_EXECUTION_JOB', 'APPROVAL', 'TICKET_CONTINUATION', 'EVALUATION_JOB', 'WORKFLOW_RUN', 'WORKSPACE_MISSION')")
    op.execute("""CREATE TABLE workspace_missions (
    mission_id UUID NOT NULL,
    space_id UUID NOT NULL,
    owner_user_id UUID NOT NULL,
    creator_user_id UUID NOT NULL,
    request_id UUID NOT NULL,
    lease_token UUID,
    tenant_id TEXT NOT NULL,
    request_fingerprint TEXT NOT NULL,
    definition_digest TEXT NOT NULL,
    mission_kind TEXT NOT NULL,
    subject_type TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    status TEXT NOT NULL,
    reason_code TEXT,
    lease_owner TEXT,
    revision BIGINT NOT NULL,
    definition_version BIGINT NOT NULL,
    current_cycle_no BIGINT NOT NULL,
    control_epoch BIGINT NOT NULL,
    fence BIGINT NOT NULL,
    definition_json JSONB NOT NULL,
    wait_spec JSONB NOT NULL,
    limits JSONB NOT NULL,
    reserved JSONB NOT NULL,
    spent JSONB NOT NULL,
    facts JSONB NOT NULL,
    deadline_at TIMESTAMP WITH TIME ZONE NOT NULL,
    next_check_at TIMESTAMP WITH TIME ZONE NOT NULL,
    lease_until TIMESTAMP WITH TIME ZONE,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    completed_at TIMESTAMP WITH TIME ZONE,
    PRIMARY KEY (mission_id),
    UNIQUE (tenant_id, creator_user_id, request_id),
    CHECK (creator_user_id = owner_user_id AND revision >= 0 AND fence >= 0),
    CHECK (status IN ('READY','WAITING','RUNNING','PAUSED','BLOCKED','COMPLETED','CANCELLED','EXPIRED','FAILED')),
    CONSTRAINT ck_mission_limit_children CHECK (coalesce((reserved->>'children')::bigint >= 0 AND (spent->>'children')::bigint >= 0 AND (reserved->>'children')::bigint + (spent->>'children')::bigint <= (limits->>'children')::bigint, false)),
    CONSTRAINT ck_mission_limit_models CHECK (coalesce((reserved->>'models')::bigint >= 0 AND (spent->>'models')::bigint >= 0 AND (reserved->>'models')::bigint + (spent->>'models')::bigint <= (limits->>'models')::bigint, false)),
    CONSTRAINT ck_mission_limit_tools CHECK (coalesce((reserved->>'tools')::bigint >= 0 AND (spent->>'tools')::bigint >= 0 AND (reserved->>'tools')::bigint + (spent->>'tools')::bigint <= (limits->>'tools')::bigint, false)),
    CONSTRAINT ck_mission_limit_input_tokens CHECK (coalesce((reserved->>'input_tokens')::bigint >= 0 AND (spent->>'input_tokens')::bigint >= 0 AND (reserved->>'input_tokens')::bigint + (spent->>'input_tokens')::bigint <= (limits->>'input_tokens')::bigint, false)),
    CONSTRAINT ck_mission_limit_output_tokens CHECK (coalesce((reserved->>'output_tokens')::bigint >= 0 AND (spent->>'output_tokens')::bigint >= 0 AND (reserved->>'output_tokens')::bigint + (spent->>'output_tokens')::bigint <= (limits->>'output_tokens')::bigint, false)),
    CONSTRAINT ck_mission_limit_total_tokens CHECK (coalesce((reserved->>'total_tokens')::bigint >= 0 AND (spent->>'total_tokens')::bigint >= 0 AND (reserved->>'total_tokens')::bigint + (spent->>'total_tokens')::bigint <= (limits->>'total_tokens')::bigint, false)),
    CONSTRAINT ck_mission_limit_active_seconds CHECK (coalesce((reserved->>'active_seconds')::bigint >= 0 AND (spent->>'active_seconds')::bigint >= 0 AND (reserved->>'active_seconds')::bigint + (spent->>'active_seconds')::bigint <= (limits->>'active_seconds')::bigint, false)),
    CONSTRAINT ck_mission_limit_checks CHECK (coalesce((reserved->>'checks')::bigint >= 0 AND (spent->>'checks')::bigint >= 0 AND (reserved->>'checks')::bigint + (spent->>'checks')::bigint <= (limits->>'checks')::bigint, false)),
    CONSTRAINT ck_mission_limit_wakes CHECK (coalesce((reserved->>'wakes')::bigint >= 0 AND (spent->>'wakes')::bigint >= 0 AND (reserved->>'wakes')::bigint + (spent->>'wakes')::bigint <= (limits->>'wakes')::bigint, false)),
    CONSTRAINT ck_mission_limit_retries CHECK (coalesce((reserved->>'retries')::bigint >= 0 AND (spent->>'retries')::bigint >= 0 AND (reserved->>'retries')::bigint + (spent->>'retries')::bigint <= (limits->>'retries')::bigint, false)),
    CONSTRAINT ck_mission_limit_no_progress CHECK (coalesce((reserved->>'no_progress')::bigint >= 0 AND (spent->>'no_progress')::bigint >= 0 AND (reserved->>'no_progress')::bigint + (spent->>'no_progress')::bigint <= (limits->>'no_progress')::bigint, false))
)""")
    op.execute("""CREATE INDEX ix_mission_deadline ON workspace_missions (deadline_at)""")
    op.execute("""CREATE INDEX ix_mission_due ON workspace_missions (status, next_check_at, lease_until)""")
    op.execute("""CREATE INDEX ix_mission_subject ON workspace_missions (tenant_id, subject_type, subject_id)""")
    op.execute("""CREATE TABLE workspace_mission_grants (
    mission_id UUID NOT NULL,
    owner_user_id UUID NOT NULL,
    space_id UUID NOT NULL,
    version BIGINT NOT NULL,
    tenant_id TEXT NOT NULL,
    definition_digest TEXT NOT NULL,
    scope JSONB NOT NULL,
    valid_from TIMESTAMP WITH TIME ZONE NOT NULL,
    expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
    revoked_at TIMESTAMP WITH TIME ZONE,
    PRIMARY KEY (mission_id, version),
    FOREIGN KEY(mission_id) REFERENCES workspace_missions (mission_id)
)""")
    op.execute("""CREATE UNIQUE INDEX uq_mission_live_grant ON workspace_mission_grants (mission_id) WHERE revoked_at IS NULL""")
    op.execute("""CREATE TABLE mission_business_events (
    event_pk UUID NOT NULL,
    tenant_id TEXT NOT NULL,
    source TEXT NOT NULL,
    source_event_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    subject_type TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    source_version TEXT NOT NULL,
    payload_digest TEXT NOT NULL,
    evidence_ref JSONB NOT NULL,
    safe_summary JSONB NOT NULL,
    occurred_at TIMESTAMP WITH TIME ZONE NOT NULL,
    received_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (event_pk),
    UNIQUE (tenant_id, source, source_event_id)
)""")
    op.execute("""CREATE INDEX ix_mission_inbox_scope ON mission_business_events (tenant_id, subject_type, subject_id, received_at)""")
    op.execute("""CREATE TABLE workspace_mission_cycles (
    cycle_id UUID NOT NULL,
    mission_id UUID NOT NULL,
    request_id UUID NOT NULL,
    cycle_no BIGINT NOT NULL,
    grant_version BIGINT NOT NULL,
    control_epoch BIGINT NOT NULL,
    wake_key TEXT NOT NULL,
    action_key TEXT NOT NULL,
    action_kind TEXT NOT NULL,
    intent_status TEXT NOT NULL,
    request_fingerprint TEXT NOT NULL,
    child_task_id VARCHAR(36),
    child_kind TEXT NOT NULL,
    settlement_status TEXT NOT NULL,
    budget_reservation JSONB NOT NULL,
    result_ref JSONB,
    evidence_ref JSONB NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    settled_at TIMESTAMP WITH TIME ZONE,
    PRIMARY KEY (cycle_id),
    UNIQUE (mission_id, cycle_no),
    UNIQUE (mission_id, action_key),
    UNIQUE (child_task_id),
    UNIQUE (request_id),
    CHECK (settlement_status IN ('RESERVED','SETTLED')),
    FOREIGN KEY(mission_id) REFERENCES workspace_missions (mission_id),
    FOREIGN KEY(child_task_id) REFERENCES workflow_runs (workflow_run_id)
)""")
    op.execute("""CREATE UNIQUE INDEX uq_mission_open_cycle ON workspace_mission_cycles (mission_id) WHERE settlement_status='RESERVED'""")
    op.execute("""CREATE TABLE workspace_mission_events (
    mission_id UUID NOT NULL,
    source_event_pk UUID,
    cycle_id UUID,
    sequence BIGINT NOT NULL,
    transition_id TEXT NOT NULL,
    event_kind TEXT NOT NULL,
    from_status TEXT,
    to_status TEXT NOT NULL,
    reason_code TEXT,
    actor_kind TEXT NOT NULL,
    actor_ref TEXT NOT NULL,
    safe_summary JSONB NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (mission_id, sequence),
    UNIQUE (mission_id, transition_id),
    UNIQUE (mission_id, source_event_pk),
    FOREIGN KEY(mission_id) REFERENCES workspace_missions (mission_id),
    FOREIGN KEY(source_event_pk) REFERENCES mission_business_events (event_pk),
    FOREIGN KEY(cycle_id) REFERENCES workspace_mission_cycles (cycle_id)
)""")


def downgrade():
    op.execute("LOCK TABLE workspace_missions, mission_business_events IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(sa.text("SELECT EXISTS(SELECT FROM workspace_missions) OR EXISTS(SELECT FROM mission_business_events)")):
        raise RuntimeError("存在任务或可信事件，禁止丢弃历史")
    op.drop_table("workspace_mission_events")
    op.drop_table("workspace_mission_cycles")
    op.drop_table("mission_business_events")
    op.drop_table("workspace_mission_grants")
    op.drop_table("workspace_missions")
    op.drop_constraint("ck_object_ownership_type", "object_ownership", type_="check")
    op.create_check_constraint("ck_object_ownership_type", "object_ownership",
        "object_type IN ('RUN', 'CONVERSATION', 'MISSION', 'REVIEW', 'TEST_PLAN', 'ARTIFACT', 'GENERATED_CASE_ARTIFACT', 'EXTERNAL_EXECUTION_JOB', 'APPROVAL', 'TICKET_CONTINUATION', 'EVALUATION_JOB', 'WORKFLOW_RUN')")
