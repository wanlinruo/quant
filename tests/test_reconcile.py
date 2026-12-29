"""对账：需要 PostgreSQL（QUANT_TEST_DATABASE_URL），否则跳过（compare 除外）。"""

import os
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session

from quant.broker.sim import CostModel, SimBroker
from quant.core.models import AccountSnapshot, Position
from quant.db.models import AccountSnapshotRow, Base, Fill, PositionSnapshot, SystemFlag
from quant.engine.reconcile import (
    compare,
    enable_trading,
    expected_positions,
    flag_key,
    halt_reason,
    halt_trading,
    reconcile,
    record_snapshot,
    trading_enabled,
)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_URL = os.environ.get("QUANT_TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not DB_URL, reason="未设置 QUANT_TEST_DATABASE_URL")
D = Decimal


def test_compare() -> None:
    assert compare({"SPY": 10}, {"SPY": 10}) == []
    diffs = compare({"SPY": 10, "TLT": 5}, {"SPY": 9, "GLD": 1})
    assert [(m.symbol, m.expected, m.actual) for m in diffs] == [
        ("GLD", D(0), D(1)), ("SPY", D(10), D(9)), ("TLT", D(5), D(0)),
    ]  # fmt: skip


class FakeBroker(SimBroker):
    def __init__(self, positions: dict[str, int]) -> None:
        super().__init__(D("0"), CostModel(D("0"), D("0")), date(2026, 10, 28))
        self._fake = positions

    def get_positions(self) -> dict[str, Position]:
        return {s: Position(s, D(q), D("1"), D(q)) for s, q in self._fake.items()}


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> Iterator[Engine]:
    assert DB_URL
    monkeypatch.setenv("QUANT_DATABASE_URL", DB_URL)
    cfg = Config(os.path.join(REPO, "alembic.ini"))
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    eng = create_engine(DB_URL)
    with Session(eng) as s, s.begin():  # 模拟人工打开 paper 开关
        enable_trading(s, "paper")
    try:
        yield eng
    finally:
        with Session(eng) as s, s.begin():
            for m in ("live", "sim"):
                flag = s.get(SystemFlag, f"trading_enabled:{m}")
                if flag is not None:
                    flag.value = "false"
        eng.dispose()


def _fill(sym: str, side: str, qty: int, when: datetime, mode: str = "paper") -> Fill:
    return Fill(broker_order_id="x", mode=mode, symbol=sym, side=side, qty=qty,
                price=D("100"), commission=D("1"), filled_at=when)  # fmt: skip


@pytest.mark.db
@needs_db
def test_expected_from_snapshot_plus_later_fills(engine: Engine) -> None:
    with Session(engine) as s, s.begin():
        s.add(PositionSnapshot(snapshot_date=date(2026, 10, 27), mode="paper", symbol="SPY",
                               qty=10, avg_cost=D("1"), market_value=D("1")))  # fmt: skip
        # 10-27 当天的成交已包含在快照中（美东 10-27 15:00 = UTC 19:00）
        s.add(_fill("SPY", "BUY", 10, datetime(2026, 10, 27, 19, tzinfo=UTC)))
        # 快照之后：卖 SPY 4，买 TLT 7；另一个账户模式的成交不计入
        s.add(_fill("SPY", "SELL", 4, datetime(2026, 10, 28, 14, tzinfo=UTC)))
        s.add(_fill("TLT", "BUY", 7, datetime(2026, 10, 28, 14, tzinfo=UTC)))
        s.add(_fill("QQQ", "BUY", 3, datetime(2026, 10, 28, 14, tzinfo=UTC), mode="live"))
    with Session(engine) as s:
        assert expected_positions(s, "paper") == {"SPY": 6, "TLT": 7}
        assert expected_positions(s, "live") == {"QQQ": 3}


@pytest.mark.db
@needs_db
def test_consistent_keeps_trading_enabled(engine: Engine) -> None:
    with Session(engine) as s, s.begin():
        s.add(_fill("SPY", "BUY", 10, datetime(2026, 10, 28, 14, tzinfo=UTC)))
    with Session(engine) as s, s.begin():
        r = reconcile(s, FakeBroker({"SPY": 10}), "paper")
        assert r.ok and r.summary() == "对账一致"
    with Session(engine) as s:
        assert trading_enabled(s, "paper")
        assert not trading_enabled(s, "live")


@pytest.mark.db
@needs_db
def test_mismatch_halts_trading(engine: Engine) -> None:
    """人为制造不一致（券商侧多出持仓）应被拦截并关闭熔断开关。"""
    with Session(engine) as s, s.begin():
        s.add(_fill("SPY", "BUY", 10, datetime(2026, 10, 28, 14, tzinfo=UTC)))
    with Session(engine) as s, s.begin():
        r = reconcile(s, FakeBroker({"SPY": 10, "GLD": 5}), "paper")
        assert not r.ok
        assert "GLD: 本地 0 股，券商 5 股" in r.summary()
    with Session(engine) as s:
        assert not trading_enabled(s, "paper")
        reason = halt_reason(s, "paper")
        assert reason is not None and "GLD" in reason
        assert halt_reason(s, "live") is None


@pytest.mark.db
@needs_db
def test_mode_flag_isolation_and_no_legacy_fallback(engine: Engine) -> None:
    """paper 与 live 开关与熔断原因完全隔离，且绝不回退读取旧全局 trading_enabled。"""
    with Session(engine) as s, s.begin():
        # 即使残留旧全局 key='trading_enabled' 为 true，live 仍必须 fail-closed
        s.add(SystemFlag(key="trading_enabled", value="true"))
    with Session(engine) as s:
        assert trading_enabled(s, "paper")
        assert not trading_enabled(s, "live")
        assert not trading_enabled(s, "sim")

    # 仅开启 live 后，paper 熔断不得影响 live
    with Session(engine) as s, s.begin():
        enable_trading(s, "live")
        halt_trading(s, "paper mismatch", "paper")
    with Session(engine) as s:
        assert not trading_enabled(s, "paper")
        assert trading_enabled(s, "live")
        assert halt_reason(s, "paper") is not None
        assert halt_reason(s, "live") is None

    # live 熔断不得影响已重新开启的 paper
    with Session(engine) as s, s.begin():
        enable_trading(s, "paper")
        halt_trading(s, "live mismatch", "live")
    with Session(engine) as s:
        assert trading_enabled(s, "paper")
        assert not trading_enabled(s, "live")
        assert halt_reason(s, "live") is not None

    # 非严格 "true" 值（如 "yes"、空字符串）运行时必须 fail-closed
    for bad in ("yes", "", "TRUE", "1"):
        with Session(engine) as s, s.begin():
            s.get(SystemFlag, "trading_enabled:live").value = bad  # type: ignore[union-attr]
        with Session(engine) as s:
            assert not trading_enabled(s, "live")


def test_flag_key_rejects_unknown_mode() -> None:
    assert flag_key("trading_enabled", "paper") == "trading_enabled:paper"
    assert flag_key("halt_reason", "live") == "halt_reason:live"
    with pytest.raises(ValueError, match="未知交易模式"):
        flag_key("trading_enabled", "prod")


@pytest.mark.db
@needs_db
def test_record_snapshot_idempotent(engine: Engine) -> None:
    acct = AccountSnapshot(D("100"), D("1100"), D("100"), datetime.now(UTC))
    pos = {"SPY": Position("SPY", D(2), D("500"), D("1000"))}
    for _ in range(2):
        with Session(engine) as s, s.begin():
            record_snapshot(s, "paper", date(2026, 10, 28), acct, pos)
    with Session(engine) as s:
        assert expected_positions(s, "paper") == {"SPY": 2}
        assert s.query(PositionSnapshot).count() == 1


def test_compare_fractional_exact_and_diff_format() -> None:
    from quant.engine.reconcile import compare

    assert compare({"NVDA": D("0.00773")}, {"NVDA": D("0.007730")}) == []
    mismatches = compare({"NVDA": D("1.2345")}, {"NVDA": D("1.23456")})
    assert len(mismatches) == 1
    text = str(mismatches[0])
    assert "1.2345" in text and "1.23456" in text and "+0.00006" in text


def test_expected_positions_respects_newer_flat_account_snapshot_in_memory() -> None:
    """#167：空仓基准（仅 account_snapshots 有新日、position_snapshots 为 0 行）不回退旧持仓。"""
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(
        eng,
        tables=[
            Base.metadata.tables[AccountSnapshotRow.__tablename__],
            Base.metadata.tables[PositionSnapshot.__tablename__],
            Base.metadata.tables[Fill.__tablename__],
        ],
    )
    try:
        with Session(eng) as s, s.begin():
            # 12-22 持有旧仓位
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
            # 12-24 刷新为空仓基准：仅 account_snapshots 有当日行，position_snapshots 为 0 行
            s.add(
                AccountSnapshotRow(
                    snapshot_date=date(2026, 12, 24),
                    mode="live",
                    cash=D("3282.84"),
                    net_liquidation=D("3282.84"),
                )
            )
        with Session(eng) as s:
            assert expected_positions(s, "live") == {}

        # 空仓基准之后的新买入成交应正常累加
        with Session(eng) as s, s.begin():
            s.add(_fill("AMZN", "BUY", 2, datetime(2026, 12, 28, 15, tzinfo=UTC), mode="live"))
        with Session(eng) as s:
            assert expected_positions(s, "live") == {"AMZN": D("2")}
    finally:
        eng.dispose()


@pytest.mark.db
@needs_db
def test_reconcile_flat_baseline_after_manual_liquidation(engine: Engine) -> None:
    """#167（PostgreSQL 集成）：先有旧持仓快照，后 record_snapshot 写入空仓基准，对账应一致。"""
    old_acct = AccountSnapshot(D("2367.11"), D("3285.82"), D("2367.11"), datetime.now(UTC))
    old_pos = {"GOOG": Position("GOOG", D("1"), D("290"), D("291"))}
    flat_acct = AccountSnapshot(D("3282.84"), D("3282.84"), D("3282.84"), datetime.now(UTC))
    with Session(engine) as s, s.begin():
        record_snapshot(s, "live", date(2026, 12, 22), old_acct, old_pos)
        record_snapshot(s, "live", date(2026, 12, 24), flat_acct, {})
    with Session(engine) as s, s.begin():
        r = reconcile(s, FakeBroker({}), "live")
        assert r.ok and r.expected == {} and r.actual == {}
        assert halt_reason(s, "live") is None
