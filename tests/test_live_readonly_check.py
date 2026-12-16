"""实盘纯只读自检脚本护栏与逻辑测试（#143）。"""

from __future__ import annotations

import ast
import importlib.util
import io
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any

import pandas as pd
import pytest

from quant.core.safety import OrderNotAllowedError
from quant.core.settings import Settings

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "live" / "tiger_readonly_check.py"


def _load_script() -> Any:
    spec = importlib.util.spec_from_file_location("tiger_readonly_check", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_readonly_script_static_guardrails() -> None:
    """静态 AST 护栏：只读自检脚本绝不得引用任何下单、撤单或数据库写入符号。"""
    source = SCRIPT.read_text(encoding="utf-8")
    tree = ast.parse(source)
    forbidden = {
        "place_order",
        "cancel_order",
        "OrderRequest",
        "Executor",
        "record_snapshot",
        "create_engine",
        "Session",
        "enable_trading",
        "halt_trading",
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
    assert found == set(), f"只读脚本包含禁止符号：{sorted(found)}"


def test_readonly_env_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_script()
    called = False

    def fail_make_clients(_s: Settings) -> Any:
        nonlocal called
        called = True
        raise AssertionError("环境被拒时不应调用 make_clients")

    monkeypatch.setattr(mod, "make_clients", fail_make_clients)

    # 1. 环境变量缺失或非 live 必须拒绝，且不调用 make_clients
    monkeypatch.setattr(mod, "is_dev_machine", lambda: False)
    monkeypatch.delenv("TRADING_MODE", raising=False)
    with pytest.raises(OrderNotAllowedError, match="TRADING_MODE"):
        mod.run_readonly_check(Settings(broker="tiger", TRADING_MODE="live"))
    assert not called

    monkeypatch.setenv("TRADING_MODE", "paper")
    with pytest.raises(OrderNotAllowedError, match="TRADING_MODE"):
        mod.run_readonly_check(Settings(broker="tiger"))
    assert not called

    # 2. 开发机拒绝且不调用 make_clients
    monkeypatch.setattr(mod, "is_dev_machine", lambda: True)
    monkeypatch.setenv("TRADING_MODE", "live")
    with pytest.raises(OrderNotAllowedError, match="开发机"):
        mod.run_readonly_check(Settings(broker="tiger"))
    assert not called

    # 3. 17 位模拟账号或空账号拒绝
    monkeypatch.setattr(mod, "is_dev_machine", lambda: False)
    with pytest.raises(OrderNotAllowedError, match="不是实盘账户"):
        mod.validate_live_readonly_env(Settings(broker="tiger"), "20261029000000001")
    with pytest.raises(OrderNotAllowedError, match="不是实盘账户"):
        mod.validate_live_readonly_env(Settings(broker="tiger"), "")
    with pytest.raises(OrderNotAllowedError, match="不是实盘账户"):
        mod.validate_live_readonly_env(Settings(broker="tiger"), None)


def test_run_readonly_check_masks_account_and_reads_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from quant.core import safety as safety_mod

    mod = _load_script()
    monkeypatch.setattr(mod, "is_dev_machine", lambda: False)
    monkeypatch.setattr(safety_mod, "is_dev_machine", lambda: False)
    monkeypatch.setenv("TRADING_MODE", "live")
    settings = Settings(broker="tiger", executor={"allow_fractional": True, "fractional_scale": 4})

    class FakeTrade:
        def get_prime_assets(self, base_currency: str = "USD") -> Any:
            seg = NS(
                cash_balance=1200.5,
                net_liquidation=3050.25,
                buying_power=1200.5,
                currency=base_currency,
            )
            return NS(segments={"S": seg})

        def get_positions(self, sec_type: Any) -> list[Any]:
            return [
                NS(
                    contract=NS(symbol="QQQ"),
                    quantity=35000,
                    position_scale=4,
                    position_qty=3.5,
                    salable_qty=3.5,
                    average_cost=500.0,
                    market_value=1849.75,
                )
            ]

        def get_contracts(self, symbols: list[str]) -> list[Any]:
            return [NS(symbol=s, support_fractional_share=True) for s in symbols]

        def get_open_orders(self, **kw: Any) -> list[Any]:
            return []

    class FakeQuote:
        def get_stock_delay_briefs(self, symbols: list[str]) -> pd.DataFrame:
            return pd.DataFrame(
                [{"symbol": s, "close": 528.5, "time": 1700000000000, "halted": 0} for s in symbols]
            )

    raw_account = "88991234"
    buf = io.StringIO()
    res = mod.run_readonly_check(
        settings,
        symbols=["SPY", "QQQ"],
        trade_client=FakeTrade(),
        quote_client=FakeQuote(),
        account=raw_account,
        out=buf,
    )
    text = buf.getvalue()
    assert raw_account not in text
    assert "***1234" in text
    assert res["account"] == "***1234"
    assert res["net_liquidation"] == Decimal("3050.25")
    assert res["positions"] == {"QQQ": Decimal("3.5")}
    assert res["fractional"] == {"SPY": "supported", "QQQ": "supported"}
    assert res["open_orders"] == 0
