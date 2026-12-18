"""Issue #112：模拟盘执行成本与回测滑点/费用假设偏差分析脚本测试。"""

from __future__ import annotations

import importlib.util
import sys
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import ModuleType

import pandas as pd
import pytest

from quant.broker.sim import CostModel
from quant.core.calendar import get_calendar
from quant.data.store import ParquetStore

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "research" / "paper_vs_backtest.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("paper_vs_backtest_research", _PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["paper_vs_backtest_research"] = module
    spec.loader.exec_module(module)
    return module


M = _load()
CAL = get_calendar()
COSTS = CostModel(
    commission_per_share=Decimal("0.0039"),
    min_commission=Decimal("0"),
    slippage=Decimal("0.0005"),
    platform_per_share=Decimal("0.004"),
    platform_min=Decimal("1"),
    max_fee_pct=Decimal("0.005"),
)


def _ts(d: date, hour_utc: int = 14, minute: int = 55) -> datetime:
    return datetime(d.year, d.month, d.day, hour_utc, minute, tzinfo=UTC)


def _ok_lookup(prices: dict[tuple[str, date], tuple[Decimal, str, str]]) -> object:
    def lookup(sym: str, day: date) -> object:
        hit = prices.get((sym, day))
        if hit is None:
            return M.OpenBarLookup(None, "missing", "missing", "missing_open")
        return M.OpenBarLookup(hit[0], hit[1], hit[2], "ok")

    return lookup


def test_additive_three_part_decomposition_exact() -> None:
    """100 -> 110 -> 121 反例：统一以开盘价为分母时，三段偏差严格可加等于 2100 bps。"""
    d = date(2026, 12, 8)
    orders = [
        M.OrderRecord(
            id=1,
            client_order_id="2026-12-08-combo-QQQ-BUY-1",
            broker_order_id="B1",
            mode="paper",
            symbol="QQQ",
            side="BUY",
            qty=Decimal("10"),
            reference_price=Decimal("110"),
            status="FILLED",
            filled_qty=Decimal("10"),
            created_at=_ts(d),
        )
    ]
    fills = [
        M.FillRecord(
            id=10,
            broker_order_id="B1",
            mode="paper",
            symbol="QQQ",
            side="BUY",
            qty=Decimal("10"),
            price=Decimal("121"),
            commission=Decimal("1.04"),
            filled_at=_ts(d),
        )
    ]
    rep = M.analyze_drift(
        mode="paper",
        orders=orders,
        fills=fills,
        signals=[],
        open_lookup=_ok_lookup({("QQQ", d): (Decimal("100"), "primary", "tiger")}),
        costs=COSTS,
        calendar=CAL,
    )
    assert len(rep.groups) == 1
    g = rep.groups[0]
    assert g.d_total_bps == Decimal("2100")
    assert g.d_initial_bps == Decimal("1000")
    assert g.d_repricing_bps == Decimal("0")
    assert g.d_execution_bps == Decimal("1100")
    assert g.d_initial_bps + g.d_repricing_bps + g.d_execution_bps == g.d_total_bps
    assert g.d_model_bps == Decimal("5")
    assert g.d_excess_bps == Decimal("2095")


