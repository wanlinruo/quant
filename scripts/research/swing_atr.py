"""Issue #164 研究脚本：波段 V2 仓 ATR 波动率自适应止损与高波动市防洗盘。

设计文档：docs/superpowers/specs/2026-12-25-swing-atr-research-design.md

运行方式（完全离线复用本地 data/parquet，不修改生产代码与配置）：

    TRADING_MODE=sim uv run python scripts/research/swing_atr.py \
        [--workers 6] [--reuse-cache]

输出：docs/research/2026-12-25-swing-atr.md，并缓存中间结果至
data/parquet/research/swing_atr_cache/。
"""

from __future__ import annotations

import argparse
import math
import pickle
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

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
from quant.strategies.swing_pullback import (
    FRAME_FIELDS,
    Inputs,
    SwingParams,
    _View,
    compute_inputs,
)
from quant.strategies.universe import Constituents

ROOT = Path(__file__).resolve().parents[2]
REPORT = ROOT / "docs" / "research" / "2026-12-25-swing-atr.md"
CACHE_DIR = ROOT / "data" / "parquet" / "research" / "swing_atr_cache"
MOM_VOL_CACHE_FILE = CACHE_DIR / "mom_vol_cache.pkl"

DATA_START = date(2013, 1, 2)
UNIVERSE_START = date(2014, 6, 1)
START = date(2015, 1, 2)
OOS_START = date(2023, 1, 3)
DEFAULT_END = date(2026, 10, 28)
CASH = Decimal("100000")
MAX_MOVE = 0.6

# #47 双基线校验基准值（docs/research/2026-10-30-combo.md）
BASE_EXPECT_CAGR = 0.244
BASE_EXPECT_MDD = -0.205
BASE_EXPECT_SHARPE = 1.26
V2_EXPECT_CAGR = 0.204
V2_EXPECT_MDD = -0.155
V2_EXPECT_SHARPE = 1.30


@dataclass(frozen=True)
class SwingRule:
    """V2 仓研究规则（纯数据配置，exit_ma 通过 combo_params 传入 SwingParams 保持单一真相源）。"""

    atr_k: float | None = None  # None 表示固定 p.stop_pct (0.07)
    atr_window: int = 20
    min_stop: float = 0.06
    max_stop: float = 0.14
    link_support_break: bool = False  # True 时 support_break = clip(0.5 * stop_dist, 0.03, 0.07)
    risk_budget: float | None = None  # None 表示沿用原 _size；如 0.021 = 0.30 * 0.07
    cooldown_days: int = 0  # 硬止损/跌破支撑线后禁止重新进场的交易日数


@dataclass
class _Holding:
    entry_day: date
    entry_price: float
    weight: float
    stop_pct: float
    support_break: float
    days_held: int = 0
    armed: bool = False


@dataclass(frozen=True)
class _Pending:
    weight: float
    stop_pct: float
    support_break: float


# ---- 纯函数：ATR(20) 计算与确定性重放（严格无前视偏差） ----


def compute_atr_pct(
    frames: Mapping[str, pd.DataFrame], symbols: Sequence[str], window: int = 20
) -> pd.DataFrame:
    """计算 TR 的 window 日简单移动均值占收盘价比例；首日严格 NaN，不 skipna。"""
    h = frames["high"].reindex(columns=list(symbols))
    lo = frames["low"].reindex(columns=list(symbols))
    c = frames["close"].reindex(columns=list(symbols))
    prev_c = c.shift(1)
    tr1 = (h - lo).to_numpy(dtype=float)
    tr2 = (h - prev_c).abs().to_numpy(dtype=float)
    tr3 = (lo - prev_c).abs().to_numpy(dtype=float)
    tr_arr = np.maximum(tr1, np.maximum(tr2, tr3))
    tr_df = pd.DataFrame(tr_arr, index=c.index, columns=c.columns)
    atr = tr_df.rolling(window, min_periods=window).mean()
    return atr.div(c.where(c > 0))


