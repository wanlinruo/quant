"""Issue #174 研究脚本：V2 仓动态龙头池（剥离“七姐妹”事后偏差与跨周期 Alpha 检验）。

设计文档：docs/superpowers/specs/2027-01-01-v2-dynamic-pool-research-design.md

运行方式（完全离线复用本地 data/parquet，不修改生产代码与配置）：

    TRADING_MODE=sim uv run python scripts/research/v2_dynamic_pool.py \
        [--workers 6] [--reuse-cache]

输出：docs/research/2027-01-01-v2-dynamic-pool.md，并缓存中间结果至
data/parquet/research/v2_dynamic_pool_cache/。
"""

from __future__ import annotations

import argparse
import pickle
import time
from collections.abc import Collection, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import numpy as np
import pandas as pd

from quant.broker.sim import CostModel
from quant.core.calendar import TradingCalendar, get_calendar
from quant.core.settings import load_settings
from quant.data.events import load_earnings, load_fomc_dates
from quant.data.store import ParquetStore
from quant.data.universe import constituents_path, load_constituents
from quant.data.validate import validate_bars
from quant.engine.backtester import Backtester, field_loader_from_bars
from quant.engine.evaluation import combo_checks
from quant.engine.metrics import Metrics, buy_and_hold, compute_metrics
from quant.engine.orders import OrderPlanParams
from quant.engine.trades import round_trips, trade_stats
from quant.strategies.base import Context
from quant.strategies.combo import Combo, ComboBreakdown, ComboParams, merge_weights
from quant.strategies.events import EventCalendar
from quant.strategies.momentum_select import MomentumParams, rebalance_day
from quant.strategies.swing_pullback import (
    FRAME_FIELDS,
    Inputs,
    SwingParams,
    _Holding,
    _size,
    _View,
    compute_inputs,
)
from quant.strategies.universe import Constituents

ROOT = Path(__file__).resolve().parents[2]
REPORT = ROOT / "docs" / "research" / "2027-01-01-v2-dynamic-pool.md"
CACHE_DIR = ROOT / "data" / "parquet" / "research" / "v2_dynamic_pool_cache"
MOM_VOL_CACHE_FILE = CACHE_DIR / "mom_vol_cache.pkl"

DATA_START = date(2013, 1, 2)
UNIVERSE_START = date(2014, 1, 1)
START = date(2015, 1, 2)
OOS_START = date(2023, 1, 3)
DEFAULT_END = date(2026, 10, 28)
CASH = Decimal("100000")
MAX_MOVE = 0.6

STATIC_V2_STOCKS: frozenset[str] = frozenset(SwingParams().stocks)

# #47 双基线校验基准值（docs/research/2026-10-30-combo.md）
BASE_EXPECT_CAGR = 0.244
BASE_EXPECT_MDD = -0.205
BASE_EXPECT_SHARPE = 1.26
V2_EXPECT_CAGR = 0.204
V2_EXPECT_MDD = -0.155
V2_EXPECT_SHARPE = 1.30

PoolMode = Literal["static", "dv_top", "dv_trend_top"]


@dataclass(frozen=True)
class DynamicPoolRule:
    """V2 仓候选池规则（纯数据配置，严格月末时点计算、零前视偏差）。"""

    mode: PoolMode = "static"
    top_n: int = 10
    pre_top: int = 30  # 仅 dv_trend_top 使用：先取 60d 成交额前 pre_top
    dv_window: int = 60
    min_history: int = 252
    min_price: float = 5.0
    trend_ma: int = 120
    lookback: int = 126

    @property
    def history_needed(self) -> int:
        return max(self.min_history, self.dv_window, self.trend_ma, self.lookback + 1)


@dataclass(frozen=True)
class MomVolSlice:
    momentum: dict[str, float]
    rebalance_day: date
    ranking: list[str]
    universe_size: int
    vol: float | None


# ---- 纯函数：时点动态池筛选（严格 <= me，零前视偏差） ----


def _tail_mean(df: pd.DataFrame, n: int) -> pd.Series:
    tail = df.tail(n)
    return tail.mean().where(tail.count() == n)


def select_pool_at_month_end(
    close: pd.DataFrame,
    volume: pd.DataFrame,
    members: Collection[str],
    rule: DynamicPoolRule,
) -> tuple[str, ...]:
    """根据截至排序日（最后一行）的宽表筛选 V2 个股候选池，返回有序代码元组。"""
    if rule.mode == "static":
        return SwingParams().stocks
    cols = sorted(s for s in members if s in close.columns and s in volume.columns)
    if not cols or close.empty:
        return ()
    c = close[cols]
    v = volume[cols]
    last = c.iloc[-1]
    ok = (c.count() >= rule.min_history) & (last > rule.min_price)
    dv = _tail_mean(c * v, rule.dv_window)[ok].dropna()
    if dv.empty:
        return ()

    # 确定性排序：(-score, symbol)
    dv_ranked = sorted(((float(dv[s]), s) for s in dv.index), key=lambda x: (-x[0], x[1]))
    if rule.mode == "dv_top":
        return tuple(s for _, s in dv_ranked[: rule.top_n])

    if rule.mode == "dv_trend_top":
        pre = [s for _, s in dv_ranked[: rule.pre_top]]
        if not pre or len(c) <= rule.lookback:
            return ()
        trend = _tail_mean(c[pre], rule.trend_ma)
        ret = last[pre] / c[pre].iloc[-1 - rule.lookback] - 1.0
        picked = [
            (float(ret[s]), s)
            for s in pre
            if pd.notna(trend[s]) and last[s] > trend[s] and pd.notna(ret[s])
        ]
        picked.sort(key=lambda x: (-x[0], x[1]))
        return tuple(s for _, s in picked[: rule.top_n])

    raise ValueError(f"未知动态池模式：{rule.mode}")


