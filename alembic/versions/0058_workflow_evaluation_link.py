"""持久绑定 Workflow Run 与原始评测尝试及冻结授权。"""

from alembic import op
import sqlalchemy as sa

revision = "0058_workflow_evaluation_link"
down_revision = "0057_workspace_chat_inputs"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("workflow_runs", sa.Column("evaluation_link", sa.String(64), nullable=True))


def downgrade():
    op.drop_column("workflow_runs", "evaluation_link")
