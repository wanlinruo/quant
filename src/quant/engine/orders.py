"""目标仓位 → 订单（PROJECT_PLAN 6.3）。纯函数，回测与 Phase 4/5 的 Executor 共用。

1. 目标股数 = floor(净值 × 目标权重 × (1 − 现金缓冲) / 价格)（整股或按 qty_scale 碎股向下取整）
2. 与当前持仓做差得到买卖数量；先卖后买
3. 调整金额 < min_trade_usd，或当前权重与有效目标权重（目标权重 × (1 − 现金缓冲)）
   相差 < min_weight_diff 时跳过；
   但清仓（目标为 0）总是执行，避免残留碎仓；新开仓（当前为 0）不受 min_weight_diff 限制
4. 买单受可用资金约束：现有现金 + 预计卖出所得，按 价格 × (1 + price_margin) + 估算费用 截断并扣减

面板的“下次调仓预览”在 quant.api.analytics.preview_orders 复刻了 1–3 条（面板不得导入本模块），
修改上述规则时两边同步。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal

from quant.broker.sim import CostModel
from quant.core.models import (
    MAX_SHARE_SCALE,
    FractionalSupport,
    Side,
    check_shares,
    format_qty,
)

log = logging.getLogger(__name__)
_ONE = Decimal(1)
_ZERO = Decimal(0)


class FractionalCapabilityError(ValueError):
    """开启碎股时标的能力未知或未提供能力快照。"""


class UnsupportedFractionalPositionError(ValueError):
    """不支持碎股的标的（或整股模式）存在非整数存量持仓，禁止自动减仓或清仓。"""


class InsufficientSalableError(ValueError):
    """计划卖出数量超过券商返回的可卖数量 salable_qty。"""


@dataclass(frozen=True)
class PlannedOrder:
    symbol: str
    side: Side
    qty: Decimal
    ref_price: Decimal
    closing: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "qty", check_shares("qty", self.qty, positive=True))

    @property
    def notional(self) -> Decimal:
        return self.ref_price * self.qty


@dataclass(frozen=True)
class OrderPlanParams:
    cash_buffer: Decimal = Decimal("0.02")
    min_trade_usd: Decimal = Decimal("100")
    min_weight_diff: Decimal = Decimal("0.02")
    # 估算买入成本时在参考价上加的余量（滑点、限价上浮、佣金），避免资金不足被拒
    price_margin: Decimal = Decimal("0.005")
    # 0 表示整股；1..5 表示常规下单的碎股小数位数（清仓刻意允许最高 MAX_SHARE_SCALE=5）
    qty_scale: int = 0
    # qty_scale > 0 时必须显式传入各标的能力快照（缺失按 UNKNOWN 处理）
    fractional_support: Mapping[str, FractionalSupport] | None = None
    # 买单可用资金截断时估算单笔佣金 + 平台费（两项各自按 max_fee_pct 封顶、美分舍入）
    cost_model: CostModel | None = None

    def __post_init__(self) -> None:
        if not 0 <= self.qty_scale <= MAX_SHARE_SCALE:
            raise ValueError(f"qty_scale 必须在 0..{MAX_SHARE_SCALE} 之间：{self.qty_scale}")


def _floor_qty(x: Decimal, scale: int) -> Decimal:
    if x <= 0:
        return _ZERO
    step = _ONE if scale == 0 else Decimal(10) ** -scale
    return x.quantize(step, rounding=ROUND_FLOOR)


def _is_fractional(qty: Decimal) -> bool:
    return qty != qty.to_integral_value()


def _symbol_scale(
    symbol: str,
    current: Decimal,
    params: OrderPlanParams,
) -> int:
    """确定该标的的下单精度；发现能力未知或不可执行的存量碎股立即抛错。"""
    if params.qty_scale == 0:
        if _is_fractional(current):
            raise UnsupportedFractionalPositionError(
                f"{symbol} 处于整股模式但存在碎股持仓 {format_qty(current)}，禁止自动减仓或清仓"
            )
        return 0
    if params.fractional_support is None:
        raise FractionalCapabilityError(
            f"qty_scale={params.qty_scale} 时必须显式提供 fractional_support 能力快照"
        )
    cap = params.fractional_support.get(symbol, FractionalSupport.UNKNOWN)
    if cap is FractionalSupport.UNKNOWN:
        raise FractionalCapabilityError(f"{symbol} 碎股能力未知（UNKNOWN），拒绝自动规划")
    if cap is FractionalSupport.UNSUPPORTED:
        if _is_fractional(current):
            raise UnsupportedFractionalPositionError(
                f"{symbol} 不支持碎股但存在碎股持仓 {format_qty(current)}，禁止自动减仓或清仓"
            )
        return 0
    return params.qty_scale


def plan_orders(
    target_weights: Mapping[str, float],
    positions: Mapping[str, Decimal | int],
    prices: Mapping[str, Decimal],
    net_liquidation: Decimal,
    cash: Decimal,
    params: OrderPlanParams | None = None,
    *,
    salable: Mapping[str, Decimal | int] | None = None,
    skipped: list[str] | None = None,
) -> list[PlannedOrder]:
    """返回按“先卖后买”排序的订单。prices 必须覆盖目标标的与当前持仓。"""
    params = params or OrderPlanParams()
    norm_pos: dict[str, Decimal] = {}
    for sym, raw_q in positions.items():
        q = check_shares(f"positions[{sym}]", raw_q)
        if q > 0:
            norm_pos[sym] = q
    norm_salable: dict[str, Decimal] = {}
    if salable is not None:
        for sym, raw_s in salable.items():
            norm_salable[sym] = check_shares(f"salable[{sym}]", raw_s)

    symbols = sorted(set(target_weights) | set(norm_pos))
    missing = [s for s in symbols if s not in prices]
    if missing:
        raise ValueError(f"缺少价格：{missing}")
    if net_liquidation <= 0:
        raise ValueError(f"净值必须为正：{net_liquidation}")

    investable = net_liquidation * (_ONE - params.cash_buffer)
    sells: list[PlannedOrder] = []
    buys: list[tuple[PlannedOrder, int]] = []
    for s in symbols:
        price = prices[s]
        if price <= 0:
            raise ValueError(f"{s} 价格非正：{price}")
        w = Decimal(str(target_weights.get(s, 0.0)))
        current = norm_pos.get(s, _ZERO)
        sym_scale = _symbol_scale(s, current, params)

        if w > 0:
            target = _floor_qty(investable * w / price, sym_scale)
            closing = False
        else:
            # 清仓：允许按 MAX_SHARE_SCALE (5) 全量卖出，避免残留碎仓
            target = _ZERO
            closing = current > 0

        diff = target - current
        if diff == 0:
            continue
        opening = current == 0
        if not closing:
            too_small = abs(diff) * price < params.min_trade_usd
            # 与扣除现金缓冲后的有效目标权重比较，否则满仓持有时会每天被判定为偏离
            current_w = current * price / net_liquidation
            effective_w = w * (_ONE - params.cash_buffer)
            drift = abs(effective_w - current_w) < params.min_weight_diff
            # 新开仓只受最小金额限制：权重阈值用于避免已有仓位来回微调，不能挡住小仓位进场
            if too_small or (drift and not opening):
                continue
        side = Side.BUY if diff > 0 else Side.SELL
        order_qty = abs(diff)
        if side is Side.SELL and s in norm_salable and order_qty > norm_salable[s]:
            raise InsufficientSalableError(
                f"{s} 计划卖出 {format_qty(order_qty)} 股超过可卖数量 {format_qty(norm_salable[s])}"
            )
        order = PlannedOrder(s, side, order_qty, price, closing=closing)
        if side is Side.BUY:
            buys.append((order, sym_scale))
        else:
            sells.append(order)

    available = cash + sum((o.notional for o in sells), start=_ZERO)
    capped: list[PlannedOrder] = []
    for o, sym_scale in sorted(buys, key=lambda item: item[0].notional, reverse=True):
        unit = o.ref_price * (_ONE + params.price_margin)
        qty = min(o.qty, _floor_qty(available / unit, sym_scale)) if available > 0 else _ZERO
        fee = (
            params.cost_model.commission(qty, unit * qty)
            if params.cost_model is not None and qty > 0
            else _ZERO
        )
        # 最多迭代 2 次收敛，确保 unit * qty + fee <= available
        for _ in range(2):
            if qty <= 0 or unit * qty + fee <= available:
                break
            budget = max(_ZERO, available - fee)
            qty = min(o.qty, _floor_qty(budget / unit, sym_scale))
            fee = (
                params.cost_model.commission(qty, unit * qty)
                if params.cost_model is not None and qty > 0
                else _ZERO
            )

        # 硬不变量守卫：未收敛 / 余额不足以支付最低费用 / 低于 min_trade_usd 一律跳过
        skip_reason: str | None = None
        if qty <= 0:
            skip_reason = "可用资金不足"
        elif unit * qty + fee > available:
            skip_reason = f"含预估费用 {fee:.2f} 后超出可用资金 {available:.2f}"
        elif qty * o.ref_price < params.min_trade_usd:
            skip_reason = (
                f"截断后金额 {qty * o.ref_price:.2f} 低于最小交易额 {params.min_trade_usd:.2f}"
            )

        if skip_reason is not None:
            msg = (
                f"跳过买单 {o.symbol}（原计划 {format_qty(o.qty)} 股 / ${o.notional:.2f}，"
                f"截断后 {format_qty(qty)} 股，预估费用 ${fee:.2f}）：{skip_reason}"
            )
            log.warning("%s", msg)
            if skipped is not None:
                skipped.append(msg)
            continue

        capped.append(PlannedOrder(o.symbol, o.side, qty, o.ref_price))
        available -= unit * qty + fee
    return sells + capped
