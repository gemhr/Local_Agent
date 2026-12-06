"""保存普通聊天的模型 Profile、附件与受限检索引用。"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0057_workspace_chat_inputs"
down_revision = "0056_workspace_chat_sessions"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("workspace_chat_sessions", sa.Column("model_profile", sa.String(32), nullable=False, server_default="default"))
    op.add_column("workspace_chat_turns", sa.Column("attachment_ids", JSONB(), nullable=False, server_default="[]"))
    op.add_column("workspace_chat_turns", sa.Column("citations", JSONB(), nullable=False, server_default="[]"))
    op.add_column("workspace_chat_turns", sa.Column("use_knowledge", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_table(
        "workspace_chat_attachments",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("session_id", sa.Uuid(), sa.ForeignKey("workspace_chat_sessions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("digest", sa.String(64), nullable=False),
    )
    op.create_index("ix_workspace_chat_attachment_session", "workspace_chat_attachments", ["session_id"])


def downgrade():
    op.drop_table("workspace_chat_attachments")
    op.drop_column("workspace_chat_turns", "use_knowledge")
    op.drop_column("workspace_chat_turns", "citations")
    op.drop_column("workspace_chat_turns", "attachment_ids")
    op.drop_column("workspace_chat_sessions", "model_profile")