def test_sell_adverse_direction_and_multi_attempt_repricing() -> None:
    """卖出低于开盘价时偏差为正；两单拆分成交时正确区分 R0、Rw 与订单级费用。"""
    d = date(2026, 12, 9)
    orders = [
        M.OrderRecord(
            id=1,
            client_order_id="2026-12-09-combo-NVDA-SELL-1",
            broker_order_id="S1",
            mode="paper",
            symbol="NVDA",
            side="SELL",
            qty=Decimal("100"),
            reference_price=Decimal("99"),
            status="PARTIALLY_FILLED",
            filled_qty=Decimal("100"),
            created_at=_ts(d),
        ),
        M.OrderRecord(
            id=2,
            client_order_id="2026-12-09-combo-NVDA-SELL-2",
            broker_order_id="S2",
            mode="paper",
            symbol="NVDA",
            side="SELL",
            qty=Decimal("100"),
            reference_price=Decimal("97"),
            status="FILLED",
            filled_qty=Decimal("100"),
            created_at=_ts(d, 15, 5),
        ),
    ]
    fills = [
        M.FillRecord(
            id=1,
            broker_order_id="S1",
            mode="paper",
            symbol="NVDA",
            side="SELL",
            qty=Decimal("100"),
            price=Decimal("98"),
            commission=Decimal("1.50"),
            filled_at=_ts(d),
        ),
        M.FillRecord(
            id=2,
            broker_order_id="S2",
            mode="paper",
            symbol="NVDA",
            side="SELL",
            qty=Decimal("100"),
            price=Decimal("96"),
            commission=Decimal("1.50"),
            filled_at=_ts(d, 15, 6),
        ),
    ]
    rep = M.analyze_drift(
        mode="paper",
        orders=orders,
        fills=fills,
        signals=[],
        open_lookup=_ok_lookup({("NVDA", d): (Decimal("100"), "primary", "tiger")}),
        costs=COSTS,
        calendar=CAL,
    )
    g = rep.groups[0]
    assert g.submission_bucket == "multi_attempt"
    assert g.first_ref_price == Decimal("99")
    assert g.weighted_ref_price == Decimal("98")
    assert g.avg_fill_price == Decimal("97")
    # 卖出：open=100, R0=99(+100bps), Rw=98(+100bps repricing), F=97(+100bps exec), total=+300bps
    assert g.d_initial_bps == Decimal("100")
    assert g.d_repricing_bps == Decimal("100")
    assert g.d_execution_bps == Decimal("100")
    assert g.d_total_bps == Decimal("300")
    # 两张订单各 100 股：单张 1.39（合计 2.78）；单次 200 股 1.78
    assert g.orders_model_commission == Decimal("2.78")
    assert g.single_model_commission == Decimal("1.78")
    assert g.recorded_commission == Decimal("3.00")


def test_first_attempt_missing_ref_not_replaced_by_retry() -> None:
    """首单缺少 reference_price 时不拿第二单的 reference_price 冒充。"""
    d = date(2026, 12, 10)
    orders = [
        M.OrderRecord(
            id=1,
            client_order_id="2026-12-10-combo-AAPL-BUY-1",
            broker_order_id="A1",
            mode="paper",
            symbol="AAPL",
            side="BUY",
            qty=Decimal("50"),
            reference_price=None,
            status="CANCELLED",
            filled_qty=Decimal("0"),
            created_at=_ts(d),
        ),
        M.OrderRecord(
            id=2,
            client_order_id="2026-12-10-combo-AAPL-BUY-2",
            broker_order_id="A2",
            mode="paper",
            symbol="AAPL",
            side="BUY",
            qty=Decimal("50"),
            reference_price=Decimal("201"),
            status="FILLED",
            filled_qty=Decimal("50"),
            created_at=_ts(d, 15, 5),
        ),
    ]
    fills = [
        M.FillRecord(
            id=1,
            broker_order_id="A2",
            mode="paper",
            symbol="AAPL",
            side="BUY",
            qty=Decimal("50"),
            price=Decimal("202"),
            commission=Decimal("0"),
            filled_at=_ts(d, 15, 6),
        )
    ]
    rep = M.analyze_drift(
        mode="paper",
        orders=orders,
        fills=fills,
        signals=[],
        open_lookup=_ok_lookup({("AAPL", d): (Decimal("200"), "primary", "tiger")}),
        costs=COSTS,
        calendar=CAL,
    )
    g = rep.groups[0]
    assert g.first_ref_price is None
    assert g.d_total_bps == Decimal("100")
    assert g.d_initial_bps is None
    assert g.has_zero_or_missing_commission is True
    assert rep.audit.zero_commission_orders == 1
    assert rep.overall.nonzero_comm_groups == 0