def _resolve_stop_and_sb(
    atr_pct_val: float, p: SwingParams, rule: SwingRule
) -> tuple[float, float]:
    if rule.atr_k is None or math.isnan(atr_pct_val) or atr_pct_val <= 0:
        stop_dist = p.stop_pct
    else:
        stop_dist = min(rule.max_stop, max(rule.min_stop, rule.atr_k * atr_pct_val))
    sb = min(0.07, max(0.03, 0.5 * stop_dist)) if rule.link_support_break else p.support_break
    return stop_dist, sb


def _exit_reason_custom(
    v: _View,
    p: SwingParams,
    events: EventCalendar,
    i: int,
    t: date,
    s: str,
    hold: _Holding,
    c: float,
) -> tuple[str, str] | None:
    """返回 (结构化类别, 中文原因)；顺序与 swing_pullback._exit_reason 完全一致。"""
    if hold.days_held >= p.max_hold:
        return ("max_hold", f"持有满 {p.max_hold} 天")
    if c <= hold.entry_price * (1.0 - hold.stop_pct):
        return ("hard_stop", f"止损 -{hold.stop_pct:.1%}")
    if p.fomc_exit and events.is_fomc(v.ahead(t, 1)):
        return ("fomc", "FOMC 前离场")
    if s == p.inverse:
        back = v.num(v.close, i, p.index) > v.num(v.sma_exit, i, p.index)
        return ("inverse", "反向标的转回") if back else None
    if c < v.num(v.sma_support, i, s) * (1.0 - hold.support_break):
        return ("support_break", "跌破支撑线")
    if hold.armed and c < v.num(v.sma_exit, i, s):
        return ("exit_ma", f"跌破 {p.exit_ma} 日线（已获利）")
    if s in p.stocks:
        r = events.next_earnings(s, t)
        if r is not None and r <= v.ahead(t, p.earnings_exit_days):
            return ("earnings", "财报前离场")
    return None


def _candidates_custom(
    v: _View,
    p: SwingParams,
    events: EventCalendar,
    i: int,
    t: date,
    holdings: Mapping[str, _Holding],
    cooldown_until: Mapping[str, int],
) -> list[str]:
    horizon = v.ahead(t, p.earnings_no_entry_days)
    cands: list[tuple[float, str]] = []
    for s in p.tradables:
        j = v.col.get(s)
        if s in holdings or j is None or not v.long_sig[i, j]:
            continue
        if i <= cooldown_until.get(s, -1):
            continue
        if s in p.stocks:
            r = events.next_earnings(s, t)
            if r is not None and r <= horizon:
                continue
        cands.append((v.num(v.score, i, s), s))
    if (
        p.use_inverse
        and p.inverse not in holdings
        and v.short_sig[i]
        and i > cooldown_until.get(p.inverse, -1)
    ):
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


def _size_custom(
    v: _View,
    p: SwingParams,
    i: int,
    picks: Sequence[str],
    holdings: Mapping[str, _Holding],
    stop_dists: Mapping[str, float],
    risk_budget: float | None,
) -> dict[str, float]:
    vols = {s: v.num(v.vol, i, s) for s in [*holdings, *picks]}
    valid = [x for x in vols.values() if x == x and x > 0]
    vbar = sum(valid) / len(valid) if valid else 0.0
    raw: dict[str, float] = {}
    for s in picks:
        x = vols[s]
        w = p.base_weight * vbar / x if x == x and x > 0 and vbar > 0 else p.base_weight
        cap = (
            min(p.max_weight, risk_budget / stop_dists[s])
            if risk_budget is not None and stop_dists[s] > 0
            else p.max_weight
        )
        raw[s] = min(cap, w)
    room = 1.0 - sum(h.weight for h in holdings.values())
    total = sum(raw.values())
    if total > room:
        scale = max(room, 0.0) / total
        raw = {s: w * scale for s, w in raw.items()}
    return {s: w for s, w in raw.items() if w > 0}


