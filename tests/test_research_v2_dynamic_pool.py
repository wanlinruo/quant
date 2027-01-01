"""Issue #174 V2 仓动态龙头池研究脚本的单元测试。"""

from __future__ import annotations

import importlib.util
import sys
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from quant.core.calendar import get_calendar
from quant.strategies.events import EventCalendar
from quant.strategies.swing_pullback import FRAME_FIELDS, SwingParams, compute_inputs, simulate

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "research" / "v2_dynamic_pool.py"


def _load_module() -> Any:
    spec = importlib.util.spec_from_file_location("v2_dynamic_pool_research", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


VDP = _load_module()


def _make_bars(days: list[date], syms: list[str], seed: int = 19) -> dict[str, pd.DataFrame]:
    rng = np.random.default_rng(seed)
    idx = pd.DatetimeIndex([pd.Timestamp(d) for d in days])
    out: dict[str, pd.DataFrame] = {}
    for k, s in enumerate(syms):
        rets = rng.normal(0.0012 + k * 0.0001, 0.018, len(idx))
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
                "volume": np.full(len(idx), 1_000_000.0 * (k + 1)),
            },
            index=idx,
        )
    return out


def test_static_mode_matches_production_swing_pullback_exactly() -> None:
    """monthly_pools=None 时，simulate_dynamic_pool 必须与生产 SwingPullback.simulate 逐位一致。"""
    cal = get_calendar()
    days = cal.trading_days(date(2022, 6, 1), date(2024, 6, 28))
    syms = ["AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "TSLA", "MU", "QQQ"]
    bars = _make_bars(days, syms, seed=29)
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
    events = EventCalendar(earnings={"AAPL": (date(2024, 5, 3),)}, fomc=())

    for as_of in (date(2024, 3, 15), date(2024, 5, 1), date(2024, 6, 28)):
        ex_prod: dict[str, str] = {}
        ex_dyn: dict[str, str] = {}
        w_prod = simulate(inp, sp, events, cal, as_of, ex_prod)
        w_dyn = VDP.simulate_dynamic_pool(inp, sp, None, events, cal, as_of, ex_dyn)
        assert w_dyn == w_prod
        assert ex_dyn == ex_prod


def test_precomputed_inputs_has_zero_lookahead() -> None:
    """整段预计算 Inputs 与截断至 as_of 重算的 Inputs 在动态池重放下逐位等价（零前视）。"""
    cal = get_calendar()
    days = cal.trading_days(date(2022, 6, 1), date(2024, 6, 28))
    syms = ["AAA", "BBB", "CCC", "DDD", "QQQ"]
    bars = _make_bars(days, syms, seed=41)
    sp = SwingParams.from_mapping(
        {
            "stocks": ("AAA", "BBB", "CCC", "DDD"),
            "trend_ma": 120,
            "slope_days": 10,
            "support_ma": 20,
            "confirm": "close_strength",
            "exit_ma": 10,
            "use_inverse": False,
        }
    )
    full_inp = VDP.build_precomputed_inputs(bars, ["AAA", "BBB", "CCC", "DDD"], sp)
    # 构造逐月轮换池
    month_ends = sorted({VDP.rebalance_day(cal, d) for d in days})
    pools = {
        me: (("AAA", "BBB") if idx % 2 == 0 else ("CCC", "DDD"))
        for idx, me in enumerate(month_ends)
    }
    events = EventCalendar()
    as_of = date(2024, 4, 15)

    # 篡改 as_of 之后的数据，验证截断重算与整段预计算完全一致
    sliced_bars = {s: df.loc[: pd.Timestamp(as_of)].copy() for s, df in bars.items()}
    sliced_inp = VDP.build_precomputed_inputs(sliced_bars, ["AAA", "BBB", "CCC", "DDD"], sp)

    ex_full: dict[str, str] = {}
    ex_sliced: dict[str, str] = {}
    w_full = VDP.simulate_dynamic_pool(full_inp, sp, pools, events, cal, as_of, ex_full)
    w_sliced = VDP.simulate_dynamic_pool(sliced_inp, sp, pools, events, cal, as_of, ex_sliced)
    assert w_full == w_sliced
    assert ex_full == ex_sliced


def test_select_pool_at_month_end_dv_top_and_dv_trend_top() -> None:
    """验证 dv_top 与 dv_trend_top 的过滤、排序与确定性平局处理。"""
    idx = pd.bdate_range("2023-01-02", periods=260)
    # A: 高成交额但跌破 MA120；B: 中高成交额且大涨；C: 次高成交额且缓涨；D: 价格过低被剔除
    close = pd.DataFrame(
        {
            "A": np.linspace(200.0, 100.0, len(idx)),
            "B": np.linspace(50.0, 150.0, len(idx)),
            "C": np.linspace(80.0, 120.0, len(idx)),
            "D": np.full(len(idx), 3.0),
        },
        index=idx,
    )
    volume = pd.DataFrame(
        {
            "A": np.full(len(idx), 5_000_000.0),
            "B": np.full(len(idx), 2_000_000.0),
            "C": np.full(len(idx), 2_500_000.0),
            "D": np.full(len(idx), 9_000_000.0),
        },
        index=idx,
    )
    members = ["A", "B", "C", "D"]

    r_dv = VDP.DynamicPoolRule(mode="dv_top", top_n=2)
    assert VDP.select_pool_at_month_end(close, volume, members, r_dv) == ("A", "C")

    r_dvt = VDP.DynamicPoolRule(mode="dv_trend_top", top_n=2, pre_top=3)
    # A 跌破 MA120 被淘汰；B 126d 涨幅高于 C
    assert VDP.select_pool_at_month_end(close, volume, members, r_dvt) == ("B", "C")


def test_cross_month_pool_drop_does_not_force_exit_existing_holding() -> None:
    """跨月跌出动态池的已持仓标的不得被强平，仍按原 V2 规则自然持有/离场；新开仓则被阻断。"""
    cal = get_calendar()
    days = cal.trading_days(date(2024, 1, 2), date(2024, 4, 5))
    idx = pd.DatetimeIndex([pd.Timestamp(d) for d in days])
    n = len(idx)

    # 构造手工 Inputs：AAA 在 2 月末前一天触发 long_sig，3 月跌出池子但价格稳步上涨不触发止损/破线
    cols = ["AAA", "BBB", "QQQ"]
    price = pd.DataFrame(100.0, index=idx, columns=cols)
    # 缓慢上涨，确保不触发 stop_pct / support_break / exit_ma
    for col in cols:
        price[col] = np.linspace(100.0, 115.0, n)
    sma_sup = price * 0.95
    sma_exit = price * 0.96
    score = pd.DataFrame(0.1, index=idx, columns=cols)
    vol = pd.DataFrame(0.01, index=idx, columns=cols)
    long_sig = pd.DataFrame(False, index=idx, columns=cols)
    short_sig = pd.Series(False, index=idx)

    # 2024-02-27 信号日触发 AAA 买入（次日 02-28 开盘成交）；3 月 03-05 触发 AAA 与 BBB 信号
    sig_feb = pd.Timestamp(date(2024, 2, 27))
    sig_mar = pd.Timestamp(date(2024, 3, 5))
    long_sig.loc[sig_feb, "AAA"] = True
    long_sig.loc[sig_mar, "BBB"] = True

    inp = VDP.Inputs(
        open=price,
        close=price,
        sma_support=sma_sup,
        sma_exit=sma_exit,
        score=score,
        vol=vol,
        long_sig=long_sig,
        short_sig=short_sig,
    )
    sp = SwingParams.from_mapping(
        {
            "stocks": ("AAA", "BBB"),
            "max_hold": 30,
            "use_inverse": False,
        }
    )
    # 1 月末池包含 AAA（2 月有效），2 月末池仅包含 BBB（3 月有效，AAA 跌出）
    me_jan = VDP.rebalance_day(cal, date(2024, 2, 27))
    me_feb = VDP.rebalance_day(cal, date(2024, 3, 5))
    pools = {me_jan: ("AAA",), me_feb: ("BBB",)}

    # 3 月 6 日：AAA 已在 2 月末开仓，即使 3 月跌出池子仍继续持有；BBB 作为 3 月池内新信号进场
    w = VDP.simulate_dynamic_pool(inp, sp, pools, EventCalendar(), cal, date(2024, 3, 6))
    assert "AAA" in w
    assert "BBB" in w

    # 同样场景下，若 AAA 财报在 03-08（2 个交易日内），即使已跌出动态池也必须按财报离场规则平仓
    ex_earn: dict[str, str] = {}
    events = EventCalendar(earnings={"AAA": (date(2024, 3, 8),)}, fomc=())
    w_earn = VDP.simulate_dynamic_pool(inp, sp, pools, events, cal, date(2024, 3, 6), ex_earn)
    assert "AAA" not in w_earn
    assert ex_earn.get("AAA") == "财报前离场"
