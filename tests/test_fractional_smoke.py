"""Phase 5 阶段 C 极小额碎股冒烟脚本全套护栏与故障注入测试（#153）。"""

from __future__ import annotations

import ast
import importlib.util
import io
import json
import sys
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any

import pandas as pd
import pytest

from quant.core import safety
from quant.core.models import OrderRequest, OrderType, Side, make_client_order_id
from quant.core.safety import OrderNotAllowedError
from quant.core.settings import Settings

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "live" / "fractional_smoke.py"
LIVE_ACCOUNT = "U98768239"
OTHER_SAME_TAIL = "U11118239"
PROD_HOST = "quant-prod-01"
D = Decimal
TRADE_DAY = date(2026, 12, 18)  # 常规周五交易日
NEXT_TRADE_DAY = date(2026, 12, 21)  # 下周一交易日
# 2026-12-18 11:00 ET = 16:00 UTC（处于 10:30-15:00 ET 合法窗口）
NOW_OK = datetime(2026, 12, 18, 16, 0, tzinfo=UTC)
NOW_NEXT_DAY = datetime(2026, 12, 21, 16, 0, tzinfo=UTC)


def _load_mod() -> Any:
    spec = importlib.util.spec_from_file_location("fractional_smoke", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _live_settings() -> Settings:
    return Settings.model_validate(
        {
            "trading_mode": "live",
            "broker": "tiger",
            "executor": {"allow_fractional": True, "fractional_scale": 4},
        }
    )


def _real_preview_ok(
    *, margin_before: float = 1000.0, margin_delta: float = 12.6
) -> dict[str, Any]:
    """按 tigeropen==3.8.0 OrderPreviewResponse 真实字段构造预览字典（含既有高保证金）。"""
    return {
        "init_margin_before": margin_before,
        "init_margin": margin_before + margin_delta,
        "maint_margin_before": margin_before * 0.8,
        "maint_margin": (margin_before + margin_delta) * 0.8,
        "margin_currency": "USD",
        "equity_with_loan_before": 3200.0,
        "equity_with_loan": 3199.87,
        "min_commission": 0.12,
        "max_commission": 0.13,
        "commission_currency": "USD",
    }


def _sdk_order(
    *,
    order_id: int,
    cid: str,
    action: str,
    raw_status: Any,
    quantity: int,
    quantity_scale: int,
    filled: int,
    filled_scale: int,
    limit_price: float = 627.76,
    avg_fill_price: float = 626.5,
    commission: float | None = -0.13,
    charges: Any = None,
    gst: float | None = 0.0,
    account: str = LIVE_ACCOUNT,
    symbol: str = "QQQ",
) -> Any:
    from tigeropen.common.util.contract_utils import stock_contract
    from tigeropen.trade.domain.order import Order

    o = Order(
        account=account,
        contract=stock_contract(symbol=symbol, currency="USD"),
        action=action,
        order_type="LMT",
        quantity=quantity,
        limit_price=limit_price,
        filled=filled,
        avg_fill_price=avg_fill_price,
        commission=commission,
        id=order_id,
        order_time=1766073600000,
        user_mark=cid,
        quantity_scale=quantity_scale,
        filled_scale=filled_scale,
        charges=charges,
        gst=gst,
    )
    o.status = raw_status
    return o


class FakeSmokeTrade:
    """支持真实预览契约、对象一致性追踪、show_charges=True 断言、撤单与持仓演进的假客户端。"""

    def __init__(self) -> None:
        self.placed: list[Any] = []
        self.cancelled: list[int] = []
        self.previews: list[Any] = []
        self.get_order_calls: list[dict[str, Any]] = []
        self.open_orders: list[Any] | None = []
        self.cash = 2200.0
        self.nav = 3200.0
        self.currency = "USD"
        self.positions: list[Any] | None = [
            NS(
                contract=NS(symbol="NVDA"),
                quantity=1,
                position_scale=0,
                position_qty=1,
                salable_qty=1,
                average_cost=140.0,
                market_value=140.0,
            )
        ]
        self.fractional_flag: bool | None = True
        self.preview_response: Any = _real_preview_ok()
        self.place_side_effects: list[Any] = []
        self.order_polls: dict[int, list[Any]] = {}
        self._next_id = 7001

    def get_contracts(self, batch: list[str]) -> list[Any]:
        return [
            NS(
                symbol=s,
                market="US",
                currency="USD",
                sec_type="STK",
                support_fractional_share=self.fractional_flag,
            )
            for s in batch
        ]

    def get_contract(self, symbol: str, **kw: Any) -> Any:
        return NS(
            symbol=symbol,
            market="US",
            currency="USD",
            sec_type="STK",
            support_fractional_share=self.fractional_flag,
        )

    def get_open_orders(self, **kw: Any) -> list[Any] | None:
        return self.open_orders

    def get_prime_assets(self, base_currency: str) -> Any:
        seg = NS(
            cash_balance=self.cash,
            net_liquidation=self.nav,
            buying_power=self.cash,
            currency=self.currency,
        )
        return NS(segments={"S": seg})

    def get_positions(self, sec_type: Any) -> list[Any] | None:
        return None if self.positions is None else list(self.positions)

    def preview_order(self, order: Any) -> Any:
        self.previews.append(order)
        return self.preview_response

    def place_order(self, order: Any) -> int:
        self.placed.append(order)
        if self.place_side_effects:
            eff = self.place_side_effects.pop(0)
            if isinstance(eff, Exception):
                raise eff
            return int(eff)
        oid = self._next_id
        self._next_id += 1
        return oid

    def cancel_order(self, id: int) -> int:
        self.cancelled.append(id)
        return id

    def get_order(self, id: int, show_charges: bool = False) -> Any:
        self.get_order_calls.append({"id": id, "show_charges": show_charges})
        seq = self.order_polls.get(id)
        if not seq:
            return None
        return seq.pop(0) if len(seq) > 1 else seq[0]


class FakeSmokeQuote:
    def __init__(
        self,
        *,
        now_dt: datetime = NOW_OK,
        price: Any = 626.5,
        status: Any = "NORMAL",
        symbol: str = "QQQ",
        ts_ms: Any = "AUTO",
    ) -> None:
        self.now_dt = now_dt
        self.price = price
        self.status = status
        self.symbol = symbol
        self.ts_ms = (
            int((now_dt - timedelta(seconds=2)).timestamp() * 1000) if ts_ms == "AUTO" else ts_ms
        )
        self.calls = 0

    def get_stock_briefs(self, symbols: list[str]) -> pd.DataFrame:
        self.calls += 1
        return pd.DataFrame(
            [
                {
                    "symbol": self.symbol,
                    "latest_price": self.price,
                    "bid_price": 626.45,
                    "ask_price": 626.55,
                    "latest_time": self.ts_ms,
                    "status": self.status,
                }
            ]
        )


def _ok_db_snapshot(mod: Any, *, live_flag: str | None = "false") -> Any:
    return mod.DbPrecheckSnapshot(
        trading_enabled_live_raw=live_flag,
        job_statuses={
            ("live", "daily_execute"): "success",
            ("live", "daily_report"): "success",
            ("paper", "daily_execute"): "success",
            ("paper", "daily_report"): "success",
        },
        running_jobs=[],
        expected_live_positions={"NVDA": D("1")},
    )


def _make_cfg(mod: Any, tmp_path: Path, **kw: Any) -> Any:
    base: dict[str, Any] = {
        "execute": True,
        "confirm_live_smoke": True,
        "auth_token": "STAGE-C-AUTH-20261218",
        "expected_account": LIVE_ACCOUNT,
        "expected_host": PROD_HOST,
        "max_notional_usd": D("25"),
        "state_dir": tmp_path,
        "allow_custom_state_dir": True,
        "poll_seconds": 0.0,
        "timeout_seconds": 5.0,
        "settled_cash_confirmed": True,
    }
    base.update(kw)
    return mod.SmokeConfig(**base)


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRADING_MODE", "live")
    monkeypatch.setattr(safety, "is_dev_machine", lambda: False)


def test_static_ast_forbids_executor_and_production_writes() -> None:
    """静态 AST 护栏：禁止调用 Executor、daily_execute、baseline、record_snapshot 或写生产表。"""
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    forbidden = {
        "Executor",
        "daily_execute",
        "record_snapshot",
        "baseline",
        "enable_trading",
        "halt_trading",
        "_set_flag",
        "AccountSnapshotRow",
        "PositionSnapshot",
        "insert",
        "update",
        "delete",
    }
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in forbidden:
            found.add(node.id)
        elif isinstance(node, ast.Attribute) and node.attr in forbidden:
            found.add(node.attr)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in forbidden:
                    found.add(alias.name)
    assert found == set(), f"冒烟脚本包含禁止符号：{sorted(found)}"


def test_cli_dry_run_execute_mutex_and_no_abbrev() -> None:
    mod = _load_mod()
    parser = mod.build_parser()
    # 默认 dry-run
    ns = parser.parse_args(["--expected-account", LIVE_ACCOUNT, "--expected-host", PROD_HOST])
    assert ns.execute is False
    # 显式 --dry-run 允许
    ns2 = parser.parse_args(
        ["--dry-run", "--expected-account", LIVE_ACCOUNT, "--expected-host", PROD_HOST]
    )
    assert ns2.execute is False
    # --dry-run 与 --execute 互斥
    with pytest.raises(SystemExit):
        parser.parse_args(
            [
                "--dry-run",
                "--execute",
                "--expected-account",
                LIVE_ACCOUNT,
                "--expected-host",
                PROD_HOST,
            ]
        )
    # 关闭参数缩写（--exec 不应被识别为 --execute）
    with pytest.raises(SystemExit):
        parser.parse_args(
            ["--exec", "--expected-account", LIVE_ACCOUNT, "--expected-host", PROD_HOST]
        )


def test_env_host_account_and_max_notional_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_mod()
    monkeypatch.setattr(mod, "is_dev_machine", lambda: False)
    s = _live_settings()
    cfg = _make_cfg(mod, tmp_path)

    with pytest.raises(OrderNotAllowedError, match="主机身份不匹配"):
        mod.validate_pre_broker_env(s, cfg, hostname="github-runner-linux")

    with pytest.raises(OrderNotAllowedError, match="完整实盘账号"):
        mod.validate_account_identity(cfg, OTHER_SAME_TAIL)

    with pytest.raises(OrderNotAllowedError, match="不是实盘账户"):
        mod.validate_account_identity(cfg, "2" * 17)

    # 实盘默认不允许随意切换 state_dir
    with pytest.raises(mod.SmokeGuardError, match="禁止随意切换状态目录"):
        mod.validate_pre_broker_env(
            s, _make_cfg(mod, tmp_path, allow_custom_state_dir=False), hostname=PROD_HOST
        )

    for bad in ("25.01", "-1", "0", "NaN", "Infinity"):
        with pytest.raises(mod.SmokeGuardError):
            mod.parse_max_notional(bad)


def test_trading_window_and_db_precheck_guards() -> None:
    mod = _load_mod()
    with pytest.raises(mod.SmokeGuardError, match="不在冒烟允许窗口"):
        mod.validate_trading_window(datetime(2026, 12, 18, 14, 50, tzinfo=UTC), mod.get_calendar())

    with pytest.raises(mod.SmokeGuardError, match="半日市"):
        mod.validate_trading_window(datetime(2026, 11, 27, 16, 0, tzinfo=UTC), mod.get_calendar())

    for bad_flag in (None, "true", "FALSE", ""):
        with pytest.raises(mod.SmokeGuardError, match="trading_enabled:live"):
            mod.assert_db_precheck(_ok_db_snapshot(mod, live_flag=bad_flag), TRADE_DAY)

    snap = _ok_db_snapshot(mod)
    snap.job_statuses[("live", "daily_report")] = None
    with pytest.raises(mod.SmokeGuardError, match="live:daily_report"):
        mod.assert_db_precheck(snap, TRADE_DAY)


def test_real_sdk_preview_contract_and_serialization_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_mod()
    trade = FakeSmokeTrade()

    # 1) 真实 SDK 拒绝下单：仅返回 warning_text → 必须拒绝
    trade.preview_response = {"warning_text": "Insufficient buying power"}
    with pytest.raises(mod.SmokeGuardError, match="warning_text"):
        mod.verify_broker_preview(trade, NS(), D("25"))

    # 2) 空字典 / 非字典 / 缺少必要成功字段 → 必须拒绝
    bad_previews: list[Any] = [{}, [], "error", False, None, {"init_margin": 100.0}]
    for bad_preview in bad_previews:
        trade.preview_response = bad_preview
        with pytest.raises(mod.SmokeGuardError):
            mod.verify_broker_preview(trade, NS(), D("25"))

    # 3) 账户原本有 $1,000 保证金，但本次保证金增量仅 $12.6 且最高佣金 $0.13 USD → 正常放行
    trade.preview_response = _real_preview_ok(margin_before=1000.0, margin_delta=12.6)
    res = mod.verify_broker_preview(trade, NS(), D("25"))
    assert res["margin_delta"] == "12.6"
    assert res["commission_currency"] == "USD"

    # 4) 保证金增量超限或佣金币种非 USD → 拒绝
    trade.preview_response = _real_preview_ok(margin_before=1000.0, margin_delta=600.0)
    with pytest.raises(mod.SmokeGuardError, match="保证金增量"):
        mod.verify_broker_preview(trade, NS(), D("25"))

    bad_ccy = _real_preview_ok()
    bad_ccy["commission_currency"] = "HKD"
    trade.preview_response = bad_ccy
    with pytest.raises(mod.SmokeGuardError, match="佣金币种非 USD"):
        mod.verify_broker_preview(trade, NS(), D("25"))

    # 5) SDK 最终序列化层丢失 total_quantity_scale → 发送前拦截
    req = OrderRequest(
        client_order_id=make_client_order_id(TRADE_DAY, "smokec", "QQQ", Side.BUY, 2),
        symbol="QQQ",
        side=Side.BUY,
        qty=D("0.0200"),
        order_type=OrderType.LIMIT,
        limit_price=D("627.76"),
    )
    from tigeropen.trade.request.model import PlaceModifyOrderParams

    orig_to_dict = PlaceModifyOrderParams.to_openapi_dict

    def _drop_scale(self: Any) -> dict[str, Any]:
        d = dict(orig_to_dict(self))
        d.pop("total_quantity_scale", None)
        return d

    monkeypatch.setattr(PlaceModifyOrderParams, "to_openapi_dict", _drop_scale)
    with pytest.raises(mod.SmokeGuardError, match="最终序列化数量/scale 校验失败"):
        mod.build_and_verify_sdk_order(LIVE_ACCOUNT, req, D("25"))


def test_realtime_quote_single_request_guards() -> None:
    mod = _load_mod()
    # 1) 正常单次请求通过
    q_ok = FakeSmokeQuote(now_dt=NOW_OK, price=626.5, status="NORMAL")
    assert mod.fetch_verified_realtime_price(q_ok, now_utc=NOW_OK) == D("626.5")
    assert q_ok.calls == 1

    # 2) HALTED / UNKNOWN / 缺失时间戳 / NaN 价格 / 过期行情 / 错标的 → 全部拒绝
    for bad_q in (
        FakeSmokeQuote(status="HALTED"),
        FakeSmokeQuote(status="UNKNOWN"),
        FakeSmokeQuote(ts_ms=None),
        FakeSmokeQuote(ts_ms=float("nan")),
        FakeSmokeQuote(price=float("nan")),
        FakeSmokeQuote(ts_ms=int((NOW_OK - timedelta(seconds=120)).timestamp() * 1000)),
        FakeSmokeQuote(symbol="SPY"),
    ):
        with pytest.raises(mod.SmokeGuardError):
            mod.fetch_verified_realtime_price(bad_q, now_utc=NOW_OK)


def test_state_store_symlink_cross_day_and_token_whitespace(tmp_path: Path) -> None:
    mod = _load_mod()
    # 符号链接目录拒绝
    real_dir = tmp_path / "real"
    real_dir.mkdir(mode=0o700)
    link_dir = tmp_path / "link"
    link_dir.symlink_to(real_dir)
    with pytest.raises(mod.SmokeGuardError, match="符号链接"):
        mod.SmokeStateStore(link_dir, LIVE_ACCOUNT, TRADE_DAY)

    # token 带首尾空格仍被识别为同一已消费 token
    store = mod.SmokeStateStore(real_dir, LIVE_ACCOUNT, TRADE_DAY)
    store.mark_started("  TOKEN-ONCE-1234  ", TRADE_DAY)
    assert store.is_token_used("TOKEN-ONCE-1234") is True
    assert store.is_token_used(" TOKEN-ONCE-1234\n") is True

    # 跨日未决阻断：12-18 未闭环，12-21 启动必须拒绝新单，且返回 12-18 实际未决文件路径
    store_next = mod.SmokeStateStore(real_dir, LIVE_ACCOUNT, NEXT_TRADE_DAY)
    ok, msg, _, rec_path = store_next.check_no_unresolved_or_closed_today(NEXT_TRADE_DAY)
    assert ok is False and "跨日未决" in msg and rec_path == store.state_path

    # 闭环后，同日 12-18 禁止覆盖重跑
    store.mark_closed(TRADE_DAY)
    ok_same, msg_same, _, _ = store.check_no_unresolved_or_closed_today(TRADE_DAY)
    assert ok_same is False and "已闭环" in msg_same


def test_full_happy_path_same_sdk_object_previewed_and_placed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证 C1->C5 全链路：预览与提交同一对象、C4 预览、show_charges=True 与 Charge 采集。"""
    from tigeropen.common.consts import OrderStatus as SdkStatus
    from tigeropen.trade.domain.order import Charge, ChargeDetail

    mod = _load_mod()
    monkeypatch.setattr(mod, "is_dev_machine", lambda: False)
    monkeypatch.setattr(mod, "read_db_precheck", lambda engine, d: _ok_db_snapshot(mod))

    trade = FakeSmokeTrade()
    cid_c2 = make_client_order_id(TRADE_DAY, "smokec", "QQQ", Side.BUY, 1)
    cid_c3 = make_client_order_id(TRADE_DAY, "smokec", "QQQ", Side.BUY, 2)
    cid_c4 = make_client_order_id(TRADE_DAY, "smokec", "QQQ", Side.SELL, 1)
    charge_obj = Charge(
        category="PLATFORM_FEE",
        category_desc="Platform Fee",
        total=0.13,
        details=[
            ChargeDetail(
                type="PLATFORM",
                type_desc="Platform",
                original_amount=0.13,
                after_discount_amount=0.13,
            )
        ],
    )

    trade.order_polls[7001] = [
        _sdk_order(
            order_id=7001,
            cid=cid_c2,
            action="BUY",
            raw_status=SdkStatus.HELD,
            quantity=1,
            quantity_scale=2,
            filled=0,
            filled_scale=0,
            limit_price=563.85,
            avg_fill_price=0,
            commission=None,
        ),
        _sdk_order(
            order_id=7001,
            cid=cid_c2,
            action="BUY",
            raw_status=SdkStatus.CANCELLED,
            quantity=1,
            quantity_scale=2,
            filled=0,
            filled_scale=0,
            limit_price=563.85,
            avg_fill_price=0,
            commission=None,
        ),
    ]
    trade.order_polls[7002] = [
        _sdk_order(
            order_id=7002,
            cid=cid_c3,
            action="BUY",
            raw_status=SdkStatus.FILLED,
            quantity=2,
            quantity_scale=2,
            filled=2,
            filled_scale=2,
            limit_price=627.76,
            avg_fill_price=626.6,
            commission=-0.13,
            charges=[charge_obj],
        )
    ]
    trade.order_polls[7003] = [
        _sdk_order(
            order_id=7003,
            cid=cid_c4,
            action="SELL",
            raw_status=SdkStatus.FILLED,
            quantity=2,
            quantity_scale=2,
            filled=2,
            filled_scale=2,
            limit_price=625.24,
            avg_fill_price=626.5,
            commission=-0.13,
            charges=[charge_obj],
        )
    ]

    orig_place = trade.place_order

    def _place_with_pos(order: Any) -> int:
        oid = orig_place(order)
        if oid == 7002:
            assert trade.positions is not None
            trade.positions.append(
                NS(
                    contract=NS(symbol="QQQ"),
                    quantity=2,
                    position_scale=2,
                    position_qty=0.02,
                    salable_qty=0.02,
                    average_cost=626.6,
                    market_value=12.53,
                )
            )
            trade.cash -= 12.66
        elif oid == 7003:
            assert trade.positions is not None
            trade.positions = [p for p in trade.positions if p.contract.symbol != "QQQ"]
            trade.cash += 12.40
        return oid

    trade.place_order = _place_with_pos  # type: ignore[method-assign]

    res = mod.run_fractional_smoke(
        _live_settings(),
        _make_cfg(mod, tmp_path),
        engine=NS(),
        trade_client=trade,
        quote_client=FakeSmokeQuote(),
        account=LIVE_ACCOUNT,
        now=lambda: NOW_OK,
        sleep=lambda _s: None,
        hostname=PROD_HOST,
        out=io.StringIO(),
    )

    assert res.status == "completed"
    assert len(trade.placed) == 3
    # C2/C3/C4 实际提交的每一个对象都必须与其刚 preview 过的对象是同一个实例（is 恒等）
    assert trade.placed[0] is trade.previews[-3]
    assert trade.placed[1] is trade.previews[-2]
    assert trade.placed[2] is trade.previews[-1]
    assert all(c["show_charges"] is True for c in trade.get_order_calls)
    assert res.state_file is not None
    persisted = json.loads(res.state_file.read_text(encoding="utf-8"))
    assert persisted["phase"] == "CLOSED"
    assert persisted["orders"]["c3_buy"]["receipts"][-1]["charges"][0]["category"] == "PLATFORM_FEE"


def test_ownership_conflict_never_auto_cancels_and_pending_fees_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证归属冲突不撤单、费用缺失返回 completed_pending_fees、get_positions=None 拒绝。"""
    from tigeropen.common.consts import OrderStatus as SdkStatus

    mod = _load_mod()
    monkeypatch.setattr(mod, "is_dev_machine", lambda: False)
    monkeypatch.setattr(mod, "read_db_precheck", lambda engine, d: _ok_db_snapshot(mod))

    # 1) C2 返回的订单属于其他标的/user_mark（归属冲突）→ 绝不调用 cancel_order
    t_conflict = FakeSmokeTrade()
    t_conflict.order_polls[7001] = [
        _sdk_order(
            order_id=7001,
            cid="2026-12-18-combo-SPY-BUY-1",
            action="BUY",
            raw_status=SdkStatus.HELD,
            quantity=1,
            quantity_scale=0,
            filled=0,
            filled_scale=0,
            limit_price=500.0,
            avg_fill_price=0,
            symbol="SPY",
        )
    ]
    with pytest.raises(mod.SmokeGuardError, match="订单归属冲突"):
        mod.run_fractional_smoke(
            _live_settings(),
            _make_cfg(mod, tmp_path / "conflict", auth_token="TOKEN-CONFLICT-01"),
            engine=NS(),
            trade_client=t_conflict,
            quote_client=FakeSmokeQuote(),
            account=LIVE_ACCOUNT,
            now=lambda: NOW_OK,
            sleep=lambda _s: None,
            hostname=PROD_HOST,
        )
    assert t_conflict.cancelled == []  # 严禁误撤归属冲突订单

    # 2) get_positions 返回 None → 拒绝（绝不视为空仓）
    t_pos_none = FakeSmokeTrade()
    t_pos_none.positions = None
    with pytest.raises(mod.SmokeGuardError, match="返回 None"):
        mod.run_fractional_smoke(
            _live_settings(),
            _make_cfg(mod, tmp_path / "posnone", auth_token="TOKEN-POSNONE-01"),
            engine=NS(),
            trade_client=t_pos_none,
            quote_client=FakeSmokeQuote(),
            account=LIVE_ACCOUNT,
            now=lambda: NOW_OK,
            hostname=PROD_HOST,
        )

    # 3) C3/C4 全成恢复持仓，但 commission/charges 均为 None → 返回 completed_pending_fees
    t_nofee = FakeSmokeTrade()
    cid_c2 = make_client_order_id(TRADE_DAY, "smokec", "QQQ", Side.BUY, 1)
    cid_c3 = make_client_order_id(TRADE_DAY, "smokec", "QQQ", Side.BUY, 2)
    cid_c4 = make_client_order_id(TRADE_DAY, "smokec", "QQQ", Side.SELL, 1)
    t_nofee.order_polls[7001] = [
        _sdk_order(
            order_id=7001,
            cid=cid_c2,
            action="BUY",
            raw_status=SdkStatus.CANCELLED,
            quantity=1,
            quantity_scale=2,
            filled=0,
            filled_scale=0,
            limit_price=563.85,
            avg_fill_price=0,
            commission=None,
        )
    ]
    t_nofee.order_polls[7002] = [
        _sdk_order(
            order_id=7002,
            cid=cid_c3,
            action="BUY",
            raw_status=SdkStatus.FILLED,
            quantity=2,
            quantity_scale=2,
            filled=2,
            filled_scale=2,
            limit_price=627.76,
            avg_fill_price=626.6,
            commission=None,
            charges=None,
        )
    ]
    t_nofee.order_polls[7003] = [
        _sdk_order(
            order_id=7003,
            cid=cid_c4,
            action="SELL",
            raw_status=SdkStatus.FILLED,
            quantity=2,
            quantity_scale=2,
            filled=2,
            filled_scale=2,
            limit_price=625.24,
            avg_fill_price=626.5,
            commission=None,
            charges=None,
        )
    ]
    orig_p = t_nofee.place_order

    def _p_nofee(order: Any) -> int:
        oid = orig_p(order)
        if oid == 7002:
            assert t_nofee.positions is not None
            t_nofee.positions.append(
                NS(
                    contract=NS(symbol="QQQ"),
                    quantity=2,
                    position_scale=2,
                    position_qty=0.02,
                    salable_qty=0.02,
                    average_cost=626.6,
                    market_value=12.53,
                )
            )
        elif oid == 7003:
            assert t_nofee.positions is not None
            t_nofee.positions = [p for p in t_nofee.positions if p.contract.symbol != "QQQ"]
        return oid

    t_nofee.place_order = _p_nofee  # type: ignore[method-assign]
    res_nf = mod.run_fractional_smoke(
        _live_settings(),
        _make_cfg(mod, tmp_path / "nofee", auth_token="TOKEN-NOFEE-0001"),
        engine=NS(),
        trade_client=t_nofee,
        quote_client=FakeSmokeQuote(),
        account=LIVE_ACCOUNT,
        now=lambda: NOW_OK,
        sleep=lambda _s: None,
        hostname=PROD_HOST,
        out=io.StringIO(),
    )
    assert res_nf.status == "completed_pending_fees"


def test_codex_recheck_edge_cases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """覆盖 Codex 复审补齐项：保证金币种、佣金上限、归属冲突、C3 中断、空索引与悬空 symlink。"""
    import os
    import signal

    from tigeropen.common.consts import OrderStatus as SdkStatus

    mod = _load_mod()
    monkeypatch.setattr(mod, "is_dev_machine", lambda: False)

    # 1) 非 USD margin_currency / max_commission 超限 → 拒绝
    t_prev = FakeSmokeTrade()
    bad_margin_ccy = _real_preview_ok()
    bad_margin_ccy["margin_currency"] = "HKD"
    t_prev.preview_response = bad_margin_ccy
    with pytest.raises(mod.SmokeGuardError, match="保证金币种非 USD"):
        mod.verify_broker_preview(t_prev, NS(), D("25"))

    bad_comm = _real_preview_ok()
    bad_comm["max_commission"] = 6.0
    t_prev.preview_response = bad_comm
    with pytest.raises(mod.SmokeGuardError, match="最高佣金"):
        mod.verify_broker_preview(t_prev, NS(), D("25"))

    # 2) 空索引 {} 与悬空 symlink → 拒绝静默放行
    idx_dir = tmp_path / "idx_guard"
    store = mod.SmokeStateStore(idx_dir, LIVE_ACCOUNT, TRADE_DAY)
    store._index_path.write_text("{}", encoding="utf-8")
    with pytest.raises(mod.SmokeGuardError, match="缺少必要字段"):
        store.load_index()

    dangling = idx_dir / "dangling.json"
    dangling.symlink_to(idx_dir / "nonexistent.json")
    store.save_index(
        {"used_token_hashes": [], "unresolved_file": str(dangling), "closed_dates": []}
    )
    with pytest.raises(mod.SmokeGuardError, match="符号链接"):
        store.check_no_unresolved_or_closed_today(TRADE_DAY)

    # 3) C2 首次归属正确 -> 发起撤单 -> 第二次轮询出现归属冲突 -> finally 绝不再二次撤单
    monkeypatch.setattr(mod, "read_db_precheck", lambda engine, d: _ok_db_snapshot(mod))
    cid_c2 = make_client_order_id(TRADE_DAY, "smokec", "QQQ", Side.BUY, 1)
    t_late_conflict = FakeSmokeTrade()
    t_late_conflict.order_polls[7001] = [
        _sdk_order(
            order_id=7001,
            cid=cid_c2,
            action="BUY",
            raw_status=SdkStatus.HELD,
            quantity=1,
            quantity_scale=2,
            filled=0,
            filled_scale=0,
            limit_price=563.85,
            avg_fill_price=0,
        ),
        _sdk_order(
            order_id=7001,
            cid="2026-12-18-combo-SPY-BUY-1",
            action="BUY",
            raw_status=SdkStatus.HELD,
            quantity=1,
            quantity_scale=0,
            filled=0,
            filled_scale=0,
            limit_price=500.0,
            avg_fill_price=0,
            symbol="SPY",
        ),
    ]
    with pytest.raises(mod.SmokeGuardError, match="订单归属冲突"):
        mod.run_fractional_smoke(
            _live_settings(),
            _make_cfg(mod, tmp_path / "late_conflict", auth_token="TOKEN-LATECONF-01"),
            engine=NS(),
            trade_client=t_late_conflict,
            quote_client=FakeSmokeQuote(),
            account=LIVE_ACCOUNT,
            now=lambda: NOW_OK,
            sleep=lambda _s: None,
            hostname=PROD_HOST,
        )
    # 仅 C2 首次归属确认后撤了一次，第二次轮询归属冲突后 finally 绝不再次撤单
    assert t_late_conflict.cancelled == [7001]

    # 4) C3 轮询确认归属后收到 SIGINT -> finally 必须对 C3 执行撤单并轮询终态
    cid_c3 = make_client_order_id(TRADE_DAY, "smokec", "QQQ", Side.BUY, 2)
    t_sig = FakeSmokeTrade()
    t_sig.order_polls[7001] = [
        _sdk_order(
            order_id=7001,
            cid=cid_c2,
            action="BUY",
            raw_status=SdkStatus.CANCELLED,
            quantity=1,
            quantity_scale=2,
            filled=0,
            filled_scale=0,
            limit_price=563.85,
            avg_fill_price=0,
        )
    ]
    t_sig.order_polls[7002] = [
        _sdk_order(
            order_id=7002,
            cid=cid_c3,
            action="BUY",
            raw_status=SdkStatus.HELD,
            quantity=2,
            quantity_scale=2,
            filled=0,
            filled_scale=0,
            limit_price=627.76,
            avg_fill_price=0,
        ),
        _sdk_order(
            order_id=7002,
            cid=cid_c3,
            action="BUY",
            raw_status=SdkStatus.CANCELLED,
            quantity=2,
            quantity_scale=2,
            filled=0,
            filled_scale=0,
            limit_price=627.76,
            avg_fill_price=0,
        ),
    ]
    orig_get_order = t_sig.get_order
    sig_sent = False

    def _get_order_with_sig(id: int, show_charges: bool = False) -> Any:
        nonlocal sig_sent
        res = orig_get_order(id, show_charges=show_charges)
        if id == 7002 and not sig_sent:
            sig_sent = True
            os.kill(os.getpid(), signal.SIGINT)
        return res

    t_sig.get_order = _get_order_with_sig  # type: ignore[method-assign]
    with pytest.raises(mod.SmokeGuardError, match="中断信号"):
        mod.run_fractional_smoke(
            _live_settings(),
            _make_cfg(mod, tmp_path / "sig_c3", auth_token="TOKEN-SIGC3-0001"),
            engine=NS(),
            trade_client=t_sig,
            quote_client=FakeSmokeQuote(),
            account=LIVE_ACCOUNT,
            now=lambda: NOW_OK,
            sleep=lambda _s: None,
            hostname=PROD_HOST,
        )
    assert 7002 in t_sig.cancelled

    # 5) C3 提交前最后时刻数据库开关被外部改为 true -> 阻断 C3 提交
    calls = {"n": 0}

    def _flip_flag(engine: Any, d: date) -> Any:
        calls["n"] += 1
        # 第 1 次 C1，2-3 次 C2，4 次 C3 预览前；第 5 次（C3 提交前最后复检）翻为 true
        return _ok_db_snapshot(mod, live_flag="true" if calls["n"] >= 5 else "false")

    monkeypatch.setattr(mod, "read_db_precheck", _flip_flag)
    t_flip = FakeSmokeTrade()
    t_flip.order_polls[7001] = [
        _sdk_order(
            order_id=7001,
            cid=cid_c2,
            action="BUY",
            raw_status=SdkStatus.CANCELLED,
            quantity=1,
            quantity_scale=2,
            filled=0,
            filled_scale=0,
            limit_price=563.85,
            avg_fill_price=0,
        )
    ]
    flip_dir = tmp_path / "flip_flag"
    with pytest.raises(mod.SmokeGuardError, match="trading_enabled:live"):
        mod.run_fractional_smoke(
            _live_settings(),
            _make_cfg(mod, flip_dir, auth_token="TOKEN-FLIP-00001"),
            engine=NS(),
            trade_client=t_flip,
            quote_client=FakeSmokeQuote(),
            account=LIVE_ACCOUNT,
            now=lambda: NOW_OK,
            sleep=lambda _s: None,
            hostname=PROD_HOST,
        )
    assert len(t_flip.placed) == 1  # 只提交了 C2，C3 在最后复检被拦截
    flip_store = mod.SmokeStateStore(flip_dir, LIVE_ACCOUNT, TRADE_DAY)
    flip_saved = flip_store.load_state()
    assert flip_saved is not None
    assert flip_saved["orders"]["c3_buy"]["state"] == "ABORTED_BEFORE_SUBMIT"


def test_codex_final_regression_coverage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """补齐 account=None、非 0700 权限纠正、归属冲突+写盘失败不撤单、序列化篡改与最低金额边界。"""
    import os
    import stat

    from tigeropen.common.consts import OrderStatus as SdkStatus
    from tigeropen.trade.request.model import PlaceModifyOrderParams

    mod = _load_mod()
    monkeypatch.setattr(mod, "is_dev_machine", lambda: False)

    # 1) 非 0700 目录权限自动纠正为精确 0700
    loose_dir = tmp_path / "loose"
    loose_dir.mkdir(mode=0o755)
    os.chmod(loose_dir, 0o755)
    mod.SmokeStateStore(loose_dir, LIVE_ACCOUNT, TRADE_DAY)
    assert stat.S_IMODE(os.lstat(loose_dir).st_mode) == 0o700

    # 2) account=None 回执拒绝通过归属校验
    cid_c2 = make_client_order_id(TRADE_DAY, "smokec", "QQQ", Side.BUY, 1)
    req_c2 = OrderRequest(cid_c2, "QQQ", Side.BUY, D("0.0100"), OrderType.LIMIT, D("563.85"))
    raw_no_acct = _sdk_order(
        order_id=7001,
        cid=cid_c2,
        action="BUY",
        raw_status=SdkStatus.HELD,
        quantity=1,
        quantity_scale=2,
        filled=0,
        filled_scale=0,
        limit_price=563.85,
        avg_fill_price=0,
        account="",
    )
    raw_no_acct.account = None
    from quant.broker.tiger import TigerBroker

    b_tmp = TigerBroker(
        "live", LIVE_ACCOUNT, FakeSmokeTrade(), FakeSmokeQuote(), allow_fractional=True
    )
    with pytest.raises(mod.SmokeGuardError, match="订单归属冲突"):
        mod.verify_order_ownership(
            raw_order=raw_no_acct,
            st=b_tmp._to_status(raw_no_acct),
            expected_order_id="7001",
            expected_account=LIVE_ACCOUNT,
            req=req_c2,
        )

    # 3) 低于最低名义金额 ($1) 拦截 + 恰好 $1.00 放行 + 序列化 account/currency/limit_price 篡改拦截
    tiny_req = OrderRequest(cid_c2, "QQQ", Side.BUY, D("0.0010"), OrderType.LIMIT, D("500.00"))
    with pytest.raises(mod.SmokeGuardError, match="低于最低门槛"):
        mod.build_and_verify_sdk_order(LIVE_ACCOUNT, tiny_req, D("25"))

    exact_one_req = OrderRequest(cid_c2, "QQQ", Side.BUY, D("0.0020"), OrderType.LIMIT, D("500.00"))
    _, exact_wire = mod.build_and_verify_sdk_order(LIVE_ACCOUNT, exact_one_req, D("25"))
    assert D(exact_wire["notional_usd"]) == D("1.000000")

    orig_to_dict = PlaceModifyOrderParams.to_openapi_dict
    for field, bad_val in (
        ("account", "U00000000"),
        ("currency", "HKD"),
        ("limit_price", 600.0),
    ):

        def _tamper(self: Any, _f: str = field, _v: Any = bad_val) -> dict[str, Any]:
            d = dict(orig_to_dict(self))
            d[_f] = _v
            return d

        monkeypatch.setattr(PlaceModifyOrderParams, "to_openapi_dict", _tamper)
        with pytest.raises(mod.SmokeGuardError, match="最终序列化属性校验失败"):
            mod.build_and_verify_sdk_order(LIVE_ACCOUNT, req_c2, D("25"))
    monkeypatch.setattr(PlaceModifyOrderParams, "to_openapi_dict", orig_to_dict)

    # 4) 二次轮询归属冲突 + 写盘失败时，内存中已先置位 ownership_conflict，finally 绝不二次撤单
    monkeypatch.setattr(mod, "read_db_precheck", lambda engine, d: _ok_db_snapshot(mod))
    t_disk_err = FakeSmokeTrade()
    t_disk_err.order_polls[7001] = [
        _sdk_order(
            order_id=7001,
            cid=cid_c2,
            action="BUY",
            raw_status=SdkStatus.HELD,
            quantity=1,
            quantity_scale=2,
            filled=0,
            filled_scale=0,
            limit_price=563.85,
            avg_fill_price=0,
        ),
        _sdk_order(
            order_id=7001,
            cid="2026-12-18-combo-SPY-BUY-1",
            action="BUY",
            raw_status=SdkStatus.HELD,
            quantity=1,
            quantity_scale=0,
            filled=0,
            filled_scale=0,
            limit_price=500.0,
            avg_fill_price=0,
            symbol="SPY",
        ),
    ]
    orig_save = mod.SmokeStateStore.save_state
    disk_fail_triggered = False

    def _fail_on_second_receipt_save(self: Any, data: dict[str, Any]) -> None:
        nonlocal disk_fail_triggered
        c2_d = data.get("orders", {}).get("c2_cancel", {})
        # 独立按“第二份回执已进入记录”触发写盘失败，不依赖 ownership_conflict 置位
        if len(c2_d.get("receipts") or []) >= 2:
            disk_fail_triggered = True
            raise OSError("disk full")
        orig_save(self, data)

    monkeypatch.setattr(mod.SmokeStateStore, "save_state", _fail_on_second_receipt_save)
    with pytest.raises(mod.SmokeGuardError, match="订单归属冲突"):
        mod.run_fractional_smoke(
            _live_settings(),
            _make_cfg(mod, tmp_path / "disk_err", auth_token="TOKEN-DISKERR-01"),
            engine=NS(),
            trade_client=t_disk_err,
            quote_client=FakeSmokeQuote(),
            account=LIVE_ACCOUNT,
            now=lambda: NOW_OK,
            sleep=lambda _s: None,
            hostname=PROD_HOST,
        )
    assert disk_fail_triggered is True
    assert t_disk_err.cancelled == [7001]  # 冲突发生后即使写盘失败，finally 也未二次撤单
