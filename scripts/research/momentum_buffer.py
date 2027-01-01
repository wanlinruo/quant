"""Issue #175 研究脚本：动量仓降摩擦机制（Rank Buffer、Clenow 平滑度动量与高滑点压力测试）。

设计文档：docs/superpowers/specs/2027-01-01-momentum-buffer-research-design.md

运行方式（完全离线复用本地 data/parquet，不修改生产代码与配置）：

    TRADING_MODE=sim uv run python scripts/research/momentum_buffer.py \
        [--workers 6] [--reuse-cache]

输出：docs/research/2027-01-01-momentum-buffer.md，并缓存中间结果至
data/parquet/research/momentum_buffer_cache/。
"""

from __future__ import annotations

import argparse
import math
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
from quant.strategies.combo import (
    TRADING_DAYS,
    Combo,
    ComboBreakdown,
    ComboParams,
    merge_weights,
)
from quant.strategies.events import EventCalendar
from quant.strategies.momentum_select import MomentumParams, _tail_mean, rebalance_day
from quant.strategies.swing_pullback import SwingParams
from quant.strategies.universe import Constituents

ROOT = Path(__file__).resolve().parents[2]
REPORT = ROOT / "docs" / "research" / "2027-01-01-momentum-buffer.md"
CACHE_DIR = ROOT / "data" / "parquet" / "research" / "momentum_buffer_cache"
SWING_CACHE_FILE = CACHE_DIR / "swing_timing_cache.pkl"

DATA_START = date(2013, 1, 2)
UNIVERSE_START = date(2014, 6, 1)
START = date(2015, 1, 2)
OOS_START = date(2023, 1, 3)
DEFAULT_END = date(2026, 10, 28)
CASH = Decimal("100000")
MAX_MOVE = 0.6

# #47 双基线校验基准值
BASE_EXPECT_CAGR = 0.244
BASE_EXPECT_MDD = -0.205
BASE_EXPECT_SHARPE = 1.26
MOM_EXPECT_CAGR = 0.297
MOM_EXPECT_MDD = -0.454
MOM_EXPECT_SHARPE = 0.91

RankKind = Literal["raw", "clenow"]


@dataclass(frozen=True)
class BufferRule:
    """动量仓降摩擦研究规则（纯数据配置，可跨进程序列化）。"""

    rank_kind: RankKind = "raw"
    lookback: int = 126
    buffer_rank: int | None = None  # None 表示月末硬换前 top_n；如 10 表示持仓在前 10 内保留

    @property
    def history_needed(self) -> int:
        return max(252, self.lookback + 1, 120)


@dataclass(frozen=True)
class SwingTimingSlice:
    """每日 V2 仓与 QQQ 20d 波动率缓存（不含 factor，避免污染单动量仓对照）。"""

    swing: dict[str, float]
    swing_exits: dict[str, str]
    vol: float | None


# ---- 纯函数：Clenow 平滑度排序与 Rank Buffer 选股 ----


def clenow_scores(close: pd.DataFrame, window: int) -> pd.Series:
    """向量化计算 Clenow 指数回归平滑度得分：(exp(252 * b) - 1) * R^2。"""
    if len(close) < window or close.empty:
        return pd.Series(dtype=float)
    tail = close.tail(window).to_numpy(dtype=float)
    valid = np.all(np.isfinite(tail) & (tail > 0.0), axis=0)
    out = np.full(tail.shape[1], np.nan, dtype=float)
    if not np.any(valid):
        return pd.Series(out, index=close.columns, dtype=float)

    y = np.log(tail[:, valid])
    x = np.arange(window, dtype=float)
    x_c = x - x.mean()
    var_x = float(np.dot(x_c, x_c))
    y_c = y - y.mean(axis=0, keepdims=True)
    cov_xy = (x_c[:, None] * y_c).sum(axis=0)
    var_y = (y_c * y_c).sum(axis=0)
    slope = cov_xy / var_x
    r2 = np.where(var_y > 1e-18, (cov_xy * cov_xy) / (var_x * var_y), 0.0)
    ann_growth = np.expm1(TRADING_DAYS * slope)
    out[valid] = ann_growth * r2
    return pd.Series(out, index=close.columns, dtype=float)


