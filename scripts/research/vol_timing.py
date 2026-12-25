"""Issue #160 研究脚本：combo 波动率择时优化（非对称门控与连续波动率缩放）。

设计文档：docs/superpowers/specs/2026-12-25-vol-timing-research-design.md

运行方式（完全离线复用本地 data/parquet，不修改生产代码与配置）：

    TRADING_MODE=sim uv run python scripts/research/vol_timing.py \
        [--workers 6] [--reuse-cache] [--paper-qqq PATH]

输出：docs/research/2026-12-25-vol-timing.md，并缓存中间结果至
data/parquet/research/vol_timing_cache/。
"""

from __future__ import annotations

import argparse
import itertools
import math
import pickle
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, replace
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
from quant.engine.backtester import Backtester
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
    annual_vol,
    merge_weights,
)
from quant.strategies.events import EventCalendar
from quant.strategies.universe import Constituents

ROOT = Path(__file__).resolve().parents[2]
REPORT = ROOT / "docs" / "research" / "2026-12-25-vol-timing.md"
CACHE_DIR = ROOT / "data" / "parquet" / "research" / "vol_timing_cache"
BASE_CACHE_FILE = CACHE_DIR / "base_breakdowns.pkl"

DATA_START = date(2013, 1, 2)
UNIVERSE_START = date(2014, 6, 1)
START = date(2015, 1, 2)
OOS_START = date(2023, 1, 3)
DEFAULT_END = date(2026, 10, 28)
CASH = Decimal("100000")
MAX_MOVE = 0.6

# #47 基线容差校验基准值（docs/research/2026-10-30-combo.md）
BASE_EXPECT_CAGR = 0.244
BASE_EXPECT_MDD = -0.205
BASE_EXPECT_SHARPE = 1.26

RuleKind = Literal[
    "symmetric",
    "none",
    "downside",
    "trend_gated",
    "ewma",
    "continuous",
    "hysteresis",
    "downside_continuous",
]


@dataclass(frozen=True)
class TimingRule:
    """波动率择时研究规则（纯数据配置，可跨进程序列化）。"""

    kind: RuleKind
    vol_window: int = 20
    threshold: float = 0.30
    scale: float = 0.5
    trend_ma: int = 20
    ewma_span: int = 15
    target_vol: float = 0.25
    low_threshold: float = 0.26
    replay_days: int = 250
    min_weight_diff: float | None = None  # None 表示沿用 Combo.min_weight_diff (0.04)

    def needed_trading_days(self) -> int:
        if self.kind == "none":
            return 2
        if self.kind == "trend_gated":
            return max(self.vol_window + 1, self.trend_ma)
        if self.kind == "ewma":
            return max(120, self.ewma_span * 6) + 1
        if self.kind == "hysteresis":
            return self.replay_days + self.vol_window + 1
        return self.vol_window + 1


# ---- 纯函数：择时计算（严格无前视偏差） ----


def downside_annual_vol(close: pd.Series, window: int) -> float | None:
    """与对称正态同量纲的年化下行半波动率：sqrt(2 * mean(min(r, 0)^2) * 252)。"""
    rets = close.pct_change(fill_method=None).dropna().iloc[-window:]
    if len(rets) < window:
        return None
    neg = np.minimum(rets.to_numpy(dtype=float), 0.0)
    return float(math.sqrt(2.0 * float(np.mean(neg * neg)) * TRADING_DAYS))


def ewma_annual_vol(close: pd.Series, span: int) -> float | None:
    """零均值 RiskMetrics EWMA 年化波动率；使用最近 max(120, span*6) 个日收益率暖机。"""
    warmup = max(120, span * 6)
    rets = close.pct_change(fill_method=None).dropna().iloc[-warmup:]
    if len(rets) < span:
        return None
    var = float((rets * rets).ewm(span=span, adjust=False).mean().iloc[-1])
    return math.sqrt(max(var, 0.0) * TRADING_DAYS)


def hysteresis_factor(
    close: pd.Series,
    window: int,
    high: float,
    low: float,
    scale: float,
    replay_days: int = 250,
) -> tuple[float | None, float]:
    """在最近 replay_days 个交易日确定性重放迟滞带状态，返回 (末日 vol_20d, factor)。"""
    rets = close.pct_change(fill_method=None)
    vol_s = rets.rolling(window, min_periods=window).std(ddof=1) * math.sqrt(TRADING_DAYS)
    tail = vol_s.iloc[-replay_days:]
    if tail.empty or pd.isna(tail.iloc[-1]):
        return None, 1.0
    state = 1.0
    for v in tail.to_numpy(dtype=float):
        if math.isnan(v):
            continue
        if state >= 1.0 - 1e-12 and v > high:
            state = scale
        elif state < 1.0 - 1e-12 and v < low:
            state = 1.0
    return float(tail.iloc[-1]), state