def precompute_monthly_pools(
    bars: Mapping[str, pd.DataFrame],
    universe: Constituents,
    cal: TradingCalendar,
    rule: DynamicPoolRule,
    start: date,
    end: date,
) -> dict[date, tuple[str, ...]]:
    """为覆盖 [start - replay_window, end] 的每个月末交易日预计算动态池（零前视）。"""
    if rule.mode == "static":
        return {}
    # 往前多推约 400 个自然日以覆盖 replay_days=250 的全部回放日期
    scan_start = start - timedelta(days=420)
    all_days = cal.trading_days(scan_start, end)
    month_ends = sorted({rebalance_day(cal, d) for d in all_days})
    floader = field_loader_from_bars(bars)

    pools: dict[date, tuple[str, ...]] = {}
    for me in month_ends:
        members = sorted(universe.members(me))
        win_start = me - timedelta(days=int((rule.history_needed + 15) * 1.6))
        close = floader(members, "close", win_start, me)
        volume = floader(members, "volume", win_start, me)
        pools[me] = select_pool_at_month_end(close, volume, members, rule)
    return pools


# ---- 纯函数：支持动态池的 V2 确定性重放 ----


def _exit_reason_dynamic(
    v: _View,
    p: SwingParams,
    events: EventCalendar,
    i: int,
    t: date,
    s: str,
    hold: _Holding,
    c: float,
) -> str | None:
    """与 swing_pullback._exit_reason 顺序完全一致；任意非指数个股均检查财报离场。"""
    if hold.days_held >= p.max_hold:
        return f"持有满 {p.max_hold} 天"
    if c <= hold.entry_price * (1 - p.stop_pct):
        return f"止损 -{p.stop_pct:.0%}"
    if p.fomc_exit and events.is_fomc(v.ahead(t, 1)):
        return "FOMC 前离场"
    if s == p.inverse:
        back = v.num(v.close, i, p.index) > v.num(v.sma_exit, i, p.index)
        return "反向标的转回" if back else None
    if c < v.num(v.sma_support, i, s) * (1 - p.support_break):
        return "跌破支撑线"
    if hold.armed and c < v.num(v.sma_exit, i, s):
        return f"跌破 {p.exit_ma} 日线（已获利）"
    if s != p.index and s != p.inverse:
        r = events.next_earnings(s, t)
        if r is not None and r <= v.ahead(t, p.earnings_exit_days):
            return "财报前离场"
    return None


def _candidates_dynamic(
    v: _View,
    p: SwingParams,
    active_stocks: Sequence[str],
    events: EventCalendar,
    i: int,
    t: date,
    holdings: Mapping[str, _Holding],
) -> list[str]:
    horizon = v.ahead(t, p.earnings_no_entry_days)
    tradables = list(active_stocks)
    if p.index not in tradables:
        tradables.append(p.index)
    cands: list[tuple[float, str]] = []
    for s in tradables:
        j = v.col.get(s)
        if s in holdings or j is None or not v.long_sig[i, j]:
            continue
        if s != p.index and s != p.inverse:
            r = events.next_earnings(s, t)
            if r is not None and r <= horizon:
                continue
        cands.append((v.num(v.score, i, s), s))
    if p.use_inverse and p.inverse not in holdings and v.short_sig[i]:
        cands.append((v.num(v.score, i, p.inverse), p.inverse))
    cands = [(sc, s) for sc, s in cands if sc == sc]
    cands.sort(key=lambda x: (-x[0], x[1]))
    blocked = {p.index, p.inverse} & set(holdings)
    out: list[str] = []
    for _, s in cands:
        if s in (p.index, p.inverse):
            if blocked:
                continue
            blocked = {p.index, p.inverse}
        out.append(s)
    return out


def simulate_dynamic_pool(
    inp: Inputs,
    p: SwingParams,
    monthly_pools: Mapping[date, tuple[str, ...]] | None,
    events: EventCalendar,
    cal: TradingCalendar,
    as_of: date,
    exits: dict[str, str] | None = None,
) -> dict[str, float]:
    """逐日重放到 as_of 收盘；跨月换池只限制新开仓，不强平跌出池子的已持仓。"""
    v = _View(inp, p, cal, as_of)
    holdings: dict[str, _Holding] = {}
    pending: dict[str, float] = {}
    me_cache: dict[date, date] = {}

    for i, t in enumerate(v.days):
        for s, w in pending.items():
            px = v.num(v.open, i, s)
            if px == px:
                holdings[s] = _Holding(t, px, w)
        pending = {}

        for s, hold in list(holdings.items()):
            c = v.num(v.close, i, s)
            if c != c:
                continue
            hold.days_held += 1
            hold.armed |= c >= hold.entry_price * (1 + p.arm_pct)
            reason = _exit_reason_dynamic(v, p, events, i, t, s, hold, c)
            if reason is not None:
                del holdings[s]
                if exits is not None and t == as_of:
                    exits[s] = reason

        if events.is_fomc(v.ahead(t, 1)):
            continue
        slots = p.max_positions - len(holdings)
        if slots <= 0:
            continue

        if monthly_pools is None:
            active: Sequence[str] = p.stocks
        else:
            me = me_cache.get(t)
            if me is None:
                me = rebalance_day(cal, t)
                me_cache[t] = me
            active = monthly_pools.get(me, ())

        picks = _candidates_dynamic(v, p, active, events, i, t, holdings)[:slots]
        if picks:
            pending = _size(v, p, i, picks, holdings)

    out = {s: h.weight for s, h in holdings.items()}
    out.update(pending)
    return out


