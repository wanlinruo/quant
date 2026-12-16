"""每日任务（PROJECT_PLAN 第 8 章）。时间一律为美东时间，交易日以 XNYS 日历为准。

- daily_data（收盘后）：从主数据源（data.primary）拉取策略所需区间的日线（含分红复权价每天
  整体刷新，分红后历史 adj_close 会变化）→ 写入 Parquet → 校验；当日数据未出时等待重试；
  配置了 data.secondary 时抽样比对收盘价。服务器上为老虎 + 新浪（#41）。
  策略需要候选池时（组合策略，#47）另外同步：标普 500 成分名单、调仓日的候选池日线（新浪 + 老虎
  拆股记录）；需要财报日时同步老虎财报日历。
- daily_signal：当日数据任务成功后运行策略，写入 signals，推送“下一交易日计划”。
- daily_execute（下一交易日开盘后）：Executor（engine/executor.py）。
- daily_report（执行后）：对账 → 一致则写入当日快照 → 推送日报。

sim 模式不连接券商：只运行 daily_data 与 daily_signal。
"""

from __future__ import annotations

import json
import logging
import math
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pandas as pd
from pydantic import SecretStr
from sqlalchemy import Engine, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from quant.broker.base import Broker
from quant.core.calendar import TradingCalendar, get_calendar
from quant.core.models import format_qty
from quant.core.settings import Settings, TradingMode
from quant.data.events import live_earnings_path, load_earnings, load_events, sync_live_earnings
from quant.data.pipeline import DataValidationError, ensure_bars
from quant.data.providers.base import DataProvider, DataUnavailableError
from quant.data.providers.massive import MassiveClient
from quant.data.store import ParquetStore
from quant.data.universe import (
    constituents_path,
    load_constituents,
    stale_warning,
    sync_constituents,
)
from quant.data.universe_bars import (
    TodaySource,
    UniverseNotReady,
    freeze_members,
    load_frozen_members,
    sync_universe_bars,
    universe_store,
)
from quant.data.validate import DEFAULT_SOURCE_TOLERANCE, Report, compare_sources
from quant.db.models import AccountSnapshotRow, Fill, PositionSnapshot, Signal
from quant.engine.backtester import store_field_loader
from quant.engine.executor import ET, ExecutionError, Executor
from quant.engine.reconcile import reconcile, record_snapshot, trading_enabled
from quant.engine.runner import BENCHMARK
from quant.jobs.runner import JobStopped, job_status
from quant.notify.base import Level, Notifier
from quant.strategies import get_strategy
from quant.strategies.base import Context
from quant.strategies.momentum_select import rebalance_day
from quant.strategies.universe import Constituents

log = logging.getLogger("quant.jobs")

JOBS = ("daily_data", "daily_signal", "daily_execute", "daily_report", "market_data",
        "market_extras", "stock_data")  # fmt: skip
DATA_RETRIES = 3
DATA_RETRY_SECONDS = 15 * 60
COMPARE_DAYS = 45
UNIVERSE_HISTORY_DAYS = 450  # 动量排序要约 252 个交易日 + 预热
# 每只股票每季度都有财报：[d − 100 天, d + 45 天] 内应至少有一次
EARNINGS_RECENT_DAYS = 100
EARNINGS_AHEAD_DAYS = 45
RESEND_DAYS = 7  # 同一条数据提示的重发间隔（#56）


@dataclass
class JobContext:
    settings: Settings
    engine: Engine
    notifier: Notifier
    store: ParquetStore
    provider: DataProvider
    # 抽样比对数据源（老虎）；sim 模式为 None
    secondary: DataProvider | None = None
    # 创建券商连接；sim 模式为 None
    broker_factory: Callable[[], Broker] | None = None
    # 候选池数据源（data.universe）；未配置为 None
    universe_provider: DataProvider | None = None
    calendar: TradingCalendar = field(default_factory=get_calendar)
    now: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    sleep: Callable[[float], None] = time.sleep

    @classmethod
    def from_settings(cls, settings: Settings, engine: Engine, notifier: Notifier) -> JobContext:
        factory: Callable[[], Broker] | None = None
        if settings.trading_mode in ("paper", "live"):
            from quant.broker.tiger import TigerBroker

            def factory() -> Broker:
                return TigerBroker.from_settings(settings)

        primary = make_provider(settings, settings.data.primary)
        assert primary is not None
        return cls(
            settings,
            engine,
            notifier,
            ParquetStore(settings.data_dir),
            primary,
            make_provider(settings, settings.data.secondary),
            factory,
            make_provider(settings, settings.data.universe),
        )

    @property
    def mode(self) -> TradingMode:
        return self.settings.trading_mode

    @property
    def strategy_name(self) -> str:
        return self.settings.strategy.name