def rank_momentum_buffer(
    close: pd.DataFrame,
    volume: pd.DataFrame,
    members: Collection[str],
    mp: MomentumParams,
    rule: BufferRule,
) -> list[str]:
    """根据截至排序日（最后一行）宽表返回全部合格代码（降序，同分按代码升序）。"""
    cols = sorted(s for s in members if s in close.columns and s in volume.columns)
    if not cols or close.empty:
        return []
    c = close[cols]
    v = volume[cols]
    last = c.iloc[-1]
    ok = (c.count() >= mp.min_history) & (last > mp.min_price)
    dv = c * v
    liq = _tail_mean(dv, mp.dv_window)[ok].dropna().nlargest(mp.liquidity_top).index
    if len(liq) == 0:
        return []
    trend = _tail_mean(c[liq], mp.trend_ma)
    expanding = _tail_mean(dv[liq], mp.dv_short) > _tail_mean(dv[liq], mp.dv_long)

    if rule.rank_kind == "raw":
        if len(c) <= rule.lookback:
            return []
        scores = last[liq] / c[liq].iloc[-1 - rule.lookback] - 1.0
    elif rule.rank_kind == "clenow":
        scores = clenow_scores(c[liq], rule.lookback)
    else:
        raise ValueError(f"未知排序类型：{rule.rank_kind}")

    picked = [
        (float(scores[s]), s)
        for s in liq
        if pd.notna(trend[s])
        and last[s] > trend[s]
        and bool(expanding[s])
        and s in scores
        and pd.notna(scores[s])
    ]
    picked.sort(key=lambda x: (-x[0], x[1]))
    return [s for _, s in picked]


def apply_rank_buffer(
    ranking: Sequence[str],
    prev_picks: Sequence[str],
    top_n: int,
    buffer_rank: int | None,
) -> list[str]:
    """按 Rank Buffer 规则确定当月目标持仓列表（严格确定性）。"""
    if buffer_rank is None or not prev_picks:
        return list(ranking[:top_n])
    top_k = list(ranking[:buffer_rank])
    top_k_pos = {s: idx for idx, s in enumerate(top_k)}
    kept = sorted((s for s in prev_picks if s in top_k_pos), key=lambda s: top_k_pos[s])[:top_n]
    kept_set = set(kept)
    for s in ranking:
        if len(kept) >= top_n:
            break
        if s not in kept_set:
            kept.append(s)
            kept_set.add(s)
    return kept


def precompute_monthly_picks(
    bars: Mapping[str, pd.DataFrame],
    universe: Constituents,
    cal: TradingCalendar,
    mp: MomentumParams,
    rule: BufferRule,
    start: date,
    end: date,
) -> tuple[dict[date, list[str]], dict[date, list[str]], float]:
    """逐月末严格因果计算 ranking 与带 Rank Buffer 的 picks，返回月均换出只数。"""
    all_days = cal.trading_days(start, end)
    month_ends = sorted({rebalance_day(cal, d) for d in all_days})
    floader = field_loader_from_bars(bars)

    rankings: dict[date, list[str]] = {}
    picks_map: dict[date, list[str]] = {}
    prev: list[str] = []
    replacements: list[int] = []

    for me in month_ends:
        members = sorted(universe.members(me))
        win_start = me - timedelta(days=int((rule.history_needed + 15) * 1.6))
        close = floader(members, "close", win_start, me)
        volume = floader(members, "volume", win_start, me)
        rk = rank_momentum_buffer(close, volume, members, mp, rule)
        cur = apply_rank_buffer(rk, prev, mp.top_n, rule.buffer_rank)
        rankings[me] = rk
        picks_map[me] = cur
        if prev:
            sold = len(set(prev) - set(cur))
            replacements.append(sold)
        prev = cur

    avg_monthly_sold = float(np.mean(replacements)) if replacements else 0.0
    return rankings, picks_map, avg_monthly_sold


# ---- 策略封装（仅研究脚本使用，不改动 src/quant/strategies/） ----


