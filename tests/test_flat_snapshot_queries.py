"""#169：面板查询、盘中估算与定时任务在空仓快照下不得回退展示旧持仓。"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import cast

from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session

from quant.api import queries
from quant.api.intraday_view import _positions as intraday_positions
from quant.api.schemas import IntradayOut
from quant.api.system_view import _risk as system_risk
from quant.core.calendar import get_calendar
from quant.core.settings import load_settings
from quant.db.models import (
    AccountSnapshotRow,
    Base,
    Fill,
    IntradayQuote,
    JobRun,
    Order,
    PositionSnapshot,
    Signal,
)
from quant.db.snapshots import all_latest_holding_symbols, latest_snapshot_date
from quant.jobs.daily import JobContext, _all_holdings, earnings_watchlist
from quant.jobs.quotes import _held

D = Decimal


def _make_memory_db() -> Engine:
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(
        eng,
        tables=[
            Base.metadata.tables[AccountSnapshotRow.__tablename__],
            Base.metadata.tables[PositionSnapshot.__tablename__],
            Base.metadata.tables[Fill.__tablename__],
            Base.metadata.tables[Order.__tablename__],
            Base.metadata.tables[JobRun.__tablename__],
            Base.metadata.tables[IntradayQuote.__tablename__],
            Base.metadata.tables[Signal.__tablename__],
        ],
    )
    with Session(eng) as s, s.begin():
        # live: 12-22 持有旧仓位，12-24 刷新为空仓基准（仅 account_snapshots 有当日行）
        s.add(
            AccountSnapshotRow(
                snapshot_date=date(2026, 12, 22),
                mode="live",
                cash=D("2367.11"),
                net_liquidation=D("3285.82"),
            )
        )
        s.add(
            PositionSnapshot(
                snapshot_date=date(2026, 12, 22),
                mode="live",
                symbol="GOOG",
                qty=D("1"),
                avg_cost=D("290"),
                market_value=D("291"),
            )
        )
        s.add(
            AccountSnapshotRow(
                snapshot_date=date(2026, 12, 24),
                mode="live",
                cash=D("3282.84"),
                net_liquidation=D("3282.84"),
            )
        )
        # paper: 12-24 正常持有 AAPL
        s.add(
            AccountSnapshotRow(
                snapshot_date=date(2026, 12, 24),
                mode="paper",
                cash=D("100000"),
                net_liquidation=D("200000"),
            )
        )
        s.add(
            PositionSnapshot(
                snapshot_date=date(2026, 12, 24),
                mode="paper",
                symbol="AAPL",
                qty=D("100"),
                avg_cost=D("340"),
                market_value=D("34300"),
            )
        )
    return eng


def test_flat_snapshot_queries_and_jobs_do_not_fallback_to_stale_holdings() -> None:
    eng = _make_memory_db()
    try:
        with Session(eng) as s:
            assert latest_snapshot_date(s, "live") == date(2026, 12, 24)
            assert latest_snapshot_date(s, "paper") == date(2026, 12, 24)
            assert all_latest_holding_symbols(s) == {"AAPL"}
            assert _held(s) == {"AAPL"}

            # 1. 组合页持仓
            assert queries.positions(s, "live") == []
            assert [p.symbol for p in queries.positions(s, "paper")] == ["AAPL"]

            # 2. 系统页风控指标：live 空仓，单只最大权重为 None，总仓位为 0.0
            settings = load_settings()
            risks = {r.label: r for r in system_risk(s, "live", settings, date(2026, 12, 28))}
            assert risks["单只最大权重"].used is None
            assert risks["总仓位"].used == 0.0

            # 3. 盘中持仓估算：live 以 12-24 空仓为基准，不展示旧 GOOG
            out = IntradayOut(
                session="regular",
                session_text="盘中",
                as_of=datetime(2026, 12, 28, 15, 0, tzinfo=UTC),
                stale=False,
                note="ok",
                quotes=[],
            )
            intraday_positions(
                s,
                "live",
                {},
                datetime(2026, 12, 28, 5, 0, tzinfo=UTC),
                datetime(2026, 12, 28, 15, 0, tzinfo=UTC),
                get_calendar(),
                out,
            )
            assert out.snapshot_date == date(2026, 12, 24)
            assert out.positions == []

            # 4. 财报观察列表：live 空仓不再包含旧持仓 GOOG
            assert earnings_watchlist(s, "live", ["SPY"]) == ["SPY"]
            assert earnings_watchlist(s, "paper", ["SPY"]) == ["AAPL", "SPY"]

        # 5. daily._all_holdings 同样只返回 paper 的 AAPL
        class _MiniCtx:
            engine = eng

        assert _all_holdings(cast(JobContext, _MiniCtx())) == {"AAPL"}
    finally:
        eng.dispose()