def test_integrity_isolation_and_conservation_identities() -> None:
    """验证跨 mode 隔离、歧义 broker_order_id、孤立成交、标的错配、非法 CID 与四项守恒。"""
    d = date(2026, 12, 11)
    orders = [
        # 正常订单
        M.OrderRecord(
            id=1,
            client_order_id="2026-12-11-combo-QQQ-BUY-1",
            broker_order_id="OK1",
            mode="paper",
            symbol="QQQ",
            side="BUY",
            qty=Decimal("10"),
            reference_price=Decimal("500"),
            status="FILLED",
            filled_qty=Decimal("10"),
            created_at=_ts(d),
        ),
        # 同 mode 共享 broker_order_id -> 歧义隔离
        M.OrderRecord(
            id=2,
            client_order_id="2026-12-11-combo-SPY-BUY-1",
            broker_order_id="DUP",
            mode="paper",
            symbol="SPY",
            side="BUY",
            qty=Decimal("10"),
            reference_price=Decimal("600"),
            status="FILLED",
            filled_qty=Decimal("10"),
            created_at=_ts(d),
        ),
        M.OrderRecord(
            id=3,
            client_order_id="2026-12-11-combo-SPY-BUY-2",
            broker_order_id="DUP",
            mode="paper",
            symbol="SPY",
            side="BUY",
            qty=Decimal("10"),
            reference_price=Decimal("600"),
            status="FILLED",
            filled_qty=Decimal("10"),
            created_at=_ts(d),
        ),
        # 非法 CID
        M.OrderRecord(
            id=4,
            client_order_id="broker-manual-999",
            broker_order_id="MAN1",
            mode="paper",
            symbol="MSFT",
            side="BUY",
            qty=Decimal("5"),
            reference_price=None,
            status="FILLED",
            filled_qty=Decimal("5"),
            created_at=_ts(d),
        ),
        # 跨 mode（live）必须隔离
        M.OrderRecord(
            id=5,
            client_order_id="2026-12-11-combo-QQQ-BUY-1",
            broker_order_id="OK1",
            mode="live",
            symbol="QQQ",
            side="BUY",
            qty=Decimal("1"),
            reference_price=Decimal("500"),
            status="FILLED",
            filled_qty=Decimal("1"),
            created_at=_ts(d),
        ),
        # 未成交订单
        M.OrderRecord(
            id=6,
            client_order_id="2026-12-11-combo-MU-BUY-1",
            broker_order_id="UNF1",
            mode="paper",
            symbol="MU",
            side="BUY",
            qty=Decimal("20"),
            reference_price=Decimal("100"),
            status="EXPIRED",
            filled_qty=Decimal("0"),
            created_at=_ts(d),
        ),
    ]
    fills = [
        M.FillRecord(
            id=1,
            broker_order_id="OK1",
            mode="paper",
            symbol="QQQ",
            side="BUY",
            qty=Decimal("10"),
            price=Decimal("500.5"),
            commission=Decimal("1.04"),
            filled_at=_ts(d),
        ),
        # 归属歧义订单的成交
        M.FillRecord(
            id=2,
            broker_order_id="DUP",
            mode="paper",
            symbol="SPY",
            side="BUY",
            qty=Decimal("10"),
            price=Decimal("600"),
            commission=Decimal("1.04"),
            filled_at=_ts(d),
        ),
        # 孤立成交
        M.FillRecord(
            id=3,
            broker_order_id="ORPHAN",
            mode="paper",
            symbol="TSLA",
            side="BUY",
            qty=Decimal("1"),
            price=Decimal("300"),
            commission=Decimal("1.00"),
            filled_at=_ts(d),
        ),
        # symbol 不符成交
        M.FillRecord(
            id=4,
            broker_order_id="OK1",
            mode="paper",
            symbol="WRONG",
            side="BUY",
            qty=Decimal("10"),
            price=Decimal("500"),
            commission=Decimal("1.00"),
            filled_at=_ts(d),
        ),
        # live 模式成交
        M.FillRecord(
            id=5,
            broker_order_id="OK1",
            mode="live",
            symbol="QQQ",
            side="BUY",
            qty=Decimal("1"),
            price=Decimal("500"),
            commission=Decimal("1.00"),
            filled_at=_ts(d),
        ),
    ]
    rep = M.analyze_drift(
        mode="paper",
        orders=orders,
        fills=fills,
        signals=[],
        open_lookup=_ok_lookup({("QQQ", d): (Decimal("500"), "primary", "tiger")}),
        costs=COSTS,
        calendar=CAL,
    )
    a = rep.audit
    # 订单守恒 & 成交守恒
    assert a.input_orders == a.accepted_orders + a.unfilled_orders + a.excluded_orders
    assert a.input_fills == a.accepted_fills + a.excluded_fills
    assert a.accepted_orders == 1
    assert a.unfilled_orders == 1
    assert a.ambiguous_order_ids == 1
    assert a.orphan_fills == 1
    assert a.symbol_side_mismatch_fills == 1
    assert a.invalid_cid_orders == 1
    # 费用守恒 & 成交量守恒
    assert sum((g.filled_qty for g in rep.groups), Decimal("0")) == Decimal("10")
    assert sum((g.recorded_commission for g in rep.groups), Decimal("0")) == Decimal("1.04")
    # 报告不泄露 broker_order_id
    md = M.render_markdown(rep)
    assert "OK1" not in md
    assert "DUP" not in md


