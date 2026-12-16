"""数据库表结构测试。

前半部分只检查表定义；带 db 标记的测试需要一个可以清空的 PostgreSQL，
地址由 QUANT_TEST_DATABASE_URL 提供（CI 中由 postgres service 提供），未设置时跳过。
"""

import os
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, UniqueConstraint, create_engine, text
from sqlalchemy.exc import IntegrityError

from quant.core.models import OrderState
from quant.db.models import Base, Order

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TABLES = {
    "job_runs",
    "signals",
    "orders",
    "fills",
    "position_snapshots",
    "account_snapshots",
    "backtest_runs",
    "backtest_equity",
    "backtest_trades",
    "backtest_positions",
    "backtest_daily",
    "system_flags",
    "intraday_quotes",
    "system_metrics",
    "job_attempts",
}


def _unique_sets(table: str) -> set[tuple[str, ...]]:
    t = Base.metadata.tables[table]
    out = {
        tuple(c.name for c in uc.columns)
        for uc in t.constraints
        if isinstance(uc, UniqueConstraint)
    }
    out |= {(c.name,) for c in t.columns if c.unique}
    return out


def test_all_tables_defined() -> None:
    assert set(Base.metadata.tables) == TABLES


@pytest.mark.parametrize(
    ("table", "columns"),
    [
        ("job_runs", ("mode", "job_name", "trade_date")),
        ("orders", ("mode", "client_order_id")),
        ("signals", ("mode", "strategy", "signal_date")),
        ("job_attempts", ("mode", "job_name", "trade_date", "attempt")),
        ("account_snapshots", ("snapshot_date", "mode")),
        ("position_snapshots", ("snapshot_date", "mode", "symbol")),
    ],
)
def test_unique_constraints(table: str, columns: tuple[str, ...]) -> None:
    assert columns in _unique_sets(table)


def test_order_statuses_match_domain() -> None:
    assert set(Order.STATUSES) == {s.value for s in OrderState}


# ---- 需要 PostgreSQL ----

DB_URL = os.environ.get("QUANT_TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not DB_URL, reason="未设置 QUANT_TEST_DATABASE_URL")


def _alembic_cfg() -> Config:
    return Config(os.path.join(REPO, "alembic.ini"))


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> Iterator[Engine]:
    assert DB_URL
    monkeypatch.setenv("QUANT_DATABASE_URL", DB_URL)
    cfg = _alembic_cfg()
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    eng = create_engine(DB_URL)
    yield eng
    eng.dispose()


@pytest.mark.db
@needs_db
def test_migration_matches_models(engine: Engine) -> None:
    command.check(_alembic_cfg())  # 模型与迁移不一致时抛出异常


@pytest.mark.db
@needs_db
def test_trading_disabled_by_default(engine: Engine) -> None:
    with engine.connect() as conn:
        rows: dict[str, str] = {
            str(k): str(v)
            for k, v in conn.execute(
                text("SELECT key, value FROM system_flags WHERE key LIKE 'trading_enabled%'")
            ).all()
        }
    assert rows == {
        "trading_enabled:sim": "false",
        "trading_enabled:paper": "false",
        "trading_enabled:live": "false",
    }


@pytest.mark.db
@needs_db
def test_mode_scoped_flags_migration_roundtrip_and_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert DB_URL
    monkeypatch.setenv("QUANT_DATABASE_URL", DB_URL)
    cfg = _alembic_cfg()
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "e5b3d9f21a84")

    eng = create_engine(DB_URL)
    try:
        with eng.begin() as conn:
            conn.execute(
                text("UPDATE system_flags SET value = 'true' WHERE key = 'trading_enabled'")
            )
            conn.execute(
                text(
                    "INSERT INTO system_flags (key, value) VALUES ('halt_reason', 'legacy reason')"
                )
            )

        def _read_flags() -> dict[str, str]:
            with eng.connect() as conn:
                return {
                    str(k): str(v)
                    for k, v in conn.execute(text("SELECT key, value FROM system_flags")).all()
                }

        command.upgrade(cfg, "head")
        flags = _read_flags()
        assert flags["trading_enabled:paper"] == "true"
        assert flags["trading_enabled:live"] == "false"
        assert flags["trading_enabled:sim"] == "false"
        assert flags["halt_reason:paper"] == "legacy reason"
        assert "trading_enabled" not in flags
        assert "halt_reason" not in flags

        # 冲突保护：live 开启时拒绝静默降级合并
        with eng.begin() as conn:
            conn.execute(
                text("UPDATE system_flags SET value = 'true' WHERE key = 'trading_enabled:live'")
            )
        with pytest.raises(RuntimeError, match="拒绝静默合并降级"):
            command.downgrade(cfg, "e5b3d9f21a84")

        # 人工关闭 live 后允许降级，并恢复 paper 状态到全局键
        with eng.begin() as conn:
            conn.execute(
                text("UPDATE system_flags SET value = 'false' WHERE key = 'trading_enabled:live'")
            )
        command.downgrade(cfg, "e5b3d9f21a84")
        flags = _read_flags()
        assert flags["trading_enabled"] == "true"
        assert flags["halt_reason"] == "legacy reason"
        assert "trading_enabled:paper" not in flags
        assert "trading_enabled:live" not in flags

        # 非法旧值（如 'yes'）升级时必须 fail-closed 视为 'false'
        with eng.begin() as conn:
            conn.execute(
                text("UPDATE system_flags SET value = 'yes' WHERE key = 'trading_enabled'")
            )
        command.upgrade(cfg, "head")
        flags = _read_flags()
        assert flags["trading_enabled:paper"] == "false"
        assert flags["trading_enabled:live"] == "false"
    finally:
        eng.dispose()


