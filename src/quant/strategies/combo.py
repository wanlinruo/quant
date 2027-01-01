"""组合策略（设计：specs/2026-10-30-momentum-combo-design.md 第 4 节）。

目标权重 = (动量仓 × momentum_weight + V2 仓 × swing_weight) × 择时系数：
- 动量仓：momentum_select（月度选股，各 1 / top_n）；
- V2 仓：swing_pullback 的 V2 参数（120 日线向上、不用 PSQ）；
- 择时：vol_symbol（QQQ）近 vol_window 日年化波动率 > vol_threshold 时系数为 vol_scale，否则为 1。
同一标的在两仓的权重相加。纯计算，两个子策略共用传入的 Context（只替换 params）。
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field, fields, replace
from datetime import date, timedelta
from typing import Any, ClassVar

import pandas as pd

from quant.core.calendar import TradingCalendar, get_calendar
from quant.strategies.base import Attribution, Context, Strategy, validate_weights
from quant.strategies.momentum_select import MomentumParams, MomentumSelect, rebalance_day
from quant.strategies.swing_pullback import SwingParams, SwingPullback

TRADING_DAYS = 252
RANK_KEEP = 50  # 信号明细中保存的动量排名个数
V2_SWING: Mapping[str, Any] = {
    "trend_ma": 120,
    "slope_days": 10,
    "support_ma": 20,
    "confirm": "close_strength",
    "exit_ma": 10,
    "use_inverse": False,
}


@dataclass(frozen=True)
class ComboParams:
    momentum_weight: float = 0.4
    swing_weight: float = 0.6
    vol_symbol: str = "QQQ"
    vol_window: int = 20
    vol_threshold: float = 0.30
    vol_scale: float = 0.5
    momentum: Mapping[str, Any] = field(default_factory=dict)
    swing: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.momentum_weight < 0 or self.swing_weight < 0:
            raise ValueError("仓位比例不能为负")
        if self.momentum_weight + self.swing_weight > 1 + 1e-9:
            raise ValueError(
                f"momentum_weight + swing_weight = {self.momentum_weight + self.swing_weight} > 1"
            )

    @classmethod
    def from_mapping(cls, params: Mapping[str, Any]) -> ComboParams:
        known = {f.name for f in fields(cls)}
        unknown = sorted(set(params) - known)
        if unknown:
            raise ValueError(f"未知参数：{unknown}")
        return cls(**params)

    def swing_params(self) -> dict[str, Any]:
        """V2 默认参数，被用户传入的同名键覆盖。"""
        return {**V2_SWING, **self.swing}

    def momentum_params(self) -> dict[str, Any]:
        return dict(self.momentum)


def annual_vol(close: pd.Series, window: int) -> float | None:
    """最近 window 个日收益率的年化波动率；数据不足时为 None。"""
    rets = close.pct_change(fill_method=None).iloc[-window:]
    if rets.count() < window:
        return None
    return float(rets.std(ddof=1)) * math.sqrt(TRADING_DAYS)


def vol_factor(close: pd.Series, window: int, threshold: float, scale: float) -> float:
    """最近 window 个日收益率的年化波动率 > threshold 时为 scale，否则为 1；数据不足时为 1。"""
    vol = annual_vol(close, window)
    return scale if vol is not None and vol > threshold else 1.0


def merge_weights(
    momentum: Mapping[str, float],
    swing: Mapping[str, float],
    mw: float,
    sw: float,
    factor: float,
) -> dict[str, float]:
    out: dict[str, float] = {}
    for weights, k in ((momentum, mw), (swing, sw)):
        for s, w in weights.items():
            out[s] = out.get(s, 0.0) + w * k
    return {s: w * factor for s, w in out.items()}


@dataclass(frozen=True)
class ComboBreakdown:
    """一次信号计算的分解：两仓各自的子仓内权重、择时系数与合成后的目标权重。"""

    momentum: dict[str, float]
    swing: dict[str, float]
    factor: float
    weights: dict[str, float]
    rebalance_day: date
    ranking: list[str]
    universe_size: int
    vol: float | None
    swing_exits: dict[str, str] = field(default_factory=dict)  # V2 仓当日离场原因（回测归因）


class Combo(Strategy):
    name = "combo"
    params_type = ComboParams
    param_groups: ClassVar[Mapping[str, type[Any]]] = {
        "momentum": MomentumParams,
        "swing": SwingParams,
    }
    param_group_defaults: ClassVar[Mapping[str, Mapping[str, Any]]] = {"swing": V2_SWING}
    # 择时把动量仓 7.5% → 3.75%（30/70）或 10% → 5%（40/60）：阈值须 < 0.0375 才会执行减仓；
    # 同时足够大，日常价格漂移不触发来回调仓（#177）
    min_weight_diff: ClassVar[float | None] = 0.03
    max_daily_move: ClassVar[float] = 0.6
    uses_universe: ClassVar[bool] = True

    def __init__(self, calendar: TradingCalendar | None = None) -> None:
        cal = calendar or get_calendar()
        self._cal = cal
        self._momentum = MomentumSelect(cal)
        self._swing = SwingPullback(cal)

    def symbols(self, params: Mapping[str, Any]) -> list[str]:
        """固定部分（V2 仓与择时标的）；动量仓的候选池随成分股变化，由调用方另行准备。"""
        p = ComboParams.from_mapping(params)
        syms = self._swing.symbols(p.swing_params())
        return syms if p.vol_symbol in syms else [*syms, p.vol_symbol]

    def earnings_symbols(self, params: Mapping[str, Any]) -> list[str]:
        """V2 仓的个股（动量仓持有过财报，不需要财报日）。"""
        p = ComboParams.from_mapping(params)
        return self._swing.earnings_symbols(p.swing_params()) if p.swing_weight > 0 else []

    def warmup_days(self, params: Mapping[str, Any]) -> int:
        p = ComboParams.from_mapping(params)
        return max(
            self._swing.warmup_days(p.swing_params()),
            self._momentum.warmup_days(p.momentum_params()),
            p.vol_window + 1,
        )

    def target_weights(self, ctx: Context) -> dict[str, float]:
        return self.breakdown(ctx).weights

    def breakdown(self, ctx: Context) -> ComboBreakdown:
        """唯一的计算路径：target_weights 与信号明细都由这里得出。"""
        p = ComboParams.from_mapping(ctx.params)
        mp = MomentumParams.from_mapping(p.momentum_params())  # 提前校验参数
        mctx = replace(ctx, params=p.momentum_params())
        m = self._momentum.target_weights(mctx) if p.momentum_weight > 0 else {}
        s, s_exits = (
            self._swing.target_weights_with_exits(replace(ctx, params=p.swing_params()))
            if p.swing_weight > 0
            else ({}, {})
        )
        vol = self._timing_vol(ctx, p)
        factor = p.vol_scale if vol is not None and vol > p.vol_threshold else 1.0
        me = rebalance_day(self._cal, ctx.as_of)
        ranking: list[str] = []
        size = 0
        if p.momentum_weight > 0 and ctx.universe is not None:
            ranking = self._momentum.ranking(mctx, me, mp)  # 已缓存，不重复计算
            size = len(ctx.universe.members(me))
        return ComboBreakdown(
            momentum=m, swing=s, factor=factor,
            weights=merge_weights(m, s, p.momentum_weight, p.swing_weight, factor),
            rebalance_day=me, ranking=list(ranking), universe_size=size, vol=vol,
            swing_exits=s_exits,
        )  # fmt: skip

    def run_attributed(self, ctx: Context) -> tuple[dict[str, float], Attribution]:
        """回测归因：两个子仓各自对组合的权重贡献（与 merge_weights 同一算法）、择时系数、
        V2 仓当日离场原因；动量仓清仓的默认原因为“跌出前 top_n”。"""
        p = ComboParams.from_mapping(ctx.params)
        b = self.breakdown(ctx)
        weights = validate_weights(b.weights)
        sleeves = {
            "momentum": {
                s: w * p.momentum_weight * b.factor for s, w in b.momentum.items() if w > 0
            },
            "swing": {s: w * p.swing_weight * b.factor for s, w in b.swing.items() if w > 0},
        }
        mp = MomentumParams.from_mapping(p.momentum_params())
        cut_rank = mp.buffer_rank if mp.buffer_rank is not None else mp.top_n
        return weights, Attribution(
            sleeves=sleeves, timing_factor=b.factor, exits=dict(b.swing_exits),
            default_exit={"momentum": f"动量排名跌出前 {cut_rank}"},
        )  # fmt: skip

    def run_explained(self, ctx: Context) -> tuple[dict[str, float], dict[str, Any] | None]:
        p = ComboParams.from_mapping(ctx.params)
        mp = MomentumParams.from_mapping(p.momentum_params())
        b = self.breakdown(ctx)
        detail: dict[str, Any] = {
            "sleeves": {"momentum": b.momentum, "swing": b.swing},
            "sleeve_weights": {"momentum": p.momentum_weight, "swing": p.swing_weight},
            "timing_factor": b.factor,
            "vol_symbol": p.vol_symbol,
            "vol_20d": b.vol,
            "vol_threshold": p.vol_threshold,
            "momentum_rank": b.ranking[:RANK_KEEP],
            # 信号日当天的排名：调仓日排名整月不变，当日排名才能看出“下次调仓会被换掉”
            "momentum_rank_asof": self._rank_asof(ctx, p)[:RANK_KEEP],
            "universe_size": b.universe_size,
            "rebalance_day": b.rebalance_day.isoformat(),
            "top_n": mp.top_n,
            "buffer_rank": mp.buffer_rank,
        }
        return validate_weights(b.weights), detail

    def _rank_asof(self, ctx: Context, p: ComboParams) -> list[str]:
        """只用于信号明细（回测不调用）：以信号日为排序日的动量排名。"""
        if p.momentum_weight <= 0 or ctx.universe is None:
            return []
        mp = MomentumParams.from_mapping(p.momentum_params())
        return self._momentum.ranking(replace(ctx, params=p.momentum_params()), ctx.as_of, mp)

    def timing_factor(self, ctx: Context, p: ComboParams) -> float:
        """信号日的择时系数（1 或 vol_scale）。"""
        vol = self._timing_vol(ctx, p)
        return p.vol_scale if vol is not None and vol > p.vol_threshold else 1.0

    def _timing_vol(self, ctx: Context, p: ComboParams) -> float | None:
        start = ctx.as_of - timedelta(days=int((p.vol_window + 5) * 1.6) + 10)
        close = ctx.field([p.vol_symbol], "close", start)[p.vol_symbol]
        return annual_vol(close, p.vol_window)

    @property
    def momentum(self) -> MomentumSelect:
        return self._momentum