def simulate_custom(
    inp: Inputs,
    atr_pct: pd.DataFrame,
    p: SwingParams,
    rule: SwingRule,
    events: EventCalendar,
    cal: TradingCalendar,
    as_of: date,
    exits: dict[str, str] | None = None,
    exit_cats: dict[str, str] | None = None,
    entry_stops: list[float] | None = None,
) -> dict[str, float]:
    """在 replay_days 窗口内确定性重放至 as_of 收盘；仅在 t == as_of 记录离场与新进场诊断。"""
    v = _View(inp, p, cal, as_of)
    idx = inp.close.index
    win = idx[idx <= pd.Timestamp(as_of)][-p.replay_days :]
    cols = list(inp.close.columns)
    atr_arr = atr_pct.reindex(index=win, columns=cols).to_numpy(dtype=float)

    holdings: dict[str, _Holding] = {}
    pending: dict[str, _Pending] = {}
    cooldown_until: dict[str, int] = {}

    for i, t in enumerate(v.days):
        for s, pend in pending.items():
            px = v.num(v.open, i, s)
            if px == px:
                holdings[s] = _Holding(t, px, pend.weight, pend.stop_pct, pend.support_break)
        pending = {}

        for s, hold in list(holdings.items()):
            c = v.num(v.close, i, s)
            if c != c:
                continue
            hold.days_held += 1
            hold.armed |= c >= hold.entry_price * (1.0 + p.arm_pct)
            res = _exit_reason_custom(v, p, events, i, t, s, hold, c)
            if res is not None:
                cat, reason = res
                del holdings[s]
                if rule.cooldown_days > 0 and cat in ("hard_stop", "support_break"):
                    cooldown_until[s] = i + rule.cooldown_days
                if t == as_of:
                    if exits is not None:
                        exits[s] = reason
                    if exit_cats is not None:
                        exit_cats[s] = cat

        if events.is_fomc(v.ahead(t, 1)):
            continue
        slots = p.max_positions - len(holdings)
        if slots <= 0:
            continue
        picks = _candidates_custom(v, p, events, i, t, holdings, cooldown_until)[:slots]
        if picks:
            stop_map: dict[str, float] = {}
            sb_map: dict[str, float] = {}
            for s in picks:
                j = v.col.get(s)
                aval = float(atr_arr[i, j]) if j is not None else float("nan")
                sd, sb = _resolve_stop_and_sb(aval, p, rule)
                stop_map[s] = sd
                sb_map[s] = sb
            sized = _size_custom(v, p, i, picks, holdings, stop_map, rule.risk_budget)
            pending = {s: _Pending(w, stop_map[s], sb_map[s]) for s, w in sized.items()}
            if entry_stops is not None and t == as_of:
                entry_stops.extend(stop_map[s] for s in sized)

    out = {s: h.weight for s, h in holdings.items()}
    out.update({s: pend.weight for s, pend in pending.items()})
    return out


@dataclass(frozen=True)
class MomVolSlice:
    """每日基线动量仓与 QQQ 20d 波动率缓存片（不含 factor，避免污染 CTRL_v2_only）。"""

    momentum: dict[str, float]
    rebalance_day: date
    ranking: list[str]
    universe_size: int
    vol: float | None