def make_provider(settings: Settings, name: str) -> DataProvider | None:
    if name == "yfinance":
        from quant.data.providers.yfinance import YFinanceProvider

        return YFinanceProvider()
    if name == "tiger":
        from quant.data.providers.tiger import TigerProvider

        return TigerProvider.from_settings(settings, adjust_dividends=True)
    if name == "sina":
        from quant.data.providers.sina import SinaProvider

        return SinaProvider()
    return None


def _symbols(ctx: JobContext) -> list[str]:
    strategy = get_strategy(ctx.strategy_name)
    return sorted({*strategy.symbols(ctx.settings.strategy.params), BENCHMARK})


def _data_start(ctx: JobContext, d: date) -> date:
    strategy = get_strategy(ctx.strategy_name)
    warmup = strategy.warmup_days(ctx.settings.strategy.params)
    return d - timedelta(days=int(warmup * 1.5) + 10)


def daily_data(ctx: JobContext, d: date) -> str:
    symbols = _symbols(ctx)
    start = _data_start(ctx, d)
    for attempt in range(DATA_RETRIES + 1):
        try:
            ensure_bars(
                ctx.store,
                ctx.provider,
                ctx.calendar,
                symbols,
                start,
                d,
                refresh=True,
                max_move=get_strategy(ctx.strategy_name).max_daily_move,
            )
            break
        except DataValidationError as e:
            # 当日数据未出：只有“最新数据过期”与“缺少当日”两类问题
            not_ready = all(
                i.kind == "stale" or (i.kind == "missing_day" and i.day == d)
                for i in e.report.issues
            )
            if not not_ready or attempt == DATA_RETRIES:
                raise
            log.warning(
                "job=daily_data trade_date=%s 当日数据未出，%d 秒后重试", d, DATA_RETRY_SECONDS
            )
            ctx.sleep(DATA_RETRY_SECONDS)
    extras, warnings = sync_strategy_extras(ctx, d)
    for w in warnings:
        log.warning("job=daily_data trade_date=%s %s", d, w)
    fresh = fresh_warnings(warnings_state_path(ctx.settings.data_dir), warnings, d)
    if fresh:
        ctx.notifier.send(f"[{ctx.mode}] 数据提示 {d}", "\n".join(fresh), Level.WARNING)
    reconciled = _check_source_closes(ctx, symbols, start, d)
    if reconciled:
        extras.append(f"Massive 确认 {reconciled} 项历史收盘价")
    return "；".join([f"{len(symbols)} 个标的截至 {d}", *extras])


