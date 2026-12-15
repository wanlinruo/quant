"""模拟盘（paper）与实盘（live）只读对比（#144 / #72）。

口径说明（Codex P1 #8 / #10）：
- 空态明确区分：no_baseline（任一侧尚未建立基准快照）、missing_data（两侧无共同交易日）、
  flat_position（两侧均有基准且最新快照均为空仓）、ready（可完整对比）。
- 净值曲线仅对齐共同交易日，以首个共同日净值为 100 归一，消除不同起步资金规模的影响。
- 同信号成交配对键：(trade_date, strategy, symbol, side)，从 client_order_id 解析；
  同一配对键下的多笔部分成交按成交量加权聚合成交均价；未成交侧 avg_price 与 commission
  均为 None（前端展示“未知/未成交”，绝不按 0 误报）。
"""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Literal
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from quant.api.schemas import (
    AccountCompareState,
    CompareCurvePoint,
    CompareExecutionRow,
    CompareHoldingRow,
    CompareSideFill,
    CompareStatus,
    PortfolioCompareOut,
)
from quant.db.models import AccountSnapshotRow, Fill, Order, PositionSnapshot

ET = ZoneInfo("America/New_York")
# make_client_order_id 格式：YYYY-MM-DD-{strategy}-{symbol}-{BUY|SELL}-{attempt}
_CID_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})-([a-z0-9_]+)-([A-Z0-9._-]+)-(BUY|SELL)-\d+$")
_MAX_EXECUTIONS = 50


def _account_snapshots(s: Session, mode: str) -> dict[date, AccountSnapshotRow]:
    rows = s.scalars(
        select(AccountSnapshotRow)
        .where(AccountSnapshotRow.mode == mode)
        .order_by(AccountSnapshotRow.snapshot_date)
    ).all()
    return {r.snapshot_date: r for r in rows}


def _latest_positions(s: Session, mode: str, as_of: date | None) -> dict[str, PositionSnapshot]:
    if as_of is None:
        return {}
    rows = s.scalars(
        select(PositionSnapshot).where(
            PositionSnapshot.mode == mode, PositionSnapshot.snapshot_date == as_of
        )
    ).all()
    return {r.symbol: r for r in rows if r.qty != 0}


def _account_state(
    as_of: date | None, positions: dict[str, PositionSnapshot]
) -> AccountCompareState:
    if as_of is None:
        return "no_baseline"
    return "ready" if positions else "flat_position"


def _parse_order_key(o: Order) -> tuple[date, str, str, Literal["BUY", "SELL"]]:
    side: Literal["BUY", "SELL"] = "BUY" if o.side == "BUY" else "SELL"
    m = _CID_RE.match(o.client_order_id)
    if m:
        raw_d, strat, sym, raw_side = m.groups()
        d = date.fromisoformat(raw_d)
        parsed_side: Literal["BUY", "SELL"] = "BUY" if raw_side == "BUY" else "SELL"
        return d, strat, sym, parsed_side
    return o.created_at.astimezone(ET).date(), "", o.symbol, side


def _execution_side(
    orders: list[Order], fills: list[Fill], side: Literal["BUY", "SELL"]
) -> CompareSideFill:
    ref: Decimal | None = None
    for o in orders:
        if o.reference_price is not None and o.reference_price > 0:
            ref = Decimal(o.reference_price)
            break

    total_qty = sum((Decimal(f.qty) for f in fills), Decimal(0))
    if total_qty <= 0:
        return CompareSideFill(
            status="unfilled",
            filled_qty=0.0,
            avg_price=None,
            reference_price=float(ref) if ref is not None else None,
            slippage=None,
            commission=None,
        )

    notional = sum((Decimal(f.qty) * Decimal(f.price) for f in fills), Decimal(0))
    avg_px = notional / total_qty
    slip: float | None = None
    if ref is not None and ref > 0:
        diff = (avg_px - ref) if side == "BUY" else (ref - avg_px)
        slip = float(diff / ref)

    total_comm = sum((Decimal(f.commission) for f in fills), Decimal(0))
    return CompareSideFill(
        status="filled",
        filled_qty=float(total_qty),
        avg_price=float(avg_px),
        reference_price=float(ref) if ref is not None else None,
        slippage=slip,
        commission=float(total_comm),
    )


def _compare_executions(s: Session) -> list[CompareExecutionRow]:
    orders_by_mode: dict[str, list[Order]] = {"paper": [], "live": []}
    for o in s.scalars(
        select(Order).where(Order.mode.in_(("paper", "live"))).order_by(Order.created_at)
    ):
        orders_by_mode[o.mode].append(o)

    fills_by_broker_id: dict[tuple[str, str], list[Fill]] = defaultdict(list)
    for f in s.scalars(
        select(Fill).where(Fill.mode.in_(("paper", "live"))).order_by(Fill.filled_at)
    ):
        fills_by_broker_id[(f.mode, f.broker_order_id)].append(f)

    # 按配对键 (trade_date, strategy, symbol, side) 聚合两账户的订单与成交
    Key = tuple[date, str, str, Literal["BUY", "SELL"]]
    grouped_orders: dict[Key, dict[str, list[Order]]] = defaultdict(
        lambda: {"paper": [], "live": []}
    )
    grouped_fills: dict[Key, dict[str, list[Fill]]] = defaultdict(lambda: {"paper": [], "live": []})
    seen_fill_ids: set[tuple[Key, str, int]] = set()

    for mode in ("paper", "live"):
        for o in orders_by_mode[mode]:
            key = _parse_order_key(o)
            grouped_orders[key][mode].append(o)
            if o.broker_order_id:
                for f in fills_by_broker_id.get((mode, o.broker_order_id), ()):
                    marker = (key, mode, f.id)
                    if marker not in seen_fill_ids:
                        seen_fill_ids.add(marker)
                        grouped_fills[key][mode].append(f)

    rows: list[CompareExecutionRow] = []
    for key in sorted(grouped_orders, key=lambda k: (k[0], k[2], k[3]), reverse=True)[
        :_MAX_EXECUTIONS
    ]:
        trade_date, strategy, symbol, side = key
        p_side = _execution_side(grouped_orders[key]["paper"], grouped_fills[key]["paper"], side)
        l_side = _execution_side(grouped_orders[key]["live"], grouped_fills[key]["live"], side)
        px_diff: float | None = None
        if p_side.avg_price is not None and l_side.avg_price is not None and p_side.avg_price > 0:
            px_diff = (l_side.avg_price - p_side.avg_price) / p_side.avg_price
        rows.append(
            CompareExecutionRow(
                trade_date=trade_date,
                strategy=strategy,
                symbol=symbol,
                side=side,
                paper=p_side,
                live=l_side,
                price_diff_pct=px_diff,
            )
        )
    return rows