class BufferResearchCombo(Combo):
    """在标准 Combo 框架内替换动量仓为 Rank Buffer / Clenow 规则的纯研究策略。"""

    def __init__(
        self,
        calendar: TradingCalendar,
        rule: BufferRule,
        *,
        picks_cache: Mapping[date, list[str]],
        ranking_cache: Mapping[date, list[str]],
        swing_cache: Mapping[date, SwingTimingSlice] | None = None,
    ) -> None:
        super().__init__(calendar)
        self._rule = rule
        self._picks_cache = picks_cache
        self._ranking_cache = ranking_cache
        self._swing_cache = swing_cache

    def warmup_days(self, params: Mapping[str, Any]) -> int:
        return max(super().warmup_days(params), self._rule.history_needed + 30)

    def breakdown(self, ctx: Context) -> ComboBreakdown:
        p = ComboParams.from_mapping(ctx.params)
        mp = MomentumParams.from_mapping(p.momentum_params())
        me = rebalance_day(self._cal, ctx.as_of)

        ranking = list(self._ranking_cache.get(me, []))
        m_weights: dict[str, float] = {}
        if p.momentum_weight > 0:
            picks = self._picks_cache.get(me, [])
            m_weights = {s: 1.0 / mp.top_n for s in picks}

        if (
            self._swing_cache is not None
            and ctx.as_of in self._swing_cache
            and not p.swing
            and p.vol_symbol == ComboParams.vol_symbol
            and p.vol_window == ComboParams.vol_window
        ):
            sv = self._swing_cache[ctx.as_of]
            s_weights = dict(sv.swing) if p.swing_weight > 0 else {}
            s_exits = dict(sv.swing_exits) if p.swing_weight > 0 else {}
            vol = sv.vol
        else:
            base = super().breakdown(ctx)
            s_weights = base.swing if p.swing_weight > 0 else {}
            s_exits = base.swing_exits if p.swing_weight > 0 else {}
            vol = base.vol

        factor = p.vol_scale if vol is not None and vol > p.vol_threshold else 1.0
        weights = merge_weights(m_weights, s_weights, p.momentum_weight, p.swing_weight, factor)
        size = len(ctx.universe.members(me)) if ctx.universe is not None else 0
        return ComboBreakdown(
            momentum=m_weights,
            swing=s_weights,
            factor=factor,
            weights=weights,
            rebalance_day=me,
            ranking=ranking[:50],
            universe_size=size,
            vol=vol,
            swing_exits=s_exits,
        )


# ---- 实验矩阵（14 组） ----


@dataclass(frozen=True)
class Experiment:
    key: str
    label: str
    family: str
    rule: BufferRule
    combo_params: Mapping[str, Any] = field(default_factory=dict)
    neighbors: tuple[str, ...] = ()
    exploratory: bool = False


EXPERIMENTS: tuple[Experiment, ...] = (
    # 对照组
    Experiment("CTRL_base", "现行 combo 基线（原始 126d 硬换前 4）", "对照", BufferRule()),
    Experiment(
        "CTRL_mom_only",
        "单独动量仓基线（无 V2 / 无择时）",
        "对照",
        BufferRule(),
        combo_params={"momentum_weight": 1.0, "swing_weight": 0.0, "vol_scale": 1.0},
    ),
    # B1: Rank Buffer 排名缓冲带
    Experiment(
        "B1_buf_10",
        "B1 排名缓冲带（raw 126d, 保留前 10）",
        "B1",
        BufferRule(rank_kind="raw", lookback=126, buffer_rank=10),
        neighbors=("B1_buf_8", "B1_buf_12", "B1_buf_16"),
    ),
    Experiment(
        "B1_buf_8",
        "B1 相邻：保留前 8",
        "B1-相邻",
        BufferRule(rank_kind="raw", lookback=126, buffer_rank=8),
    ),
    Experiment(
        "B1_buf_12",
        "B1 相邻：保留前 12",
        "B1-相邻",
        BufferRule(rank_kind="raw", lookback=126, buffer_rank=12),
    ),
    Experiment(
        "B1_buf_16",
        "B1 相邻：保留前 16",
        "B1-相邻",
        BufferRule(rank_kind="raw", lookback=126, buffer_rank=16),
    ),
    # B2: Clenow 平滑度动量（Slope * R^2）
    Experiment(
        "B2_clenow_126",
        "B2 Clenow 平滑度动量（126d Slope×R²）",
        "B2",
        BufferRule(rank_kind="clenow", lookback=126, buffer_rank=None),
        neighbors=("B2_clenow_90", "B2_clenow_189"),
    ),
    Experiment(
        "B2_clenow_90",
        "B2 相邻：Clenow 90d",
        "B2-相邻",
        BufferRule(rank_kind="clenow", lookback=90, buffer_rank=None),
    ),
    Experiment(
        "B2_clenow_189",
        "B2 相邻：Clenow 189d",
        "B2-相邻",
        BufferRule(rank_kind="clenow", lookback=189, buffer_rank=None),
    ),
    # B3: 组合（Clenow + Rank Buffer）
    Experiment(
        "B3_clenow126_buf10",
        "B3 叠加：Clenow 126d + 缓冲前 10",
        "B3",
        BufferRule(rank_kind="clenow", lookback=126, buffer_rank=10),
        exploratory=True,
    ),
    Experiment(
        "B3_clenow90_buf10",
        "B3 叠加：Clenow 90d + 缓冲前 10",
        "B3",
        BufferRule(rank_kind="clenow", lookback=90, buffer_rank=10),
        exploratory=True,
    ),
    # B4: 单动量仓直面对比
    Experiment(
        "B4_mom_buf10",
        "B4 单动量仓：raw 126d + 缓冲前 10",
        "B4",
        BufferRule(rank_kind="raw", lookback=126, buffer_rank=10),
        combo_params={"momentum_weight": 1.0, "swing_weight": 0.0, "vol_scale": 1.0},
        exploratory=True,
    ),
    Experiment(
        "B4_mom_clenow126",
        "B4 单动量仓：Clenow 126d",
        "B4",
        BufferRule(rank_kind="clenow", lookback=126, buffer_rank=None),
        combo_params={"momentum_weight": 1.0, "swing_weight": 0.0, "vol_scale": 1.0},
        exploratory=True,
    ),
    Experiment(
        "B4_mom_clenow126_buf10",
        "B4 单动量仓：Clenow 126d + 缓冲前 10",
        "B4",
        BufferRule(rank_kind="clenow", lookback=126, buffer_rank=10),
        combo_params={"momentum_weight": 1.0, "swing_weight": 0.0, "vol_scale": 1.0},
        exploratory=True,
    ),
)

