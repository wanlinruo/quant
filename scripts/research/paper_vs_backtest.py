"""Issue #112：模拟盘执行成本与回测滑点/费用假设偏差分析（纯只读研究脚本）。

研究范围说明（层级 A/B）：
- 层级 A：模拟盘成交均价相对当日日线开盘价的偏差（三段严格可加拆解，统一以开盘价为分母）；
- 层级 B：模拟盘实际记录费用与回测 CostModel 滑点/费用假设的偏差（按券商订单粒度计算）。
- 本脚本不构建独立回测持仓对照组（层级 C/D），不修改交易逻辑、不写入数据库、不连接券商。

安全边界：
- 仅允许 --mode paper，且强制校验 settings.trading_mode == args.mode；
- 数据库仅使用最小列投影 + 只读事务（PostgreSQL 校验 transaction_read_only=on）+ autoflush=False；
- 不初始化 TigerBroker、行情客户端或 JobContext；
- 报告严格白名单输出，不暴露账号、DSN、密钥、券商订单号或原始 reason；
- --out 默认独占创建（x 模式），拒绝覆盖已有文件或符号链接。
"""

from __future__ import annotations

import argparse
import math
import re
import statistics
import sys
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import pandas as pd
from sqlalchemy import Engine, create_engine, select, text
from sqlalchemy.orm import Session

from quant.broker.sim import CostModel
from quant.core.calendar import TradingCalendar, get_calendar
from quant.core.models import Side
from quant.core.settings import load_settings
from quant.data.store import ParquetStore, is_valid_symbol
from quant.data.universe_bars import universe_store
from quant.db.models import Fill, Order, Signal

ET = ZoneInfo("America/New_York")
_CID_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})-([a-z0-9_]+)-([A-Z0-9._-]+)-(BUY|SELL)-(\d+)$")
_SAFE_SOURCE_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_BPS = Decimal("10000")
_ZERO = Decimal("0")
_QTY_TOL = Decimal("0.0001")
_STORE_OPEN_CONFLICT_TOL = Decimal("0.001")  # 0.1%
_SPLIT_SUSPECT_THRESHOLD = Decimal("0.30")  # 30%（防止拆股调整口径冲突污染均值）

DayKind = Literal[
    "monthly_rebalance",
    "timing_shift",
    "swing_adjust",
    "no_signal_change",
    "unknown",
]
PriceQuality = Literal[
    "ok",
    "missing_open",
    "store_read_error",
    "store_open_conflict",
    "split_or_adjustment_suspect",
]


@dataclass(frozen=True)
class OrderRecord:
    """只读订单视图（不含 reason 等非必要字段）。"""

    id: int
    client_order_id: str
    broker_order_id: str | None
    mode: str
    symbol: str
    side: Literal["BUY", "SELL"]
    qty: Decimal
    reference_price: Decimal | None
    status: str
    filled_qty: Decimal
    created_at: datetime


@dataclass(frozen=True)
class FillRecord:
    """只读成交视图。"""

    id: int
    broker_order_id: str
    mode: str
    symbol: str
    side: Literal["BUY", "SELL"]
    qty: Decimal
    price: Decimal
    commission: Decimal
    filled_at: datetime


@dataclass(frozen=True)
class SignalRecord:
    """只读信号视图。"""

    strategy: str
    signal_date: date
    data_as_of: date
    target_weights: Mapping[str, float]
    detail: Mapping[str, Any] | None


@dataclass(frozen=True)
class OpenBarLookup:
    """当日日线开盘价查询结果。"""

    open_price: Decimal | None
    store_kind: str  # primary / universe / conflict / error / missing
    source: str  # tiger / sina / yfinance / unknown / conflict / error / missing
    quality: PriceQuality


@dataclass(frozen=True)
class ParsedCid:
    trade_date: date
    strategy: str
    symbol: str
    side: Literal["BUY", "SELL"]
    attempt: int


@dataclass(frozen=True)
class OrderExecutionDetail:
    """单个有效券商订单（有成交）的聚合明细。"""

    order: OrderRecord
    parsed: ParsedCid
    fills: tuple[FillRecord, ...]
    filled_qty: Decimal
    notional: Decimal
    avg_price: Decimal
    recorded_commission: Decimal
    model_commission: Decimal
    zero_or_missing_commission: bool
    cross_day_fill: bool


@dataclass(frozen=True)
class GroupAnalysis:
    """同一业务信号组 (trade_date, strategy, symbol, side) 的偏差分析结果。"""

    trade_date: date
    strategy: str
    symbol: str
    side: Literal["BUY", "SELL"]
    day_kind: DayKind
    order_count: int
    filled_order_count: int
    max_attempt: int
    min_attempt: int
    attempt_gap: bool
    submission_bucket: Literal["single_attempt", "multi_attempt"]
    filled_qty: Decimal
    notional: Decimal
    avg_fill_price: Decimal
    first_ref_price: Decimal | None
    weighted_ref_price: Decimal | None
    open_price: Decimal | None
    price_quality: PriceQuality
    store_kind: str
    data_source: str
    # 统一以 open_price 为分母的严格可加偏差（bps，不利方向为正）
    d_total_bps: Decimal | None
    d_initial_bps: Decimal | None
    d_repricing_bps: Decimal | None
    d_execution_bps: Decimal | None
    d_model_bps: Decimal | None
    d_excess_bps: Decimal | None
    dollar_cost_vs_open: Decimal | None
    # 三套费用（美元）
    recorded_commission: Decimal
    orders_model_commission: Decimal
    single_model_commission: Decimal
    has_zero_or_missing_commission: bool
    has_cross_day_fill: bool


