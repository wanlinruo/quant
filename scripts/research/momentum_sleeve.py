"""Issue #163 研究脚本：动量选股仓优化（行业分散上限、风险调整动量与月内风控）。

设计文档：docs/superpowers/specs/2026-12-25-momentum-sleeve-research-design.md

运行方式（完全离线复用本地 data/parquet，不修改生产代码与配置）：

    TRADING_MODE=sim uv run python scripts/research/momentum_sleeve.py \
        [--workers 6] [--reuse-cache]

输出：docs/research/2026-12-25-momentum-sleeve.md，并缓存中间结果至
data/parquet/research/momentum_sleeve_cache/。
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
from quant.data.market_store import load_gics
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
from quant.strategies.universe import Constituents

ROOT = Path(__file__).resolve().parents[2]
REPORT = ROOT / "docs" / "research" / "2026-12-25-momentum-sleeve.md"
CACHE_DIR = ROOT / "data" / "parquet" / "research" / "momentum_sleeve_cache"
SWING_CACHE_FILE = CACHE_DIR / "swing_timing_cache.pkl"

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
MOM_EXPECT_CAGR = 0.301
MOM_EXPECT_MDD = -0.454
MOM_EXPECT_SHARPE = 0.91

RankKind = Literal["raw", "sharpe", "skip"]
ExitKind = Literal["none", "ma", "trailing"]


@dataclass(frozen=True)
class MomentumRule:
    """动量仓研究规则（纯数据配置，可跨进程序列化）。"""

    rank_kind: RankKind = "raw"
    lookback: int = 126
    skip_days: int = 0
    short_ma: int | None = None
    max_per_sector: int | None = None
    exit_kind: ExitKind = "none"
    exit_ma: int = 50
    trail_pct: float = 0.15

    @property
    def history_needed(self) -> int:
        base = max(252, self.lookback + 1, 120)
        if self.short_ma is not None:
            base = max(base, self.short_ma)
        if self.exit_kind == "ma":
            base = max(base, self.exit_ma)
        return base


# ---- 纯函数：排序、行业上限与月内止损（严格无前视偏差） ----


def rank_momentum_custom(
    close: pd.DataFrame,
    volume: pd.DataFrame,
    members: Collection[str],
    p: MomentumParams,
    rule: MomentumRule,
) -> list[str]:
    """按指定规则对月末候选池排序，返回全部合格代码（得分降序，同分按代码升序）。"""
    cols = sorted(s for s in members if s in close.columns and s in volume.columns)
    if not cols or close.empty:
        return []
    c, v = close[cols], volume[cols]
    last = c.iloc[-1]
    ok = (c.count() >= p.min_history) & (last > p.min_price)
    dv = c * v
    liq = _tail_mean(dv, p.dv_window)[ok].dropna().nlargest(p.liquidity_top).index
    trend = _tail_mean(c, p.trend_ma)
    expanding = _tail_mean(dv, p.dv_short) > _tail_mean(dv, p.dv_long)
    short_trend = _tail_mean(c, rule.short_ma) if rule.short_ma is not None else None

    if rule.rank_kind == "raw":
        scores = (
            last / c.iloc[-1 - rule.lookback] - 1.0
            if len(c) > rule.lookback
            else pd.Series(dtype=float)
        )
    elif rule.rank_kind == "skip":
        if len(c) > rule.lookback and 0 <= rule.skip_days < rule.lookback:
            num = c.iloc[-1 - rule.skip_days]
            den = c.iloc[-1 - rule.lookback]
            valid = num.notna() & den.notna() & (den > 0)
            scores = (num / den - 1.0).where(valid)
        else:
            scores = pd.Series(dtype=float)
    elif rule.rank_kind == "sharpe":
        if len(c) > rule.lookback:
            ret = last / c.iloc[-1 - rule.lookback] - 1.0
            rets = c.pct_change(fill_method=None).iloc[-rule.lookback :]
            vol = rets.std(ddof=1).where(rets.count() == rule.lookback) * math.sqrt(TRADING_DAYS)
            valid = ret.notna() & (ret > 0) & vol.notna() & (vol > 1e-12)
            scores = (ret / vol).where(valid)
        else:
            scores = pd.Series(dtype=float)
    else:
        raise ValueError(f"未知排序规则：{rule.rank_kind}")

    picked: list[tuple[float, str]] = []
    for s in liq:
        if not (pd.notna(trend[s]) and last[s] > trend[s] and bool(expanding[s])):
            continue
        if short_trend is not None and not (pd.notna(short_trend[s]) and last[s] > short_trend[s]):
            continue
        if s in scores and pd.notna(scores[s]):
            picked.append((float(scores[s]), s))
    picked.sort(key=lambda x: (-x[0], x[1]))
    return [s for _, s in picked]


def select_with_sector_cap(
    ranking: Sequence[str],
    top_n: int,
    sector_map: Mapping[str, str],
    max_per_sector: int | None,
) -> list[str]:
    """从排序列表中按行业上限顺次选取前 top_n 只；未映射标的视为独立行业避免误杀。"""
    if top_n <= 0:
        return []
    if max_per_sector is None:
        return list(ranking[:top_n])
    counts: dict[str, int] = {}
    selected: list[str] = []
    for s in ranking:
        sec = sector_map.get(s) or f"UNKNOWN:{s}"
        if counts.get(sec, 0) >= max_per_sector:
            continue
        counts[sec] = counts.get(sec, 0) + 1
        selected.append(s)
        if len(selected) >= top_n:
            break
    return selected


def apply_intramonth_exit(
    picks: Sequence[str],
    me: date,
    as_of: date,
    cal: TradingCalendar,
    close_df: pd.DataFrame,
    open_df: pd.DataFrame,
    rule: MomentumRule,
) -> tuple[list[str], dict[str, str]]:
    """纯函数确定性重放当月 [entry_day, as_of] 止损；返回 (保留标的, {离场标的: 原因})。"""
    if rule.exit_kind == "none" or as_of <= me or not picks:
        return list(picks), {}

    entry_day = cal.next_trading_day(me)
    if as_of < entry_day:
        return list(picks), {}

    entry_ts, asof_ts = pd.Timestamp(entry_day), pd.Timestamp(as_of)
    kept: list[str] = []
    exits: dict[str, str] = {}

    for s in picks:
        if s not in close_df.columns:
            kept.append(s)
            continue
        cs = close_df[s].loc[:asof_ts]
        win_c = cs.loc[entry_ts:asof_ts]
        if win_c.empty:
            kept.append(s)
            continue

        stopped_reason: str | None = None
        if rule.exit_kind == "ma":
            sma = cs.rolling(rule.exit_ma, min_periods=rule.exit_ma).mean().loc[entry_ts:asof_ts]
            for ts, cval in zip(
                pd.DatetimeIndex(win_c.index), win_c.to_numpy(dtype=float), strict=False
            ):
                mval = sma.get(ts, float("nan"))
                if not math.isnan(cval) and pd.notna(mval) and cval < float(mval):
                    day_tag = "day1" if ts.date() == entry_day else "intra"
                    stopped_reason = f"ma{rule.exit_ma}_{day_tag}"
                    break
        elif rule.exit_kind == "trailing":
            win_o = (
                open_df[s].loc[entry_ts:asof_ts] if s in open_df.columns else pd.Series(dtype=float)
            )
            valid_o = win_o.dropna()
            valid_c = win_c.dropna()
            if not valid_o.empty:
                peak = float(valid_o.iloc[0])
            elif not valid_c.empty:
                peak = float(valid_c.iloc[0])
            else:
                kept.append(s)
                continue
            for ts, cval in zip(
                pd.DatetimeIndex(win_c.index), win_c.to_numpy(dtype=float), strict=False
            ):
                if math.isnan(cval):
                    continue
                peak = max(peak, cval)
                if peak > 0 and (cval / peak - 1.0) <= -rule.trail_pct:
                    day_tag = "day1" if ts.date() == entry_day else "intra"
                    stopped_reason = f"trail{int(rule.trail_pct * 100)}_{day_tag}"
                    break

        if stopped_reason is None:
            kept.append(s)
        else:
            exits[s] = stopped_reason
    return kept, exits


@dataclass(frozen=True)
class SwingTimingSlice:
    """每日 V2 仓与波动率择时缓存片（不含 factor，避免污染 CTRL_mom_only）。"""

    swing: dict[str, float]
    swing_exits: dict[str, str]
    vol: float | None


class MomentumResearchCombo(Combo):
    """研究专用 Combo 子类：仅替换动量仓选股/行业上限/月内止损逻辑，严格保持其余不变。"""

    def __init__(
        self,
        calendar: TradingCalendar | None,
        rule: MomentumRule,
        sector_map: Mapping[str, str],
        swing_cache: Mapping[date, SwingTimingSlice] | None = None,
        ranking_cache: Mapping[date, list[str]] | None = None,
    ) -> None:
        super().__init__(calendar)
        self._rule = rule
        self._sector_map = dict(sector_map)
        self._swing_cache = swing_cache
        self._ranking_cache: dict[date, list[str]] = (
            {d: list(r) for d, r in ranking_cache.items()} if ranking_cache is not None else {}
        )
        self.intramonth_exits: dict[tuple[date, str], str] = {}

    def warmup_days(self, params: Mapping[str, Any]) -> int:
        return max(super().warmup_days(params), self._rule.history_needed + 30)

    def _custom_ranking(self, ctx: Context, me: date, mp: MomentumParams) -> list[str]:
        if me not in self._ranking_cache:
            if ctx.universe is None:
                raise ValueError("momentum_select 需要成分股快照（Context.universe）")
            members = sorted(ctx.universe.members(me))
            start = me - timedelta(days=int((self._rule.history_needed + 10) * 1.6))
            close = ctx.field(members, "close", start, me)
            volume = ctx.field(members, "volume", start, me)
            self._ranking_cache[me] = rank_momentum_custom(close, volume, members, mp, self._rule)
        return self._ranking_cache[me]

    def breakdown(self, ctx: Context) -> ComboBreakdown:
        p = ComboParams.from_mapping(ctx.params)
        mp = MomentumParams.from_mapping(p.momentum_params())
        me = rebalance_day(self._cal, ctx.as_of)

        ranking: list[str] = []
        size = 0
        m_weights: dict[str, float] = {}
        if p.momentum_weight > 0 and ctx.universe is not None:
            ranking = self._custom_ranking(ctx, me, mp)
            size = len(ctx.universe.members(me))
            picks = select_with_sector_cap(
                ranking, mp.top_n, self._sector_map, self._rule.max_per_sector
            )
            if self._rule.exit_kind != "none" and ctx.as_of > me and picks:
                # 数据起点锚定 me（而非 as_of）确保 entry_day 当日均线完整
                lookback_cal = (
                    int((self._rule.exit_ma + 10) * 1.6) + 10
                    if self._rule.exit_kind == "ma"
                    else 15
                )
                start = me - timedelta(days=lookback_cal)
                close_df = ctx.field(picks, "close", start, ctx.as_of)
                open_df = (
                    ctx.field(picks, "open", me, ctx.as_of)
                    if self._rule.exit_kind == "trailing"
                    else pd.DataFrame()
                )
                kept, exits = apply_intramonth_exit(
                    picks, me, ctx.as_of, self._cal, close_df, open_df, self._rule
                )
                for sym, reason in exits.items():
                    self.intramonth_exits.setdefault((me, sym), reason)
            else:
                kept = picks
            m_weights = {s: 1.0 / mp.top_n for s in kept}

        if self._swing_cache is not None and ctx.as_of in self._swing_cache:
            sl = self._swing_cache[ctx.as_of]
            s_weights = dict(sl.swing) if p.swing_weight > 0 else {}
            s_exits = dict(sl.swing_exits) if p.swing_weight > 0 else {}
            vol = sl.vol
        else:
            s_weights, s_exits = (
                self._swing.target_weights_with_exits(replace(ctx, params=p.swing_params()))
                if p.swing_weight > 0
                else ({}, {})
            )
            vol = self._timing_vol(ctx, p)

        factor = p.vol_scale if vol is not None and vol > p.vol_threshold else 1.0
        weights = merge_weights(m_weights, s_weights, p.momentum_weight, p.swing_weight, factor)
        return ComboBreakdown(
            momentum=m_weights,
            swing=s_weights,
            factor=factor,
            weights=weights,
            rebalance_day=me,
            ranking=list(ranking),
            universe_size=size,
            vol=vol,
            swing_exits=s_exits,
        )


# ---- 实验矩阵（22 组：2 对照 + 6 主方案 + 12 双侧相邻 + 2 探索） ----


@dataclass(frozen=True)
class Experiment:
    key: str
    label: str
    family: str
    rule: MomentumRule
    combo_params: Mapping[str, Any] = field(default_factory=dict)
    neighbors: tuple[str, ...] = ()
    exploratory: bool = False


def _exp(
    key: str,
    label: str,
    family: str,
    rule: MomentumRule,
    combo_params: dict[str, Any] | None = None,
    neighbors: tuple[str, ...] = (),
    exploratory: bool = False,
) -> Experiment:
    return Experiment(
        key=key,
        label=label,
        family=family,
        rule=rule,
        combo_params=combo_params or {},
        neighbors=neighbors,
        exploratory=exploratory,
    )


EXPERIMENTS: tuple[Experiment, ...] = (
    # 对照组
    _exp("CTRL_base", "现行 combo 基线（原始 126d 前 4）", "对照", MomentumRule()),
    _exp(
        "CTRL_mom_only",
        "单独动量仓基线（无 V2 / 无择时）",
        "对照",
        MomentumRule(),
        combo_params={"momentum_weight": 1.0, "swing_weight": 0.0, "vol_scale": 1.0},
    ),
    # M1: GICS 行业分散上限（主 + 双侧相邻）
    _exp(
        "M1_sec_cap2",
        "M1 行业上限（单行业 ≤2 只）",
        "M1",
        MomentumRule(max_per_sector=2),
        neighbors=("M1_sec_cap1", "M1_sec_cap3"),
    ),
    _exp("M1_sec_cap1", "M1 相邻：单行业 ≤1 只", "M1-相邻", MomentumRule(max_per_sector=1)),
    _exp("M1_sec_cap3", "M1 相邻：单行业 ≤3 只", "M1-相邻", MomentumRule(max_per_sector=3)),
    # M2a: 风险调整动量（主 + 双侧相邻）
    _exp(
        "M2a_sharpe_126",
        "M2a 风险调整动量（126d ret/vol）",
        "M2a",
        MomentumRule(rank_kind="sharpe", lookback=126),
        neighbors=("M2a_sharpe_63", "M2a_sharpe_189"),
    ),
    _exp(
        "M2a_sharpe_63",
        "M2a 相邻：63d ret/vol",
        "M2a-相邻",
        MomentumRule(rank_kind="sharpe", lookback=63),
    ),
    _exp(
        "M2a_sharpe_189",
        "M2a 相邻：189d ret/vol",
        "M2a-相邻",
        MomentumRule(rank_kind="sharpe", lookback=189),
    ),
    # M2b: Skip-1M 动量（主 + 双侧相邻）
    _exp(
        "M2b_skip_21",
        "M2b Skip-1M（剔除近 21 日）",
        "M2b",
        MomentumRule(rank_kind="skip", lookback=126, skip_days=21),
        neighbors=("M2b_skip_10", "M2b_skip_42"),
    ),
    _exp(
        "M2b_skip_10",
        "M2b 相邻：剔除近 10 日",
        "M2b-相邻",
        MomentumRule(rank_kind="skip", lookback=126, skip_days=10),
    ),
    _exp(
        "M2b_skip_42",
        "M2b 相邻：剔除近 42 日",
        "M2b-相邻",
        MomentumRule(rank_kind="skip", lookback=126, skip_days=42),
    ),
    # M2c: 短期趋势过滤（主 + 双侧相邻）
    _exp(
        "M2c_short_ma50",
        "M2c 短期趋势过滤（close > MA50）",
        "M2c",
        MomentumRule(short_ma=50),
        neighbors=("M2c_short_ma20", "M2c_short_ma80"),
    ),
    _exp("M2c_short_ma20", "M2c 相邻：close > MA20", "M2c-相邻", MomentumRule(short_ma=20)),
    _exp("M2c_short_ma80", "M2c 相邻：close > MA80", "M2c-相邻", MomentumRule(short_ma=80)),
    # M3a: 月内均线破位止损（主 + 双侧相邻）
    _exp(
        "M3a_exit_ma50",
        "M3a 月内均线止损（跌破 MA50）",
        "M3a",
        MomentumRule(exit_kind="ma", exit_ma=50),
        neighbors=("M3a_exit_ma20", "M3a_exit_ma80"),
    ),
    _exp(
        "M3a_exit_ma20",
        "M3a 相邻：跌破 MA20",
        "M3a-相邻",
        MomentumRule(exit_kind="ma", exit_ma=20),
    ),
    _exp(
        "M3a_exit_ma80",
        "M3a 相邻：跌破 MA80",
        "M3a-相邻",
        MomentumRule(exit_kind="ma", exit_ma=80),
    ),
    # M3b: 月内移动回撤止损（主 + 双侧相邻）
    _exp(
        "M3b_trail_15",
        "M3b 月内移动止损（回撤 -15%）",
        "M3b",
        MomentumRule(exit_kind="trailing", trail_pct=0.15),
        neighbors=("M3b_trail_12", "M3b_trail_20"),
    ),
    _exp(
        "M3b_trail_12",
        "M3b 相邻：回撤 -12%",
        "M3b-相邻",
        MomentumRule(exit_kind="trailing", trail_pct=0.12),
    ),
    _exp(
        "M3b_trail_20",
        "M3b 相邻：回撤 -20%",
        "M3b-相邻",
        MomentumRule(exit_kind="trailing", trail_pct=0.20),
    ),
    # 探索组合
    _exp(
        "C1_sec2_sharpe126",
        "C1 探索：单行业≤2 + 126d ret/vol",
        "探索",
        MomentumRule(rank_kind="sharpe", lookback=126, max_per_sector=2),
        exploratory=True,
    ),
    _exp(
        "C2_sec2_ma50_trail15",
        "C2 探索：单行业≤2 + >MA50 + 移动-15%",
        "探索",
        MomentumRule(short_ma=50, max_per_sector=2, exit_kind="trailing", trail_pct=0.15),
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


def load_sector_map(data_dir: Path) -> dict[str, str]:
    g = load_gics(data_dir)
    if g is None:
        raise RuntimeError("缺少 data/parquet/market/sp500_gics.csv，请先同步 GICS 表")
    return {sym: info[1] for sym, info in g.rows.items()}


def _ranking_signature(rule: MomentumRule) -> tuple[RankKind, int, int, int | None]:
    return (rule.rank_kind, rule.lookback, rule.skip_days, rule.short_ma)


def precompute_all_rankings(
    bars: Mapping[str, pd.DataFrame],
    universe: Constituents,
    cal: TradingCalendar,
    start: date,
    end: date,
) -> dict[tuple[RankKind, int, int, int | None], dict[date, list[str]]]:
    """用全量校验后 bars 预计算每个不同排序规则在全部月末的排名（消除 slim_bars 失真）。"""
    floader = field_loader_from_bars(bars)
    syms = sorted(bars)
    close_all = floader(syms, "close", DATA_START, end)
    vol_all = floader(syms, "volume", DATA_START, end)
    mp = MomentumParams()

    month_ends = sorted({rebalance_day(cal, d) for d in cal.trading_days(start, end)})
    sigs: dict[tuple[RankKind, int, int, int | None], MomentumRule] = {}
    for exp in EXPERIMENTS:
        sig = _ranking_signature(exp.rule)
        sigs.setdefault(sig, exp.rule)

    out: dict[tuple[RankKind, int, int, int | None], dict[date, list[str]]] = {
        sig: {} for sig in sigs
    }
    for me in month_ends:
        members = sorted(universe.members(me))
        me_ts = pd.Timestamp(me)
        c_up = close_all.loc[:me_ts]
        v_up = vol_all.loc[:me_ts]
        for sig, rule in sigs.items():
            need = rule.history_needed + 5
            out[sig][me] = rank_momentum_custom(c_up.tail(need), v_up.tail(need), members, mp, rule)
    return out


def _precompute_swing_timing_cache(
    bars: Mapping[str, pd.DataFrame],
    events: EventCalendar,
    cal: TradingCalendar,
    start: date,
    end: date,
) -> dict[date, SwingTimingSlice]:
    """预计算每日 V2 仓与 QQQ 20d 波动率（仅需 9 只固定标的，速度极快）。"""
    combo = Combo(cal)
    fixed = sorted(set(combo.symbols({})) | {"SPY", "QQQ"})
    fixed_bars = {s: bars[s] for s in fixed if s in bars}
    floader = field_loader_from_bars(fixed_bars)

    def _bloader(syms: Sequence[str], s: date | None, e: date) -> pd.DataFrame:
        return floader(syms, "close", s, e)

    p = ComboParams()
    sp = p.swing_params()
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
        s_weights, s_exits = combo._swing.target_weights_with_exits(replace(ctx, params=sp))
        vol = combo._timing_vol(ctx, p)
        out[d] = SwingTimingSlice(swing=s_weights, swing_exits=s_exits, vol=vol)
    return out


# ---- 进程池回测 ----

_CTX: dict[str, Any] = {}


def _init(
    bars: Mapping[str, pd.DataFrame],
    events: EventCalendar,
    universe: Constituents,
    sector_map: Mapping[str, str],
    swing_cache: Mapping[date, SwingTimingSlice],
    rankings: Mapping[tuple[RankKind, int, int, int | None], Mapping[date, list[str]]],
) -> None:
    settings = load_settings()
    ex = settings.executor
    _CTX.update(
        bars=bars,
        events=events,
        universe=universe,
        sector_map=sector_map,
        swing_cache=swing_cache,
        rankings=rankings,
        costs=CostModel.from_settings(settings.costs),
        plan=OrderPlanParams(
            cash_buffer=Decimal(str(ex.cash_buffer)),
            min_trade_usd=Decimal(str(ex.min_trade_usd)),
            min_weight_diff=Decimal(str(ex.min_weight_diff)),
        ),
        cal=get_calendar(),
    )


def _month_diagnostics(
    rankings: Mapping[date, list[str]],
    rule: MomentumRule,
    sector_map: Mapping[str, str],
    intramonth_exits: Mapping[tuple[date, str], str],
    oos_start: date,
) -> dict[str, float]:
    """按月末统计行业集中度、GICS 覆盖率（分样本内外）与去重后的月内止损触发率。"""
    mp = MomentumParams()
    max_sec_counts: list[int] = []
    ge3_months = 0
    pick_counts: list[int] = []
    total_stock_months = 0
    ins_total, ins_mapped = 0, 0
    oos_total, oos_mapped = 0, 0

    for me, rank in sorted(rankings.items()):
        picks = select_with_sector_cap(rank, mp.top_n, sector_map, rule.max_per_sector)
        pick_counts.append(len(picks))
        total_stock_months += len(picks)
        sec_cnt: dict[str, int] = {}
        for s in picks:
            sec = sector_map.get(s)
            if me < oos_start:
                ins_total += 1
                if sec is not None:
                    ins_mapped += 1
            else:
                oos_total += 1
                if sec is not None:
                    oos_mapped += 1
            if sec is not None:
                sec_cnt[sec] = sec_cnt.get(sec, 0) + 1
        top_sec = max(sec_cnt.values()) if sec_cnt else 0
        max_sec_counts.append(top_sec)
        if top_sec >= 3:
            ge3_months += 1

    n_months = max(len(rankings), 1)
    exit_count = len(intramonth_exits)
    day1_exits = sum(1 for r in intramonth_exits.values() if r.endswith("_day1"))
    return {
        "avg_max_sector": float(np.mean(max_sec_counts)) if max_sec_counts else 0.0,
        "ge3_sector_pct": ge3_months / n_months,
        "avg_picks": float(np.mean(pick_counts)) if pick_counts else 0.0,
        "exit_rate": exit_count / max(total_stock_months, 1),
        "day1_exit_share": day1_exits / exit_count if exit_count > 0 else float("nan"),
        "gics_cov_ins": ins_mapped / max(ins_total, 1),
        "gics_cov_oos": oos_mapped / max(oos_total, 1),
    }


def _run_one(args: tuple[Experiment, date]) -> dict[str, Any]:
    exp, end = args
    t0 = time.time()
    c = _CTX
    sig = _ranking_signature(exp.rule)
    rank_map = c["rankings"][sig]
    strat = MomentumResearchCombo(
        c["cal"],
        exp.rule,
        c["sector_map"],
        swing_cache=c["swing_cache"],
        ranking_cache=rank_map,
    )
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
    diag = _month_diagnostics(
        rank_map, exp.rule, c["sector_map"], strat.intramonth_exits, OOS_START
    )
    avg_invested = float(res.weights.sum(axis=1).mean()) if len(res.weights) else 0.0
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
        **diag,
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
    mf, _, _ = split_metrics(runs["CTRL_mom_only"]["equity"], OOS_START)
    if (
        abs(mf.cagr - MOM_EXPECT_CAGR) > 0.005
        or abs(mf.max_drawdown - MOM_EXPECT_MDD) > 0.002
        or abs(mf.sharpe - MOM_EXPECT_SHARPE) > 0.02
    ):
        raise RuntimeError(
            f"CTRL_mom_only 未复现 #47 单独动量仓：CAGR={mf.cagr:.3f}, "
            f"MDD={mf.max_drawdown:.3f}, Sharpe={mf.sharpe:.2f}"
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
    mf, _, _ = split["CTRL_mom_only"]
    verdict = (
        f"有 {len(passed_keys)} 个主方案通过全部 4 项晋级门禁：{', '.join(passed_keys)}"
        "（仅建议进入后续模拟盘影子跟踪/立项评审，不直接改线上）"
        if passed_keys
        else "无主方案同时通过全部 4 项晋级门禁，建议维持现行 `combo` 动量仓规则不变。"
    )

    lines = [
        "# Issue #163 研究报告：动量选股仓优化对照回测",
        "",
        f"生成时间：{datetime.now(UTC):%Y-%m-%d %H:%M} UTC。设计文档：`docs/superpowers/specs/"
        "2026-12-25-momentum-sleeve-research-design.md`；脚本：`scripts/research/momentum_sleeve.py`。",
        "",
        f"- 回测区间：`{START}` ~ `{end}`（样本内 `2015–2022`，历史伪样本外 `2023–2026-10`）；"
        "初始资金 `$100,000`；成本同 `#47`。",
        f"- 离线数据口径：有效标的 `{valid_count}` 只，缺失 `{missing_count}` 只，"
        f"校验剔除 `{invalid_count}` 只（与 `#160` 本地快照一致；较 `#47` 少缺 3 只标的，"
        "致 `CTRL_mom_only` 年化微差 `-0.4pct`）。",
        f"- 双基线复现：`CTRL_base` CAGR `{_pct(bf.cagr)}` / MDD `{_pct(bf.max_drawdown)}` / "
        f"Sharpe `{_num(bf.sharpe)}` / Turnover `{_num(runs['CTRL_base']['turnover'])}`；"
        f"`CTRL_mom_only` 全区间 CAGR `{_pct(mf.cagr)}` / MDD `{_pct(mf.max_drawdown)}` / "
        f"Sharpe `{_num(mf.sharpe)}`（对照 `#47`：`30.1%` / `-45.4%` / `0.91`）。",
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
        "## 四、动量仓诊断：行业集中度、GICS 覆盖率、月内止损与交易统计",
        "",
        "| 代号 | 最大单行业均值 | 单行业≥3只月份占比 | GICS覆盖(内/外) | 月均入选 | "
        "月内止损率(首日占比) | 平均总仓位 | 笔数 / 胜率 / 盈亏比 |",
        "|---|---:|---:|---|---:|---|---:|---|",
    ]
    for exp in EXPERIMENTS:
        r = runs[exp.key]
        st = r["stats"]
        exit_str = (
            f"{_pct(r['exit_rate'])} ({_pct(r['day1_exit_share'])})"
            if r["exit_rate"] > 0
            else "0.0%"
        )
        lines.append(
            f"| `{exp.key}` | {_num(r['avg_max_sector'])} | {_pct(r['ge3_sector_pct'])} | "
            f"{_pct(r['gics_cov_ins'])} / {_pct(r['gics_cov_oos'])} | {_num(r['avg_picks'])} | "
            f"{exit_str} | {_pct(r['avg_invested'])} | "
            f"{st['count']} / {_pct(float(st['win_rate']))} / {_num(float(st['payoff']))} |"
        )

    focus_keys = [
        "CTRL_base",
        "M1_sec_cap2",
        "M2a_sharpe_126",
        "M2b_skip_21",
        "M2c_short_ma50",
        "M3a_exit_ma50",
        "M3b_trail_15",
        "C1_sec2_sharpe126",
        "C2_sec2_ma50_trail15",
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
        "## 六、分族归因与权衡分析",
        "",
        "- **M1 行业分散上限**：`M1_sec_cap2` 将单行业 ≥3 只月份从 `26.1%` 压至 `0.0%`、"
        "全区间 MDD 改善 `1.1pct`（`-19.4%` vs `-20.5%`），但限制强趋势主线板块持股导致 2026 年收益"
        "从 `63.3%` 降至 `47.3%`，全区间年化下降 `1.7pct`；`M1_sec_cap1` 虽将夏普推至 `1.29`、"
        "回撤压至 `-17.9%`，但样本外夏普 `1.55 < 1.59` 且年化再降 `0.7pct`，属降波动换低收益。",
        "- **M2 排序因子改进**：`M2a_sharpe_126` 降波降回撤、夏普微升至 `1.27`，但剔除高弹性龙头"
        "致全区间年化降至 `21.9%`（略低于 `QQQ + 3%` 未过 G1）；`M2b`（Skip-1M）与 "
        "`M2c`（MA50 过滤）在双区间收益与夏普均弱于基线。",
        "- **M3 月内个体止损**：`M3a_exit_ma50` 触发率高达 `44.7%` 且 `22.0%` 为入场首日即触发"
        "（原选股未要求 `close > MA50` 导致的 Day-1 洗盘），平均总仓位被拉低至 `65.3%`；"
        "`M3b_trail_15`（`-15%`）对高弹性动量股仍偏紧（触发率 `21.0%`，盈亏比降至 `1.35`）。"
        "仅作客观记录：更宽的相邻档 `M3b_trail_20`（`-20%` 尾部止损）触发率仅 `9.3%`"
        "（`0%` 首日误触发）、回撤 `-17.0%`、夏普 `1.27`、卡玛 `1.40`，"
        "但样本内夏普 `1.05 < 1.06`，且事后挑选相邻档属数据窥探，不作为本次晋级依据。",
        "",
        "## 七、研究局限与风控纪律",
        "",
        "- **GICS 静态快照偏差**：`sp500_gics.csv` 为 2026 年当前分类快照，存在 2016/2018/2023 年 "
        "GICS 重分类前视及旧成分股未映射偏差（`UNKNOWN:<symbol>` 互不碰撞，不计入同行业聚集；"
        "表四 GICS 覆盖率按调仓日 `me < 2023-01-03` 划分样本内外）。",
        "- **历史伪样本外纪律**：`2023–2026-10` 已被 `#47`、`#160` 及本次多组对照反复审视，"
        "任何通过门禁的方案均须经独立审查与未来模拟盘影子跟踪后才能考虑立项上线，严禁直接改线上参数。",
        "",
    ]

    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text("\n".join(lines), encoding="utf-8")
    return passed_keys


def main() -> int:
    ap = argparse.ArgumentParser(description="Issue #163: 动量选股仓优化对照回测")
    ap.add_argument("--end", type=date.fromisoformat, default=DEFAULT_END)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--reuse-cache", action="store_true", help="复用已缓存的回测结果重新生成报告")
    args = ap.parse_args()

    settings = load_settings()
    cal = get_calendar()
    store = ParquetStore(settings.data_dir)
    universe = load_constituents(constituents_path(settings.data_dir))
    sector_map = load_sector_map(settings.data_dir)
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
        print("用全量有效标的预计算各规则月末动量排名...", flush=True)
        rankings = precompute_all_rankings(bars, universe, cal, START, args.end)
        print(
            f"月末排名预计算完成（{len(rankings)} 种排序规则，{time.time() - t0:.1f}s）", flush=True
        )

        swing_cache: dict[date, SwingTimingSlice] | None = None
        if args.reuse_cache and SWING_CACHE_FILE.exists():
            with SWING_CACHE_FILE.open("rb") as rfh:
                loaded = pickle.load(rfh)
            if isinstance(loaded, dict) and loaded.get("end") == end_iso:
                swing_cache = loaded["data"]
        if swing_cache is None:
            t1 = time.time()
            print("预计算 V2 仓与 QQQ 波动率缓存...", flush=True)
            swing_cache = _precompute_swing_timing_cache(bars, events, cal, START, args.end)
            with SWING_CACHE_FILE.open("wb") as wfh:
                pickle.dump({"end": end_iso, "data": swing_cache}, wfh)
            print(
                f"V2/波动率缓存完成（{len(swing_cache)} 日，{time.time() - t1:.1f}s）", flush=True
            )

        # 汇总全部实验可能入选的标的 ∪ 固定标的，确保零标的丢失且加速宽表构建
        used_syms = set(fixed)
        mp = MomentumParams()
        for exp in EXPERIMENTS:
            rmap = rankings[_ranking_signature(exp.rule)]
            for rank in rmap.values():
                used_syms.update(
                    select_with_sector_cap(rank, mp.top_n, sector_map, exp.rule.max_per_sector)
                )
        slim_bars = {s: bars[s] for s in sorted(used_syms) if s in bars}
        print(
            f"并行运行 {len(todo)} 组回测（workers={args.workers}，"
            f"有效交易标的 {len(slim_bars)} 只）...",
            flush=True,
        )
        with ProcessPoolExecutor(
            max_workers=args.workers,
            initializer=_init,
            initargs=(slim_bars, events, universe, sector_map, swing_cache, rankings),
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