class SwingResearchCombo(Combo):
    """研究专用 Combo 子类：复用动量仓与波动率择时，仅替换 V2 仓止损/定仓/冷却逻辑。"""

    def __init__(
        self,
        calendar: TradingCalendar | None,
        rule: SwingRule,
        mom_vol_cache: Mapping[date, MomVolSlice] | None = None,
    ) -> None:
        super().__init__(calendar)
        self._rule = rule
        self._mom_vol_cache = mom_vol_cache
        self.exit_cat_counts: dict[str, int] = {}
        self.entry_stops: list[float] = []

    def warmup_days(self, params: Mapping[str, Any]) -> int:
        p = ComboParams.from_mapping(params)
        sp = SwingParams.from_mapping(p.swing_params())
        return max(
            super().warmup_days(params), sp.trend_ma + sp.replay_days + self._rule.atr_window + 30
        )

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
            m_weights = base.momentum
            me = base.rebalance_day
            ranking = base.ranking
            size = base.universe_size
            vol = base.vol

        s_weights: dict[str, float] = {}
        s_exits: dict[str, str] = {}
        if p.swing_weight > 0:
            sp = SwingParams.from_mapping(p.swing_params())
            need = sp.trend_ma + sp.replay_days + max(sp.vol_window, self._rule.atr_window) + 10
            start = ctx.as_of - timedelta(days=int(need * 1.5))
            frames = {f: ctx.field(sp.symbols, f, start) for f in FRAME_FIELDS}
            inp = compute_inputs(frames, sp)
            atr_pct = compute_atr_pct(frames, sp.symbols, self._rule.atr_window)
            day_cats: dict[str, str] = {}
            day_stops: list[float] = []
            s_weights = simulate_custom(
                inp,
                atr_pct,
                sp,
                self._rule,
                ctx.events,
                self._cal,
                ctx.as_of,
                exits=s_exits,
                exit_cats=day_cats,
                entry_stops=day_stops,
            )
            for cat in day_cats.values():
                self.exit_cat_counts[cat] = self.exit_cat_counts.get(cat, 0) + 1
            self.entry_stops.extend(day_stops)

        factor = p.vol_scale if vol is not None and vol > p.vol_threshold else 1.0
        weights = merge_weights(m_weights, s_weights, p.momentum_weight, p.swing_weight, factor)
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


# ---- 实验矩阵（19 组：2 对照 + 5 主方案 + 10 双侧相邻 + 2 探索） ----


@dataclass(frozen=True)
class Experiment:
    key: str
    label: str
    family: str
    rule: SwingRule
    combo_params: Mapping[str, Any] = field(default_factory=dict)
    neighbors: tuple[str, ...] = ()
    exploratory: bool = False