@dataclass
class IntegrityAudit:
    """数据质量与关联完整性审计（确保样本守恒与可追溯）。"""

    input_orders: int = 0
    input_fills: int = 0
    accepted_orders: int = 0
    unfilled_orders: int = 0
    excluded_orders: int = 0
    accepted_fills: int = 0
    excluded_fills: int = 0
    ambiguous_order_ids: int = 0
    orphan_fills: int = 0
    out_of_window_orders: int = 0
    out_of_window_fills: int = 0
    invalid_cid_orders: int = 0
    invalid_cid_fills: int = 0
    invalid_value_orders: int = 0
    invalid_value_fills: int = 0
    missing_fill_orders: int = 0
    symbol_side_mismatch_fills: int = 0
    qty_mismatch_orders: int = 0
    cross_day_fills: int = 0
    missing_open_groups: int = 0
    store_error_groups: int = 0
    store_conflict_groups: int = 0
    split_suspect_groups: int = 0
    zero_commission_orders: int = 0
    zero_commission_notional: Decimal = _ZERO


@dataclass(frozen=True)
class BucketSummary:
    """分组统计摘要（同时提供成交额加权主指标、等权均值、中位数与费用汇总）。"""

    label: str
    group_count: int
    price_valid_count: int
    decomp_valid_count: int
    notional: Decimal
    total_qty: Decimal
    vw_total_bps: Decimal | None
    vw_total_decomp_bps: Decimal | None
    eq_total_bps: Decimal | None
    med_total_bps: Decimal | None
    vw_initial_bps: Decimal | None
    vw_repricing_bps: Decimal | None
    vw_execution_bps: Decimal | None
    vw_model_bps: Decimal | None
    vw_excess_bps: Decimal | None
    dollar_cost_vs_open: Decimal | None
    recorded_commission: Decimal
    orders_model_commission: Decimal
    single_model_commission: Decimal
    nonzero_comm_groups: int
    nonzero_recorded_commission: Decimal
    nonzero_orders_model_commission: Decimal


@dataclass(frozen=True)
class DriftReport:
    """完整分析报告对象。"""

    mode: str
    start: date | None
    end: date | None
    generated_at_utc: datetime
    costs: CostModel
    audit: IntegrityAudit
    groups: tuple[GroupAnalysis, ...]
    overall: BucketSummary
    by_month: tuple[BucketSummary, ...]
    by_side: tuple[BucketSummary, ...]
    by_submission: tuple[BucketSummary, ...]
    by_day_kind: tuple[BucketSummary, ...]
    by_source: tuple[BucketSummary, ...]
    notes: tuple[str, ...] = field(default_factory=tuple)


def parse_client_order_id(cid: str) -> ParsedCid | None:
    """解析标准 client_order_id：YYYY-MM-DD-{strategy}-{symbol}-{BUY|SELL}-{attempt}。"""
    m = _CID_RE.match(cid)
    if not m:
        return None
    raw_d, strategy, symbol, raw_side, raw_attempt = m.groups()
    try:
        trade_date = date.fromisoformat(raw_d)
        attempt = int(raw_attempt)
    except ValueError:
        return None
    if attempt < 1 or not is_valid_symbol(symbol):
        return None
    side: Literal["BUY", "SELL"] = "BUY" if raw_side == "BUY" else "SELL"
    return ParsedCid(
        trade_date=trade_date,
        strategy=strategy,
        symbol=symbol,
        side=side,
        attempt=attempt,
    )


def _side_sign(side: Literal["BUY", "SELL"]) -> Decimal:
    return Decimal("1") if side == "BUY" else Decimal("-1")


def _to_side_enum(side: Literal["BUY", "SELL"]) -> Side:
    return Side.BUY if side == "BUY" else Side.SELL


def _is_finite_pos(val: Decimal | None) -> bool:
    return val is not None and val.is_finite() and val > _ZERO


def _is_finite_nonneg(val: Decimal | None) -> bool:
    return val is not None and val.is_finite() and val >= _ZERO


def _safe_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        out = float(val)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _sanitize_source(raw: Any) -> str:
    if raw is None or pd.isna(raw):
        return "unknown"
    text_val = str(raw).strip()
    return text_val if _SAFE_SOURCE_RE.fullmatch(text_val) else "unknown"


def classify_execution_day(
    trade_date: date,
    strategy: str,
    signals: Mapping[tuple[str, date], SignalRecord],
    calendar: TradingCalendar,
) -> DayKind:
    """按交易日历对齐执行日 D 与信号日 S1=prev(D)、S0=prev(S1)，区分调仓日类型。"""
    try:
        s1_date = calendar.previous_trading_day(trade_date)
        s0_date = calendar.previous_trading_day(s1_date)
    except ValueError:
        return "unknown"

    s1 = signals.get((strategy, s1_date))
    s0 = signals.get((strategy, s0_date))
    if s1 is None or s0 is None:
        return "unknown"

    # 1. 月度动量调仓日：优先看 detail.rebalance_day，回退看 XNYS 月末交易日
    is_month_end = calendar.is_month_end(s1_date)
    detail_reb = str(s1.detail.get("rebalance_day", "")) if isinstance(s1.detail, Mapping) else ""
    if is_month_end or detail_reb == s1_date.isoformat():
        return "monthly_rebalance"

    # 2. 组合策略细分：择时系数变化 vs V2 仓变化
    if isinstance(s1.detail, Mapping) and isinstance(s0.detail, Mapping):
        raw_t1 = s1.detail.get("timing_factor")
        raw_t0 = s0.detail.get("timing_factor")
        if raw_t1 is not None or raw_t0 is not None:
            t1 = _safe_float(raw_t1)
            t0 = _safe_float(raw_t0)
            if t1 is None or t0 is None:
                return "unknown"
            if abs(t1 - t0) > 1e-9:
                return "timing_shift"
        sl1 = s1.detail.get("sleeves")
        sl0 = s0.detail.get("sleeves")
        if isinstance(sl1, Mapping) and isinstance(sl0, Mapping):
            m1 = sl1.get("momentum")
            m0 = sl0.get("momentum")
            if m1 != m0:
                return "monthly_rebalance"
            sw1 = sl1.get("swing")
            sw0 = sl0.get("swing")
            if sw1 != sw0:
                return "swing_adjust"
            return "no_signal_change"

    # 3. 通用回退：比较 target_weights 是否变化（带有限性防御）
    keys = set(s1.target_weights) | set(s0.target_weights)
    changed = False
    for k in keys:
        w1 = _safe_float(s1.target_weights.get(k, 0.0))
        w0 = _safe_float(s0.target_weights.get(k, 0.0))
        if w1 is None or w0 is None:
            return "unknown"
        if abs(w1 - w0) > 1e-6:
            changed = True
    return "swing_adjust" if changed else "no_signal_change"


