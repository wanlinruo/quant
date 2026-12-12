"""面板组合与个股指标的纯计算（#65 Task 4）。样本小、数值手算。"""

import math
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import numpy as np
import pandas as pd
import pytest

from quant.api import analytics as a
from quant.broker.sim import CostModel
from quant.core.settings import CostSettings
from quant.market.periods import period_returns


def _series(values: list[float], start: date = date(2026, 10, 1)) -> pd.Series:
    idx = pd.DatetimeIndex([pd.Timestamp(start) + pd.Timedelta(days=i) for i in range(len(values))])
    return pd.Series(values, index=idx, dtype=float)


def _finite_or_none(obj: object) -> bool:
    return all(v is None or math.isfinite(v) for v in vars(obj).values() if not isinstance(v, str))


def test_summary_basic() -> None:
    nav = _series([100, 110, 99])
    qqq = _series([10, 11, 12])
    spy = _series([20, 20, 21])
    s = a.summary(nav, qqq, spy)
    assert s.today_pnl == pytest.approx(-11)
    assert s.today_return == pytest.approx(-0.1)
    assert s.total_return == pytest.approx(-0.01)
    assert s.qqq_return == pytest.approx(0.2)
    assert s.spy_return == pytest.approx(0.05)
    assert s.max_drawdown == pytest.approx(-0.1)
    assert s.current_drawdown == pytest.approx(-0.1)
    assert s.ann_vol is None and s.sharpe is None  # 收益率不足 20 个


def test_metrics_with_short_history() -> None:
    nav = _series([100])
    s = a.summary(nav, _series([10]), _series([20]))
    assert s.today_pnl is None and s.total_return is None and s.max_drawdown is None
    assert _finite_or_none(s)
    r = a.risk(nav, _series([20]), _series([10]))
    assert r.beta_spy is None and r.corr_qqq is None and r.var95_1d is None
    empty = a.summary(pd.Series(dtype=float), pd.Series(dtype=float), pd.Series(dtype=float))
    assert empty.total_return is None


def test_var_and_beta() -> None:
    rng = np.random.default_rng(0)
    r = rng.normal(0, 0.01, 80)
    spy = _series(list(100 * np.cumprod(1 + r)))
    nav = _series(list(1000 * np.cumprod(1 + 2 * r)))
    qqq = _series(list(50 * np.cumprod(1 + r)))
    out = a.risk(nav, spy, qqq, window=60)
    assert out.beta_spy == pytest.approx(2.0, rel=1e-6)
    assert out.corr_qqq == pytest.approx(1.0, rel=1e-6)
    rets = nav.pct_change().dropna().iloc[-60:]
    assert out.var95_1d == pytest.approx(-float(rets.quantile(0.05)) * float(nav.iloc[-1]))
    s = a.summary(nav, qqq, spy)
    assert s.ann_vol is not None and s.sharpe is not None


def test_concentration() -> None:
    top5, top1 = a.concentration({"A": 0.3, "B": 0.2, "C": 0.1, "D": 0.1, "E": 0.05, "F": 0.05})
    assert (top5, top1) == pytest.approx((0.75, 0.3))
    assert a.concentration({}) == (0.0, 0.0)


def test_pnl_calendar_month() -> None:
    nav = _series([100, 102, 101, 105], start=date(2026, 9, 29))  # 9-29、9-30、10-01、10-02
    days = a.pnl_calendar(nav, 2026, 10)
    assert [d.date for d in days] == [date(2026, 10, 1), date(2026, 10, 2)]
    assert days[0].pnl == pytest.approx(-1) and days[0].ret == pytest.approx(-1 / 102)
    assert days[1].pnl == pytest.approx(4)
    first = a.pnl_calendar(nav, 2026, 9)
    assert first[0].pnl is None and first[1].pnl == pytest.approx(2)


def test_contributions_uses_previous_qty() -> None:
    idx = pd.DatetimeIndex(["2026-10-01", "2026-10-02", "2026-10-05"])
    qty = pd.DataFrame({"A": [10, 10, 0], "B": [0, 5, 5]}, index=idx)
    close = pd.DataFrame({"A": [100.0, 103.0, 101.0], "B": [50.0, 52.0, 55.0]}, index=idx)
    got = a.contributions(qty, close, date(2026, 10, 2), date(2026, 10, 5))
    # 10-02：A 前一日 10 股 × 3 = 30，B 前一日 0；10-05：A 10 股 × (−2) = −20，B 5 股 × 3 = 15
    assert got == {"A": pytest.approx(10.0), "B": pytest.approx(15.0)}
    only_last = a.contributions(qty, close, date(2026, 10, 5), date(2026, 10, 5))
    assert only_last == {"A": pytest.approx(-20.0), "B": pytest.approx(15.0)}