def evaluate_timing(close: pd.Series, rule: TimingRule) -> tuple[float | None, float]:
    """根据截至 as_of 的收盘价序列与规则计算 (诊断波动率, 择时系数)。纯函数。"""
    s = close.dropna()
    if rule.kind == "none":
        return annual_vol(s, rule.vol_window), 1.0

    if rule.kind == "symmetric":
        vol = annual_vol(s, rule.vol_window)
        factor = rule.scale if vol is not None and vol > rule.threshold else 1.0
        return vol, factor

    if rule.kind == "downside":
        vol = downside_annual_vol(s, rule.vol_window)
        factor = rule.scale if vol is not None and vol > rule.threshold else 1.0
        return vol, factor

    if rule.kind == "trend_gated":
        vol = annual_vol(s, rule.vol_window)
        if vol is None or len(s) < rule.trend_ma:
            return vol, 1.0
        sma = float(s.iloc[-rule.trend_ma :].mean())
        below_ma = float(s.iloc[-1]) < sma
        factor = rule.scale if vol > rule.threshold and below_ma else 1.0
        return vol, factor

    if rule.kind == "ewma":
        vol = ewma_annual_vol(s, rule.ewma_span)
        factor = rule.scale if vol is not None and vol > rule.threshold else 1.0
        return vol, factor

    if rule.kind == "continuous":
        vol = annual_vol(s, rule.vol_window)
        if vol is None or vol <= 1e-12:
            return vol, 1.0
        factor = min(1.0, max(rule.scale, rule.target_vol / vol))
        return vol, factor

    if rule.kind == "downside_continuous":
        vol = downside_annual_vol(s, rule.vol_window)
        if vol is None or vol <= 1e-12:
            return vol, 1.0
        factor = min(1.0, max(rule.scale, rule.target_vol / vol))
        return vol, factor

    if rule.kind == "hysteresis":
        return hysteresis_factor(
            s,
            rule.vol_window,
            rule.threshold,
            rule.low_threshold,
            rule.scale,
            rule.replay_days,
        )

    raise ValueError(f"未知择时规则：{rule.kind}")


class VolTimingCombo(Combo):
    """研究专用 Combo 子类：复用双子仓计算，仅替换波动率择时系数与可选死区阈值。"""

    def __init__(
        self,
        calendar: TradingCalendar | None,
        rule: TimingRule,
        base_cache: Mapping[date, ComboBreakdown] | None = None,
    ) -> None:
        super().__init__(calendar)
        self._rule = rule
        self._base_cache = base_cache
        if rule.min_weight_diff is not None:
            # 实例属性覆盖类属性 Combo.min_weight_diff，Backtester.__init__ 自动读取
            self.min_weight_diff = rule.min_weight_diff  # type: ignore[misc]

    def warmup_days(self, params: Mapping[str, Any]) -> int:
        return max(super().warmup_days(params), self._rule.needed_trading_days())

    def breakdown(self, ctx: Context) -> ComboBreakdown:
        base = (
            self._base_cache[ctx.as_of]
            if self._base_cache is not None and ctx.as_of in self._base_cache
            else super().breakdown(ctx)
        )
        p = ComboParams.from_mapping(ctx.params)
        need = self._rule.needed_trading_days()
        cal_days = int((need + 10) * 1.6) + 20
        start = ctx.as_of - timedelta(days=cal_days)
        close = ctx.field([p.vol_symbol], "close", start)[p.vol_symbol]
        vol, factor = evaluate_timing(close, self._rule)
        weights = merge_weights(
            base.momentum,
            base.swing,
            p.momentum_weight,
            p.swing_weight,
            factor,
        )
        return replace(base, factor=factor, vol=vol, weights=weights)


# ---- 实验矩阵 ----


@dataclass(frozen=True)
class Experiment:
    key: str
    label: str
    family: str
    rule: TimingRule
    neighbors: tuple[str, ...] = ()
    exploratory: bool = False