def _check_source_closes(ctx: JobContext, symbols: Sequence[str], start: date, d: date) -> int:
    secondary = ctx.secondary
    if secondary is None:
        return 0
    key = _key(ctx.settings.massive_api_key)
    referee = None
    if (
        key is not None
        and ctx.mode == "paper"
        and ctx.provider.source == "tiger"
        and secondary.source == "sina"
    ):
        referee = MassiveClient(key, rate_limit_path=ctx.settings.data_dir / ".massive-rate")

    references: dict[date, pd.DataFrame] = {}
    report = Report()
    confirmed = 0
    for symbol in symbols:
        primary = ctx.store.read_bars(symbol, start, d)
        other = secondary.daily_bars(symbol, d - timedelta(days=COMPARE_DAYS), d)
        for issue in compare_sources(symbol, primary, other):
            day = issue.day
            if referee is None or day is None or day >= d:
                report.issues.append(issue)
                continue
            if day not in references:
                try:
                    references[day] = referee.grouped_daily(day)
                except DataUnavailableError as error:
                    log.warning(
                        "Massive 无法复核历史收盘价 date=%s error=%s", day, type(error).__name__
                    )
                    references[day] = pd.DataFrame(columns=["symbol", "close"])
            reference = references[day]
            rows = reference.loc[reference["symbol"] == symbol, "close"]
            if len(rows) == 1:
                close = float(pd.to_numeric(rows.iloc[0], errors="coerce"))
                ts = pd.Timestamp(day)
                tiger = float(pd.to_numeric(primary.at[ts, "close"], errors="coerce"))
                sina = float(pd.to_numeric(other.at[ts, "close"], errors="coerce"))
                if (
                    math.isfinite(close)
                    and close > 0
                    and math.isfinite(sina)
                    and sina > 0
                    and abs(tiger - close) / close <= DEFAULT_SOURCE_TOLERANCE
                    and abs(close - sina) / sina > DEFAULT_SOURCE_TOLERANCE
                ):
                    log.warning(
                        "历史收盘价复核 symbol=%s date=%s tiger=%s sina=%s massive=%s",
                        symbol,
                        day,
                        tiger,
                        sina,
                        close,
                    )
                    confirmed += 1
                    continue
            report.issues.append(issue)
    if not report.ok:
        raise DataValidationError(report)
    return confirmed


def warnings_state_path(data_dir: Path) -> Path:
    return data_dir / "state" / "data_warnings.json"


