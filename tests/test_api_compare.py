"""模拟盘 vs 实盘对比接口与双 scheduler 系统状态测试（#144 / #72）。"""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session

from quant.api.app import create_app
from quant.api.compare import _execution_side, _parse_order_key
from quant.core.models import Side, make_client_order_id
from quant.db.models import (
    AccountSnapshotRow,
    Fill,
    JobRun,
    Order,
    PositionSnapshot,
    SystemFlag,
)
from quant.engine.reconcile import enable_trading, halt_trading

REPO = Path(__file__).resolve().parents[1]
DB_URL = os.environ.get("QUANT_TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not DB_URL, reason="未设置 QUANT_TEST_DATABASE_URL")
D = Decimal


def test_parse_order_key_and_execution_side_aggregation() -> None:
    cid = make_client_order_id(date(2026, 12, 15), "combo", "BRK.B", Side.BUY, 1)
    o1 = Order(
        client_order_id=cid,
        broker_order_id="b-1",
        mode="live",
        symbol="BRK.B",
        side="BUY",
        order_type="LMT",
        qty=D("2"),
        limit_price=D("502"),
        reference_price=D("500.00"),
        status="FILLED",
        filled_qty=D("2"),
        created_at=datetime(2026, 12, 15, 14, 50, tzinfo=UTC),
    )
    assert _parse_order_key(o1) == (date(2026, 12, 15), "combo", "BRK.B", "BUY")

    # 部分成交按量加权聚合
    fills = [
        Fill(
            broker_order_id="b-1",
            mode="live",
            symbol="BRK.B",
            side="BUY",
            qty=D("0.5"),
            price=D("501.00"),
            commission=D("0.50"),
            filled_at=datetime(2026, 12, 15, 14, 51, tzinfo=UTC),
        ),
        Fill(
            broker_order_id="b-1",
            mode="live",
            symbol="BRK.B",
            side="BUY",
            qty=D("1.5"),
            price=D("503.00"),
            commission=D("0.50"),
            filled_at=datetime(2026, 12, 15, 14, 52, tzinfo=UTC),
        ),
    ]
    res = _execution_side([o1], fills, "BUY")
    assert res.status == "filled"
    assert res.filled_qty == pytest.approx(2.0)
    assert res.avg_price == pytest.approx(502.5)
    assert res.slippage == pytest.approx((502.5 - 500.0) / 500.0)
    assert res.commission == pytest.approx(1.0)

    # 未成交侧：avg_price 与 commission 均为 None（绝不按 0 误报）
    unfilled = _execution_side([o1], [], "BUY")
    assert unfilled.status == "unfilled"
    assert unfilled.filled_qty == 0.0
    assert unfilled.avg_price is None
    assert unfilled.commission is None
    assert unfilled.slippage is None


@pytest.fixture
def db_client(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[tuple[Engine, TestClient]]:
    assert DB_URL
    monkeypatch.setenv("QUANT_DATABASE_URL", DB_URL)
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path))
    cfg = Config(str(REPO / "alembic.ini"))
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    eng = create_engine(DB_URL)
    app = create_app()
    try:
        with TestClient(app) as client:
            yield eng, client
    finally:
        with Session(eng) as s, s.begin():
            s.query(Fill).delete()
            s.query(Order).delete()
            s.query(PositionSnapshot).delete()
            for m in ("sim", "paper", "live"):
                flag = s.get(SystemFlag, f"trading_enabled:{m}")
                if flag is not None:
                    flag.value = "false"
        eng.dispose()


