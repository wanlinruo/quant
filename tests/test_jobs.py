"""每日任务与调度：计划时间（纯函数）+ 需要 PostgreSQL 的幂等与端到端流程。"""

import os
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta, tzinfo
from decimal import Decimal
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from alembic import command
from alembic.config import Config
from pydantic import SecretStr
from sqlalchemy import Engine, create_engine, select
from sqlalchemy.orm import Session

from fakes import Clock, FakeBroker, Notes
from quant.core.calendar import get_calendar
from quant.core.settings import ScheduleSettings, Settings
from quant.data.pipeline import DataValidationError
from quant.data.providers.base import DataProvider, DataUnavailableError, normalize_bars
from quant.data.providers.massive import MassiveClient
from quant.data.store import ParquetStore
from quant.db.models import (
    AccountSnapshotRow,
    JobAttempt,
    JobRun,
    PositionSnapshot,
    Signal,
    SystemFlag,
)
from quant.engine.executor import ET
from quant.jobs import daily
from quant.jobs.daily import JobContext, daily_data, daily_report, daily_signal
from quant.jobs.runner import JobStopped, job_lock, job_status, run_job
from quant.jobs.scheduler import Scheduler, day_plan, execution_plan
from quant.market.job import MarketDataPending

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_URL = os.environ.get("QUANT_TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not DB_URL, reason="未设置 QUANT_TEST_DATABASE_URL")
D = Decimal
DAY = date(2026, 10, 28)  # 周三
NEXT = date(2026, 10, 29)
DRIFT = {"SPY": 0.0004, "QQQ": 0.0009, "TLT": 0.0001, "GLD": 0.0002, "SHY": 0.00008}


def et(d: date, hh: int, mm: int) -> datetime:
    return datetime(d.year, d.month, d.day, hh, mm, tzinfo=ET)


# ---- 计划时间 ----


def test_day_plan_regular() -> None:
    plan = dict(day_plan(DAY, ScheduleSettings(), get_calendar()))
    assert plan == {
        "daily_execute": et(DAY, 9, 50),
        "daily_report": et(DAY, 9, 50),
        "daily_data": et(DAY, 16, 30),
        "daily_signal": et(DAY, 17, 0),
        "market_data": et(NEXT, 0, 10),
        "market_extras": et(DAY, 21, 0),
        "stock_data": et(DAY, 21, 15),
    }
    names = [n for n, _ in day_plan(DAY, ScheduleSettings(), get_calendar())]
    assert names.index("daily_execute") < names.index("daily_report")


def test_day_plan_half_day_and_holiday() -> None:
    cal = get_calendar()
    half = date(2026, 11, 27)  # 感恩节次日，13:00 收盘
    plan = dict(day_plan(half, ScheduleSettings(), cal))
    assert plan["daily_data"] == et(half, 13, 30)
    assert plan["daily_signal"] == et(half, 14, 0)
    assert plan["daily_execute"] == et(half, 9, 50)
    assert day_plan(date(2026, 11, 26), ScheduleSettings(), cal) == []  # 感恩节休市
    assert day_plan(date(2026, 10, 31), ScheduleSettings(), cal) == []  # 周六


def test_day_plan_execute_not_before_open() -> None:
    plan = dict(day_plan(DAY, ScheduleSettings(daily_execute="09:00"), get_calendar()))
    assert plan["daily_execute"] == et(DAY, 9, 30)


@pytest.mark.parametrize("target", [date(2026, 10, 28), date(2026, 11, 25), date(2026, 11, 27)])
def test_market_execution_next_calendar_day_even_on_holiday_or_saturday(target: date) -> None:
    following = target + timedelta(days=1)
    cal = get_calendar()
    plan = execution_plan(following, ScheduleSettings(), cal)
    market = [(name, day, at) for name, day, at in plan if name == "market_data"]
    assert market == [("market_data", target, et(following, 0, 10))]
    assert dict(day_plan(target, ScheduleSettings(), cal))["market_data"] == et(following, 0, 10)
    if not cal.is_trading_day(following):
        assert len(plan) == 1  # 周六/假期只补上一交易日日线，不重跑交易任务


def test_market_midnight_follows_dst() -> None:
    cal = get_calendar()
    for day, utc_hour in [(date(2026, 10, 28), 4), (date(2026, 11, 4), 5)]:
        at = dict(day_plan(day, ScheduleSettings(), cal))["market_data"]
        assert at.astimezone(UTC).hour == utc_hour


# ---- 需要数据库 ----


class SeriesProvider(DataProvider):
    """固定起点生成的确定性日线；任意区间切片，结果一致。"""

    source = "fake"

    def __init__(self, scale: float = 1.0, last: date = DAY) -> None:
        cal = get_calendar()
        days = pd.DatetimeIndex(cal.trading_days(date(2023, 1, 3), last))
        self.frames = {}
        for sym, drift in DRIFT.items():
            rng = np.random.default_rng(sum(map(ord, sym)))
            px = 100 * np.cumprod(1 + rng.normal(drift, 0.005, len(days))) * scale
            self.frames[sym] = normalize_bars(
                pd.DataFrame(
                    {
                        "open": px,
                        "high": px * 1.005,
                        "low": px * 0.995,
                        "close": px,
                        "adj_close": px,
                        "volume": np.full(len(days), 1000, dtype="int64"),
                    },
                    index=days,
                )
            )

    def daily_bars(self, symbol: str, start: date, end: date) -> pd.DataFrame:
        df = self.frames[symbol]
        return df[(df.index >= pd.Timestamp(start)) & (df.index <= pd.Timestamp(end))]


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> Iterator[Engine]:
    assert DB_URL
    monkeypatch.setenv("QUANT_DATABASE_URL", DB_URL)
    monkeypatch.setenv("TRADING_MODE", "paper")
    cfg = Config(os.path.join(REPO, "alembic.ini"))
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    eng = create_engine(DB_URL)
    with Session(eng) as s, s.begin():
        s.get(SystemFlag, "trading_enabled:paper").value = "true"  # type: ignore[union-attr]
    try:
        yield eng
    finally:
        with Session(eng) as s, s.begin():
            for m in ("live", "sim"):
                flag = s.get(SystemFlag, f"trading_enabled:{m}")
                if flag is not None:
                    flag.value = "false"
        eng.dispose()


def make_ctx(engine: Engine, tmp_path: Path, **kw: object) -> JobContext:
    settings = Settings(
        broker="tiger",
        data_dir=tmp_path,
        risk={"symbol_whitelist": list(DRIFT), "max_order_usd": "150000"},
    )
    args: dict[str, object] = {"provider": SeriesProvider(), "notifier": Notes(), **kw}
    clock = args.pop("clock", None)
    ctx = JobContext(settings, engine, store=ParquetStore(tmp_path), **args)  # type: ignore[arg-type]
    if isinstance(clock, Clock):
        ctx.now, ctx.sleep = clock.now, clock.sleep
    else:
        ctx.sleep = lambda s: None
    return ctx


@pytest.mark.parametrize(
    ("reference", "difference_is_current", "accepted"),
    [
        ((646.95, 150.49), False, True),
        ((646.95, 150.55), False, False),  # NVDA 与两边都在容差内
        ((646.95, None), False, False),
        (None, False, False),
        ((646.95, 150.49), True, False),
    ],
)
def test_daily_data_checks_historical_disagreement_with_massive(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    reference: tuple[float, float | None] | None,
    difference_is_current: bool,
    accepted: bool,
) -> None:
    as_of = date(2026, 12, 3)
    disputed = as_of if difference_is_current else date(2026, 11, 27)

    class TigerSeries(SeriesProvider):
        source = "tiger"

    class SinaSeries(SeriesProvider):
        source = "sina"

    primary = TigerSeries(last=as_of)
    secondary = SinaSeries(last=as_of)
    for symbol, close, secondary_close in [
        ("MU", 646.95, 653.53),
        ("NVDA", 150.49, 150.65),
    ]:
        bars = primary.frames["SPY"].copy()
        bars[["open", "high", "low", "close", "adj_close"]] = close
        primary.frames[symbol] = bars
        secondary.frames[symbol] = bars.copy()
        secondary.frames[symbol].loc[pd.Timestamp(disputed), "close"] = secondary_close
    monkeypatch.setattr(daily, "_symbols", lambda ctx: ["MU", "NVDA"])
    monkeypatch.setattr(daily, "sync_strategy_extras", lambda ctx, day: ([], []))
    requests: list[date] = []

    def grouped_daily(client: MassiveClient, day: date) -> pd.DataFrame:
        requests.append(day)
        if reference is None:
            raise DataUnavailableError("Massive unavailable")
        return pd.DataFrame({"symbol": ["MU", "NVDA"], "close": list(reference)})

    monkeypatch.setattr(MassiveClient, "grouped_daily", grouped_daily)
    with create_engine("sqlite://").connect() as connection:
        ctx = make_ctx(connection.engine, tmp_path, provider=primary, secondary=secondary)
        ctx.settings = ctx.settings.model_copy(
            update={"trading_mode": "paper", "massive_api_key": SecretStr("test-only")}
        )
        if accepted:
            summary = daily_data(ctx, as_of)
            assert "Massive" in summary
            assert "646.95" in caplog.text and "653.53" in caplog.text
            assert "150.49" in caplog.text and "150.65" in caplog.text
            assert ctx.store.read_bars("MU", disputed, disputed).iloc[0]["close"] == 646.95
        else:
            with pytest.raises(DataValidationError, match="source_diff") as error:
                daily_data(ctx, as_of)
            assert any(i.symbol == "NVDA" and i.day == disputed for i in error.value.report.issues)
    assert requests == ([] if difference_is_current else [disputed])


def status(engine: Engine, name: str, d: date) -> str | None:
    with Session(engine) as s:
        return s.scalar(
            select(JobRun.status).where(JobRun.job_name == name, JobRun.trade_date == d)
        )


@pytest.mark.db
@needs_db
class TestRunJob:
    def test_success_then_skipped(self, engine: Engine) -> None:
        calls: list[int] = []

        def job() -> str:
            calls.append(1)
            return "ok"

        n = Notes()
        assert run_job(engine, "daily_data", DAY, job, n, mode="paper") == "success"
        assert run_job(engine, "daily_data", DAY, job, n, mode="paper") == "skipped"
        assert calls == [1] and status(engine, "daily_data", DAY) == "success"

    def test_failure_notifies_and_needs_manual_rerun(self, engine: Engine) -> None:
        n = Notes()

        def boom() -> str:
            raise RuntimeError("数据源超时")

        assert run_job(engine, "daily_data", DAY, boom, n, mode="paper") == "failed"
        assert "数据源超时" in n.sent[-1][1]
        with Session(engine) as s:
            row = s.scalars(select(JobRun)).one()
            assert row.status == "failed" and "RuntimeError" in (row.error or "")
        assert run_job(engine, "daily_data", DAY, lambda: "ok", n, mode="paper") == "skipped"
        assert (
            run_job(engine, "daily_data", DAY, lambda: "ok", n, mode="paper", rerun_failed=True)
            == "success"
        )

    def test_quiet_errors_not_notified_twice(self, engine: Engine) -> None:
        n = Notes()

        def stopped() -> str:
            raise JobStopped("熔断")

        assert run_job(engine, "daily_execute", DAY, stopped, n, mode="paper") == "failed"
        assert n.sent == []

    def test_stale_running_is_rerun(self, engine: Engine) -> None:
        with Session(engine) as s, s.begin():
            s.add(JobRun(mode="paper", job_name="daily_execute", trade_date=DAY, status="running",
                         started_at=datetime.now(UTC)))  # fmt: skip
        assert (
            run_job(engine, "daily_execute", DAY, lambda: "ok", Notes(), mode="paper") == "success"
        )

    def test_locked(self, engine: Engine) -> None:
        with job_lock(engine, "daily_execute", DAY, "paper") as got:
            assert got
            assert (
                run_job(engine, "daily_execute", DAY, lambda: "ok", Notes(), mode="paper")
                == "locked"
            )
        assert status(engine, "daily_execute", DAY) is None


@pytest.mark.db
@needs_db
class TestDailyJobs:
    def test_data_then_signal(self, engine: Engine, tmp_path: Path) -> None:
        ctx = make_ctx(engine, tmp_path)
        run_job(engine, "daily_data", DAY, lambda: daily_data(ctx, DAY), ctx.notifier, mode="paper")
        assert status(engine, "daily_data", DAY) == "success"
        assert ParquetStore(tmp_path).read_bars("QQQ").index[-1].date() == DAY
        text = daily_signal(ctx, DAY)
        with Session(engine) as s:
            sig = s.scalars(select(Signal)).one()
        assert sig.signal_date == DAY and sig.data_as_of == DAY
        assert sig.target_weights == {"QQQ": 1.0}  # 合成数据中 QQQ 动量最强
        assert "QQQ 100%" in text
        title, body, _ = ctx.notifier.sent[-1]  # type: ignore[attr-defined]
        assert "信号" in title and f"{NEXT} 09:50 ET" in body

    def test_signal_requires_data_job(self, engine: Engine, tmp_path: Path) -> None:
        with pytest.raises(RuntimeError, match="daily_data 未成功"):
            daily_signal(make_ctx(engine, tmp_path), DAY)

    def test_data_waits_for_today(self, engine: Engine, tmp_path: Path) -> None:
        # 第一次拉取还没有当日数据，等待后重试成功
        early, full = SeriesProvider(last=date(2026, 10, 27)), SeriesProvider()

        class Late(DataProvider):
            source = "fake"
            calls = 0

            def daily_bars(self, symbol: str, start: date, end: date) -> pd.DataFrame:
                p = early if Late.calls < len(DRIFT) else full
                Late.calls += 1
                return p.daily_bars(symbol, start, end)

        slept: list[float] = []
        ctx = make_ctx(engine, tmp_path, provider=Late())
        ctx.sleep = slept.append
        daily_data(ctx, DAY)
        assert slept == [daily.DATA_RETRY_SECONDS]

    def test_data_source_mismatch_fails(self, engine: Engine, tmp_path: Path) -> None:
        ctx = make_ctx(engine, tmp_path, secondary=SeriesProvider(scale=1.01))
        with pytest.raises(DataValidationError, match="source_diff"):
            daily_data(ctx, DAY)

    def test_report_snapshot_when_consistent(self, engine: Engine, tmp_path: Path) -> None:
        with Session(engine) as s, s.begin():
            s.add(
                AccountSnapshotRow(
                    snapshot_date=date(2026, 10, 27),
                    mode="paper",
                    cash=D("1000"),
                    net_liquidation=D("1000"),
                )
            )
        broker = FakeBroker(Clock(), "1100", {})
        ctx = make_ctx(engine, tmp_path, broker_factory=lambda: broker)
        assert daily_report(ctx, DAY).startswith("净值")
        _, body, _ = ctx.notifier.sent[-1]  # type: ignore[attr-defined]
        assert "当日收益：+10.00%（+100.00，较 2026-10-27）" in body
        assert "累计收益：+10.00%（+100.00，自 2026-10-27）" in body
        assert "收益口径：账户净值变化，未调整入金和出金" in body
        with Session(engine) as s:
            rows = s.scalars(
                select(AccountSnapshotRow).order_by(AccountSnapshotRow.snapshot_date)
            ).all()
            assert [row.snapshot_date for row in rows] == [date(2026, 10, 27), DAY]

    def test_report_mismatch_halts(self, engine: Engine, tmp_path: Path) -> None:
        broker = FakeBroker(Clock(), "1000", {"SPY": 5})
        ctx = make_ctx(engine, tmp_path, broker_factory=lambda: broker)
        with pytest.raises(JobStopped):
            daily_report(ctx, DAY)
        _, body, _ = ctx.notifier.sent[-1]  # type: ignore[attr-defined]
        assert "对账不一致" in body and "关（不下单）" in body
        with Session(engine) as s:
            assert s.scalars(select(PositionSnapshot)).all() == []

    def test_sim_mode_skips_broker_jobs(self, engine: Engine, tmp_path: Path) -> None:
        ctx = make_ctx(engine, tmp_path)
        assert "跳过" in daily.daily_execute(ctx, DAY)
        assert "跳过" in daily_report(ctx, DAY)


@pytest.mark.db
@needs_db
def test_end_to_end_two_days(engine: Engine, tmp_path: Path) -> None:
    """D 日收盘后：数据 → 信号；D+1 09:50：执行 → 日报。重复触发不会重复下单。"""
    clock = Clock(et(DAY, 16, 31).astimezone(UTC))
    broker = FakeBroker(clock, "100000", {})
    broker.prices = {s: D("100") for s in DRIFT}
    ctx = make_ctx(engine, tmp_path, clock=clock, broker_factory=lambda: broker)
    sched = Scheduler(ctx)

    assert sched.tick() == [("daily_data", "success")]  # 17:00 前不生成信号
    clock.t = et(DAY, 17, 1).astimezone(UTC)
    assert sched.tick() == [("daily_signal", "success")]
    assert sched.tick() == []

    clock.t = et(NEXT, 9, 51).astimezone(UTC)
    broker.quote_time = clock.t
    assert sched.tick() == [("daily_execute", "success"), ("daily_report", "success")]
    assert [(o.symbol, o.side.value) for o in broker.placed] == [("QQQ", "BUY")]
    assert broker.pos["QQQ"] > 0

    # 进程重启（新 Scheduler）后同一天再次触发：job_runs 已成功，不会重复下单
    assert Scheduler(ctx).tick() == [("daily_execute", "skipped"), ("daily_report", "skipped")]
    assert len(broker.placed) == 1
    with Session(engine) as s:
        snap = s.scalars(select(PositionSnapshot)).one()
        assert (snap.snapshot_date, snap.symbol, snap.qty) == (NEXT, "QQQ", broker.pos["QQQ"])


@pytest.mark.db
@needs_db
def test_missed_execution_window(engine: Engine, tmp_path: Path) -> None:
    clock = Clock(et(NEXT, 15, 45).astimezone(UTC))  # 已过 15:30 截止
    broker = FakeBroker(clock, "100000", {})
    ctx = make_ctx(engine, tmp_path, clock=clock, broker_factory=lambda: broker)
    with Session(engine) as s, s.begin():
        s.add(Signal(mode="paper", strategy="etf_momentum", signal_date=DAY,
                     target_weights={"QQQ": 1.0}, data_as_of=DAY))  # fmt: skip
    assert Scheduler(ctx).tick() == []
    assert broker.placed == [] and status(engine, "daily_execute", NEXT) is None
    title, _, _ = ctx.notifier.sent[-1]  # type: ignore[attr-defined]
    assert "错过执行" in title


@pytest.fixture
def market_clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """数据库任务时间也使用同一时钟，覆盖跨重启的持久化重试间隔。"""
    from quant.jobs import runner

    clock = Clock(et(NEXT, 0, 10).astimezone(UTC))
    monkeypatch.setenv("QUANT_MASSIVE_API_KEY", "test-only")

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> "FixedDatetime":
            return cls.fromtimestamp(clock.now().timestamp(), tz)

    monkeypatch.setattr(runner, "datetime", FixedDatetime)
    # 只测试调度，不触发任何数据源、券商、策略或真实通知。
    for name in daily.JOB_FUNCS:
        monkeypatch.setitem(daily.JOB_FUNCS, name, lambda ctx, d: "test-only")
    return clock


@pytest.mark.db
@needs_db
def test_market_retry_survives_restart_and_recovers(
    engine: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    market_clock: Clock,
) -> None:
    ctx = make_ctx(engine, tmp_path, clock=market_clock)
    calls: list[date] = []

    def market(ctx: JobContext, d: date) -> str:
        calls.append(d)
        if len(calls) == 1:
            raise MarketDataPending("目标日日线未发布，保留旧快照")
        return "目标日与覆盖率已达标"

    monkeypatch.setitem(daily.JOB_FUNCS, "market_data", market)
    sched = Scheduler(ctx)
    assert ("market_data", "failed") in sched.tick()
    assert "MarketDataPending" in ctx.notifier.sent[-1][1]  # type: ignore[attr-defined]
    market_clock.t += timedelta(minutes=15, seconds=-1)
    assert not any(n == "market_data" for n, _ in Scheduler(ctx).tick())
    market_clock.t += timedelta(seconds=1)
    assert ("market_data", "success") in Scheduler(ctx).tick()
    assert len(calls) == 2
    assert ("market_data", "skipped") in Scheduler(ctx).tick()
    with Session(engine) as s:
        attempts = s.scalars(select(JobAttempt).where(JobAttempt.job_name == "market_data")
                            .order_by(JobAttempt.attempt)).all()  # fmt: skip
        assert [a.result for a in attempts] == ["failed", "success"]
        assert job_status(s, "market_data", DAY, ctx.mode) == "success"


@pytest.mark.db
@needs_db
def test_market_retries_bounded_without_blocking_other_jobs(
    engine: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    market_clock: Clock,
) -> None:
    ctx = make_ctx(engine, tmp_path, clock=market_clock)
    ctx.settings = ctx.settings.model_copy(
        update={"schedule": ctx.settings.schedule.model_copy(update={"market_extras": "00:30"})}
    )
    extras: list[date] = []

    def pending(ctx: JobContext, d: date) -> str:
        raise MarketDataPending("暂未就绪")

    def extra(ctx: JobContext, d: date) -> str:
        extras.append(d)
        return "ok"

    monkeypatch.setitem(daily.JOB_FUNCS, "market_data", pending)
    monkeypatch.setitem(daily.JOB_FUNCS, "market_extras", extra)
    sched = Scheduler(ctx)
    for i in range(4):
        market_clock.t = et(NEXT, 0, 10).astimezone(UTC) + timedelta(minutes=15 * i)
        assert ("market_data", "failed") in sched.tick()
    assert extras == [NEXT]  # 其他到点任务未被等待重试阻塞
    market_clock.t += timedelta(minutes=15)
    assert not any(n == "market_data" for n, _ in Scheduler(ctx).tick())
    with Session(engine) as s:
        assert (
            len(s.scalars(select(JobAttempt).where(JobAttempt.job_name == "market_data")).all())
            == 4
        )
    assert len(ctx.notifier.sent) == 4  # type: ignore[attr-defined]


@pytest.mark.db
@needs_db
@pytest.mark.parametrize("kind", ["auth", "unexpected", "trade", "next_day", "race"])
def test_market_retry_does_not_retry_other_failures(
    engine: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    market_clock: Clock,
    kind: str,
) -> None:
    from quant.data.providers.massive import MassiveAuthError
    from quant.jobs.scheduler import market_retry_due

    ctx = make_ctx(engine, tmp_path, clock=market_clock)
    name = "daily_execute" if kind == "trade" else "market_data"

    def failed() -> str:
        if kind == "auth":
            raise MassiveAuthError("invalid key")
        if kind == "unexpected":
            raise OSError("disk full")
        raise MarketDataPending("暂未就绪")

    run_job(engine, name, DAY, failed, ctx.notifier, mode=ctx.mode)
    market_clock.t += timedelta(minutes=15 if kind != "race" else 14)
    if kind == "next_day":
        market_clock.t += timedelta(days=1)
    # 在任务锁内复核：即使调度器此前认为可重试，最新次数/完成时间仍能阻止重复运行。
    assert (
        run_job(
            engine,
            name,
            DAY,
            lambda: pytest.fail("must not retry"),
            ctx.notifier,
            mode=ctx.mode,
            retry_failed=lambda s, row: market_retry_due(s, row, market_clock.now()),
        )
        == "skipped"
    )


@pytest.mark.db
@needs_db
def test_market_retry_respects_half_day_and_weekend(
    engine: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    market_clock: Clock,
) -> None:
    ctx = make_ctx(engine, tmp_path, clock=market_clock)
    half = date(2026, 11, 27)
    market_clock.t = et(half + timedelta(days=1), 0, 10).astimezone(UTC)

    def pending(ctx: JobContext, d: date) -> str:
        raise MarketDataPending("暂未就绪")

    monkeypatch.setitem(daily.JOB_FUNCS, "market_data", pending)
    sched = Scheduler(ctx)
    assert ("market_data", "failed") in sched.tick()
    market_clock.t += timedelta(minutes=15)
    assert ("market_data", "failed") in Scheduler(ctx).tick()
    market_clock.t = et(date(2026, 11, 29), 0, 10).astimezone(UTC)
    assert Scheduler(ctx).tick() == []


@pytest.mark.db
@needs_db
def test_market_legacy_evening_failures_do_not_exhaust_next_day_window(
    engine: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    market_clock: Clock,
) -> None:
    ctx = make_ctx(engine, tmp_path, clock=market_clock)

    def pending() -> str:
        raise MarketDataPending("旧版本过早请求")

    for i in range(4):
        market_clock.t = et(DAY, 20, 30).astimezone(UTC) + timedelta(minutes=i * 15)
        assert (
            run_job(
                engine, "market_data", DAY, pending, ctx.notifier, mode=ctx.mode, rerun_failed=True
            )
            == "failed"
        )
    market_clock.t = et(NEXT, 0, 9).astimezone(UTC)
    assert Scheduler(ctx).tick() == []
    calls: list[date] = []

    def recovered(ctx: JobContext, day: date) -> str:
        calls.append(day)
        return "目标日已就绪"

    monkeypatch.setitem(daily.JOB_FUNCS, "market_data", recovered)
    market_clock.t += timedelta(minutes=1)
    assert Scheduler(ctx).tick() == [("market_data", "success")]
    assert calls == [DAY]
    with Session(engine) as s:
        rows = s.scalars(select(JobAttempt).where(JobAttempt.job_name == "market_data")
                         .order_by(JobAttempt.attempt)).all()  # fmt: skip
        assert [r.result for r in rows] == ["failed"] * 4 + ["success"]


@pytest.mark.db
@needs_db
def test_market_does_not_run_in_evening_or_delay_morning_execution(
    engine: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    market_clock: Clock,
) -> None:
    ctx = make_ctx(engine, tmp_path, clock=market_clock)

    def forbidden(ctx: JobContext, day: date) -> str:
        pytest.fail("不可在免费源时间窗口外或临近交易时段启动市场补数")

    monkeypatch.setitem(daily.JOB_FUNCS, "market_data", forbidden)
    market_clock.t = et(DAY, 20, 30).astimezone(UTC)
    assert not any(n == "market_data" for n, _ in Scheduler(ctx).tick())
    market_clock.t = et(NEXT, 9, 49).astimezone(UTC)
    assert Scheduler(ctx).tick() == []
    market_clock.t += timedelta(minutes=1)
    assert Scheduler(ctx).tick() == [("daily_execute", "success"), ("daily_report", "success")]


# ---- 组合策略接入（#47 第二份计划任务 5） ----

MONTH_END = date(2026, 10, 30)  # 10 月最后一个交易日
COMBO_PARAMS = {
    "swing": {"stocks": ["TLT", "GLD"], "trend_ma": 20, "support_ma": 5, "exit_ma": 3,
              "replay_days": 60},
}  # fmt: skip
UNIVERSE_CSV = 'date,tickers\n2026-08-01,"AAA,BBB,CCC"\n'


class TigerLike(SeriesProvider):
    """主数据源（老虎）：日线 + 拆股记录 + 财报日历。"""

    def __init__(self, last: date = DAY) -> None:
        super().__init__(last=last)
        self.earnings_calls = 0

    def splits(
        self, symbols: object, start: date, end: date
    ) -> dict[str, list[tuple[date, float]]]:
        return {}

    def earnings_calendar(
        self, symbols: object, start: date, end: date, cal: object
    ) -> dict[str, list[date]]:
        self.earnings_calls += 1
        return {"TLT": [date(2026, 11, 20)]}


class UniverseFake(DataProvider):
    """候选池（新浪）：AAA 稳步上涨且放量，BBB 平，CCC 下跌。"""

    source = "sina"

    def __init__(self, last: date = DAY, fail: tuple[str, ...] = ()) -> None:
        self.fail = set(fail)
        self.calls: list[tuple[str, date]] = []
        days = pd.DatetimeIndex(get_calendar().trading_days(date(2023, 1, 3), last))
        t = np.arange(len(days))
        drift = {"AAA": 0.003, "BBB": 0.0, "CCC": -0.001}
        self.frames = {
            s: normalize_bars(pd.DataFrame(
                {"open": 50 * (1 + g) ** t, "high": 50 * (1 + g) ** t * 1.01,
                 "low": 50 * (1 + g) ** t * 0.99, "close": 50 * (1 + g) ** t,
                 "volume": np.linspace(1e6, 3e6, len(days)).astype("int64")},
                index=days,
            ))
            for s, g in drift.items()
        }  # fmt: skip

    def daily_bars(self, symbol: str, start: date, end: date) -> pd.DataFrame:
        from quant.data.providers.base import DataUnavailableError

        self.calls.append((symbol, end))
        if symbol in self.fail:
            raise DataUnavailableError(symbol)
        df = self.frames[symbol]
        return df[(df.index >= pd.Timestamp(start)) & (df.index <= pd.Timestamp(end))].assign(
            adj_close=float("nan")
        )


def combo_ctx(engine: Engine, tmp_path: Path, last: date = DAY, **kw: object) -> JobContext:
    from quant.data.universe import constituents_path

    path = constituents_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(UNIVERSE_CSV, encoding="utf-8")
    settings = Settings(
        broker="tiger",
        data_dir=tmp_path,
        data={"primary": "tiger", "universe": "sina"},
        strategy={"name": "combo", "params": COMBO_PARAMS},
        risk={"symbol_whitelist": list(DRIFT), "max_order_usd": "150000"},
    )
    args: dict[str, object] = {
        "provider": TigerLike(last=last),
        "universe_provider": UniverseFake(last=last),
        "notifier": Notes(),
        **kw,
    }
    ctx = JobContext(settings, engine, store=ParquetStore(tmp_path), **args)  # type: ignore[arg-type]
    ctx.sleep = lambda s: None
    return ctx


def test_universe_requires_tiger_primary() -> None:
    with pytest.raises(ValueError, match=r"data\.universe=sina 需要 data\.primary=tiger"):
        Settings(broker="tiger", data={"primary": "yfinance", "universe": "sina"})
    assert (
        Settings(broker="tiger", data={"primary": "tiger", "universe": "sina"}).data.universe
        == "sina"
    )


def test_store_field_loader_prefers_first_store(tmp_path: Path) -> None:
    from quant.data.universe_bars import universe_store
    from quant.engine.backtester import store_field_loader

    main, uni = ParquetStore(tmp_path), universe_store(tmp_path)
    p = SeriesProvider()
    main.write_bars("SPY", p.daily_bars("SPY", date(2026, 10, 1), DAY), "fake")
    uni.write_bars(
        "SPY", SeriesProvider(scale=2.0).daily_bars("SPY", date(2026, 10, 1), DAY), "sina"
    )
    uni.write_bars("QQQ", p.daily_bars("QQQ", date(2026, 10, 1), DAY), "sina")
    load = store_field_loader([main, uni])
    close = load(["SPY", "QQQ", "ZZZ"], "close", date(2026, 10, 1), DAY)
    assert list(close.columns) == ["SPY", "QQQ", "ZZZ"]
    assert close["SPY"].iloc[-1] == pytest.approx(p.frames["SPY"]["adj_close"].iloc[-1])
    assert close["QQQ"].notna().all() and close["ZZZ"].isna().all()


@pytest.mark.db
@needs_db
class TestComboJobs:
    def test_etf_momentum_unchanged(self, engine: Engine, tmp_path: Path) -> None:
        uni = UniverseFake()
        ctx = make_ctx(engine, tmp_path, universe_provider=uni)
        daily_data(ctx, DAY)
        assert uni.calls == []
        assert not (tmp_path / "universe").exists()

    def test_mid_month_syncs_to_previous_month_end(self, engine: Engine, tmp_path: Path) -> None:
        ctx = combo_ctx(engine, tmp_path)
        text = daily_data(ctx, DAY)
        uni = ctx.universe_provider
        assert {end for _, end in uni.calls} == {date(2026, 9, 30)}  # type: ignore[union-attr]
        assert "覆盖率" in text
        assert ctx.provider.earnings_calls == 1  # type: ignore[attr-defined]

    def test_month_end_syncs_to_today(self, engine: Engine, tmp_path: Path) -> None:
        ctx = combo_ctx(engine, tmp_path, last=MONTH_END)
        daily_data(ctx, MONTH_END)
        assert {end for _, end in ctx.universe_provider.calls} == {MONTH_END}  # type: ignore[union-attr]

    def test_low_coverage_fails(self, engine: Engine, tmp_path: Path) -> None:
        ctx = combo_ctx(engine, tmp_path, universe_provider=UniverseFake(fail=("BBB",)))
        with pytest.raises(DataValidationError, match="覆盖率"):
            daily_data(ctx, DAY)

    def test_combo_signal_includes_momentum_stock(self, engine: Engine, tmp_path: Path) -> None:
        ctx = combo_ctx(engine, tmp_path)
        run_job(engine, "daily_data", DAY, lambda: daily_data(ctx, DAY), ctx.notifier, mode="paper")
        daily_signal(ctx, DAY)
        with Session(engine) as s:
            sig = s.scalars(select(Signal)).one()
        assert sig.strategy == "combo"
        assert sig.target_weights["AAA"] == pytest.approx(
            0.4 * 0.25
        )  # 动量仓第一名，来自候选池目录
        assert "BBB" not in sig.target_weights and "CCC" not in sig.target_weights


class FailingEarnings(TigerLike):
    def earnings_calendar(
        self, symbols: object, start: date, end: date, cal: object
    ) -> dict[str, list[date]]:
        from quant.data.providers.base import DataUnavailableError

        raise DataUnavailableError("老虎财报日历超时")


class NoEarnings(TigerLike):
    def earnings_calendar(
        self, symbols: object, start: date, end: date, cal: object
    ) -> dict[str, list[date]]:
        return {}


@pytest.mark.db
@needs_db
class TestComboReviewFixes:
    def test_ranking_inputs_frozen_within_month(self, engine: Engine, tmp_path: Path) -> None:
        from quant.data.universe import constituents_path
        from quant.jobs.daily import build_context

        ctx = combo_ctx(engine, tmp_path, last=NEXT)
        daily_data(ctx, DAY)
        # 数据集事后补录了 09-15 生效的 DDD（早于调仓日 09-30）
        constituents_path(tmp_path).write_text(
            UNIVERSE_CSV + '2026-09-15,"AAA,BBB,CCC,DDD"\n', encoding="utf-8"
        )
        uni = UniverseFake(last=NEXT)
        ctx.universe_provider = uni
        daily_data(ctx, NEXT)
        assert uni.calls == []  # 月内不再拉取候选池
        u = build_context(ctx, NEXT).universe
        assert u is not None and u.members(date(2026, 9, 30)) == {"AAA", "BBB", "CCC"}

    def test_earnings_failure_uses_local_file(self, engine: Engine, tmp_path: Path) -> None:
        ctx = combo_ctx(engine, tmp_path, last=NEXT)
        daily_data(ctx, DAY)  # 写入本地财报日
        ctx.provider = FailingEarnings(last=NEXT)
        daily_data(ctx, NEXT)  # 不失败
        assert any("财报日历" in body for _, body, _ in ctx.notifier.sent)  # type: ignore[attr-defined]

    def test_earnings_failure_without_local_file_fails(
        self, engine: Engine, tmp_path: Path
    ) -> None:
        from quant.data.providers.base import DataUnavailableError

        ctx = combo_ctx(engine, tmp_path, provider=FailingEarnings())
        with pytest.raises(DataUnavailableError):
            daily_data(ctx, DAY)

    def test_missing_earnings_dates_warned(self, engine: Engine, tmp_path: Path) -> None:
        ctx = combo_ctx(engine, tmp_path, provider=NoEarnings())
        daily_data(ctx, DAY)
        bodies = [body for _, body, _ in ctx.notifier.sent]  # type: ignore[attr-defined]
        assert any("TLT" in b and "GLD" in b and "财报日" in b for b in bodies)


class LateUniverse(UniverseFake):
    """第一轮只有前一交易日的数据（当日未出），之后完整。"""

    def __init__(self, last: date) -> None:
        super().__init__(last=last)
        self.rounds = 0

    def daily_bars(self, symbol: str, start: date, end: date) -> pd.DataFrame:
        if symbol == "AAA":
            self.rounds += 1
        if self.rounds <= 1:
            end = get_calendar().previous_trading_day(end)
        return super().daily_bars(symbol, start, end)


@pytest.mark.db
@needs_db
class TestUniverseNotReady:
    def test_waits_for_today_on_rebalance_day(self, engine: Engine, tmp_path: Path) -> None:
        ctx = combo_ctx(engine, tmp_path, last=MONTH_END, universe_provider=LateUniverse(MONTH_END))
        slept: list[float] = []
        ctx.sleep = slept.append
        text = daily_data(ctx, MONTH_END)
        assert daily.DATA_RETRY_SECONDS in slept
        assert "覆盖率 100.0%" in text

    def test_today_filled_from_delayed_quotes(self, engine: Engine, tmp_path: Path) -> None:
        # 新浪当日未出时用主数据源（老虎）延迟行情补齐当日一根：不必等待重试（#53）
        class WithDelayed(TigerLike):
            def __init__(self, last: date) -> None:
                super().__init__(last=last)
                self.delayed_calls: list[list[str]] = []

            def delayed_bars(
                self, symbols: list[str], d: date, cal: object
            ) -> dict[str, pd.DataFrame]:
                self.delayed_calls.append(list(symbols))
                full = UniverseFake(last=d).frames
                return {s: full[s][full[s].index == pd.Timestamp(d)] for s in symbols}

        late = LateUniverse(MONTH_END)
        late.rounds = -10_000  # 始终只到前一交易日
        primary = WithDelayed(MONTH_END)
        ctx = combo_ctx(engine, tmp_path, last=MONTH_END, provider=primary,
                        universe_provider=late)  # fmt: skip
        slept: list[float] = []
        ctx.sleep = slept.append
        text = daily_data(ctx, MONTH_END)
        assert slept == [] and "覆盖率 100.0%" in text
        assert primary.delayed_calls == [["AAA", "BBB", "CCC"]]


@pytest.mark.db
@needs_db
class TestModeAndAttempts:
    """#65：信号与任务记录按账户区分；每次执行留一条尝试记录；财报覆盖全部持仓。"""

    def test_run_job_records_attempts(self, engine: Engine) -> None:
        def boom() -> str:
            raise RuntimeError("第一行\n第二行")

        n = Notes()
        assert run_job(engine, "daily_data", DAY, boom, n, mode="paper") == "failed"
        assert run_job(engine, "daily_data", DAY, lambda: "ok", n, mode="paper",
                       rerun_failed=True) == "success"  # fmt: skip
        with Session(engine) as s:
            rows = s.scalars(select(JobAttempt).order_by(JobAttempt.attempt)).all()
            runs = s.scalars(select(JobRun)).all()
        assert [(r.attempt, r.result) for r in rows] == [(1, "failed"), (2, "success")]
        assert rows[0].error == "RuntimeError: 第一行" and rows[0].finished_at is not None
        assert rows[1].error is None and len(runs) == 1 and runs[0].mode == "paper"

    def test_run_job_isolated_by_mode(self, engine: Engine) -> None:
        n = Notes()
        assert run_job(engine, "daily_data", DAY, lambda: "ok", n, mode="paper") == "success"
        assert run_job(engine, "daily_data", DAY, lambda: "ok", n, mode="live") == "success"
        with Session(engine) as s:
            assert job_status(s, "daily_data", DAY, "live") == "success"
            assert job_status(s, "daily_data", DAY, "sim") is None

    def test_daily_signal_writes_mode_and_detail(self, engine: Engine, tmp_path: Path) -> None:
        ctx = combo_ctx(engine, tmp_path)
        run_job(engine, "daily_data", DAY, lambda: daily_data(ctx, DAY), ctx.notifier,
                mode=ctx.mode)  # fmt: skip
        with Session(engine) as s, s.begin():
            s.add(Signal(mode="live", strategy="combo", signal_date=DAY, data_as_of=DAY,
                         target_weights={"ZZZ": 1.0}))  # fmt: skip
        daily_signal(ctx, DAY)
        with Session(engine) as s:
            rows = {r.mode: r for r in s.scalars(select(Signal))}
        assert rows["live"].target_weights == {"ZZZ": 1.0}  # 另一账户的信号不被覆盖
        sig = rows[ctx.mode]
        assert sig.detail is not None and sig.detail["timing_factor"] in (0.5, 1.0)
        assert sig.detail["momentum_rank"][0] == "AAA"
        assert set(sig.detail["sleeves"]) == {"momentum", "swing"}

    def test_earnings_watchlist_includes_positions_and_targets(self, engine: Engine) -> None:
        with Session(engine) as s, s.begin():
            s.add_all([
                PositionSnapshot(snapshot_date=DAY, mode="paper", symbol="MSFT", qty=1,
                                 avg_cost=Decimal(1), market_value=Decimal(1)),
                PositionSnapshot(snapshot_date=DAY, mode="live", symbol="ORCL", qty=1,
                                 avg_cost=Decimal(1), market_value=Decimal(1)),
                Signal(mode="paper", strategy="combo", signal_date=DAY, data_as_of=DAY,
                       target_weights={"AMD": 0.1, "NVDA": 0.2}),
            ])  # fmt: skip
        with Session(engine) as s:
            got = daily.earnings_watchlist(s, "paper", ["NVDA", "AAPL"])
        assert got == ["AAPL", "AMD", "MSFT", "NVDA"]

    def test_missing_earnings_warning_only_for_strategy_symbols(
        self, engine: Engine, tmp_path: Path
    ) -> None:
        with Session(engine) as s, s.begin():
            s.add(PositionSnapshot(snapshot_date=DAY, mode="paper", symbol="SPY", qty=1,
                                   avg_cost=Decimal(1), market_value=Decimal(1)))  # fmt: skip
        ctx = combo_ctx(engine, tmp_path, provider=NoEarnings())
        daily_data(ctx, DAY)
        bodies = [body for _, body, _ in ctx.notifier.sent]  # type: ignore[attr-defined]
        warned = [b for b in bodies if "财报日" in b]
        assert warned and all("SPY" not in b for b in warned)

    def test_account_only_live_signal_depends_on_paper_data_owner(
        self, engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """live(account_only) 的 daily_signal 与 Scheduler._ready 统一依赖 paper 的 daily_data。"""
        paper_ctx = make_ctx(engine, tmp_path)
        monkeypatch.setenv("TRADING_MODE", "live")
        live_settings = Settings(
            broker="tiger",
            data_dir=tmp_path,
            schedule={"role": "account_only", "data_owner_mode": "paper"},
            risk={"symbol_whitelist": list(DRIFT), "max_order_usd": "1200"},
        )
        live_ctx = JobContext(
            live_settings,
            engine,
            notifier=Notes(),
            store=ParquetStore(tmp_path),
            provider=SeriesProvider(),
        )
        sched = Scheduler(live_ctx)

        # paper daily_data 尚未成功：live 不可就绪且直接调用报错
        assert not sched._ready("daily_signal", DAY)
        with pytest.raises(RuntimeError, match="mode=paper"):
            daily_signal(live_ctx, DAY)

        # paper daily_data 成功后：live 就绪并生成隔离的 live 信号
        assert (
            run_job(engine, "daily_data", DAY, lambda: daily_data(paper_ctx, DAY),
                    paper_ctx.notifier, mode="paper") == "success"
        )  # fmt: skip
        assert sched._ready("daily_signal", DAY)
        daily_signal(live_ctx, DAY)
        with Session(engine) as s:
            live_sig = s.scalar(
                select(Signal).where(Signal.mode == "live", Signal.signal_date == DAY)
            )
        assert live_sig is not None and live_sig.target_weights

    def test_live_daily_execute_shadow_and_hard_gate(
        self, engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """live 影子期不实例化 Executor 也不调 broker_factory；开启开关后仍被 Executor 硬拒绝。"""
        from quant.core.safety import OrderNotAllowedError

        monkeypatch.setenv("TRADING_MODE", "live")
        live_settings = Settings(
            broker="tiger",
            data_dir=tmp_path,
            schedule={"role": "account_only", "data_owner_mode": "paper"},
            risk={"symbol_whitelist": list(DRIFT), "max_order_usd": "1200"},
        )
        called = False

        def fail_factory() -> object:
            nonlocal called
            called = True
            return FakeBroker(Clock(), "3000", {})

        live_ctx = JobContext(
            live_settings,
            engine,
            notifier=Notes(),
            store=ParquetStore(tmp_path),
            provider=SeriesProvider(),
            broker_factory=fail_factory,  # type: ignore[arg-type]
        )

        # trading_enabled:live 默认为 false：纯只读影子跳过，不调用 broker_factory
        msg = daily.daily_execute(live_ctx, NEXT)
        assert "只读影子模式" in msg and not called

        # 即使人工开启 trading_enabled:live=true，Executor.__init__ 硬门禁依然拦截
        with Session(engine) as s, s.begin():
            s.get(SystemFlag, "trading_enabled:live").value = "true"  # type: ignore[union-attr]
        with pytest.raises(OrderNotAllowedError):
            daily.daily_execute(live_ctx, NEXT)

    def test_run_job_failure_alert_includes_mode_prefix(self, engine: Engine) -> None:
        n = Notes()

        def boom() -> str:
            raise RuntimeError("boom")

        assert run_job(engine, "daily_signal", DAY, boom, n, mode="live") == "failed"
        assert n.sent and n.sent[-1][0].startswith("[live] 任务失败 daily_signal")


def test_account_only_plan_excludes_all_shared_data_jobs() -> None:
    from quant.jobs.runner import ACCOUNT_JOBS, SHARED_DATA_JOBS, lock_key_name

    assert SHARED_DATA_JOBS.isdisjoint(ACCOUNT_JOBS)
    assert set(daily.JOBS) == SHARED_DATA_JOBS | ACCOUNT_JOBS

    cal = get_calendar()
    sched = ScheduleSettings(role="account_only", data_owner_mode="paper")
    # 常规交易日仅含账户任务
    names = {name for name, _ in day_plan(DAY, sched, cal)}
    assert names == ACCOUNT_JOBS
    assert names.isdisjoint(SHARED_DATA_JOBS)
    # 周六跨日执行清单也不含 market_data
    sat = date(2026, 10, 31)
    assert execution_plan(sat, sched, cal) == []

    # 共享数据任务跨 mode 共用同一锁键；账户任务按 mode 隔离
    for job in SHARED_DATA_JOBS:
        assert lock_key_name(job, DAY, "paper") == lock_key_name(job, DAY, "live")
        assert ":shared:" in lock_key_name(job, DAY, "live")
    for job in ACCOUNT_JOBS:
        assert lock_key_name(job, DAY, "paper") != lock_key_name(job, DAY, "live")


def test_compose_scheduler_live_guardrails() -> None:
    import yaml

    compose = yaml.safe_load((Path(REPO) / "compose.yml").read_text(encoding="utf-8"))
    svc = compose["services"]["scheduler-live"]
    assert svc["profiles"] == ["live"]
    env = svc["environment"]
    assert env["TRADING_MODE"] == "live"
    assert env["QUANT_SCHEDULE__ROLE"] == "account_only"
    assert env["QUANT_SCHEDULE__DATA_OWNER_MODE"] == "paper"
    assert "parquet:/data/parquet:ro" in svc["volumes"]