STRESS_KEYS: tuple[str, ...] = ("CTRL_base", "B1_buf_10", "B2_clenow_126", "B3_clenow126_buf10")
STRESS_SLIPPAGES_BPS: tuple[int, ...] = (5, 15, 30)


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


def _precompute_swing_cache(
    bars: Mapping[str, pd.DataFrame],
    events: EventCalendar,
    cal: TradingCalendar,
    start: date,
    end: date,
) -> dict[date, SwingTimingSlice]:
    """预计算每日 V2 仓权重、离场原因与 QQQ 20d 波动率（仅读静态 V2 + QQQ，极快）。"""
    combo = Combo(cal)
    p = ComboParams()
    sp_map = p.swing_params()
    fixed_syms = sorted(set(SwingParams.from_mapping(sp_map).symbols) | {p.vol_symbol})
    fixed_bars = {s: bars[s] for s in fixed_syms if s in bars}
    floader = field_loader_from_bars(fixed_bars)

    def _bloader(syms: Sequence[str], s: date | None, e: date) -> pd.DataFrame:
        return floader(syms, "close", s, e)

    out: dict[date, SwingTimingSlice] = {}
    for d in cal.trading_days(start, end):
        ctx = Context(
            as_of=d,
            loader=_bloader,
            params={},
            field_loader=floader,
            events=events,
            universe=None,
        )
        s_weights, s_exits = combo._swing.target_weights_with_exits(replace(ctx, params=sp_map))
        vol = combo._timing_vol(ctx, p)
        out[d] = SwingTimingSlice(swing=dict(s_weights), swing_exits=dict(s_exits), vol=vol)
    return out


# ---- 进程池回测 ----

_CTX: dict[str, Any] = {}


def _init(
    slim_bars: Mapping[str, pd.DataFrame],
    events: EventCalendar,
    universe: Constituents,
    swing_cache: Mapping[date, SwingTimingSlice],
    picks_by_rule: Mapping[BufferRule, Mapping[date, list[str]]],
    ranks_by_rule: Mapping[BufferRule, Mapping[date, list[str]]],
) -> None:
    settings = load_settings()
    ex = settings.executor
    _CTX.update(
        slim_bars=slim_bars,
        events=events,
        universe=universe,
        swing_cache=swing_cache,
        picks_by_rule=picks_by_rule,
        ranks_by_rule=ranks_by_rule,
        base_costs=CostModel.from_settings(settings.costs),
        plan=OrderPlanParams(
            cash_buffer=Decimal(str(ex.cash_buffer)),
            min_trade_usd=Decimal(str(ex.min_trade_usd)),
            min_weight_diff=Decimal(str(ex.min_weight_diff)),
        ),
        cal=get_calendar(),
    )


