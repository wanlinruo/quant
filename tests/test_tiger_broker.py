"""TigerBroker：用假的 SDK 客户端测试映射与安全检查，不访问网络。"""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace as NS
from typing import Any

import pandas as pd
import pytest

from quant.broker.tiger import BrokerError, TigerBroker
from quant.core import safety
from quant.core.models import (
    FractionalSupport,
    OrderRequest,
    OrderState,
    OrderType,
    Side,
    make_client_order_id,
)
from quant.core.safety import OrderNotAllowedError

PAPER = "2" * 17
LIVE = "U9876543"
D = Decimal


def status(name: str) -> NS:
    return NS(name=name)


def tiger_order(**kw: Any) -> NS:
    base = dict(
        id=123, contract=NS(symbol="SPY"), action="BUY", quantity=10, filled=0,
        avg_fill_price=0, limit_price=500.0, status=status("NEW"), reason="",
        user_mark="2026-10-28-etf_momentum-SPY-BUY-1", order_time=1761670000000,
        trade_time=None, update_time=None,
    )  # fmt: skip
    base.update(kw)
    return NS(**base)


class FakeTrade:
    def __init__(self) -> None:
        self.placed: list[Any] = []
        self.cancelled: list[int] = []
        self.orders: dict[int, NS] = {123: tiger_order()}
        self.error: Exception | None = None

    def get_prime_assets(self, base_currency: str) -> NS:
        seg = NS(cash_balance=1000.5, net_liquidation=100000.25, buying_power=4000, currency="USD")
        return NS(segments={"S": seg})

    def get_positions(self, sec_type: Any) -> list[NS]:
        return [
            NS(
                contract=NS(symbol="QQQ"),
                quantity=10,
                position_qty=10,
                average_cost=500.1,
                market_value=5100,
            ),
            NS(
                contract=NS(symbol="TLT"),
                quantity=0,
                position_qty=0,
                average_cost=0,
                market_value=0,
            ),
        ]

    def place_order(self, order: Any) -> int:
        if self.error:
            raise self.error
        self.placed.append(order)
        return 456

    def get_order(self, id: int) -> NS | None:
        return self.orders.get(id)

    def cancel_order(self, id: int) -> int:
        self.cancelled.append(id)
        return id

    def get_open_orders(self, **kw: Any) -> list[NS]:
        return list(self.orders.values())


class FakeQuote:
    def get_stock_delay_briefs(self, symbols: list[str]) -> pd.DataFrame:
        return pd.DataFrame(
            [{"symbol": s, "close": 500.0, "pre_close": 499.0, "time": 1761670000000, "halted": 0.0}
             for s in symbols]
        )  # fmt: skip

    def get_stock_briefs(self, symbols: list[str]) -> pd.DataFrame:
        return pd.DataFrame(
            [{"symbol": s, "latest_price": 500.0, "bid_price": 499.9, "ask_price": 500.1,
              "latest_time": 1761670000000} for s in symbols]
        )  # fmt: skip