def fresh_warnings(path: Path, warnings: list[str], d: date) -> list[str]:
    """需要发送的提示：上次发送距今 ≥ RESEND_DAYS 天、或从未发过、或同一交易日重跑的。
    状态文件只保留本次仍存在的提示，问题消失后再出现时立即提示。"""
    try:
        sent = {k: date.fromisoformat(v) for k, v in json.loads(path.read_text("utf-8")).items()}
    except (OSError, ValueError, AttributeError):
        sent = {}
    out = [
        w for w in warnings
        if w not in sent or sent[w] == d or (d - sent[w]).days >= RESEND_DAYS
    ]  # fmt: skip
    keep = {w: (d if w in out else sent[w]).isoformat() for w in warnings}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(keep, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    tmp.replace(path)
    return out


def sync_strategy_extras(ctx: JobContext, d: date) -> tuple[list[str], list[str]]:
    """策略声明需要的额外数据：成分名单 + 候选池日线、实盘财报日。返回（摘要, 需要提示的问题）。"""
    strategy = get_strategy(ctx.strategy_name)
    params = ctx.settings.strategy.params
    data_dir = ctx.settings.data_dir
    summary: list[str] = []
    warnings: list[str] = []
    if strategy.uses_universe:
        if ctx.universe_provider is None:
            raise RuntimeError(f"策略 {ctx.strategy_name} 需要候选池数据，但 data.universe 未配置")
        splits = None
        today: TodaySource | None = None
        if ctx.settings.data.universe == "sina":
            splits = getattr(ctx.provider, "splits", None)
            if splits is None:
                raise RuntimeError("data.universe=sina 需要主数据源提供拆股记录（老虎）")
            delayed = getattr(ctx.provider, "delayed_bars", None)
            if delayed is not None:
                # 新浪当日日线收盘后数小时才更新（#53）：当日一根用老虎延迟行情补齐
                def today(symbols: Sequence[str], day: date) -> dict[str, pd.DataFrame]:
                    return delayed(symbols, day, ctx.calendar)  # type: ignore[no-any-return]

        universe = sync_constituents(constituents_path(data_dir), d)
        if (stale := stale_warning(universe, d)) is not None:
            warnings.append(stale)
        me = rebalance_day(ctx.calendar, d)
        frozen = load_frozen_members(data_dir, me)
        if frozen is not None:
            # 本月候选池已在调仓日同步并冻结：月内不再拉取，排序输入不变（与回测一致）
            summary.append(f"候选池 {me} 已冻结（{len(frozen)} 只）")
        else:
            members = universe.members(me)
            for attempt in range(DATA_RETRIES + 1):
                try:
                    r = sync_universe_bars(
                        universe_store(data_dir), ctx.universe_provider, splits, ctx.calendar,
                        members, me - timedelta(days=UNIVERSE_HISTORY_DAYS), me, today=today,
                    )  # fmt: skip
                    break
                except UniverseNotReady:
                    # 调仓日收盘后数据源可能还没有当日日线：与主数据源一样等待重试
                    if attempt == DATA_RETRIES:
                        raise
                    log.warning("候选池 %s 数据未出，%d 秒后重试", me, DATA_RETRY_SECONDS)
                    ctx.sleep(DATA_RETRY_SECONDS)
            freeze_members(data_dir, me, members)
            summary.append(
                f"候选池 {me}：{len(members)} 只，覆盖率 {r.coverage(len(members)):.1%}，"
                f"新拉取 {len(r.fetched)}"
            )
            if r.missing:
                warnings.append(f"候选池拿不到 {len(r.missing)} 只：{', '.join(r.missing[:20])}")
            for sym, why in list(r.excluded.items())[:20]:
                warnings.append(f"候选池排除 {sym}：{why}")
    symbols = strategy.earnings_symbols(params)
    watch = symbols
    if ctx.engine is not None:  # quant preview 不使用数据库
        with Session(ctx.engine) as s:
            watch = earnings_watchlist(s, ctx.mode, symbols)
    if watch:
        summary_e, warnings_e = _sync_earnings(ctx, d, watch, symbols)
        summary += summary_e
        warnings += warnings_e
    return summary, warnings


def earnings_watchlist(session: Session, mode: str, strategy_symbols: Sequence[str]) -> list[str]:
    """需要同步财报日的股票：策略声明的 ∪ 该账户最新持仓 ∪ 该账户最新信号的目标（设计 7.4）。"""
    out = set(strategy_symbols)
    last_snap = session.scalar(
        select(func.max(PositionSnapshot.snapshot_date)).where(PositionSnapshot.mode == mode)
    )
    if last_snap is not None:
        out.update(session.scalars(
            select(PositionSnapshot.symbol).where(
                PositionSnapshot.mode == mode, PositionSnapshot.snapshot_date == last_snap
            )
        ))  # fmt: skip
    target = session.scalar(
        select(Signal.target_weights)
        .where(Signal.mode == mode)
        .order_by(Signal.signal_date.desc())
        .limit(1)
    )
    out.update(target or {})
    return sorted(out)


def _sync_earnings(
    ctx: JobContext, d: date, symbols: list[str], required: Sequence[str]
) -> tuple[list[str], list[str]]:
    """实盘财报日。接口失败但本地有文件时沿用并提示。

    required（策略自己的个股）近期没有财报日时要提示（否则会持有过财报）；其余标的（如持仓里的
    ETF）没有财报日属于正常，不提示。
    """
    path = live_earnings_path(ctx.settings.data_dir)
    calendar_fn = getattr(ctx.provider, "earnings_calendar", None)
    if calendar_fn is None:
        if not required:
            return [], []
        return [], [f"主数据源不提供财报日历：{', '.join(required)} 的财报前离场不生效"]
    warnings: list[str] = []
    try:
        got = sync_live_earnings(path, lambda a, b: calendar_fn(symbols, a, b, ctx.calendar), d)
    except DataUnavailableError as e:
        if not path.exists():
            raise
        warnings.append(f"财报日历拉取失败，沿用本地文件：{e}")
        got = load_earnings(path)
    lo, hi = d - timedelta(days=EARNINGS_RECENT_DAYS), d + timedelta(days=EARNINGS_AHEAD_DAYS)
    lacking = [s for s in required if not any(lo <= x <= hi for x in got.get(s, ()))]
    if lacking:
        warnings.append(
            f"以下股票在过去 {EARNINGS_RECENT_DAYS} 天至未来 {EARNINGS_AHEAD_DAYS} 天内没有财报日"
            f"（财报前离场可能不生效）：{', '.join(lacking)}"
        )
    return [
        f"财报日 {len(required) - len(lacking)}/{len(required)} 只（同步 {len(symbols)} 只）"
    ], warnings


def daily_signal(ctx: JobContext, d: date) -> str:
    owner = ctx.settings.schedule.effective_data_owner(ctx.mode)
    with Session(ctx.engine) as s:
        if job_status(s, "daily_data", d, owner) != "success":
            raise RuntimeError(f"{d} 的 daily_data 未成功（mode={owner}），不生成信号")
    strategy = get_strategy(ctx.strategy_name)
    params = ctx.settings.strategy.params
    for sym in strategy.symbols(params):
        bars = ctx.store.read_bars(sym, d - timedelta(days=10), d)
        last = bars.index[-1].date() if len(bars) else None
        if last != d:
            raise RuntimeError(f"{sym} 最新数据为 {last}，不是 {d}")
    weights, detail = strategy.run_explained(build_context(ctx, d))
    with Session(ctx.engine) as s, s.begin():
        prev = s.scalar(
            select(Signal.target_weights)
            .where(
                Signal.mode == ctx.mode,
                Signal.strategy == ctx.strategy_name,
                Signal.signal_date < d,
            )
            .order_by(Signal.signal_date.desc())
            .limit(1)
        )
        stmt = insert(Signal).values(
            mode=ctx.mode, strategy=ctx.strategy_name, signal_date=d,
            target_weights=weights, data_as_of=d, detail=detail,
        )  # fmt: skip
        s.execute(
            stmt.on_conflict_do_update(
                index_elements=[Signal.mode, Signal.strategy, Signal.signal_date],
                set_={"target_weights": weights, "data_as_of": d, "detail": detail},
            )
        )
    nxt = ctx.calendar.next_trading_day(d)
    text = _weights_text(weights)
    changed = "（与上一信号相同）" if prev == weights else "（调仓）"
    ctx.notifier.send(
        f"[{ctx.mode}] 信号 {d}",
        f"目标仓位：{text} {changed}\n执行：{nxt} {ctx.settings.schedule.daily_execute} ET",
        Level.INFO,
    )
    return text


def build_context(ctx: JobContext, d: date) -> Context:
    """信号日 d 的策略 Context：本地数据（主目录优先、其次候选池目录）、事件日历、成分名单。"""
    strategy = get_strategy(ctx.strategy_name)
    data_dir = ctx.settings.data_dir
    universe = None
    if strategy.uses_universe:
        universe = load_constituents(constituents_path(data_dir))
        me = rebalance_day(ctx.calendar, d)
        frozen = load_frozen_members(data_dir, me)
        if frozen is not None:  # 调仓日冻结的成分股优先（数据集事后补录不影响本月排序）
            universe = Constituents({**universe.snapshots, me: frozen})
    return Context(
        as_of=d,
        loader=ctx.store.prices,
        params=ctx.settings.strategy.params,
        field_loader=store_field_loader([ctx.store, universe_store(data_dir)]),
        events=load_events(data_dir),
        universe=universe,
    )


def daily_execute(ctx: JobContext, d: date) -> str:
    if ctx.broker_factory is None:
        return "sim 模式不连接券商，跳过"
    if ctx.mode == "live":
        with Session(ctx.engine) as s:
            if not trading_enabled(s, "live"):
                # 保留 Executor.__init__ 对 live 的程序级硬拒绝门禁（#35 / #142）：
                # 实盘只读影子运行期（trading_enabled:live=false）不实例化 Executor，
                # 让随后的 daily_report 照常同步实盘净值与持仓快照。
                return "live 只读影子模式（trading_enabled:live=false），未实例化 Executor、未下单"
    executor = Executor(
        ctx.engine,
        ctx.broker_factory(),
        ctx.settings,
        ctx.notifier,
        ctx.strategy_name,
        calendar=ctx.calendar,
        now=ctx.now,
        sleep=ctx.sleep,
    )
    report = executor.run(d)  # 失败时抛出 ExecutionError（已通知）
    if report.status not in ("done", "no_orders"):
        raise JobStopped(report.summary())
    return report.status


def daily_report(ctx: JobContext, d: date) -> str:
    if ctx.broker_factory is None:
        return "sim 模式不连接券商，跳过"
    broker = ctx.broker_factory()
    with Session(ctx.engine) as s, s.begin():
        rec = reconcile(s, broker, ctx.mode)
        account = broker.get_account()
        positions = broker.get_positions()
        if rec.ok:
            record_snapshot(s, ctx.mode, d, account, positions)
    with Session(ctx.engine) as s:
        enabled = trading_enabled(s, ctx.mode)
        previous = s.scalar(
            select(AccountSnapshotRow)
            .where(AccountSnapshotRow.mode == ctx.mode, AccountSnapshotRow.snapshot_date < d)
            .order_by(AccountSnapshotRow.snapshot_date.desc())
            .limit(1)
        )
        first = s.scalar(
            select(AccountSnapshotRow)
            .where(AccountSnapshotRow.mode == ctx.mode)
            .order_by(AccountSnapshotRow.snapshot_date)
            .limit(1)
        )
        start = datetime.combine(d, datetime.min.time(), ET)
        fills = s.scalars(
            select(Fill)
            .where(Fill.mode == ctx.mode, Fill.filled_at >= start)
            .where(Fill.filled_at < start + timedelta(days=1))
            .order_by(Fill.filled_at)
        ).all()
        fill_lines = [
            f"成交明细：{f.side} {f.symbol} {format_qty(f.qty)} 股，价格 {f.price:.2f}"
            for f in fills
        ]
    nlv = account.net_liquidation
    pos_lines = [
        f"持仓明细：{p.symbol} {format_qty(p.qty)} 股，"
        f"{p.market_value:,.2f}（{p.market_value / nlv:.1%}）"
        for p in sorted(positions.values(), key=lambda p: p.symbol)
    ]
    body = "\n".join(
        [
            f"净值 {nlv:,.2f}，现金 {account.cash:,.2f}（{account.cash / nlv:.1%}）",
            *_return_lines(nlv, previous, first),
            "持仓：" if pos_lines else "持仓：无",
            *pos_lines,
            f"当日成交 {len(fill_lines)} 笔" + ("：" if fill_lines else ""),
            *fill_lines,
            rec.summary(),
            (
                "熔断开关：开"
                if enabled
                else (
                    "熔断开关：关（只读影子模式，不下单）"
                    if ctx.mode == "live"
                    else "熔断开关：关（不下单）"
                )
            ),
        ]
    )
    level = Level.INFO if rec.ok else Level.ERROR
    ctx.notifier.send(f"[{ctx.mode}] 日报 {d}", body, level)
    if not rec.ok:
        raise JobStopped(rec.summary())
    return f"净值 {nlv:,.2f}"


def _return_lines(
    nlv: Decimal,
    previous: AccountSnapshotRow | None,
    first: AccountSnapshotRow | None,
) -> list[str]:
    """日报收益按账户净值变化计算；模拟盘没有现金流时等同于投资收益。"""
    if previous is None or previous.net_liquidation == 0:
        daily = "当日收益：暂无（缺少上一交易日净值）"
    else:
        change = nlv - previous.net_liquidation
        daily = (
            f"当日收益：{change / previous.net_liquidation:+.2%}"
            f"（{change:+,.2f}，较 {previous.snapshot_date}）"
        )
    if first is None or first.net_liquidation == 0:
        cumulative = "累计收益：暂无（缺少初始净值）"
    else:
        change = nlv - first.net_liquidation
        cumulative = (
            f"累计收益：{change / first.net_liquidation:+.2%}"
            f"（{change:+,.2f}，自 {first.snapshot_date}）"
        )
    return [daily, cumulative, "收益口径：账户净值变化，未调整入金和出金"]


def _weights_text(weights: dict[str, float]) -> str:
    if not weights:
        return "空仓"
    return "，".join(f"{s} {w:.0%}" for s, w in sorted(weights.items(), key=lambda x: -x[1]))


def _all_holdings(ctx: JobContext) -> set[str] | None:
    """各账户（模式）最新持仓快照中的代码；没有数据库时为 None（不知道持仓）。"""
    if ctx.engine is None:
        return None
    with Session(ctx.engine) as s:
        latest = (
            select(PositionSnapshot.mode, func.max(PositionSnapshot.snapshot_date))
            .group_by(PositionSnapshot.mode)
            .subquery()
        )
        return set(s.scalars(
            select(PositionSnapshot.symbol).join(
                latest,
                (PositionSnapshot.mode == latest.c.mode)
                & (PositionSnapshot.snapshot_date == latest.c[1]),
            )
        ))  # fmt: skip


def _key(v: SecretStr | None) -> SecretStr | None:
    return v if v is not None and v.get_secret_value().strip() else None


def market_data(ctx: JobContext, d: date) -> str:
    """首页市场看板（#69）：Massive 全市场日线 → data_dir/market/snapshot.json；与交易无关。"""
    key = _key(ctx.settings.massive_api_key)
    if key is None:
        return "未配置 Massive key（QUANT_MASSIVE_API_KEY），跳过"
    from quant.data.providers.massive import MassiveAuthError
    from quant.market.job import MarketDataPending, run_market_data

    holdings = _all_holdings(ctx) or set()
    now_day = ctx.calendar.last_completed_trading_day(ctx.now())
    try:
        return run_market_data(
            MassiveClient(key, rate_limit_path=ctx.settings.data_dir / ".massive-rate"),
            ctx.settings.data_dir,
            d,
            ctx.calendar,
            ctx.settings.board,
            holdings,
            now_day=now_day,
            require_current=True,
        )
    except MassiveAuthError:
        raise  # 认证失败需要人工处理，不自动重试
    except DataUnavailableError as e:
        raise MarketDataPending(str(e)) from None


def market_extras(ctx: JobContext, d: date) -> str:
    """首页宏观、新闻、财经日历（#69 第 2 批）→ data_dir/market/{macro,news,calendar}.json。

    FRED、Finnhub 未配置 key 时对应区块跳过；Coinbase 与 Forex Factory 无需 key。与交易无关。
    """
    from quant.data.providers.finnhub import FinnhubClient
    from quant.data.providers.fred import FredClient
    from quant.market import extras_job

    fred_key, fh_key = _key(ctx.settings.fred_api_key), _key(ctx.settings.finnhub_api_key)
    return extras_job.run_market_extras(
        data_dir=ctx.settings.data_dir,
        now=ctx.now(),
        today=d,
        cal=ctx.calendar,
        holdings=_all_holdings(ctx) or set(),
        fred=FredClient(fred_key) if fred_key else None,
        finnhub=FinnhubClient(fh_key, rate_limit_path=ctx.settings.data_dir / ".finnhub-rate")
        if fh_key
        else None,
    )


def stock_data(ctx: JobContext, d: date) -> str:
    """个股页新闻与财务指标（#70 第 3 批）→ data_dir/market/stocks/{SYMBOL}.json。与交易无关。"""
    key = _key(ctx.settings.finnhub_api_key)
    if key is None:
        return "未配置 Finnhub key（QUANT_FINNHUB_API_KEY），跳过"
    from quant.data.providers.finnhub import FinnhubClient
    from quant.market.stock_job import run_stock_data

    return run_stock_data(
        data_dir=ctx.settings.data_dir,
        today=d,
        now=ctx.now(),
        holdings=_all_holdings(ctx),
        finnhub=FinnhubClient(key, rate_limit_path=ctx.settings.data_dir / ".finnhub-rate"),
    )


JOB_FUNCS: dict[str, Callable[[JobContext, date], str]] = {
    "daily_data": daily_data,
    "daily_signal": daily_signal,
    "daily_execute": daily_execute,
    "daily_report": daily_report,
    "market_data": market_data,
    "market_extras": market_extras,
    "stock_data": stock_data,
}

# 这些异常在抛出前已经通知过
QUIET: tuple[type[BaseException], ...] = (JobStopped, ExecutionError)