def _run_one(args: tuple[Experiment, date, int | None]) -> dict[str, Any]:
    exp, end, slip_bps = args
    t0 = time.time()
    c = _CTX
    costs: CostModel = c["base_costs"]
    if slip_bps is not None:
        costs = replace(costs, slippage=Decimal(slip_bps) / Decimal("10000"))

    strat = BufferResearchCombo(
        c["cal"],
        exp.rule,
        picks_cache=c["picks_by_rule"][exp.rule],
        ranking_cache=c["ranks_by_rule"][exp.rule],
        swing_cache=c["swing_cache"],
    )
    bt = Backtester(
        strat,
        c["slim_bars"],
        c["cal"],
        costs,
        CASH,
        c["plan"],
        dict(exp.combo_params),
        benchmark=None,
        events=c["events"],
        universe=c["universe"],
    )
    res = bt.run(START, end)
    avg_invested = float(res.weights.sum(axis=1).mean()) if len(res.weights) else 0.0
    tag = f"{exp.key}" if slip_bps is None else f"{exp.key}@{slip_bps}bps"
    print(f"  [{tag}] 完成 ({time.time() - t0:.1f}s)", flush=True)
    out = {
        "key": exp.key,
        "tag": tag,
        "slip_bps": slip_bps,
        "end": end.isoformat(),
        "label": exp.label,
        "family": exp.family,
        "equity": res.equity,
        "turnover": res.metrics.turnover,
        "stats": trade_stats(round_trips(res.fills)),
        "avg_invested": avg_invested,
    }
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    with (CACHE_DIR / f"{tag}.pkl").open("wb") as wfh:
        pickle.dump(out, wfh)
    return out


# ---- 评估与报告 ----


def split_metrics(eq: pd.Series, oos_start: date) -> tuple[Metrics, Metrics, Metrics]:
    ts = pd.Timestamp(oos_start)
    ins = eq[eq.index < ts]
    oos = eq[eq.index >= ins.index[-1]]
    return compute_metrics(eq), compute_metrics(ins), compute_metrics(oos)


def evaluate_gate(
    exp: Experiment,
    split: Mapping[str, tuple[Metrics, Metrics, Metrics]],
    runs: Mapping[str, dict[str, Any]],
    qqq_split: tuple[Metrics, Metrics, Metrics],
) -> dict[str, bool]:
    f, i, o = split[exp.key]
    bf, bi, bo = split["CTRL_base"]
    neighbors = [split[k][0] for k in exp.neighbors if k in split]
    c_checks = combo_checks(f, qqq_split[0], i, qqq_split[1], o, qqq_split[2], neighbors)
    return {
        "G1_combo_checks": all(c_checks.values()),
        "G2_dual_oos_lift": (
            i.sharpe >= bi.sharpe - 1e-9
            and i.calmar >= bi.calmar - 1e-9
            and o.sharpe >= bo.sharpe - 1e-9
            and o.calmar >= bo.calmar - 1e-9
            and f.sharpe >= bf.sharpe + 0.03 - 1e-9
        ),
        "G3_mdd_guard": f.max_drawdown >= bf.max_drawdown - 0.02 - 1e-9,
        "G4_turnover_guard": runs[exp.key]["turnover"]
        <= runs["CTRL_base"]["turnover"] + 1.5 + 1e-9,
    }


def _pct(x: float) -> str:
    return "—" if math.isnan(x) else f"{x * 100:.1f}%"


def _f2(x: float) -> str:
    return "—" if math.isnan(x) else f"{x:.2f}"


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