# ---- 策略封装（仅研究脚本使用，不改动 src/quant/strategies/） ----


class DynamicPoolCombo(Combo):
    """在标准 Combo 框架内替换 V2 仓为动态龙头池的纯研究策略。"""

    def __init__(
        self,
        calendar: TradingCalendar,
        rule: DynamicPoolRule,
        *,
        precomputed_inputs: Inputs,
        monthly_pools: Mapping[date, tuple[str, ...]] | None,
        mom_vol_cache: Mapping[date, MomVolSlice] | None = None,
    ) -> None:
        super().__init__(calendar)
        self._rule = rule
        self._precomputed_inputs = precomputed_inputs
        self._monthly_pools = monthly_pools
        self._mom_vol_cache = mom_vol_cache
        # 运行期只读诊断统计
        self.total_days = 0
        self.overlap_days = 0
        self.exceed_30_days = 0
        self.max_single_weight = 0.0
        self.v2_symbol_days: dict[str, int] = {}

    def breakdown(self, ctx: Context) -> ComboBreakdown:
        p = ComboParams.from_mapping(ctx.params)
        if (
            self._mom_vol_cache is not None
            and ctx.as_of in self._mom_vol_cache
            and not p.momentum_params()
            and p.vol_symbol == ComboParams.vol_symbol
            and p.vol_window == ComboParams.vol_window
        ):
            mv = self._mom_vol_cache[ctx.as_of]
            m_weights = dict(mv.momentum) if p.momentum_weight > 0 else {}
            me = mv.rebalance_day
            ranking = list(mv.ranking)
            size = mv.universe_size
            vol = mv.vol
        else:
            base = super().breakdown(ctx)
            m_weights = base.momentum if p.momentum_weight > 0 else {}
            me = base.rebalance_day
            ranking = base.ranking
            size = base.universe_size
            vol = base.vol

        s_weights: dict[str, float] = {}
        s_exits: dict[str, str] = {}
        if p.swing_weight > 0:
            sp = SwingParams.from_mapping(p.swing_params())
            s_weights = simulate_dynamic_pool(
                self._precomputed_inputs,
                sp,
                self._monthly_pools if self._rule.mode != "static" else None,
                ctx.events,
                self._cal,
                ctx.as_of,
                exits=s_exits,
            )

        factor = p.vol_scale if vol is not None and vol > p.vol_threshold else 1.0
        weights = merge_weights(m_weights, s_weights, p.momentum_weight, p.swing_weight, factor)

        # 诊断统计
        self.total_days += 1
        if m_weights and s_weights and (set(m_weights) & set(s_weights)):
            self.overlap_days += 1
        if weights:
            day_max = max(weights.values())
            if day_max > self.max_single_weight:
                self.max_single_weight = day_max
            if day_max > 0.30 + 1e-9:
                self.exceed_30_days += 1
        for sym in s_weights:
            self.v2_symbol_days[sym] = self.v2_symbol_days.get(sym, 0) + 1

        return ComboBreakdown(
            momentum=m_weights,
            swing=s_weights,
            factor=factor,
            weights=weights,
            rebalance_day=me,
            ranking=ranking,
            universe_size=size,
            vol=vol,
            swing_exits=s_exits,
        )


# ---- 实验矩阵（12 组） ----


@dataclass(frozen=True)
class Experiment:
    key: str
    label: str
    family: str
    rule: DynamicPoolRule
    combo_params: Mapping[str, Any] = field(default_factory=dict)
    neighbors: tuple[str, ...] = ()


EXPERIMENTS: tuple[Experiment, ...] = (
    # 对照组
    Experiment("CTRL_base", "现行 combo 基线（静态七姐妹+MU, 40/60）", "对照", DynamicPoolRule()),
    Experiment(
        "CTRL_v2_only",
        "单独 V2 仓基线（静态七姐妹+MU, 0/100）",
        "对照",
        DynamicPoolRule(),
        combo_params={"momentum_weight": 0.0, "swing_weight": 1.0, "vol_scale": 1.0},
    ),
    # D1: 60d 成交额龙头池
    Experiment(
        "D1_dv_10",
        "D1 成交额龙头池（Top 10 + QQQ, 40/60）",
        "D1",
        DynamicPoolRule(mode="dv_top", top_n=10),
        neighbors=("D1_dv_8", "D1_dv_15", "D1_dv_20"),
    ),
    Experiment(
        "D1_dv_8",
        "D1 相邻：成交额 Top 8",
        "D1-相邻",
        DynamicPoolRule(mode="dv_top", top_n=8),
    ),
    Experiment(
        "D1_dv_15",
        "D1 相邻：成交额 Top 15",
        "D1-相邻",
        DynamicPoolRule(mode="dv_top", top_n=15),
    ),
    Experiment(
        "D1_dv_20",
        "D1 相邻：成交额 Top 20",
        "D1-相邻",
        DynamicPoolRule(mode="dv_top", top_n=20),
    ),
    # D2: 成交额 Top 30 × MA120 × 126d 涨幅龙头池
    Experiment(
        "D2_dvt_10",
        "D2 成交额×趋势龙头池（Top 10 + QQQ, 40/60）",
        "D2",
        DynamicPoolRule(mode="dv_trend_top", top_n=10, pre_top=30),
        neighbors=("D2_dvt_8", "D2_dvt_15"),
    ),
    Experiment(
        "D2_dvt_8",
        "D2 相邻：成交额×趋势 Top 8",
        "D2-相邻",
        DynamicPoolRule(mode="dv_trend_top", top_n=8, pre_top=30),
    ),
    Experiment(
        "D2_dvt_15",
        "D2 相邻：成交额×趋势 Top 15",
        "D2-相邻",
        DynamicPoolRule(mode="dv_trend_top", top_n=15, pre_top=30),
    ),
    # D3: 单独动态 V2 对照（无动量 / 无择时）
    Experiment(
        "D3_v2_dv10",
        "D3 单仓动态 V2（成交额 Top 10, 0/100）",
        "D3",
        DynamicPoolRule(mode="dv_top", top_n=10),
        combo_params={"momentum_weight": 0.0, "swing_weight": 1.0, "vol_scale": 1.0},
    ),
    Experiment(
        "D3_v2_dvt10",
        "D3 单仓动态 V2（成交额×趋势 Top 10, 0/100）",
        "D3",
        DynamicPoolRule(mode="dv_trend_top", top_n=10, pre_top=30),
        combo_params={"momentum_weight": 0.0, "swing_weight": 1.0, "vol_scale": 1.0},
    ),
    # D4: 风险平价配比联动（30/70）
    Experiment(
        "D4_dv10_30_70",
        "D4 动态池 + 风险平价（成交额 Top 10, 30/70）",
        "D4",
        DynamicPoolRule(mode="dv_top", top_n=10),
        combo_params={"momentum_weight": 0.30, "swing_weight": 0.70},
    ),
)


