from decimal import Decimal

import pytest

from quant.broker.sim import CostModel
from quant.core.models import FractionalSupport, Side
from quant.engine.orders import (
    FractionalCapabilityError,
    InsufficientSalableError,
    OrderPlanParams,
    UnsupportedFractionalPositionError,
    plan_orders,
)

D = Decimal
P = {"SPY": D("500"), "TLT": D("100"), "SHY": D("80")}


def test_target_shares_formula() -> None:
    # floor(100000 × 0.6 × 0.98 / 500) = 117；floor(100000 × 0.4 × 0.98 / 100) = 392
    orders = plan_orders({"SPY": 0.6, "TLT": 0.4}, {}, P, D("100000"), D("100000"))
    assert {(o.symbol, o.side, o.qty) for o in orders} == {
        ("SPY", Side.BUY, D(117)),
        ("TLT", Side.BUY, D(392)),
    }


def test_sells_before_buys_and_proceeds_fund_buys() -> None:
    # 全仓 SPY 换成全仓 TLT，现金只有 1000
    orders = plan_orders({"TLT": 1.0}, {"SPY": 198}, P, D("100000"), D("1000"))
    assert [(o.symbol, o.side) for o in orders] == [("SPY", Side.SELL), ("TLT", Side.BUY)]
    assert orders[0].qty == 198
    assert orders[1].qty == 980  # floor(98000 / 100)


def test_full_exit_ignores_thresholds() -> None:
    # 目标为 0 时，即使只剩 1 股（5 美元）也清仓
    orders = plan_orders({}, {"SHY": 1}, {"SHY": D("5")}, D("100000"), D("99995"))
    assert [(o.symbol, o.side, o.qty) for o in orders] == [("SHY", Side.SELL, D(1))]


def test_small_adjustments_skipped() -> None:
    # 已持有 117 股 SPY（约 58.5%），目标 60%：偏差 < 2 个百分点，跳过
    assert plan_orders({"SPY": 0.6}, {"SPY": 117}, P, D("100000"), D("41500")) == []
    # 偏差大于 2 个百分点但金额 < 100 美元也跳过
    # SHY 目标 floor(39200 / 80) = 490 股，已持有 489：差 1 股 = 80 美元
    params = OrderPlanParams(min_weight_diff=D("0"))
    assert plan_orders({"SHY": 0.4}, {"SHY": 489}, P, D("100000"), D("60880"), params) == []


def test_full_position_not_rebalanced_daily() -> None:
    # 满仓目标 100%，实际持有约 98%（现金缓冲），不应被判定为偏离
    assert plan_orders({"TLT": 1.0}, {"TLT": 975}, P, D("100000"), D("2500")) == []
    # 价格变化导致实际权重偏离超过 2 个百分点时才再平衡
    orders = plan_orders({"TLT": 1.0}, {"TLT": 940}, P, D("100000"), D("6000"))
    assert [(o.symbol, o.side, o.qty) for o in orders] == [("TLT", Side.BUY, D(40))]


def test_buys_capped_by_cash() -> None:
    # 现金不足以买满目标：按 价格 × (1 + 0.5%) 估算，最多买 floor(10000 / 100.5) = 99 股
    orders = plan_orders({"TLT": 1.0}, {}, P, D("100000"), D("10000"))
    assert [(o.symbol, o.qty) for o in orders] == [("TLT", D(99))]


def test_no_change_no_orders() -> None:
    assert plan_orders({"TLT": 1.0}, {"TLT": 980}, P, D("100000"), D("2000")) == []


def test_validation() -> None:
    with pytest.raises(ValueError, match="缺少价格"):
        plan_orders({"QQQ": 1.0}, {}, P, D("100000"), D("100000"))
    with pytest.raises(ValueError, match="净值"):
        plan_orders({"SPY": 1.0}, {}, P, D("0"), D("0"))


def test_new_position_ignores_weight_threshold() -> None:
    # 持有型策略把 min_weight_diff 设为 0.10；新开仓目标 5% 仍应买入（与清仓一样不受该阈值限制）
    params = OrderPlanParams(min_weight_diff=Decimal("0.10"))
    orders = plan_orders(
        {"AAA": 0.05}, {}, {"AAA": Decimal("100")}, Decimal("100000"), Decimal("100000"), params
    )
    assert [(o.symbol, o.side, o.qty) for o in orders] == [("AAA", Side.BUY, D(49))]


def test_fractional_plan_and_unsupported_fallback() -> None:
    # 3500 本金，NVDA 支持碎股（4 位），BKNG 不支持碎股回退整股（买不起 1 股自动跳过）
    prices = {"NVDA": D("500"), "BKNG": D("4000")}
    params = OrderPlanParams(
        qty_scale=4,
        fractional_support={
            "NVDA": FractionalSupport.SUPPORTED,
            "BKNG": FractionalSupport.UNSUPPORTED,
        },
    )
    orders = plan_orders({"NVDA": 0.5, "BKNG": 0.5}, {}, prices, D("3500"), D("3500"), params)
    # investable = 3500 * 0.98 = 3430; NVDA target = floor_4(1715 / 500) = 3.4300
    assert [(o.symbol, o.side, o.qty, o.closing) for o in orders] == [
        ("NVDA", Side.BUY, D("3.4300"), False)
    ]


def test_fractional_unknown_or_missing_support_raises() -> None:
    with pytest.raises(FractionalCapabilityError):
        plan_orders({"SPY": 0.5}, {}, P, D("10000"), D("10000"), OrderPlanParams(qty_scale=4))
    params = OrderPlanParams(qty_scale=4, fractional_support={"SPY": FractionalSupport.UNKNOWN})
    with pytest.raises(FractionalCapabilityError):
        plan_orders({"SPY": 0.5}, {}, P, D("10000"), D("10000"), params)