def render_report(
    runs: Mapping[str, dict[str, Any]],
    stress_runs: Mapping[tuple[str, int], dict[str, Any]],
    avg_sold_by_rule: Mapping[BufferRule, float],
    qqq_eq: pd.Series,
    spy_eq: pd.Series,
    *,
    valid_count: int,
    missing_count: int,
    invalid_count: int,
    end: date,
) -> tuple[str, list[str]]:
    qqq_split = split_metrics(qqq_eq, OOS_START)
    spy_split = split_metrics(spy_eq, OOS_START)
    all_m = {e.key: split_metrics(runs[e.key]["equity"], OOS_START) for e in EXPERIMENTS}

    main_exps = [e for e in EXPERIMENTS if e.neighbors and not e.exploratory]
    gates = {e.key: evaluate_gate(e, all_m, runs, qqq_split) for e in main_exps}
    passed = [k for k, g in gates.items() if all(g.values())]

    b0_all, _, _ = all_m["CTRL_base"]
    m0_all, _, _ = all_m["CTRL_mom_only"]

    lines: list[str] = [
        "# Issue #175 研究报告：动量仓降摩擦机制（Rank Buffer、Clenow 平滑度与高滑点压力测试）",
        "",
        f"生成时间：{datetime.now(UTC).strftime('%Y-%m-%d %H:%M UTC')}。"
        "设计文档：`docs/superpowers/specs/2027-01-01-momentum-buffer-research-design.md`；"
        "脚本：`scripts/research/momentum_buffer.py`。",
        "",
        f"- 回测区间：`{START}` ~ `{end}`（样本内 `2015–2022`，历史伪样本外 `2023–2026-10`）；"
        "初始资金 `$100,000`；默认成本同 `#47`（5 bps 滑点）。",
        f"- 离线数据口径：有效标的 `{valid_count}` 只，缺失 `{missing_count}` 只，"
        f"校验剔除 `{invalid_count}` 只。",
        f"- 双基线复现：`CTRL_base` CAGR `{_pct(b0_all.cagr)}` / "
        f"MDD `{_pct(b0_all.max_drawdown)}` / Sharpe `{_f2(b0_all.sharpe)}` / "
        f"Turnover `{_f2(runs['CTRL_base']['turnover'])}`；"
        f"`CTRL_mom_only` CAGR `{_pct(m0_all.cagr)}` / MDD `{_pct(m0_all.max_drawdown)}` / "
        f"Sharpe `{_f2(m0_all.sharpe)}` / Turnover `{_f2(runs['CTRL_mom_only']['turnover'])}`。",
        "",
        "## 一、核心结论",
        "",
        f"- **晋级门禁判定**：通过全部 4 项门禁的主方案为 "
        f"**`{', '.join(passed) if passed else '无'}`**。",
        "",
        "## 二、全部方案绩效对比（5 bps 标准滑点）",
        "",
        "| 代号 | 方案 | 累计 | 年化 | 最大回撤 | 夏普 | 卡玛 | 波动 | 换手 | "
        "2015–2022 (年化/夏普/回撤) | 2023–2026 (年化/夏普/回撤) |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|",
    ]

    def row_md(
        key: str,
        label: str,
        sp_tuple: tuple[Metrics, Metrics, Metrics],
        turnover: float | None,
    ) -> str:
        m_all, m_is, m_oos = sp_tuple
        to = _f2(turnover) if turnover is not None and turnover > 0 else "—"
        return (
            f"| `{key}` | {label} | {_pct(m_all.total_return)} | {_pct(m_all.cagr)} | "
            f"{_pct(m_all.max_drawdown)} | {_f2(m_all.sharpe)} | {_f2(m_all.calmar)} | "
            f"{_pct(m_all.volatility)} | {to} | "
            f"{_pct(m_is.cagr)} / {_f2(m_is.sharpe)} / {_pct(m_is.max_drawdown)} | "
            f"{_pct(m_oos.cagr)} / {_f2(m_oos.sharpe)} / {_pct(m_oos.max_drawdown)} |"
        )

    for exp in EXPERIMENTS:
        lines.append(row_md(exp.key, exp.label, all_m[exp.key], runs[exp.key]["turnover"]))
    lines.append(row_md("BENCH_QQQ", "基准：持有 QQQ", qqq_split, None))
    lines.append(row_md("BENCH_SPY", "基准：持有 SPY", spy_split, None))

    lines.extend(
        [
            "",
            "## 三、主方案 4 项晋级门禁逐项判定",
            "",
            "| 代号 | G1 `#47` 5 项全过 | G2 双区间夏普&卡玛不劣且全区间夏普≥+0.03 | "
            "G3 回撤不恶化超2pct | G4 换手增量≤+1.5 | 综合判定 |",
            "|---|---|---|---|---|---|",
        ]
    )
    for exp in main_exps:
        g = gates[exp.key]
        marks = ["✅" if v else "❌" for v in g.values()]
        verdict = "通过" if all(g.values()) else "未通过"
        lines.append(f"| `{exp.key}` | {' | '.join(marks)} | {verdict} |")

    lines.extend(
        [
            "",
            "## 四、换手率、月均换出只数与 FIFO 交易统计",
            "",
            "| 代号 | 动量仓月均换出(只/月) | 组合年化换手 | 平均仓位 | "
            "FIFO 笔数 / 胜率 / 盈亏比 / 均持天 |",
            "|---|---:|---:|---:|---|",
        ]
    )
    for exp in EXPERIMENTS:
        r = runs[exp.key]
        ts = r["stats"]
        avg_sold = avg_sold_by_rule[exp.rule]
        lines.append(
            f"| `{exp.key}` | {avg_sold:.2f} | {_f2(r['turnover'])} | {_pct(r['avg_invested'])} | "
            f"{int(ts['count'])} / {_pct(ts['win_rate'])} / "
            f"{_f2(ts['payoff'])} / {ts['avg_holding_days']:.1f} |"
        )

    lines.extend(
        [
            "",
            "## 五、高滑点压力测试（5 / 15 / 30 bps，模拟延迟行情重挂摩擦）",
            "",
            "| 代号 | 5 bps (年化 / 夏普 / MDD) | 15 bps (年化 / 夏普 / MDD) | "
            "30 bps (年化 / 夏普 / MDD) | 30 vs 5 bps 年化衰减 |",
            "|---|---|---|---|---:|",
        ]
    )
    for key in STRESS_KEYS:
        cells: list[str] = []
        cagrs: dict[int, float] = {}
        for bps in STRESS_SLIPPAGES_BPS:
            sr = stress_runs[(key, bps)]
            sm, _, _ = split_metrics(sr["equity"], OOS_START)
            cagrs[bps] = sm.cagr
            cells.append(f"{_pct(sm.cagr)} / {_f2(sm.sharpe)} / {_pct(sm.max_drawdown)}")
        decay = cagrs[30] - cagrs[5]
        lines.append(f"| `{key}` | {' | '.join(cells)} | {decay * 100:+.2f}pct |")

    yr_keys = [
        "CTRL_base",
        "B1_buf_10",
        "B2_clenow_126",
        "B3_clenow126_buf10",
        "CTRL_mom_only",
        "B4_mom_buf10",
        "B4_mom_clenow126",
    ]
    yr_map = {k: _yearly_returns(runs[k]["equity"]) for k in yr_keys}
    yr_map["QQQ"] = _yearly_returns(qqq_eq)
    yr_map["SPY"] = _yearly_returns(spy_eq)

    lines.extend(
        [
            "",
            "## 六、逐年收益对照（2015–2026）",
            "",
            "| 年份 | `CTRL_base` | `B1_buf_10` | `B2_clenow_126` | `B3_clenow126_buf10` | "
            "`CTRL_mom_only` | `B4_mom_buf10` | `B4_mom_clenow126` | QQQ | SPY |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for y in range(2015, 2027):
        cols = [_pct(yr_map[k][y]) if y in yr_map[k] else "—" for k in (*yr_keys, "QQQ", "SPY")]
        lines.append(f"| {y} | {' | '.join(cols)} |")

    lines.extend(
        [
            "",
            "## 七、研究局限与风控纪律",
            "",
            "- 本研究离线复用本地 `data/parquet` 与 `sp500_history.csv`，与 `#47`/`#163` 同口径。",
            "- `2023–2026-10` 属历史伪样本外；本研究仅作离线研究与降摩擦评估，"
            "**不修改生产 `combo` 参数与线上代码**。",
            "",
        ]
    )
    return "\n".join(lines), passed


def main() -> None:
    parser = argparse.ArgumentParser(description="Issue #175 动量仓降摩擦机制离线对照研究")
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
    end_iso = args.end.isoformat()
    if args.reuse_cache and SWING_CACHE_FILE.exists():
        with SWING_CACHE_FILE.open("rb") as rfh:
            swing_cache: dict[date, SwingTimingSlice] = pickle.load(rfh)
        print(f"复用 V2/择时缓存：{len(swing_cache)} 日", flush=True)
    else:
        t_sw = time.time()
        swing_cache = _precompute_swing_cache(bars, events, cal, START, args.end)
        with SWING_CACHE_FILE.open("wb") as wfh:
            pickle.dump(swing_cache, wfh)
        print(
            f"预计算 V2/择时缓存完成：{len(swing_cache)} 日 ({time.time() - t_sw:.1f}s)", flush=True
        )

    # 预计算全部去重 BufferRule 的月末 ranking 与 picks
    mp = MomentumParams()
    unique_rules = sorted(
        {e.rule for e in EXPERIMENTS},
        key=lambda r: (r.rank_kind, r.lookback, -1 if r.buffer_rank is None else r.buffer_rank),
    )
    picks_by_rule: dict[BufferRule, dict[date, list[str]]] = {}
    ranks_by_rule: dict[BufferRule, dict[date, list[str]]] = {}
    avg_sold_by_rule: dict[BufferRule, float] = {}
    t_pk = time.time()
    for rule in unique_rules:
        rk_map, pk_map, avg_sold = precompute_monthly_picks(
            bars, universe, cal, mp, rule, START, args.end
        )
        ranks_by_rule[rule] = rk_map
        picks_by_rule[rule] = pk_map
        avg_sold_by_rule[rule] = avg_sold
    print(f"预计算 {len(unique_rules)} 组动量规则完成 ({time.time() - t_pk:.1f}s)", flush=True)

    # 裁剪 slim_bars
    needed_syms: set[str] = set(SwingParams().symbols) | {"QQQ", "SPY"}
    for pk_map in picks_by_rule.values():
        for picks in pk_map.values():
            needed_syms.update(picks)
    slim_bars = {s: bars[s] for s in sorted(needed_syms) if s in bars}
    print(f"裁剪 slim_bars：{len(slim_bars)} 只标的", flush=True)

    # 组装 14 组标准实验 + 8 组高滑点压力测试（5bps 复用标准结果）
    exp_map = {e.key: e for e in EXPERIMENTS}
    all_tasks: list[tuple[Experiment, date, int | None]] = [
        (e, args.end, None) for e in EXPERIMENTS
    ]
    for key in STRESS_KEYS:
        for bps in STRESS_SLIPPAGES_BPS:
            if bps != 5:
                all_tasks.append((exp_map[key], args.end, bps))

    done_map: dict[str, dict[str, Any]] = {}
    todo: list[tuple[Experiment, date, int | None]] = []
    for exp, end_d, slip in all_tasks:
        tag = f"{exp.key}" if slip is None else f"{exp.key}@{slip}bps"
        p_cache = CACHE_DIR / f"{tag}.pkl"
        if args.reuse_cache and p_cache.exists():
            with p_cache.open("rb") as rfh:
                cached = pickle.load(rfh)
            if cached.get("end") == end_iso:
                done_map[tag] = cached
                continue
        todo.append((exp, end_d, slip))

    if todo:
        print(f"启动 {args.workers} 进程并行运行 {len(todo)} 组回测...", flush=True)
        if args.workers <= 1:
            _init(slim_bars, events, universe, swing_cache, picks_by_rule, ranks_by_rule)
            for task in todo:
                r = _run_one(task)
                done_map[r["tag"]] = r
        else:
            with ProcessPoolExecutor(
                max_workers=args.workers,
                initializer=_init,
                initargs=(slim_bars, events, universe, swing_cache, picks_by_rule, ranks_by_rule),
            ) as ex_pool:
                for r in ex_pool.map(_run_one, todo):
                    done_map[r["tag"]] = r

    runs = {e.key: done_map[e.key] for e in EXPERIMENTS}
    stress_runs: dict[tuple[str, int], dict[str, Any]] = {}
    for key in STRESS_KEYS:
        stress_runs[(key, 5)] = runs[key]
        for bps in STRESS_SLIPPAGES_BPS:
            if bps != 5:
                stress_runs[(key, bps)] = done_map[f"{key}@{bps}bps"]

    # 双基线校验
    b0, _, _ = split_metrics(runs["CTRL_base"]["equity"], OOS_START)
    m0, _, _ = split_metrics(runs["CTRL_mom_only"]["equity"], OOS_START)
    assert abs(b0.cagr - BASE_EXPECT_CAGR) <= 0.002, f"CTRL_base CAGR 偏差：{b0.cagr}"
    assert abs(b0.max_drawdown - BASE_EXPECT_MDD) <= 0.002, f"CTRL_base MDD 偏差：{b0.max_drawdown}"
    assert abs(b0.sharpe - BASE_EXPECT_SHARPE) <= 0.02, f"CTRL_base Sharpe 偏差：{b0.sharpe}"
    assert abs(m0.cagr - MOM_EXPECT_CAGR) <= 0.005, f"CTRL_mom_only CAGR 偏差：{m0.cagr}"
    assert abs(m0.max_drawdown - MOM_EXPECT_MDD) <= 0.005, (
        f"CTRL_mom_only MDD 偏差：{m0.max_drawdown}"
    )
    assert abs(m0.sharpe - MOM_EXPECT_SHARPE) <= 0.02, f"CTRL_mom_only Sharpe 偏差：{m0.sharpe}"
    print("双基线复现校验通过！", flush=True)

    def _px(sym: str) -> pd.Series:
        a = bars[sym]["adj_close"]
        return a[(a.index >= pd.Timestamp(START)) & (a.index <= pd.Timestamp(args.end))]

    qqq_eq = buy_and_hold(_px("QQQ"), float(CASH))
    spy_eq = buy_and_hold(_px("SPY"), float(CASH))
    report_text, passed = render_report(
        runs,
        stress_runs,
        avg_sold_by_rule,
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
    print(f"通过全部 4 项门禁的主方案：{passed or '无'}", flush=True)


if __name__ == "__main__":
    main()