def test_signal_day_classification_uses_trading_calendar() -> None:
    """验证交易日历回溯：月末信号下月首日执行、择时变化、V2 变化、无变化、缺信号。"""
    # 2026-11-30 为周一（月末交易日），下一个交易日 2026-12-01 执行月末信号
    s_nov27 = M.SignalRecord(
        strategy="combo",
        signal_date=date(2026, 11, 27),
        data_as_of=date(2026, 11, 27),
        target_weights={"QQQ": 0.5},
        detail={
            "rebalance_day": "2026-10-30",
            "timing_factor": 1.0,
            "sleeves": {"momentum": {"NVDA": 1.0}, "swing": {"QQQ": 1.0}},
        },
    )
    s_nov30 = M.SignalRecord(
        strategy="combo",
        signal_date=date(2026, 11, 30),
        data_as_of=date(2026, 11, 30),
        target_weights={"QQQ": 0.5},
        detail={
            "rebalance_day": "2026-11-30",
            "timing_factor": 1.0,
            "sleeves": {"momentum": {"NVDA": 1.0}, "swing": {"QQQ": 1.0}},
        },
    )
    s_dec01 = M.SignalRecord(
        strategy="combo",
        signal_date=date(2026, 12, 1),
        data_as_of=date(2026, 12, 1),
        target_weights={"QQQ": 0.25},
        detail={
            "rebalance_day": "2026-11-30",
            "timing_factor": 0.5,
            "sleeves": {"momentum": {"NVDA": 1.0}, "swing": {"QQQ": 1.0}},
        },
    )
    s_dec02 = M.SignalRecord(
        strategy="combo",
        signal_date=date(2026, 12, 2),
        data_as_of=date(2026, 12, 2),
        target_weights={"AAPL": 0.25},
        detail={
            "rebalance_day": "2026-11-30",
            "timing_factor": 0.5,
            "sleeves": {"momentum": {"NVDA": 1.0}, "swing": {"AAPL": 1.0}},
        },
    )
    s_dec03 = M.SignalRecord(
        strategy="combo",
        signal_date=date(2026, 12, 3),
        data_as_of=date(2026, 12, 3),
        target_weights={"AAPL": 0.25},
        detail={
            "rebalance_day": "2026-11-30",
            "timing_factor": 0.5,
            "sleeves": {"momentum": {"NVDA": 1.0}, "swing": {"AAPL": 1.0}},
        },
    )
    sig_map = {("combo", s.signal_date): s for s in (s_nov27, s_nov30, s_dec01, s_dec02, s_dec03)}

    assert M.classify_execution_day(date(2026, 12, 1), "combo", sig_map, CAL) == "monthly_rebalance"
    assert M.classify_execution_day(date(2026, 12, 2), "combo", sig_map, CAL) == "timing_shift"
    assert M.classify_execution_day(date(2026, 12, 3), "combo", sig_map, CAL) == "swing_adjust"
    assert M.classify_execution_day(date(2026, 12, 4), "combo", sig_map, CAL) == "no_signal_change"
    assert M.classify_execution_day(date(2026, 12, 7), "combo", sig_map, CAL) == "unknown"


