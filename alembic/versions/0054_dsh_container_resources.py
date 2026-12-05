"""保留可恢复的 DSH 容器身份，历史行不推断资源。"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0054_dsh_container_resources"
down_revision = "0053_dsh_external_results"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("external_runtime_runs", sa.Column("dsh_resource", JSONB()))


def downgrade():
    op.drop_column("external_runtime_runs", "dsh_resource")
