"""老虎实盘通道纯只读自检脚本（#143）。

严格纯只读：
- 仅查询实盘账户资产、持仓、延迟报价、碎股合约能力与未完成挂单；
- 不连接也不写入数据库（建立初始基准请人工运行独立的 `quant baseline` CLI）；
- 代码中不导入也不调用任何下单/撤单或执行器路径；
- 强制校验 TRADING_MODE=live、非开发机（非 Mac）、实盘账户号（非 17 位模拟账号），
  并只打印脱敏账号。

用法（仅在服务器 scheduler-live 容器内）：
    TRADING_MODE=live uv run python scripts/live/tiger_readonly_check.py
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from typing import Any, TextIO

from quant.broker.tiger import TigerBroker, make_clients
from quant.core.models import format_qty
from quant.core.safety import OrderNotAllowedError, is_paper_account, mask_account
from quant.core.settings import Settings, is_dev_machine, load_settings

DEFAULT_SYMBOLS: tuple[str, ...] = ("SPY", "QQQ")


def validate_live_readonly_env(settings: Settings, account: str | None) -> None:
    """只读自检环境守卫：仅允许在非开发机、环境变量显式 TRADING_MODE=live 且为实盘账号时运行。"""
    raw_mode = os.environ.get("TRADING_MODE", "").strip()
    if raw_mode != "live":
        raise OrderNotAllowedError(f"环境变量 TRADING_MODE 必须显式为 'live'，当前为 {raw_mode!r}")
    if settings.trading_mode != "live":
        raise OrderNotAllowedError(f"只允许 TRADING_MODE=live，当前为 {settings.trading_mode!r}")
    if is_dev_machine():
        raise OrderNotAllowedError("开发机禁止运行实盘通道自检")
    masked = mask_account(account)
    if not account or is_paper_account(account):
        raise OrderNotAllowedError(f"账户 {masked} 不是实盘账户，拒绝执行实盘自检")


def run_readonly_check(
    settings: Settings,
    *,
    symbols: Sequence[str] = DEFAULT_SYMBOLS,
    trade_client: Any = None,
    quote_client: Any = None,
    account: str | None = None,
    out: TextIO | None = None,
) -> dict[str, Any]:
    """执行纯只读通道检查并返回摘要（供 CLI 输出与单元测试断言）。"""
    stream = out or sys.stdout
    # 在读取私钥/建立券商连接前，先校验环境与模式（Codex P1）
    raw_mode = os.environ.get("TRADING_MODE", "").strip()
    if raw_mode != "live" or settings.trading_mode != "live" or is_dev_machine():
        validate_live_readonly_env(settings, account)
    if trade_client is None or quote_client is None or account is None:
        trade_client, quote_client, account = make_clients(settings)
    validate_live_readonly_env(settings, account)

    broker = TigerBroker(
        "live",
        account,
        trade_client,
        quote_client,
        quote_source="delayed",
        allow_fractional=settings.executor.allow_fractional,
    )
    acct = broker.get_account()
    positions = broker.get_positions()
    sym_list = list(symbols)
    quotes = broker.get_quotes(sym_list)
    fractional = broker.fractional_support(sym_list)
    open_orders = broker.get_open_orders()

    masked = broker.masked_account
    print(f"account: {masked} (live readonly)", file=stream)
    print(
        f"assets: NAV={acct.net_liquidation:,.2f} {acct.currency} "
        f"cash={acct.cash:,.2f} buying_power={acct.buying_power:,.2f}",
        file=stream,
    )
    if positions:
        pos_text = ", ".join(f"{s}={format_qty(p.qty)}" for s, p in sorted(positions.items()))
    else:
        pos_text = "无持仓"
    print(f"positions: {pos_text}", file=stream)
    for s in sym_list:
        q = quotes.get(s)
        q_text = f"{q.last} (delayed={q.delayed})" if q is not None else "unavailable"
        f_val = fractional.get(s)
        f_text = f_val.value if f_val is not None else "unknown"
        print(f"probe {s}: quote={q_text} fractional={f_text}", file=stream)
    print(f"open_orders: {len(open_orders)}", file=stream)

    return {
        "account": masked,
        "net_liquidation": acct.net_liquidation,
        "cash": acct.cash,
        "positions": {s: p.qty for s, p in positions.items()},
        "quotes": {s: q.last for s, q in quotes.items()},
        "fractional": {s: v.value for s, v in fractional.items()},
        "open_orders": len(open_orders),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="老虎实盘通道纯只读自检（不下单、不写库）")
    parser.add_argument(
        "--symbols",
        nargs="+",
        default=list(DEFAULT_SYMBOLS),
        help="探针报价与碎股能力查询代码（默认 SPY QQQ）",
    )
    args = parser.parse_args(argv)
    settings = load_settings()
    run_readonly_check(settings, symbols=args.symbols)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