def test_dual_store_fallback_conflict_and_split_guard(tmp_path: Path) -> None:
    """验证主 store 缺失回退 universe、双 store 冲突检测、以及 1 拆 4 疑似拆股隔离。"""
    primary = ParquetStore(tmp_path / "primary")
    univ = ParquetStore(tmp_path / "univ")
    d = date(2026, 12, 14)

    def _bar(px: float) -> pd.DataFrame:
        return pd.DataFrame(
            {
                "open": [px],
                "high": [px],
                "low": [px],
                "close": [px],
                "adj_close": [px],
                "volume": [100],
            },
            index=pd.DatetimeIndex([pd.Timestamp(d)], name="date"),
        )

    # 1. 主目录缺，候选池有 -> 回退 universe
    univ.write_bars("AVGO", _bar(200.0), source="sina")
    # 2. 双目录冲突 -> store_open_conflict
    primary.write_bars("CONFLICT", _bar(100.0), source="tiger")
    univ.write_bars("CONFLICT", _bar(105.0), source="sina")
    # 3. 疑似 1 拆 4 拆股（open=100, fill=400.20）
    primary.write_bars("SPLT", _bar(100.0), source="tiger")

    provider = M.DualStoreOpenProvider(primary, univ)
    hit_u = provider.lookup("AVGO", d)
    assert hit_u.quality == "ok" and hit_u.store_kind == "universe" and hit_u.source == "sina"
    hit_c = provider.lookup("CONFLICT", d)
    assert hit_c.quality == "store_open_conflict" and hit_c.open_price is None

    orders = [
        M.OrderRecord(
            id=1,
            client_order_id="2026-12-14-combo-SPLT-BUY-1",
            broker_order_id="SP1",
            mode="paper",
            symbol="SPLT",
            side="BUY",
            qty=Decimal("10"),
            reference_price=Decimal("400.10"),
            status="FILLED",
            filled_qty=Decimal("10"),
            created_at=_ts(d),
        )
    ]
    fills = [
        M.FillRecord(
            id=1,
            broker_order_id="SP1",
            mode="paper",
            symbol="SPLT",
            side="BUY",
            qty=Decimal("10"),
            price=Decimal("400.20"),
            commission=Decimal("1.04"),
            filled_at=_ts(d),
        )
    ]
    rep = M.analyze_drift(
        mode="paper",
        orders=orders,
        fills=fills,
        signals=[],
        open_lookup=provider.lookup,
        costs=COSTS,
        calendar=CAL,
    )
    assert rep.audit.split_suspect_groups == 1
    assert rep.groups[0].price_quality == "split_or_adjustment_suspect"
    assert rep.groups[0].d_total_bps is None
    assert rep.overall.price_valid_count == 0
    # 费用统计仍保留
    assert rep.overall.recorded_commission == Decimal("1.04")


def test_equal_weight_vs_notional_weight_opposite_signs() -> None:
    """等权与成交额加权方向相反时，两者分别正确报告。"""
    d = date(2026, 12, 15)
    orders = [
        # 小单：不利 +100 bps，成交额 101
        M.OrderRecord(
            id=1,
            client_order_id="2026-12-15-combo-AAA-BUY-1",
            broker_order_id="O1",
            mode="paper",
            symbol="AAA",
            side="BUY",
            qty=Decimal("1"),
            reference_price=Decimal("101"),
            status="FILLED",
            filled_qty=Decimal("1"),
            created_at=_ts(d),
        ),
        # 大单：有利 -50 bps，成交额 99,500
        M.OrderRecord(
            id=2,
            client_order_id="2026-12-15-combo-BBB-BUY-1",
            broker_order_id="O2",
            mode="paper",
            symbol="BBB",
            side="BUY",
            qty=Decimal("1000"),
            reference_price=Decimal("99.5"),
            status="FILLED",
            filled_qty=Decimal("1000"),
            created_at=_ts(d),
        ),
    ]
    fills = [
        M.FillRecord(
            id=1,
            broker_order_id="O1",
            mode="paper",
            symbol="AAA",
            side="BUY",
            qty=Decimal("1"),
            price=Decimal("101"),
            commission=Decimal("1.00"),
            filled_at=_ts(d),
        ),
        M.FillRecord(
            id=2,
            broker_order_id="O2",
            mode="paper",
            symbol="BBB",
            side="BUY",
            qty=Decimal("1000"),
            price=Decimal("99.5"),
            commission=Decimal("7.90"),
            filled_at=_ts(d),
        ),
    ]
    rep = M.analyze_drift(
        mode="paper",
        orders=orders,
        fills=fills,
        signals=[],
        open_lookup=_ok_lookup(
            {
                ("AAA", d): (Decimal("100"), "primary", "tiger"),
                ("BBB", d): (Decimal("100"), "primary", "tiger"),
            }
        ),
        costs=COSTS,
        calendar=CAL,
    )
    assert rep.overall.eq_total_bps == Decimal("25")
    assert rep.overall.vw_total_bps is not None and rep.overall.vw_total_bps < Decimal("-49")


def test_cli_blocks_mismatched_trading_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """运行环境 TRADING_MODE 与 --mode 不一致时必须立即阻断退出。"""
    monkeypatch.setenv("TRADING_MODE", "sim")
    code = M.main(["--mode", "paper"])
    assert code == 2