@pytest.mark.db
@needs_db
def test_compare_empty_states_distinguished(db_client: tuple[Engine, TestClient]) -> None:
    eng, client = db_client
    # 1. 仅有 paper 基准、无 live 基准 → no_baseline，且 live_qty 为 None
    with Session(eng) as s, s.begin():
        s.add(
            AccountSnapshotRow(
                snapshot_date=date(2026, 12, 10),
                mode="paper",
                cash=D("50000"),
                net_liquidation=D("100000"),
            )
        )
        s.add(
            PositionSnapshot(
                snapshot_date=date(2026, 12, 10),
                mode="paper",
                symbol="QQQ",
                qty=D("100"),
                avg_cost=D("500"),
                market_value=D("50000"),
            )
        )
    r1 = client.get("/api/portfolio/compare").json()
    assert r1["status"] == "no_baseline"
    assert r1["paper_state"] == "ready"
    assert r1["live_state"] == "no_baseline"
    assert r1["curve"] == []
    assert r1["holdings"][0]["symbol"] == "QQQ"
    assert r1["holdings"][0]["live_qty"] is None
    assert r1["holdings"][0]["live_weight"] is None

    # 2. live 建基准但日期不重叠 → missing_data
    with Session(eng) as s, s.begin():
        s.add(
            AccountSnapshotRow(
                snapshot_date=date(2026, 12, 11),
                mode="live",
                cash=D("3000"),
                net_liquidation=D("3000"),
            )
        )
    r2 = client.get("/api/portfolio/compare").json()
    assert r2["status"] == "missing_data"
    assert r2["curve"] == []

    # 3. 两侧有共同日期且最新均为空仓 → flat_position，曲线正常归一
    with Session(eng) as s, s.begin():
        s.add(
            AccountSnapshotRow(
                snapshot_date=date(2026, 12, 11),
                mode="paper",
                cash=D("100000"),
                net_liquidation=D("100000"),
            )
        )
    r3 = client.get("/api/portfolio/compare").json()
    assert r3["status"] == "flat_position"
    assert r3["common_start"] == "2026-12-11"
    assert len(r3["curve"]) == 1 and r3["curve"][0]["paper_nav"] == pytest.approx(100.0)
    assert r3["curve"][0]["live_nav"] == pytest.approx(100.0)


