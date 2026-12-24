"""工作台不可变资产快照与团队发布。"""
from alembic import op

revision = "0065_workspace_asset_versions"
down_revision = "0064_workspace_missions"
branch_labels = depends_on = None


def upgrade():
    op.execute("""CREATE TABLE workspace_asset_versions (
    id UUID NOT NULL,
    tenant_id VARCHAR(64) NOT NULL,
    space_id UUID NOT NULL,
    owner_user_id UUID NOT NULL,
    asset_id UUID NOT NULL,
    kind VARCHAR(8) NOT NULL,
    number INTEGER NOT NULL,
    source_id UUID,
    snapshot JSONB NOT NULL,
    digest VARCHAR(64) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(space_id, tenant_id) REFERENCES spaces (id, tenant_id),
    FOREIGN KEY(owner_user_id, tenant_id) REFERENCES users (id, tenant_id),
    UNIQUE (space_id, kind, asset_id, number),
    UNIQUE (id, tenant_id, kind),
    FOREIGN KEY(source_id, tenant_id, kind) REFERENCES workspace_asset_versions (id, tenant_id, kind),
    CHECK (kind IN ('AGENT','SKILL') AND number > 0)
)""")
    op.execute("""CREATE TABLE workspace_asset_publications (
    id UUID NOT NULL,
    tenant_id VARCHAR(64) NOT NULL,
    space_id UUID NOT NULL,
    kind VARCHAR(8) NOT NULL,
    request_id UUID NOT NULL,
    candidate UUID NOT NULL,
    applicant UUID NOT NULL,
    reviewer UUID,
    published UUID,
    state VARCHAR(24) NOT NULL,
    history JSONB NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(space_id, tenant_id) REFERENCES spaces (id, tenant_id),
    FOREIGN KEY(applicant, tenant_id) REFERENCES users (id, tenant_id),
    FOREIGN KEY(reviewer, tenant_id) REFERENCES users (id, tenant_id),
    FOREIGN KEY(candidate, tenant_id, kind) REFERENCES workspace_asset_versions (id, tenant_id, kind),
    FOREIGN KEY(published, tenant_id, kind) REFERENCES workspace_asset_versions (id, tenant_id, kind),
    UNIQUE (applicant, request_id),
    UNIQUE (published),
    CHECK (reviewer IS NULL OR reviewer <> applicant),
    CHECK (state IN ('PENDING_REVIEW','REJECTED','PUBLISHED','REVOKED') AND (state='PENDING_REVIEW')=(reviewer IS NULL) AND (state IN ('PUBLISHED','REVOKED'))=(published IS NOT NULL))
)""")
    op.execute("""CREATE OR REPLACE FUNCTION reject_asset_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'immutable asset version'; END $$""")
    op.execute("""CREATE TRIGGER immutable_asset BEFORE UPDATE OR DELETE ON workspace_asset_versions
        FOR EACH ROW EXECUTE FUNCTION reject_asset_change()""")


def downgrade():
    op.execute("""DO $$ BEGIN IF EXISTS (SELECT FROM workspace_asset_versions)
        THEN RAISE EXCEPTION 'asset versions exist'; END IF; END $$""")
    op.drop_table("workspace_asset_publications")
    op.drop_table("workspace_asset_versions")
    op.execute("DROP FUNCTION reject_asset_change()")
