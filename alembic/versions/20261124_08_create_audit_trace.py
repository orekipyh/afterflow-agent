"""创建工单审计追踪表。"""

from alembic import op
import sqlalchemy as sa

# 做什么：声明审计追踪迁移与订单关联工单迁移的版本衔接关系。
# 为什么：审计运行记录和工具调用均依赖已存在的 tickets 表及其工单编号。
# 结果：alembic upgrade head 创建可回放 N11、N12 流程的受约束审计表。
revision = "20261124_08"
down_revision = "20261123_07"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 做什么：创建运行记录、工具调用记录、约束与按追踪查询使用的索引。
    # 为什么：数据库层必须拒绝未知流程和状态，且工单详情查询应高效按时间读取历史。
    # 结果：每个审计运行可关联有序工具证据，非法枚举值无法写入数据库。
    op.create_table(
        "agent_runs",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("ticket_id", sa.Integer(), nullable=False),
        sa.Column("flow_type", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("decision_action", sa.String(length=32), nullable=True),
        sa.Column("decision_tool_name", sa.String(length=64), nullable=True),
        sa.Column("decision_summary", sa.String(length=1000), nullable=True),
        sa.Column("result_summary", sa.String(length=1000), nullable=True),
        sa.Column("final_ticket_status", sa.String(length=32), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("flow_type IN ('N11_AUTO_PROCESS', 'N12_REFUND_CREATE', 'N12_REFUND_REVIEW')", name="ck_agent_runs_flow_type"),
        sa.CheckConstraint("status IN ('RUNNING', 'SUCCEEDED', 'HANDOFF', 'FAILED')", name="ck_agent_runs_status"),
        sa.ForeignKeyConstraint(["ticket_id"], ["tickets.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_agent_runs_ticket_id", "agent_runs", ["ticket_id"])
    op.create_index("ix_agent_runs_started_at", "agent_runs", ["started_at"])
    op.create_table(
        "tool_calls",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("agent_run_id", sa.Integer(), nullable=False),
        sa.Column("tool_name", sa.String(length=64), nullable=False),
        sa.Column("arguments_summary", sa.String(length=1000), nullable=False),
        sa.Column("result_summary", sa.String(length=1000), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("status IN ('SUCCEEDED', 'FAILED')", name="ck_tool_calls_status"),
        sa.ForeignKeyConstraint(["agent_run_id"], ["agent_runs.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_tool_calls_agent_run_id", "tool_calls", ["agent_run_id"])


def downgrade() -> None:
    # 做什么：按外键依赖反向删除工具调用和运行记录表。
    # 为什么：tool_calls 引用 agent_runs，必须先删除子表才能安全回退迁移。
    # 结果：alembic downgrade 20261123_07 后恢复到未引入审计追踪的结构。
    op.drop_index("ix_tool_calls_agent_run_id", table_name="tool_calls")
    op.drop_table("tool_calls")
    op.drop_index("ix_agent_runs_started_at", table_name="agent_runs")
    op.drop_index("ix_agent_runs_ticket_id", table_name="agent_runs")
    op.drop_table("agent_runs")
