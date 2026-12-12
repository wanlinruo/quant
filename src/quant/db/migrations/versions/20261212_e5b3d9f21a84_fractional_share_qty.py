"""订单、成交与持仓快照股数列支持碎股小数（#134）

将 orders.qty、orders.filled_qty、fills.qty、position_snapshots.qty
由 Integer 升级为 Numeric(20, 6)，覆盖美股碎股协议 5 位小数上限并留余量。
降级前必须检查是否存在非整数记录或超出 32 位整数范围，防止静默截断。

Revision ID: e5b3d9f21a84
Revises: f4a2c8d19e73
Create Date: 2026-12-12 09:30:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e5b3d9f21a84"
down_revision: str | None = "f4a2c8d19e73"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_QTY = sa.Numeric(precision=20, scale=6)
_TARGETS: tuple[tuple[str, str], ...] = (
    ("orders", "qty"),
    ("orders", "filled_qty"),
    ("fills", "qty"),
    ("position_snapshots", "qty"),
)


def upgrade() -> None:
    for table, col in _TARGETS:
        op.alter_column(
            table,
            col,
            existing_type=sa.Integer(),
            type_=_QTY,
            existing_nullable=False,
        )


def downgrade() -> None:
    conn = op.get_bind()
    blockers: list[str] = []
    for table, col in _TARGETS:
        bad = conn.execute(
            sa.text(
                f"SELECT count(*) FROM {table} "
                f"WHERE {col} != trunc({col}) OR {col} > 2147483647 OR {col} < -2147483648"
            )
        ).scalar_one()
        if bad:
            blockers.append(f"{table}.{col}: {bad} 行")
    if blockers:
        raise RuntimeError(
            "存在非整数或超出 INTEGER 范围的股数记录，拒绝降级以防截断：" + "，".join(blockers)
        )
    for table, col in _TARGETS:
        op.alter_column(
            table,
            col,
            existing_type=_QTY,
            type_=sa.Integer(),
            existing_nullable=False,
            postgresql_using=f"{col}::integer",
        )
