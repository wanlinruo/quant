"""账户与持仓快照的统一日期口径（#167、#169）。

空仓日 record_snapshot 只会写入 account_snapshots，不会在 position_snapshots 写入任何行。
因此“最新快照日”必须以 account_snapshots 为准；仅当无账户快照时才兼容回退至 position_snapshots。
"""

from __future__ import annotations

from datetime import date

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from quant.db.models import AccountSnapshotRow, PositionSnapshot


def latest_snapshot_date(session: Session, mode: str) -> date | None:
    """返回指定模式最近的快照日（优先 account_snapshots，缺失时回退 position_snapshots）。"""
    last = session.scalar(
        select(func.max(AccountSnapshotRow.snapshot_date)).where(AccountSnapshotRow.mode == mode)
    )
    if last is not None:
        return last
    return session.scalar(
        select(func.max(PositionSnapshot.snapshot_date)).where(PositionSnapshot.mode == mode)
    )


def all_latest_holding_symbols(session: Session) -> set[str]:
    """汇总所有账户模式在各自最新快照日下的持仓标的；空仓模式贡献空集。"""
    modes = set(session.scalars(select(AccountSnapshotRow.mode).distinct())) | set(
        session.scalars(select(PositionSnapshot.mode).distinct())
    )
    out: set[str] = set()
    for mode in modes:
        last = latest_snapshot_date(session, mode)
        if last is None:
            continue
        out.update(
            session.scalars(
                select(PositionSnapshot.symbol).where(
                    PositionSnapshot.mode == mode,
                    PositionSnapshot.snapshot_date == last,
                )
            )
        )
    return out