@dataclass
class F:
    symbol: str
    side: str
    qty: int
    price: Decimal
    filled_at: datetime


def _at(d: int) -> datetime:
    return datetime(2026, 10, d, 15, tzinfo=UTC)


def test_closed_trades_fifo_partial() -> None:
    fills = [
        F("A", "BUY", 10, Decimal(100), _at(1)),
        F("A", "BUY", 10, Decimal(110), _at(2)),
        F("A", "SELL", 15, Decimal(120), _at(9)),
    ]
    trades = a.closed_trades(fills)
    assert [(t.qty, t.open_price, t.close_price) for t in trades] == [
        (10, 100.0, 120.0),
        (5, 110.0, 120.0),
    ]
    assert [t.pnl for t in trades] == pytest.approx([200.0, 50.0])
    assert trades[0].days == 8 and trades[0].ret == pytest.approx(0.2)
    assert trades[0].close_date == date(2026, 10, 9)
    stats = a.trade_stats(trades)
    assert stats.count == 2 and stats.win_rate == 1.0 and stats.avg_pnl == pytest.approx(125.0)
    assert a.trade_stats([]).win_rate is None


def test_holding_periods_split_on_gap() -> None:
    d = [date(2026, 10, i) for i in (1, 2, 5, 6)]
    snaps = {d[0]: {"A"}, d[1]: {"A", "B"}, d[2]: {"B"}, d[3]: {"A", "B"}}
    assert a.holding_periods(snaps, "A") == [(d[0], d[1]), (d[3], d[3])]
    assert a.holding_days(snaps, "A") == 1
    assert a.holding_days(snaps, "B") == 3
    assert a.holding_days(snaps, "C") == 0


@pytest.mark.parametrize(
    ("sleeve", "close", "ma10", "rank", "want"),
    [
        ("swing", 104.0, 100.0, None, "ok"),
        ("swing", 101.0, 100.0, None, "near"),
        ("swing", 99.0, 100.0, None, "exit"),
        ("swing", None, 100.0, None, None),
        ("momentum", None, None, 8, "ok"),
        ("momentum", None, None, 9, "near"),
        ("momentum", None, None, 10, "near"),
        ("momentum", None, None, 11, "exit"),
        ("momentum", None, None, None, "exit"),
        ("cash", None, None, None, None),
    ],
)
def test_signal_state_thresholds(
    sleeve: str, close: float | None, ma10: float | None, rank: int | None, want: str | None
) -> None:
    assert a.signal_state(sleeve, close, ma10, rank, top_n=10) == want


@pytest.mark.parametrize(("qty", "price"), [(1, 50.0), (300, 130.5), (5000, 2.0)])
def test_estimate_commission_matches_cost_model(qty: int, price: float) -> None:
    costs = CostSettings(
        commission_per_share=Decimal("0.0039"), min_commission=Decimal("0.99"),
        platform_per_share=Decimal("0.004"), platform_min=Decimal("1"),
        max_fee_pct=Decimal("0.005"),
    )  # fmt: skip
    want = CostModel.from_settings(costs).commission(qty, Decimal(str(price)) * qty)
    assert a.estimate_commission(qty, price, costs) == pytest.approx(float(want), abs=0.006)
    assert a.estimate_commission(qty, price, CostSettings()) is None  # 佣金未配置


def test_period_returns() -> None:
    days = pd.bdate_range("2025-01-02", "2026-10-30")
    close = pd.Series(np.linspace(100, 200, len(days)), index=days)
    got = period_returns(close, date(2026, 10, 30))
    assert set(got) == {"1D", "1W", "1M", "3M", "6M", "YTD", "1Y"}
    assert got["1D"] == pytest.approx(close.iloc[-1] / close.iloc[-2] - 1)
    ytd_base = close[close.index <= pd.Timestamp("2025-12-31")].iloc[-1]
    assert got["YTD"] == pytest.approx(close.iloc[-1] / ytd_base - 1)
    short = period_returns(close.iloc[-3:], date(2026, 10, 30))
    assert short["1Y"] is None and short["1D"] is not None