# ---- 数据加载与缓存 ----


def load_validated_local_bars(
    store: ParquetStore,
    cal: TradingCalendar,
    symbols: set[str],
    end: date,
) -> tuple[dict[str, pd.DataFrame], list[str], dict[str, str]]:
    bars: dict[str, pd.DataFrame] = {}
    missing: list[str] = []
    invalid: dict[str, str] = {}
    for s in sorted(symbols):
        df = store.read_bars(s, DATA_START, end)
        if df.empty:
            missing.append(s)
            continue
        first = max(DATA_START, pd.Timestamp(df.index[0]).date())
        rep = validate_bars(s, df, cal, first, end, max_move=MAX_MOVE)
        if not rep.ok:
            invalid[s] = rep.summary().splitlines()[1] if "\n" in rep.summary() else rep.summary()
            continue
        bars[s] = df
    return bars, missing, invalid


def load_local_events(data_dir: Path) -> EventCalendar:
    events_dir = data_dir / "events"
    earnings: dict[str, list[date]] = {}
    for fname in ("earnings_sp500.csv", "earnings.csv"):
        p = events_dir / fname
        if p.exists():
            for s, ds in load_earnings(p).items():
                earnings[s] = sorted({*earnings.get(s, []), *ds})
    merged = {s: tuple(ds) for s, ds in earnings.items()}
    return EventCalendar(earnings=merged, fomc=load_fomc_dates())


def _precompute_mom_vol_cache(
    bars: Mapping[str, pd.DataFrame],
    universe: Constituents,
    cal: TradingCalendar,
    start: date,
    end: date,
) -> dict[date, MomVolSlice]:
    combo = Combo(cal)
    floader = field_loader_from_bars(bars)

    def _bloader(syms: Sequence[str], s: date | None, e: date) -> pd.DataFrame:
        return floader(syms, "close", s, e)

    p = ComboParams()
    mp = MomentumParams()
    out: dict[date, MomVolSlice] = {}
    for d in cal.trading_days(start, end):
        ctx = Context(
            as_of=d,
            loader=_bloader,
            params={},
            field_loader=floader,
            events=EventCalendar(),
            universe=universe,
        )
        me = rebalance_day(cal, d)
        ranking = combo.momentum.ranking(replace(ctx, params=p.momentum_params()), me, mp)
        m_weights = {s: 1.0 / mp.top_n for s in ranking[: mp.top_n]}
        vol = combo._timing_vol(ctx, p)
        out[d] = MomVolSlice(
            momentum=m_weights,
            rebalance_day=me,
            ranking=list(ranking),
            universe_size=len(universe.members(me)),
            vol=vol,
        )
    return out


def build_precomputed_inputs(
    bars: Mapping[str, pd.DataFrame],
    symbols: Sequence[str],
    sp: SwingParams,
) -> Inputs:
    """对全部候选标的 ∪ QQQ 一次性向量化预计算严格因果的 V2 指标宽表。"""
    sp_wide = replace(sp, stocks=tuple(s for s in symbols if s != sp.index and s != sp.inverse))
    syms = sp_wide.symbols
    frames = {
        f: pd.DataFrame({s: bars[s][f] for s in syms if s in bars}).sort_index()
        for f in FRAME_FIELDS
    }
    return compute_inputs(frames, sp_wide)


# ---- 进程池回测 ----

_CTX: dict[str, Any] = {}


def _init(
    slim_bars: Mapping[str, pd.DataFrame],
    events: EventCalendar,
    universe: Constituents,
    mom_vol_cache: Mapping[date, MomVolSlice],
    pools_by_rule: Mapping[DynamicPoolRule, Mapping[date, tuple[str, ...]]],
) -> None:
    settings = load_settings()
    ex = settings.executor
    _CTX.update(
        slim_bars=slim_bars,
        events=events,
        universe=universe,
        mom_vol_cache=mom_vol_cache,
        pools_by_rule=pools_by_rule,
        costs=CostModel.from_settings(settings.costs),
        plan=OrderPlanParams(
            cash_buffer=Decimal(str(ex.cash_buffer)),
            min_trade_usd=Decimal(str(ex.min_trade_usd)),
            min_weight_diff=Decimal(str(ex.min_weight_diff)),
        ),
        cal=get_calendar(),
    )


