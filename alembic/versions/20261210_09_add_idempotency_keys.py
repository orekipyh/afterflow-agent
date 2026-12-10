"""创建工单幂等记录表。"""

from alembic import op
import sqlalchemy as sa

# 做什么：将 N14 幂等记录迁移接到现有审计追踪迁移之后。
# 为什么：幂等记录通过外键关联 tickets，必须在工单表已存在的版本基础上创建。
# 结果：upgrade head 后创建接口可用数据库唯一约束抵抗并发重复请求。
revision = "20261210_09"
down_revision = "20261124_08"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 做什么：创建幂等键、请求摘要和工单关联字段的唯一记录表。
    # 为什么：只靠进程内缓存无法应对多进程或并发请求，唯一约束才是最终正确性边界。
    # 结果：同一 CREATE_TICKET 操作与客户端 Key 只可写入一条记录。
    op.create_table(
        "idempotency_keys",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("operation", sa.String(length=32), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("request_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("ticket_id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["ticket_id"], ["tickets.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("operation", "idempotency_key", name="uq_idempotency_operation_key"),
    )
    op.create_index("ix_idempotency_keys_ticket_id", "idempotency_keys", ["ticket_id"])


def downgrade() -> None:
    # 做什么：删除幂等记录索引和表。
    # 为什么：回退 N14 时需要同时移除只服务于创建工单去重的数据库结构。
    # 结果：alembic downgrade 20261124_08 可完整执行。
    op.drop_index("ix_idempotency_keys_ticket_id", table_name="idempotency_keys")
    op.drop_table("idempotency_keys")