@pytest.fixture(autouse=True)
def _server(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(safety, "is_dev_machine", lambda: False)


def broker(mode: str = "paper", account: str = PAPER, **kw: Any) -> tuple[TigerBroker, FakeTrade]:
    trade = FakeTrade()
    return TigerBroker(mode, account, trade, FakeQuote(), **kw), trade  # type: ignore[arg-type]


def req(limit: str | None = "500.12", side: Side = Side.BUY) -> OrderRequest:
    cid = make_client_order_id(date(2026, 10, 28), "etf_momentum", "SPY", side, 1)
    if limit is None:
        return OrderRequest(cid, "SPY", side, D(10), OrderType.MARKET)
    return OrderRequest(cid, "SPY", side, D(10), limit_price=D(limit))


class TestSafety:
    def test_sim_mode_refused(self) -> None:
        with pytest.raises(OrderNotAllowedError):
            broker("sim")

    def test_paper_mode_requires_paper_account(self) -> None:
        with pytest.raises(OrderNotAllowedError) as e:
            broker("paper", LIVE)
        assert LIVE not in str(e.value)

    def test_live_refused_on_dev_machine(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(safety, "is_dev_machine", lambda: True)
        with pytest.raises(OrderNotAllowedError):
            broker("live", LIVE)

    def test_place_order_rechecks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        b, trade = broker()
        b._mode = "sim"  # 模拟运行中模式被改动
        with pytest.raises(OrderNotAllowedError):
            b.place_order(req())
        assert trade.placed == []

    def test_errors_redact_account(self) -> None:
        b, trade = broker()
        trade.error = RuntimeError(f"account {PAPER} insufficient funds")
        with pytest.raises(BrokerError) as e:
            b.place_order(req())
        assert PAPER not in str(e.value)
        assert "***2222" in str(e.value)


class TestOrders:
    def test_limit_order_fields(self) -> None:
        b, trade = broker()
        assert b.place_order(req()) == "456"
        o = trade.placed[0]
        assert o.action == "BUY"
        assert o.quantity == 10
        assert o.limit_price == pytest.approx(500.12)
        assert o.time_in_force == "DAY"
        assert o.outside_rth is False  # SDK 默认允许盘前盘后，必须显式关闭
        assert o.user_mark == "2026-10-28-etf_momentum-SPY-BUY-1"

    def test_market_order(self) -> None:
        b, trade = broker()
        b.place_order(req(None, Side.SELL))
        assert trade.placed[0].order_type == "MKT"
        assert trade.placed[0].outside_rth is False

    def test_tick_size_enforced(self) -> None:
        b, trade = broker()
        with pytest.raises(ValueError, match="精度"):
            b.place_order(req("500.125"))
        assert trade.placed == []

    @pytest.mark.parametrize(
        ("tiger", "state"),
        [
            ("PENDING_NEW", OrderState.SUBMITTED),
            ("HELD", OrderState.SUBMITTED),
            ("PENDING_CANCEL", OrderState.SUBMITTED),
            ("PARTIALLY_FILLED", OrderState.PARTIALLY_FILLED),
            ("FILLED", OrderState.FILLED),
            ("CANCELLED", OrderState.CANCELLED),
            ("REJECTED", OrderState.REJECTED),
            ("EXPIRED", OrderState.EXPIRED),
        ],
    )
    def test_status_mapping(self, tiger: str, state: OrderState) -> None:
        b, trade = broker()
        filled = 10 if tiger == "FILLED" else (4 if tiger == "PARTIALLY_FILLED" else 0)
        trade.orders[123] = tiger_order(
            status=status(tiger), filled=filled, avg_fill_price=500.05 if filled else 0
        )
        st = b.get_order("123")
        assert st.state is state
        assert st.filled_qty == filled
        assert st.client_order_id == "2026-10-28-etf_momentum-SPY-BUY-1"
        assert (st.avg_fill_price is None) == (filled == 0)

    @pytest.mark.parametrize(
        ("fee", "expected"),
        [(1.99, D("1.99")), (-1.99, D("1.99")), (None, None), (float("nan"), None)],
    )
    def test_commission(self, fee: Any, expected: Decimal | None) -> None:
        b, trade = broker()
        trade.orders[123] = tiger_order(commission=fee)
        assert b.get_order("123").commission == expected

    def test_unknown_status_raises(self) -> None:
        b, trade = broker()
        trade.orders[123] = tiger_order(status=status("WEIRD"))
        with pytest.raises(BrokerError, match="未知订单状态"):
            b.get_order("123")

    def test_missing_order(self) -> None:
        b, _ = broker()
        with pytest.raises(BrokerError, match="不存在"):
            b.get_order("999")

    def test_cancel_and_open_orders(self) -> None:
        b, trade = broker()
        b.cancel_order("123")
        assert trade.cancelled == [123]
        assert [o.order_id for o in b.get_open_orders()] == ["123"]


class TestAccountAndQuotes:
    def test_account(self) -> None:
        b, _ = broker()
        a = b.get_account()
        assert a.cash == D("1000.5")
        assert a.net_liquidation == D("100000.25")

    def test_positions_skip_zero(self) -> None:
        b, _ = broker()
        pos = b.get_positions()
        assert list(pos) == ["QQQ"]
        assert pos["QQQ"].qty == 10
        assert pos["QQQ"].avg_cost == D("500.1")

    def test_short_position_rejected(self) -> None:
        b, trade = broker()
        trade.get_positions = lambda sec_type: [  # type: ignore[method-assign]
            NS(
                contract=NS(symbol="SPY"),
                quantity=-1,
                position_qty=-1,
                average_cost=1,
                market_value=-1,
            )
        ]
        with pytest.raises(BrokerError, match="空头"):
            b.get_positions()

    def test_delayed_quotes_have_no_bid_ask(self) -> None:
        b, _ = broker()
        q = b.get_quotes(["SPY", "QQQ"])
        assert set(q) == {"SPY", "QQQ"}
        assert q["SPY"].delayed and q["SPY"].bid is None
        assert q["SPY"].reference_price(Side.BUY) == D("500.0")

    def test_realtime_quotes(self) -> None:
        b, _ = broker(quote_source="realtime")
        q = b.get_quotes(["SPY"])["SPY"]
        assert not q.delayed
        assert q.reference_price(Side.BUY) == D("500.1")


class TestFractionalTigerBroker:
    def test_paper_forbids_allow_fractional_on_init(self) -> None:
        with pytest.raises(OrderNotAllowedError, match="paper"):
            broker("paper", PAPER, allow_fractional=True)

    def test_live_disallows_fractional_when_flag_false(self) -> None:
        b, _ = broker("live", LIVE, allow_fractional=False)
        cid = make_client_order_id(date(2026, 10, 28), "combo", "NVDA", Side.BUY, 1)
        with pytest.raises(ValueError, match="不允许提交碎股"):
            b.place_order(OrderRequest(cid, "NVDA", Side.BUY, D("1.25"), limit_price=D("150.00")))

    def test_live_encodes_fractional_and_keeps_integer_without_scale(self) -> None:
        b, trade = broker("live", LIVE, allow_fractional=True)
        cid1 = make_client_order_id(date(2026, 10, 28), "combo", "NVDA", Side.BUY, 1)
        b.place_order(OrderRequest(cid1, "NVDA", Side.BUY, D("1.2500"), limit_price=D("150.00")))
        assert trade.placed[-1].quantity == 125
        assert trade.placed[-1].quantity_scale == 2

        cid2 = make_client_order_id(date(2026, 10, 28), "combo", "NVDA", Side.BUY, 2)
        b.place_order(OrderRequest(cid2, "NVDA", Side.BUY, D("10.0000"), limit_price=D("150.00")))
        assert trade.placed[-1].quantity == 10
        assert trade.placed[-1].quantity_scale is None

    def test_to_status_decodes_independent_scales_and_validates(self) -> None:
        b, trade = broker("live", LIVE, allow_fractional=True)
        trade.orders[200] = tiger_order(
            id=200,
            quantity=125,
            quantity_scale=2,  # 1.25
            filled=10000,
            filled_scale=4,  # 1.0000（不同 scale）
            status=status("PARTIALLY_FILLED"),
        )
        st = b.get_order("200")
        assert st.qty == D("1.25")
        assert st.filled_qty == D("1.0000")
        assert st.remaining_qty == D("0.25")

        # filled > qty 或非法 scale 报 BrokerError
        trade.orders[201] = tiger_order(
            id=201, quantity=100, quantity_scale=2, filled=150, filled_scale=2
        )
        with pytest.raises(BrokerError, match="回报数量异常"):
            b.get_order("201")
        trade.orders[202] = tiger_order(id=202, quantity=1, quantity_scale=6)
        with pytest.raises(BrokerError, match="scale"):
            b.get_order("202")
        # 非整数 scale（如 1.9、True）禁止静默截断，必须抛 BrokerError
        trade.orders[203] = tiger_order(id=203, quantity=100, quantity_scale=1.9)
        with pytest.raises(BrokerError, match="整数"):
            b.get_order("203")
        trade.orders[204] = tiger_order(id=204, quantity=100, quantity_scale=True)
        with pytest.raises(BrokerError, match="scale"):
            b.get_order("204")

    def test_positions_decode_scale_sdk_fallback_and_salable_qty(self) -> None:
        b, trade = broker("live", LIVE, allow_fractional=True)
        # 情况 1：服务端返回 position_qty 和 salable_qty（均为实际股数，不乘 10^-scale）
        trade.get_positions = lambda sec_type: [  # type: ignore[method-assign]
            NS(
                contract=NS(symbol="NVDA"),
                quantity=773,
                position_scale=5,
                position_qty=0.00773,
                salable_qty=0.00773,
                average_cost=129.45,
                market_value=1.4186,
            ),
            # 情况 2：SDK Position 缺省回退 position_qty == quantity（未缩放整数），按 scale 还原
            NS(
                contract=NS(symbol="AAPL"),
                quantity=150,
                position_scale=2,
                position_qty=150,
                salable_qty=None,
                average_cost=220.0,
                market_value=330.0,
            ),
        ]
        pos = b.get_positions()
        assert pos["NVDA"].qty == D("0.00773")
        assert pos["NVDA"].salable_qty == D("0.00773")
        assert pos["AAPL"].qty == D("1.50")
        assert pos["AAPL"].salable_qty is None

        # 情况 3：position_qty 与 quantity*10^-scale 真正冲突 → BrokerError
        trade.get_positions = lambda sec_type: [  # type: ignore[method-assign]
            NS(
                contract=NS(symbol="NVDA"),
                quantity=773,
                position_scale=5,
                position_qty=0.008,
                average_cost=129.45,
                market_value=1.4186,
            )
        ]
        with pytest.raises(BrokerError, match="持仓数量不一致"):
            b.get_positions()

        # 情况 4：salable_qty > qty → BrokerError
        trade.get_positions = lambda sec_type: [  # type: ignore[method-assign]
            NS(
                contract=NS(symbol="NVDA"),
                quantity=773,
                position_scale=5,
                position_qty=0.00773,
                salable_qty=0.01,
                average_cost=129.45,
                market_value=1.4186,
            )
        ]
        with pytest.raises(BrokerError, match="可卖数量"):
            b.get_positions()

        # 情况 5：非整数 position_scale（如 1.9）→ BrokerError
        trade.get_positions = lambda sec_type: [  # type: ignore[method-assign]
            NS(
                contract=NS(symbol="NVDA"),
                quantity=100,
                position_scale=1.9,
                position_qty=1.0,
                average_cost=100.0,
                market_value=100.0,
            )
        ]
        with pytest.raises(BrokerError, match="整数"):
            b.get_positions()

    def test_fractional_support_three_states_and_none_error(self) -> None:
        b, trade = broker("live", LIVE, allow_fractional=True)
        trade.get_contracts = lambda syms: [  # type: ignore[attr-defined]
            NS(symbol="NVDA", support_fractional_share=True),
            NS(symbol="BRK.A", support_fractional_share=False),
            NS(symbol="XYZ", support_fractional_share=None),
        ]
        caps = b.fractional_support(["NVDA", "BRK.A", "XYZ", "MISSING"])
        assert caps == {
            "NVDA": FractionalSupport.SUPPORTED,
            "BRK.A": FractionalSupport.UNSUPPORTED,
            "XYZ": FractionalSupport.UNKNOWN,
            "MISSING": FractionalSupport.UNKNOWN,
        }

        trade.get_contracts = lambda syms: None  # type: ignore[attr-defined]
        with pytest.raises(BrokerError, match="None"):
            b.fractional_support(["NVDA"])

    def test_fractional_support_queries_missing_us_flags_once(self) -> None:
        from tigeropen.common.consts import Currency, SecurityType

        b, trade = broker("live", LIVE, allow_fractional=True)
        calls: list[str] = []

        def stock(symbol: str, flag: object) -> NS:
            return NS(
                symbol=symbol,
                market="US",
                currency="USD",
                sec_type="STK",
                support_fractional_share=flag,
            )

        trade.get_contracts = lambda batch: [  # type: ignore[attr-defined]
            stock(s, False if s == "NO" else None) for s in batch
        ]

        def detail(symbol: str, *, sec_type: object, currency: object) -> NS | None:
            assert sec_type == SecurityType.STK and currency == Currency.USD
            calls.append(symbol)
            return {
                "SPY": stock("SPY", True),
                "QQQ": stock("QQQ", False),
                "WRONG": stock("OTHER", True),
                "BAD": stock("BAD", 1),
                "EMPTY": None,
            }[symbol]

        trade.get_contract = detail  # type: ignore[attr-defined]
        assert b.fractional_support(["SPY", "QQQ", "NO", "WRONG", "BAD", "EMPTY", "SPY"]) == {
            "SPY": FractionalSupport.SUPPORTED,
            "QQQ": FractionalSupport.UNSUPPORTED,
            "NO": FractionalSupport.UNSUPPORTED,
            "WRONG": FractionalSupport.UNKNOWN,
            "BAD": FractionalSupport.UNKNOWN,
            "EMPTY": FractionalSupport.UNKNOWN,
        }
        assert calls == ["SPY", "QQQ", "WRONG", "BAD", "EMPTY"]

    def test_batch_chunking_for_quotes_and_fractional_support(self) -> None:
        """超过 20 个代码（含重复）时自动去重并按最多 20 个/批请求合并（#143）。"""
        syms = [f"S{i:02d}" for i in range(45)] + ["S00", "S01"]
        contract_batches: list[list[str]] = []
        delayed_batches: list[list[str]] = []
        realtime_batches: list[list[str]] = []

        trade = FakeTrade()

        def get_contracts(batch: list[str]) -> list[Any]:
            contract_batches.append(list(batch))
            return [NS(symbol=s, support_fractional_share=True) for s in batch]

        trade.get_contracts = get_contracts  # type: ignore[attr-defined]

        class BatchQuote(FakeQuote):
            def get_stock_delay_briefs(self, batch: list[str]) -> pd.DataFrame:
                delayed_batches.append(list(batch))
                return pd.DataFrame(
                    [
                        {"symbol": s, "close": 100.0, "time": 1700000000000, "halted": 0}
                        for s in batch
                    ]
                )

            def get_stock_briefs(self, batch: list[str]) -> pd.DataFrame:
                realtime_batches.append(list(batch))
                return pd.DataFrame(
                    [
                        {
                            "symbol": s,
                            "latest_price": 101.0,
                            "latest_time": 1700000000000,
                            "bid_price": 100.9,
                            "ask_price": 101.1,
                        }
                        for s in batch
                    ]
                )

        quote = BatchQuote()

        b_delayed = TigerBroker("live", LIVE, trade, quote, "delayed", allow_fractional=True)
        caps = b_delayed.fractional_support(syms)
        assert [len(x) for x in contract_batches] == [20, 20, 5]
        assert len(caps) == 45 and all(v is FractionalSupport.SUPPORTED for v in caps.values())

        q_delayed = b_delayed.get_quotes(syms)
        assert [len(x) for x in delayed_batches] == [20, 20, 5]
        assert len(q_delayed) == 45 and all(v.delayed for v in q_delayed.values())

        b_rt = TigerBroker("live", LIVE, trade, quote, "realtime", allow_fractional=True)
        q_rt = b_rt.get_quotes(syms)
        assert [len(x) for x in realtime_batches] == [20, 20, 5]
        assert len(q_rt) == 45 and all(not v.delayed for v in q_rt.values())

        # 空列表与某批返回空 DataFrame / None 边界（Codex P2）
        assert b_delayed.get_quotes([]) == {}
        assert b_delayed.fractional_support([]) == {}

        class PartialEmptyQuote(FakeQuote):
            def get_stock_delay_briefs(self, batch: list[str]) -> pd.DataFrame:
                if batch[0] == "S20":
                    return pd.DataFrame()
                return pd.DataFrame(
                    [
                        {"symbol": s, "close": 100.0, "time": 1700000000000, "halted": 0}
                        for s in batch
                    ]
                )

        b_partial = TigerBroker(
            "live", LIVE, trade, PartialEmptyQuote(), "delayed", allow_fractional=True
        )
        got = b_partial.get_quotes([f"S{i:02d}" for i in range(25)])
        assert len(got) == 20 and "S20" not in got and "S00" in got