def _run_one(args: tuple[Experiment, date]) -> dict[str, Any]:
    exp, end = args
    t0 = time.time()
    c = _CTX
    cp = ComboParams.from_mapping(exp.combo_params)
    sp = SwingParams.from_mapping(cp.swing_params())
    pools = c["pools_by_rule"].get(exp.rule)
    if exp.rule.mode == "static":
        pool_syms = list(sp.stocks)
    else:
        assert pools is not None
        pool_syms = sorted({s for tup in pools.values() for s in tup})
    pre_inputs = build_precomputed_inputs(c["slim_bars"], pool_syms, sp)

    strat = DynamicPoolCombo(
        c["cal"],
        exp.rule,
        precomputed_inputs=pre_inputs,
        monthly_pools=pools if exp.rule.mode != "static" else None,
        mom_vol_cache=c["mom_vol_cache"],
    )
    bt = Backtester(
        strat,
        c["slim_bars"],
        c["cal"],
        c["costs"],
        CASH,
        c["plan"],
        dict(exp.combo_params),
        benchmark=None,
        events=c["events"],
        universe=c["universe"],
    )
    res = bt.run(START, end)
    avg_invested = float(res.weights.sum(axis=1).mean()) if len(res.weights) else 0.0
    print(f"  [{exp.key}] 完成 ({time.time() - t0:.1f}s)", flush=True)

    top_held = sorted(strat.v2_symbol_days.items(), key=lambda x: (-x[1], x[0]))[:10]
    out = {
        "key": exp.key,
        "end": end.isoformat(),
        "label": exp.label,
        "family": exp.family,
        "equity": res.equity,
        "turnover": res.metrics.turnover,
        "stats": trade_stats(round_trips(res.fills)),
        "avg_invested": avg_invested,
        "total_days": strat.total_days,
        "overlap_days": strat.overlap_days,
        "exceed_30_days": strat.exceed_30_days,
        "max_single_weight": strat.max_single_weight,
        "top_held": top_held,
        "pool_unique_count": len(pool_syms),
    }
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    with (CACHE_DIR / f"{exp.key}.pkl").open("wb") as wfh:
        pickle.dump(out, wfh)
    return out


# ---- 统计与报告格式化 ----


def split_metrics(eq: pd.Series, oos_start: date) -> tuple[Metrics, Metrics, Metrics]:
    ts = pd.Timestamp(oos_start)
    ins = eq[eq.index < ts]
    oos = eq[eq.index >= ins.index[-1]]
    return compute_metrics(eq), compute_metrics(ins), compute_metrics(oos)


def _yearly_returns(eq: pd.Series) -> dict[int, float]:
    out: dict[int, float] = {}
    dt_idx = pd.DatetimeIndex(eq.index)
    years = sorted({int(y) for y in dt_idx.year})
    prev_val: float | None = None
    for y in years:
        sub = eq[dt_idx.year == y]
        if sub.empty:
            continue
        base = prev_val if prev_val is not None else float(sub.iloc[0])
        end_v = float(sub.iloc[-1])
        out[y] = end_v / base - 1.0 if base > 0 else 0.0
        prev_val = end_v
    return out


def _mag7_overlap_by_year(
    pools: Mapping[date, tuple[str, ...]], start_year: int = 2015, end_year: int = 2026
) -> dict[int, float]:
    """按年份统计动态池月均自然选入静态 8 股（七姐妹+MU）的比例。"""
    by_year: dict[int, list[float]] = {}
    for me, tup in pools.items():
        if start_year <= me.year <= end_year and tup:
            hit = sum(1 for s in tup if s in STATIC_V2_STOCKS)
            by_year.setdefault(me.year, []).append(hit / len(tup))
    return {y: float(np.mean(vals)) for y, vals in sorted(by_year.items())}


def _pct(x: float) -> str:
    return f"{x * 100:.1f}%"


def _f2(x: float) -> str:
    return f"{x:.2f}"