def test_unsupported_fractional_existing_position_halts_plan() -> None:
    # 整股模式或 UNSUPPORTED 标的持有碎股存量，减仓和清仓均禁止
    with pytest.raises(UnsupportedFractionalPositionError):
        plan_orders({}, {"SPY": D("1.25")}, P, D("1000"), D("375"))
    params = OrderPlanParams(qty_scale=4, fractional_support={"SPY": FractionalSupport.UNSUPPORTED})
    with pytest.raises(UnsupportedFractionalPositionError):
        plan_orders({"SPY": 0.5}, {"SPY": D("1.25")}, P, D("1000"), D("375"), params)


def test_fractional_closing_sells_full_5_decimal_position_and_checks_salable() -> None:
    params = OrderPlanParams(qty_scale=4, fractional_support={"SPY": FractionalSupport.SUPPORTED})
    orders = plan_orders(
        {},
        {"SPY": D("1.23456")},
        P,
        D("1000"),
        D("300"),
        params,
        salable={"SPY": D("1.23456")},
    )
    assert [(o.symbol, o.side, o.qty, o.closing) for o in orders] == [
        ("SPY", Side.SELL, D("1.23456"), True)
    ]
    with pytest.raises(InsufficientSalableError):
        plan_orders(
            {},
            {"SPY": D("1.23456")},
            P,
            D("1000"),
            D("300"),
            params,
            salable={"SPY": D("1.0")},
        )


def test_multi_buy_cumulative_fee_deduction_and_boundaries() -> None:
    # 老虎固定式套餐：佣金 0.0039/股，平台费 0.004/股（最低 1 美元），两项各自封顶成交额 0.5%
    costs = CostModel(
        commission_per_share=D("0.0039"),
        min_commission=D("0"),
        platform_per_share=D("0.004"),
        platform_min=D("1"),
        max_fee_pct=D("0.005"),
    )
    prices = {"AAA": D("100"), "BBB": D("100")}
    params = OrderPlanParams(
        cash_buffer=D("0"),
        min_trade_usd=D("100"),
        min_weight_diff=D("0"),
        price_margin=D("0"),
        qty_scale=4,
        fractional_support={
            "AAA": FractionalSupport.SUPPORTED,
            "BBB": FractionalSupport.SUPPORTED,
        },
        cost_model=costs,
    )
    # 两笔各计划买 150 美元（1.5 股），但可用现金只有 251.50：
    # 第一笔买 1.5 股（$150）：佣金=0.00585，平台费=min(1, 0.75)=0.75 → 合计 0.76（美分舍入）
    # 扣费后余额 = 251.50 - 150.76 = 100.74
    # 第二笔按 100.74 截断，扣完费用后只剩 1.0023 股（$100.23 >= $100），总支出 <= 251.50
    skipped: list[str] = []
    orders = plan_orders(
        {"AAA": 0.5, "BBB": 0.5}, {}, prices, D("300"), D("251.50"), params, skipped=skipped
    )
    assert len(orders) == 2
    assert orders[0].qty == D("1.5000")
    assert orders[1].qty < D("1.0074")  # 切实受到前一笔扣费影响
    total_spent = sum(
        (o.ref_price * o.qty + costs.commission(o.qty, o.ref_price * o.qty) for o in orders),
        start=D("0"),
    )
    assert total_spent <= D("251.50")

    # 余额压缩到 251.00：第一笔扣 150.76 后仅剩 100.24，扣平台费后可买 < $100 → 第二笔跳过
    skipped2: list[str] = []
    orders2 = plan_orders(
        {"AAA": 0.5, "BBB": 0.5}, {}, prices, D("300"), D("251.00"), params, skipped=skipped2
    )
    assert len(orders2) == 1
    assert len(skipped2) == 1 and "BBB" in skipped2[0]

    # 余额仅够最低费用（如 $0.90，min_trade_usd=0）：硬守卫跳过，绝不放行超额订单
    no_cap_costs = CostModel(
        commission_per_share=D("0"),
        min_commission=D("1"),
        platform_per_share=D("0"),
        platform_min=D("0"),
        max_fee_pct=None,
    )
    params_tiny = OrderPlanParams(
        cash_buffer=D("0"),
        min_trade_usd=D("0"),
        min_weight_diff=D("0"),
        price_margin=D("0"),
        qty_scale=4,
        fractional_support={"AAA": FractionalSupport.SUPPORTED},
        cost_model=no_cap_costs,
    )
    skipped3: list[str] = []
    assert (
        plan_orders({"AAA": 1.0}, {}, prices, D("100"), D("0.90"), params_tiny, skipped=skipped3)
        == []
    )
    assert len(skipped3) == 1

    # 带非零 price_margin（0.005）：严格验证 sum(unit * qty + fee) <= initial_available
    margin = D("0.005")
    params_margin = OrderPlanParams(
        cash_buffer=D("0"),
        min_trade_usd=D("100"),
        min_weight_diff=D("0"),
        price_margin=margin,
        qty_scale=4,
        fractional_support={
            "AAA": FractionalSupport.SUPPORTED,
            "BBB": FractionalSupport.SUPPORTED,
        },
        cost_model=costs,
    )
    orders_m = plan_orders({"AAA": 0.5, "BBB": 0.5}, {}, prices, D("300"), D("255"), params_margin)
    assert len(orders_m) == 2
    total_with_margin = sum(
        (
            (u := o.ref_price * (D(1) + margin)) * o.qty + costs.commission(o.qty, u * o.qty)
            for o in orders_m
        ),
        start=D("0"),
    )
    assert total_with_margin <= D("255")