EXPERIMENTS: tuple[Experiment, ...] = (
    # 对照组
    Experiment("CTRL_base", "现行基线（20d 对称 >30% → 0.5）", "对照", TimingRule("symmetric")),
    Experiment("CTRL_no_timing", "无择时对照（恒定 1.0）", "对照", TimingRule("none")),
    # A1: 下行半波动率
    Experiment(
        "A1_downside_30",
        "A1 下行半波动率（30%）",
        "A1",
        TimingRule("downside", threshold=0.30),
        neighbors=("A1_downside_25", "A1_downside_35"),
    ),
    Experiment(
        "A1_downside_25",
        "A1 相邻：下行 25%",
        "A1-相邻",
        TimingRule("downside", threshold=0.25),
    ),
    Experiment(
        "A1_downside_35",
        "A1 相邻：下行 35%",
        "A1-相邻",
        TimingRule("downside", threshold=0.35),
    ),
    # A2: 波动率 + 趋势联合门控
    Experiment(
        "A2_trend_ma20",
        "A2 联合门控（vol>30% 且 <MA20）",
        "A2",
        TimingRule("trend_gated", threshold=0.30, trend_ma=20),
        neighbors=("A2_trend_ma20_t25", "A2_trend_ma20_t35", "A2_trend_ma50"),
    ),
    Experiment(
        "A2_trend_ma50",
        "A2 联合门控（vol>30% 且 <MA50）",
        "A2",
        TimingRule("trend_gated", threshold=0.30, trend_ma=50),
        neighbors=("A2_trend_ma20", "A2_trend_ma50_t25"),
    ),
    Experiment(
        "A2_trend_ma20_t25",
        "A2 相邻：MA20 / 25%",
        "A2-相邻",
        TimingRule("trend_gated", threshold=0.25, trend_ma=20),
    ),
    Experiment(
        "A2_trend_ma20_t35",
        "A2 相邻：MA20 / 35%",
        "A2-相邻",
        TimingRule("trend_gated", threshold=0.35, trend_ma=20),
    ),
    Experiment(
        "A2_trend_ma50_t25",
        "A2 相邻：MA50 / 25%",
        "A2-相邻",
        TimingRule("trend_gated", threshold=0.25, trend_ma=50),
    ),
    # A3: EWMA 波动率
    Experiment(
        "A3_ewma_15",
        "A3 EWMA 波动率（span=15, 30%）",
        "A3",
        TimingRule("ewma", ewma_span=15, threshold=0.30),
        neighbors=("A3_ewma_10", "A3_ewma_20"),
    ),
    Experiment(
        "A3_ewma_10",
        "A3 相邻：EWMA span=10",
        "A3-相邻",
        TimingRule("ewma", ewma_span=10, threshold=0.30),
    ),
    Experiment(
        "A3_ewma_20",
        "A3 相邻：EWMA span=20",
        "A3-相邻",
        TimingRule("ewma", ewma_span=20, threshold=0.30),
    ),
    # B1: 连续波动率目标化（含死区对照）
    Experiment(
        "B1_cont_20_d04",
        "B1 连续缩放（target=20%, diff=0.04）",
        "B1",
        TimingRule("continuous", target_vol=0.20, min_weight_diff=0.04),
        neighbors=("B1_cont_25_d04",),
    ),
    Experiment(
        "B1_cont_25_d04",
        "B1 连续缩放（target=25%, diff=0.04）",
        "B1",
        TimingRule("continuous", target_vol=0.25, min_weight_diff=0.04),
        neighbors=("B1_cont_20_d04", "B1_cont_30_d04"),
    ),
    Experiment(
        "B1_cont_30_d04",
        "B1 连续缩放（target=30%, diff=0.04）",
        "B1",
        TimingRule("continuous", target_vol=0.30, min_weight_diff=0.04),
        neighbors=("B1_cont_25_d04",),
    ),
    Experiment(
        "B1_cont_20_d02",
        "B1 连续缩放（target=20%, diff=0.02）",
        "B1-低死区",
        TimingRule("continuous", target_vol=0.20, min_weight_diff=0.02),
        neighbors=("B1_cont_25_d02",),
    ),
    Experiment(
        "B1_cont_25_d02",
        "B1 连续缩放（target=25%, diff=0.02）",
        "B1-低死区",
        TimingRule("continuous", target_vol=0.25, min_weight_diff=0.02),
        neighbors=("B1_cont_20_d02",),
    ),
    # B2: 迟滞带
    Experiment(
        "B2_hyst_30_26",
        "B2 迟滞带（30% 减 / 26% 复）",
        "B2",
        TimingRule("hysteresis", threshold=0.30, low_threshold=0.26),
        neighbors=("B2_hyst_30_24",),
    ),
    Experiment(
        "B2_hyst_30_24",
        "B2 相邻：迟滞带（30% / 24%）",
        "B2-相邻",
        TimingRule("hysteresis", threshold=0.30, low_threshold=0.24),
    ),
    # C1: 探索组
    Experiment(
        "C1_downside_cont_25",
        "C1 探索：下行连续（target=25%, diff=0.02）",
        "探索",
        TimingRule("downside_continuous", target_vol=0.25, min_weight_diff=0.02),
        exploratory=True,
    ),
)


# ---- 离线数据加载（完整复刻 #47 校验口径） ----


def load_validated_local_bars(
    store: ParquetStore,
    cal: TradingCalendar,
    symbols: set[str],
    end: date,
) -> tuple[dict[str, pd.DataFrame], list[str], dict[str, str]]:
    """从本地 ParquetStore 读取并逐只运行 validate_bars，剔除缺失与校验未通过标的。"""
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