def _insert_order(conn: object, cid: str, **overrides: object) -> None:
    row: dict[str, object] = {
        "cid": cid, "mode": "paper", "symbol": "SPY", "side": "BUY", "type": "LMT",
        "qty": 1, "price": Decimal("500.12"), "status": "SUBMITTED",
    }  # fmt: skip
    row.update(overrides)
    conn.execute(  # type: ignore[attr-defined]
        text(
            "INSERT INTO orders (client_order_id, mode, symbol, side, order_type, qty,"
            " limit_price, status) VALUES (:cid, :mode, :symbol, :side, :type, :qty,"
            " :price, :status)"
        ),
        row,
    )


@pytest.mark.db
@needs_db
def test_client_order_id_unique_within_mode(engine: Engine) -> None:
    cid = "2026-10-29-etf_momentum-SPY-BUY-1"
    with engine.begin() as conn:
        _insert_order(conn, cid)
    with pytest.raises(IntegrityError), engine.begin() as conn:
        _insert_order(conn, cid)


@pytest.mark.db
@needs_db
def test_same_client_order_id_allowed_across_modes(engine: Engine) -> None:
    cid = "2026-10-29-etf_momentum-SPY-BUY-1"
    with engine.begin() as conn:
        _insert_order(conn, cid, mode="paper")
        _insert_order(conn, cid, mode="live")


@pytest.mark.db
@needs_db
def test_order_identity_migration_downgrade_keeps_oldest_row(engine: Engine) -> None:
    cid = "2026-10-29-etf_momentum-SPY-BUY-1"
    with engine.begin() as conn:
        _insert_order(conn, cid, mode="paper")
        _insert_order(conn, cid, mode="live")

    cfg = _alembic_cfg()
    command.downgrade(cfg, "d4e6a8c0b2f3")
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT mode, client_order_id FROM orders ORDER BY id")).all()
        assert rows == [("paper", cid)]
    with pytest.raises(IntegrityError), engine.begin() as conn:
        _insert_order(conn, cid, mode="live")

    command.upgrade(cfg, "head")
    with engine.begin() as conn:
        _insert_order(conn, cid, mode="live")


@pytest.mark.db
@needs_db
@pytest.mark.parametrize(
    "overrides", [{"mode": "prod"}, {"status": "NEW"}, {"qty": 0}, {"side": "HOLD"}]
)
def test_order_check_constraints(engine: Engine, overrides: dict[str, object]) -> None:
    with pytest.raises(IntegrityError), engine.begin() as conn:
        _insert_order(conn, "2026-10-29-etf_momentum-SPY-BUY-9", **overrides)


@pytest.mark.db
@needs_db
def test_job_run_unique_per_day(engine: Engine) -> None:
    sql = text(
        "INSERT INTO job_runs (mode, job_name, trade_date, status, started_at)"
        " VALUES ('paper', 'daily_data', :d, 'running', :t)"
    )
    args = {"d": date(2026, 10, 29), "t": datetime.now(UTC)}
    with engine.begin() as conn:
        conn.execute(sql, args)
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(sql, args)


@pytest.mark.db
@needs_db
def test_money_roundtrip_exact(engine: Engine) -> None:
    with engine.begin() as conn:
        _insert_order(conn, "2026-10-29-etf_momentum-SPY-BUY-2", price=Decimal("0.1"))
        got = conn.execute(
            text("SELECT limit_price FROM orders WHERE client_order_id LIKE '%-2'")
        ).scalar_one()
    assert got == Decimal("0.1")