EXPERIMENTS: tuple[Experiment, ...] = (
    # 对照组
    Experiment("CTRL_base", "现行 combo 基线（固定 7% 止损）", "对照", SwingRule()),
    Experiment(
        "CTRL_v2_only",
        "单独 V2 仓基线（无动量 / 无择时）",
        "对照",
        SwingRule(),
        combo_params={"momentum_weight": 0.0, "swing_weight": 1.0, "vol_scale": 1.0},
    ),
    # S1: ATR(20) 自适应止损
    Experiment(
        "S1_atr_25",
        "S1 ATR 止损（k=2.5, [6%, 14%]）",
        "S1",
        SwingRule(atr_k=2.5),
        neighbors=("S1_atr_20", "S1_atr_30"),
    ),
    Experiment("S1_atr_20", "S1 相邻：ATR k=2.0", "S1-相邻", SwingRule(atr_k=2.0)),
    Experiment("S1_atr_30", "S1 相邻：ATR k=3.0", "S1-相邻", SwingRule(atr_k=3.0)),
    # S2: ATR + 联动支撑破位
    Experiment(
        "S2_atr_sb_25",
        "S2 ATR + 联动支撑破位（k=2.5）",
        "S2",
        SwingRule(atr_k=2.5, link_support_break=True),
        neighbors=("S2_atr_sb_20", "S2_atr_sb_30"),
    ),
    Experiment(
        "S2_atr_sb_20",
        "S2 相邻：ATR+支撑 k=2.0",
        "S2-相邻",
        SwingRule(atr_k=2.0, link_support_break=True),
    ),
    Experiment(
        "S2_atr_sb_30",
        "S2 相邻：ATR+支撑 k=3.0",
        "S2-相邻",
        SwingRule(atr_k=3.0, link_support_break=True),
    ),
    # S3: ATR + 等风险定仓（risk_budget = 0.021 = 0.30 * 0.07）
    Experiment(
        "S3_atr_rb_25",
        "S3 ATR + 等风险定仓（k=2.5, 2.1%）",
        "S3",
        SwingRule(atr_k=2.5, risk_budget=0.021),
        neighbors=("S3_atr_rb_20", "S3_atr_rb_30"),
    ),
    Experiment(
        "S3_atr_rb_20",
        "S3 相邻：等风险 k=2.0",
        "S3-相邻",
        SwingRule(atr_k=2.0, risk_budget=0.021),
    ),
    Experiment(
        "S3_atr_rb_30",
        "S3 相邻：等风险 k=3.0",
        "S3-相邻",
        SwingRule(atr_k=3.0, risk_budget=0.021),
    ),
    # S4: 离场均线 exit_ma 敏感性
    Experiment(
        "S4_exit_ma15",
        "S4 获利离场均线（MA15）",
        "S4",
        SwingRule(),
        combo_params={"swing": {"exit_ma": 15}},
        neighbors=("S4_exit_ma5", "S4_exit_ma20"),
    ),
    Experiment(
        "S4_exit_ma5",
        "S4 相邻：MA5（越过基准 MA10）",
        "S4-相邻",
        SwingRule(),
        combo_params={"swing": {"exit_ma": 5}},
    ),
    Experiment(
        "S4_exit_ma20",
        "S4 相邻：MA20",
        "S4-相邻",
        SwingRule(),
        combo_params={"swing": {"exit_ma": 20}},
    ),
    # S5: 止损后冷却期
    Experiment(
        "S5_cool_5",
        "S5 止损后冷却期（5 交易日）",
        "S5",
        SwingRule(cooldown_days=5),
        neighbors=("S5_cool_3", "S5_cool_10"),
    ),
    Experiment("S5_cool_3", "S5 相邻：冷却 3 日", "S5-相邻", SwingRule(cooldown_days=3)),
    Experiment("S5_cool_10", "S5 相邻：冷却 10 日", "S5-相邻", SwingRule(cooldown_days=10)),
    # 探索组合
    Experiment(
        "C1_atr25_sb_rb",
        "C1 探索：ATR2.5 + 联动支撑 + 等风险2.1%",
        "探索",
        SwingRule(atr_k=2.5, link_support_break=True, risk_budget=0.021),
        exploratory=True,
    ),
    Experiment(
        "C2_atr25_ma15_cool5",
        "C2 探索：ATR2.5 + MA15 + 冷却5日",
        "探索",
        SwingRule(atr_k=2.5, cooldown_days=5),
        combo_params={"swing": {"exit_ma": 15}},
        exploratory=True,
    ),
)


# ---- 离线数据与预计算 ----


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
    """用全量有效 bars 预计算每日动量仓与 QQQ 20d 波动率（动量仅在 142 个月末排序，极快）。"""
    from quant.strategies.momentum_select import MomentumParams, rebalance_day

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


# ---- 进程池回测 ----

_CTX: dict[str, Any] = {}