class DualStoreOpenProvider:
    """只读读取主 store 与候选池 store 的当日开盘价与来源，隔离单源异常并检测冲突。"""

    def __init__(self, primary: ParquetStore, universe: ParquetStore | None = None) -> None:
        self._primary = primary
        self._universe = universe
        self._bar_cache: dict[tuple[str, str], pd.DataFrame | None] = {}
        self._src_cache: dict[tuple[str, str], pd.DataFrame | None] = {}

    def _read_one(
        self, kind: str, store: ParquetStore, symbol: str, day: date
    ) -> tuple[Decimal | None, str, Literal["ok", "missing", "error"]]:
        if not is_valid_symbol(symbol):
            return None, "error", "error"
        key = (kind, symbol)
        if key not in self._bar_cache:
            try:
                bars = store.read_bars(symbol)
                info = store.ingestion_info(symbol)
            except Exception:
                self._bar_cache[key] = None
                self._src_cache[key] = None
            else:
                self._bar_cache[key] = bars
                self._src_cache[key] = info

        bars_cached = self._bar_cache[key]
        info_cached = self._src_cache[key]
        if bars_cached is None or info_cached is None:
            return None, "error", "error"

        ts = pd.Timestamp(day)
        if bars_cached.empty or ts not in bars_cached.index:
            return None, "missing", "missing"
        raw_open = bars_cached.loc[ts, "open"]
        if isinstance(raw_open, pd.Series):
            raw_open = raw_open.iloc[-1]
        if pd.isna(raw_open):
            return None, "error", "error"
        try:
            open_val = Decimal(str(raw_open))
        except (InvalidOperation, ValueError):
            return None, "error", "error"
        if not open_val.is_finite() or open_val <= _ZERO:
            return None, "error", "error"

        src = "unknown"
        if not info_cached.empty and ts in info_cached.index:
            raw_src = info_cached.loc[ts, "source"]
            if isinstance(raw_src, pd.Series):
                raw_src = raw_src.iloc[-1]
            src = _sanitize_source(raw_src)
        return open_val, src, "ok"

    def lookup(self, symbol: str, day: date) -> OpenBarLookup:
        p_open, p_src, p_state = self._read_one("primary", self._primary, symbol, day)
        u_open: Decimal | None = None
        u_src = "missing"
        u_state: Literal["ok", "missing", "error"] = "missing"
        if self._universe is not None:
            u_open, u_src, u_state = self._read_one("universe", self._universe, symbol, day)

        if p_state == "ok" and u_state == "ok" and p_open is not None and u_open is not None:
            rel_diff = abs(p_open - u_open) / p_open
            if rel_diff > _STORE_OPEN_CONFLICT_TOL:
                return OpenBarLookup(
                    open_price=None,
                    store_kind="conflict",
                    source="conflict",
                    quality="store_open_conflict",
                )
            return OpenBarLookup(
                open_price=p_open,
                store_kind="primary",
                source=p_src,
                quality="ok",
            )
        if p_state == "ok" and p_open is not None:
            return OpenBarLookup(
                open_price=p_open,
                store_kind="primary",
                source=p_src,
                quality="ok",
            )
        if u_state == "ok" and u_open is not None:
            return OpenBarLookup(
                open_price=u_open,
                store_kind="universe",
                source=u_src,
                quality="ok",
            )
        if p_state == "error" or u_state == "error":
            return OpenBarLookup(
                open_price=None,
                store_kind="error",
                source="error",
                quality="store_read_error",
            )
        return OpenBarLookup(
            open_price=None,
            store_kind="missing",
            source="missing",
            quality="missing_open",
        )


def _check_split_suspect(
    open_price: Decimal,
    avg_fill_price: Decimal,
    first_ref_price: Decimal | None,
) -> bool:
    """检测历史拆股调整口径不一致（单日开盘与成交/参考价极端偏离）。"""
    if open_price <= _ZERO:
        return True
    if abs(avg_fill_price - open_price) / open_price > _SPLIT_SUSPECT_THRESHOLD:
        return True
    return (
        first_ref_price is not None
        and abs(first_ref_price - open_price) / open_price > _SPLIT_SUSPECT_THRESHOLD
    )


def _summarize_bucket(label: str, rows: Sequence[GroupAnalysis]) -> BucketSummary:
    notional = sum((r.notional for r in rows), _ZERO)
    total_qty = sum((r.filled_qty for r in rows), _ZERO)
    price_rows = [r for r in rows if r.d_total_bps is not None and r.open_price is not None]
    decomp_rows = [
        r
        for r in price_rows
        if r.d_initial_bps is not None
        and r.d_repricing_bps is not None
        and r.d_execution_bps is not None
    ]

    def _vw(
        items: Sequence[GroupAnalysis],
        getter: Callable[[GroupAnalysis], Decimal | None],
    ) -> Decimal | None:
        num = _ZERO
        den = _ZERO
        for item in items:
            v = getter(item)
            if v is not None:
                num += v * item.notional
                den += item.notional
        return (num / den) if den > _ZERO else None

    def _eq(
        items: Sequence[GroupAnalysis],
        getter: Callable[[GroupAnalysis], Decimal | None],
    ) -> Decimal | None:
        vals = [v for item in items if (v := getter(item)) is not None]
        if not vals:
            return None
        return sum(vals, _ZERO) / Decimal(len(vals))

    def _med(
        items: Sequence[GroupAnalysis],
        getter: Callable[[GroupAnalysis], Decimal | None],
    ) -> Decimal | None:
        vals = [v for item in items if (v := getter(item)) is not None]
        if not vals:
            return None
        return Decimal(str(statistics.median(vals)))

    nonzero_rows = [r for r in rows if not r.has_zero_or_missing_commission]
    dollar_cost = (
        sum(
            (r.dollar_cost_vs_open for r in price_rows if r.dollar_cost_vs_open is not None),
            _ZERO,
        )
        if price_rows
        else None
    )
    return BucketSummary(
        label=label,
        group_count=len(rows),
        price_valid_count=len(price_rows),
        decomp_valid_count=len(decomp_rows),
        notional=notional,
        total_qty=total_qty,
        vw_total_bps=_vw(price_rows, lambda r: r.d_total_bps),
        vw_total_decomp_bps=_vw(decomp_rows, lambda r: r.d_total_bps),
        eq_total_bps=_eq(price_rows, lambda r: r.d_total_bps),
        med_total_bps=_med(price_rows, lambda r: r.d_total_bps),
        vw_initial_bps=_vw(decomp_rows, lambda r: r.d_initial_bps),
        vw_repricing_bps=_vw(decomp_rows, lambda r: r.d_repricing_bps),
        vw_execution_bps=_vw(decomp_rows, lambda r: r.d_execution_bps),
        vw_model_bps=_vw(price_rows, lambda r: r.d_model_bps),
        vw_excess_bps=_vw(price_rows, lambda r: r.d_excess_bps),
        dollar_cost_vs_open=dollar_cost,
        recorded_commission=sum((r.recorded_commission for r in rows), _ZERO),
        orders_model_commission=sum((r.orders_model_commission for r in rows), _ZERO),
        single_model_commission=sum((r.single_model_commission for r in rows), _ZERO),
        nonzero_comm_groups=len(nonzero_rows),
        nonzero_recorded_commission=sum((r.recorded_commission for r in nonzero_rows), _ZERO),
        nonzero_orders_model_commission=sum(
            (r.orders_model_commission for r in nonzero_rows), _ZERO
        ),
    )


