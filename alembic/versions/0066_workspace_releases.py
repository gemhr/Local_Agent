"""团队资产候选、路由及异步质量投递。"""
from alembic import op

revision = "0066_workspace_releases"
down_revision = "0065_workspace_asset_versions"
branch_labels = depends_on = None


def upgrade():
    op.execute("ALTER TABLE workspace_asset_publications ADD COLUMN legacy boolean NOT NULL DEFAULT false")
    op.execute("UPDATE workspace_asset_publications SET legacy=true WHERE state='PUBLISHED'")
    op.execute("""CREATE TABLE workspace_asset_routes (
        space_id uuid NOT NULL, asset_id uuid NOT NULL, tenant_id varchar(64) NOT NULL,
        kind varchar(8) NOT NULL CHECK (kind IN ('AGENT','SKILL')), generation integer NOT NULL,
        routing jsonb NOT NULL, history jsonb NOT NULL, PRIMARY KEY(space_id,asset_id),
        FOREIGN KEY(space_id,tenant_id) REFERENCES spaces(id,tenant_id))""")
    op.execute("""CREATE TABLE workspace_asset_candidates (
        space_id uuid NOT NULL, candidate uuid REFERENCES workspace_asset_versions(id),
        asset_id uuid NOT NULL, project uuid NOT NULL, active boolean NOT NULL,
        history jsonb NOT NULL, evaluation jsonb NOT NULL, PRIMARY KEY(space_id,candidate))""")
    op.execute("""CREATE TABLE workspace_quality_deliveries (
        run_id varchar(255), project uuid, projection varchar(64), evidence jsonb NOT NULL,
        next_attempt timestamptz, attempts integer NOT NULL, receipt jsonb,
        PRIMARY KEY(run_id,project,projection))""")
    op.execute("CREATE INDEX quality_delivery_due ON workspace_quality_deliveries(next_attempt) WHERE next_attempt IS NOT NULL")


def downgrade():
    raise RuntimeError("保留发布及投递历史，仅允许前向升级")
