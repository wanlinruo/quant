"""盘中与扩展时段行情（#93）：读 quotes 服务写入的 intraday_quotes，只读。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from quant.api.schemas import IntradayOut, IntradayPositionOut, IntradayQuoteOut
from quant.core.calendar import TradingCalendar
from quant.db.models import Fill, IntradayQuote, JobRun, PositionSnapshot
from quant.db.snapshots import latest_snapshot_date
from quant.market.session import SESSION_TEXT, SessionContext, session_context

STALE = timedelta(minutes=20)  # 全市场一轮约 12 分钟，额外预留新闻与日历请求
FIRST_ROUND = timedelta(minutes=15)
EXTENDED_FIRST_ROUND = timedelta(minutes=20)  # 免费扩展源延迟 15 分钟 + 轮询缓冲
EXTENDED_TRADE_MAX_AGE = timedelta(minutes=90)  # 含 15 分钟延迟与扩展时段稀疏成交容忍
MAX_FUTURE_SKEW = timedelta(minutes=2)

VIEW_ONLY = "Finnhub 盘中报价 · 仅供查看，交易用收盘日线"
EXTENDED_VIEW_ONLY = "Alpaca 扩展时段报价（延迟 15 分钟）· 仅供查看，交易用收盘日线"
EXTENDED = "扩展时段行情未接入，盘中估算已暂停；账户数据见快照日期"
HALF_DAY_GAP = "半日市盘后已结束，夜盘将于美东 20:00 开启；账户数据见快照日期"
NO_DB = "未配置数据库，盘中行情不可用"

_SESSION_SOURCE: dict[str, tuple[str, str]] = {
    "regular": ("finnhub", "Finnhub"),
    "pre": ("alpaca_dsip", "Alpaca (delayed SIP)"),
    "post": ("alpaca_dsip", "Alpaca (delayed SIP)"),
    "overnight": ("alpaca_overnight", "Alpaca (overnight)"),
}


def _now() -> datetime:
    return datetime.now(UTC)


def _positions(
    s: Session,
    mode: str,
    quotes: dict[str, IntradayQuote],
    since: datetime,
    now: datetime,
    cal: TradingCalendar,
    out: IntradayOut,
    *,
    ctx: SessionContext | None = None,
) -> None:
    """盘中/扩展时段费前估算；包含完全卖出部分。当天快照须经过对账，旧快照只接受参考收盘日。

    当日盈亏 = 现持股 × 现价 − 隔夜股数 × 参考收盘价 − 今日买入金额 + 今日卖出金额。
    """
    eff_ctx = ctx if ctx is not None else session_context(cal, now)
    snap_day = latest_snapshot_date(s, mode)
    out.snapshot_date = snap_day
    if snap_day is None:
        out.note += "；暂无持仓基础，无法估算（空仓账户以账户快照为准）"
        return
    if eff_ctx.pnl_trade_date is None or eff_ctx.ref_close_date is None:
        return
    if snap_day not in (eff_ctx.pnl_trade_date, eff_ctx.ref_close_date):
        out.note += "；持仓快照过旧，无法估算"
        return
    jobs = {
        r.job_name: r.status
        for r in s.scalars(
            select(JobRun).where(
                JobRun.mode == mode,
                JobRun.trade_date == eff_ctx.pnl_trade_date,
                JobRun.job_name.in_(("daily_execute", "daily_report")),
            )
        )
    }
    if any(status in ("running", "failed") for status in jobs.values()) or (
        snap_day == eff_ctx.pnl_trade_date and jobs.get("daily_report") != "success"
    ):
        out.note += "；交易或持仓对账尚未完成，暂不估算"
        return
    held = {
        p.symbol: Decimal(p.qty)
        for p in s.scalars(
            select(PositionSnapshot).where(
                PositionSnapshot.mode == mode,
                PositionSnapshot.snapshot_date == snap_day,
            )
        )
    }
    fill_since = eff_ctx.fill_start if eff_ctx.fill_start is not None else since
    traded: dict[str, list[tuple[Decimal, float]]] = {}
    for f in s.scalars(
        select(Fill).where(
            Fill.mode == mode,
            Fill.filled_at >= fill_since,
            Fill.filled_at <= now,
        )
    ):
        sign = 1 if f.side.upper() == "BUY" else -1
        traded.setdefault(f.symbol, []).append((sign * Decimal(f.qty), float(f.price)))

    is_regular = eff_ctx.session == "regular"
    trade_max_age = STALE if is_regular else EXTENDED_TRADE_MAX_AGE
    for sym in sorted(held.keys() | traded.keys()):
        fills = traded.get(sym, [])
        delta = sum((n for n, _ in fills), start=Decimal(0))
        qty = (
            held.get(sym, Decimal(0))
            if snap_day == eff_ctx.pnl_trade_date
            else held.get(sym, Decimal(0)) + delta
        )
        carried = qty - delta
        if qty < 0 or carried < 0:
            out.note += "；持仓与成交不一致，无法估算"
            out.positions = []
            return
        if qty == 0 and not fills:
            continue
        q = quotes.get(sym)
        stale = q is not None and (now - q.quote_time > trade_max_age or now - q.fetched_at > STALE)
        # 完全卖出的仓位持仓市值为 0，只要有参考收盘价即可算出已实现盈亏，不强求扩展时段最新成交
        if qty == 0:
            ref_pc = q.prev_close if q is not None else None
            if ref_pc is None and carried > 0:
                fallback_row = s.scalar(
                    select(IntradayQuote)
                    .where(
                        IntradayQuote.symbol == sym,
                        IntradayQuote.fetched_at >= fill_since,
                        IntradayQuote.prev_close.is_not(None),
                    )
                    .limit(1)
                )
                if fallback_row is not None:
                    ref_pc = fallback_row.prev_close
            if ref_pc is None and carried > 0:
                ref_snap = s.scalar(
                    select(PositionSnapshot)
                    .where(
                        PositionSnapshot.mode == mode,
                        PositionSnapshot.snapshot_date == eff_ctx.ref_close_date,
                        PositionSnapshot.symbol == sym,
                    )
                    .limit(1)
                )
                if ref_snap is not None and Decimal(ref_snap.qty) > 0:
                    ref_pc = float(Decimal(ref_snap.market_value) / Decimal(ref_snap.qty))
            pnl = None
            if carried == 0 or ref_pc is not None:
                base = float(carried) * (ref_pc or 0.0) + sum(float(n) * px for n, px in fills)
                pnl = -base
            else:
                out.missing_symbols.append(sym)
            out.positions.append(
                IntradayPositionOut(
                    symbol=sym,
                    qty=0.0,
                    price=q.price if q else None,
                    quote_time=q.quote_time if q else None,
                    stale=stale,
                    change_pct=q.change_pct if q else None,
                    day_pnl=pnl,
                    traded_today=True,
                )
            )
            continue
        if q is None:
            out.missing_symbols.append(sym)
        elif stale:
            out.stale_symbols.append(sym)
        pnl = None
        qty_f = float(qty)
        if q is not None and not stale and (q.prev_close is not None or carried == 0):
            base = float(carried) * (q.prev_close or 0.0) + sum(float(n) * px for n, px in fills)
            pnl = qty_f * q.price - base
        out.positions.append(
            IntradayPositionOut(
                symbol=sym,
                qty=qty_f,
                price=q.price if q else None,
                quote_time=q.quote_time if q else None,
                stale=stale,
                change_pct=q.change_pct if q else None,
                day_pnl=pnl,
                traded_today=bool(fills),
            )
        )
    out.complete = (
        not out.stale and bool(out.positions) and all(p.day_pnl is not None for p in out.positions)
    )
    if out.complete:
        out.day_pnl = sum(p.day_pnl or 0.0 for p in out.positions)
        out.market_value = sum(p.qty * (p.price or 0.0) for p in out.positions)
    elif out.positions:
        out.note += "；行情缺失或延迟，暂不汇总"


def intraday(s: Session | None, cal: TradingCalendar, mode: str | None = None) -> IntradayOut:
    now = _now()
    ctx = session_context(cal, now)
    out = IntradayOut(session=ctx.session, session_text=SESSION_TEXT[ctx.session], source="")
    if ctx.session == "closed":
        out.note = "休市，盘中估算已暂停；账户数据见快照日期"
        return out
    if ctx.session != "regular" and not ctx.provider_available:
        out.note = f"{out.session_text}：{HALF_DAY_GAP}"
        return out
    if s is None:
        out.note = NO_DB
        return out
    assert ctx.quote_start is not None
    db_source, display_source = _SESSION_SOURCE[ctx.session]
    rows = s.scalars(
        select(IntradayQuote)
        # 严格按当前时段预期数据源与时间窗口过滤，防止跨时段残留或过时报价混入
        .where(
            IntradayQuote.source == db_source,
            IntradayQuote.fetched_at >= ctx.quote_start,
            IntradayQuote.quote_time >= ctx.quote_start,
            IntradayQuote.quote_time <= now + MAX_FUTURE_SKEW,
        )
        .order_by(IntradayQuote.symbol)
    ).all()
    if ctx.session != "regular" and not rows:
        has_provider_history = (
            s.scalar(select(IntradayQuote.symbol).where(IntradayQuote.source == db_source).limit(1))
            is not None
        )
        if has_provider_history and now - ctx.quote_start < EXTENDED_FIRST_ROUND:
            out.source = display_source
            out.note = f"{out.session_text}：扩展时段首轮采集中（数据源延迟 15 分钟）"
            return out
        out.note = f"{out.session_text}：{EXTENDED}"
        return out

    out.source = display_source
    out.quotes = [
        IntradayQuoteOut(
            symbol=r.symbol,
            price=r.price,
            prev_close=r.prev_close,
            change_pct=r.change_pct,
            quote_time=r.quote_time,
        )
        for r in rows
    ]
    if rows:
        out.as_of = max(r.quote_time for r in rows)
        fetched = max(r.fetched_at for r in rows)
        out.stale = now - fetched > STALE
    elif now - ctx.quote_start < FIRST_ROUND:
        out.note = "开盘后首轮采集中"  # 不误报延迟
        return out
    else:
        out.stale = True
    base_note = (
        VIEW_ONLY if ctx.session == "regular" else f"{out.session_text}：{EXTENDED_VIEW_ONLY}"
    )
    out.note = base_note + ("；行情延迟，采集可能中断" if out.stale else "")
    if mode is not None:
        _positions(
            s,
            mode,
            {r.symbol: r for r in rows},
            ctx.fill_start or ctx.quote_start,
            now,
            cal,
            out,
            ctx=ctx,
        )
    return out
