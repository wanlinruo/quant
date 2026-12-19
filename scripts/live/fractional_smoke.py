"""Phase 5 阶段 C：极小额碎股冒烟与微额费用验证脚本（#153，Refs #35）。

安全边界（严格遵守）：
- 仅在阶段 B 复验通过、#151 修复上线并获得用户书面授权后，在生产服务器手工运行；
- 默认 --dry-run（与 --execute 互斥，关闭参数缩写），必须显式提供 --execute
  --confirm-live-smoke --auth-token --expected-account --expected-host
  --settled-cash-confirmed 才允许提交真实订单；
- 不解除 Executor 实盘硬门禁，不调用 Executor / daily_execute / baseline / record_snapshot；
- 对生产数据库严格只读（并尝试与 scheduler-live 共享 PostgreSQL advisory lock）；
- 独立持久化目录（非 /tmp，0700 属主与非符号链接校验）+ 跨进程文件互斥锁 + 跨日未决索引，
  发生未知提交结果严禁重试，强制转只读恢复；
- 每笔订单（C2/C3/C4）均对实际提交的同一个 SDK Order 对象完成：
  业务金额校验 -> SDK 最终序列化 total_quantity/total_quantity_scale 校验 ->
  TradeClient.preview_order 校验（拒绝 warning_text、检查保证金增量与预计最高佣金）-> 提交；
- C2 撤单前必须先校验完整订单归属，发生归属冲突严禁自动撤单；
- 区分交易持仓闭环（completed）与费用待日结核对（completed_pending_fees）。
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import signal
import socket
import stat
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from pathlib import Path
from types import FrameType
from typing import Any, TextIO
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from sqlalchemy import Engine, create_engine, select
from sqlalchemy.orm import Session

from quant.broker.tiger import BrokerError, QuoteSource, TigerBroker, _encode_qty, make_clients
from quant.core.calendar import TradingCalendar, get_calendar
from quant.core.models import (
    FractionalSupport,
    OrderRequest,
    OrderState,
    OrderStatus,
    OrderType,
    Position,
    Side,
    format_qty,
    make_client_order_id,
)
from quant.core.safety import (
    OrderNotAllowedError,
    check_order_allowed,
    is_paper_account,
    mask_account,
)
from quant.core.settings import Settings, is_dev_machine, load_settings
from quant.db.models import JobRun, SystemFlag
from quant.engine.reconcile import compare, expected_positions, trading_enabled_key
from quant.jobs.runner import job_lock

ET = ZoneInfo("America/New_York")
SYMBOL = "QQQ"
STRATEGY = "smokec"
CANCEL_TEST_QTY = Decimal("0.0100")
BUY_QTY = Decimal("0.0200")
HARD_MAX_NOTIONAL_USD = Decimal("25")
HARD_MAX_COMMISSION_USD = Decimal("5")
MIN_ORDER_NOTIONAL_USD = Decimal("1")
CANCEL_DISCOUNT = Decimal("0.10")
LIMIT_OFFSET = Decimal("0.002")
CENT = Decimal("0.01")
ALLOWED_START_ET = dtime(10, 30)
ALLOWED_END_ET = dtime(15, 0)
OPEN_BUFFER = timedelta(minutes=60)
CLOSE_BUFFER = timedelta(minutes=60)
MIN_FULL_SESSION = timedelta(hours=6)
MAX_QUOTE_AGE_SECONDS = 60
MAX_REF_DIVERGENCE = Decimal("0.01")
MAX_DELAY_QUOTE_AGE_SECONDS = 1800
MAX_DELAY_FUTURE_SKEW_SECONDS = 60
MAX_DELAY_DIVERGENCE = Decimal("0.02")
MAX_MANUAL_REF_AGE_SECONDS = 60
MAX_MANUAL_REF_FUTURE_SKEW_SECONDS = 5
VALID_QUOTE_SOURCES = ("realtime", "delay")
_BROKER_QUOTE_SOURCE_MAP: dict[str, QuoteSource] = {
    "realtime": "realtime",
    "delay": "delayed",
}
DEFAULT_POLL_SECONDS = 3.0
DEFAULT_TIMEOUT_SECONDS = 120.0
DEFAULT_STATE_DIR = Path("/data/stage-c-smoke")


@dataclass(frozen=True)
class VerifiedQuote:
    """经校验的单次行情结果与独立可持久化证据。"""

    effective_ref_price: Decimal
    evidence: dict[str, Any]


class SmokeGuardError(RuntimeError):
    """冒烟前置守卫、金额护栏、归属冲突或状态机异常（fail-closed，必须人工核验）。"""


@dataclass(frozen=True)
class SmokeConfig:
    execute: bool
    confirm_live_smoke: bool
    auth_token: str
    expected_account: str
    expected_host: str
    max_notional_usd: Decimal = HARD_MAX_NOTIONAL_USD
    quote_source: str = "realtime"
    manual_ref_price: Decimal | None = None
    manual_ref_time: datetime | None = None
    state_dir: Path = DEFAULT_STATE_DIR
    allow_custom_state_dir: bool = False
    poll_seconds: float = DEFAULT_POLL_SECONDS
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    settled_cash_confirmed: bool = False


@dataclass(frozen=True)
class DbPrecheckSnapshot:
    trading_enabled_live_raw: str | None
    job_statuses: dict[tuple[str, str], str | None]
    running_jobs: list[tuple[str, str]]
    expected_live_positions: dict[str, Decimal]


@dataclass
class SmokeResult:
    status: str  # dry_run_ok / completed / completed_pending_fees / recovery_required / aborted
    trade_date: date
    message: str
    state_file: Path | None = None
    orders: dict[str, dict[str, Any]] = field(default_factory=dict)
    account_before: dict[str, str] = field(default_factory=dict)
    account_after: dict[str, str] = field(default_factory=dict)


def _redact(text: str, account: str | None) -> str:
    if not account:
        return text
    return text.replace(account, mask_account(account))


def _account_hash(account: str) -> str:
    return hashlib.sha256(account.encode("utf-8")).hexdigest()[:12]


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.strip().encode("utf-8")).hexdigest()


def parse_max_notional(raw: str | Decimal) -> Decimal:
    """严格校验单笔金额上限：仅允许收紧，禁止 > HARD_MAX_NOTIONAL_USD、负数、零、NaN/Inf。"""
    try:
        val = raw if isinstance(raw, Decimal) else Decimal(str(raw).strip())
    except InvalidOperation as e:
        raise SmokeGuardError(f"非法 --max-notional-usd：{raw!r}") from e
    if not val.is_finite() or val <= 0:
        raise SmokeGuardError(f"--max-notional-usd 必须为正有限数：{raw!r}")
    if val > HARD_MAX_NOTIONAL_USD:
        raise SmokeGuardError(
            f"--max-notional-usd={val} 超过硬编码上限 {HARD_MAX_NOTIONAL_USD} USD"
        )
    return val


def parse_positive_price(raw: str | Decimal, field_name: str = "price") -> Decimal:
    try:
        val = raw if isinstance(raw, Decimal) else Decimal(str(raw).strip())
    except InvalidOperation as e:
        raise SmokeGuardError(f"非法 {field_name}：{raw!r}") from e
    if not val.is_finite() or val <= 0:
        raise SmokeGuardError(f"{field_name} 必须为正有限数：{raw!r}")
    return val


def round_limit_price(ref: Decimal, side: Side, factor: Decimal) -> Decimal:
    raw = ref * factor
    if raw < 1:
        raise SmokeGuardError(f"计算限价低于 1 美元，拒绝提交：{raw}")
    rounding = ROUND_CEILING if side is Side.BUY else ROUND_FLOOR
    return raw.quantize(CENT, rounding=rounding)


def validate_pre_broker_env(
    settings: Settings,
    cfg: SmokeConfig,
    *,
    hostname: str | None = None,
) -> None:
    """连接券商前完成所有不依赖 account 的身份、模式、上限与目录安全检查。"""
    parse_max_notional(cfg.max_notional_usd)
    raw_mode = os.environ.get("TRADING_MODE", "").strip()
    if raw_mode != "live":
        raise OrderNotAllowedError(f"环境变量 TRADING_MODE 必须显式为 'live'，当前为 {raw_mode!r}")
    if settings.trading_mode != "live":
        raise OrderNotAllowedError(
            f"settings.trading_mode 必须为 'live'，当前为 {settings.trading_mode!r}"
        )
    if settings.broker != "tiger":
        raise OrderNotAllowedError(f"settings.broker 必须为 'tiger'，当前为 {settings.broker!r}")
    if not settings.executor.allow_fractional:
        raise OrderNotAllowedError("settings.executor.allow_fractional 必须为 True")
    if is_dev_machine():
        raise OrderNotAllowedError("开发机禁止运行实盘碎股冒烟脚本")

    actual_host = hostname if hostname is not None else socket.gethostname()
    if not cfg.expected_host.strip():
        raise SmokeGuardError("必须提供 --expected-host 以校验生产服务器身份")
    if actual_host != cfg.expected_host.strip():
        raise OrderNotAllowedError(
            f"主机身份不匹配：当前 {actual_host!r} != 授权 {cfg.expected_host.strip()!r}"
        )
    if not cfg.expected_account.strip():
        raise SmokeGuardError("必须提供 --expected-account 以校验完整实盘账号")
    if cfg.quote_source not in VALID_QUOTE_SOURCES:
        raise SmokeGuardError(f"非法行情源 {cfg.quote_source!r}，仅允许 {VALID_QUOTE_SOURCES}")
    if cfg.quote_source == "realtime" and cfg.manual_ref_time is not None:
        raise SmokeGuardError("realtime 行情源不允许传入 --manual-ref-time（仅 delay 模式使用）")
    if cfg.quote_source == "delay":
        if cfg.manual_ref_price is None:
            raise SmokeGuardError("delay 行情源必须提供 --manual-ref-price（人工核对的当前现价）")
        if cfg.manual_ref_time is None:
            raise SmokeGuardError(
                "delay 行情源必须提供 --manual-ref-time（ISO-8601 带时区核价时间）"
            )
        parse_positive_price(cfg.manual_ref_price, "manual_ref_price")
        if cfg.manual_ref_time.tzinfo is None:
            raise SmokeGuardError("--manual-ref-time 必须包含时区信息")

    if cfg.execute:
        if not cfg.confirm_live_smoke:
            raise SmokeGuardError("实盘执行模式必须同时传入 --confirm-live-smoke")
        if len(cfg.auth_token.strip()) < 8:
            raise SmokeGuardError("实盘执行模式必须提供至少 8 位一次性 --auth-token")
        if not cfg.settled_cash_confirmed:
            raise SmokeGuardError(
                "实盘执行前必须传入 --settled-cash-confirmed 确认已交收资金与账户交易规则"
            )
        if cfg.state_dir != DEFAULT_STATE_DIR and not cfg.allow_custom_state_dir:
            raise SmokeGuardError(f"实盘执行禁止随意切换状态目录（仅允许 {DEFAULT_STATE_DIR}）")


def validate_account_identity(cfg: SmokeConfig, account: str | None) -> str:
    """校验完整实盘账号精确匹配，异常与日志中一律脱敏。"""
    masked = mask_account(account)
    if not account or is_paper_account(account):
        raise OrderNotAllowedError(f"账户 {masked} 不是实盘账户，拒绝执行")
    if account != cfg.expected_account.strip():
        raise OrderNotAllowedError(f"完整实盘账号与授权账号不匹配（实际 {masked}）")
    check_order_allowed("live", "tiger", account)
    return account


def validate_trading_window(now_utc: datetime, cal: TradingCalendar) -> date:
    """校验常规完整交易日窗口：排除半日市，限制在 10:30–15:00 ET 且距开收盘各留 60 分钟。"""
    if now_utc.tzinfo is None:
        raise SmokeGuardError("当前时间必须带时区")
    now_et = now_utc.astimezone(ET)
    day = now_et.date()
    if not cal.is_trading_day(day):
        raise SmokeGuardError(f"{day} 不是美股交易日")
    session_open = cal.session_open(day).astimezone(ET)
    session_close = cal.session_close(day).astimezone(ET)
    if session_close - session_open < MIN_FULL_SESSION:
        raise SmokeGuardError(
            f"{day} 为半日市（{session_open:%H:%M}–{session_close:%H:%M} ET），"
            "首次冒烟拒绝在半日市执行"
        )
    earliest = max(session_open + OPEN_BUFFER, datetime.combine(day, ALLOWED_START_ET, tzinfo=ET))
    latest = min(session_close - CLOSE_BUFFER, datetime.combine(day, ALLOWED_END_ET, tzinfo=ET))
    if not (earliest <= now_et < latest):
        raise SmokeGuardError(
            f"当前 {now_et:%H:%M:%S} ET 不在冒烟允许窗口 {earliest:%H:%M}–{latest:%H:%M} ET 内"
        )
    return day


def read_db_precheck(engine: Engine, trade_date: date) -> DbPrecheckSnapshot:
    """纯只读数据库预检：核查 live 开关为 'false'、当日 live/paper 执行与日报完成、读取预期持仓。"""
    required_jobs = [
        ("live", "daily_execute"),
        ("live", "daily_report"),
        ("paper", "daily_execute"),
        ("paper", "daily_report"),
    ]
    with Session(engine) as s:
        live_flag = s.scalar(
            select(SystemFlag.value).where(SystemFlag.key == trading_enabled_key("live"))
        )
        statuses: dict[tuple[str, str], str | None] = {}
        for mode, job_name in required_jobs:
            statuses[(mode, job_name)] = s.scalar(
                select(JobRun.status).where(
                    JobRun.mode == mode,
                    JobRun.job_name == job_name,
                    JobRun.trade_date == trade_date,
                )
            )
        running_rows = s.execute(
            select(JobRun.mode, JobRun.job_name).where(
                JobRun.trade_date == trade_date,
                JobRun.status == "running",
                JobRun.mode.in_(("live", "paper")),
            )
        ).all()
        exp_pos = expected_positions(s, "live")
    return DbPrecheckSnapshot(
        trading_enabled_live_raw=live_flag,
        job_statuses=statuses,
        running_jobs=[(str(m), str(j)) for m, j in running_rows],
        expected_live_positions=exp_pos,
    )


def assert_db_precheck(snap: DbPrecheckSnapshot, trade_date: date) -> None:
    if snap.trading_enabled_live_raw != "false":
        raise SmokeGuardError(
            f"trading_enabled:live 必须明确为 'false'，当前为 {snap.trading_enabled_live_raw!r}"
        )
    if snap.running_jobs:
        raise SmokeGuardError(f"{trade_date} 存在运行中的调度任务：{snap.running_jobs}")
    incomplete = [
        f"{m}:{j}={st!r}" for (m, j), st in sorted(snap.job_statuses.items()) if st != "success"
    ]
    if incomplete:
        raise SmokeGuardError(
            f"{trade_date} 必须等待当日 live/paper 执行与日报全部完成，"
            f"当前未就绪：{', '.join(incomplete)}"
        )


def fetch_verified_realtime_price(
    quote_client: Any,
    *,
    now_utc: datetime,
    manual_ref_price: Decimal | None = None,
) -> Decimal:
    """单次请求 get_stock_briefs，同源校验唯一标的、status=NORMAL、毫秒时间戳与正有限价格。"""
    df = quote_client.get_stock_briefs([SYMBOL])
    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        raise SmokeGuardError("实时行情返回空，拒绝提交（不静默回退延迟或人工价格）")
    if "symbol" not in df.columns:
        raise SmokeGuardError("实时行情缺少 symbol 列")
    matched = df[df["symbol"] == SYMBOL]
    if len(matched) != 1:
        raise SmokeGuardError(f"实时行情必须恰好包含 1 行 {SYMBOL}，实际 {len(matched)} 行")
    row = matched.iloc[0]

    # 校验交易状态：仅允许 NORMAL
    raw_status = row.get("status")
    if pd.isna(raw_status) or str(raw_status).upper() != "NORMAL":
        raise SmokeGuardError(f"{SYMBOL} 实时行情交易状态非 NORMAL：{raw_status!r}")

    # 校验原始毫秒时间戳（拒绝 None / NaN / 非正数 / 过期）
    raw_ts = row.get("latest_time")
    if raw_ts is None or pd.isna(raw_ts):
        raise SmokeGuardError("实时行情缺少原始时间戳 latest_time，拒绝提交")
    try:
        ts_val = float(raw_ts)
    except (TypeError, ValueError) as e:
        raise SmokeGuardError(f"实时行情时间戳非法：{raw_ts!r}") from e
    if not math.isfinite(ts_val) or ts_val <= 0:
        raise SmokeGuardError(f"实时行情时间戳非法：{raw_ts!r}")
    quote_dt = datetime.fromtimestamp(ts_val / 1000.0, tz=UTC)
    age = abs((now_utc - quote_dt).total_seconds())
    if age > MAX_QUOTE_AGE_SECONDS:
        raise SmokeGuardError(f"实时行情已过期（延迟 {age:.1f}s > {MAX_QUOTE_AGE_SECONDS}s）")

    # 校验价格正有限
    raw_px = row.get("latest_price")
    if raw_px is None or pd.isna(raw_px):
        raise SmokeGuardError("实时行情缺少 latest_price")
    rt_price = parse_positive_price(str(raw_px), "realtime latest_price")

    # 若提供了人工参考价，仅作为交叉验证（偏差 <= 1%）
    if manual_ref_price is not None:
        m_price = parse_positive_price(manual_ref_price, "manual_ref_price")
        diff = abs(rt_price - m_price) / rt_price
        if diff > MAX_REF_DIVERGENCE:
            raise SmokeGuardError(
                f"实时行情 {rt_price} 与人工参考价 {m_price} 偏差 {diff:.2%} 超过 1%"
            )
    return rt_price


def validate_manual_ref_freshness(manual_ref_time: datetime | None, now_utc: datetime) -> float:
    """校验人工核对现价的采集时间仍在保守有效期内（-5s <= age <= 60s）。"""
    if manual_ref_time is None or manual_ref_time.tzinfo is None:
        raise SmokeGuardError("delay 模式必须提供带时区的 --manual-ref-time")
    if now_utc.tzinfo is None:
        raise SmokeGuardError("当前时间必须带时区")
    age = (now_utc - manual_ref_time.astimezone(UTC)).total_seconds()
    if age < -MAX_MANUAL_REF_FUTURE_SKEW_SECONDS:
        raise SmokeGuardError(
            f"人工核价时间超前当前时间 {-age:.1f}s"
            f"（超过容差 {MAX_MANUAL_REF_FUTURE_SKEW_SECONDS}s）"
        )
    if age > MAX_MANUAL_REF_AGE_SECONDS:
        raise SmokeGuardError(
            f"人工核对现价已过期（距核价已过 {age:.1f}s > {MAX_MANUAL_REF_AGE_SECONDS}s），"
            "禁止继续使用旧价格"
        )
    return age


def _parse_strict_halted_zero(raw_halted: Any) -> int:
    """严格校验延迟行情 halted 字段为合法零值（拒绝 bytes/容器/字符串/NaN/非零 Decimal）。"""
    import numbers

    if isinstance(raw_halted, (bool, np.bool_)):
        if bool(raw_halted):
            raise SmokeGuardError(f"{SYMBOL} 延迟行情显示停牌（halted=True）")
        return 0
    if raw_halted is None or isinstance(raw_halted, (str, bytes, bytearray)):
        raise SmokeGuardError(f"{SYMBOL} 延迟行情 halted 状态异常：{raw_halted!r}")
    if isinstance(raw_halted, Decimal):
        if not raw_halted.is_finite() or raw_halted != 0:
            raise SmokeGuardError(f"{SYMBOL} 延迟行情 halted 非零：{raw_halted!r}")
        return 0
    if isinstance(raw_halted, numbers.Integral):
        if int(raw_halted) != 0:
            raise SmokeGuardError(f"{SYMBOL} 延迟行情 halted 非零：{raw_halted!r}")
        return 0
    if isinstance(raw_halted, numbers.Real):
        fval = float(raw_halted)
        if not math.isfinite(fval) or fval != 0.0:
            raise SmokeGuardError(f"{SYMBOL} 延迟行情显示停牌或状态异常（halted={raw_halted!r}）")
        return 0
    raise SmokeGuardError(f"{SYMBOL} 延迟行情 halted 类型非法：{type(raw_halted).__name__}")


def _parse_strict_ms_timestamp(raw_ts: Any, label: str) -> tuple[int, datetime]:
    """严格校验正有限 13 位整数毫秒时间戳（拒绝 bytes/str/bool/非整数/溢出/容器）。"""
    import numbers

    if raw_ts is None or isinstance(raw_ts, (bool, np.bool_, str, bytes, bytearray)):
        raise SmokeGuardError(f"{label} 缺少合法毫秒时间戳：{raw_ts!r}")
    ts_ms: int
    if isinstance(raw_ts, numbers.Integral):
        ts_ms = int(raw_ts)
    elif isinstance(raw_ts, Decimal):
        if not raw_ts.is_finite() or raw_ts != int(raw_ts):
            raise SmokeGuardError(f"{label} 时间戳必须为精确整数毫秒：{raw_ts!r}")
        ts_ms = int(raw_ts)
    elif isinstance(raw_ts, numbers.Real):
        try:
            fval = float(raw_ts)
        except OverflowError as e:
            raise SmokeGuardError(f"{label} 时间戳溢出：{raw_ts!r}") from e
        if not math.isfinite(fval) or not fval.is_integer():
            raise SmokeGuardError(f"{label} 时间戳必须为正整数毫秒：{raw_ts!r}")
        ts_ms = int(fval)
    else:
        raise SmokeGuardError(f"{label} 时间戳类型非法：{type(raw_ts).__name__}")
    if not (1_000_000_000_000 <= ts_ms < 10_000_000_000_000):
        raise SmokeGuardError(f"{label} 时间戳量级异常（需 13 位毫秒）：{ts_ms}")
    return ts_ms, datetime.fromtimestamp(ts_ms / 1000.0, tz=UTC)


def fetch_verified_delay_quote(
    quote_client: Any,
    *,
    now_fn: Callable[[], datetime],
    cal: TradingCalendar,
    trade_date: date,
    manual_ref_price: Decimal | None,
    manual_ref_time: datetime | None,
) -> VerifiedQuote:
    """显式 delay 模式：延迟行情（get_stock_delay_briefs）与人工核对现价双源交叉校验。"""
    if manual_ref_price is None:
        raise SmokeGuardError("delay 模式必须提供 --manual-ref-price")
    m_price = parse_positive_price(manual_ref_price, "manual_ref_price")
    validate_manual_ref_freshness(manual_ref_time, now_fn())
    assert manual_ref_time is not None

    df = quote_client.get_stock_delay_briefs([SYMBOL])
    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        raise SmokeGuardError("延迟行情返回空，拒绝提交")
    if df.columns.duplicated().any():
        raise SmokeGuardError("延迟行情包含重复列名，拒绝提交")
    required_cols = ("symbol", "close", "time", "halted")
    missing_cols = [c for c in required_cols if c not in df.columns]
    if missing_cols:
        raise SmokeGuardError(f"延迟行情缺少必要列：{missing_cols}")
    if len(df) != 1:
        raise SmokeGuardError(f"延迟行情必须恰好返回 1 行 {SYMBOL}，实际 {len(df)} 行")
    row = df.iloc[0]
    if str(row["symbol"]) != SYMBOL:
        raise SmokeGuardError(f"延迟行情标的异常：期望 {SYMBOL}，实际 {row['symbol']!r}")

    halted_val = _parse_strict_halted_zero(row["halted"])
    ts_ms, quote_dt = _parse_strict_ms_timestamp(row["time"], "延迟行情")

    checked_now = now_fn()
    manual_age = validate_manual_ref_freshness(manual_ref_time, checked_now)
    quote_age = (checked_now - quote_dt).total_seconds()
    if quote_age < -MAX_DELAY_FUTURE_SKEW_SECONDS:
        raise SmokeGuardError(
            f"延迟行情时间戳超前当前时间 {-quote_age:.1f}s（容差 {MAX_DELAY_FUTURE_SKEW_SECONDS}s）"
        )
    if quote_age > MAX_DELAY_QUOTE_AGE_SECONDS:
        raise SmokeGuardError(
            f"延迟行情已过期（延迟 {quote_age:.1f}s > {MAX_DELAY_QUOTE_AGE_SECONDS}s）"
        )

    quote_et = quote_dt.astimezone(ET)
    if quote_et.date() != trade_date:
        raise SmokeGuardError(
            f"延迟行情交易日不匹配：行情 {quote_et.date()} != 授权交易日 {trade_date}"
        )
    session_open = cal.session_open(trade_date).astimezone(ET)
    session_close = cal.session_close(trade_date).astimezone(ET)
    if not (session_open <= quote_et < session_close):
        raise SmokeGuardError(
            f"延迟行情时间 {quote_et:%H:%M:%S} ET 不在常规交易时段 "
            f"{session_open:%H:%M}–{session_close:%H:%M} ET 内"
        )

    raw_close = row["close"]
    if raw_close is None or pd.isna(raw_close):
        raise SmokeGuardError("延迟行情缺少 close 价格")
    delay_price = parse_positive_price(str(raw_close), "delay close")

    divergence = abs(m_price - delay_price) / delay_price
    if divergence > MAX_DELAY_DIVERGENCE:
        raise SmokeGuardError(
            f"人工参考价 {m_price} 与延迟行情 {delay_price} 偏差 {divergence:.2%} "
            f"超过上限 {MAX_DELAY_DIVERGENCE:.0%}，拒绝提交"
        )

    evidence = {
        "quote_source": "delay",
        "delay_price": str(delay_price),
        "quote_time_ms": ts_ms,
        "quote_age_seconds": round(quote_age, 1),
        "halted": halted_val,
        "manual_ref_price": str(m_price),
        "manual_ref_time": manual_ref_time.astimezone(UTC).isoformat(),
        "manual_ref_age_seconds": round(manual_age, 1),
        "divergence": str(divergence.quantize(Decimal("0.000001"))),
        "effective_ref_price": str(m_price),
    }
    return VerifiedQuote(effective_ref_price=m_price, evidence=evidence)


def fetch_verified_quote(
    quote_client: Any,
    *,
    cfg: SmokeConfig,
    now_fn: Callable[[], datetime],
    cal: TradingCalendar,
    trade_date: date,
) -> VerifiedQuote:
    """按显式 --quote-source 获取并校验行情，严禁静默回退。"""
    if cfg.quote_source == "realtime":
        rt_px = fetch_verified_realtime_price(
            quote_client, now_utc=now_fn(), manual_ref_price=cfg.manual_ref_price
        )
        return VerifiedQuote(
            effective_ref_price=rt_px,
            evidence={
                "quote_source": "realtime",
                "effective_ref_price": str(rt_px),
                "manual_ref_price": str(cfg.manual_ref_price)
                if cfg.manual_ref_price is not None
                else None,
            },
        )
    if cfg.quote_source == "delay":
        return fetch_verified_delay_quote(
            quote_client,
            now_fn=now_fn,
            cal=cal,
            trade_date=trade_date,
            manual_ref_price=cfg.manual_ref_price,
            manual_ref_time=cfg.manual_ref_time,
        )
    raise SmokeGuardError(f"非法行情源 {cfg.quote_source!r}，仅允许 {VALID_QUOTE_SOURCES}")


def build_and_verify_sdk_order(
    account: str,
    req: OrderRequest,
    max_notional_usd: Decimal,
) -> tuple[Any, dict[str, Any]]:
    """构造唯一待提交 SDK Order，并完成业务层 + SDK 最终序列化参数层双重校验。"""
    if req.symbol != SYMBOL:
        raise SmokeGuardError(f"仅允许 {SYMBOL}，收到 {req.symbol!r}")
    if req.order_type is not OrderType.LIMIT or req.limit_price is None:
        raise SmokeGuardError("阶段 C 仅允许限价单（LIMIT）")
    notional = req.qty * req.limit_price
    if notional < MIN_ORDER_NOTIONAL_USD:
        raise SmokeGuardError(f"委托名义金额 {notional} 低于最低门槛 {MIN_ORDER_NOTIONAL_USD} USD")
    if notional > max_notional_usd:
        raise SmokeGuardError(f"委托名义金额 {notional} 超过上限 {max_notional_usd} USD")

    from tigeropen.common.util.contract_utils import stock_contract
    from tigeropen.common.util.order_utils import limit_order
    from tigeropen.trade.request.model import PlaceModifyOrderParams

    scaled_qty, qty_scale = _encode_qty(req.qty)
    contract = stock_contract(symbol=req.symbol, currency="USD")
    action = "BUY" if req.side is Side.BUY else "SELL"
    sdk_order = limit_order(
        account=account,
        contract=contract,
        action=action,
        quantity=scaled_qty,
        limit_price=float(req.limit_price),
        time_in_force="DAY",
    )
    if qty_scale is not None:
        sdk_order.quantity_scale = qty_scale
    sdk_order.outside_rth = False
    sdk_order.user_mark = req.client_order_id

    # 通过 SDK 真实请求参数序列化器校验最终发往接口的 total_quantity / total_quantity_scale
    params = PlaceModifyOrderParams()
    params.account = sdk_order.account
    params.contract = sdk_order.contract
    params.action = sdk_order.action
    params.order_type = sdk_order.order_type
    params.quantity = sdk_order.quantity
    params.quantity_scale = sdk_order.quantity_scale
    params.limit_price = sdk_order.limit_price
    params.time_in_force = sdk_order.time_in_force
    params.outside_rth = sdk_order.outside_rth
    params.user_mark = sdk_order.user_mark
    wire = params.to_openapi_dict()

    wire_qty = wire.get("total_quantity")
    wire_scale = wire.get("total_quantity_scale") or 0
    if wire_qty is None:
        raise SmokeGuardError("SDK 序列化缺少 total_quantity")
    reconstructed_qty = Decimal(str(wire_qty)) * (Decimal(10) ** -int(wire_scale))
    if reconstructed_qty != req.qty:
        raise SmokeGuardError(
            f"SDK 最终序列化数量/scale 校验失败：期望 {req.qty}，反算 {reconstructed_qty} "
            f"(total_quantity={wire_qty}, total_quantity_scale={wire_scale})"
        )
    if (
        wire.get("account") != account
        or wire.get("symbol") != SYMBOL
        or wire.get("currency") != "USD"
        or wire.get("action") != action
        or wire.get("order_type") != "LMT"
        or wire.get("time_in_force") != "DAY"
        or wire.get("outside_rth") is not False
        or wire.get("user_mark") != req.client_order_id
        or Decimal(str(wire.get("limit_price"))) != req.limit_price
    ):
        raise SmokeGuardError(f"SDK 最终序列化属性校验失败：{wire}")
    reconstructed_notional = reconstructed_qty * Decimal(str(wire.get("limit_price")))
    if reconstructed_notional < MIN_ORDER_NOTIONAL_USD:
        raise SmokeGuardError(
            f"SDK 最终序列化反算金额 {reconstructed_notional} 低于最低门槛 "
            f"{MIN_ORDER_NOTIONAL_USD} USD"
        )
    if reconstructed_notional > max_notional_usd:
        raise SmokeGuardError(
            f"SDK 最终序列化反算金额 {reconstructed_notional} 超过上限 {max_notional_usd} USD"
        )
    wire_summary = {
        "symbol": str(wire.get("symbol")),
        "action": str(wire.get("action")),
        "total_quantity": wire_qty,
        "total_quantity_scale": wire_scale,
        "limit_price": str(wire.get("limit_price")),
        "time_in_force": str(wire.get("time_in_force")),
        "outside_rth": bool(wire.get("outside_rth")),
        "user_mark": str(wire.get("user_mark")),
        "notional_usd": str(notional),
    }
    return sdk_order, wire_summary


_MAX_PREVIEW_MAGNITUDE = Decimal("1e12")


def _is_missing_preview_field(val: Any) -> bool:
    return val is None or (isinstance(val, str) and not val.strip())


def _parse_preview_nonneg_decimal(raw: Any, label: str) -> Decimal:
    """严格解析预览金额字段为有限非负 Decimal（拒绝 bool/bytes/容器/负数/溢出/下划线字符串）。"""
    import numbers

    if isinstance(raw, (bool, np.bool_, bytes, bytearray)):
        raise SmokeGuardError(f"券商预览字段 {label} 类型非法：{type(raw).__name__}")
    if isinstance(raw, Decimal):
        val = raw
    elif isinstance(raw, str):
        stripped = raw.strip()
        if not stripped or "_" in stripped:
            raise SmokeGuardError(f"券商预览字段 {label} 格式非法")
        try:
            val = Decimal(stripped)
        except InvalidOperation as e:
            raise SmokeGuardError(f"券商预览字段 {label} 无法解析") from e
    elif isinstance(raw, numbers.Integral):
        iv = int(raw)
        if iv < 0 or iv > 10**12:
            raise SmokeGuardError(f"券商预览字段 {label} 整数越界")
        val = Decimal(iv)
    elif isinstance(raw, numbers.Real):
        try:
            val = Decimal(str(raw))
        except (InvalidOperation, ValueError) as e:
            raise SmokeGuardError(f"券商预览字段 {label} 无法解析") from e
    else:
        raise SmokeGuardError(f"券商预览字段 {label} 类型非法：{type(raw).__name__}")
    if not val.is_finite() or val < 0 or val > _MAX_PREVIEW_MAGNITUDE:
        raise SmokeGuardError(f"券商预览字段 {label} 数值越界或为负")
    return val


def verify_broker_preview(
    trade_client: Any,
    sdk_order: Any,
    max_notional_usd: Decimal,
) -> dict[str, Any]:
    """按 tigeropen==3.8.0 preview_order 真实字段校验券商预览结果（兼容环球与综合账户）。

    - 仅接受非空 dict；
    - 存在任何非空 warning_text 立即拒绝；
    - 存在 is_pass 或包含 commission 时，is_pass 必须严格为 True；
    - 存在非 None 的 account 且 sdk_order 含 account 时，要求精确非空匹配；
    - 兼容 max_commission（环球）与 commission（综合）及 gst，校验总费用上限；
    - 校验保证金均非负、币种均为 USD、保证金增量 <= max_notional_usd * 1.2。
    """
    preview_fn = getattr(trade_client, "preview_order", None)
    if not callable(preview_fn):
        raise SmokeGuardError("当前 TradeClient 不支持 preview_order，无法完成券商预览校验")
    preview = preview_fn(sdk_order)
    if not isinstance(preview, dict) or not preview:
        raise SmokeGuardError(
            f"券商 preview_order 返回非预期空/非字典结果：{type(preview).__name__}"
        )

    warning = preview.get("warning_text")
    if warning is not None and str(warning).strip():
        raise SmokeGuardError("券商 preview_order 返回非空 warning_text，拒绝下单")

    if "is_pass" in preview and preview["is_pass"] is not True:
        raise SmokeGuardError(
            f"券商 preview_order 未通过校验（is_pass 类型={type(preview['is_pass']).__name__}）"
        )

    order_acct = getattr(sdk_order, "account", None)
    if "account" in preview and preview["account"] is not None:
        raw_acct = preview["account"]
        if isinstance(raw_acct, (bool, np.bool_, bytes, bytearray)) or not str(raw_acct).strip():
            raise SmokeGuardError("券商 preview_order 返回无效空账户")
        if not _is_missing_preview_field(order_acct) and str(raw_acct) != str(order_acct):
            raise SmokeGuardError(
                f"券商 preview_order 返回账户与下单账户不匹配（{mask_account(str(raw_acct))}）"
            )

    required_base = (
        "init_margin_before",
        "init_margin",
        "margin_currency",
        "commission_currency",
    )
    missing = [k for k in required_base if _is_missing_preview_field(preview.get(k))]
    if missing:
        raise SmokeGuardError(f"券商 preview_order 缺少必要成功字段：{missing}")

    has_max_comm = not _is_missing_preview_field(preview.get("max_commission"))
    has_comm = not _is_missing_preview_field(preview.get("commission"))
    if not has_max_comm and not has_comm:
        raise SmokeGuardError(
            "券商 preview_order 缺少费用字段（需至少包含 max_commission 或 commission）"
        )
    if has_comm and preview.get("is_pass") is not True:
        raise SmokeGuardError("包含 commission 的 preview_order 必须显式 is_pass=True")

    margin_ccy = str(preview["margin_currency"]).upper()
    if margin_ccy != "USD":
        raise SmokeGuardError(f"券商预览保证金币种非 USD：{margin_ccy!r}")
    comm_ccy = str(preview["commission_currency"]).upper()
    if comm_ccy != "USD":
        raise SmokeGuardError(f"券商预览佣金币种非 USD：{comm_ccy!r}")

    margin_before = _parse_preview_nonneg_decimal(
        preview["init_margin_before"], "init_margin_before"
    )
    margin_after = _parse_preview_nonneg_decimal(preview["init_margin"], "init_margin")

    comm_candidates: list[Decimal] = []
    parsed_max_comm: Decimal | None = None
    parsed_comm: Decimal | None = None
    if has_max_comm:
        parsed_max_comm = _parse_preview_nonneg_decimal(preview["max_commission"], "max_commission")
        comm_candidates.append(parsed_max_comm)
    if has_comm:
        parsed_comm = _parse_preview_nonneg_decimal(preview["commission"], "commission")
        comm_candidates.append(parsed_comm)
    est_comm = max(comm_candidates)

    parsed_min_comm = ""
    if "min_commission" in preview and preview["min_commission"] is not None:
        parsed_min_comm = str(
            _parse_preview_nonneg_decimal(preview["min_commission"], "min_commission")
        )

    gst_val = Decimal("0")
    if "gst" in preview and preview["gst"] is not None:
        gst_val = _parse_preview_nonneg_decimal(preview["gst"], "gst")
    total_est_fee = est_comm + gst_val
    if total_est_fee > HARD_MAX_COMMISSION_USD:
        raise SmokeGuardError(
            f"券商预览最高佣金/预估总费用 {total_est_fee} USD（佣金 {est_comm} + gst {gst_val}）"
            f"超出微额阈值 {HARD_MAX_COMMISSION_USD} USD"
        )

    margin_delta = margin_after - margin_before
    margin_cap = max_notional_usd * Decimal("1.2")
    if margin_delta > margin_cap:
        raise SmokeGuardError(
            f"券商预览保证金增量 {margin_delta} USD 超过安全上限 {margin_cap} USD"
        )
    comm_source = (
        "max_commission+commission"
        if (has_max_comm and has_comm)
        else ("max_commission" if has_max_comm else "commission")
    )
    return {
        "init_margin_before": str(margin_before),
        "init_margin": str(margin_after),
        "margin_delta": str(margin_delta),
        "min_commission": parsed_min_comm,
        "max_commission": str(est_comm),
        "commission": str(parsed_comm) if parsed_comm is not None else "",
        "gst": str(gst_val),
        "total_estimated_fee": str(total_est_fee),
        "commission_source": comm_source,
        "commission_currency": comm_ccy,
        "is_pass": preview.get("is_pass"),
    }


def _serialize_charges(raw_charges: Any) -> list[dict[str, Any]]:
    """结构化提取 tigeropen Order.charges（list[Charge] -> list[dict]）。"""
    if not raw_charges:
        return []
    out: list[dict[str, Any]] = []
    for ch in raw_charges:
        if isinstance(ch, dict):
            out.append({str(k): str(v) for k, v in ch.items()})
            continue
        details = []
        for d in getattr(ch, "details", None) or []:
            details.append(
                {
                    "type": str(getattr(d, "type", "")),
                    "type_desc": str(getattr(d, "type_desc", "")),
                    "original_amount": str(getattr(d, "original_amount", "")),
                    "after_discount_amount": str(getattr(d, "after_discount_amount", "")),
                }
            )
        out.append(
            {
                "category": str(getattr(ch, "category", "")),
                "category_desc": str(getattr(ch, "category_desc", "")),
                "total": str(getattr(ch, "total", "")),
                "details": details,
            }
        )
    return out


def extract_raw_order_receipt(raw_order: Any) -> dict[str, Any]:
    """只读回执白名单提取器：保留 SDK 原始状态、scale、commission 符号、结构化 charges 与 gst。"""
    if raw_order is None:
        return {}
    raw_status = getattr(raw_order, "_status", None)
    derived_status = getattr(raw_order, "status", None)
    return {
        "id": str(getattr(raw_order, "id", "")),
        "raw_status": str(getattr(raw_status, "name", raw_status)),
        "derived_status": str(getattr(derived_status, "name", derived_status)),
        "quantity": repr(getattr(raw_order, "quantity", None)),
        "quantity_scale": repr(getattr(raw_order, "quantity_scale", None)),
        "filled": repr(getattr(raw_order, "filled", None)),
        "filled_scale": repr(getattr(raw_order, "filled_scale", None)),
        "avg_fill_price": repr(getattr(raw_order, "avg_fill_price", None)),
        "limit_price": repr(getattr(raw_order, "limit_price", None)),
        "commission": repr(getattr(raw_order, "commission", None)),
        "charges": _serialize_charges(getattr(raw_order, "charges", None)),
        "gst": repr(getattr(raw_order, "gst", None)),
        "outside_rth": repr(getattr(raw_order, "outside_rth", None)),
        "user_mark": repr(getattr(raw_order, "user_mark", None)),
    }


def fetch_order_with_receipt(
    broker: TigerBroker, trade_client: Any, order_id: str
) -> tuple[OrderStatus, dict[str, Any], Any]:
    """同时采集原始回执（show_charges=True）与 TigerBroker 标准化 OrderStatus。"""
    raw_order = trade_client.get_order(id=int(order_id), show_charges=True)
    if raw_order is None:
        raise BrokerError(f"订单不存在：{order_id}")
    receipt = extract_raw_order_receipt(raw_order)
    normalized = broker._to_status(raw_order)
    return normalized, receipt, raw_order


def verify_order_ownership(
    *,
    raw_order: Any,
    st: OrderStatus,
    expected_order_id: str,
    expected_account: str,
    req: OrderRequest,
) -> None:
    """严格核验订单完整归属（id、account 非空且精确匹配、symbol、side、qty、limit、user_mark）。"""
    raw_acct = getattr(raw_order, "account", None)
    if (
        st.order_id != expected_order_id
        or raw_acct in (None, "")
        or str(raw_acct) != expected_account
        or st.symbol != req.symbol
        or st.side is not req.side
        or st.qty != req.qty
        or st.limit_price != req.limit_price
        or st.client_order_id != req.client_order_id
    ):
        raise SmokeGuardError(
            f"订单归属冲突（禁止自动撤单，请人工核验）："
            f"expected(id={expected_order_id}, sym={req.symbol}, side={req.side.value}, "
            f"qty={format_qty(req.qty)}, limit={req.limit_price}, cid={req.client_order_id}) vs "
            f"actual(id={st.order_id}, sym={st.symbol}, side={st.side.value}, "
            f"qty={format_qty(st.qty)}, limit={st.limit_price}, cid={st.client_order_id})"
        )


def _write_all(fd: int, payload: bytes) -> None:
    view = memoryview(payload)
    total = 0
    while total < len(view):
        written = os.write(fd, view[total:])
        if written <= 0:
            raise OSError("短写失败：os.write 返回 0")
        total += written


def _fsync_dir(path: Path) -> None:
    dir_fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


class SmokeStateStore:
    """受控持久化目录 + 跨进程文件互斥锁 + 跨日账户级未决索引 + 原子持久化写入。"""

    def __init__(
        self,
        state_dir: Path,
        account: str,
        trade_date: date,
        *,
        strict_mode: bool = False,
        require_mount: bool = False,
    ) -> None:
        self._dir = self._ensure_secure_dir(
            state_dir, strict_mode=strict_mode, require_mount=require_mount
        )
        acct_tag = _account_hash(account)
        self._lock_path = self._dir / f"smoke-{acct_tag}.lock"
        self._index_path = self._dir / f"smoke-{acct_tag}-index.json"
        self.state_path = self._dir / f"smoke-{acct_tag}-{trade_date.isoformat()}.json"

    @staticmethod
    def _ensure_secure_dir(
        path: Path, *, strict_mode: bool = False, require_mount: bool = False
    ) -> Path:
        if path.is_symlink():
            raise SmokeGuardError(f"状态目录不得为符号链接：{path}")
        if not path.exists():
            if strict_mode:
                raise SmokeGuardError(f"实盘严格模式禁止自动创建缺失的状态目录：{path}")
            path.mkdir(parents=True, mode=0o700, exist_ok=True)
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise SmokeGuardError(f"状态目录不是合法目录：{path}")
        if st.st_uid != os.getuid():
            raise SmokeGuardError(f"状态目录属主与当前用户不一致：{path}")
        if stat.S_IMODE(st.st_mode) != 0o700:
            if strict_mode or path == DEFAULT_STATE_DIR:
                mode_str = oct(stat.S_IMODE(st.st_mode))
                raise SmokeGuardError(f"状态目录权限必须严格为 0700（实际 {mode_str}）：{path}")
            os.chmod(path, 0o700)
        if require_mount and not os.path.ismount(path):
            raise SmokeGuardError(
                f"实盘状态目录 {path} 不是独立持久化挂载点（防止容器重建丢失状态），拒绝执行"
            )
        return path

    @contextmanager
    def acquire_lock(self) -> Iterator[None]:
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self._lock_path, flags, 0o600)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                raise SmokeGuardError(f"锁文件不安全：{self._lock_path}")
            os.fchmod(fd, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as e:
                raise SmokeGuardError("已有另一个阶段 C 冒烟进程持有执行锁，拒绝并发运行") from e
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _read_json(self, path: Path) -> dict[str, Any] | None:
        try:
            lst = os.lstat(path)
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
            raise SmokeGuardError(f"状态文件不得为符号链接或非常规文件：{path}")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags)
            try:
                chunks: list[bytes] = []
                while True:
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
                raw = b"".join(chunks).decode("utf-8")
            finally:
                os.close(fd)
            parsed = json.loads(raw)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
            raise SmokeGuardError(f"状态文件损坏，需人工核验：{path}（{e}）") from e
        if not isinstance(parsed, dict):
            raise SmokeGuardError(f"状态文件结构非法：{path}")
        return parsed

    def _write_json(self, path: Path, data: dict[str, Any]) -> None:
        try:
            lst = os.lstat(path)
            if stat.S_ISLNK(lst.st_mode):
                raise SmokeGuardError(f"目标状态文件不得为符号链接：{path}")
        except FileNotFoundError:
            pass
        payload = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(prefix=".smoke-", suffix=".tmp", dir=str(self._dir))
        tmp_path = Path(tmp_name)
        try:
            os.fchmod(fd, 0o600)
            _write_all(fd, payload)
            os.fsync(fd)
        except Exception:
            os.close(fd)
            tmp_path.unlink(missing_ok=True)
            raise
        os.close(fd)
        os.replace(tmp_path, path)
        _fsync_dir(self._dir)

    def load_index(self) -> dict[str, Any]:
        loaded = self._read_json(self._index_path)
        if loaded is None:
            return {
                "used_token_hashes": [],
                "unresolved_file": None,
                "closed_dates": [],
            }
        required_keys = ("used_token_hashes", "unresolved_file", "closed_dates")
        if any(k not in loaded for k in required_keys):
            raise SmokeGuardError(f"账户索引文件缺少必要字段，拒绝静默重置：{self._index_path}")
        return loaded

    def save_index(self, data: dict[str, Any]) -> None:
        self._write_json(self._index_path, data)

    def load_state(self) -> dict[str, Any] | None:
        return self._read_json(self.state_path)

    def save_state(self, data: dict[str, Any]) -> None:
        self._write_json(self.state_path, data)

    def check_no_unresolved_or_closed_today(
        self, trade_date: date
    ) -> tuple[bool, str, dict[str, Any], Path | None]:
        """检查跨日未决状态与同日已闭环记录（防止跨日绕过 UNKNOWN 或覆盖同日 CLOSED）。"""
        idx = self.load_index()
        unresolved = idx.get("unresolved_file")
        if unresolved:
            unresolved_path = Path(str(unresolved))
            unresolved_data = self._read_json(unresolved_path) or {}
            return (
                False,
                f"检测到跨日未决冒烟记录（{unresolved}），禁止新下单，请先只读恢复核验",
                unresolved_data,
                unresolved_path,
            )
        if trade_date.isoformat() in (idx.get("closed_dates") or []):
            return (
                False,
                f"{trade_date} 当日冒烟已闭环（CLOSED），禁止同日覆盖或重复复用 client_order_id",
                self.load_state() or {},
                self.state_path,
            )
        existing = self.load_state()
        if existing is not None:
            phase = existing.get("phase")
            return (
                False,
                f"检测到已存在的当日状态文件（phase={phase!r}），拒绝覆盖：{self.state_path}",
                existing,
                self.state_path,
            )
        return True, "", {}, None

    def is_token_used(self, token: str) -> bool:
        idx = self.load_index()
        return _token_hash(token) in (idx.get("used_token_hashes") or [])

    def mark_started(self, token: str, trade_date: date) -> None:
        idx = self.load_index()
        hashes = list(idx.get("used_token_hashes") or [])
        th = _token_hash(token)
        if th not in hashes:
            hashes.append(th)
        idx["used_token_hashes"] = hashes
        idx["unresolved_file"] = str(self.state_path)
        idx["last_trade_date"] = trade_date.isoformat()
        self.save_index(idx)

    def mark_closed(self, trade_date: date) -> None:
        idx = self.load_index()
        idx["unresolved_file"] = None
        closed = list(idx.get("closed_dates") or [])
        if trade_date.isoformat() not in closed:
            closed.append(trade_date.isoformat())
        idx["closed_dates"] = closed
        self.save_index(idx)


def _fetch_positions_strict(broker: TigerBroker, trade_client: Any) -> dict[str, Position]:
    """先确认原始 get_positions 不返回 None（防止空仓基线误判），再通过 TigerBroker 解码。"""
    from tigeropen.common.consts import SecurityType

    raw = trade_client.get_positions(sec_type=SecurityType.STK)
    if raw is None:
        raise SmokeGuardError("老虎查询持仓返回 None，拒绝将其视为空仓")
    return broker.get_positions()


def _positions_qty_map(positions: dict[str, Position]) -> dict[str, Decimal]:
    return {s: p.qty for s, p in positions.items() if p.qty != 0}


def _check_positions_equal(expected: dict[str, Decimal], actual: dict[str, Position]) -> None:
    mismatches = compare(expected, _positions_qty_map(actual))
    if mismatches:
        raise SmokeGuardError("当前券商持仓与数据库预期不一致：" + "；".join(map(str, mismatches)))


def _fee_evidence_present(receipt: dict[str, Any], st: OrderStatus) -> bool:
    has_comm = st.commission is not None and st.commission > 0
    has_charges = bool(receipt.get("charges"))
    return has_comm or has_charges


def _poll_until_terminal(
    *,
    broker: TigerBroker,
    trade_client: Any,
    order_id: str,
    expected_account: str,
    req: OrderRequest,
    step_record: dict[str, Any],
    state: dict[str, Any],
    store: SmokeStateStore,
    timeout_seconds: float,
    poll_seconds: float,
    monotonic: Callable[[], float],
    sleep: Callable[[float], None],
    cancel_on_timeout: bool,
    stop_flag: Callable[[], bool],
) -> tuple[OrderStatus, dict[str, Any]]:
    """按单调时钟轮询订单至终态；每次回执立即持久化，校验归属，超时仅撤归属已确认的订单。"""
    deadline = monotonic() + timeout_seconds
    cancel_requested = False

    while True:
        st, receipt, raw_order = fetch_order_with_receipt(broker, trade_client, order_id)
        receipts = list(step_record.get("receipts") or [])
        receipts.append(receipt)
        step_record["receipts"] = receipts

        # 先在内存中核验并更新归属状态，再持久化（防止写盘失败导致 finally 使用过期归属状态）
        try:
            verify_order_ownership(
                raw_order=raw_order,
                st=st,
                expected_order_id=order_id,
                expected_account=expected_account,
                req=req,
            )
        except SmokeGuardError:
            step_record["ownership_conflict"] = True
            step_record["ownership_verified"] = False
            with suppress(Exception):
                store.save_state(state)
            raise
        step_record["ownership_verified"] = True
        store.save_state(state)

        if st.state.is_terminal:
            return st, receipt
        if stop_flag():
            raise SmokeGuardError("收到中断信号，停止轮询并进入受控清理")
        if monotonic() >= deadline:
            if cancel_on_timeout and not cancel_requested:
                step_record["cancel_requested"] = True
                store.save_state(state)
                broker.cancel_order(order_id)
                cancel_requested = True
                deadline = monotonic() + min(timeout_seconds, 30.0)
            else:
                raise SmokeGuardError(
                    f"订单 {order_id} 在超时后仍未到达终态（当前 {st.state.value}），需人工核验"
                )
        sleep(poll_seconds)


def _readonly_recovery_snapshot(
    trade_client: Any,
    broker: TigerBroker,
    state: dict[str, Any],
) -> dict[str, Any]:
    """只读恢复辅助：查询当前活动挂单与持仓，附带历史状态供人工核验。"""
    summary: dict[str, Any] = {"saved_state": state}
    try:
        summary["open_orders"] = [
            {
                "order_id": o.order_id,
                "cid": o.client_order_id,
                "symbol": o.symbol,
                "state": o.state.value,
                "filled": format_qty(o.filled_qty),
            }
            for o in broker.get_open_orders()
        ]
    except Exception as e:
        summary["open_orders_error"] = str(e)
    try:
        pos = _fetch_positions_strict(broker, trade_client)
        summary["positions"] = {s: format_qty(p.qty) for s, p in sorted(pos.items())}
    except Exception as e:
        summary["positions_error"] = str(e)
    return summary


@contextmanager
def _maybe_scheduler_locks(engine: Engine, trade_date: date) -> Iterator[None]:
    """在真实 PostgreSQL Engine 上与 scheduler-live 共享账户任务 advisory lock。"""
    connect_fn = getattr(engine, "connect", None)
    if not callable(connect_fn):
        yield
        return
    with ExitStack() as stack:
        for job_name in ("daily_execute", "daily_report"):
            got = stack.enter_context(job_lock(engine, job_name, trade_date, "live"))
            if not got:
                raise SmokeGuardError(f"live:{job_name} 正在其他进程中运行，拒绝并发执行冒烟")
        yield


def run_fractional_smoke(
    settings: Settings,
    cfg: SmokeConfig,
    *,
    engine: Engine,
    trade_client: Any = None,
    quote_client: Any = None,
    account: str | None = None,
    calendar: TradingCalendar | None = None,
    now: Callable[[], datetime] | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    hostname: str | None = None,
    out: TextIO | None = None,
) -> SmokeResult:
    """执行阶段 C 冒烟全流程（C1 预检 -> C2 撤单 -> C3 买入 -> C4 卖出 -> C5 收口）。"""
    stream = out or sys.stdout
    cal = calendar or get_calendar()
    now_fn = now or (lambda: datetime.now(UTC))

    # 1. 连接券商前先做所有不依赖 account 的守卫检查
    validate_pre_broker_env(settings, cfg, hostname=hostname)
    if trade_client is None or quote_client is None or account is None:
        trade_client, quote_client, account = make_clients(settings)
    verified_account = validate_account_identity(cfg, account)
    masked = mask_account(verified_account)

    # 2. 交易窗口校验（拒绝半日市与非允许窗口）
    now_utc = now_fn()
    trade_date = validate_trading_window(now_utc, cal)

    # 3. 跨进程文件锁 + 账户级跨日未决索引校验 + 与 scheduler-live 共享 DB advisory lock
    strict_dir = cfg.execute and not cfg.allow_custom_state_dir
    store = SmokeStateStore(
        cfg.state_dir,
        verified_account,
        trade_date,
        strict_mode=strict_dir,
        require_mount=strict_dir,
    )
    broker_quote_source = _BROKER_QUOTE_SOURCE_MAP.get(cfg.quote_source)
    if broker_quote_source is None:
        raise SmokeGuardError(f"非法行情源 {cfg.quote_source!r}")
    with store.acquire_lock(), _maybe_scheduler_locks(engine, trade_date):
        broker = TigerBroker(
            "live",
            verified_account,
            trade_client,
            quote_client,
            quote_source=broker_quote_source,
            allow_fractional=True,
        )
        ok_state, reason, existing, recovery_path = store.check_no_unresolved_or_closed_today(
            trade_date
        )
        if not ok_state:
            rec_info = _readonly_recovery_snapshot(trade_client, broker, existing)
            print(reason, file=stream)
            return SmokeResult(
                status="recovery_required",
                trade_date=trade_date,
                message=reason,
                state_file=recovery_path or store.state_path,
                orders=rec_info,
            )
        if cfg.execute and store.is_token_used(cfg.auth_token):
            raise SmokeGuardError("一次性 --auth-token 已被消费，拒绝重复触发交易")

        # 4. 数据库只读预检
        db_snap = read_db_precheck(engine, trade_date)
        assert_db_precheck(db_snap, trade_date)

        # 5. 券商只读预检（碎股能力、活动挂单、USD 资金、初始持仓与预期一致）
        caps = broker.fractional_support([SYMBOL])
        if caps.get(SYMBOL) is not FractionalSupport.SUPPORTED:
            raise SmokeGuardError(f"{SYMBOL} 碎股能力非 SUPPORTED：{caps.get(SYMBOL)}")
        open_orders = broker.get_open_orders()
        if open_orders:
            raise SmokeGuardError(f"当前账户存在 {len(open_orders)} 笔美股未完成挂单，拒绝开始冒烟")

        acct_before = broker.get_account()
        if acct_before.currency.upper() != "USD":
            raise SmokeGuardError(f"实盘账户币种非 USD：{acct_before.currency!r}")
        min_needed = cfg.max_notional_usd * Decimal("1.1")
        if acct_before.cash < min_needed or acct_before.buying_power < min_needed:
            raise SmokeGuardError(
                f"账户可用美元资金不足：cash={acct_before.cash}, "
                f"buying_power={acct_before.buying_power}, 至少需要 {min_needed} USD"
            )

        pos_before = _fetch_positions_strict(broker, trade_client)
        if SYMBOL in pos_before and pos_before[SYMBOL].qty != 0:
            raise SmokeGuardError(
                f"账户已持有 {SYMBOL}={format_qty(pos_before[SYMBOL].qty)} 股，要求初始持仓为 0"
            )
        _check_positions_equal(db_snap.expected_live_positions, pos_before)

        # 6. 单次行情获取与校验（按显式 --quote-source，绝不静默回退）
        q_c1 = fetch_verified_quote(
            quote_client, cfg=cfg, now_fn=now_fn, cal=cal, trade_date=trade_date
        )
        ref_price = q_c1.effective_ref_price
        cancel_price = round_limit_price(ref_price, Side.BUY, Decimal("1") - CANCEL_DISCOUNT)
        buy_price = round_limit_price(ref_price, Side.BUY, Decimal("1") + LIMIT_OFFSET)
        sell_price = round_limit_price(ref_price, Side.SELL, Decimal("1") - LIMIT_OFFSET)

        cancel_req = OrderRequest(
            client_order_id=make_client_order_id(trade_date, STRATEGY, SYMBOL, Side.BUY, 1),
            symbol=SYMBOL,
            side=Side.BUY,
            qty=CANCEL_TEST_QTY,
            order_type=OrderType.LIMIT,
            limit_price=cancel_price,
        )
        buy_req = OrderRequest(
            client_order_id=make_client_order_id(trade_date, STRATEGY, SYMBOL, Side.BUY, 2),
            symbol=SYMBOL,
            side=Side.BUY,
            qty=BUY_QTY,
            order_type=OrderType.LIMIT,
            limit_price=buy_price,
        )
        sell_req = OrderRequest(
            client_order_id=make_client_order_id(trade_date, STRATEGY, SYMBOL, Side.SELL, 1),
            symbol=SYMBOL,
            side=Side.SELL,
            qty=BUY_QTY,
            order_type=OrderType.LIMIT,
            limit_price=sell_price,
        )

        # dry-run 下先对 C2/C3 完成构造、序列化校验与券商预览
        sdk_c2_dry, _ = build_and_verify_sdk_order(
            verified_account, cancel_req, cfg.max_notional_usd
        )
        sdk_c3_dry, _ = build_and_verify_sdk_order(verified_account, buy_req, cfg.max_notional_usd)
        build_and_verify_sdk_order(verified_account, sell_req, cfg.max_notional_usd)
        preview_c2_dry = verify_broker_preview(trade_client, sdk_c2_dry, cfg.max_notional_usd)
        preview_c3_dry = verify_broker_preview(trade_client, sdk_c3_dry, cfg.max_notional_usd)

        before_summary = {
            "account": masked,
            "cash": str(acct_before.cash),
            "net_liquidation": str(acct_before.net_liquidation),
            "quote_source": cfg.quote_source,
            "ref_price": str(ref_price),
        }
        if cfg.quote_source == "delay":
            before_summary["delay_price"] = str(q_c1.evidence["delay_price"])
            before_summary["divergence"] = str(q_c1.evidence["divergence"])
        if not cfg.execute:
            extra_quote = (
                f" source=delay delay_px={q_c1.evidence['delay_price']} "
                f"age={q_c1.evidence['quote_age_seconds']}s div={q_c1.evidence['divergence']}"
                if cfg.quote_source == "delay"
                else " source=realtime"
            )
            msg = (
                f"DRY-RUN 预检通过：account={masked}{extra_quote} ref={ref_price} "
                f"C2={cancel_req.qty}@{cancel_price} (max_comm={preview_c2_dry['max_commission']}) "
                f"C3={buy_req.qty}@{buy_price} (max_comm={preview_c3_dry['max_commission']}) "
                f"C4={sell_req.qty}@{sell_price}"
            )
            print(msg, file=stream)
            return SmokeResult(
                status="dry_run_ok",
                trade_date=trade_date,
                message=msg,
                account_before=before_summary,
            )

        # ---- 正式执行：消费一次性令牌并写入未决索引 ----
        store.mark_started(cfg.auth_token, trade_date)
        state: dict[str, Any] = {
            "trade_date": trade_date.isoformat(),
            "account": masked,
            "phase": "C2_CANCEL",
            "account_before": before_summary,
            "orders": {},
        }
        store.save_state(state)

        stop_requested = False
        active_step: str | None = None
        active_order_id: str | None = None

        # 延迟处理信号：仅设标志，绝不在提交/清理临界区直接抛异常
        def _handle_signal(_signum: int, _frame: FrameType | None) -> None:
            nonlocal stop_requested
            stop_requested = True

        prev_int = signal.getsignal(signal.SIGINT)
        prev_term = signal.getsignal(signal.SIGTERM)
        try:
            signal.signal(signal.SIGINT, _handle_signal)
            signal.signal(signal.SIGTERM, _handle_signal)
        except ValueError:
            prev_int = prev_term = None

        def _prepare_and_submit(
            step_name: str, req: OrderRequest, quote_evidence: dict[str, Any]
        ) -> str:
            nonlocal active_step, active_order_id
            if stop_requested:
                raise SmokeGuardError(f"收到中断信号，拒绝进入步骤 {step_name}")
            # 每笔提交前重新检查交易窗口、数据库开关、运行中任务与人工报价时效
            now_check = now_fn()
            validate_trading_window(now_check, cal)
            if cfg.quote_source == "delay":
                validate_manual_ref_freshness(cfg.manual_ref_time, now_check)
            assert_db_precheck(read_db_precheck(engine, trade_date), trade_date)
            check_order_allowed("live", "tiger", verified_account)

            # 对最终实际提交的同一个 SDK Order 对象完成校验 + 序列化校验 + 券商预览
            sdk_order, wire_summary = build_and_verify_sdk_order(
                verified_account, req, cfg.max_notional_usd
            )
            preview_summary = verify_broker_preview(trade_client, sdk_order, cfg.max_notional_usd)

            step_rec: dict[str, Any] = {
                "client_order_id": req.client_order_id,
                "state": "INTENT_PERSISTED",
                "quote_evidence": {**quote_evidence, "limit_price": str(req.limit_price)},
                "wire": wire_summary,
                "preview": preview_summary,
                "ownership_verified": False,
                "ownership_conflict": False,
                "receipts": [],
            }
            state["orders"][step_name] = step_rec
            store.save_state(state)

            step_rec["state"] = "SUBMITTING"
            store.save_state(state)

            # 在 SUBMITTING 持久化之后、紧邻 place_order 前：先做 DB 复检，再做最终时效复检
            try:
                assert_db_precheck(read_db_precheck(engine, trade_date), trade_date)
                final_now = now_fn()
                if validate_trading_window(final_now, cal) != trade_date:
                    raise SmokeGuardError("提交前交易日发生切换，拒绝提交")
                if cfg.quote_source == "delay":
                    validate_manual_ref_freshness(cfg.manual_ref_time, final_now)
                    q_ms = quote_evidence.get("quote_time_ms")
                    if isinstance(q_ms, int):
                        q_dt = datetime.fromtimestamp(q_ms / 1000.0, tz=UTC)
                        q_age = (final_now - q_dt).total_seconds()
                        if q_age > MAX_DELAY_QUOTE_AGE_SECONDS:
                            raise SmokeGuardError(
                                f"提交前延迟行情已过期"
                                f"（{q_age:.1f}s > {MAX_DELAY_QUOTE_AGE_SECONDS}s）"
                            )
                if stop_requested:
                    raise SmokeGuardError(f"提交前最终复检收到中断信号，中止步骤 {step_name}")
            except Exception:
                step_rec["state"] = "ABORTED_BEFORE_SUBMIT"
                with suppress(Exception):
                    store.save_state(state)
                raise

            try:
                raw_oid = trade_client.place_order(sdk_order)
                if not raw_oid:
                    raise BrokerError(f"老虎下单未返回订单号：{req.client_order_id}")
                oid = str(raw_oid)
            except Exception as e:
                step_rec["state"] = "UNKNOWN"
                step_rec["error"] = _redact(f"{type(e).__name__}: {e}", verified_account)
                state["phase"] = "RECOVERY_REQUIRED"
                store.save_state(state)
                raise SmokeGuardError(
                    f"步骤 {step_name} 下单结果未知（{step_rec['error']}），严禁重试，请转只读恢复"
                ) from e

            active_step = step_name
            active_order_id = oid
            step_rec["order_id"] = oid
            step_rec["state"] = "ACKNOWLEDGED"
            store.save_state(state)
            return oid

        closed_ok = False
        try:
            # ---- C2：撤单冒烟（第一笔，0.0100 股，先核实归属再撤单） ----
            q_c2 = fetch_verified_quote(
                quote_client, cfg=cfg, now_fn=now_fn, cal=cal, trade_date=trade_date
            )
            c2_req = OrderRequest(
                client_order_id=cancel_req.client_order_id,
                symbol=SYMBOL,
                side=Side.BUY,
                qty=CANCEL_TEST_QTY,
                order_type=OrderType.LIMIT,
                limit_price=round_limit_price(
                    q_c2.effective_ref_price, Side.BUY, Decimal("1") - CANCEL_DISCOUNT
                ),
            )
            c2_id = _prepare_and_submit("c2_cancel", c2_req, q_c2.evidence)
            c2_rec = state["orders"]["c2_cancel"]

            # 先在内存中核验完整归属再持久化；发生归属冲突绝不自动撤单
            c2_init_st, c2_init_receipt, c2_init_raw = fetch_order_with_receipt(
                broker, trade_client, c2_id
            )
            c2_rec["receipts"].append(c2_init_receipt)
            try:
                verify_order_ownership(
                    raw_order=c2_init_raw,
                    st=c2_init_st,
                    expected_order_id=c2_id,
                    expected_account=verified_account,
                    req=c2_req,
                )
            except SmokeGuardError:
                c2_rec["ownership_conflict"] = True
                c2_rec["ownership_verified"] = False
                with suppress(Exception):
                    store.save_state(state)
                raise
            c2_rec["ownership_verified"] = True
            store.save_state(state)

            if not c2_init_st.state.is_terminal:
                c2_rec["cancel_requested"] = True
                store.save_state(state)
                broker.cancel_order(c2_id)
                c2_st, _ = _poll_until_terminal(
                    broker=broker,
                    trade_client=trade_client,
                    order_id=c2_id,
                    expected_account=verified_account,
                    req=c2_req,
                    step_record=c2_rec,
                    state=state,
                    store=store,
                    timeout_seconds=cfg.timeout_seconds,
                    poll_seconds=cfg.poll_seconds,
                    monotonic=monotonic,
                    sleep=sleep,
                    cancel_on_timeout=False,
                    stop_flag=lambda: stop_requested,
                )
            else:
                c2_st = c2_init_st

            active_order_id = None
            c2_rec["state"] = "TERMINAL_CONFIRMED"
            c2_rec["terminal"] = c2_st.state.value
            c2_rec["filled_qty"] = format_qty(c2_st.filled_qty)
            store.save_state(state)

            if c2_st.state is not OrderState.CANCELLED or c2_st.filled_qty != 0:
                raise SmokeGuardError(
                    f"C2 撤单测试未满足 CANCELLED 且 0 成交（实际 {c2_st.state.value} "
                    f"filled={format_qty(c2_st.filled_qty)}），停止后续正常买入"
                )
            if broker.get_open_orders():
                raise SmokeGuardError("C2 撤单后仍存在活动挂单，停止进入正常买入")
            pos_after_c2 = _fetch_positions_strict(broker, trade_client)
            if SYMBOL in pos_after_c2 and pos_after_c2[SYMBOL].qty != 0:
                raise SmokeGuardError(
                    f"C2 撤单后检测到 {SYMBOL}={format_qty(pos_after_c2[SYMBOL].qty)} 股，"
                    "停止进入正常买入"
                )

            # ---- C3：正常碎股买入（第二笔，0.0200 股，重新取价并预览） ----
            state["phase"] = "C3_BUY"
            store.save_state(state)
            q_c3 = fetch_verified_quote(
                quote_client, cfg=cfg, now_fn=now_fn, cal=cal, trade_date=trade_date
            )
            c3_req = OrderRequest(
                client_order_id=buy_req.client_order_id,
                symbol=SYMBOL,
                side=Side.BUY,
                qty=BUY_QTY,
                order_type=OrderType.LIMIT,
                limit_price=round_limit_price(
                    q_c3.effective_ref_price, Side.BUY, Decimal("1") + LIMIT_OFFSET
                ),
            )
            c3_id = _prepare_and_submit("c3_buy", c3_req, q_c3.evidence)
            c3_rec = state["orders"]["c3_buy"]
            c3_st, c3_last_receipt = _poll_until_terminal(
                broker=broker,
                trade_client=trade_client,
                order_id=c3_id,
                expected_account=verified_account,
                req=c3_req,
                step_record=c3_rec,
                state=state,
                store=store,
                timeout_seconds=cfg.timeout_seconds,
                poll_seconds=cfg.poll_seconds,
                monotonic=monotonic,
                sleep=sleep,
                cancel_on_timeout=True,
                stop_flag=lambda: stop_requested,
            )
            active_order_id = None
            c3_rec["state"] = "TERMINAL_CONFIRMED"
            c3_rec["terminal"] = c3_st.state.value
            c3_rec["filled_qty"] = format_qty(c3_st.filled_qty)
            c3_rec["avg_fill_price"] = str(c3_st.avg_fill_price)
            c3_rec["commission"] = str(c3_st.commission)
            store.save_state(state)

            if c3_st.state is not OrderState.FILLED or c3_st.filled_qty != BUY_QTY:
                raise SmokeGuardError(
                    f"C3 买入未精确全成（实际 {c3_st.state.value} "
                    f"filled={format_qty(c3_st.filled_qty)}），不自动补买，停止"
                )
            if broker.get_open_orders():
                raise SmokeGuardError("C3 完成后仍存在未完成挂单，停止进入卖出")

            pos_mid = _fetch_positions_strict(broker, trade_client)
            qqq_pos = pos_mid.get(SYMBOL)
            if qqq_pos is None or qqq_pos.qty != BUY_QTY:
                got_qty = format_qty(qqq_pos.qty) if qqq_pos is not None else "0"
                raise SmokeGuardError(
                    f"C3 持仓增量校验失败：期望 {SYMBOL}={format_qty(BUY_QTY)}，实际 {got_qty}"
                )
            if qqq_pos.salable_qty is None or qqq_pos.salable_qty < BUY_QTY:
                raise SmokeGuardError(
                    f"C3 后 {SYMBOL} 可卖数量不足"
                    f"（salable_qty={qqq_pos.salable_qty!r}），拒绝正常卖出"
                )
            c3_rec["state"] = "POSITION_VERIFIED"
            store.save_state(state)

            # ---- C4：卖出闭环（第三笔，精确 0.0200 股，重新取价并预览后提交） ----
            state["phase"] = "C4_SELL"
            store.save_state(state)
            q_c4 = fetch_verified_quote(
                quote_client, cfg=cfg, now_fn=now_fn, cal=cal, trade_date=trade_date
            )
            c4_req = OrderRequest(
                client_order_id=sell_req.client_order_id,
                symbol=SYMBOL,
                side=Side.SELL,
                qty=BUY_QTY,
                order_type=OrderType.LIMIT,
                limit_price=round_limit_price(
                    q_c4.effective_ref_price, Side.SELL, Decimal("1") - LIMIT_OFFSET
                ),
            )
            c4_id = _prepare_and_submit("c4_sell", c4_req, q_c4.evidence)
            c4_rec = state["orders"]["c4_sell"]
            c4_st, c4_last_receipt = _poll_until_terminal(
                broker=broker,
                trade_client=trade_client,
                order_id=c4_id,
                expected_account=verified_account,
                req=c4_req,
                step_record=c4_rec,
                state=state,
                store=store,
                timeout_seconds=cfg.timeout_seconds,
                poll_seconds=cfg.poll_seconds,
                monotonic=monotonic,
                sleep=sleep,
                cancel_on_timeout=True,
                stop_flag=lambda: stop_requested,
            )
            active_order_id = None
            c4_rec["state"] = "TERMINAL_CONFIRMED"
            c4_rec["terminal"] = c4_st.state.value
            c4_rec["filled_qty"] = format_qty(c4_st.filled_qty)
            c4_rec["avg_fill_price"] = str(c4_st.avg_fill_price)
            c4_rec["commission"] = str(c4_st.commission)
            store.save_state(state)

            if c4_st.state is not OrderState.FILLED or c4_st.filled_qty != BUY_QTY:
                raise SmokeGuardError(
                    f"C4 卖出未精确全成（实际 {c4_st.state.value} "
                    f"filled={format_qty(c4_st.filled_qty)}），转人工处置"
                )

            # ---- C5：独立收口与费用完整性核查 ----
            if broker.get_open_orders():
                raise SmokeGuardError("C5 收口检查发现仍有未完成挂单")
            pos_after = _fetch_positions_strict(broker, trade_client)
            if _positions_qty_map(pos_after) != _positions_qty_map(pos_before):
                raise SmokeGuardError("C5 收口检查发现账户净持仓未恢复冒烟前状态")

            acct_after = broker.get_account()
            after_summary = {
                "account": masked,
                "cash": str(acct_after.cash),
                "net_liquidation": str(acct_after.net_liquidation),
                "cash_delta": str(acct_after.cash - acct_before.cash),
            }
            fees_ready = _fee_evidence_present(c3_last_receipt, c3_st) and _fee_evidence_present(
                c4_last_receipt, c4_st
            )
            final_status = "completed" if fees_ready else "completed_pending_fees"
            state["account_after"] = after_summary
            state["fees_ready"] = fees_ready
            c4_rec["state"] = "POSITION_VERIFIED"
            state["phase"] = "CLOSED"
            store.save_state(state)
            store.mark_closed(trade_date)
            closed_ok = True

            msg = (
                f"阶段 C 冒烟闭环完成（status={final_status}）：account={masked} "
                f"cash_delta={after_summary['cash_delta']} state_file={store.state_path}"
            )
            print(msg, file=stream)
            return SmokeResult(
                status=final_status,
                trade_date=trade_date,
                message=msg,
                state_file=store.state_path,
                orders=dict(state["orders"]),
                account_before=before_summary,
                account_after=after_summary,
            )
        finally:
            try:
                if not closed_ok:
                    # 仅对归属已确认且无归属冲突的活动订单执行撤单并轮询终态；归属冲突绝不自动撤单
                    active_rec = state["orders"].get(active_step or "", {})
                    can_cancel = (
                        active_order_id is not None
                        and active_rec.get("ownership_verified") is True
                        and not active_rec.get("ownership_conflict")
                    )
                    if can_cancel and active_order_id is not None:
                        try:
                            broker.cancel_order(active_order_id)
                            end_t = monotonic() + 15.0
                            while monotonic() < end_t:
                                st_c, rc_c, _ = fetch_order_with_receipt(
                                    broker, trade_client, active_order_id
                                )
                                if active_step and active_step in state["orders"]:
                                    state["orders"][active_step]["receipts"].append(rc_c)
                                if st_c.state.is_terminal:
                                    break
                                sleep(min(cfg.poll_seconds, 1.0))
                        except Exception as cancel_err:
                            state["cleanup_cancel_error"] = _redact(
                                str(cancel_err), verified_account
                            )
                    state["phase"] = "RECOVERY_REQUIRED"
                    if stop_requested:
                        state["interrupted"] = True
                    try:
                        store.save_state(state)
                    except Exception as save_err:
                        print(
                            f"CRITICAL: 恢复状态落盘失败（{type(save_err).__name__}），"
                            f"请立即人工核验状态文件 {store.state_path.name}",
                            file=stream,
                        )
            finally:
                if prev_int is not None:
                    signal.signal(signal.SIGINT, prev_int)
                if prev_term is not None:
                    signal.signal(signal.SIGTERM, prev_term)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Phase 5 阶段 C 极小额碎股冒烟脚本（默认 --dry-run，严格只读数据库）",
        allow_abbrev=False,
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run", action="store_true", help="仅执行预检、序列化校验与券商预览（默认）"
    )
    mode_group.add_argument(
        "--execute", action="store_true", help="真正提交实盘冒烟订单（需配合二次确认与授权令牌）"
    )
    parser.add_argument(
        "--confirm-live-smoke",
        action="store_true",
        help="二次确认执行实盘极小额冒烟（与 --execute 同时传入）",
    )
    parser.add_argument("--auth-token", default="", help="一次性书面授权令牌（>=8 位）")
    parser.add_argument("--expected-account", required=True, help="授权的完整实盘账号（日志脱敏）")
    parser.add_argument("--expected-host", required=True, help="授权的生产服务器主机名")
    parser.add_argument(
        "--max-notional-usd",
        default=str(HARD_MAX_NOTIONAL_USD),
        help=f"单笔名义金额上限（只能收紧，硬上限 {HARD_MAX_NOTIONAL_USD} USD）",
    )
    parser.add_argument(
        "--quote-source",
        choices=VALID_QUOTE_SOURCES,
        default="realtime",
        help=(
            "行情源：realtime（默认，绝不静默回退）"
            "或 delay（须同时传 --manual-ref-price 与 --manual-ref-time）"
        ),
    )
    parser.add_argument(
        "--manual-ref-price",
        default=None,
        help="realtime 模式下可选交叉校验价；delay 模式下必填的当前人工核对现价（作为下单基准）",
    )
    parser.add_argument(
        "--manual-ref-time",
        default=None,
        help=(
            "delay 模式下必填的人工核价时间（ISO-8601 带时区，如 2026-12-18T15:52:00Z，有效期 60s）"
        ),
    )
    parser.add_argument(
        "--settled-cash-confirmed",
        action="store_true",
        help="确认已完成账户类型与已交收资金核查（防现金账户 GFV）",
    )
    parser.add_argument("--state-dir", default=str(DEFAULT_STATE_DIR), help="持久化状态文件目录")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    expected_account = str(args.expected_account)
    try:
        manual_ref_time: datetime | None = None
        if args.manual_ref_time is not None:
            try:
                manual_ref_time = datetime.fromisoformat(str(args.manual_ref_time))
            except ValueError as e:
                raise SmokeGuardError(f"非法 --manual-ref-time：{args.manual_ref_time!r}") from e
            if manual_ref_time.tzinfo is None:
                raise SmokeGuardError("--manual-ref-time 必须包含时区信息")

        settings = load_settings()
        cfg = SmokeConfig(
            execute=bool(args.execute),
            confirm_live_smoke=bool(args.confirm_live_smoke),
            auth_token=str(args.auth_token),
            expected_account=expected_account,
            expected_host=str(args.expected_host),
            max_notional_usd=parse_max_notional(args.max_notional_usd),
            quote_source=str(args.quote_source),
            manual_ref_price=(
                parse_positive_price(args.manual_ref_price, "manual_ref_price")
                if args.manual_ref_price is not None
                else None
            ),
            manual_ref_time=manual_ref_time,
            state_dir=Path(args.state_dir),
            settled_cash_confirmed=bool(args.settled_cash_confirmed),
        )
        if settings.database_url is None:
            raise SmokeGuardError("必须配置 QUANT_DATABASE_URL 才能执行数据库只读预检")
        engine = create_engine(settings.database_url.get_secret_value())
        try:
            res = run_fractional_smoke(settings, cfg, engine=engine)
        finally:
            engine.dispose()
    except Exception as e:
        print(_redact(f"ERROR: {type(e).__name__}: {e}", expected_account), file=sys.stderr)
        return 2
    return 0 if res.status in ("dry_run_ok", "completed", "completed_pending_fees") else 2


if __name__ == "__main__":
    raise SystemExit(main())
