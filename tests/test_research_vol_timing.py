"""Issue #160 波动率择时研究脚本的单元测试：无前视偏差、边界条件与回测接线。"""

from __future__ import annotations

import importlib.util
import math
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from quant.broker.sim import CostModel
from quant.core.calendar import get_calendar
from quant.engine.backtester import Backtester
from quant.engine.orders import OrderPlanParams
from quant.strategies.events import EventCalendar
from quant.strategies.universe import Constituents

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "research" / "vol_timing.py"


def _load_module() -> Any:
    spec = importlib.util.spec_from_file_location("vol_timing_research", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


VT = _load_module()


def _series_from_returns(rets: list[float], start: str = "2024-01-02") -> pd.Series:
    idx = pd.bdate_range(start, periods=len(rets) + 1)
    prices = [100.0]
    for r in rets:
        prices.append(prices[-1] * (1.0 + r))
    return pd.Series(prices, index=idx, dtype=float)


def test_downside_vol_distinguishes_upside_rebound_from_crash() -> None:
    """强反弹（纯正收益）下行半波动率为 0，不触发减仓；暴跌触发减仓。"""
    rally = _series_from_returns([0.03] * 25)
    crash = _series_from_returns([-0.03] * 25)

    dv_rally, f_rally = VT.evaluate_timing(rally, VT.TimingRule("downside", threshold=0.30))
    dv_crash, f_crash = VT.evaluate_timing(crash, VT.TimingRule("downside", threshold=0.30))

    assert dv_rally == pytest.approx(0.0, abs=1e-12)
    assert f_rally == 1.0
    assert dv_crash is not None and dv_crash > 0.30
    assert f_crash == 0.5


def test_zero_vol_and_insufficient_data_fallback_to_one() -> None:
    """数据不足或零波动率时所有连续/离散规则均安全回退 factor=1.0，不触发除零。"""
    flat = _series_from_returns([0.0] * 30)
    short = _series_from_returns([0.01] * 5)

    for kind in (
        "symmetric",
        "downside",
        "trend_gated",
        "ewma",
        "continuous",
        "downside_continuous",
        "hysteresis",
    ):
        rule = VT.TimingRule(kind)
        _, f_flat = VT.evaluate_timing(flat, rule)
        _, f_short = VT.evaluate_timing(short, rule)
        assert f_flat == 1.0, f"{kind} failed on flat series"
        assert f_short == 1.0, f"{kind} failed on short series"


def test_trend_gated_releases_when_price_reclaims_ma() -> None:
    """高波动但收盘站上 MA20 时解除半仓；高波动且跌破 MA20 时维持半仓。"""
    # 先跌后大涨：20 日波动很高，但末日收盘显著高于 MA20
    rebound = _series_from_returns([-0.03] * 10 + [0.035] * 15)
    # 持续剧烈下跌：20 日波动很高，且末日收盘显著低于 MA20
    selloff = _series_from_returns([0.02] * 10 + [-0.035] * 15)
    rule = VT.TimingRule("trend_gated", threshold=0.30, trend_ma=20)

    vol_r, f_r = VT.evaluate_timing(rebound, rule)
    vol_s, f_s = VT.evaluate_timing(selloff, rule)

    assert vol_r is not None and vol_r > 0.30
    assert f_r == 1.0
    assert vol_s is not None and vol_s > 0.30
    assert f_s == 0.5


def test_hysteresis_band_holds_state_between_thresholds() -> None:
    """迟滞带：冲破 30% 切 0.5；回落至 26%~30% 之间保持 0.5；跌破 26% 恢复 1.0。"""
    # 构造 3 段：低波 -> 高波(>30%) -> 中波(约27%) -> 低波(<20%)
    rng = np.random.default_rng(42)
    low1 = list(rng.normal(0, 0.005, 40))
    high = [0.03, -0.03] * 12  # ~47% 年化波动
    mid = [0.0175, -0.0175] * 15  # ~28% 年化波动，位于 (26%, 30%)
    low2 = [0.004, -0.004] * 25  # ~6% 年化波动

    rule = VT.TimingRule("hysteresis", threshold=0.30, low_threshold=0.26, replay_days=250)

    s_high = _series_from_returns(low1 + high)
    v_h, f_h = VT.evaluate_timing(s_high, rule)
    assert v_h is not None and v_h > 0.30
    assert f_h == 0.5

    s_mid = _series_from_returns(low1 + high + mid)
    v_m, f_m = VT.evaluate_timing(s_mid, rule)
    assert v_m is not None and 0.26 < v_m < 0.30
    assert f_m == 0.5

    s_low = _series_from_returns(low1 + high + mid + low2)
    v_l, f_l = VT.evaluate_timing(s_low, rule)
    assert v_l is not None and v_l < 0.26
    assert f_l == 1.0


def test_no_lookahead_when_mutating_future_prices() -> None:
    """篡改 as_of 之后的未来价格，所有规则在 as_of 的输出必须逐位一致。"""
    rng = np.random.default_rng(7)
    base_rets = list(rng.normal(0.0005, 0.018, 320))
    full = _series_from_returns(base_rets)
    as_of_idx = 290
    mutated = full.copy()
    mutated.iloc[as_of_idx + 1 :] *= 0.2  # 极端篡改未来

    for exp in VT.EXPERIMENTS:
        v1, f1 = VT.evaluate_timing(full.iloc[: as_of_idx + 1], exp.rule)
        v2, f2 = VT.evaluate_timing(mutated.iloc[: as_of_idx + 1], exp.rule)
        assert f1 == f2
        if v1 is None or v2 is None:
            assert v1 is v2
        else:
            assert math.isclose(v1, v2, rel_tol=1e-12, abs_tol=1e-12)


def test_backtester_wiring_applies_custom_timing_rule_and_min_weight_diff() -> None:
    """端到端接线验证：Backtester.run 确实使用 VolTimingCombo 的新择时系数与死区覆盖。"""
    cal = get_calendar()
    days = cal.trading_days(date(2023, 1, 3), date(2024, 6, 28))
    idx = pd.DatetimeIndex([pd.Timestamp(d) for d in days])

    def _make_bar(prices: np.ndarray) -> pd.DataFrame:
        return pd.DataFrame(
            {
                "open": prices,
                "high": prices * 1.01,
                "low": prices * 0.99,
                "close": prices,
                "adj_close": prices,
                "volume": np.full(len(prices), 1_000_000.0),
            },
            index=idx,
        )

    # 构造剧烈波动的 QQQ（触发 symmetric 减仓），同时其他标的单调上涨
    qqq_rets = np.where(np.arange(len(idx)) % 2 == 0, 0.03, -0.029)
    qqq_px = 100.0 * np.cumprod(1.0 + qqq_rets)
    steady_px = 100.0 * np.cumprod(1.0 + np.full(len(idx), 0.002))

    syms = ["AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "TSLA", "MU", "QQQ"]
    bars = {s: _make_bar(qqq_px if s == "QQQ" else steady_px) for s in syms}
    universe = Constituents({date(2022, 12, 30): frozenset(syms)})
    events = EventCalendar(earnings={}, fomc=())
    plan = OrderPlanParams(
        cash_buffer=Decimal("0.02"),
        min_trade_usd=Decimal("100"),
        min_weight_diff=Decimal("0.02"),
    )

    strat_none = VT.VolTimingCombo(cal, VT.TimingRule("none", min_weight_diff=0.015))
    strat_sym = VT.VolTimingCombo(cal, VT.TimingRule("symmetric", threshold=0.30))
    assert strat_none.min_weight_diff == 0.015

    zero_cost = CostModel(Decimal("0"), Decimal("0"))
    bt_none = Backtester(
        strat_none, bars, cal, zero_cost, Decimal("100000"), plan, {}, None, events, universe
    )
    bt_sym = Backtester(
        strat_sym, bars, cal, zero_cost, Decimal("100000"), plan, {}, None, events, universe
    )
    assert bt_none.plan_params.min_weight_diff == Decimal("0.015")
    assert bt_sym.plan_params.min_weight_diff == Decimal("0.04")
    res_none = bt_none.run(date(2024, 5, 1), date(2024, 6, 28))
    res_sym = bt_sym.run(date(2024, 5, 1), date(2024, 6, 28))

    assert all(a.timing_factor == 1.0 for a in res_none.attribution.values())
    assert any(a.timing_factor == 0.5 for a in res_sym.attribution.values())
    assert res_sym.weights.sum(axis=1).mean() < res_none.weights.sum(axis=1).mean()


def test_continuous_rules_clip_between_scale_and_one() -> None:
    """连续波动率目标化：按 target_vol / vol 缩放并严格裁剪至 [scale, 1.0]。"""
    # 交替 ±2% → 年化波动率 ≈ 0.02 * sqrt(252) ≈ 31.75%
    mid_vol = _series_from_returns([0.02, -0.02] * 15)
    v, f = VT.evaluate_timing(mid_vol, VT.TimingRule("continuous", target_vol=0.25, scale=0.5))
    assert v is not None and 0.25 < v < 0.50
    assert f == pytest.approx(0.25 / v, rel=1e-9)
    assert 0.5 < f < 1.0

    # 极端高波 → 触发下限 0.5
    extreme = _series_from_returns([0.05, -0.05] * 15)
    _, f_ext = VT.evaluate_timing(extreme, VT.TimingRule("continuous", target_vol=0.25, scale=0.5))
    assert f_ext == 0.5


def test_base_cache_matches_uncached_breakdown_exactly() -> None:
    """VolTimingCombo 传入预计算 base_cache 与无缓存逐日计算结果逐项一致。"""
    cal = get_calendar()
    days = cal.trading_days(date(2023, 1, 3), date(2024, 6, 28))
    idx = pd.DatetimeIndex([pd.Timestamp(d) for d in days])
    steady_px = 100.0 * np.cumprod(1.0 + np.full(len(idx), 0.002))
    qqq_px = 100.0 * np.cumprod(1.0 + np.where(np.arange(len(idx)) % 2 == 0, 0.03, -0.029))
    syms = ["AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "TSLA", "MU", "QQQ"]
    bars = {
        s: pd.DataFrame(
            {
                "open": qqq_px if s == "QQQ" else steady_px,
                "high": (qqq_px if s == "QQQ" else steady_px) * 1.01,
                "low": (qqq_px if s == "QQQ" else steady_px) * 0.99,
                "close": qqq_px if s == "QQQ" else steady_px,
                "adj_close": qqq_px if s == "QQQ" else steady_px,
                "volume": np.full(len(idx), 1_000_000.0),
            },
            index=idx,
        )
        for s in syms
    }
    universe = Constituents({date(2022, 12, 30): frozenset(syms)})
    events = EventCalendar(earnings={}, fomc=())
    rule = VT.TimingRule("downside", threshold=0.30)
    plan = OrderPlanParams(
        cash_buffer=Decimal("0.02"),
        min_trade_usd=Decimal("100"),
        min_weight_diff=Decimal("0.02"),
    )
    zero_cost = CostModel(Decimal("0"), Decimal("0"))

    base_cache = VT._precompute_base_breakdowns(
        bars, events, universe, cal, date(2024, 5, 1), date(2024, 6, 28)
    )
    res_raw = Backtester(
        VT.VolTimingCombo(cal, rule),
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
        VT.VolTimingCombo(cal, rule, base_cache=base_cache),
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


def test_paper_window_overlay_counts_reduced_days_and_recovery() -> None:
    """paper_window_overlay 正确统计减仓天数与首次恢复全仓日。"""
    # 构造 280 日暖机 + 30 日先高波后低波
    rets = [0.002, -0.001] * 140 + [0.035, -0.035] * 6 + [0.002, -0.001] * 12
    s = _series_from_returns(rets, start="2025-09-01")
    start_d = s.index[280].date()
    end_d = s.index[-1].date()
    rows = VT.paper_window_overlay(s, start=start_d, end=end_d)
    by_key = {r["key"]: r for r in rows}
    assert by_key["CTRL_no_timing"]["reduced_days"] == 0
    assert by_key["CTRL_base"]["reduced_days"] > 0
    assert by_key["CTRL_base"]["first_recovered"] != "—"