def render_report(
    results: Mapping[str, dict[str, Any]],
    pools_by_rule: Mapping[DynamicPoolRule, Mapping[date, tuple[str, ...]]],
    qqq_eq: pd.Series,
    spy_eq: pd.Series,
    *,
    valid_count: int,
    missing_count: int,
    invalid_count: int,
    end: date,
) -> str:
    qqq_all, qqq_is, qqq_oos = split_metrics(qqq_eq, OOS_START)
    spy_all, spy_is, spy_oos = split_metrics(spy_eq, OOS_START)

    all_m = {e.key: split_metrics(results[e.key]["equity"], OOS_START) for e in EXPERIMENTS}
    b0_all, _, _ = all_m["CTRL_base"]
    v2_all, _, _ = all_m["CTRL_v2_only"]
    d1_all, d1_is, d1_oos = all_m["D1_dv_10"]
    d2_all, _, _ = all_m["D2_dvt_10"]
    d3_dv_all, d3_dv_is, d3_dv_oos = all_m["D3_v2_dv10"]
    d3_dvt_all, _, _ = all_m["D3_v2_dvt10"]
    d4_all, d4_is, d4_oos = all_m["D4_dv10_30_70"]

    def check_47(main_key: str, nb_keys: Sequence[str]) -> dict[str, bool]:
        m_all, m_is, m_oos = all_m[main_key]
        nb_metrics = [all_m[k][0] for k in nb_keys]
        return combo_checks(m_all, qqq_all, m_is, qqq_is, m_oos, qqq_oos, nb_metrics)

    chk_d1 = check_47("D1_dv_10", ("D1_dv_8", "D1_dv_15", "D1_dv_20"))
    chk_d2 = check_47("D2_dvt_10", ("D2_dvt_8", "D2_dvt_15"))

    lines: list[str] = [
        "# Issue #174 研究报告：V2 仓动态龙头池（剥离“七姐妹”事后偏差）",
        "",
        f"生成时间：{datetime.now(UTC).strftime('%Y-%m-%d %H:%M UTC')}。"
        "设计文档：`docs/superpowers/specs/2027-01-01-v2-dynamic-pool-research-design.md`；"
        "脚本：`scripts/research/v2_dynamic_pool.py`。",
        "",
        f"- 回测区间：`{START}` ~ `{end}`（样本内 `2015–2022`，历史伪样本外 `2023–2026-10`）；"
        "初始资金 `$100,000`；成本同 `#47`。",
        f"- 离线数据口径：有效标的 `{valid_count}` 只，缺失 `{missing_count}` 只，"
        f"校验剔除 `{invalid_count}` 只（与 `#47`/`#160`/`#163`/`#164` 一致）。",
        f"- 双基线复现：`CTRL_base` CAGR `{_pct(b0_all.cagr)}` / "
        f"MDD `{_pct(b0_all.max_drawdown)}` / Sharpe `{_f2(b0_all.sharpe)}`；"
        f"`CTRL_v2_only` CAGR `{_pct(v2_all.cagr)}` / "
        f"MDD `{_pct(v2_all.max_drawdown)}` / Sharpe `{_f2(v2_all.sharpe)}`。",
        "",
        "## 一、核心结论",
        "",
        f"- **剥离事后偏差后的单仓真实 Alpha（D3 vs `CTRL_v2_only`）**："
        f"成交额 Top 10 动态 V2（`D3_v2_dv10`）全区间年化 `{_pct(d3_dv_all.cagr)}`、"
        f"MDD `{_pct(d3_dv_all.max_drawdown)}`、夏普 **`{_f2(d3_dv_all.sharpe)}`**"
        f"（样本内 `{_f2(d3_dv_is.sharpe)}` / 样本外 `{_f2(d3_dv_oos.sharpe)}`），"
        f"对比静态七姐妹单仓（`{_pct(v2_all.cagr)}` / `{_pct(v2_all.max_drawdown)}` / "
        f"`{_f2(v2_all.sharpe)}`）与 QQQ 买入持有（`{_pct(qqq_all.cagr)}` / "
        f"`{_pct(qqq_all.max_drawdown)}` / `{_f2(qqq_all.sharpe)}`）；"
        f"成交额×趋势 Top 10 单仓（`D3_v2_dvt10`）年化 `{_pct(d3_dvt_all.cagr)}` / "
        f"MDD `{_pct(d3_dvt_all.max_drawdown)}` / 夏普 `{_f2(d3_dvt_all.sharpe)}`。",
        f"- **完整组合表现（D1 / D2）**：`D1_dv_10` 全区间 `{_pct(d1_all.cagr)}` / "
        f"`{_pct(d1_all.max_drawdown)}` / Sharpe `{_f2(d1_all.sharpe)}`"
        f"（样本内 `{_f2(d1_is.sharpe)}` / 样本外 `{_f2(d1_oos.sharpe)}`，"
        f"`#47` 5 项检核通过 `{sum(chk_d1.values())}/5`）；"
        f"`D2_dvt_10` 全区间 `{_pct(d2_all.cagr)}` / `{_pct(d2_all.max_drawdown)}` / "
        f"Sharpe `{_f2(d2_all.sharpe)}`（`#47` 5 项检核通过 `{sum(chk_d2.values())}/5`）。",
        f"- **动态池 + 风险平价 `30/70`（D4）**：`D4_dv10_30_70` 全区间 `{_pct(d4_all.cagr)}` / "
        f"MDD `{_pct(d4_all.max_drawdown)}` / Sharpe `{_f2(d4_all.sharpe)}` / "
        f"Calmar `{_f2(d4_all.calmar)}`"
        f"（样本内 `{_f2(d4_is.sharpe)}` / 样本外 `{_f2(d4_oos.sharpe)}`）。",
        "",
        "## 二、全部方案绩效对比（全区间 / 2015–2022 / 2023–2026）",
        "",
        "| 代号 | 方案 | 累计 | 年化 | 最大回撤 | 夏普 | 卡玛 | 波动 | 换手 | "
        "2015–2022 (年化/夏普/回撤) | 2023–2026 (年化/夏普/回撤) |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|",
    ]

    def row_md(
        key: str,
        label: str,
        m_all: Metrics,
        m_is: Metrics,
        m_oos: Metrics,
        turnover: float | None,
    ) -> str:
        to = _f2(turnover) if turnover is not None and turnover > 0 else "—"
        return (
            f"| `{key}` | {label} | {_pct(m_all.total_return)} | {_pct(m_all.cagr)} | "
            f"{_pct(m_all.max_drawdown)} | {_f2(m_all.sharpe)} | {_f2(m_all.calmar)} | "
            f"{_pct(m_all.volatility)} | {to} | "
            f"{_pct(m_is.cagr)} / {_f2(m_is.sharpe)} / {_pct(m_is.max_drawdown)} | "
            f"{_pct(m_oos.cagr)} / {_f2(m_oos.sharpe)} / {_pct(m_oos.max_drawdown)} |"
        )

    for exp in EXPERIMENTS:
        m_all, m_is, m_oos = all_m[exp.key]
        lines.append(row_md(exp.key, exp.label, m_all, m_is, m_oos, results[exp.key]["turnover"]))
    lines.append(row_md("BENCH_QQQ", "基准：持有 QQQ", qqq_all, qqq_is, qqq_oos, None))
    lines.append(row_md("BENCH_SPY", "基准：持有 SPY", spy_all, spy_is, spy_oos, None))

    lines.extend(
        [
            "",
            "## 三、`#47` 5 项基准检核（D1 / D2 主方案）",
            "",
            "| 方案 | MDD ≥ -25% | 年化 ≥ QQQ+3pct | 夏普 ≥ 1.1 | "
            "双区间夏普 > QQQ | 相邻稳健性 | 综合 |",
            "|---|---|---|---|---|---|---|",
        ]
    )
    for key, chk in (("D1_dv_10", chk_d1), ("D2_dvt_10", chk_d2)):
        vals = list(chk.values())
        marks = ["✅" if v else "❌" for v in vals]
        overall = "通过" if all(vals) else "未全通过"
        lines.append(f"| `{key}` | {' | '.join(marks)} | {overall} |")

    lines.extend(
        [
            "",
            "## 四、风控边界、两仓重合度与 FIFO 交易统计",
            "",
            "| 代号 | 历史入选股数 | 平均仓位 | 两仓同日重合占比 | 单只最大目标权重 | "
            "超 30% 天数 | FIFO 笔数 / 胜率 / 盈亏比 / 均持天 |",
            "|---|---:|---:|---:|---:|---:|---|",
        ]
    )
    for exp in EXPERIMENTS:
        r = results[exp.key]
        ts = r["stats"]
        ov_pct = r["overlap_days"] / r["total_days"] if r["total_days"] else 0.0
        lines.append(
            f"| `{exp.key}` | {r['pool_unique_count']} | {_pct(r['avg_invested'])} | "
            f"{_pct(ov_pct)} | {_pct(r['max_single_weight'])} | {r['exceed_30_days']} | "
            f"{int(ts['count'])} / {_pct(ts['win_rate'])} / "
            f"{_f2(ts['payoff'])} / {ts['avg_holding_days']:.1f} |"
        )

    dv10_rule = DynamicPoolRule(mode="dv_top", top_n=10)
    dvt10_rule = DynamicPoolRule(mode="dv_trend_top", top_n=10, pre_top=30)
    ov_dv10 = _mag7_overlap_by_year(pools_by_rule[dv10_rule])
    ov_dvt10 = _mag7_overlap_by_year(pools_by_rule[dvt10_rule])

    lines.extend(
        [
            "",
            "## 五、动态池与静态“七姐妹 + MU”的逐年自然重合率",
            "",
            "（按各年月末池中自然命中 `{AAPL, MSFT, NVDA, GOOGL, AMZN, META, TSLA, MU}` "
            "的比例计算）",
            "",
            "| 年份 | D1 成交额 Top 10 重合率 | D2 成交额×趋势 Top 10 重合率 |",
            "|---|---:|---:|",
        ]
    )
    for y in range(2015, 2027):
        v1 = _pct(ov_dv10[y]) if y in ov_dv10 else "—"
        v2 = _pct(ov_dvt10[y]) if y in ov_dvt10 else "—"
        lines.append(f"| {y} | {v1} | {v2} |")

    lines.extend(["", "## 六、动态池 V2 仓高频持仓标的（按持有交易日数 Top 10）", ""])
    for key in ("D1_dv_10", "D2_dvt_10"):
        top_str = "、".join(f"`{s}`({d}天)" for s, d in results[key]["top_held"])
        lines.append(f"- **`{key}`**：{top_str}")

    yr_keys = [
        "CTRL_base",
        "CTRL_v2_only",
        "D1_dv_10",
        "D2_dvt_10",
        "D3_v2_dv10",
        "D3_v2_dvt10",
        "D4_dv10_30_70",
    ]
    yr_map = {k: _yearly_returns(results[k]["equity"]) for k in yr_keys}
    yr_map["QQQ"] = _yearly_returns(qqq_eq)
    yr_map["SPY"] = _yearly_returns(spy_eq)

    lines.extend(
        [
            "",
            "## 七、逐年收益对照（2015–2026）",
            "",
            "| 年份 | `CTRL_base` | `CTRL_v2_only` | `D1_dv_10` | `D2_dvt_10` | "
            "`D3_v2_dv10` | `D3_v2_dvt10` | `D4_dv10_30_70` | QQQ | SPY |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for y in range(2015, 2027):
        cols = [_pct(yr_map[k][y]) if y in yr_map[k] else "—" for k in (*yr_keys, "QQQ", "SPY")]
        lines.append(f"| {y} | {' | '.join(cols)} |")

    lines.extend(
        [
            "",
            "## 八、研究局限与风控纪律",
            "",
            "- 本研究离线复用本地 `data/parquet` 与 `sp500_history.csv`，历史已退市/被收购成分股"
            "仍有缺失（详见 `#47` 报告），但成交额前 10–30 名多为大型蓝筹龙头，"
            "退市缺失影响显著小于全市场小盘股。",
            "- `2023–2026-10` 已被多次审视，属历史伪样本外；本研究仅作离线排雷与架构评估，"
            "**不修改生产 `combo` 参数与线上代码**。",
            "",
        ]
    )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Issue #174 V2 仓动态龙头池离线对照研究")
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--reuse-cache", action="store_true")
    parser.add_argument("--end", type=date.fromisoformat, default=DEFAULT_END)
    args = parser.parse_args()

    t_all = time.time()
    settings = load_settings()
    data_dir = Path(settings.data_dir)
    store = ParquetStore(data_dir)
    cal = get_calendar()
    universe = load_constituents(constituents_path(data_dir))
    events = load_local_events(data_dir)

    all_syms = set(universe.all_symbols(UNIVERSE_START, args.end))
    all_syms.update(SwingParams().symbols)
    all_syms.update({"QQQ", "SPY"})

    print(f"加载并校验本地离线日线（候选 {len(all_syms)} 只）...", flush=True)
    bars, missing, invalid = load_validated_local_bars(store, cal, all_syms, args.end)
    print(
        f"有效标的 {len(bars)} 只，缺失 {len(missing)} 只，校验剔除 {len(invalid)} 只 "
        f"({time.time() - t_all:.1f}s)",
        flush=True,
    )

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    if args.reuse_cache and MOM_VOL_CACHE_FILE.exists():
        with MOM_VOL_CACHE_FILE.open("rb") as rfh:
            mom_vol_cache: dict[date, MomVolSlice] = pickle.load(rfh)
        print(f"复用动量/择时缓存：{len(mom_vol_cache)} 日", flush=True)
    else:
        t_mv = time.time()
        mom_vol_cache = _precompute_mom_vol_cache(bars, universe, cal, START, args.end)
        with MOM_VOL_CACHE_FILE.open("wb") as wfh:
            pickle.dump(mom_vol_cache, wfh)
        print(
            f"预计算动量/择时缓存完成：{len(mom_vol_cache)} 日 ({time.time() - t_mv:.1f}s)",
            flush=True,
        )

    pools_cache_file = CACHE_DIR / "pools_by_rule.pkl"
    unique_rules = sorted(
        {e.rule for e in EXPERIMENTS if e.rule.mode != "static"},
        key=lambda r: (r.mode, r.top_n, r.pre_top),
    )
    if args.reuse_cache and pools_cache_file.exists():
        with pools_cache_file.open("rb") as rfh:
            pools_by_rule: dict[DynamicPoolRule, dict[date, tuple[str, ...]]] = pickle.load(rfh)
        print(f"复用动态池缓存：{len(pools_by_rule)} 组", flush=True)
    else:
        pools_by_rule = {}
        t_pool = time.time()
        for rule in unique_rules:
            pools_by_rule[rule] = precompute_monthly_pools(
                bars, universe, cal, rule, START, args.end
            )
        with pools_cache_file.open("wb") as wfh:
            pickle.dump(pools_by_rule, wfh)
        print(
            f"预计算 {len(unique_rules)} 组月末动态池完成 ({time.time() - t_pool:.1f}s)",
            flush=True,
        )

    needed_syms: set[str] = set(SwingParams().symbols) | {"QQQ", "SPY"}
    for mv in mom_vol_cache.values():
        needed_syms.update(mv.momentum.keys())
    for pools in pools_by_rule.values():
        for tup in pools.values():
            needed_syms.update(tup)
    slim_bars = {s: bars[s] for s in sorted(needed_syms) if s in bars}
    print(
        f"裁剪 slim_bars：{len(slim_bars)} 只标的，启动 {args.workers} 进程并行回测...",
        flush=True,
    )

    end_iso = args.end.isoformat()
    results: dict[str, dict[str, Any]] = {}
    todo: list[Experiment] = []
    for exp in EXPERIMENTS:
        p_cache = CACHE_DIR / f"{exp.key}.pkl"
        if args.reuse_cache and p_cache.exists():
            with p_cache.open("rb") as rfh:
                cached = pickle.load(rfh)
            if cached.get("end") == end_iso:
                results[exp.key] = cached
                continue
        todo.append(exp)

    if todo:
        tasks = [(exp, args.end) for exp in todo]
        if args.workers <= 1:
            _init(slim_bars, events, universe, mom_vol_cache, pools_by_rule)
            for task in tasks:
                r = _run_one(task)
                results[r["key"]] = r
        else:
            with ProcessPoolExecutor(
                max_workers=args.workers,
                initializer=_init,
                initargs=(slim_bars, events, universe, mom_vol_cache, pools_by_rule),
            ) as ex_pool:
                for r in ex_pool.map(_run_one, tasks):
                    results[r["key"]] = r

    # 强校验双基线复现
    b0, _, _ = split_metrics(results["CTRL_base"]["equity"], OOS_START)
    v2, _, _ = split_metrics(results["CTRL_v2_only"]["equity"], OOS_START)
    assert abs(b0.cagr - BASE_EXPECT_CAGR) <= 0.002, f"CTRL_base CAGR 偏差：{b0.cagr}"
    assert abs(b0.max_drawdown - BASE_EXPECT_MDD) <= 0.002, f"CTRL_base MDD 偏差：{b0.max_drawdown}"
    assert abs(b0.sharpe - BASE_EXPECT_SHARPE) <= 0.02, f"CTRL_base Sharpe 偏差：{b0.sharpe}"
    assert abs(v2.cagr - V2_EXPECT_CAGR) <= 0.002, f"CTRL_v2_only CAGR 偏差：{v2.cagr}"
    assert abs(v2.max_drawdown - V2_EXPECT_MDD) <= 0.002, (
        f"CTRL_v2_only MDD 偏差：{v2.max_drawdown}"
    )
    assert abs(v2.sharpe - V2_EXPECT_SHARPE) <= 0.02, f"CTRL_v2_only Sharpe 偏差：{v2.sharpe}"
    print("双基线复现校验通过！", flush=True)

    def _px(sym: str) -> pd.Series:
        a = bars[sym]["adj_close"]
        return a[(a.index >= pd.Timestamp(START)) & (a.index <= pd.Timestamp(args.end))]

    qqq_eq = buy_and_hold(_px("QQQ"), float(CASH))
    spy_eq = buy_and_hold(_px("SPY"), float(CASH))
    report_text = render_report(
        results,
        pools_by_rule,
        qqq_eq,
        spy_eq,
        valid_count=len(bars),
        missing_count=len(missing),
        invalid_count=len(invalid),
        end=args.end,
    )
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(report_text, encoding="utf-8")
    print(f"报告已生成：{REPORT}（总耗时 {time.time() - t_all:.1f}s）", flush=True)


if __name__ == "__main__":
    main()
