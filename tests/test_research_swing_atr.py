"""Issue #164 波段 V2 仓 ATR 止损与防洗盘研究脚本的单元测试。"""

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
from quant.strategies.combo import Combo
from quant.strategies.events import EventCalendar
from quant.strategies.swing_pullback import FRAME_FIELDS, SwingParams, compute_inputs, simulate
from quant.strategies.universe import Constituents

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "research" / "swing_atr.py"


def _load_module() -> Any:
    spec = importlib.util.spec_from_file_location("swing_atr_research", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


SA = _load_module()


def _make_bars(days: list[date], syms: list[str], seed: int = 11) -> dict[str, pd.DataFrame]:
    rng = np.random.default_rng(seed)
    idx = pd.DatetimeIndex([pd.Timestamp(d) for d in days])
    out: dict[str, pd.DataFrame] = {}
    for s in syms:
        rets = rng.normal(0.0012, 0.018, len(idx))
        c = 100.0 * np.cumprod(1.0 + rets)
        o = c * (1.0 + rng.normal(0.0, 0.004, len(idx)))
        h = np.maximum(o, c) * (1.0 + rng.uniform(0.002, 0.018, len(idx)))
        lo = np.minimum(o, c) * (1.0 - rng.uniform(0.002, 0.018, len(idx)))
        out[s] = pd.DataFrame(
            {
                "open": o,
                "high": h,
                "low": lo,
                "close": c,
                "adj_close": c,
                "volume": np.full(len(idx), 1_000_000.0),
            },
            index=idx,
        )
    return out


def test_atr_pct_first_day_is_nan_and_scales_with_range() -> None:
    """TR 首日无 prev_close 必须为 NaN；高波动标的 ATR_pct 显著高于低波动标的。"""
    idx = pd.bdate_range("2024-01-02", periods=30)
    low_c = pd.Series(100.0, index=idx)
    high_c = pd.Series(100.0, index=idx)
    frames = {
        "high": pd.DataFrame({"LOW": low_c * 1.005, "HIGH": high_c * 1.04}, index=idx),
        "low": pd.DataFrame({"LOW": low_c * 0.995, "HIGH": high_c * 0.96}, index=idx),
        "close": pd.DataFrame({"LOW": low_c, "HIGH": high_c}, index=idx),
    }
    atr = SA.compute_atr_pct(frames, ["LOW", "HIGH"], window=20)
    # 前 20 行（索引 0 为 NaN，需 20 个有效 TR）均应为 NaN，第 21 行（索引 20）起有效
    assert math.isnan(float(atr["LOW"].iloc[0]))
    assert math.isnan(float(atr["LOW"].iloc[19]))
    assert float(atr["LOW"].iloc[20]) == pytest.approx(0.01, rel=1e-6)
    assert float(atr["HIGH"].iloc[20]) == pytest.approx(0.08, rel=1e-6)

    # 覆盖隔夜跳空分支（|H - prev_C| 远大于 H - L）与 close <= 0 回退 NaN
    gap_c = pd.Series([100.0] * 10 + [110.0] * 20, index=idx)
    gap_frames = {
        "high": pd.DataFrame({"GAP": gap_c, "ZERO": pd.Series(0.0, index=idx)}, index=idx),
        "low": pd.DataFrame({"GAP": gap_c, "ZERO": pd.Series(0.0, index=idx)}, index=idx),
        "close": pd.DataFrame({"GAP": gap_c, "ZERO": pd.Series(0.0, index=idx)}, index=idx),
    }
    gap_atr = SA.compute_atr_pct(gap_frames, ["GAP", "ZERO"], window=20)
    # 索引 10 处单日跳空 TR=10，其余 19 日 TR=0 → 20 日均 TR=0.5，除以 110 ≈ 0.004545
    assert float(gap_atr["GAP"].iloc[20]) == pytest.approx(0.5 / 110.0, rel=1e-6)
    assert math.isnan(float(gap_atr["ZERO"].iloc[20]))


def test_default_swing_rule_matches_production_swing_pullback_exactly() -> None:
    """默认 SwingRule() 在 simulate_custom 中必须与生产 SwingPullback.simulate 逐日逐位一致。"""
    cal = get_calendar()
    days = cal.trading_days(date(2022, 6, 1), date(2024, 6, 28))
    syms = ["AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "TSLA", "MU", "QQQ"]
    bars = _make_bars(days, syms, seed=23)
    frames = {f: pd.DataFrame({s: bars[s][f] for s in syms}) for f in FRAME_FIELDS}
    sp = SwingParams.from_mapping(
        {
            "trend_ma": 120,
            "slope_days": 10,
            "support_ma": 20,
            "confirm": "close_strength",
            "exit_ma": 10,
            "use_inverse": False,
        }
    )
    inp = compute_inputs(frames, sp)
    atr_pct = SA.compute_atr_pct(frames, sp.symbols, window=20)
    events = EventCalendar(earnings={}, fomc=())

    for as_of in (date(2024, 3, 15), date(2024, 5, 1), date(2024, 6, 28)):
        ex_prod: dict[str, str] = {}
        ex_cust: dict[str, str] = {}
        w_prod = simulate(inp, sp, events, cal, as_of, ex_prod)
        w_cust = SA.simulate_custom(inp, atr_pct, sp, SA.SwingRule(), events, cal, as_of, ex_cust)
        assert w_cust == pytest.approx(w_prod, rel=1e-12, abs=1e-12)
        assert set(ex_cust) == set(ex_prod)


def test_equal_risk_sizing_caps_high_vol_before_room_scaling() -> None:
    """S3 等风险定仓在 room 缩放前限制高波股仓位，且释放的空间可分配给同日其他候选。"""
    cal = get_calendar()
    days = cal.trading_days(date(2023, 1, 3), date(2024, 3, 28))
    syms = ["AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "TSLA", "MU", "QQQ"]
    bars = _make_bars(days, syms, seed=7)
    frames = {f: pd.DataFrame({s: bars[s][f] for s in syms}) for f in FRAME_FIELDS}
    sp = SwingParams.from_mapping({"use_inverse": False})
    inp = compute_inputs(frames, sp)
    v = SA._View(inp, sp, cal, date(2024, 3, 28))
    i = len(v.days) - 1

    # 构造 holdings 占满 0.60（room=0.40），两只候选等波动且原权重各 0.30（总计 0.60 > room）
    v.vol[i, :] = 0.02
    held = {
        "NVDA": SA._Holding(v.days[i - 1], 100.0, 0.30, 0.07, 0.03),
        "META": SA._Holding(v.days[i - 1], 100.0, 0.30, 0.07, 0.03),
    }
    w_base = SA._size_custom(
        v, sp, i, ["AAPL", "MSFT"], held, {"AAPL": 0.14, "MSFT": 0.07}, risk_budget=None
    )
    w_rb = SA._size_custom(
        v, sp, i, ["AAPL", "MSFT"], held, {"AAPL": 0.14, "MSFT": 0.07}, risk_budget=0.021
    )
    # 无等风险上限时两者等分 0.40 → 各 0.20；有等风险上限时 AAPL 先被 cap 到 0.15，
    # 与 MSFT(0.25) 合计 0.40 恰好占满 room，MSFT 获得 0.25 > 0.20
    assert w_base["MSFT"] == pytest.approx(0.20, rel=1e-6)
    assert w_rb["AAPL"] <= 0.15 + 1e-12
    assert w_rb["MSFT"] > w_base["MSFT"] + 0.04


def test_pending_locks_signal_day_atr_and_cooldown_only_triggers_on_stop_or_sb() -> None:
    """端到端验证：_Pending 锁定信号日 ATR（零 1 日前视），且仅硬止损/破支撑触发冷却。"""
    cal = get_calendar()
    days = cal.trading_days(date(2023, 1, 3), date(2024, 3, 28))
    syms = ["AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "TSLA", "MU", "QQQ"]
    bars = _make_bars(days, syms, seed=13)
    frames = {f: pd.DataFrame({s: bars[s][f] for s in syms}) for f in FRAME_FIELDS}
    sp = SwingParams.from_mapping({"use_inverse": False, "exit_ma": 10})
    inp = compute_inputs(frames, sp)
    # 清空所有信号，只在倒数第 5 天给 AAPL 一个多头进场信号
    inp.long_sig.loc[:, :] = False
    sig_pos = len(inp.close) - 5
    entry_pos = sig_pos + 1
    check_pos = sig_pos + 2
    inp.long_sig.loc[inp.close.index[sig_pos], "AAPL"] = True
    # 令入场价=100、次日收盘=91（-9%），且高于支撑线避免 support_break 干扰
    inp.open.loc[inp.open.index[entry_pos], "AAPL"] = 100.0
    inp.close.loc[inp.close.index[entry_pos], "AAPL"] = 99.0
    inp.close.loc[inp.close.index[check_pos], "AAPL"] = 91.0
    inp.sma_support.loc[inp.sma_support.index[entry_pos : check_pos + 1], "AAPL"] = 80.0

    # 信号日 ATR_pct=0.05（k=2.5 → 锁定止损 12.5%，-9% 不触发）；入场日篡改为 0.01（若前视则会止损）
    atr_pct = pd.DataFrame(0.01, index=inp.close.index, columns=inp.close.columns)
    atr_pct.loc[atr_pct.index[sig_pos], "AAPL"] = 0.05

    exits: dict[str, str] = {}
    w = SA.simulate_custom(
        inp,
        atr_pct,
        sp,
        SA.SwingRule(atr_k=2.5),
        EventCalendar(earnings={}, fomc=()),
        cal,
        inp.close.index[check_pos].date(),
        exits=exits,
    )
    assert "AAPL" in w and "AAPL" not in exits

    # 若信号日 ATR_pct=0.02（锁定 6% 下限），-9% 触发硬止损；且在 cooldown=5 日内屏蔽同日重进
    atr_low = pd.DataFrame(0.05, index=inp.close.index, columns=inp.close.columns)
    atr_low.loc[atr_low.index[sig_pos], "AAPL"] = 0.02
    inp.long_sig.loc[inp.close.index[check_pos], "AAPL"] = True
    exits2: dict[str, str] = {}
    cats2: dict[str, str] = {}
    w2 = SA.simulate_custom(
        inp,
        atr_low,
        sp,
        SA.SwingRule(atr_k=2.5, cooldown_days=5),
        EventCalendar(earnings={}, fomc=()),
        cal,
        inp.close.index[check_pos].date(),
        exits=exits2,
        exit_cats=cats2,
    )
    assert cats2.get("AAPL") == "hard_stop"
    assert "AAPL" not in w2


def test_cooldown_blocks_reentry_for_exact_trading_days() -> None:
    """冷却期：i_exit 离场记 cooldown_until = i_exit + k，i <= i_exit + k 均被拦截。"""
    cal = get_calendar()
    days = cal.trading_days(date(2023, 1, 3), date(2024, 3, 28))
    syms = ["AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "TSLA", "MU", "QQQ"]
    bars = _make_bars(days, syms, seed=9)
    frames = {f: pd.DataFrame({s: bars[s][f] for s in syms}) for f in FRAME_FIELDS}
    sp = SwingParams.from_mapping({"use_inverse": False})
    inp = compute_inputs(frames, sp)
    # 强制末日 AAPL 有多头信号
    inp.long_sig.loc[inp.long_sig.index[-1], "AAPL"] = True
    v = SA._View(inp, sp, cal, date(2024, 3, 28))
    i = len(v.days) - 1
    events = EventCalendar(earnings={}, fomc=())

    # 冷却截止日 >= i：拦截
    c_blocked = SA._candidates_custom(v, sp, events, i, v.days[i], {}, {"AAPL": i})
    assert "AAPL" not in c_blocked

    # 冷却截止日 == i - 1：解禁
    c_open = SA._candidates_custom(v, sp, events, i, v.days[i], {}, {"AAPL": i - 1})
    assert "AAPL" in c_open


def test_swing_research_combo_matches_base_combo_and_isolates_v2_only() -> None:
    """预计算缓存与原生 Combo 逐位一致，且 CTRL_v2_only 不受 vol_scale=0.5 污染。"""
    cal = get_calendar()
    days = cal.trading_days(date(2022, 6, 1), date(2024, 6, 28))
    syms = ["AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "TSLA", "MU", "QQQ"]
    bars = _make_bars(days, syms, seed=31)
    # 令 QQQ 剧烈波动触发 20d vol > 30%
    idx = bars["QQQ"].index
    qqq_px = 100.0 * np.cumprod(1.0 + np.where(np.arange(len(idx)) % 2 == 0, 0.03, -0.029))
    bars["QQQ"]["open"] = qqq_px
    bars["QQQ"]["high"] = qqq_px * 1.01
    bars["QQQ"]["low"] = qqq_px * 0.99
    bars["QQQ"]["close"] = qqq_px
    bars["QQQ"]["adj_close"] = qqq_px

    universe = Constituents({date(2022, 5, 31): frozenset(syms)})
    events = EventCalendar(earnings={}, fomc=())
    plan = OrderPlanParams(
        cash_buffer=Decimal("0.02"),
        min_trade_usd=Decimal("100"),
        min_weight_diff=Decimal("0.02"),
    )
    zero_cost = CostModel(Decimal("0"), Decimal("0"))
    mv_cache = SA._precompute_mom_vol_cache(
        bars, universe, cal, date(2024, 5, 1), date(2024, 6, 28)
    )

    res_prod = Backtester(
        Combo(cal), bars, cal, zero_cost, Decimal("100000"), plan, {}, None, events, universe
    ).run(date(2024, 5, 1), date(2024, 6, 28))
    res_cust = Backtester(
        SA.SwingResearchCombo(cal, SA.SwingRule(), mom_vol_cache=mv_cache),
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
    pd.testing.assert_series_equal(res_prod.equity, res_cust.equity)
    assert res_prod.signals == res_cust.signals

    # CTRL_v2_only: momentum_weight=0, vol_scale=1.0
    res_v2 = Backtester(
        SA.SwingResearchCombo(cal, SA.SwingRule(), mom_vol_cache=mv_cache),
        bars,
        cal,
        zero_cost,
        Decimal("100000"),
        plan,
        {"momentum_weight": 0.0, "swing_weight": 1.0, "vol_scale": 1.0},
        None,
        events,
        universe,
    ).run(date(2024, 5, 1), date(2024, 6, 28))
    assert all(a.timing_factor == 1.0 for a in res_v2.attribution.values())
    assert all(a.sleeves["momentum"] == {} for a in res_v2.attribution.values())