def analyze_drift(
    *,
    mode: str,
    orders: Sequence[OrderRecord],
    fills: Sequence[FillRecord],
    signals: Sequence[SignalRecord],
    open_lookup: Callable[[str, date], OpenBarLookup],
    costs: CostModel,
    calendar: TradingCalendar,
    start: date | None = None,
    end: date | None = None,
    now_utc: datetime | None = None,
) -> DriftReport:
    """核心纯计算入口：全局归属校验 -> 窗口筛选 -> 业务分组 -> 三段偏差拆解与三套费用统计。"""
    audit = IntegrityAudit(input_orders=len(orders), input_fills=len(fills))

    # 1. 模式隔离
    mode_orders = [o for o in orders if o.mode == mode]
    mode_fills = [f for f in fills if f.mode == mode]
    audit.excluded_orders += len(orders) - len(mode_orders)
    audit.excluded_fills += len(fills) - len(mode_fills)

    # 2. 先对同 mode 全部订单建立全局 broker_order_id 唯一性索引（避免窗口过滤掩盖歧义）
    global_orders_by_bid: dict[str, list[OrderRecord]] = defaultdict(list)
    for o in mode_orders:
        if o.broker_order_id:
            global_orders_by_bid[o.broker_order_id].append(o)

    ambiguous_bids: set[str] = {bid for bid, grp in global_orders_by_bid.items() if len(grp) > 1}
    audit.ambiguous_order_ids = len(ambiguous_bids)
    unique_global_by_bid: dict[str, OrderRecord] = {
        bid: grp[0] for bid, grp in global_orders_by_bid.items() if len(grp) == 1
    }

    # 3. 逐单分类（每张订单严格归入一个互斥状态：eligible / excluded）
    parsed_by_order_id: dict[int, ParsedCid] = {}
    order_exclusion_reason: dict[int, str] = {}
    eligible_orders: list[OrderRecord] = []

    for o in mode_orders:
        if o.broker_order_id and o.broker_order_id in ambiguous_bids:
            order_exclusion_reason[o.id] = "ambiguous"
            audit.excluded_orders += 1
            continue
        if not _is_finite_pos(o.qty) or not _is_finite_nonneg(o.filled_qty):
            order_exclusion_reason[o.id] = "invalid_value"
            audit.invalid_value_orders += 1
            audit.excluded_orders += 1
            continue
        if o.reference_price is not None and not o.reference_price.is_finite():
            order_exclusion_reason[o.id] = "invalid_value"
            audit.invalid_value_orders += 1
            audit.excluded_orders += 1
            continue
        parsed = parse_client_order_id(o.client_order_id)
        if parsed is None or parsed.symbol != o.symbol or parsed.side != o.side:
            order_exclusion_reason[o.id] = "invalid_cid"
            audit.invalid_cid_orders += 1
            audit.excluded_orders += 1
            continue
        if (start is not None and parsed.trade_date < start) or (
            end is not None and parsed.trade_date > end
        ):
            order_exclusion_reason[o.id] = "out_of_window"
            audit.out_of_window_orders += 1
            audit.excluded_orders += 1
            continue
        parsed_by_order_id[o.id] = parsed
        eligible_orders.append(o)

    # 4. 按全局归属关联 fills（严格区分真 orphan 与窗口外/非法 CID/歧义订单关联成交）
    fills_by_order_id: dict[int, list[FillRecord]] = defaultdict(list)
    seen_fill_ids: set[int] = set()
    for f in mode_fills:
        if f.id in seen_fill_ids:
            audit.excluded_fills += 1
            continue
        seen_fill_ids.add(f.id)

        if f.broker_order_id in ambiguous_bids:
            audit.excluded_fills += 1
            continue
        owner = unique_global_by_bid.get(f.broker_order_id)
        if owner is None:
            audit.orphan_fills += 1
            audit.excluded_fills += 1
            continue
        reason = order_exclusion_reason.get(owner.id)
        if reason is not None:
            if reason == "out_of_window":
                audit.out_of_window_fills += 1
            elif reason == "invalid_cid":
                audit.invalid_cid_fills += 1
            audit.excluded_fills += 1
            continue
        if f.symbol != owner.symbol or f.side != owner.side:
            audit.symbol_side_mismatch_fills += 1
            audit.excluded_fills += 1
            continue
        if (
            not _is_finite_pos(f.qty)
            or not _is_finite_pos(f.price)
            or not _is_finite_nonneg(f.commission)
        ):
            audit.invalid_value_fills += 1
            audit.excluded_fills += 1
            continue
        fills_by_order_id[owner.id].append(f)

    # 5. 构建订单级成交（隔离缺成交/数量异常/模型费用不可算订单）
    signal_map: dict[tuple[str, date], SignalRecord] = {
        (s.strategy, s.signal_date): s for s in signals
    }
    GroupKey = tuple[date, str, str, Literal["BUY", "SELL"]]
    all_orders_by_group: dict[GroupKey, list[tuple[OrderRecord, ParsedCid]]] = defaultdict(list)
    exec_orders_by_group: dict[GroupKey, list[OrderExecutionDetail]] = defaultdict(list)

    for o in eligible_orders:
        parsed = parsed_by_order_id[o.id]
        gkey: GroupKey = (parsed.trade_date, parsed.strategy, parsed.symbol, parsed.side)
        order_fills = fills_by_order_id.get(o.id, [])

        if not order_fills:
            # 若订单已记录成交数量或已处于部分/全部成交态，但无 fills 行，归为缺成交隔离
            if o.filled_qty > _ZERO or o.status in ("PARTIALLY_FILLED", "FILLED"):
                audit.missing_fill_orders += 1
                audit.excluded_orders += 1
            else:
                all_orders_by_group[gkey].append((o, parsed))
                audit.unfilled_orders += 1
            continue

        qty_sum = sum((f.qty for f in order_fills), _ZERO)
        notional_sum = sum((f.qty * f.price for f in order_fills), _ZERO)
        if qty_sum <= _ZERO or notional_sum <= _ZERO:
            audit.invalid_value_orders += 1
            audit.excluded_orders += 1
            audit.excluded_fills += len(order_fills)
            continue

        # 数量一致性校验：必须与订单 filled_qty 匹配且不得超量成交
        if abs(qty_sum - o.filled_qty) > _QTY_TOL or qty_sum > o.qty + _QTY_TOL:
            audit.qty_mismatch_orders += 1
            audit.excluded_orders += 1
            audit.excluded_fills += len(order_fills)
            continue

        try:
            model_comm = costs.commission(qty_sum, notional_sum)
        except ValueError:
            audit.invalid_value_orders += 1
            audit.excluded_orders += 1
            audit.excluded_fills += len(order_fills)
            continue

        all_orders_by_group[gkey].append((o, parsed))
        audit.accepted_orders += 1
        audit.accepted_fills += len(order_fills)
        avg_px = notional_sum / qty_sum
        comm_sum = sum((f.commission for f in order_fills), _ZERO)

        cross_day = any(f.filled_at.astimezone(ET).date() != parsed.trade_date for f in order_fills)
        if cross_day:
            audit.cross_day_fills += sum(
                1 for f in order_fills if f.filled_at.astimezone(ET).date() != parsed.trade_date
            )

        zero_comm = comm_sum == _ZERO
        if zero_comm:
            audit.zero_commission_orders += 1
            audit.zero_commission_notional += notional_sum

        exec_orders_by_group[gkey].append(
            OrderExecutionDetail(
                order=o,
                parsed=parsed,
                fills=tuple(order_fills),
                filled_qty=qty_sum,
                notional=notional_sum,
                avg_price=avg_px,
                recorded_commission=comm_sum,
                model_commission=model_comm,
                zero_or_missing_commission=zero_comm,
                cross_day_fill=cross_day,
            )
        )

    # 6. 逐组计算三段严格可加偏差与三套费用
    groups: list[GroupAnalysis] = []
    for gkey in sorted(exec_orders_by_group):
        trade_date, strategy, symbol, side = gkey
        exec_list = sorted(exec_orders_by_group[gkey], key=lambda x: x.parsed.attempt)
        all_group_orders = sorted(all_orders_by_group[gkey], key=lambda x: x[1].attempt)

        attempts = [p.attempt for _, p in all_group_orders]
        min_attempt = min(attempts)
        max_attempt = max(attempts)
        attempt_gap = sorted(attempts) != list(range(1, len(attempts) + 1))

        filled_qty = sum((e.filled_qty for e in exec_list), _ZERO)
        notional = sum((e.notional for e in exec_list), _ZERO)
        avg_fill_px = notional / filled_qty

        # 首单参考价：仅当 attempt==1 存在且有正 reference_price 时取用（不拿后续单冒充）
        first_ref: Decimal | None = None
        for ord_row, p in all_group_orders:
            if p.attempt == 1:
                if _is_finite_pos(ord_row.reference_price):
                    first_ref = ord_row.reference_price
                break

        # 成交量加权参考价：仅当每张有成交的子单均有正 reference_price 时计算
        weighted_ref: Decimal | None = None
        if all(_is_finite_pos(e.order.reference_price) for e in exec_list):
            ref_num = sum(
                (
                    e.filled_qty * e.order.reference_price
                    for e in exec_list
                    if e.order.reference_price is not None
                ),
                _ZERO,
            )
            weighted_ref = ref_num / filled_qty

        bar_info = open_lookup(symbol, trade_date)
        open_px = bar_info.open_price
        quality: PriceQuality = bar_info.quality

        if quality == "missing_open":
            audit.missing_open_groups += 1
        elif quality == "store_read_error":
            audit.store_error_groups += 1
        elif quality == "store_open_conflict":
            audit.store_conflict_groups += 1
        elif open_px is not None and _check_split_suspect(open_px, avg_fill_px, first_ref):
            quality = "split_or_adjustment_suspect"
            open_px = None
            audit.split_suspect_groups += 1

        sign = _side_sign(side)
        d_total: Decimal | None = None
        d_initial: Decimal | None = None
        d_repricing: Decimal | None = None
        d_execution: Decimal | None = None
        d_model: Decimal | None = None
        d_excess: Decimal | None = None
        dollar_cost: Decimal | None = None

        if quality == "ok" and open_px is not None:
            d_total = _BPS * sign * (avg_fill_px - open_px) / open_px
            model_px = costs.exec_price(open_px, _to_side_enum(side))
            d_model = _BPS * sign * (model_px - open_px) / open_px
            d_excess = d_total - d_model
            dollar_cost = sign * (avg_fill_px - open_px) * filled_qty
            if first_ref is not None and weighted_ref is not None:
                d_initial = _BPS * sign * (first_ref - open_px) / open_px
                d_repricing = _BPS * sign * (weighted_ref - first_ref) / open_px
                # 用残差定义最后一段，消除循环小数除法导致的 1E-24 级舍入差异，确保恒等式严格成立
                d_execution = d_total - d_initial - d_repricing

        recorded_comm = sum((e.recorded_commission for e in exec_list), _ZERO)
        orders_model_comm = sum((e.model_commission for e in exec_list), _ZERO)
        single_model_comm = costs.commission(filled_qty, notional)

        day_kind = classify_execution_day(trade_date, strategy, signal_map, calendar)
        groups.append(
            GroupAnalysis(
                trade_date=trade_date,
                strategy=strategy,
                symbol=symbol,
                side=side,
                day_kind=day_kind,
                order_count=len(all_group_orders),
                filled_order_count=len(exec_list),
                max_attempt=max_attempt,
                min_attempt=min_attempt,
                attempt_gap=attempt_gap,
                submission_bucket="single_attempt" if max_attempt == 1 else "multi_attempt",
                filled_qty=filled_qty,
                notional=notional,
                avg_fill_price=avg_fill_px,
                first_ref_price=first_ref,
                weighted_ref_price=weighted_ref,
                open_price=open_px,
                price_quality=quality,
                store_kind=bar_info.store_kind,
                data_source=bar_info.source,
                d_total_bps=d_total,
                d_initial_bps=d_initial,
                d_repricing_bps=d_repricing,
                d_execution_bps=d_execution,
                d_model_bps=d_model,
                d_excess_bps=d_excess,
                dollar_cost_vs_open=dollar_cost,
                recorded_commission=recorded_comm,
                orders_model_commission=orders_model_comm,
                single_model_commission=single_model_comm,
                has_zero_or_missing_commission=any(e.zero_or_missing_commission for e in exec_list),
                has_cross_day_fill=any(e.cross_day_fill for e in exec_list),
            )
        )

    def _group_by(key_fn: Callable[[GroupAnalysis], str]) -> tuple[BucketSummary, ...]:
        buckets: dict[str, list[GroupAnalysis]] = defaultdict(list)
        for g in groups:
            buckets[key_fn(g)].append(g)
        return tuple(_summarize_bucket(k, buckets[k]) for k in sorted(buckets))

    notes: list[str] = [
        "本报告覆盖层级 A/B（模拟盘执行成本与回测滑点/费用假设偏差），"
        "不含独立回测净值与持仓路径对照（层级 C/D）。",
        "ParquetStore 日线 open 为拆股调整后、不含分红口径；"
        "若发生极端偏离（>30%）将标记 split_or_adjustment_suspect 并排除出价格主统计。",
        "数据库中 fills.commission=0 无法区分真实免佣与券商未返回佣金，"
        "已单列 zero_or_missing 占比及排除零值后的敏感性对照。",
        "signals 表存在重跑覆盖机制，历史信号权重不保证 100% 为当日执行瞬间的快照。",
        "fills.filled_at 来源于执行器写库时的订单更新时间，跨日标记仅反映落库日期与执行日差异。",
    ]

    return DriftReport(
        mode=mode,
        start=start,
        end=end,
        generated_at_utc=now_utc or datetime.now(UTC),
        costs=costs,
        audit=audit,
        groups=tuple(groups),
        overall=_summarize_bucket("overall", groups),
        by_month=_group_by(lambda g: g.trade_date.strftime("%Y-%m")),
        by_side=_group_by(lambda g: g.side),
        by_submission=_group_by(lambda g: g.submission_bucket),
        by_day_kind=_group_by(lambda g: g.day_kind),
        by_source=_group_by(lambda g: f"{g.store_kind}:{g.data_source}"),
        notes=tuple(notes),
    )