def portfolio_compare(s: Session) -> PortfolioCompareOut:
    """只读对比模拟盘（paper）与实盘（live）的净值曲线、最新持仓权重与同信号成交。"""
    paper_snaps = _account_snapshots(s, "paper")
    live_snaps = _account_snapshots(s, "live")
    paper_as_of = max(paper_snaps) if paper_snaps else None
    live_as_of = max(live_snaps) if live_snaps else None

    paper_pos = _latest_positions(s, "paper", paper_as_of)
    live_pos = _latest_positions(s, "live", live_as_of)
    paper_state = _account_state(paper_as_of, paper_pos)
    live_state = _account_state(live_as_of, live_pos)

    # 1. 对齐净值曲线（共同快照日）
    common_days = sorted(set(paper_snaps) & set(live_snaps))
    common_start = common_days[0] if common_days else None
    curve: list[CompareCurvePoint] = []
    invalid_base = False
    if common_start is not None:
        p0 = float(paper_snaps[common_start].net_liquidation)
        l0 = float(live_snaps[common_start].net_liquidation)
        invalid_base = p0 <= 0 or l0 <= 0
        for d in common_days:
            p_nlv = float(paper_snaps[d].net_liquidation)
            l_nlv = float(live_snaps[d].net_liquidation)
            p_nav = (p_nlv / p0 * 100.0) if p0 > 0 else None
            l_nav = (l_nlv / l0 * 100.0) if l0 > 0 else None
            diff = (l_nav - p_nav) / 100.0 if p_nav is not None and l_nav is not None else None
            curve.append(
                CompareCurvePoint(
                    date=d,
                    paper_nav=p_nav,
                    live_nav=l_nav,
                    paper_nlv=p_nlv,
                    live_nlv=l_nlv,
                    diff_pct=diff,
                )
            )

    # 2. 最新持仓权重对比（缺基准的一侧保持 None，不伪造 0）
    p_nlv_latest = float(paper_snaps[paper_as_of].net_liquidation) if paper_as_of else 0.0
    l_nlv_latest = float(live_snaps[live_as_of].net_liquidation) if live_as_of else 0.0
    holdings: list[CompareHoldingRow] = []
    for sym in sorted(set(paper_pos) | set(live_pos)):
        p_qty = float(paper_pos[sym].qty) if sym in paper_pos else (0.0 if paper_as_of else None)
        l_qty = float(live_pos[sym].qty) if sym in live_pos else (0.0 if live_as_of else None)
        p_w = (
            (float(paper_pos[sym].market_value) / p_nlv_latest if sym in paper_pos else 0.0)
            if paper_as_of and p_nlv_latest > 0
            else None
        )
        l_w = (
            (float(live_pos[sym].market_value) / l_nlv_latest if sym in live_pos else 0.0)
            if live_as_of and l_nlv_latest > 0
            else None
        )
        w_diff = (l_w - p_w) if p_w is not None and l_w is not None else None
        holdings.append(
            CompareHoldingRow(
                symbol=sym,
                paper_qty=p_qty,
                live_qty=l_qty,
                paper_weight=p_w,
                live_weight=l_w,
                weight_diff=w_diff,
            )
        )

    # 3. 整体空态判定
    status: CompareStatus
    note = ""
    if paper_state == "no_baseline" or live_state == "no_baseline":
        status = "no_baseline"
        missing = [
            label
            for label, st in (("模拟盘", paper_state), ("实盘", live_state))
            if st == "no_baseline"
        ]
        note = f"{'、'.join(missing)}尚未建立基准快照"
    elif not common_days:
        status = "missing_data"
        note = "模拟盘与实盘暂无共同快照日期，无法对齐净值曲线"
    elif invalid_base:
        status = "missing_data"
        note = "首个共同快照日净值非正，无法计算归一净值曲线"
    elif paper_state == "flat_position" and live_state == "flat_position":
        status = "flat_position"
        note = "模拟盘与实盘当前均为空仓"
    else:
        status = "ready"

    executions = _compare_executions(s)
    return PortfolioCompareOut(
        status=status,
        note=note,
        paper_state=paper_state,
        live_state=live_state,
        paper_as_of=paper_as_of,
        live_as_of=live_as_of,
        common_start=common_start,
        curve=curve,
        holdings=holdings,
        executions=executions,
    )