@pytest.mark.db
@needs_db
def test_backtest_run_roundtrip(engine: Engine) -> None:
    import pandas as pd
    from sqlalchemy.orm import Session

    from quant.db.backtests import complete_run, create_run, fail_run
    from quant.db.models import BacktestEquity, BacktestRun

    eq = pd.Series([100.0, 110.0, 99.0], index=pd.bdate_range("2026-10-26", periods=3))
    dd = eq / eq.cummax() - 1
    with Session(engine) as s, s.begin():
        rid = create_run(
            s, "etf_momentum", {"lookback": 126}, date(2026, 10, 26), date(2026, 10, 28)
        )
        complete_run(s, rid, {"cagr": 0.1, "calmar": None}, eq, dd)
        complete_run(s, rid, {"cagr": 0.1, "calmar": None}, eq, dd)  # 重复写入不重复插行
        bad = create_run(s, "etf_momentum", {}, date(2026, 10, 26), date(2026, 10, 28))
        fail_run(s, bad, "boom")
    with Session(engine) as s:
        run = s.get(BacktestRun, rid)
        assert (
            run is not None
            and run.status == "done"
            and run.metrics == {"cagr": 0.1, "calmar": None}
        )
        assert s.query(BacktestEquity).filter_by(run_id=rid).count() == 3
        failed = s.get(BacktestRun, bad)
        assert failed is not None and failed.status == "failed" and failed.error == "boom"


@pytest.mark.db
@needs_db
def test_job_run_unique_per_mode(engine: Engine) -> None:
    sql = text(
        "INSERT INTO job_runs (mode, job_name, trade_date, status, started_at)"
        " VALUES (:m, 'daily_data', :d, 'running', :t)"
    )
    args = {"d": date(2026, 10, 29), "t": datetime.now(UTC)}
    with engine.begin() as conn:
        conn.execute(sql, {**args, "m": "paper"})
        conn.execute(sql, {**args, "m": "live"})
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(sql, {**args, "m": "live"})


@pytest.mark.db
@needs_db
def test_signal_unique_per_mode(engine: Engine) -> None:
    sql = text(
        "INSERT INTO signals (mode, strategy, signal_date, target_weights, data_as_of, detail)"
        " VALUES (:m, 'combo', :d, '{}', :d, CAST(:detail AS jsonb))"
    )
    args = {"d": date(2026, 10, 29), "detail": '{"timing_factor": 1.0}'}
    with engine.begin() as conn:
        conn.execute(sql, {**args, "m": "paper"})
        conn.execute(sql, {**args, "m": "live"})
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(sql, {**args, "m": "paper"})


@pytest.mark.db
@needs_db
def test_job_attempts_roundtrip(engine: Engine) -> None:
    from sqlalchemy.orm import Session

    from quant.db.models import JobAttempt

    now = datetime.now(UTC)
    with Session(engine) as s, s.begin():
        s.add_all([
            JobAttempt(mode="paper", job_name="daily_data", trade_date=date(2026, 10, 29),
                       attempt=1, started_at=now, finished_at=now, result="failed", error="x"),
            JobAttempt(mode="paper", job_name="daily_data", trade_date=date(2026, 10, 29),
                       attempt=2, started_at=now, result="running"),
        ])  # fmt: skip
    with Session(engine) as s:
        rows = s.query(JobAttempt).order_by(JobAttempt.attempt).all()
        assert [(r.attempt, r.result) for r in rows] == [(1, "failed"), (2, "running")]


@pytest.mark.db
@needs_db
def test_migration_backfills_paper(engine: Engine) -> None:
    cfg = _alembic_cfg()
    command.downgrade(cfg, "dc3b19a15e9b")  # 回到“按模式区分”迁移之前
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO signals (strategy, signal_date, target_weights, data_as_of)"
                " VALUES ('combo', '2026-10-28', '{}', '2026-10-28')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO job_runs (job_name, trade_date, status, started_at)"
                " VALUES ('daily_data', '2026-10-28', 'success', now())"
            )
        )
    command.upgrade(cfg, "head")
    with engine.connect() as conn:
        assert conn.scalar(text("SELECT mode FROM signals")) == "paper"
        assert conn.scalar(text("SELECT mode FROM job_runs")) == "paper"
        assert conn.scalar(text("SELECT detail FROM signals")) is None
    command.downgrade(cfg, "dc3b19a15e9b")  # 回到“按模式区分”迁移之前
    with engine.connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM signals")) == 1
    command.upgrade(cfg, "head")