@pytest.mark.db
@needs_db
def test_compare_full_curve_holdings_and_executions(db_client: tuple[Engine, TestClient]) -> None:
    eng, client = db_client
    d1, d2 = date(2026, 12, 10), date(2026, 12, 11)
    with Session(eng) as s, s.begin():
        s.add_all(
            [
                AccountSnapshotRow(
                    snapshot_date=d1, mode="paper", cash=D("100000"), net_liquidation=D("100000")
                ),
                AccountSnapshotRow(
                    snapshot_date=d2, mode="paper", cash=D("50000"), net_liquidation=D("105000")
                ),
                AccountSnapshotRow(
                    snapshot_date=d1, mode="live", cash=D("3000"), net_liquidation=D("3000")
                ),
                AccountSnapshotRow(
                    snapshot_date=d2, mode="live", cash=D("1500"), net_liquidation=D("3120")
                ),
                PositionSnapshot(
                    snapshot_date=d2,
                    mode="paper",
                    symbol="QQQ",
                    qty=D("100"),
                    avg_cost=D("500"),
                    market_value=D("52500"),
                ),
                PositionSnapshot(
                    snapshot_date=d2,
                    mode="live",
                    symbol="QQQ",
                    qty=D("3.1"),
                    avg_cost=D("500"),
                    market_value=D("1620"),
                ),
                # 同信号配对成交：使用真实 make_client_order_id 格式
                Order(
                    client_order_id=make_client_order_id(d2, "combo", "QQQ", Side.BUY, 1),
                    broker_order_id="p-1",
                    mode="paper",
                    symbol="QQQ",
                    side="BUY",
                    order_type="LMT",
                    qty=D("100"),
                    limit_price=D("501"),
                    reference_price=D("500"),
                    status="FILLED",
                    filled_qty=D("100"),
                    avg_fill_price=D("500.5"),
                ),
                Order(
                    client_order_id=make_client_order_id(d2, "combo", "QQQ", Side.BUY, 1),
                    broker_order_id="l-1",
                    mode="live",
                    symbol="QQQ",
                    side="BUY",
                    order_type="LMT",
                    qty=D("3.1"),
                    limit_price=D("501"),
                    reference_price=D("500"),
                    status="FILLED",
                    filled_qty=D("3.1"),
                    avg_fill_price=D("501.0"),
                ),
                Fill(
                    broker_order_id="p-1",
                    mode="paper",
                    symbol="QQQ",
                    side="BUY",
                    qty=D("100"),
                    price=D("500.5"),
                    commission=D("1.0"),
                    filled_at=datetime(2026, 12, 11, 14, 51, tzinfo=UTC),
                ),
                Fill(
                    broker_order_id="l-1",
                    mode="live",
                    symbol="QQQ",
                    side="BUY",
                    qty=D("1.1"),
                    price=D("500.8"),
                    commission=D("0.5"),
                    filled_at=datetime(2026, 12, 11, 14, 51, tzinfo=UTC),
                ),
                Fill(
                    broker_order_id="l-1",
                    mode="live",
                    symbol="QQQ",
                    side="BUY",
                    qty=D("2.0"),
                    price=D("501.11"),
                    commission=D("0.5"),
                    filled_at=datetime(2026, 12, 11, 14, 52, tzinfo=UTC),
                ),
            ]
        )

    out = client.get("/api/portfolio/compare").json()
    assert out["status"] == "ready"
    assert out["common_start"] == "2026-12-10"
    assert len(out["curve"]) == 2
    assert out["curve"][1]["paper_nav"] == pytest.approx(105.0)
    assert out["curve"][1]["live_nav"] == pytest.approx(104.0)
    assert out["curve"][1]["diff_pct"] == pytest.approx(-0.01)

    [h] = out["holdings"]
    assert h["symbol"] == "QQQ"
    assert h["paper_weight"] == pytest.approx(52500 / 105000)
    assert h["live_weight"] == pytest.approx(1620 / 3120)
    assert h["weight_diff"] == pytest.approx(1620 / 3120 - 52500 / 105000)

    [ex] = out["executions"]
    assert ex["trade_date"] == "2026-12-11" and ex["strategy"] == "combo"
    assert ex["paper"]["status"] == "filled" and ex["paper"]["commission"] == pytest.approx(1.0)
    assert ex["live"]["status"] == "filled" and ex["live"]["filled_qty"] == pytest.approx(3.1)
    assert ex["live"]["commission"] == pytest.approx(1.0)
    assert ex["price_diff_pct"] is not None


@pytest.mark.db
@needs_db
def test_system_overview_reports_dual_schedulers(db_client: tuple[Engine, TestClient]) -> None:
    eng, client = db_client
    now = datetime(2026, 12, 15, 22, 5, tzinfo=UTC)
    with Session(eng) as s, s.begin():
        enable_trading(s, "paper")
        halt_trading(s, "live shadow wait", "live")
        s.add_all(
            [
                JobRun(
                    mode="paper",
                    job_name="daily_data",
                    trade_date=date(2026, 12, 15),
                    status="success",
                    started_at=now,
                    finished_at=now,
                ),
                JobRun(
                    mode="live",
                    job_name="daily_signal",
                    trade_date=date(2026, 12, 15),
                    status="success",
                    started_at=now,
                    finished_at=now,
                ),
            ]
        )

    out = client.get("/api/system/overview", params={"mode": "paper"}).json()
    scheds = {x["mode"]: x for x in out["schedulers"]}
    assert set(scheds) == {"paper", "live"}
    assert scheds["paper"]["service"] == "scheduler"
    assert scheds["paper"]["role"] == "full"
    assert scheds["paper"]["trading_enabled"] is True
    assert scheds["paper"]["last_job"] == "daily_data"

    assert scheds["live"]["service"] == "scheduler-live"
    assert scheds["live"]["role"] == "account_only"
    assert scheds["live"]["trading_enabled"] is False
    assert "live shadow wait" in (scheds["live"]["halt_reason"] or "")
    assert scheds["live"]["last_job"] == "daily_signal"