# ---- 进程池回测 ----

_CTX: dict[str, Any] = {}


def _precompute_base_breakdowns(
    bars: Mapping[str, pd.DataFrame],
    events: EventCalendar,
    universe: Constituents,
    cal: TradingCalendar,
    start: date,
    end: date,
) -> dict[date, ComboBreakdown]:
    """预计算所有交易日的双子仓权重（动量仓与 V2 仓均独立于择时系数，与逐次重算完全等价）。"""
    from quant.engine.backtester import field_loader_from_bars

    combo = Combo(cal)
    floader = field_loader_from_bars(bars)

    def _bloader(syms: Sequence[str], s: date | None, e: date) -> pd.DataFrame:
        return floader(syms, "close", s, e)

    out: dict[date, ComboBreakdown] = {}
    for d in cal.trading_days(start, end):
        ctx = Context(
            as_of=d,
            loader=_bloader,
            params={},
            field_loader=floader,
            events=events,
            universe=universe,
        )
        out[d] = combo.breakdown(ctx)
    return out


def _init(
    bars: Mapping[str, pd.DataFrame],
    events: EventCalendar,
    universe: Constituents,
    base_cache: Mapping[date, ComboBreakdown],
) -> None:
    settings = load_settings()
    ex = settings.executor
    _CTX.update(
        bars=bars,
        events=events,
        universe=universe,
        base_cache=base_cache,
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
    strat = VolTimingCombo(c["cal"], exp.rule, base_cache=c["base_cache"])
    bt = Backtester(
        strat,
        c["bars"],
        c["cal"],
        c["costs"],
        CASH,
        c["plan"],
        {},
        benchmark=None,
        events=c["events"],
        universe=c["universe"],
    )
    res = bt.run(START, end)
    factors = pd.Series(
        {pd.Timestamp(d): attr.timing_factor for d, attr in res.attribution.items()},
        dtype=float,
    ).sort_index()
    invested = res.weights.sum(axis=1)
    diffs = factors.diff().abs().dropna()
    reduced_pct = float((factors < 1.0 - 1e-9).mean()) if len(factors) else 0.0
    switches = int((diffs >= 0.05).sum()) if len(diffs) else 0
    cum_factor_chg = float(diffs.sum()) if len(diffs) else 0.0
    avg_invested = float(invested.mean()) if len(invested) else 0.0
    # 交易日 d 的收盘持仓反映的是 d-1 日收盘信号于 d 日开盘执行后的仓位，需前移 1 个交易日对齐
    effective_factor = factors.reindex(invested.index).shift(1)
    reduced_mask = effective_factor < 1.0 - 1e-9
    avg_inv_reduced = (
        float(invested.loc[reduced_mask].dropna().mean())
        if bool(reduced_mask.any())
        else float("nan")
    )
    print(f"  [{exp.key}] 完成 ({time.time() - t0:.1f}s)", flush=True)
    out = {
        "key": exp.key,
        "end": end.isoformat(),
        "label": exp.label,
        "family": exp.family,
        "equity": res.equity,
        "turnover": res.metrics.turnover,
        "stats": trade_stats(round_trips(res.fills)),
        "reduced_pct": reduced_pct,
        "switches": switches,
        "cum_factor_chg": cum_factor_chg,
        "avg_invested": avg_invested,
        "avg_inv_reduced": avg_inv_reduced,
        "avg_factor": float(factors.mean()) if len(factors) else 1.0,
    }
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    with (CACHE_DIR / f"{exp.key}.pkl").open("wb") as wfh:
        pickle.dump(out, wfh)
    return out


# ---- 评估与门禁 ----


def split_metrics(equity: pd.Series, oos_start: date) -> tuple[Metrics, Metrics, Metrics]:
    ts = pd.Timestamp(oos_start)
    ins = equity[equity.index < ts]
    oos = equity[equity.index >= ins.index[-1]]
    return compute_metrics(equity), compute_metrics(ins), compute_metrics(oos)


def subperiod_return_mdd(equity: pd.Series, start: date, end: date) -> tuple[float, float]:
    sub = equity.loc[pd.Timestamp(start) : pd.Timestamp(end)]
    if len(sub) < 2:
        return float("nan"), float("nan")
    ret = float(sub.iloc[-1] / sub.iloc[0] - 1.0)
    mdd = float((sub / sub.cummax() - 1.0).min())
    return ret, mdd


def evaluate_gate(
    exp: Experiment,
    split: Mapping[str, tuple[Metrics, Metrics, Metrics]],
    runs: Mapping[str, dict[str, Any]],
    qqq_split: tuple[Metrics, Metrics, Metrics],
) -> dict[str, bool]:
    """执行设计文档 4.3 节的 4 项晋级建议门禁。"""
    f, i, o = split[exp.key]
    bf, bi, bo = split["CTRL_base"]
    neighbors = [split[k][0] for k in exp.neighbors if k in split]
    c_checks = combo_checks(f, qqq_split[0], i, qqq_split[1], o, qqq_split[2], neighbors)
    gate1 = all(c_checks.values())
    gate2 = (
        i.sharpe >= bi.sharpe - 1e-9
        and i.calmar >= bi.calmar - 1e-9
        and o.sharpe >= bo.sharpe - 1e-9
        and o.calmar >= bo.calmar - 1e-9
        and f.sharpe >= bf.sharpe + 0.03 - 1e-9
    )
    gate3 = f.max_drawdown >= bf.max_drawdown - 0.02 - 1e-9
    gate4 = runs[exp.key]["turnover"] <= runs["CTRL_base"]["turnover"] + 1.5 + 1e-9
    return {
        "G1_combo_checks": gate1,
        "G2_dual_oos_lift": gate2,
        "G3_mdd_guard": gate3,
        "G4_turnover_guard": gate4,
    }


def paper_window_overlay(
    qqq_close: pd.Series,
    start: date = date(2026, 11, 2),
    end: date = date(2026, 12, 24),
) -> list[dict[str, Any]]:
    """对模拟盘真实震荡期（2026-11-02 ~ 12-24）做只读定性择时轨迹对照（不参与优选打分）。"""
    s = qqq_close.sort_index()
    warmup_days = int((s.index < pd.Timestamp(start)).sum())
    if warmup_days < 271:
        print(
            f"警告：paper_window_overlay 暖机交易日仅 {warmup_days} 天（不足 271 天），"
            "迟滞带与 EWMA 初期状态可能受限",
            flush=True,
        )
    days = [ts for ts in s.index if pd.Timestamp(start) <= ts <= pd.Timestamp(end)]
    rows: list[dict[str, Any]] = []
    seen_rules: set[str] = set()
    for exp in EXPERIMENTS:
        if exp.key.endswith("_d02"):
            continue  # 择时系数序列与 _d04 相同
        if exp.key in seen_rules:
            continue
        seen_rules.add(exp.key)
        facs: list[tuple[date, float]] = []
        for ts in days:
            sub = s.loc[:ts]
            _, f = evaluate_timing(sub, exp.rule)
            facs.append((ts.date(), f))
        f_vals = [f for _, f in facs]
        reduced_days = sum(1 for f in f_vals if f < 1.0 - 1e-9)
        first_red = next((d.isoformat() for d, f in facs if f < 1.0 - 1e-9), "—")
        # 首次减仓之后的首次恢复全仓（factor >= 1.0 - 1e-9）
        seen_red = False
        first_rec = "—"
        for d, f in facs:
            if f < 1.0 - 1e-9:
                seen_red = True
            elif seen_red and f >= 1.0 - 1e-9:
                first_rec = d.isoformat()
                break
        switches = sum(1 for a, b in itertools.pairwise(f_vals) if abs(b - a) >= 0.05)
        rows.append(
            {
                "key": exp.key,
                "label": exp.label,
                "reduced_days": reduced_days,
                "total_days": len(facs),
                "avg_factor": float(np.mean(f_vals)) if f_vals else 1.0,
                "first_reduced": first_red,
                "first_recovered": first_rec,
                "switches": switches,
            }
        )
    return rows


# ---- 报告输出 ----


def _pct(x: float) -> str:
    return "—" if math.isnan(x) else f"{x:.1%}"


def _num(x: float) -> str:
    return "—" if math.isnan(x) else f"{x:.2f}"


def _yearly(eq: pd.Series) -> pd.Series:
    y = eq.groupby(pd.DatetimeIndex(eq.index).year).agg(lambda s: s.iloc[-1])
    return y.pct_change().fillna(y.iloc[0] / eq.iloc[0] - 1)


def write_report(
    runs: Mapping[str, dict[str, Any]],
    bench: Mapping[str, pd.Series],
    end: date,
    valid_count: int,
    missing_count: int,
    invalid_count: int,
    overlay_rows: list[dict[str, Any]] | None,
) -> list[str]:
    split = {k: split_metrics(r["equity"], OOS_START) for k, r in runs.items()}
    bsplit = {k: split_metrics(v, OOS_START) for k, v in bench.items()}
    q = bsplit["QQQ"]

    gates: dict[str, dict[str, bool]] = {}
    passed_keys: list[str] = []
    for exp in EXPERIMENTS:
        if exp.key.startswith("CTRL_") or exp.family.endswith("相邻") or exp.exploratory:
            continue
        g = evaluate_gate(exp, split, runs, q)
        gates[exp.key] = g
        if all(g.values()):
            passed_keys.append(exp.key)

    bf, _, _ = split["CTRL_base"]
    verdict = (
        f"有 {len(passed_keys)} 个主方案通过全部 4 项晋级门禁：{', '.join(passed_keys)}"
        "（仅建议进入后续模拟盘影子跟踪/立项评审，不直接改线上）"
        if passed_keys
        else "无主方案同时通过全部 4 项晋级门禁，建议维持现行 `combo` 波动率择时规则"
        "（`vol_20d > 30% → 0.5`）不变。"
    )

    lines = [
        "# Issue #160 研究报告：`combo` 波动率择时优化对照回测",
        "",
        f"生成时间：{datetime.now(UTC):%Y-%m-%d %H:%M} UTC。设计文档：`docs/superpowers/specs/"
        "2026-12-25-vol-timing-research-design.md`；脚本：`scripts/research/vol_timing.py`。",
        "",
        f"- 回测区间：`{START}` ~ `{end}`（样本内 `2015–2022`，历史伪样本外 `2023–2026-10`）；"
        "初始资金 `$100,000`；成本同 `#47`。",
        f"- 离线数据口径：有效标的 `{valid_count}` 只，缺失 `{missing_count}` 只，"
        f"校验剔除 `{invalid_count}` 只（完整复刻 `#47`）。",
        f"- 基线复现核验：`CTRL_base` 全区间 CAGR `{_pct(bf.cagr)}`、"
        f"MDD `{_pct(bf.max_drawdown)}`、Sharpe `{_num(bf.sharpe)}`、"
        f"Turnover `{_num(runs['CTRL_base']['turnover'])}`"
        "（对照 `#47`：`24.4%` / `-20.5%` / `1.26` / `10.72`）。",
        "",
        "## 一、核心结论",
        "",
        f"**结论**：{verdict}",
        "",
        "## 二、全部方案绩效对比（全区间 / 2015–2022 样本内 / 2023–2026 伪样本外）",
        "",
        "| 代号 | 方案 | 累计 | 年化 | 最大回撤 | 夏普 | 卡玛 | 波动 | 换手 | "
        "2015–2022 (年化/夏普/回撤) | 2023–2026 (年化/夏普/回撤) |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|",
    ]

    for exp in EXPERIMENTS:
        f, i, o = split[exp.key]
        r = runs[exp.key]
        lines.append(
            f"| `{exp.key}` | {exp.label} | {_pct(f.total_return)} | {_pct(f.cagr)} | "
            f"{_pct(f.max_drawdown)} | {_num(f.sharpe)} | {_num(f.calmar)} | "
            f"{_pct(f.volatility)} | {_num(r['turnover'])} | "
            f"{_pct(i.cagr)} / {_num(i.sharpe)} / {_pct(i.max_drawdown)} | "
            f"{_pct(o.cagr)} / {_num(o.sharpe)} / {_pct(o.max_drawdown)} |"
        )
    for bname in ("QQQ", "SPY"):
        f, i, o = bsplit[bname]
        lines.append(
            f"| `BENCH_{bname}` | 基准：持有 {bname} | {_pct(f.total_return)} | {_pct(f.cagr)} | "
            f"{_pct(f.max_drawdown)} | {_num(f.sharpe)} | {_num(f.calmar)} | "
            f"{_pct(f.volatility)} | — | "
            f"{_pct(i.cagr)} / {_num(i.sharpe)} / {_pct(i.max_drawdown)} | "
            f"{_pct(o.cagr)} / {_num(o.sharpe)} / {_pct(o.max_drawdown)} |"
        )

    def _mark(ok: bool) -> str:
        return "✅" if ok else "❌"

    lines += [
        "",
        "## 三、主方案晋级门禁逐项判定",
        "",
        "| 代号 | G1 `#47` 5 项全过 | G2 双区间夏普&卡玛不劣且全区间夏普≥+0.03 | "
        "G3 回撤不恶化超2pct | G4 换手增量≤+1.5 | 综合判定 |",
        "|---|---|---|---|---|---|",
    ]
    for k, g in gates.items():
        all_ok = all(g.values())
        lines.append(
            f"| `{k}` | {_mark(g['G1_combo_checks'])} | {_mark(g['G2_dual_oos_lift'])} | "
            f"{_mark(g['G3_mdd_guard'])} | {_mark(g['G4_turnover_guard'])} | "
            f"{'**通过**' if all_ok else '未通过'} |"
        )

    lines += [
        "",
        "## 四、择时诊断与交易统计（含 2020 疫情 V 反）",
        "",
        "| 代号 | 减仓天数占比 | 平均系数 | 大幅切换次(≥0.05) | 累计系数变动 Σ|Δf| | "
        "平均实际仓位 | 减仓生效日仓位 | 笔数 / 胜率 / 盈亏比 | 2020-02~06 收益 / 回撤 |",
        "|---|---:|---:|---:|---:|---:|---:|---|---|",
    ]
    for exp in EXPERIMENTS:
        r = runs[exp.key]
        st = r["stats"]
        c_ret, c_mdd = subperiod_return_mdd(r["equity"], date(2020, 2, 19), date(2020, 6, 30))
        lines.append(
            f"| `{exp.key}` | {_pct(r['reduced_pct'])} | {_num(r['avg_factor'])} | "
            f"{r['switches']} | {_num(r['cum_factor_chg'])} | {_pct(r['avg_invested'])} | "
            f"{_pct(r['avg_inv_reduced'])} | "
            f"{st['count']} / {_pct(float(st['win_rate']))} / {_num(float(st['payoff']))} | "
            f"{_pct(c_ret)} / {_pct(c_mdd)} |"
        )

    focus_keys = [
        "CTRL_base",
        "CTRL_no_timing",
        "A1_downside_30",
        "A2_trend_ma20",
        "A2_trend_ma50",
        "A3_ewma_15",
        "B1_cont_25_d04",
        "B1_cont_25_d02",
        "B2_hyst_30_26",
        "C1_downside_cont_25",
    ]
    focus_years = [2018, 2020, 2022, 2024, 2025, 2026]
    yr_map = {k: _yearly(runs[k]["equity"]) for k in focus_keys}
    yr_map["QQQ"] = _yearly(bench["QQQ"])
    yr_map["SPY"] = _yearly(bench["SPY"])

    lines += [
        "",
        "## 五、关键高波动/危机年份逐年收益对比",
        "",
        "| 年份 | " + " | ".join(f"`{k}`" for k in focus_keys) + " | QQQ | SPY |",
        "|---|" + "---:|" * (len(focus_keys) + 2),
    ]
    for y in focus_years:
        vals = [_pct(float(yr_map[k].get(y, float("nan")))) for k in (*focus_keys, "QQQ", "SPY")]
        lines.append(f"| {y} | " + " | ".join(vals) + " |")

    if overlay_rows:
        lines += [
            "",
            "## 六、补充定性对照：2026-11-02 ~ 2026-12-24 真实模拟盘震荡期择时轨迹",
            "",
            "说明：仅使用真实 `QQQ` 收盘价序列回放各择时规则的 `factor(t)`，**不参与优选打分**。",
            "",
            "| 代号 | 减仓天数 | 平均系数 | 首次减仓日 | 首次恢复全仓日 | 大幅切换次 |",
            "|---|---:|---:|---|---|---:|",
        ]
        for row in overlay_rows:
            lines.append(
                f"| `{row['key']}` | {row['reduced_days']}/{row['total_days']} | "
                f"{_num(row['avg_factor'])} | {row['first_reduced']} | "
                f"{row['first_recovered']} | {row['switches']} |"
            )

    lines += [
        "",
        "## 七、研究局限与风控纪律",
        "",
        "- 与 `#47` 相同，历史成分股存在一定退市/被收购缺失（幸存者偏差），"
        "但本实验所有方案共享同一份数据与双子仓，横向对比口径完全一致。",
        "- 2023–2026-10 区间在 `#47` 及本次多组对照中已被反复审视，属于历史伪样本外；"
        "任何通过门禁的方案均需经过独立审查与未来模拟盘影子验证，严禁直接替换线上实盘/模拟盘参数。",
        "",
    ]

    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text("\n".join(lines), encoding="utf-8")
    return passed_keys


def _verify_baseline(runs: Mapping[str, dict[str, Any]]) -> None:
    f, _, _ = split_metrics(runs["CTRL_base"]["equity"], OOS_START)
    if (
        abs(f.cagr - BASE_EXPECT_CAGR) > 0.002
        or abs(f.max_drawdown - BASE_EXPECT_MDD) > 0.002
        or abs(f.sharpe - BASE_EXPECT_SHARPE) > 0.02
    ):
        raise RuntimeError(
            f"CTRL_base 未复现 #47 基线：实测 CAGR={f.cagr:.3f}, MDD={f.max_drawdown:.3f}, "
            f"Sharpe={f.sharpe:.2f}；预期 {BASE_EXPECT_CAGR:.3f} / {BASE_EXPECT_MDD:.3f} / "
            f"{BASE_EXPECT_SHARPE:.2f}"
        )


def _load_paper_qqq(path: Path) -> pd.Series:
    df = pd.read_parquet(path) if path.suffix == ".parquet" else pd.read_csv(path)
    idx = (
        pd.DatetimeIndex(pd.to_datetime(df["date"]))
        if "date" in df.columns
        else pd.DatetimeIndex(pd.to_datetime(df.index))
    )
    if idx.tz is not None:
        idx = idx.tz_localize(None)
    df = df.set_index(idx)
    col = "adj_close" if "adj_close" in df.columns else "close"
    return df[col].astype(float).sort_index()


def main() -> int:
    ap = argparse.ArgumentParser(description="Issue #160: combo 波动率择时优化对照回测")
    ap.add_argument("--end", type=date.fromisoformat, default=DEFAULT_END)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--reuse-cache", action="store_true", help="复用已缓存的回测结果重新生成报告")
    ap.add_argument(
        "--paper-qqq",
        type=Path,
        default=None,
        help="可选：含 2026-11~12 的 QQQ CSV/Parquet",
    )
    args = ap.parse_args()

    settings = load_settings()
    cal = get_calendar()
    store = ParquetStore(settings.data_dir)
    universe = load_constituents(constituents_path(settings.data_dir))
    fixed = set(Combo(cal).symbols({})) | {"SPY", "QQQ"}
    all_syms = set(universe.all_symbols(UNIVERSE_START, args.end)) | fixed

    print(f"加载并校验本地数据（截至 {args.end}，共 {len(all_syms)} 只候选）...", flush=True)
    bars, missing, invalid = load_validated_local_bars(store, cal, all_syms, args.end)
    print(f"有效 {len(bars)} 只，缺失 {len(missing)} 只，校验剔除 {len(invalid)} 只", flush=True)

    def _px(sym: str) -> pd.Series:
        a = bars[sym]["adj_close"]
        return a[(a.index >= pd.Timestamp(START)) & (a.index <= pd.Timestamp(args.end))]

    bench: dict[str, pd.Series] = {
        s: buy_and_hold(_px(s), float(CASH)) for s in ("QQQ", "SPY") if s in bars
    }

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    end_iso = args.end.isoformat()
    runs: dict[str, dict[str, Any]] = {}
    todo: list[Experiment] = []
    for exp in EXPERIMENTS:
        p = CACHE_DIR / f"{exp.key}.pkl"
        if args.reuse_cache and p.exists():
            with p.open("rb") as rfh:
                cached = pickle.load(rfh)
            if cached.get("end") == end_iso:
                runs[exp.key] = cached
                continue
        todo.append(exp)

    if todo:
        events = load_local_events(settings.data_dir)
        t0 = time.time()
        base_cache: dict[date, ComboBreakdown] | None = None
        if BASE_CACHE_FILE.exists():
            with BASE_CACHE_FILE.open("rb") as rfh:
                loaded_base = pickle.load(rfh)
            if isinstance(loaded_base, dict) and loaded_base.get("end") == end_iso:
                print(f"复用基线双子仓缓存：{BASE_CACHE_FILE}", flush=True)
                base_cache = loaded_base["data"]
            elif isinstance(loaded_base, dict) and loaded_base and args.end in loaded_base:
                print(f"复用基线双子仓缓存：{BASE_CACHE_FILE}", flush=True)
                base_cache = loaded_base
        if base_cache is None:
            print("预计算双子仓基线权重（一次计算，全部方案共享）...", flush=True)
            base_cache = _precompute_base_breakdowns(bars, events, universe, cal, START, args.end)
            with BASE_CACHE_FILE.open("wb") as wfh:
                pickle.dump({"end": end_iso, "data": base_cache}, wfh)
            print(f"预计算完成（{len(base_cache)} 个交易日，{time.time() - t0:.1f}s）", flush=True)
        # 仅向 Backtester 传入实际会被选中的标的 + 固定标的，大幅加速宽表构建
        used_syms = set(fixed)
        for bd in base_cache.values():
            used_syms.update(bd.momentum)
            used_syms.update(bd.swing)
        slim_bars = {s: bars[s] for s in sorted(used_syms) if s in bars}
        print(
            f"并行运行 {len(todo)} 组回测（workers={args.workers}，"
            f"有效交易标的 {len(slim_bars)} 只）...",
            flush=True,
        )
        with ProcessPoolExecutor(
            max_workers=args.workers,
            initializer=_init,
            initargs=(slim_bars, events, universe, base_cache),
        ) as pool:
            for r in pool.map(_run_one, [(exp, args.end) for exp in todo]):
                runs[r["key"]] = r
        print(f"全部回测完成，总耗时 {time.time() - t0:.1f}s", flush=True)

    _verify_baseline(runs)
    overlay = paper_window_overlay(_load_paper_qqq(args.paper_qqq)) if args.paper_qqq else None
    passed = write_report(runs, bench, args.end, len(bars), len(missing), len(invalid), overlay)
    print(f"报告已生成：{REPORT}", flush=True)
    print(f"通过全部 4 项门禁的主方案：{passed or '无'}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
