"""对账（PROJECT_PLAN 6.4、第 8 章）：本地记录的持仓 vs 券商持仓。

本地应有持仓 = 最近一次持仓快照 + 快照日之后（美东日期）记录的成交。
不一致时：把熔断开关 trading_enabled 置为 false 并记录原因，停止交易，等待人工处理。
自动操作只会关闭开关（更保守），重新开启必须人工在数据库中修改。

执行前（daily_execute）和日报（daily_report）各对账一次；日报对账通过后写入当日快照。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from quant.broker.base import Broker
from quant.core.models import AccountSnapshot, Position, check_shares, format_qty
from quant.core.settings import TRADING_MODES
from quant.db.models import AccountSnapshotRow, Fill, PositionSnapshot, SystemFlag

ET = ZoneInfo("America/New_York")
TRADING_ENABLED = "trading_enabled"
HALT_REASON = "halt_reason"
_ZERO = Decimal(0)


def flag_key(base: str, mode: str) -> str:
    """按交易模式生成 system_flags 键名；拒绝未知模式。"""
    if mode not in TRADING_MODES:
        raise ValueError(f"未知交易模式：{mode!r}")
    return f"{base}:{mode}"


def trading_enabled_key(mode: str) -> str:
    return flag_key(TRADING_ENABLED, mode)


def halt_reason_key(mode: str) -> str:
    return flag_key(HALT_REASON, mode)


@dataclass(frozen=True)
class Mismatch:
    symbol: str
    expected: Decimal
    actual: Decimal

    def __post_init__(self) -> None:
        object.__setattr__(self, "expected", check_shares("expected", self.expected))
        object.__setattr__(self, "actual", check_shares("actual", self.actual))

    def __str__(self) -> str:
        diff = self.actual - self.expected
        sign = "+" if diff > 0 else ""
        return (
            f"{self.symbol}: 本地 {format_qty(self.expected)} 股，"
            f"券商 {format_qty(self.actual)} 股（差 {sign}{format_qty(diff)}）"
        )


@dataclass
class ReconcileResult:
    expected: dict[str, Decimal]
    actual: dict[str, Decimal]
    mismatches: list[Mismatch] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.mismatches

    def summary(self) -> str:
        return "对账一致" if self.ok else "对账不一致：" + "；".join(map(str, self.mismatches))


def expected_positions(session: Session, mode: str) -> dict[str, Decimal]:
    """本地应有持仓：以最近一次账户快照日为基准（空仓日 position_snapshots 为 0 行），
    叠加该日之后的成交。仅当无账户快照时兼容回退至最近持仓快照日。"""
    last = session.scalar(
        select(func.max(AccountSnapshotRow.snapshot_date)).where(AccountSnapshotRow.mode == mode)
    )
    if last is None:
        last = session.scalar(
            select(func.max(PositionSnapshot.snapshot_date)).where(PositionSnapshot.mode == mode)
        )
    qty: dict[str, Decimal] = {}
    if last is not None:
        for p in session.scalars(
            select(PositionSnapshot).where(
                PositionSnapshot.mode == mode, PositionSnapshot.snapshot_date == last
            )
        ):
            qty[p.symbol] = Decimal(p.qty)
    fills = session.scalars(select(Fill).where(Fill.mode == mode).order_by(Fill.filled_at))
    for f in fills:
        if last is not None and f.filled_at.astimezone(ET).date() <= last:
            continue  # 已包含在快照中
        sign = 1 if f.side == "BUY" else -1
        qty[f.symbol] = qty.get(f.symbol, _ZERO) + sign * Decimal(f.qty)
    return {s: q for s, q in qty.items() if q != 0}


def compare(
    expected: Mapping[str, Decimal | int], actual: Mapping[str, Decimal | int]
) -> list[Mismatch]:
    out: list[Mismatch] = []
    for s in sorted(set(expected) | set(actual)):
        exp = check_shares(f"expected[{s}]", expected.get(s, _ZERO))
        act = check_shares(f"actual[{s}]", actual.get(s, _ZERO))
        if exp != act:
            out.append(Mismatch(s, exp, act))
    return out


def _set_flag(session: Session, key: str, value: str) -> None:
    stmt = insert(SystemFlag).values(key=key, value=value)
    session.execute(
        stmt.on_conflict_do_update(
            index_elements=[SystemFlag.key], set_={"value": value, "updated_at": func.now()}
        )
    )


def halt_trading(session: Session, reason: str, mode: str) -> None:
    """关闭指定模式的熔断开关并记录原因（只会让系统更保守）。"""
    _set_flag(session, trading_enabled_key(mode), "false")
    _set_flag(session, halt_reason_key(mode), f"{datetime.now(UTC):%Y-%m-%d %H:%M}Z {reason}"[:256])


def enable_trading(session: Session, mode: str) -> None:
    """人工开启指定模式的交易（只由 quant trading enable --yes 调用，自动流程不得调用）。"""
    _set_flag(session, trading_enabled_key(mode), "true")


def trading_enabled(session: Session, mode: str) -> bool:
    """查询指定模式的熔断开关；缺失或非 'true' 一律 fail-closed 返回 False，不回退旧全局 key。"""
    flag = session.get(SystemFlag, trading_enabled_key(mode))
    return flag is not None and flag.value == "true"


def halt_reason(session: Session, mode: str) -> str | None:
    """查询指定模式的上次熔断原因；缺失返回 None。"""
    flag = session.get(SystemFlag, halt_reason_key(mode))
    return flag.value if flag is not None else None


def reconcile(session: Session, broker: Broker, mode: str) -> ReconcileResult:
    """对账；不一致时关闭该模式的熔断开关。调用方负责提交事务并告警。"""
    expected = expected_positions(session, mode)
    actual = {s: p.qty for s, p in broker.get_positions().items()}
    result = ReconcileResult(expected, actual, compare(expected, actual))
    if not result.ok:
        halt_trading(session, result.summary(), mode)
    return result


def record_snapshot(
    session: Session,
    mode: str,
    day: date,
    account: AccountSnapshot,
    positions: Mapping[str, Position],
) -> None:
    """写入（或覆盖）当日账户与持仓快照。"""
    acct = insert(AccountSnapshotRow).values(
        snapshot_date=day, mode=mode, cash=account.cash, net_liquidation=account.net_liquidation
    )
    session.execute(
        acct.on_conflict_do_update(
            index_elements=[AccountSnapshotRow.snapshot_date, AccountSnapshotRow.mode],
            set_={"cash": account.cash, "net_liquidation": account.net_liquidation},
        )
    )
    session.query(PositionSnapshot).filter_by(snapshot_date=day, mode=mode).delete()
    session.add_all(
        PositionSnapshot(
            snapshot_date=day,
            mode=mode,
            symbol=p.symbol,
            qty=p.qty,
            avg_cost=p.avg_cost,
            market_value=p.market_value,
        )
        for p in positions.values()
    )