@pytest.mark.db
@needs_db
def test_backtest_ledger_roundtrip_and_cascade(engine: Engine) -> None:
    import pandas as pd
    from sqlalchemy import delete
    from sqlalchemy.orm import Session

    from quant.db.backtests import complete_run, create_run
    from quant.db.models import BacktestDaily, BacktestPosition, BacktestRun, BacktestTrade
    from quant.engine.ledger import Ledger, TradeRow

    d = [date(2026, 10, 26), date(2026, 10, 27), date(2026, 10, 28)]
    eq = pd.Series([100.0, 110.0, 99.0], index=pd.DatetimeIndex(d))
    dd = eq / eq.cummax() - 1
    trade = TradeRow(1, "SPY", "main", d[0], 10.0, 5.0, d[2], 11.0, 0.1, 5.0, "目标调整",
                     [{"date": d[1].isoformat(), "qty": 2.0}])  # fmt: skip
    led = Ledger(
        trades=[trade],
        positions=[(d[0], "SPY", "main", 0.5), (d[1], "SPY", "main", 0.6)],
        daily=[(x, 0.5, None, {"main": 1.0}) for x in d],
    )
    with Session(engine) as s, s.begin():
        rid = create_run(s, "etf_momentum", {}, d[0], d[2])
        complete_run(s, rid, {"cagr": 0.1}, eq, dd, led)
        complete_run(s, rid, {"cagr": 0.1}, eq, dd, led)  # 覆盖，不重复
    with Session(engine) as s:
        t = s.query(BacktestTrade).filter_by(run_id=rid).one()
        assert (t.symbol, t.sleeve, t.exit_reason, t.close_date) == (
            "SPY",
            "main",
            "目标调整",
            d[2],
        )
        assert t.adjustments == [{"date": "2026-10-27", "qty": 2.0}]
        assert s.query(BacktestPosition).filter_by(run_id=rid).count() == 2
        assert s.query(BacktestDaily).filter_by(run_id=rid).count() == 3
    with Session(engine) as s, s.begin():
        s.execute(delete(BacktestRun).where(BacktestRun.id == rid))
    with Session(engine) as s:
        assert s.query(BacktestTrade).count() == 0 and s.query(BacktestDaily).count() == 0


@pytest.mark.db
@needs_db
def test_ledger_migration_down_and_up_keeps_runs(engine: Engine) -> None:
    from sqlalchemy.orm import Session

    from quant.db.backtests import create_run

    with Session(engine) as s, s.begin():
        create_run(s, "etf_momentum", {}, date(2026, 1, 2), date(2026, 2, 2))
    cfg = _alembic_cfg()
    command.downgrade(cfg, "7723dfb3f2e6")  # 只回退本次新增的三张表
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM backtest_runs")).scalar_one() == 1
        assert conn.execute(text("SELECT to_regclass('backtest_trades')")).scalar_one() is None
    command.upgrade(cfg, "head")
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM backtest_trades")).scalar_one() == 0


@pytest.mark.db
@needs_db
def test_fractional_qty_migration_blocks_truncation_on_downgrade(engine: Engine) -> None:
    from sqlalchemy import delete
    from sqlalchemy.orm import Session

    cfg = _alembic_cfg()
    with Session(engine) as s, s.begin():
        s.add(
            Order(
                client_order_id="2026-12-12-combo-NVDA-BUY-1",
                broker_order_id="B-FRAC-1",
                mode="sim",
                symbol="NVDA",
                side="BUY",
                order_type="LMT",
                qty=Decimal("1.2345"),
                limit_price=Decimal("150.00"),
                status="FILLED",
                filled_qty=Decimal("1.2345"),
            )
        )
    # 存在非整数股数时，降级必须拒绝以防静默截断
    with pytest.raises(RuntimeError, match="拒绝降级"):
        command.downgrade(cfg, "f4a2c8d19e73")

    # 清除小数记录、只留整数后可安全降级并重新升级
    with Session(engine) as s, s.begin():
        s.execute(delete(Order))
        s.add(
            Order(
                client_order_id="2026-12-12-combo-NVDA-BUY-2",
                broker_order_id="B-INT-1",
                mode="sim",
                symbol="NVDA",
                side="BUY",
                order_type="LMT",
                qty=Decimal("10"),
                limit_price=Decimal("150.00"),
                status="FILLED",
                filled_qty=Decimal("10"),
            )
        )
    command.downgrade(cfg, "f4a2c8d19e73")
    command.upgrade(cfg, "head")
    with Session(engine) as s:
        row = s.query(Order).filter_by(client_order_id="2026-12-12-combo-NVDA-BUY-2").one()
        assert row.qty == Decimal("10")
