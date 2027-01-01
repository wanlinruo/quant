"""Issue #176 研究脚本：跨资产防御层（GLD/TLT/SHY 绝对动量）与 Combo V2 架构收口。

设计文档：docs/superpowers/specs/2027-01-01-defensive-overlay-research-design.md

运行方式（完全离线复用本地 data/parquet，不修改生产代码与配置）：

    TRADING_MODE=sim uv run python scripts/research/defensive_overlay.py \
        [--workers 6] [--reuse-cache]

输出：docs/research/2027-01-01-defensive-overlay.md，并缓存中间结果至
data/parquet/research/defensive_overlay_cache/。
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
from typing import Any, Literal

import pandas as pd

from quant.broker.sim import CostModel, SimBroker
from quant.core.calendar import TradingCalendar, get_calendar
from quant.core.models import FractionalSupport
from quant.core.settings import load_settings
from quant.data.events import load_earnings, load_fomc_dates
from quant.data.store import ParquetStore
from quant.data.universe import constituents_path, load_constituents
from quant.data.validate import validate_bars
from quant.engine.backtester import Backtester, BacktestResult, field_loader_from_bars
from quant.engine.evaluation import combo_checks
from quant.engine.metrics import Metrics, buy_and_hold, compute_metrics, drawdown
from quant.engine.orders import OrderPlanParams
from quant.engine.trades import round_trips, trade_stats
from quant.strategies.base import Context, Strategy
from quant.strategies.combo import Combo, ComboBreakdown, ComboParams, merge_weights
from quant.strategies.events import EventCalendar
from quant.strategies.momentum_select import MomentumParams, rank_momentum, rebalance_day
from quant.strategies.swing_pullback import SwingParams
from quant.strategies.universe import Constituents

ROOT = Path(__file__).resolve().parents[2]
REPORT = ROOT / "docs" / "research" / "2027-01-01-defensive-overlay.md"
CACHE_DIR = ROOT / "data" / "parquet" / "research" / "defensive_overlay_cache"
BASE_CACHE_FILE = CACHE_DIR / "base_sleeve_cache.pkl"

DATA_START = date(2013, 1, 2)
CRISIS_DATA_START = date(2006, 2, 1)
CRISIS_START = date(2008, 1, 2)
CRISIS_END = date(2014, 12, 31)
UNIVERSE_START = date(2014, 6, 1)
START = date(2015, 1, 2)
OOS_START = date(2023, 1, 3)
DEFAULT_END = date(2026, 10, 28)
CASH = Decimal("100000")
MAX_MOVE = 0.6

DEFENSIVE_ASSETS: tuple[str, ...] = ("GLD", "TLT")
SAFE_ASSET = "SHY"
ALL_DEFENSIVE: tuple[str, ...] = ("GLD", "TLT", "SHY")

BASE_EXPECT_CAGR = 0.244
BASE_EXPECT_MDD = -0.205
BASE_EXPECT_SHARPE = 1.26

DefMode = Literal["none", "overlay", "sleeve"]


@dataclass(frozen=True)
class DefensiveRule:
    """跨资产防御层 + 动量缓冲带组合规则（纯数据配置）。"""

    def_mode: DefMode = "none"
    def_lookback: int = 63
    def_ma: int = 120
    idle_threshold: float = 0.25  # 仅 overlay 模式：闲置现金 >= 阈值时启用防御层
    sleeve_weight: float = 0.20  # 仅 sleeve 模式：常驻防御第三仓权重
    fallback_shy: bool = True  # GLD/TLT 均不合格时是否停泊 SHY（False 则留 0 息现金）
    use_mom_buffer: bool = False  # True 时动量仓启用 #175 的 Rank Buffer 前 10


@dataclass(frozen=True)
class BaseDaySlice:
    swing: dict[str, float]
    swing_exits: dict[str, str]
    vol: float | None


# ---- 纯函数：跨资产绝对动量防御选标与 Rank Buffer ----


def select_defensive_asset(
    close: pd.DataFrame,
    *,
    lookback: int = 63,
    trend_ma: int = 120,
    fallback_shy: bool = True,
) -> str | None:
    """根据截至排序日（最后一行）的 adj_close 宽表选出当月防御标的（严格零前视）。"""
    if close.empty or len(close) <= lookback or SAFE_ASSET not in close.columns:
        return SAFE_ASSET if fallback_shy else None
    last = close.iloc[-1]
    prev = close.iloc[-1 - lookback]
    if pd.isna(last[SAFE_ASSET]) or pd.isna(prev[SAFE_ASSET]) or float(prev[SAFE_ASSET]) <= 0:
        return SAFE_ASSET if fallback_shy else None
    shy_ret = float(last[SAFE_ASSET]) / float(prev[SAFE_ASSET]) - 1.0

    best: list[tuple[float, str]] = []
    for sym in DEFENSIVE_ASSETS:
        if sym not in close.columns:
            continue
        series = close[sym]
        if len(series) < trend_ma or pd.isna(last[sym]) or pd.isna(prev[sym]):
            continue
        tail_ma = series.tail(trend_ma)
        if tail_ma.count() < trend_ma:
            continue
        ma_val = float(tail_ma.mean())
        p_last = float(last[sym])
        p_prev = float(prev[sym])
        if p_prev <= 0 or p_last <= ma_val:
            continue
        ret = p_last / p_prev - 1.0
        if ret > shy_ret:
            best.append((ret, sym))

    if best:
        best.sort(key=lambda x: (-x[0], x[1]))
        return best[0][1]
    return SAFE_ASSET if fallback_shy else None


def precompute_defensive_monthly(
    bars: Mapping[str, pd.DataFrame],
    cal: TradingCalendar,
    start: date,
    end: date,
    *,
    lookback: int,
    trend_ma: int = 120,
    fallback_shy: bool = True,
) -> dict[date, str | None]:
    """为覆盖 [start, end] 的全部月末交易日预计算当月防御标的（严格 <= me）。"""
    all_days = cal.trading_days(start, end)
    month_ends = sorted({rebalance_day(cal, d) for d in all_days})
    close_df = pd.DataFrame(
        {s: bars[s]["adj_close"] for s in ALL_DEFENSIVE if s in bars}
    ).sort_index()
    out: dict[date, str | None] = {}
    for me in month_ends:
        sub = close_df.loc[: pd.Timestamp(me)]
        out[me] = select_defensive_asset(
            sub, lookback=lookback, trend_ma=trend_ma, fallback_shy=fallback_shy
        )
    return out


def apply_rank_buffer(
    ranking: Sequence[str], prev_picks: Sequence[str], top_n: int, buffer_rank: int
) -> list[str]:
    if not prev_picks:
        return list(ranking[:top_n])
    top_k = list(ranking[:buffer_rank])
    pos = {s: idx for idx, s in enumerate(top_k)}
    kept = sorted((s for s in prev_picks if s in pos), key=lambda s: pos[s])[:top_n]
    kept_set = set(kept)
    for s in ranking:
        if len(kept) >= top_n:
            break
        if s not in kept_set:
            kept.append(s)
            kept_set.add(s)
    return kept


def merge_defensive_weights(
    eq_weights: Mapping[str, float],
    def_asset: str | None,
    rule: DefensiveRule,
) -> dict[str, float]:
    """按 overlay 或 sleeve 模式合成权益权重与跨资产防御权重，保证总权重 <= 1.0。"""
    if rule.def_mode == "none" or def_asset is None:
        return dict(eq_weights)

    if rule.def_mode == "overlay":
        out = dict(eq_weights)
        eq_sum = sum(out.values())
        idle = max(0.0, 1.0 - eq_sum)
        if idle >= rule.idle_threshold - 1e-9:
            out[def_asset] = out.get(def_asset, 0.0) + idle
        return out

    if rule.def_mode == "sleeve":
        sw = rule.sleeve_weight
        eq_scale = max(0.0, 1.0 - sw)
        out = {s: w * eq_scale for s, w in eq_weights.items()}
        out[def_asset] = out.get(def_asset, 0.0) + sw
        return out

    raise ValueError(f"未知防御模式：{rule.def_mode}")


# ---- 策略封装 ----


class DefensiveResearchCombo(Combo):
    """在标准 Combo 框架上叠加跨资产防御层与可选动量缓冲带的纯研究策略。"""

    def __init__(
        self,
        calendar: TradingCalendar,
        rule: DefensiveRule,
        *,
        base_cache: Mapping[date, BaseDaySlice],
        picks_raw: Mapping[date, list[str]],
        picks_buf10: Mapping[date, list[str]],
        def_monthly: Mapping[date, str | None] | None = None,
    ) -> None:
        super().__init__(calendar)
        self._rule = rule
        self._base_cache = base_cache
        self._picks_raw = picks_raw
        self._picks_buf10 = picks_buf10
        self._def_monthly = def_monthly or {}
        # 诊断统计
        self.total_days = 0
        self.def_active_days = 0
        self.def_asset_days: dict[str, int] = {}

    def breakdown(self, ctx: Context) -> ComboBreakdown:
        p = ComboParams.from_mapping(ctx.params)
        mp = MomentumParams.from_mapping(p.momentum_params())
        me = rebalance_day(self._cal, ctx.as_of)

        picks = (
            self._picks_buf10.get(me, [])
            if self._rule.use_mom_buffer
            else self._picks_raw.get(me, [])
        )
        m_weights = {s: 1.0 / mp.top_n for s in picks} if p.momentum_weight > 0 else {}

        sv = self._base_cache[ctx.as_of]
        s_weights = dict(sv.swing) if p.swing_weight > 0 else {}
        s_exits = dict(sv.swing_exits) if p.swing_weight > 0 else {}
        vol = sv.vol

        factor = p.vol_scale if vol is not None and vol > p.vol_threshold else 1.0
        eq_weights = merge_weights(m_weights, s_weights, p.momentum_weight, p.swing_weight, factor)
        def_asset = self._def_monthly.get(me) if self._rule.def_mode != "none" else None
        weights = merge_defensive_weights(eq_weights, def_asset, self._rule)

        self.total_days += 1
        if def_asset is not None and def_asset in weights and weights[def_asset] > 0:
            self.def_active_days += 1
            self.def_asset_days[def_asset] = self.def_asset_days.get(def_asset, 0) + 1

        size = len(ctx.universe.members(me)) if ctx.universe is not None else 0
        return ComboBreakdown(
            momentum=m_weights,
            swing=s_weights,
            factor=factor,
            weights=weights,
            rebalance_day=me,
            ranking=[],
            universe_size=size,
            vol=vol,
            swing_exits=s_exits,
        )


class StandaloneDefensiveStrategy(Strategy):
    """2008–2014 独立危机检验用策略：纯月频防御引擎或 80% 权益指数 + 20% 防御引擎。"""

    name = "standalone_defensive"

    def __init__(
        self,
        calendar: TradingCalendar,
        def_monthly: Mapping[date, str | None],
        *,
        equity_symbol: str | None = None,
        equity_weight: float = 0.0,
    ) -> None:
        self._cal = calendar
        self._def_monthly = def_monthly
        self._equity_symbol = equity_symbol
        self._equity_weight = equity_weight

    def symbols(self, params: Mapping[str, Any]) -> list[str]:
        syms = list(ALL_DEFENSIVE)
        if self._equity_symbol and self._equity_symbol not in syms:
            syms.append(self._equity_symbol)
        return syms

    def warmup_days(self, params: Mapping[str, Any]) -> int:
        return 140

    def target_weights(self, ctx: Context) -> dict[str, float]:
        me = rebalance_day(self._cal, ctx.as_of)
        out: dict[str, float] = {}
        if self._equity_symbol and self._equity_weight > 0:
            out[self._equity_symbol] = self._equity_weight
        def_w = max(0.0, 1.0 - self._equity_weight)
        asset = self._def_monthly.get(me)
        if asset is not None and def_w > 0:
            out[asset] = out.get(asset, 0.0) + def_w
        return out


# ---- 实验矩阵（12 组标准） ----


@dataclass(frozen=True)
class Experiment:
    key: str
    label: str
    family: str
    rule: DefensiveRule
    combo_params: Mapping[str, Any] = field(default_factory=dict)
    neighbors: tuple[str, ...] = ()
    exploratory: bool = False


EXPERIMENTS: tuple[Experiment, ...] = (
    Experiment("CTRL_base", "现行 combo 基线（40/60, 无防御层）", "对照", DefensiveRule()),
    # A1: 防御现金替代层
    Experiment(
        "A1_ov_63_t25",
        "A1 防御覆盖层（63d, 闲置≥25%, SHY兜底）",
        "A1",
        DefensiveRule(def_mode="overlay", def_lookback=63, idle_threshold=0.25, fallback_shy=True),
        neighbors=("A1_ov_63_t15", "A1_ov_63_t35", "A1_ov_126_t25"),
    ),
    Experiment(
        "A1_ov_63_t15",
        "A1 相邻：闲置≥15%",
        "A1-相邻",
        DefensiveRule(def_mode="overlay", def_lookback=63, idle_threshold=0.15, fallback_shy=True),
    ),
    Experiment(
        "A1_ov_63_t35",
        "A1 相邻：闲置≥35%",
        "A1-相邻",
        DefensiveRule(def_mode="overlay", def_lookback=63, idle_threshold=0.35, fallback_shy=True),
    ),
    Experiment(
        "A1_ov_126_t25",
        "A1 相邻：126d 窗口, 闲置≥25%",
        "A1-相邻",
        DefensiveRule(def_mode="overlay", def_lookback=126, idle_threshold=0.25, fallback_shy=True),
    ),
    # A1b: 剥离 SHY 吃息，纯看 GLD/TLT 危机 Alpha
    Experiment(
        "A1b_ov_63_cash",
        "A1b 剥离对照（63d, 闲置≥25%, 不买SHY）",
        "A1b",
        DefensiveRule(def_mode="overlay", def_lookback=63, idle_threshold=0.25, fallback_shy=False),
        exploratory=True,
    ),
    # A2: 常驻跨资产第三仓
    Experiment(
        "A2_sleeve_20",
        "A2 常驻三引擎（80% combo + 20% 防御仓）",
        "A2",
        DefensiveRule(def_mode="sleeve", def_lookback=126, sleeve_weight=0.20, fallback_shy=True),
        neighbors=("A2_sleeve_15", "A2_sleeve_25"),
    ),
    Experiment(
        "A2_sleeve_15",
        "A2 相邻：85% combo + 15% 防御仓",
        "A2-相邻",
        DefensiveRule(def_mode="sleeve", def_lookback=126, sleeve_weight=0.15, fallback_shy=True),
    ),
    Experiment(
        "A2_sleeve_25",
        "A2 相邻：75% combo + 25% 防御仓",
        "A2-相邻",
        DefensiveRule(def_mode="sleeve", def_lookback=126, sleeve_weight=0.25, fallback_shy=True),
    ),
    # A3: Combo V2 联合收口（逐层消融）
    Experiment(
        "A3_v2_rp30_only",
        "A3 消融 1：仅风险平价 30/70",
        "A3",
        DefensiveRule(def_mode="none", use_mom_buffer=False),
        combo_params={"momentum_weight": 0.30, "swing_weight": 0.70},
        exploratory=True,
    ),
    Experiment(
        "A3_v2_rp30_buf10",
        "A3 消融 2：30/70 + 动量缓冲前 10",
        "A3",
        DefensiveRule(def_mode="none", use_mom_buffer=True),
        combo_params={"momentum_weight": 0.30, "swing_weight": 0.70},
        exploratory=True,
    ),
    Experiment(
        "A3_v2_rp30_buf10_ov",
        "A3 完整收口：30/70 + 缓冲前 10 + 防御层 A1",
        "A3",
        DefensiveRule(
            def_mode="overlay",
            def_lookback=63,
            idle_threshold=0.25,
            fallback_shy=True,
            use_mom_buffer=True,
        ),
        combo_params={"momentum_weight": 0.30, "swing_weight": 0.70},
        exploratory=True,
    ),
)

CAPITAL_KEYS: tuple[str, ...] = (
    "CTRL_base",
    "A1_ov_63_t25",
    "A3_v2_rp30_buf10",
    "A3_v2_rp30_buf10_ov",
)
CAPITAL_LEVELS: tuple[tuple[int, int], ...] = (
    (3000, 4),  # $3,000 碎股（当前实盘起步）
    (10000, 4),  # $10,000 碎股
    (100000, 0),  # $100,000 整股（标准基线）
)


# ---- 数据加载与预计算 ----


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


def _precompute_base_sleeves(
    bars: Mapping[str, pd.DataFrame],
    universe: Constituents,
    events: EventCalendar,
    cal: TradingCalendar,
    start: date,
    end: date,
) -> tuple[dict[date, BaseDaySlice], dict[date, list[str]], dict[date, list[str]]]:
    """一次预计算每日 V2/vol 缓存，以及月末 raw / buf10 动量仓入选列表。"""
    combo = Combo(cal)
    p = ComboParams()
    mp = MomentumParams()
    sp_map = p.swing_params()

    fixed_syms = sorted(set(SwingParams.from_mapping(sp_map).symbols) | {p.vol_symbol})
    fixed_bars = {s: bars[s] for s in fixed_syms if s in bars}
    floader_fixed = field_loader_from_bars(fixed_bars)

    def _bloader_fixed(syms: Sequence[str], s: date | None, e: date) -> pd.DataFrame:
        return floader_fixed(syms, "close", s, e)

    base_cache: dict[date, BaseDaySlice] = {}
    for d in cal.trading_days(start, end):
        ctx = Context(
            as_of=d,
            loader=_bloader_fixed,
            params={},
            field_loader=floader_fixed,
            events=events,
            universe=None,
        )
        sw, sx = combo._swing.target_weights_with_exits(replace(ctx, params=sp_map))
        vol = combo._timing_vol(ctx, p)
        base_cache[d] = BaseDaySlice(swing=dict(sw), swing_exits=dict(sx), vol=vol)

    # 月末动量仓 raw & buf10
    all_days = cal.trading_days(start, end)
    month_ends = sorted({rebalance_day(cal, d) for d in all_days})
    floader_all = field_loader_from_bars(bars)
    picks_raw: dict[date, list[str]] = {}
    picks_buf10: dict[date, list[str]] = {}
    prev_buf: list[str] = []
    for me in month_ends:
        members = sorted(universe.members(me))
        win_start = me - timedelta(days=int((mp.history_needed + 15) * 1.6))
        close = floader_all(members, "close", win_start, me)
        volume = floader_all(members, "volume", win_start, me)
        rk = rank_momentum(close, volume, members, mp)
        picks_raw[me] = rk[: mp.top_n]
        cur_buf = apply_rank_buffer(rk, prev_buf, mp.top_n, 10)
        picks_buf10[me] = cur_buf
        prev_buf = cur_buf

    return base_cache, picks_raw, picks_buf10


# ---- 进程池回测 ----

_CTX: dict[str, Any] = {}


def _init(
    slim_bars: Mapping[str, pd.DataFrame],
    events: EventCalendar,
    universe: Constituents,
    base_cache: Mapping[date, BaseDaySlice],
    picks_raw: Mapping[date, list[str]],
    picks_buf10: Mapping[date, list[str]],
    def_maps: Mapping[tuple[int, bool], Mapping[date, str | None]],
) -> None:
    settings = load_settings()
    ex = settings.executor
    _CTX.update(
        slim_bars=slim_bars,
        events=events,
        universe=universe,
        base_cache=base_cache,
        picks_raw=picks_raw,
        picks_buf10=picks_buf10,
        def_maps=def_maps,
        costs=CostModel.from_settings(settings.costs),
        base_plan=OrderPlanParams(
            cash_buffer=Decimal(str(ex.cash_buffer)),
            min_trade_usd=Decimal(str(ex.min_trade_usd)),
            min_weight_diff=Decimal(str(ex.min_weight_diff)),
        ),
        cal=get_calendar(),
    )


class FractionalBacktester(Backtester):
    """研究专用：仅将 SimBroker 切换为 allow_fractional=True，不改动生产 Backtester。"""

    def run(self, start: date, end: date) -> BacktestResult:
        days = self.calendar.trading_days(start, end)
        broker = SimBroker(self.initial_cash, self.costs, days[0], allow_fractional=True)
        equity: dict[date, Decimal] = {}
        weights: dict[date, dict[str, float]] = {}
        traded = Decimal(0)
        pending: tuple[date, dict[str, float]] | None = None

        for day in days:
            bars = self._bars_on(day)
            fills = broker.open_session(day, bars)
            if pending is not None:
                signal_day, target = pending
                fills += self._rebalance_at_open(broker, bars, signal_day, target)
                pending = None
            broker.close_session()
            traded += sum((f.gross for f in fills), start=Decimal(0))
            acct = broker.get_account()
            positions = broker.get_positions()
            equity[day] = acct.net_liquidation
            weights[day] = {
                s: float(p.market_value / acct.net_liquidation) for s, p in positions.items()
            }
            if day == days[-1]:
                break
            ctx = Context(
                as_of=day,
                loader=self._loader,
                params=self.params,
                field_loader=self._fields,
                events=self.events,
                universe=self.universe,
            )
            pending = (day, self.strategy.run(ctx))

        eq_s = pd.Series(
            [float(equity[d]) for d in days],
            index=pd.DatetimeIndex([pd.Timestamp(d) for d in days]),
            name="equity",
        )
        w_df = pd.DataFrame.from_dict(weights, orient="index").fillna(0.0)
        w_df.index = pd.DatetimeIndex([pd.Timestamp(d) for d in w_df.index])
        m = compute_metrics(eq_s, float(traded), len(broker.fills))
        return BacktestResult(
            equity=eq_s,
            drawdown=drawdown(eq_s),
            weights=w_df,
            fills=list(broker.fills),
            metrics=m,
            benchmark=None,
        )


def _run_one(args: tuple[Experiment, date, int, int]) -> dict[str, Any]:
    exp, end, cap_usd, qty_scale = args
    t0 = time.time()
    c = _CTX
    plan: OrderPlanParams = c["base_plan"]
    if qty_scale > 0:
        frac_map = {s: FractionalSupport.SUPPORTED for s in c["slim_bars"]}
        plan = replace(
            plan, qty_scale=qty_scale, fractional_support=frac_map, cost_model=c["costs"]
        )

    def_map = (
        c["def_maps"][(exp.rule.def_lookback, exp.rule.fallback_shy)]
        if exp.rule.def_mode != "none"
        else None
    )
    strat = DefensiveResearchCombo(
        c["cal"],
        exp.rule,
        base_cache=c["base_cache"],
        picks_raw=c["picks_raw"],
        picks_buf10=c["picks_buf10"],
        def_monthly=def_map,
    )
    bt_cls = FractionalBacktester if qty_scale > 0 else Backtester
    bt = bt_cls(
        strat,
        c["slim_bars"],
        c["cal"],
        c["costs"],
        Decimal(cap_usd),
        plan,
        dict(exp.combo_params),
        benchmark=None,
        events=c["events"],
        universe=c["universe"],
    )
    res = bt.run(START, end)
    avg_invested = float(res.weights.sum(axis=1).mean()) if len(res.weights) else 0.0
    total_fees = sum((float(f.commission) for f in res.fills), 0.0)
    tag = exp.key if cap_usd == 100000 and qty_scale == 0 else f"{exp.key}@${cap_usd}"
    print(f"  [{tag}] 完成 ({time.time() - t0:.1f}s)", flush=True)
    out = {
        "key": exp.key,
        "tag": tag,
        "cap_usd": cap_usd,
        "end": end.isoformat(),
        "label": exp.label,
        "family": exp.family,
        "equity": res.equity,
        "turnover": res.metrics.turnover,
        "stats": trade_stats(round_trips(res.fills)),
        "avg_invested": avg_invested,
        "total_fees": total_fees,
        "total_days": strat.total_days,
        "def_active_days": strat.def_active_days,
        "def_asset_days": dict(strat.def_asset_days),
    }
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    with (CACHE_DIR / f"{tag}.pkl").open("wb") as wfh:
        pickle.dump(out, wfh)
    return out


# ---- 2008–2014 独立危机检验 ----


def run_crisis_check_2008_2014(
    store: ParquetStore, cal: TradingCalendar, costs: CostModel, plan: OrderPlanParams
) -> list[dict[str, Any]]:
    """使用本地 2006–2014 完整 ETF 日线，在未污染危机区间验证跨资产防御引擎。"""
    syms = ("SPY", "QQQ", "GLD", "TLT", "SHY")
    bars = {s: store.read_bars(s, CRISIS_DATA_START, CRISIS_END) for s in syms}
    def_63 = precompute_defensive_monthly(
        bars, cal, CRISIS_START, CRISIS_END, lookback=63, trend_ma=120, fallback_shy=True
    )
    def_126 = precompute_defensive_monthly(
        bars, cal, CRISIS_START, CRISIS_END, lookback=126, trend_ma=120, fallback_shy=True
    )

    rows: list[dict[str, Any]] = []
    cases: list[tuple[str, str, Strategy]] = [
        ("DEF_63", "纯防御引擎 (63d GLD/TLT/SHY)", StandaloneDefensiveStrategy(cal, def_63)),
        ("DEF_126", "纯防御引擎 (126d GLD/TLT/SHY)", StandaloneDefensiveStrategy(cal, def_126)),
        (
            "SPY80_DEF20",
            "80% SPY + 20% 防御引擎 (126d)",
            StandaloneDefensiveStrategy(cal, def_126, equity_symbol="SPY", equity_weight=0.80),
        ),
        (
            "QQQ80_DEF20",
            "80% QQQ + 20% 防御引擎 (126d)",
            StandaloneDefensiveStrategy(cal, def_126, equity_symbol="QQQ", equity_weight=0.80),
        ),
    ]
    for code, label, strat in cases:
        bt = Backtester(strat, bars, cal, costs, CASH, plan, {}, benchmark=None)
        res = bt.run(CRISIS_START, CRISIS_END)
        m = compute_metrics(res.equity)
        yr = _yearly_returns(res.equity)
        rows.append(
            {
                "code": code,
                "label": label,
                "m": m,
                "y2008": yr.get(2008, float("nan")),
                "y2011": yr.get(2011, float("nan")),
            }
        )

    for sym in ("SPY", "QQQ"):
        a = bars[sym]["adj_close"]
        sub = a[(a.index >= pd.Timestamp(CRISIS_START)) & (a.index <= pd.Timestamp(CRISIS_END))]
        eq = buy_and_hold(sub, float(CASH))
        m = compute_metrics(eq)
        yr = _yearly_returns(eq)
        rows.append(
            {
                "code": f"BENCH_{sym}",
                "label": f"基准：买入持有 {sym}",
                "m": m,
                "y2008": yr.get(2008, float("nan")),
                "y2011": yr.get(2011, float("nan")),
            }
        )
    return rows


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
    cap_runs: Mapping[tuple[str, int], dict[str, Any]],
    crisis_rows: Sequence[dict[str, Any]],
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

    lines: list[str] = [
        "# Issue #176 研究报告：跨资产防御层（GLD/TLT/SHY）与 Combo V2 架构收口",
        "",
        f"生成时间：{datetime.now(UTC).strftime('%Y-%m-%d %H:%M UTC')}。"
        "设计文档：`docs/superpowers/specs/2027-01-01-defensive-overlay-research-design.md`；"
        "脚本：`scripts/research/defensive_overlay.py`。",
        "",
        f"- 主回测区间：`{START}` ~ `{end}`（样本内 `2015–2022`，历史伪样本外 `2023–2026-10`）；"
        "标准初始资金 `$100,000`；成本同 `#47`。",
        f"- 离线数据口径：有效标的 `{valid_count}` 只，缺失 `{missing_count}` 只，"
        f"校验剔除 `{invalid_count}` 只。",
        f"- 基线复现：`CTRL_base` CAGR `{_pct(b0_all.cagr)}` / MDD `{_pct(b0_all.max_drawdown)}` / "
        f"Sharpe `{_f2(b0_all.sharpe)}` / Turnover `{_f2(runs['CTRL_base']['turnover'])}`。",
        "",
        "## 一、核心结论",
        "",
        f"- **主方案晋级门禁判定**：通过全部 4 项门禁的主方案为 "
        f"**`{', '.join(passed) if passed else '无'}`**。",
        "",
        "## 二、全部方案绩效对比（2015–2026，`$100,000` 标准口径）",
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
            "## 四、防御层激活分布与交易统计",
            "",
            "| 代号 | 平均总仓位 | 防御层激活占比 | 防御标的持有天数 (GLD / TLT / SHY) | "
            "FIFO 笔数 / 胜率 / 盈亏比 |",
            "|---|---:|---:|---|---|",
        ]
    )
    for exp in EXPERIMENTS:
        r = runs[exp.key]
        ts = r["stats"]
        act = r["def_active_days"] / r["total_days"] if r["total_days"] else 0.0
        ad = r["def_asset_days"]
        dist = f"{ad.get('GLD', 0)} / {ad.get('TLT', 0)} / {ad.get('SHY', 0)}"
        lines.append(
            f"| `{exp.key}` | {_pct(r['avg_invested'])} | {_pct(act)} | {dist} | "
            f"{int(ts['count'])} / {_pct(ts['win_rate'])} / {_f2(ts['payoff'])} |"
        )

    lines.extend(
        [
            "",
            "## 五、独立 2008–2014 未污染危机检验（覆盖 2008 金融危机与 2011 欧债震荡）",
            "",
            "| 代号 | 方案 | 2008–2014 年化 | 最大回撤 | 夏普 | 卡玛 | 2008 危机年 | 2011 震荡年 |",
            "|---|---|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for row in crisis_rows:
        m: Metrics = row["m"]
        lines.append(
            f"| `{row['code']}` | {row['label']} | {_pct(m.cagr)} | {_pct(m.max_drawdown)} | "
            f"{_f2(m.sharpe)} | {_f2(m.calmar)} | {_pct(row['y2008'])} | {_pct(row['y2011'])} |"
        )

    lines.extend(
        [
            "",
            "## 六、资金阶段适配验证（`$3,000` 碎股 / `$10,000` 碎股 / `$100,000` 整股）",
            "",
            "| 方案 | `$3,000` (年化/夏普/MDD/总费用) | `$10,000` (年化/夏普/MDD/总费用) | "
            "`$100,000` (年化/夏普/MDD/总费用) |",
            "|---|---|---|---|",
        ]
    )
    for key in CAPITAL_KEYS:
        cells: list[str] = []
        for cap_usd, _ in CAPITAL_LEVELS:
            cr = cap_runs[(key, cap_usd)]
            cm, _, _ = split_metrics(cr["equity"], OOS_START)
            cells.append(
                f"{_pct(cm.cagr)} / {_f2(cm.sharpe)} / {_pct(cm.max_drawdown)} / "
                f"${cr['total_fees']:.0f}"
            )
        lines.append(f"| `{key}` | {' | '.join(cells)} |")

    yr_keys = [
        "CTRL_base",
        "A1_ov_63_t25",
        "A1b_ov_63_cash",
        "A2_sleeve_20",
        "A3_v2_rp30_buf10",
        "A3_v2_rp30_buf10_ov",
    ]
    yr_map = {k: _yearly_returns(runs[k]["equity"]) for k in yr_keys}
    yr_map["QQQ"] = _yearly_returns(qqq_eq)
    yr_map["SPY"] = _yearly_returns(spy_eq)

    lines.extend(
        [
            "",
            "## 七、逐年收益对照（2015–2026）",
            "",
            "| 年份 | `CTRL_base` | `A1_ov_63_t25` | `A1b_ov_63_cash` | `A2_sleeve_20` | "
            "`A3_v2_rp30_buf10` | `A3_v2_rp30_buf10_ov` | QQQ | SPY |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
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
            "- 本研究离线复用本地 `data/parquet`，未修改任何生产策略与配置文件。",
            "- `$3,000` / `$10,000` 碎股回测假设所有标的均支持 4 位小数碎股，且费用采用"
            "`configs/base.yaml` 老虎固定式套餐模型（每笔最低 `$1` 平台费，封顶成交额 0.5%）。",
            "",
        ]
    )
    return "\n".join(lines), passed


def main() -> None:
    parser = argparse.ArgumentParser(description="Issue #176 跨资产防御层与 Combo V2 收口研究")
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
    all_syms.update({"QQQ", "SPY", *ALL_DEFENSIVE})

    print(f"加载并校验本地离线日线（候选 {len(all_syms)} 只）...", flush=True)
    bars, missing, invalid = load_validated_local_bars(store, cal, all_syms, args.end)
    print(
        f"有效标的 {len(bars)} 只，缺失 {len(missing)} 只，校验剔除 {len(invalid)} 只 "
        f"({time.time() - t_all:.1f}s)",
        flush=True,
    )

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    end_iso = args.end.isoformat()
    if args.reuse_cache and BASE_CACHE_FILE.exists():
        with BASE_CACHE_FILE.open("rb") as rfh:
            cached_base = pickle.load(rfh)
        base_cache: dict[date, BaseDaySlice] = cached_base["base_cache"]
        picks_raw: dict[date, list[str]] = cached_base["picks_raw"]
        picks_buf10: dict[date, list[str]] = cached_base["picks_buf10"]
        print(f"复用基础子仓缓存：{len(base_cache)} 日", flush=True)
    else:
        t_b = time.time()
        base_cache, picks_raw, picks_buf10 = _precompute_base_sleeves(
            bars, universe, events, cal, START, args.end
        )
        with BASE_CACHE_FILE.open("wb") as wfh:
            pickle.dump(
                {"base_cache": base_cache, "picks_raw": picks_raw, "picks_buf10": picks_buf10},
                wfh,
            )
        print(
            f"预计算基础子仓缓存完成：{len(base_cache)} 日 ({time.time() - t_b:.1f}s)", flush=True
        )

    # 预计算防御标的月末序列
    def_maps: dict[tuple[int, bool], dict[date, str | None]] = {}
    for lb in (63, 126):
        for fb in (True, False):
            def_maps[(lb, fb)] = precompute_defensive_monthly(
                bars, cal, START, args.end, lookback=lb, trend_ma=120, fallback_shy=fb
            )

    needed_syms: set[str] = set(SwingParams().symbols) | {"QQQ", "SPY", *ALL_DEFENSIVE}
    for pk in (*picks_raw.values(), *picks_buf10.values()):
        needed_syms.update(pk)
    slim_bars = {s: bars[s] for s in sorted(needed_syms) if s in bars}

    # 组装 12 组标准实验 + 8 组小资金实验（$100k 复用标准实验）
    exp_map = {e.key: e for e in EXPERIMENTS}
    all_tasks: list[tuple[Experiment, date, int, int]] = [
        (e, args.end, 100000, 0) for e in EXPERIMENTS
    ]
    for key in CAPITAL_KEYS:
        for cap_usd, qscale in CAPITAL_LEVELS:
            if not (cap_usd == 100000 and qscale == 0):
                all_tasks.append((exp_map[key], args.end, cap_usd, qscale))

    done_map: dict[str, dict[str, Any]] = {}
    todo: list[tuple[Experiment, date, int, int]] = []
    for exp, end_d, cap_usd, qscale in all_tasks:
        tag = exp.key if cap_usd == 100000 and qscale == 0 else f"{exp.key}@${cap_usd}"
        p_cache = CACHE_DIR / f"{tag}.pkl"
        if args.reuse_cache and p_cache.exists():
            with p_cache.open("rb") as rfh:
                cached = pickle.load(rfh)
            if cached.get("end") == end_iso:
                done_map[tag] = cached
                continue
        todo.append((exp, end_d, cap_usd, qscale))

    if todo:
        print(f"启动 {args.workers} 进程并行运行 {len(todo)} 组回测...", flush=True)
        if args.workers <= 1:
            _init(slim_bars, events, universe, base_cache, picks_raw, picks_buf10, def_maps)
            for task in todo:
                r = _run_one(task)
                done_map[r["tag"]] = r
        else:
            with ProcessPoolExecutor(
                max_workers=args.workers,
                initializer=_init,
                initargs=(
                    slim_bars,
                    events,
                    universe,
                    base_cache,
                    picks_raw,
                    picks_buf10,
                    def_maps,
                ),
            ) as ex_pool:
                for r in ex_pool.map(_run_one, todo):
                    done_map[r["tag"]] = r

    runs = {e.key: done_map[e.key] for e in EXPERIMENTS}
    cap_runs: dict[tuple[str, int], dict[str, Any]] = {}
    for key in CAPITAL_KEYS:
        cap_runs[(key, 100000)] = runs[key]
        for cap_usd, qscale in CAPITAL_LEVELS:
            if not (cap_usd == 100000 and qscale == 0):
                cap_runs[(key, cap_usd)] = done_map[f"{key}@${cap_usd}"]

    # 基线复现校验
    b0, _, _ = split_metrics(runs["CTRL_base"]["equity"], OOS_START)
    assert abs(b0.cagr - BASE_EXPECT_CAGR) <= 0.002, f"CTRL_base CAGR 偏差：{b0.cagr}"
    assert abs(b0.max_drawdown - BASE_EXPECT_MDD) <= 0.002, f"CTRL_base MDD 偏差：{b0.max_drawdown}"
    assert abs(b0.sharpe - BASE_EXPECT_SHARPE) <= 0.02, f"CTRL_base Sharpe 偏差：{b0.sharpe}"
    print("基线复现校验通过！", flush=True)

    # 独立 2008–2014 危机检验
    ex = settings.executor
    crisis_rows = run_crisis_check_2008_2014(
        store,
        cal,
        CostModel.from_settings(settings.costs),
        OrderPlanParams(
            cash_buffer=Decimal(str(ex.cash_buffer)),
            min_trade_usd=Decimal(str(ex.min_trade_usd)),
            min_weight_diff=Decimal(str(ex.min_weight_diff)),
        ),
    )
    print("2008–2014 独立危机检验完成！", flush=True)

    def _px(sym: str) -> pd.Series:
        a = bars[sym]["adj_close"]
        return a[(a.index >= pd.Timestamp(START)) & (a.index <= pd.Timestamp(args.end))]

    qqq_eq = buy_and_hold(_px("QQQ"), float(CASH))
    spy_eq = buy_and_hold(_px("SPY"), float(CASH))
    report_text, passed = render_report(
        runs,
        cap_runs,
        crisis_rows,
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
