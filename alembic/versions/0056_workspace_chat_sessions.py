"""保存 Web 聊天会话、交互状态与已提交 Run 引用。"""

from alembic import op
import sqlalchemy as sa

revision = "0056_workspace_chat_sessions"
down_revision = "0055_workspace_runtime_bindings"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "workspace_chat_sessions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("space_id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.String(64), nullable=False),
        sa.Column("owner_user_id", sa.Uuid(), nullable=False),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("last_activity_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("suspended_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(("space_id", "tenant_id"), ("spaces.id", "spaces.tenant_id")),
        sa.ForeignKeyConstraint(("owner_user_id", "tenant_id"), ("users.id", "users.tenant_id")),
    )
    op.create_index("ix_workspace_chat_sessions_owner", "workspace_chat_sessions", ["space_id", "owner_user_id"])
    op.create_table(
        "workspace_chat_turns",
        sa.Column("run_id", sa.String(36), primary_key=True),
        sa.Column("session_id", sa.Uuid(), sa.ForeignKey("workspace_chat_sessions.id"), nullable=False),
        sa.Column("input", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("rejected", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.create_index("ix_workspace_chat_turns_session", "workspace_chat_turns", ["session_id", "created_at"])


def downgrade():
    op.drop_table("workspace_chat_turns")
    op.drop_table("workspace_chat_sessions")