def test_empty_sample_renders_clean_markdown() -> None:
    rep = M.analyze_drift(
        mode="paper",
        orders=[],
        fills=[],
        signals=[],
        open_lookup=_ok_lookup({}),
        costs=COSTS,
        calendar=CAL,
    )
    md = M.render_markdown(rep)
    assert "无有效模拟盘成交样本" in md
    assert "订单守恒：输入 `0`" in md


def test_window_filtering_does_not_create_false_orphans_or_hide_ambiguity() -> None:
    """P1-1 / P1-2：先做全局归属与歧义检测，再做窗口过滤。"""
    d1 = date(2026, 12, 7)
    d2 = date(2026, 12, 8)
    orders = [
        # 窗口外正常订单
        M.OrderRecord(
            id=1,
            client_order_id="2026-12-07-combo-QQQ-BUY-1",
            broker_order_id="OUT1",
            mode="paper",
            symbol="QQQ",
            side="BUY",
            qty=Decimal("10"),
            reference_price=Decimal("500"),
            status="FILLED",
            filled_qty=Decimal("10"),
            created_at=_ts(d1),
        ),
        # 跨窗口共享 broker_order_id -> 必须全局判为歧义
        M.OrderRecord(
            id=2,
            client_order_id="2026-12-07-combo-SPY-BUY-1",
            broker_order_id="SHARED",
            mode="paper",
            symbol="SPY",
            side="BUY",
            qty=Decimal("10"),
            reference_price=Decimal("600"),
            status="FILLED",
            filled_qty=Decimal("10"),
            created_at=_ts(d1),
        ),
        M.OrderRecord(
            id=3,
            client_order_id="2026-12-08-combo-SPY-BUY-1",
            broker_order_id="SHARED",
            mode="paper",
            symbol="SPY",
            side="BUY",
            qty=Decimal("10"),
            reference_price=Decimal("600"),
            status="FILLED",
            filled_qty=Decimal("10"),
            created_at=_ts(d2),
        ),
        # 非法 CID 对应合法 broker_order_id -> 计入 invalid_cid_fills，不计 orphan
        M.OrderRecord(
            id=4,
            client_order_id="manual-order",
            broker_order_id="BAD_CID",
            mode="paper",
            symbol="AAPL",
            side="BUY",
            qty=Decimal("5"),
            reference_price=None,
            status="FILLED",
            filled_qty=Decimal("5"),
            created_at=_ts(d2),
        ),
    ]
    fills = [
        M.FillRecord(
            id=1,
            broker_order_id="OUT1",
            mode="paper",
            symbol="QQQ",
            side="BUY",
            qty=Decimal("10"),
            price=Decimal("500"),
            commission=Decimal("1.04"),
            filled_at=_ts(d1),
        ),
        M.FillRecord(
            id=2,
            broker_order_id="SHARED",
            mode="paper",
            symbol="SPY",
            side="BUY",
            qty=Decimal("10"),
            price=Decimal("600"),
            commission=Decimal("1.04"),
            filled_at=_ts(d1),
        ),
        M.FillRecord(
            id=3,
            broker_order_id="SHARED",
            mode="paper",
            symbol="SPY",
            side="BUY",
            qty=Decimal("10"),
            price=Decimal("601"),
            commission=Decimal("1.04"),
            filled_at=_ts(d2),
        ),
        M.FillRecord(
            id=4,
            broker_order_id="BAD_CID",
            mode="paper",
            symbol="AAPL",
            side="BUY",
            qty=Decimal("5"),
            price=Decimal("200"),
            commission=Decimal("1.02"),
            filled_at=_ts(d2),
        ),
    ]
    rep = M.analyze_drift(
        mode="paper",
        orders=orders,
        fills=fills,
        signals=[],
        open_lookup=_ok_lookup({("SPY", d2): (Decimal("600"), "primary", "tiger")}),
        costs=COSTS,
        calendar=CAL,
        start=d2,
    )
    a = rep.audit
    assert a.orphan_fills == 0
    assert a.out_of_window_orders == 1
    assert a.out_of_window_fills == 1
    assert a.ambiguous_order_ids == 1
    assert a.invalid_cid_fills == 1
    assert rep.overall.total_qty == Decimal("0")
    assert a.input_orders == a.accepted_orders + a.unfilled_orders + a.excluded_orders
    assert a.input_fills == a.accepted_fills + a.excluded_fills