def test_atr_and_rsi() -> None:
    close = pd.Series(np.linspace(100, 120, 40))
    high, low = close + 1, close - 1
    prev = close.shift()
    tr = pd.concat([high - low, (high - prev).abs(), (low - prev).abs()], axis=1).max(axis=1)
    assert a.atr_pct(high, low, close, 14) == pytest.approx(
        float(tr.iloc[-14:].mean() / close.iloc[-1])
    )
    assert a.atr_pct(high.iloc[:5], low.iloc[:5], close.iloc[:5], 14) is None
    assert a.last(a.rsi(close, 14)) == pytest.approx(100.0)
    assert a.last(pd.Series([np.nan])) is None


# ---- 调仓预览与执行器规则一致（#65 最终审查 Important 1）----

PREVIEW_ARGS: dict[str, Any] = {
    "net_liquidation": 100000.0,
    "cash_buffer": 0.02,
    "min_weight_diff": 0.04,
    "min_trade_usd": 100.0,
}


def test_preview_lists_small_new_position() -> None:
    """择时减半后动量仓新进 2%：执行器会买（新开仓不受权重阈值限制），预览也要列出。"""
    rows = a.preview_orders({}, {"NEW": 0.02}, {"NEW": 50.0}, **PREVIEW_ARGS)
    assert [(r.symbol, r.side) for r in rows] == [("NEW", "BUY")]
    assert rows[0].qty == int(100000 * 0.98 * 0.02 / 50)


def test_preview_lists_small_residual_close() -> None:
    """不在目标里的 3% 残仓：执行器总是清仓，预览也要列出。"""
    rows = a.preview_orders({"OLD": 60}, {}, {"OLD": 50.0}, **PREVIEW_ARGS)
    assert [(r.symbol, r.side, r.qty) for r in rows] == [("OLD", "SELL", 60)]


def test_preview_skips_drift_using_effective_weight() -> None:
    """满仓持有、目标 50%：有效目标 49%，实际 50% 只差 1%，不调。"""
    rows = a.preview_orders({"KEEP": 1000}, {"KEEP": 0.5}, {"KEEP": 50.0}, **PREVIEW_ARGS)
    assert rows == []


def test_preview_skips_tiny_trade() -> None:
    rows = a.preview_orders({}, {"TINY": 0.0005}, {"TINY": 50.0}, **PREVIEW_ARGS)
    assert rows == []


def test_closed_trades_fractional_fifo_exact() -> None:
    from types import SimpleNamespace as NS

    fills = [
        NS(
            symbol="NVDA",
            side="BUY",
            qty=Decimal("0.3"),
            price=Decimal("100"),
            filled_at=datetime(2026, 1, 2, 10, tzinfo=UTC),
        ),
        NS(
            symbol="NVDA",
            side="SELL",
            qty=Decimal("0.1"),
            price=Decimal("110"),
            filled_at=datetime(2026, 1, 3, 10, tzinfo=UTC),
        ),
        NS(
            symbol="NVDA",
            side="SELL",
            qty=Decimal("0.2"),
            price=Decimal("120"),
            filled_at=datetime(2026, 1, 4, 10, tzinfo=UTC),
        ),
    ]
    trades = a.closed_trades(fills)
    assert len(trades) == 2
    assert trades[0].qty == pytest.approx(0.1)
    assert trades[1].qty == pytest.approx(0.2)
    assert trades[0].pnl == pytest.approx(1.0)
    assert trades[1].pnl == pytest.approx(4.0)


def test_preview_orders_fractional_scale() -> None:
    rows = a.preview_orders(
        {"NVDA": Decimal("1.23456")},
        {"NVDA": 0.0, "AAPL": 0.5},
        {"NVDA": 150.0, "AAPL": 200.0},
        net_liquidation=1000.0,
        cash_buffer=0.02,
        min_weight_diff=0.02,
        min_trade_usd=50.0,
        qty_scale=4,
    )
    by_sym = {r.symbol: r for r in rows}
    assert by_sym["NVDA"].side == "SELL" and by_sym["NVDA"].qty == pytest.approx(1.23456)
    # floor_4(1000 * 0.98 * 0.5 / 200) = 2.45
    assert by_sym["AAPL"].side == "BUY" and by_sym["AAPL"].qty == pytest.approx(2.45)
