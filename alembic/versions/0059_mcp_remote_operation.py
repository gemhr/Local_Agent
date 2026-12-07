"""持久保存 TaskMesh 远程操作重放所需的业务事实。"""

from alembic import op
from sqlalchemy import Column
from sqlalchemy.dialects.postgresql import JSONB

revision = "0059_mcp_remote_operation"
down_revision = "0058_workflow_evaluation_link"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("runtime_tool_invocations", Column("remote_operation", JSONB))
    op.add_column("spaces", Column("mcp_bindings", JSONB))


def downgrade():
    op.drop_column("spaces", "mcp_bindings")
    op.drop_column("runtime_tool_invocations", "remote_operation")