def test_partial_missing_fills_qty_mismatch_and_dirty_values_isolated() -> None:
    """P1-3 / P1-4：部分成交缺 fill、零成交却有 fill、NaN/负价/6 位小数股数均隔离且不崩溃。"""
    d = date(2026, 12, 16)
    orders = [
        # 部分成交但无 fill -> missing_fill_orders，不是 unfilled_orders
        M.OrderRecord(
            id=1,
            client_order_id="2026-12-16-combo-QQQ-BUY-1",
            broker_order_id="PF1",
            mode="paper",
            symbol="QQQ",
            side="BUY",
            qty=Decimal("100"),
            reference_price=Decimal("500"),
            status="PARTIALLY_FILLED",
            filled_qty=Decimal("30"),
            created_at=_ts(d),
        ),
        # filled_qty == 0 但有 fill -> qty_mismatch_orders 隔离
        M.OrderRecord(
            id=2,
            client_order_id="2026-12-16-combo-SPY-BUY-1",
            broker_order_id="QM1",
            mode="paper",
            symbol="SPY",
            side="BUY",
            qty=Decimal("10"),
            reference_price=Decimal("600"),
            status="FILLED",
            filled_qty=Decimal("0"),
            created_at=_ts(d),
        ),
        # 6 位小数股数触发 CostModel ValueError -> invalid_value_orders 隔离
        M.OrderRecord(
            id=3,
            client_order_id="2026-12-16-combo-NVDA-BUY-1",
            broker_order_id="SIX1",
            mode="paper",
            symbol="NVDA",
            side="BUY",
            qty=Decimal("1.123456"),
            reference_price=Decimal("150"),
            status="FILLED",
            filled_qty=Decimal("1.123456"),
            created_at=_ts(d),
        ),
        # 负价格成交 -> invalid_value_fills 隔离
        M.OrderRecord(
            id=4,
            client_order_id="2026-12-16-combo-MSFT-BUY-1",
            broker_order_id="NEG1",
            mode="paper",
            symbol="MSFT",
            side="BUY",
            qty=Decimal("10"),
            reference_price=Decimal("400"),
            status="FILLED",
            filled_qty=Decimal("10"),
            created_at=_ts(d),
        ),
        # NaN 参考价订单 -> invalid_value_orders 隔离
        M.OrderRecord(
            id=5,
            client_order_id="2026-12-16-combo-AAPL-BUY-1",
            broker_order_id="NAN1",
            mode="paper",
            symbol="AAPL",
            side="BUY",
            qty=Decimal("10"),
            reference_price=Decimal("NaN"),
            status="FILLED",
            filled_qty=Decimal("10"),
            created_at=_ts(d),
        ),
    ]
    fills = [
        M.FillRecord(
            id=1,
            broker_order_id="QM1",
            mode="paper",
            symbol="SPY",
            side="BUY",
            qty=Decimal("10"),
            price=Decimal("600"),
            commission=Decimal("1.04"),
            filled_at=_ts(d),
        ),
        M.FillRecord(
            id=2,
            broker_order_id="SIX1",
            mode="paper",
            symbol="NVDA",
            side="BUY",
            qty=Decimal("1.123456"),
            price=Decimal("150"),
            commission=Decimal("1.01"),
            filled_at=_ts(d),
        ),
        M.FillRecord(
            id=3,
            broker_order_id="NEG1",
            mode="paper",
            symbol="MSFT",
            side="BUY",
            qty=Decimal("10"),
            price=Decimal("-400"),
            commission=Decimal("1.04"),
            filled_at=_ts(d),
        ),
    ]
    rep = M.analyze_drift(
        mode="paper",
        orders=orders,
        fills=fills,
        signals=[],
        open_lookup=_ok_lookup({}),
        costs=COSTS,
        calendar=CAL,
    )
    a = rep.audit
    assert a.unfilled_orders == 0
    assert a.missing_fill_orders == 2  # PF1 与 NEG1（其 fill 因负价被隔离）
    assert a.qty_mismatch_orders == 1
    assert a.invalid_value_orders == 2  # SIX1 与 NAN1
    assert a.invalid_value_fills == 1
    assert a.accepted_orders == 0
    assert a.input_orders == a.accepted_orders + a.unfilled_orders + a.excluded_orders
    assert a.input_fills == a.accepted_fills + a.excluded_fills


