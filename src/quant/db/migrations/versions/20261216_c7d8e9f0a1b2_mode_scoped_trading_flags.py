"""熔断开关与停机原因按交易模式（mode）隔离（#141）

将全局 system_flags 的 trading_enabled / halt_reason 迁移为按模式隔离的
trading_enabled:{mode} / halt_reason:{mode}：
- 历史 trading_enabled（仅接受 'true'/'false'，其余值按 fail-closed 视为 'false'）迁至 :paper；
- 历史 halt_reason 迁至 :paper；
- 显式初始化 trading_enabled:live = 'false'、trading_enabled:sim = 'false'；
- 删除旧全局 trading_enabled / halt_reason，避免残留键误导运维或旧代码误读。

降级前检查是否存在多模式状态冲突（例如 live 为 'true' 且与 paper 不一致），若冲突则拒绝静默合并。

Revision ID: c7d8e9f0a1b2
Revises: e5b3d9f21a84
Create Date: 2026-12-16 00:20:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c7d8e9f0a1b2"
down_revision: str | None = "e5b3d9f21a84"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MODES: tuple[str, ...] = ("sim", "paper", "live")


def _insert_if_missing(conn: sa.Connection, key: str, value: str) -> None:
    conn.execute(
        sa.text(
            "INSERT INTO system_flags (key, value) VALUES (:k, :v) ON CONFLICT (key) DO NOTHING"
        ),
        {"k": key, "v": value},
    )


def upgrade() -> None:
    conn = op.get_bind()
    legacy_enabled = conn.execute(
        sa.text("SELECT value FROM system_flags WHERE key = 'trading_enabled'")
    ).scalar_one_or_none()
    paper_val = "true" if legacy_enabled == "true" else "false"
    _insert_if_missing(conn, "trading_enabled:paper", paper_val)
    _insert_if_missing(conn, "trading_enabled:live", "false")
    _insert_if_missing(conn, "trading_enabled:sim", "false")

    legacy_reason = conn.execute(
        sa.text("SELECT value FROM system_flags WHERE key = 'halt_reason'")
    ).scalar_one_or_none()
    if legacy_reason is not None:
        _insert_if_missing(conn, "halt_reason:paper", str(legacy_reason))

    conn.execute(
        sa.text("DELETE FROM system_flags WHERE key IN ('trading_enabled', 'halt_reason')")
    )


def downgrade() -> None:
    conn = op.get_bind()
    rows: dict[str, str] = {
        str(k): str(v)
        for k, v in conn.execute(
            sa.text(
                "SELECT key, value FROM system_flags "
                "WHERE key IN ('trading_enabled:sim', 'trading_enabled:paper', 'trading_enabled:live')"
            )
        ).all()
    }
    paper_val = "true" if rows.get("trading_enabled:paper") == "true" else "false"
    live_val = rows.get("trading_enabled:live")
    sim_val = rows.get("trading_enabled:sim")
    if live_val == "true" or sim_val == "true":
        raise RuntimeError(
            "存在非 paper 模式的熔断开关为开启状态"
            f"（live={live_val!r}, sim={sim_val!r}, paper={paper_val!r}），"
            "拒绝静默合并降级；请在维护窗口人工关闭并确认后再执行降级"
        )

    conn.execute(
        sa.text(
            "INSERT INTO system_flags (key, value) VALUES ('trading_enabled', :v) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()"
        ),
        {"v": paper_val},
    )
    paper_reason = conn.execute(
        sa.text("SELECT value FROM system_flags WHERE key = 'halt_reason:paper'")
    ).scalar_one_or_none()
    if paper_reason is not None:
        conn.execute(
            sa.text(
                "INSERT INTO system_flags (key, value) VALUES ('halt_reason', :v) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()"
            ),
            {"v": str(paper_reason)},
        )

    keys = [f"trading_enabled:{m}" for m in _MODES] + [f"halt_reason:{m}" for m in _MODES]
    conn.execute(
        sa.text("DELETE FROM system_flags WHERE key = ANY(:keys)"),
        {"keys": keys},
    )
