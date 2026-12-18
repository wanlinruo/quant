"""TigerBroker：封装 tigeropen（PROJECT_PLAN 6.1）。模拟账户与实盘账户只是配置不同。

安全（必须遵守）：
- 构造时与每次下单前都调用 check_order_allowed：paper 只允许模拟账户，live 只允许实盘账户
  且不能在开发机上运行，sim 模式拒绝一切下单。
- 账户号只以脱敏形式出现在日志、异常信息中；SDK 异常信息中的账户号会被替换。
- tigeropen 类型只出现在本模块，对外只返回 quant.core.models 中的领域模型。

行为约定（依据官方文档 https://docs.itigerup.com/docs/place-order ）：
- 只在常规交易时段下单：显式设置 outside_rth=False（SDK 默认允许盘前盘后）。
- 限价单当日有效（DAY）；美股价格 ≥ 1 美元时限价精度为 0.01，否则拒绝提交。
- client_order_id 写入 user_mark（查询时返回）；对应关系仍以本地数据库 orders 表为准。
- 报价默认用免费延迟行情（issue #3 方案 3），没有买卖价；可配置为实时行情。
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from quant.broker.base import Broker
from quant.core.models import (
    MAX_SHARE_SCALE,
    AccountSnapshot,
    FractionalSupport,
    OrderRequest,
    OrderState,
    OrderStatus,
    OrderType,
    Position,
    Quote,
    Side,
    check_shares,
    format_qty,
)
from quant.core.safety import (
    OrderNotAllowedError,
    check_order_allowed,
    is_paper_account,
    mask_account,
)
from quant.core.settings import Settings, TradingMode

log = logging.getLogger(__name__)

QuoteSource = Literal["delayed", "realtime"]
_SCALE_FACTOR = 10**MAX_SHARE_SCALE
_POS_TOL = Decimal("1e-7")

# 券商状态 → 领域状态；PENDING_CANCEL 仍视为未完成
_STATE = {
    "PENDING_NEW": OrderState.SUBMITTED,
    "NEW": OrderState.SUBMITTED,
    "HELD": OrderState.SUBMITTED,
    "PENDING_CANCEL": OrderState.SUBMITTED,
    "PARTIALLY_FILLED": OrderState.PARTIALLY_FILLED,
    "FILLED": OrderState.FILLED,
    "CANCELLED": OrderState.CANCELLED,
    "REJECTED": OrderState.REJECTED,
    "EXPIRED": OrderState.EXPIRED,
}
_CENT = Decimal("0.01")
_BATCH_SIZE = 20  # 老虎合约与行情批量接口单次请求上限保护（#143）


def _matches_us_stock(contract: Any, symbol: str) -> bool:
    return (
        getattr(contract, "symbol", None) == symbol
        and getattr(contract, "market", None) == "US"
        and getattr(contract, "currency", None) == "USD"
        and getattr(contract, "sec_type", None) == "STK"
    )


def _chunks(symbols: list[str], size: int = _BATCH_SIZE) -> list[list[str]]:
    """去重保序后按每批最多 size 个代码切分。"""
    unique = list(dict.fromkeys(symbols))
    return [unique[i : i + size] for i in range(0, len(unique), size)]


class BrokerError(RuntimeError):
    """券商接口调用失败（信息已脱敏）。"""


def _dec(x: Any) -> Decimal:
    return Decimal(str(x))


def _encode_qty(qty: Decimal) -> tuple[int, int | None]:
    """将精确 Decimal 股数编码为老虎 (total_quantity, total_quantity_scale)。

    - 整股返回 (int(qty), None)，不传 total_quantity_scale，与既有协议完全一致。
    - 碎股以定点整数 10^5 放大后去尾零，不依赖全局 Decimal context。
    """
    q = check_shares("qty", qty, positive=True)
    if q == q.to_integral_value():
        return int(q), None
    units = int(q * _SCALE_FACTOR)
    scale = MAX_SHARE_SCALE
    while scale > 0 and units % 10 == 0:
        units //= 10
        scale -= 1
    if units <= 0 or not 1 <= scale <= MAX_SHARE_SCALE:
        raise ValueError(f"非法碎股编码：{qty}")
    if Decimal(units) * (Decimal(10) ** -scale) != q:
        raise ValueError(f"碎股编码不精确：{qty} -> ({units}, {scale})")
    return units, scale


def _parse_scale(scale: Any, field: str) -> int:
    """严格解析老虎 scale 字段：仅接受整数（拒绝 bool、1.9 等截断），范围 0..MAX_SHARE_SCALE。"""
    if scale in (None, ""):
        return 0
    if isinstance(scale, bool):
        raise BrokerError(f"老虎 {field} scale 非法：{scale!r}")
    if isinstance(scale, int):
        s = scale
    else:
        try:
            d = Decimal(str(scale))
        except InvalidOperation as e:
            raise BrokerError(f"老虎 {field} scale 非法：{scale!r}") from e
        if not d.is_finite() or d != d.to_integral_value():
            raise BrokerError(f"老虎 {field} scale 必须为整数：{scale!r}")
        s = int(d)
    if not 0 <= s <= MAX_SHARE_SCALE:
        raise BrokerError(f"老虎 {field} scale 超出支持范围（0..{MAX_SHARE_SCALE}）：{s}")
    return s


def _decode_scaled(raw: Any, scale: Any, field: str) -> Decimal:
    """按老虎 (整数值, scale) 独立解码为精确 Decimal，校验 0 <= scale <= MAX_SHARE_SCALE。"""
    if raw in (None, ""):
        return Decimal(0)
    s = _parse_scale(scale, field)
    try:
        base = Decimal(str(raw))
    except InvalidOperation as e:
        raise BrokerError(f"老虎 {field} 数量非法：{raw!r}") from e
    val = base if s == 0 else base * (Decimal(10) ** -s)
    try:
        return check_shares(field, val)
    except (TypeError, ValueError) as e:
        raise BrokerError(f"老虎 {field} 解码非法（raw={raw!r}, scale={scale!r}）：{e}") from e


def _decode_direct_qty(raw: Any, field: str) -> Decimal:
    """解码已是实际股数的字段（如 position_qty、salable_qty，不乘 10^-scale）。"""
    try:
        val = Decimal(str(raw))
    except InvalidOperation as e:
        raise BrokerError(f"老虎 {field} 数量非法：{raw!r}") from e
    try:
        return check_shares(field, val)
    except (TypeError, ValueError) as e:
        raise BrokerError(f"老虎 {field} 非法（{raw!r}）：{e}") from e


def _ms_to_dt(ms: Any) -> datetime:
    if ms in (None, "", 0):
        return datetime.now(UTC)
    return datetime.fromtimestamp(int(ms) / 1000, tz=UTC)


def _status_name(status: Any) -> str:
    return str(getattr(status, "name", status))


def _resolve_order_state(order_id: Any, raw_name: str, qty: Decimal, filled: Decimal) -> OrderState:
    """结合归一化后的 qty/filled 校验并推导领域订单状态（#151）。

    绕过 tigeropen Order.status 在 quantity_scale != filled_scale 时的 remaining 误算，
    并对状态与成交数量之间的矛盾采取 fail-closed（抛 BrokerError）。
    """
    state = _STATE.get(raw_name)
    if state is None:
        raise BrokerError(f"未知订单状态 {raw_name}（订单 {order_id}）")
    if raw_name == "HELD" and 0 < filled < qty:
        state = OrderState.PARTIALLY_FILLED

    inconsistent = (
        (state is OrderState.FILLED and filled != qty)
        or (state is OrderState.PARTIALLY_FILLED and not (0 < filled < qty))
        or (raw_name in ("PENDING_NEW", "NEW", "REJECTED") and filled > 0)
        or (raw_name in ("HELD", "PENDING_CANCEL", "CANCELLED", "EXPIRED") and filled == qty)
    )
    if inconsistent:
        raise BrokerError(
            f"订单 {order_id} 状态与成交数量不一致：status={raw_name} "
            f"qty={format_qty(qty)} filled={format_qty(filled)}"
        )
    return state


def make_clients(settings: Settings) -> tuple[Any, Any, str]:
    """按配置创建 (TradeClient, QuoteClient, account)；配置文件必须为 600 权限。"""
    from tigeropen.quote.quote_client import QuoteClient
    from tigeropen.tiger_open_config import TigerOpenClientConfig
    from tigeropen.trade.trade_client import TradeClient

    props_dir = settings.tiger_props_file().parent
    cfg = TigerOpenClientConfig(props_path=str(props_dir) + "/")
    return TradeClient(cfg), QuoteClient(cfg), str(cfg.account)


class TigerBroker(Broker):
    def __init__(
        self,
        trading_mode: TradingMode,
        account: str,
        trade_client: Any,
        quote_client: Any,
        quote_source: QuoteSource = "delayed",
        *,
        allow_fractional: bool = False,
    ) -> None:
        # 构造时就检查一次：模式与账户类型不匹配直接拒绝
        check_order_allowed(trading_mode, "tiger", account)
        if trading_mode == "paper" and allow_fractional:
            raise OrderNotAllowedError("TRADING_MODE=paper 模拟账户不支持碎股")
        self._mode = trading_mode
        self._account = account
        self._trade = trade_client
        self._quote = quote_client
        self._quote_source = quote_source
        self._allow_fractional = allow_fractional
        log.info(
            "TigerBroker 就绪：mode=%s account=%s（%s）quotes=%s fractional=%s",
            trading_mode,
            mask_account(account),
            "模拟" if is_paper_account(account) else "实盘",
            quote_source,
            allow_fractional,
        )

    @classmethod
    def from_settings(
        cls, settings: Settings, quote_source: QuoteSource = "delayed"
    ) -> TigerBroker:
        trade, quote, account = make_clients(settings)
        return cls(
            settings.trading_mode,
            account,
            trade,
            quote,
            quote_source,
            allow_fractional=settings.executor.allow_fractional,
        )

    @property
    def masked_account(self) -> str:
        return mask_account(self._account)

    def _call(self, what: str, fn: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except Exception as e:
            msg = f"{type(e).__name__}: {e}".replace(self._account, self.masked_account)
            raise BrokerError(f"老虎 {what} 失败：{msg}") from None

    # ---- 账户与持仓 ----

    def get_account(self) -> AccountSnapshot:
        assets = self._call("查询资产", self._trade.get_prime_assets, base_currency="USD")
        seg = assets.segments["S"]
        return AccountSnapshot(
            cash=_dec(seg.cash_balance),
            net_liquidation=_dec(seg.net_liquidation),
            buying_power=_dec(seg.buying_power),
            timestamp=datetime.now(UTC),
            currency=str(seg.currency or "USD"),
        )

    def get_positions(self) -> dict[str, Position]:
        from tigeropen.common.consts import SecurityType

        raw = self._call("查询持仓", self._trade.get_positions, sec_type=SecurityType.STK) or []
        out: dict[str, Position] = {}
        for p in raw:
            symbol = p.contract.symbol
            raw_qty = getattr(p, "quantity", None)
            pos_qty = getattr(p, "position_qty", None)
            scale = _parse_scale(getattr(p, "position_scale", None), f"持仓 {symbol}")

            if scale != 0:
                if raw_qty is None:
                    raise BrokerError(f"{symbol} 持仓缺少 quantity（position_scale={scale}）")
                if Decimal(str(raw_qty)) < 0:
                    raise BrokerError(f"{symbol} 出现空头持仓 {raw_qty}，本系统不做空，请人工检查")
                qty = _decode_scaled(raw_qty, scale, f"持仓 {symbol}")
                # SDK Position.__init__ 中 position_qty 默认回退为 quantity；仅当两者不同才交叉校验
                if pos_qty is not None and Decimal(str(pos_qty)) != Decimal(str(raw_qty)):
                    direct = _decode_direct_qty(pos_qty, f"持仓 position_qty {symbol}")
                    if abs(direct - qty) > _POS_TOL:
                        raise BrokerError(
                            f"{symbol} 持仓数量不一致：position_qty={direct} vs "
                            f"quantity*10^-scale={qty}"
                        )
            else:
                chosen = pos_qty if pos_qty is not None else raw_qty
                if chosen is None:
                    raise BrokerError(f"{symbol} 持仓缺少数量字段")
                if Decimal(str(chosen)) < 0:
                    raise BrokerError(f"{symbol} 出现空头持仓 {chosen}，本系统不做空，请人工检查")
                qty = _decode_direct_qty(chosen, f"持仓 {symbol}")

            if qty == 0:
                continue

            raw_salable = getattr(p, "salable_qty", None)
            salable: Decimal | None = None
            if raw_salable is not None:
                salable = _decode_direct_qty(raw_salable, f"可卖数量 {symbol}")
                if salable > qty:
                    raise BrokerError(
                        f"{symbol} 可卖数量 {format_qty(salable)} 超过持仓 {format_qty(qty)}"
                    )

            out[symbol] = Position(
                symbol=symbol,
                qty=qty,
                avg_cost=_dec(p.average_cost),
                market_value=_dec(p.market_value),
                salable_qty=salable,
            )
        return out

    def fractional_support(self, symbols: list[str]) -> dict[str, FractionalSupport]:
        from tigeropen.common.consts import Currency, SecurityType

        if not symbols:
            return {}
        by_sym: dict[str | None, Any] = {}
        for batch in _chunks(symbols):
            contracts = self._call("查询合约碎股能力", self._trade.get_contracts, batch)
            if contracts is None:
                raise BrokerError("老虎查询合约返回 None，无法确认碎股支持能力")
            for c in contracts:
                by_sym[getattr(c, "symbol", None)] = c
        out: dict[str, FractionalSupport] = {}
        for s in dict.fromkeys(symbols):
            c = by_sym.get(s)
            flag = getattr(c, "support_fractional_share", None)
            # #147：批量合约可能缺少碎股标记，仅对已匹配的美股补查单份合约。
            if flag is None and _matches_us_stock(c, s):
                detail = self._call(
                    "查询单份合约碎股能力",
                    self._trade.get_contract,
                    s,
                    sec_type=SecurityType.STK,
                    currency=Currency.USD,
                )
                if _matches_us_stock(detail, s):
                    flag = getattr(detail, "support_fractional_share", None)
            if flag is True:
                out[s] = FractionalSupport.SUPPORTED
            elif flag is False:
                out[s] = FractionalSupport.UNSUPPORTED
            else:
                out[s] = FractionalSupport.UNKNOWN
        return out

    # ---- 报价 ----

    def get_quotes(self, symbols: list[str]) -> dict[str, Quote]:
        if not symbols:
            return {}
        out: dict[str, Quote] = {}
        if self._quote_source == "realtime":
            for batch in _chunks(symbols):
                df = self._call("查询实时行情", self._quote.get_stock_briefs, batch)
                if df is None or df.empty:
                    continue
                for _, r in df.iterrows():
                    bid, ask = r.get("bid_price"), r.get("ask_price")
                    out[r["symbol"]] = Quote(
                        symbol=r["symbol"],
                        last=_dec(r["latest_price"]),
                        timestamp=_ms_to_dt(r.get("latest_time")),
                        bid=_dec(bid) if bid and bid > 0 else None,
                        ask=_dec(ask) if ask and ask > 0 else None,
                    )
            return out
        for batch in _chunks(symbols):
            df = self._call("查询延迟行情", self._quote.get_stock_delay_briefs, batch)
            if df is None or df.empty:
                continue
            for _, r in df.iterrows():
                if r.get("close") and r["close"] > 0 and not r.get("halted"):
                    out[r["symbol"]] = Quote(
                        symbol=r["symbol"],
                        last=_dec(r["close"]),
                        timestamp=_ms_to_dt(r.get("time")),
                        delayed=True,
                    )
        return out

    # ---- 订单 ----

    def place_order(self, req: OrderRequest) -> str:
        from tigeropen.common.util.contract_utils import stock_contract
        from tigeropen.common.util.order_utils import limit_order, market_order

        # 每次下单前再次检查交易模式与账户类型
        check_order_allowed(self._mode, "tiger", self._account)
        scaled_qty, qty_scale = _encode_qty(req.qty)
        if qty_scale is not None and (not self._allow_fractional or self._mode == "paper"):
            raise ValueError(
                f"当前配置不允许提交碎股订单（mode={self._mode}, "
                f"allow_fractional={self._allow_fractional}）：{format_qty(req.qty)} 股"
            )
        contract = stock_contract(symbol=req.symbol, currency="USD")
        action = "BUY" if req.side is Side.BUY else "SELL"
        if req.order_type is OrderType.LIMIT:
            assert req.limit_price is not None
            if req.limit_price >= 1 and req.limit_price != req.limit_price.quantize(_CENT):
                raise ValueError(f"限价 {req.limit_price} 精度超过 0.01，老虎会拒单")
            order = limit_order(
                account=self._account,
                contract=contract,
                action=action,
                quantity=scaled_qty,
                limit_price=float(req.limit_price),
                time_in_force="DAY",
            )
        else:
            order = market_order(
                account=self._account,
                contract=contract,
                action=action,
                quantity=scaled_qty,
                time_in_force="DAY",
            )
        if qty_scale is not None:
            order.quantity_scale = qty_scale
        order.outside_rth = False  # 只在常规时段成交
        order.user_mark = req.client_order_id
        order_id = self._call("下单", self._trade.place_order, order)
        if not order_id:
            raise BrokerError(f"老虎下单未返回订单号：{req.client_order_id}")
        log.info(
            "已提交订单 %s：%s %s %s %s @ %s（account %s）",
            order_id,
            req.client_order_id,
            action,
            format_qty(req.qty),
            req.symbol,
            req.limit_price if req.limit_price is not None else "MKT",
            self.masked_account,
        )
        return str(order_id)

    def cancel_order(self, order_id: str) -> None:
        self._call("撤单", self._trade.cancel_order, id=int(order_id))
        log.info("已请求撤单 %s", order_id)

    def _to_status(self, o: Any) -> OrderStatus:
        qty = _decode_scaled(
            o.quantity, getattr(o, "quantity_scale", None), f"订单 {o.id} quantity"
        )
        if getattr(o, "filled", None) in (None, ""):
            raise BrokerError(f"订单 {o.id} 缺少成交数量 filled")
        filled = _decode_scaled(o.filled, getattr(o, "filled_scale", None), f"订单 {o.id} filled")
        if qty <= 0 or filled > qty:
            raise BrokerError(
                f"订单 {o.id} 回报数量异常：qty={format_qty(qty)} filled={format_qty(filled)}"
            )
        # #151：优先读取 SDK 原始 _status，避免 Order.status 在不同 scale 下把部分成交误判为 FILLED
        raw_status = getattr(o, "_status", None)
        name = _status_name(raw_status if raw_status is not None else o.status)
        state = _resolve_order_state(o.id, name, qty, filled)
        avg = _dec(o.avg_fill_price) if o.avg_fill_price else None
        avg_valid = avg if avg and avg > 0 else None
        if state.is_terminal and filled > 0 and avg_valid is None:
            raise BrokerError(
                f"订单 {o.id} 已成交 {format_qty(filled)}（{name}）但缺少有效成交均价"
            )
        limit = _dec(o.limit_price) if o.limit_price else None
        updated = getattr(o, "update_time", None) or o.trade_time or o.order_time
        fee = getattr(o, "commission", None)
        fee_dec = _dec(fee) if fee not in (None, "") else None
        return OrderStatus(
            order_id=str(o.id),
            client_order_id=getattr(o, "user_mark", None) or None,
            symbol=o.contract.symbol,
            side=Side.BUY if str(o.action).upper() == "BUY" else Side.SELL,
            qty=qty,
            filled_qty=filled,
            state=state,
            updated_at=_ms_to_dt(updated),
            limit_price=limit,
            avg_fill_price=avg_valid,
            reason=str(o.reason or ""),
            commission=abs(fee_dec) if fee_dec is not None and fee_dec.is_finite() else None,
        )

    def get_order(self, order_id: str) -> OrderStatus:
        o = self._call("查询订单", self._trade.get_order, id=int(order_id))
        if o is None:
            raise BrokerError(f"订单不存在：{order_id}")
        return self._to_status(o)

    def get_open_orders(self) -> list[OrderStatus]:
        from tigeropen.common.consts import Market, SecurityType

        raw = self._call(
            "查询未完成订单",
            self._trade.get_open_orders,
            sec_type=SecurityType.STK,
            market=Market.US,
        )
        if raw is None:
            raise BrokerError("老虎查询未完成订单返回 None，无法确认无活动订单")
        return [self._to_status(o) for o in raw]