def test_all_prices_invalid_does_not_claim_within_threshold() -> None:
    """P1-5：有成交但全部价格无效时，相对开盘成本为 N/A，且不误报滑点在阈值内。"""
    d = date(2026, 12, 16)
    orders = [
        M.OrderRecord(
            id=1,
            client_order_id="2026-12-16-combo-QQQ-BUY-1",
            broker_order_id="NP1",
            mode="paper",
            symbol="QQQ",
            side="BUY",
            qty=Decimal("10"),
            reference_price=Decimal("500"),
            status="FILLED",
            filled_qty=Decimal("10"),
            created_at=_ts(d),
        )
    ]
    fills = [
        M.FillRecord(
            id=1,
            broker_order_id="NP1",
            mode="paper",
            symbol="QQQ",
            side="BUY",
            qty=Decimal("10"),
            price=Decimal("500.5"),
            commission=Decimal("1.04"),
            filled_at=_ts(d),
        )
    ]
    rep = M.analyze_drift(
        mode="paper",
        orders=orders,
        fills=fills,
        signals=[],
        open_lookup=_ok_lookup({}),
        costs=COSTS,
        calendar=CAL,
    )
    assert rep.overall.price_valid_count == 0
    assert rep.overall.dollar_cost_vs_open is None
    md = M.render_markdown(rep)
    assert "无法评估回测滑点假设" in md
    assert "±10 bps" not in md


def test_corrupted_parquet_is_isolated_and_exclusive_out_refuses_overwrite(
    tmp_path: Path,
) -> None:
    """P1-6 / P1-7：损坏 Parquet 不终止整批分析；--out 拒绝覆盖已有文件与符号链接。"""
    primary = ParquetStore(tmp_path / "primary")
    bad_dir = tmp_path / "primary" / "bars" / "daily" / "symbol=BAD"
    bad_dir.mkdir(parents=True)
    (bad_dir / "data.parquet").write_bytes(b"not-a-valid-parquet")

    provider = M.DualStoreOpenProvider(primary, None)
    res = provider.lookup("BAD", date(2026, 12, 16))
    assert res.quality == "store_read_error"
    assert res.open_price is None

    existing = tmp_path / "keep.md"
    existing.write_text("original", encoding="utf-8")
    with pytest.raises(FileExistsError):
        M.write_report_exclusive(existing, "new")
    assert existing.read_text(encoding="utf-8") == "original"

    link = tmp_path / "link.md"
    link.symlink_to(existing)
    with pytest.raises(FileExistsError):
        M.write_report_exclusive(link, "new")


def test_repeating_decimal_open_13_and_attempt_gap_middle() -> None:
    """P2-1 / P2-3：open=13 循环小数三段严格相等；attempt=[1,3] 检出 attempt_gap=True。"""
    d = date(2026, 12, 17)
    orders = [
        M.OrderRecord(
            id=1,
            client_order_id="2026-12-17-combo-XYZ-BUY-1",
            broker_order_id="X1",
            mode="paper",
            symbol="XYZ",
            side="BUY",
            qty=Decimal("10"),
            reference_price=Decimal("14"),
            status="CANCELLED",
            filled_qty=Decimal("0"),
            created_at=_ts(d),
        ),
        M.OrderRecord(
            id=2,
            client_order_id="2026-12-17-combo-XYZ-BUY-3",
            broker_order_id="X3",
            mode="paper",
            symbol="XYZ",
            side="BUY",
            qty=Decimal("10"),
            reference_price=Decimal("14"),
            status="FILLED",
            filled_qty=Decimal("10"),
            created_at=_ts(d, 15, 10),
        ),
    ]
    fills = [
        M.FillRecord(
            id=1,
            broker_order_id="X3",
            mode="paper",
            symbol="XYZ",
            side="BUY",
            qty=Decimal("10"),
            price=Decimal("16"),
            commission=Decimal("1.04"),
            filled_at=_ts(d, 15, 11),
        )
    ]
    rep = M.analyze_drift(
        mode="paper",
        orders=orders,
        fills=fills,
        signals=[],
        open_lookup=_ok_lookup({("XYZ", d): (Decimal("13"), "primary", "tiger")}),
        costs=COSTS,
        calendar=CAL,
    )
    g = rep.groups[0]
    assert g.attempt_gap is True
    assert g.d_initial_bps is not None
    assert g.d_repricing_bps is not None
    assert g.d_execution_bps is not None
    assert g.d_initial_bps + g.d_repricing_bps + g.d_execution_bps == g.d_total_bps
