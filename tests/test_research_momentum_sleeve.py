"""Issue #163 动量选股仓研究脚本的单元测试：行业上限、排序因子、月内止损与等价性。"""

from __future__ import annotations

import importlib.util
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from quant.broker.sim import CostModel
from quant.core.calendar import get_calendar
from quant.engine.backtester import Backtester
from quant.engine.orders import OrderPlanParams
from quant.strategies.events import EventCalendar
from quant.strategies.momentum_select import MomentumParams
from quant.strategies.universe import Constituents

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "research" / "momentum_sleeve.py"


def _load_module() -> Any:
    spec = importlib.util.spec_from_file_location("momentum_sleeve_research", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


MS = _load_module()


def test_select_with_sector_cap_enforces_limit_and_isolates_unknown() -> None:
    """同行业最多入选 max_per_sector 只；未映射旧成分股互相独立不碰撞。"""
    ranking = ["A1", "A2", "A3", "U1", "U2", "B1"]
    sectors = {"A1": "Health Care", "A2": "Health Care", "A3": "Health Care", "B1": "Energy"}

    picks_cap2 = MS.select_with_sector_cap(ranking, 4, sectors, max_per_sector=2)
    assert picks_cap2 == ["A1", "A2", "U1", "U2"]

    picks_cap1 = MS.select_with_sector_cap(ranking, 4, sectors, max_per_sector=1)
    assert picks_cap1 == ["A1", "U1", "U2", "B1"]


def test_sharpe_momentum_prefers_smoother_trend_and_excludes_negative_returns() -> None:
    """风险调整动量偏好低波动稳健趋势，并剔除 ret_L <= 0 避免负收益除波动反转。"""
    idx = pd.bdate_range("2023-01-02", periods=280)
    # STEADY: 低波动稳步上涨；NOISY: 剧烈震荡；NEG: 近 126d 负收益
    steady_rets = np.where(np.arange(len(idx)) % 2 == 0, 0.0022, 0.0008)
    steady = 100.0 * np.cumprod(1.0 + steady_rets)
    noisy_rets = np.where(np.arange(len(idx)) % 2 == 0, 0.025, -0.021)
    noisy = 100.0 * np.cumprod(1.0 + noisy_rets)
    neg = np.concatenate([np.linspace(100, 150, 140), np.linspace(150, 130, 140)])
    # 让三只都在 MA120 之上且放量
    vol_arr = np.concatenate([np.full(240, 1_000_000.0), np.full(40, 2_000_000.0)])

    close = pd.DataFrame({"STEADY": steady, "NOISY": noisy, "NEG": neg}, index=idx)
    volume = pd.DataFrame({"STEADY": vol_arr, "NOISY": vol_arr, "NEG": vol_arr}, index=idx)
    mp = MomentumParams()
    rule = MS.MomentumRule(rank_kind="sharpe", lookback=126)

    ranked = MS.rank_momentum_custom(close, volume, ["STEADY", "NOISY", "NEG"], mp, rule)
    assert "NEG" not in ranked
    assert ranked[0] == "STEADY"


def test_skip_1m_and_short_ma_filter() -> None:
    """Skip-1M 跳过近 21 日短期冲高；short_ma 拦截已跌破 MA50 的旧强势股。"""
    idx = pd.bdate_range("2023-01-02", periods=280)
    # OLD_STRONG: 前段大涨至 210，近 25 日回落至 182（仍在 MA120 之上但低于 MA50）
    old_strong = np.concatenate(
        [np.linspace(100, 120, 140), np.linspace(120, 210, 115), np.linspace(210, 182, 25)]
    )
    # FRESH: 稳步涨至 175（高于 MA50 与 MA120）
    fresh = np.concatenate([np.linspace(100, 110, 140), np.linspace(110, 175, 140)])
    vol_arr = np.concatenate([np.full(240, 1_000_000.0), np.full(40, 2_000_000.0)])

    close = pd.DataFrame({"OLD": old_strong, "FRESH": fresh}, index=idx)
    volume = pd.DataFrame({"OLD": vol_arr, "FRESH": vol_arr}, index=idx)
    mp = MomentumParams()

    r_ma50 = MS.rank_momentum_custom(
        close, volume, ["OLD", "FRESH"], mp, MS.MomentumRule(short_ma=50)
    )
    assert r_ma50 == ["FRESH"]

    r_skip = MS.rank_momentum_custom(
        close, volume, ["OLD", "FRESH"], mp, MS.MomentumRule(rank_kind="skip", skip_days=21)
    )
    assert r_skip[0] == "OLD"


def test_intramonth_trailing_and_ma_exit_no_lookahead() -> None:
    """月内止损（trailing 与 ma）严格无前视：me 不触发，触发后整月不补回，含 day1/intra 标签。"""
    cal = get_calendar()
    days = cal.trading_days(date(2024, 1, 2), date(2024, 5, 31))
    idx = pd.DatetimeIndex([pd.Timestamp(d) for d in days])
    me = date(2024, 4, 30)
    entry_d = cal.next_trading_day(me)
    entry_pos = days.index(entry_d)

    # 1) trailing: 入场先涨至 120 抬高高水位，再跌至 100（-16.7% 触发 -15% 止损），随后反弹不补回
    px_t = np.full(len(idx), 100.0)
    px_t[entry_pos] = 100.0
    px_t[entry_pos + 1] = 120.0
    px_t[entry_pos + 2] = 100.0
    px_t[entry_pos + 3 :] = 130.0
    close_t = pd.DataFrame({"AAA": px_t}, index=idx)
    open_t = pd.DataFrame({"AAA": px_t}, index=idx)
    rule_t = MS.MomentumRule(exit_kind="trailing", trail_pct=0.15)

    k_me, e_me = MS.apply_intramonth_exit(["AAA"], me, me, cal, close_t, open_t, rule_t)
    assert k_me == ["AAA"] and e_me == {}

    k_b1, _ = MS.apply_intramonth_exit(
        ["AAA"], me, days[entry_pos + 1], cal, close_t, open_t, rule_t
    )
    assert k_b1 == ["AAA"]

    k_after, e_after = MS.apply_intramonth_exit(
        ["AAA"], me, days[entry_pos + 5], cal, close_t, open_t, rule_t
    )
    assert k_after == [] and e_after == {"AAA": "trail15_intra"}

    # 2) ma: DAY1（入场即低于 MA20）与 INTRA（月中跌破 MA20），且未来篡改不影响历史日
    px_d1 = np.full(len(idx), 100.0)
    px_d1[entry_pos] = 90.0  # 首日即低于 MA20 (~99.5)
    px_d1[entry_pos + 1 :] = 110.0

    px_in = np.full(len(idx), 100.0)
    px_in[entry_pos + 2] = 85.0  # 月中跌破 MA20
    px_in[entry_pos + 3 :] = 110.0

    close_m = pd.DataFrame({"D1": px_d1, "IN": px_in}, index=idx)
    rule_m = MS.MomentumRule(exit_kind="ma", exit_ma=20)

    k_day1, e_day1 = MS.apply_intramonth_exit(
        ["D1", "IN"], me, entry_d, cal, close_m, pd.DataFrame(), rule_m
    )
    assert k_day1 == ["IN"] and e_day1 == {"D1": "ma20_day1"}

    k_mid, e_mid = MS.apply_intramonth_exit(
        ["D1", "IN"], me, days[entry_pos + 4], cal, close_m, pd.DataFrame(), rule_m
    )
    assert k_mid == [] and e_mid == {"D1": "ma20_day1", "IN": "ma20_intra"}


def test_month_diagnostics_deduplicates_exits_and_counts_day1_share() -> None:
    """_month_diagnostics 正确统计行业集中度、止损率与首日触发占比。"""
    rankings = {
        date(2022, 11, 30): ["A1", "A2", "A3", "B1"],
        date(2023, 1, 31): ["A1", "B1", "C1", "U1"],
    }
    sectors = {
        "A1": "Health Care",
        "A2": "Health Care",
        "A3": "Health Care",
        "B1": "Energy",
        "C1": "Financials",
    }
    exits = {
        (date(2022, 11, 30), "A1"): "ma50_day1",
        (date(2023, 1, 31), "B1"): "ma50_intra",
    }
    diag = MS._month_diagnostics(rankings, MS.MomentumRule(), sectors, exits, date(2023, 1, 3))
    assert diag["ge3_sector_pct"] == 0.5
    assert diag["exit_rate"] == 2 / 8
    assert diag["day1_exit_share"] == 0.5
    assert diag["gics_cov_ins"] == 1.0
    assert diag["gics_cov_oos"] == 0.75


def test_precomputed_caches_match_uncached_backtest_and_mom_only_ignores_vol_scale() -> None:
    """验证预计算缓存与逐日重算逐位一致，且 CTRL_mom_only 不受 vol_scale=0.5 污染。"""
    cal = get_calendar()
    days = cal.trading_days(date(2023, 1, 3), date(2024, 6, 28))
    idx = pd.DatetimeIndex([pd.Timestamp(d) for d in days])

    qqq_px = 100.0 * np.cumprod(1.0 + np.where(np.arange(len(idx)) % 2 == 0, 0.03, -0.029))
    steady_px = 100.0 * np.cumprod(1.0 + np.full(len(idx), 0.002))
    vol_arr = np.concatenate([np.full(len(idx) - 40, 1_000_000.0), np.full(40, 2_000_000.0)])

    syms = ["AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "TSLA", "MU", "QQQ"]
    bars = {
        s: pd.DataFrame(
            {
                "open": qqq_px if s == "QQQ" else steady_px,
                "high": (qqq_px if s == "QQQ" else steady_px) * 1.01,
                "low": (qqq_px if s == "QQQ" else steady_px) * 0.99,
                "close": qqq_px if s == "QQQ" else steady_px,
                "adj_close": qqq_px if s == "QQQ" else steady_px,
                "volume": vol_arr,
            },
            index=idx,
        )
        for s in syms
    }
    universe = Constituents({date(2022, 12, 30): frozenset(syms)})
    events = EventCalendar(earnings={}, fomc=())
    sector_map = {s: "Information Technology" for s in syms}
    rule = MS.MomentumRule(max_per_sector=2)
    plan = OrderPlanParams(
        cash_buffer=Decimal("0.02"),
        min_trade_usd=Decimal("100"),
        min_weight_diff=Decimal("0.02"),
    )
    zero_cost = CostModel(Decimal("0"), Decimal("0"))

    swing_cache = MS._precompute_swing_timing_cache(
        bars, events, cal, date(2024, 5, 1), date(2024, 6, 28)
    )
    rankings = MS.precompute_all_rankings(bars, universe, cal, date(2024, 5, 1), date(2024, 6, 28))
    rmap = rankings[MS._ranking_signature(rule)]

    res_raw = Backtester(
        MS.MomentumResearchCombo(cal, rule, sector_map),
        bars,
        cal,
        zero_cost,
        Decimal("100000"),
        plan,
        {},
        None,
        events,
        universe,
    ).run(date(2024, 5, 1), date(2024, 6, 28))
    res_cached = Backtester(
        MS.MomentumResearchCombo(
            cal, rule, sector_map, swing_cache=swing_cache, ranking_cache=rmap
        ),
        bars,
        cal,
        zero_cost,
        Decimal("100000"),
        plan,
        {},
        None,
        events,
        universe,
    ).run(date(2024, 5, 1), date(2024, 6, 28))

    pd.testing.assert_series_equal(res_raw.equity, res_cached.equity)
    assert res_raw.signals == res_cached.signals

    # 验证 CTRL_mom_only（vol_scale=1.0, swing_weight=0.0）在 QQQ 高波下仍为 factor=1.0 且无 V2 仓
    res_mom = Backtester(
        MS.MomentumResearchCombo(
            cal, MS.MomentumRule(), sector_map, swing_cache=swing_cache, ranking_cache=rmap
        ),
        bars,
        cal,
        zero_cost,
        Decimal("100000"),
        plan,
        {"momentum_weight": 1.0, "swing_weight": 0.0, "vol_scale": 1.0},
        None,
        events,
        universe,
    ).run(date(2024, 5, 1), date(2024, 6, 28))
    assert all(a.timing_factor == 1.0 for a in res_mom.attribution.values())
    assert all(a.sleeves["swing"] == {} for a in res_mom.attribution.values())
