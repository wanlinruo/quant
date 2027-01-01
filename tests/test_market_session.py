"""美股交易时段（#93）：盘前 / 常规 / 盘后 / 夜盘 / 休市，按 XNYS（含半日市）。"""

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from quant.core.calendar import get_calendar
from quant.market.session import session_context, us_session

ET = ZoneInfo("America/New_York")


@pytest.mark.parametrize(
    ("when", "expected"),
    [
        ((2026, 11, 2, 3, 59), "overnight"),  # 周一凌晨（周日 20:00 起的夜盘）
        ((2026, 11, 2, 4, 0), "pre"),
        ((2026, 11, 2, 9, 29), "pre"),
        ((2026, 11, 2, 9, 30), "regular"),
        ((2026, 11, 2, 15, 59), "regular"),
        ((2026, 11, 2, 16, 0), "post"),
        ((2026, 11, 2, 19, 59), "post"),
        ((2026, 11, 2, 20, 0), "overnight"),  # 周二是交易日
        ((2026, 11, 6, 20, 30), "closed"),  # 周五晚：周六不交易
        ((2026, 11, 7, 12, 0), "closed"),  # 周六
        ((2026, 11, 8, 19, 0), "closed"),  # 周日 20:00 前
        ((2026, 11, 8, 20, 0), "overnight"),  # 周日 20:00 起
        ((2026, 11, 26, 12, 0), "closed"),  # 感恩节休市
        ((2026, 11, 25, 21, 0), "closed"),  # 感恩节前一晚：次日休市，不是夜盘
        ((2026, 11, 27, 12, 59), "regular"),  # 半日市 13:00 收盘
        ((2026, 11, 27, 13, 0), "post"),
        ((2026, 11, 27, 17, 0), "closed"),  # 半日市盘后到 17:00；次日周六
    ],
)
def test_us_session(when: tuple[int, int, int, int, int], expected: str) -> None:
    y, mo, d, h, mi = when
    assert us_session(get_calendar(), datetime(y, mo, d, h, mi, tzinfo=ET)) == expected


def test_session_context_overnight_identical_across_midnight_and_sunday() -> None:
    cal = get_calendar()
    # 周一 21:00 ET 与 周二 01:00 ET 属于同一场夜盘（跨午夜）
    before_mid = session_context(cal, datetime(2026, 11, 2, 21, 0, tzinfo=ET))
    after_mid = session_context(cal, datetime(2026, 11, 3, 1, 0, tzinfo=ET))
    assert before_mid == after_mid
    assert before_mid.session == "overnight"
    assert before_mid.pnl_trade_date == date(2026, 11, 3)
    assert before_mid.ref_close_date == date(2026, 11, 2)
    assert before_mid.provider_available is True

    # 周日（DST 切换日 2026-11-01）20:30 ET 与 周一 01:00 ET：同一场夜盘，参考上周五收盘
    sun = session_context(cal, datetime(2026, 11, 1, 20, 30, tzinfo=ET))
    mon = session_context(cal, datetime(2026, 11, 2, 1, 0, tzinfo=ET))
    assert sun == mon
    assert sun.pnl_trade_date == date(2026, 11, 2)
    assert sun.ref_close_date == date(2026, 10, 30)

    # 元旦节后周日夜盘：2027-01-03 20:30 ET → 归属 2027-01-04，参考 2026-12-31
    ny_sun = session_context(cal, datetime(2027, 1, 3, 20, 30, tzinfo=ET))
    assert ny_sun.session == "overnight"
    assert ny_sun.pnl_trade_date == date(2027, 1, 4)
    assert ny_sun.ref_close_date == date(2026, 12, 31)


def test_session_context_post_retains_regular_fills_and_half_day_gap() -> None:
    cal = get_calendar()
    post = session_context(cal, datetime(2026, 11, 2, 17, 0, tzinfo=ET))
    pre = session_context(cal, datetime(2026, 11, 2, 8, 0, tzinfo=ET))
    reg = session_context(cal, datetime(2026, 11, 2, 10, 0, tzinfo=ET))
    ov = session_context(cal, datetime(2026, 11, 1, 21, 0, tzinfo=ET))
    # 同一 PnL 交易日内：夜盘 → 盘前 → 常规 → 盘后共享同一个 fill_start，跨时段不丢单
    assert ov.fill_start == pre.fill_start == reg.fill_start == post.fill_start
    assert post.session == "post"
    assert post.pnl_trade_date == date(2026, 11, 2)
    assert post.ref_close_date == date(2026, 10, 30)
    assert post.quote_start == cal.session_close(date(2026, 11, 2))

    # 模拟“半日市且次日为交易日”的受控日历，验证 17:00–20:00 空档 provider_available=False
    class _HalfDayBeforeTrading:
        def is_trading_day(self, d: date) -> bool:
            return d in (date(2026, 11, 2), date(2026, 11, 3))

        def session_open(self, d: date) -> datetime:
            return datetime(d.year, d.month, d.day, 9, 30, tzinfo=ET)

        def session_close(self, d: date) -> datetime:
            return datetime(d.year, d.month, d.day, 13, 0, tzinfo=ET)

        def previous_trading_day(self, d: date) -> date:
            return date(2026, 11, 2) if d == date(2026, 11, 3) else date(2026, 10, 30)

    gap = session_context(_HalfDayBeforeTrading(), datetime(2026, 11, 2, 18, 0, tzinfo=ET))  # type: ignore[arg-type]
    assert gap.session == "overnight" and gap.provider_available is False
    opened = session_context(_HalfDayBeforeTrading(), datetime(2026, 11, 2, 20, 0, tzinfo=ET))  # type: ignore[arg-type]
    assert opened.session == "overnight" and opened.provider_available is True
