"""扩展现有外部运行行，保存 DSH 确认结果。"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0053_dsh_external_results"
down_revision = "0052_ci_repair_workflow"
branch_labels = None
depends_on = None


def upgrade():
    table = "external_runtime_runs"
    op.add_column(table, sa.Column("runtime_kind", sa.String(16), nullable=False, server_default="OPENCODE"))
    op.add_column(table, sa.Column("dsh_confirmed_result", JSONB()))
    op.create_check_constraint("ck_external_runtime_runs_kind", table, "runtime_kind IN ('OPENCODE', 'DSH')")
    op.create_check_constraint(
        "ck_external_runtime_runs_dsh_result", table,
        "(dsh_confirmed_result IS NOT NULL) = "
        "(runtime_kind = 'DSH' AND COALESCE(terminal_status = 'SUCCEEDED', false))",
    )


def downgrade():
    table = "external_runtime_runs"
    op.drop_constraint("ck_external_runtime_runs_dsh_result", table, type_="check")
    op.drop_constraint("ck_external_runtime_runs_kind", table, type_="check")
    op.drop_column(table, "dsh_confirmed_result")
    op.drop_column(table, "runtime_kind")