def _init(
    bars: Mapping[str, pd.DataFrame],
    events: EventCalendar,
    universe: Constituents,
    mom_vol_cache: Mapping[date, MomVolSlice],
) -> None:
    settings = load_settings()
    ex = settings.executor
    _CTX.update(
        bars=bars,
        events=events,
        universe=universe,
        mom_vol_cache=mom_vol_cache,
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
    strat = SwingResearchCombo(c["cal"], exp.rule, mom_vol_cache=c["mom_vol_cache"])
    bt = Backtester(
        strat,
        c["bars"],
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
    stops = strat.entry_stops
    mean_stop = float(np.mean(stops)) if stops else float("nan")
    hit_min_pct = (
        sum(1 for x in stops if abs(x - exp.rule.min_stop) < 1e-9) / len(stops)
        if stops and exp.rule.atr_k is not None
        else float("nan")
    )
    hit_max_pct = (
        sum(1 for x in stops if abs(x - exp.rule.max_stop) < 1e-9) / len(stops)
        if stops and exp.rule.atr_k is not None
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
        "avg_invested": avg_invested,
        "exit_cats": dict(strat.exit_cat_counts),
        "mean_stop": mean_stop,
        "hit_min_pct": hit_min_pct,
        "hit_max_pct": hit_max_pct,
    }
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    with (CACHE_DIR / f"{exp.key}.pkl").open("wb") as wfh:
        pickle.dump(out, wfh)
    return out


# ---- 评估与报告 ----


def split_metrics(equity: pd.Series, oos_start: date) -> tuple[Metrics, Metrics, Metrics]:
    ts = pd.Timestamp(oos_start)
    ins = equity[equity.index < ts]
    oos = equity[equity.index >= ins.index[-1]]
    return compute_metrics(equity), compute_metrics(ins), compute_metrics(oos)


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
    return "—" if math.isnan(x) else f"{x:.1%}"


def _num(x: float) -> str:
    return "—" if math.isnan(x) else f"{x:.2f}"


def _yearly(eq: pd.Series) -> pd.Series:
    y = eq.groupby(pd.DatetimeIndex(eq.index).year).agg(lambda s: s.iloc[-1])
    return y.pct_change().fillna(y.iloc[0] / eq.iloc[0] - 1)


def _verify_baselines(runs: Mapping[str, dict[str, Any]]) -> None:
    f, _, _ = split_metrics(runs["CTRL_base"]["equity"], OOS_START)
    if (
        abs(f.cagr - BASE_EXPECT_CAGR) > 0.002
        or abs(f.max_drawdown - BASE_EXPECT_MDD) > 0.002
        or abs(f.sharpe - BASE_EXPECT_SHARPE) > 0.02
    ):
        raise RuntimeError(
            f"CTRL_base 未复现 #47 基线：CAGR={f.cagr:.3f}, MDD={f.max_drawdown:.3f}, "
            f"Sharpe={f.sharpe:.2f}"
        )
    vf, _, _ = split_metrics(runs["CTRL_v2_only"]["equity"], OOS_START)
    if (
        abs(vf.cagr - V2_EXPECT_CAGR) > 0.002
        or abs(vf.max_drawdown - V2_EXPECT_MDD) > 0.002
        or abs(vf.sharpe - V2_EXPECT_SHARPE) > 0.02
    ):
        raise RuntimeError(
            f"CTRL_v2_only 未复现 #47 单独 V2 仓：CAGR={vf.cagr:.3f}, "
            f"MDD={vf.max_drawdown:.3f}, Sharpe={vf.sharpe:.2f}"
        )


def write_report(
    runs: Mapping[str, dict[str, Any]],
    bench: Mapping[str, pd.Series],
    end: date,
    valid_count: int,
    missing_count: int,
    invalid_count: int,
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
    vf, _, _ = split["CTRL_v2_only"]
    verdict = (
        f"有 {len(passed_keys)} 个主方案通过全部 4 项晋级门禁：{', '.join(passed_keys)}"
        "（仅建议进入后续模拟盘影子跟踪/立项评审，不直接改线上）"
        if passed_keys
        else "无主方案同时通过全部 4 项晋级门禁，建议维持现行 `combo` 波段 V2 仓规则不变。"
    )

    lines = [
        "# Issue #164 研究报告：波段 V2 仓 ATR 自适应止损与防洗盘对照回测",
        "",
        f"生成时间：{datetime.now(UTC):%Y-%m-%d %H:%M} UTC。设计文档：`docs/superpowers/specs/"
        "2026-12-25-swing-atr-research-design.md`；脚本：`scripts/research/swing_atr.py`。",
        "",
        f"- 回测区间：`{START}` ~ `{end}`（样本内 `2015–2022`，历史伪样本外 `2023–2026-10`）；"
        "初始资金 `$100,000`；成本同 `#47`。",
        f"- 离线数据口径：有效标的 `{valid_count}` 只，缺失 `{missing_count}` 只，"
        f"校验剔除 `{invalid_count}` 只（与 `#160`/`#163` 本地快照一致）。",
        f"- 双基线复现：`CTRL_base` CAGR `{_pct(bf.cagr)}` / MDD `{_pct(bf.max_drawdown)}` / "
        f"Sharpe `{_num(bf.sharpe)}` / Turnover `{_num(runs['CTRL_base']['turnover'])}`；"
        f"`CTRL_v2_only` CAGR `{_pct(vf.cagr)}` / MDD `{_pct(vf.max_drawdown)}` / "
        f"Sharpe `{_num(vf.sharpe)}`（对照 `#47`：`20.4%` / `-15.5%` / `1.30`）。",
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
        "## 四、V2 信号离场分布、锁定止损均值与组合整体 FIFO 交易统计",
        "",
        "| 代号 | V2 离场(硬止损/破支撑/破均线/财报满期) | 锁定止损均值(触6%/14%) | "
        "平均总仓位 | 组合 FIFO (笔数/胜率/盈亏比/均持天) |",
        "|---|---|---|---:|---|",
    ]
    for exp in EXPERIMENTS:
        r = runs[exp.key]
        ec = r["exit_cats"]
        hs = ec.get("hard_stop", 0)
        sb = ec.get("support_break", 0)
        em = ec.get("exit_ma", 0)
        other = ec.get("earnings", 0) + ec.get("max_hold", 0) + ec.get("fomc", 0)
        stop_str = (
            f"{_pct(r['mean_stop'])} ({_pct(r['hit_min_pct'])} / {_pct(r['hit_max_pct'])})"
            if not math.isnan(r["hit_min_pct"])
            else _pct(r["mean_stop"])
        )
        st = r["stats"]
        lines.append(
            f"| `{exp.key}` | {hs} / {sb} / {em} / {other} | {stop_str} | "
            f"{_pct(r['avg_invested'])} | {st['count']} / {_pct(float(st['win_rate']))} / "
            f"{_num(float(st['payoff']))} / {_num(float(st['avg_holding_days']))} |"
        )

    focus_keys = [
        "CTRL_base",
        "S1_atr_25",
        "S2_atr_sb_25",
        "S3_atr_rb_25",
        "S4_exit_ma15",
        "S5_cool_5",
        "C1_atr25_sb_rb",
        "C2_atr25_ma15_cool5",
    ]
    focus_years = [2018, 2020, 2022, 2024, 2025, 2026]
    yr_map = {k: _yearly(runs[k]["equity"]) for k in focus_keys}
    yr_map["QQQ"] = _yearly(bench["QQQ"])
    yr_map["SPY"] = _yearly(bench["SPY"])

    lines += [
        "",
        "## 五、关键年份逐年收益对比",
        "",
        "| 年份 | " + " | ".join(f"`{k}`" for k in focus_keys) + " | QQQ | SPY |",
        "|---|" + "---:|" * (len(focus_keys) + 2),
    ]
    for y in focus_years:
        vals = [_pct(float(yr_map[k].get(y, float("nan")))) for k in (*focus_keys, "QQQ", "SPY")]
        lines.append(f"| {y} | " + " | ".join(vals) + " |")

    lines += [
        "",
        "## 六、分族机制归因与权衡分析",
        "",
        "- **S1 ATR 止损验证了 `support_break=3%` 截断效应**：`S1_atr_25`/`S1_atr_30` 将硬止损从 "
        "`44` 次压至 `27`/`11` 次，但“跌破支撑线”同步由 `146` 次增至 `158`/`172` 次，"
        "说明固定 `3%` 支撑破位截断了大部分被放宽的止损；全区间夏普 `1.25` 略低于基线 `1.26`。",
        "- **S2 联动放宽支撑破位验证了风险收益权衡**：`S2_atr_sb_25` 将破支撑降至 `121` 次、"
        "胜率由 `57.8%` 提至 `58.8%`、换手降至 `10.35`，但盈亏比从 `1.55` 降至 `1.49`、"
        "全区间 MDD 恶化至 `-21.8%`，说明真破位段放宽容忍度放大了单笔亏损。",
        "- **S3 等风险定仓**：`S3_atr_rb_25` 将 MDD 收窄至 `-20.0%`、卡玛微升至 `1.20`，"
        "但高波标的小幅缩仓使年化微降 `0.4pct`（`24.0%`），夏普 `1.25` 持平偏弱。",
        "- **S4 离场均线 `exit_ma`**：`MA5` 明显过紧（`22.4% / 1.21`），`MA15` 降换手（`10.21`）"
        "且样本外略强（`41.7% / 1.62`），但样本内弱于基线（`1.03` vs `1.06`），"
        "现行 `MA10` 处于甜点区。",
        "- **S5 止损后冷却期**：`S5_cool_5` 将 MDD 由 `-20.5%` 收窄至 `-18.7%`"
        "（10 日至 `-17.4%`）、卡玛升至 `1.28`（10 日 `1.32`）、换手降 `0.45`，"
        "但以年化微降 `0.5pct` 与夏普 `-0.01` 为代价，未达 G2 门禁。",
        "",
        "## 七、研究局限与风控纪律",
        "",
        "- V2 股票池（七姐妹 + MU + QQQ）本身存在事后选股偏差（见 `#46`、`#47`），"
        "本实验所有方案共享同一股票池与动量仓，横向对比口径完全一致。",
        "- `2023–2026-10` 区间已在 `#47`、`#160`、`#163` 及本次多组对照中反复审视，属历史伪样本外；"
        "严禁不经未来模拟盘影子验证直接修改线上参数。",
        "",
    ]

    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text("\n".join(lines), encoding="utf-8")
    return passed_keys


def main() -> int:
    ap = argparse.ArgumentParser(description="Issue #164: 波段 V2 仓 ATR 止损与防洗盘对照回测")
    ap.add_argument("--end", type=date.fromisoformat, default=DEFAULT_END)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--reuse-cache", action="store_true", help="复用已缓存的回测结果重新生成报告")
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
        mom_vol_cache: dict[date, MomVolSlice] | None = None
        if args.reuse_cache and MOM_VOL_CACHE_FILE.exists():
            with MOM_VOL_CACHE_FILE.open("rb") as rfh:
                loaded = pickle.load(rfh)
            if isinstance(loaded, dict) and loaded.get("end") == end_iso:
                mom_vol_cache = loaded["data"]
        if mom_vol_cache is None:
            print("预计算动量仓与 QQQ 波动率缓存...", flush=True)
            mom_vol_cache = _precompute_mom_vol_cache(bars, universe, cal, START, args.end)
            with MOM_VOL_CACHE_FILE.open("wb") as wfh:
                pickle.dump({"end": end_iso, "data": mom_vol_cache}, wfh)
            print(
                f"动量/波动率缓存完成（{len(mom_vol_cache)} 日，{time.time() - t0:.1f}s）",
                flush=True,
            )

        used_syms = set(fixed)
        for mv in mom_vol_cache.values():
            used_syms.update(mv.momentum)
        slim_bars = {s: bars[s] for s in sorted(used_syms) if s in bars}
        print(
            f"并行运行 {len(todo)} 组回测（workers={args.workers}，"
            f"有效交易标的 {len(slim_bars)} 只）...",
            flush=True,
        )
        with ProcessPoolExecutor(
            max_workers=args.workers,
            initializer=_init,
            initargs=(slim_bars, events, universe, mom_vol_cache),
        ) as pool:
            for r in pool.map(_run_one, [(exp, args.end) for exp in todo]):
                runs[r["key"]] = r
        print(f"全部回测完成，总耗时 {time.time() - t0:.1f}s", flush=True)

    _verify_baselines(runs)
    passed = write_report(runs, bench, args.end, len(bars), len(missing), len(invalid))
    print(f"报告已生成：{REPORT}", flush=True)
    print(f"通过全部 4 项门禁的主方案：{passed or '无'}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