def _fmt_bps(val: Decimal | None) -> str:
    return "N/A" if val is None else f"{val:+.2f}"


def _fmt_usd(val: Decimal | None) -> str:
    return "N/A" if val is None else f"${val:,.2f}"


def _render_bucket_table(title: str, rows: Sequence[BucketSummary]) -> list[str]:
    header = (
        "| 分组 | 组数(价效/拆解) | 成交额 | 金额加权总偏(bps) | 等权/中位(bps) "
        "| 拆解同口径总/等/重/滑(bps) | 模型/超额(bps) | 相对开盘成本 | 实录/订单模型/单次模型 |"
    )
    lines = [
        f"## {title}",
        "",
        header,
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    if not rows:
        lines.append(
            "| （无有效成交样本） | 0 | $0.00 | N/A | N/A | N/A | N/A "
            "| N/A | $0.00 / $0.00 / $0.00 |"
        )
        lines.append("")
        return lines
    for r in rows:
        decomp = (
            f"{_fmt_bps(r.vw_total_decomp_bps)} / {_fmt_bps(r.vw_initial_bps)} / "
            f"{_fmt_bps(r.vw_repricing_bps)} / {_fmt_bps(r.vw_execution_bps)}"
        )
        eq_med = f"{_fmt_bps(r.eq_total_bps)} / {_fmt_bps(r.med_total_bps)}"
        mod_exc = f"{_fmt_bps(r.vw_model_bps)} / {_fmt_bps(r.vw_excess_bps)}"
        fees = (
            f"{_fmt_usd(r.recorded_commission)} / "
            f"{_fmt_usd(r.orders_model_commission)} / "
            f"{_fmt_usd(r.single_model_commission)}"
        )
        lines.append(
            f"| `{r.label}` | {r.group_count} ({r.price_valid_count}/{r.decomp_valid_count}) | "
            f"{_fmt_usd(r.notional)} | {_fmt_bps(r.vw_total_bps)} | {eq_med} | "
            f"{decomp} | {mod_exc} | {_fmt_usd(r.dollar_cost_vs_open)} | {fees} |"
        )
    lines.append("")
    return lines


def render_markdown(report: DriftReport) -> str:
    """将分析报告渲染为可复核的 Markdown 文本（不含任何敏感字段）。"""
    a = report.audit
    ov = report.overall
    start_s = report.start.isoformat() if report.start else "earliest"
    end_s = report.end.isoformat() if report.end else "latest"
    span = f"{start_s} ~ {end_s}"
    c = report.costs
    lines: list[str] = [
        "# 模拟盘执行成本与回测滑点/费用假设偏差分析（#112）",
        "",
        f"- **生成时间（UTC）**：{report.generated_at_utc.strftime('%Y-%m-%d %H:%M:%S UTC')}",
        f"- **模式与区间**：`mode={report.mode}`，区间 `{span}`",
        (
            f"- **回测模型基准**：滑点 `{c.slippage * _BPS:.2f} bps`"
            f"（按 `CostModel.exec_price` 舍入），佣金 `${c.commission_per_share}/股` "
            f"+ 平台费 `${c.platform_per_share}/股`"
            f"（最低 `${c.platform_min}`，单项上限 `{c.max_fee_pct}`）"
        ),
        "",
        "## 数据质量与样本守恒审计",
        "",
        (
            f"- 订单守恒：输入 `{a.input_orders}` = 有效成交订单 `{a.accepted_orders}` "
            f"+ 未成交订单 `{a.unfilled_orders}` + 隔离/窗口外订单 `{a.excluded_orders}`"
        ),
        (
            f"- 成交守恒：输入 `{a.input_fills}` = 有效关联成交 `{a.accepted_fills}` "
            f"+ 隔离/窗口外成交 `{a.excluded_fills}`"
        ),
        (f"- 窗口外过滤：订单 `{a.out_of_window_orders}`、成交 `{a.out_of_window_fills}`"),
        (
            f"- 异常隔离明细：歧义 broker_order_id `{a.ambiguous_order_ids}`、"
            f"孤立成交 `{a.orphan_fills}`、"
            f"非法 CID 订单/成交 `{a.invalid_cid_orders}`/`{a.invalid_cid_fills}`、"
            f"非法数值订单/成交 `{a.invalid_value_orders}`/`{a.invalid_value_fills}`、"
            f"缺成交记录订单 `{a.missing_fill_orders}`、"
            f"标的/方向不符成交 `{a.symbol_side_mismatch_fills}`、"
            f"数量异常隔离订单 `{a.qty_mismatch_orders}`、跨日成交 `{a.cross_day_fills}`"
        ),
        (
            f"- 行情质量明细：缺开盘价组 `{a.missing_open_groups}`、"
            f"读取异常组 `{a.store_error_groups}`、"
            f"双 store 冲突组 `{a.store_conflict_groups}`、"
            f"疑似拆股口径偏离组 `{a.split_suspect_groups}`"
        ),
        (
            f"- 零/缺失费用明细：`zero_or_missing` 订单 `{a.zero_commission_orders}` 笔"
            f"（对应成交额 `{_fmt_usd(a.zero_commission_notional)}`）；"
            f"排除零费用组后的费用对比：实录 `{_fmt_usd(ov.nonzero_recorded_commission)}` "
            f"vs 订单模型 `{_fmt_usd(ov.nonzero_orders_model_commission)}` "
            f"（有效组数 `{ov.nonzero_comm_groups}/{ov.group_count}`）"
        ),
        "",
    ]

    lines.extend(_render_bucket_table("整体汇总", [ov]))
    lines.extend(_render_bucket_table("按月汇总", report.by_month))
    lines.extend(_render_bucket_table("按买卖方向", report.by_side))
    lines.extend(_render_bucket_table("按提交次数（单次 vs 多次提交）", report.by_submission))
    lines.extend(
        _render_bucket_table("按交易日类型（按 XNYS 前一交易日信号对齐）", report.by_day_kind)
    )
    lines.extend(_render_bucket_table("按行情存储与数据源", report.by_source))

    # 结论摘要（严格区分无样本 / 无有效价格样本 / 超阈值 / 阈值内）
    lines.append("## 初步结论与校准提示")
    lines.append("")
    if ov.group_count == 0:
        lines.append("- 当前筛选区间内无有效模拟盘成交样本。")
    else:
        fee_struct = ov.orders_model_commission - ov.single_model_commission
        fee_resid = ov.recorded_commission - ov.orders_model_commission
        lines.append(
            f"- **价格偏差**：成交额加权总偏差 `{_fmt_bps(ov.vw_total_bps)} bps`"
            f"（相对模型超额 `{_fmt_bps(ov.vw_excess_bps)} bps`，"
            f"总计 `{_fmt_usd(ov.dollar_cost_vs_open)}`）。"
        )
        lines.append(
            f"- **费用拆解**：实录费用 `{_fmt_usd(ov.recorded_commission)}`，"
            f"按实际订单拆分模型费用 `{_fmt_usd(ov.orders_model_commission)}`"
            f"（拆分结构成本 `{_fmt_usd(fee_struct)}`，模型残差 `{_fmt_usd(fee_resid)}`）。"
        )
        if ov.price_valid_count == 0 or ov.vw_excess_bps is None:
            lines.append(
                "- **提示**：当前无有效价格样本（行情缺失、冲突或疑似拆股隔离），"
                "无法评估回测滑点假设是否需要校准。"
            )
        elif abs(ov.vw_excess_bps) > Decimal("10"):
            lines.append(
                "- **提示**：金额加权超额价格偏差绝对值超过 `10 bps`，"
                "建议结合等待偏差与重定价偏差评估是否上调回测滑点假设。"
            )
        else:
            lines.append(
                "- **提示**：金额加权超额价格偏差在 `±10 bps` 以内，"
                "暂无需立即修改回测滑点假设，继续按月观察。"
            )
    lines.append("")
    lines.append("## 口径说明与局限")
    lines.append("")
    for n in report.notes:
        lines.append(f"- {n}")
    lines.append("")
    return "\n".join(lines)


def load_readonly_records(
    engine: Engine,
    mode: str,
    start: date | None,
    end: date | None,
    calendar: TradingCalendar,
) -> tuple[list[OrderRecord], list[FillRecord], list[SignalRecord]]:
    """通过最小列投影与只读事务加载数据（PostgreSQL 校验 transaction_read_only=on）。"""
    exec_opts: dict[str, Any] = {}
    if engine.dialect.name == "postgresql":
        exec_opts = {"isolation_level": "REPEATABLE READ", "postgresql_readonly": True}

    with (
        engine.connect().execution_options(**exec_opts) as conn,
        Session(bind=conn, autoflush=False, expire_on_commit=False) as s,
    ):
        if engine.dialect.name == "postgresql":
            ro_state = conn.execute(text("SHOW transaction_read_only")).scalar()
            if str(ro_state).lower() != "on":
                raise RuntimeError("数据库事务未处于只读模式，拒绝查询")

        order_stmt = (
            select(
                Order.id,
                Order.client_order_id,
                Order.broker_order_id,
                Order.mode,
                Order.symbol,
                Order.side,
                Order.qty,
                Order.reference_price,
                Order.status,
                Order.filled_qty,
                Order.created_at,
            )
            .where(Order.mode == mode)
            .order_by(Order.id)
        )
        fill_stmt = (
            select(
                Fill.id,
                Fill.broker_order_id,
                Fill.mode,
                Fill.symbol,
                Fill.side,
                Fill.qty,
                Fill.price,
                Fill.commission,
                Fill.filled_at,
            )
            .where(Fill.mode == mode)
            .order_by(Fill.id)
        )
        sig_stmt = select(
            Signal.strategy,
            Signal.signal_date,
            Signal.data_as_of,
            Signal.target_weights,
            Signal.detail,
        ).where(Signal.mode == mode)
        if start is not None:
            try:
                sig_start = calendar.previous_trading_day(calendar.previous_trading_day(start))
            except ValueError:
                sig_start = start
            sig_stmt = sig_stmt.where(Signal.signal_date >= sig_start)
        if end is not None:
            sig_stmt = sig_stmt.where(Signal.signal_date <= end)
        sig_stmt = sig_stmt.order_by(Signal.signal_date)

        order_rows = [
            OrderRecord(
                id=row.id,
                client_order_id=row.client_order_id,
                broker_order_id=row.broker_order_id,
                mode=row.mode,
                symbol=row.symbol,
                side="BUY" if row.side == "BUY" else "SELL",
                qty=Decimal(row.qty),
                reference_price=(
                    Decimal(row.reference_price) if row.reference_price is not None else None
                ),
                status=row.status,
                filled_qty=Decimal(row.filled_qty),
                created_at=row.created_at,
            )
            for row in s.execute(order_stmt).all()
        ]
        fill_rows = [
            FillRecord(
                id=row.id,
                broker_order_id=row.broker_order_id,
                mode=row.mode,
                symbol=row.symbol,
                side="BUY" if row.side == "BUY" else "SELL",
                qty=Decimal(row.qty),
                price=Decimal(row.price),
                commission=Decimal(row.commission),
                filled_at=row.filled_at,
            )
            for row in s.execute(fill_stmt).all()
        ]
        signal_rows = [
            SignalRecord(
                strategy=row.strategy,
                signal_date=row.signal_date,
                data_as_of=row.data_as_of,
                target_weights=dict(row.target_weights),
                detail=dict(row.detail) if isinstance(row.detail, Mapping) else None,
            )
            for row in s.execute(sig_stmt).all()
        ]
    return order_rows, fill_rows, signal_rows


def write_report_exclusive(path: Path, content: str) -> None:
    """独占写入新报告文件，拒绝覆盖已有文件或符号链接。"""
    if path.is_symlink() or path.exists():
        raise FileExistsError(f"目标文件已存在或为符号链接，拒绝覆盖：{path.name}")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as fh:
        fh.write(content)


def _parse_date(raw: str) -> date:
    try:
        return date.fromisoformat(raw)
    except ValueError as e:
        raise argparse.ArgumentTypeError(f"非法日期格式（需 YYYY-MM-DD）：{raw!r}") from e


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Issue #112：模拟盘执行成本与回测滑点/费用假设偏差分析（纯只读）",
        allow_abbrev=False,
    )
    p.add_argument(
        "--mode",
        choices=("paper",),
        default="paper",
        help="交易模式（本期仅允许 paper）",
    )
    p.add_argument("--start", type=_parse_date, default=None, help="起始执行日（YYYY-MM-DD）")
    p.add_argument("--end", type=_parse_date, default=None, help="结束执行日（YYYY-MM-DD）")
    p.add_argument(
        "--out", type=Path, default=None, help="可选输出 Markdown 报告路径（不覆盖已有文件）"
    )
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.start is not None and args.end is not None and args.start > args.end:
        print("参数错误：--start 不得晚于 --end", file=sys.stderr)
        return 2

    if args.out is not None and (args.out.is_symlink() or args.out.exists()):
        print(f"安全阻断：目标文件已存在或为符号链接，拒绝覆盖：{args.out.name}", file=sys.stderr)
        return 2

    settings = load_settings()
    if settings.trading_mode != args.mode:
        print(
            f"安全阻断：TRADING_MODE={settings.trading_mode!r} 与 --mode={args.mode!r} 不一致",
            file=sys.stderr,
        )
        return 2
    if settings.database_url is None:
        print("配置错误：未配置 QUANT_DATABASE_URL", file=sys.stderr)
        return 2

    cal = get_calendar()
    costs = CostModel.from_settings(settings.costs)
    engine = create_engine(settings.database_url.get_secret_value(), future=True)
    try:
        orders, fills, signals = load_readonly_records(engine, args.mode, args.start, args.end, cal)
    except Exception as exc:
        print(f"数据库只读查询失败：{type(exc).__name__}", file=sys.stderr)
        return 2
    finally:
        engine.dispose()

    open_provider = DualStoreOpenProvider(
        ParquetStore(settings.data_dir),
        universe_store(settings.data_dir),
    )
    report = analyze_drift(
        mode=args.mode,
        orders=orders,
        fills=fills,
        signals=signals,
        open_lookup=open_provider.lookup,
        costs=costs,
        calendar=cal,
        start=args.start,
        end=args.end,
    )
    md = render_markdown(report)
    if args.out is not None:
        try:
            write_report_exclusive(args.out, md)
        except FileExistsError as exc:
            print(f"安全阻断：{exc}", file=sys.stderr)
            return 2
    else:
        print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
