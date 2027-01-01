"""美股交易时段（#93）：盘前 / 常规 / 盘后 / 夜盘 / 休市，按 XNYS（含半日市）。

- 盘前 04:00–开盘；常规 开盘–收盘；盘后 收盘–收盘后 4 小时（半日市为 13:00–17:00）。
- 夜盘：盘后结束（非交易日为 20:00）到次日 04:00，且次日为交易日
  （周日晚有；周五晚与节假日前一晚没有）。
- Alpaca 夜盘源（`feed=overnight`）固定为美东 20:00–次日 04:00（半日市 17:00–20:00 为空档）。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from quant.core.calendar import TradingCalendar

ET = ZoneInfo("America/New_York")
Session = Literal["pre", "regular", "post", "overnight", "closed"]
SESSION_TEXT: dict[str, str] = {
    "pre": "盘前",
    "regular": "盘中",
    "post": "盘后",
    "overnight": "夜盘",
    "closed": "休市",
}
PRE_OPEN = time(4, 0)
OVERNIGHT_OPEN = time(20, 0)
POST_HOURS = timedelta(hours=4)


@dataclass(frozen=True)
class SessionContext:
    """统一时段上下文：分离报价窗口、盈亏归属交易日与成交统计窗口。"""

    session: Session
    pnl_trade_date: date | None
    ref_close_date: date | None
    quote_start: datetime | None
    quote_end: datetime | None
    fill_start: datetime | None
    provider_available: bool = False


def _at(d: date, t: time) -> datetime:
    return datetime.combine(d, t, ET)


def us_session(cal: TradingCalendar, now: datetime) -> Session:
    et = now.astimezone(ET)
    d = et.date()
    if cal.is_trading_day(d):
        if et < _at(d, PRE_OPEN):
            return "overnight"  # 前一晚 20:00 起的夜盘延续到 04:00
        open_, close = cal.session_open(d), cal.session_close(d)
        if et < open_:
            return "pre"
        if et < close:
            return "regular"
        if et < close + POST_HOURS:
            return "post"
        night_start = close + POST_HOURS
    else:
        night_start = _at(d, OVERNIGHT_OPEN)
    if et >= night_start and cal.is_trading_day(d + timedelta(days=1)):
        return "overnight"
    return "closed"


def session_context(cal: TradingCalendar, now: datetime) -> SessionContext:
    """计算当前时刻的时段、盈亏归属交易日、参考收盘日与有效窗口。"""
    et = now.astimezone(ET)
    d = et.date()
    sess = us_session(cal, now)
    if sess == "closed":
        return SessionContext("closed", None, None, None, None, None, False)
    if sess == "regular":
        open_, close = cal.session_open(d), cal.session_close(d)
        return SessionContext(
            session="regular",
            pnl_trade_date=d,
            ref_close_date=cal.previous_trading_day(d),
            quote_start=open_,
            quote_end=close,
            # 统一从该交易日夜盘起点（前一晚 20:00 ET）起算成交，跨时段不丢单
            fill_start=_at(d - timedelta(days=1), OVERNIGHT_OPEN),
            provider_available=True,
        )
    if sess == "pre":
        start = _at(d, PRE_OPEN)
        open_ = cal.session_open(d)
        return SessionContext(
            session="pre",
            pnl_trade_date=d,
            ref_close_date=cal.previous_trading_day(d),
            quote_start=start,
            quote_end=open_,
            fill_start=_at(d - timedelta(days=1), OVERNIGHT_OPEN),
            provider_available=True,
        )
    if sess == "post":
        open_, close = cal.session_open(d), cal.session_close(d)
        return SessionContext(
            session="post",
            pnl_trade_date=d,
            ref_close_date=cal.previous_trading_day(d),
            quote_start=close,
            quote_end=close + POST_HOURS,
            fill_start=_at(d - timedelta(days=1), OVERNIGHT_OPEN),
            provider_available=True,
        )
    # overnight：跨午夜时（晚 20:00 与次日 01:00）必须归属同一个下一交易日
    if cal.is_trading_day(d) and et < _at(d, PRE_OPEN):
        target = d
        start = _at(d - timedelta(days=1), OVERNIGHT_OPEN)
        end = _at(d, PRE_OPEN)
        available = True
    else:
        target = d + timedelta(days=1)
        start = _at(d, OVERNIGHT_OPEN)
        end = _at(target, PRE_OPEN)
        # 半日市盘后 17:00 结束，Alpaca 夜盘 20:00 才开盘
        available = et >= start
    return SessionContext(
        session="overnight",
        pnl_trade_date=target,
        ref_close_date=cal.previous_trading_day(target),
        quote_start=start,
        quote_end=end,
        fill_start=start,
        provider_available=available,
    )
