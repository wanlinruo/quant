"""配置加载：configs/base.yaml + 按交易模式叠加的 YAML + 环境变量覆盖。

优先级从低到高：base.yaml → {dev,paper,live}.yaml → 环境变量。
- 交易模式只从环境变量 TRADING_MODE 读取（sim / paper / live，默认 paper），配置文件中不得出现。
- 其他字段可用 QUANT_ 前缀的环境变量覆盖，嵌套用 __，如 QUANT_EXECUTOR__CASH_BUFFER=0.03。
- 密钥只来自环境变量（SecretStr，repr 与日志中显示为 **********）或权限 600 的文件。
"""

from __future__ import annotations

import os
import stat
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, get_args

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

TradingMode = Literal["sim", "paper", "live"]
TRADING_MODES: tuple[str, ...] = get_args(TradingMode)
DEFAULT_TRADING_MODE: TradingMode = "paper"

# 交易模式 → 叠加的配置文件
MODE_CONFIG_FILES: dict[str, str] = {"sim": "dev.yaml", "paper": "paper.yaml", "live": "live.yaml"}
TIGER_PROPS_FILENAME = "tiger_openapi_config.properties"

# src/quant/core/settings.py → 仓库根目录/configs
DEFAULT_CONFIG_DIR = Path(__file__).resolve().parents[3] / "configs"


class ConfigError(RuntimeError):
    """配置非法，程序应拒绝启动。"""


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class MarketSettings(_Section):
    timezone: str = "America/New_York"
    calendar: str = "XNYS"


class ScheduleSettings(_Section):
    """各任务的美东时间，HH:MM，以及双 scheduler 角色拆分（#142）。"""

    daily_data: str = "16:30"
    daily_signal: str = "17:00"
    daily_execute: str = "09:50"
    market_data: str = "00:10"  # 目标交易日的次一自然日；Basic 当日 REST 数据需美东跨日
    market_extras: str = "21:00"  # 当晚首页宏观、新闻、财经日历
    stock_data: str = "21:15"  # 个股页新闻与财务指标（#70 第 3 批），约 12 分钟
    # full：运行共享数据采集 + 本账户交易链；account_only：仅运行本账户交易链（如 scheduler-live）
    role: Literal["full", "account_only"] = "full"
    # account_only 时共享 daily_data 的归属模式（未指定时默认 paper）
    data_owner_mode: TradingMode | None = None

    @field_validator(
        "daily_data", "daily_signal", "daily_execute", "market_data", "market_extras", "stock_data"
    )
    @classmethod
    def _hhmm(cls, v: str) -> str:
        hh, sep, mm = v.partition(":")
        if not (sep and hh.isdigit() and mm.isdigit() and int(hh) < 24 and int(mm) < 60):
            raise ValueError(f"时间格式应为 HH:MM：{v!r}")
        return f"{int(hh):02d}:{int(mm):02d}"

    def effective_data_owner(self, mode: TradingMode) -> TradingMode:
        """返回本节点 daily_signal 应校验的 daily_data 归属模式。"""
        if self.data_owner_mode is not None:
            return self.data_owner_mode
        return "paper" if self.role == "account_only" else mode


class ExecutorSettings(_Section):
    cash_buffer: float = Field(0.02, ge=0, lt=1)
    limit_offset: float = Field(0.002, ge=0, lt=0.1)
    min_trade_usd: float = Field(100, ge=0)
    min_weight_diff: float = Field(0.02, ge=0, le=1)
    # 限价单超时未成交则撤单、按最新报价重挂；最多重试 max_retries 次（#30 确认：5 分钟、3 次）
    order_timeout_minutes: float = Field(5, gt=0, le=60)
    max_retries: int = Field(3, ge=0, le=10)
    poll_seconds: float = Field(10, gt=0, le=300)
    # 收盘前多少分钟仍未完成则撤单并告警（PROJECT_PLAN 第 8 章）
    stop_before_close_minutes: int = Field(30, ge=0, le=120)
    # 碎股下单开关（#134）：默认关闭（整股）；paper 模式禁止开启
    allow_fractional: bool = False
    fractional_scale: int = Field(4, ge=1, le=5)


class RiskSettings(_Section):
    symbol_whitelist: tuple[str, ...] = ()
    max_symbol_weight: float = Field(1.0, gt=0, le=1)
    max_total_weight: float = Field(1.0, gt=0, le=1)
    # 单笔订单金额上限（美元）；paper/live 必须配置，未配置时拒绝执行（#30）
    max_order_usd: Decimal | None = Field(None, gt=0)
    # 单日换手上限：当日成交额 / 净值（#30 确认：2.2）
    max_daily_turnover: float = Field(2.2, gt=0, le=10)
    # sp500：白名单另加近 62 天内的标普 500 成分股（组合策略的动量仓，#47）
    universe_whitelist: Literal["none", "sp500"] = "none"


class DataSettings(_Section):
    """每日任务的数据源（#41）：primary 提供含分红复权价，secondary 抽样比对收盘价。

    服务器 IP 被 Yahoo 限流，paper/live 用 tiger（老虎日线 + 老虎分红记录计算复权价）+ sina。
    """

    primary: Literal["yfinance", "tiger"] = "yfinance"
    secondary: Literal["none", "tiger", "sina"] = "none"
    # 候选池（组合策略的动量仓，约 500 只）：sina 不占老虎额度，拆股记录来自老虎（#47）
    universe: Literal["none", "sina", "yfinance"] = "none"
    # 回测日线：Mac 用 yfinance（自动拉取）；服务器 Yahoo 被限流，用 tiingo（由 worker 按额度补齐，
    # 回测只读本地数据，#66）
    backtest_source: Literal["yfinance", "tiingo"] = "yfinance"

    @model_validator(mode="after")
    def _universe_needs_tiger(self) -> DataSettings:
        if self.universe == "sina" and self.primary != "tiger":
            raise ValueError("data.universe=sina 需要 data.primary=tiger（拆股记录来自老虎）")
        return self


class TiingoSettings(_Section):
    """Tiingo 免费档额度（https://www.tiingo.com/about/pricing，2026-11-01 核对）。"""

    hourly: int = Field(50, ge=1)
    daily: int = Field(1000, ge=1)
    monthly_symbols: int = Field(500, ge=1)


class BoardSettings(_Section):
    """首页市场看板的数据任务（#69）：Massive 免费档每分钟 5 次，每次任务的请求数有上限。"""

    history_days: int = Field(260, ge=2)  # 保留的交易日数（52 周、200 日线、YTD）
    history_per_run: int = Field(60, ge=0)  # 每次任务最多补几天历史
    caps_per_run: int = Field(60, ge=0)  # 每次任务最多刷新几只市值
    caps_max_age_days: int = Field(7, ge=1)


class StrategySettings(_Section):
    """每日任务运行的策略（模拟盘 / 实盘）；参数为空时用策略默认值。"""

    name: str = "etf_momentum"
    params: dict[str, Any] = Field(default_factory=dict)


class QuotesSettings(_Section):
    """面板盘中行情（#93，只供查看）：除指数与持仓外另看的代码。"""

    watchlist: tuple[str, ...] = ()


class CostSettings(_Section):
    """回测成本模型（PROJECT_PLAN 第 9 章）。

    老虎美股“固定式套餐”（#5，用户 2026-10-29 提供 App 截图）每笔订单收两项：
    - 佣金：commission_per_share × 股数，不低于 min_commission
    - 平台费：platform_per_share × 股数，不低于 platform_min
    两项各自不超过成交额 × max_fee_pct。commission_per_share / min_commission 未配置时
    SimBroker 拒绝构造。交收费、SEC / FINRA 规费未计入（截图未列出，待确认）。
    """

    commission_per_share: Decimal | None = Field(None, ge=0)
    min_commission: Decimal | None = Field(None, ge=0)
    platform_per_share: Decimal = Field(Decimal(0), ge=0)
    platform_min: Decimal = Field(Decimal(0), ge=0)
    max_fee_pct: Decimal | None = Field(None, gt=0, lt=1)
    slippage: Decimal = Field(Decimal("0.0005"), ge=0, lt=Decimal("0.1"))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="QUANT_",
        env_nested_delimiter="__",
        extra="forbid",
        frozen=True,
    )

    trading_mode: TradingMode = Field(DEFAULT_TRADING_MODE, validation_alias="TRADING_MODE")
    broker: Literal["sim", "tiger"]
    tiger_props_path: Path | None = Field(None, validation_alias="TIGER_PROPS_PATH")
    database_url: SecretStr | None = None
    # Parquet 行情数据根目录（PROJECT_PLAN 7.2）；容器内为 /data/parquet
    data_dir: Path = Path("data/parquet")
    notify_webhook_url: SecretStr | None = None
    tiingo_api_key: SecretStr | None = None
    massive_api_key: SecretStr | None = None  # 首页市场看板（#69），scheduler 使用
    fred_api_key: SecretStr | None = None  # 首页宏观项与经济数据实际值（#69 第 2 批）
    finnhub_api_key: SecretStr | None = None  # 首页新闻与财报日历（#69 第 2 批）
    alpaca_api_key: SecretStr | None = None  # 扩展时段只读行情（#93，仅 quotes 容器使用）
    alpaca_secret_key: SecretStr | None = None
    # SEC 要求请求声明联系方式（名称与邮箱）；只发给 SEC，不写日志
    edgar_user_agent: SecretStr | None = None

    market: MarketSettings = MarketSettings()
    schedule: ScheduleSettings = ScheduleSettings()
    executor: ExecutorSettings = ExecutorSettings()
    risk: RiskSettings = RiskSettings()
    costs: CostSettings = CostSettings()
    strategy: StrategySettings = StrategySettings()
    data: DataSettings = DataSettings()
    tiingo: TiingoSettings = TiingoSettings()
    board: BoardSettings = BoardSettings()
    quotes: QuotesSettings = QuotesSettings()

    @field_validator("tiger_props_path")
    @classmethod
    def _expand(cls, v: Path | None) -> Path | None:
        return v.expanduser() if v is not None else None

    @model_validator(mode="after")
    def _check_fractional_mode(self) -> Settings:
        if self.trading_mode == "paper" and self.executor.allow_fractional:
            raise ConfigError(
                "TRADING_MODE=paper 模拟账户不支持碎股，禁止开启 executor.allow_fractional"
            )
        if (
            self.schedule.role == "account_only"
            and self.schedule.effective_data_owner(self.trading_mode) == self.trading_mode
        ):
            raise ConfigError(
                "schedule.role=account_only 不运行 daily_data，"
                "data_owner_mode 不能等于当前 trading_mode"
            )
        return self

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # 环境变量优先于 YAML（YAML 以 init 参数传入）；.env 由 uv/docker 注入，这里不读
        return env_settings, init_settings

    def tiger_props_file(self) -> Path:
        """老虎配置文件路径；不存在或权限不是仅属主可读写时报错。"""
        if self.tiger_props_path is None:
            raise ConfigError("未设置 TIGER_PROPS_PATH")
        path = self.tiger_props_path
        if path.is_dir():
            path = path / TIGER_PROPS_FILENAME
        if not path.is_file():
            raise ConfigError(f"找不到老虎配置文件：{path}")
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o077:
            raise ConfigError(f"老虎配置文件权限为 {oct(mode)}，必须为 600：chmod 600 {path}")
        return path


def read_trading_mode(environ: dict[str, str] | None = None) -> TradingMode:
    """从环境变量读取交易模式；未设置取默认 paper，非法值报错。"""
    env = os.environ if environ is None else environ
    raw = env.get("TRADING_MODE", "").strip()
    if not raw:
        return DEFAULT_TRADING_MODE
    if raw not in TRADING_MODES:
        raise ConfigError(f"TRADING_MODE={raw!r} 非法，只能是 {' / '.join(TRADING_MODES)}")
    mode: TradingMode = raw  # type: ignore[assignment]
    return mode


def is_dev_machine() -> bool:
    """Mac 只做开发，不允许 live。"""
    return sys.platform == "darwin"


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ConfigError(f"找不到配置文件：{path}")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ConfigError(f"配置文件顶层必须是映射：{path}")
    if {"trading_mode", "TRADING_MODE"} & data.keys():
        raise ConfigError(f"交易模式只能通过环境变量 TRADING_MODE 设置，不能写在 {path.name}")
    return data


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_settings(config_dir: Path | None = None) -> Settings:
    mode = read_trading_mode()
    if mode == "live" and is_dev_machine():
        raise ConfigError("Mac 只用于开发，禁止 TRADING_MODE=live")
    if config_dir is None:
        config_dir = Path(os.environ.get("QUANT_CONFIG_DIR", DEFAULT_CONFIG_DIR))
    data = _deep_merge(
        _load_yaml(config_dir / "base.yaml"), _load_yaml(config_dir / MODE_CONFIG_FILES[mode])
    )
    settings = Settings(**data)
    if settings.trading_mode != mode:  # 防御：两处读取结果必须一致
        raise ConfigError("交易模式读取不一致")
    if mode == "sim" and settings.broker != "sim":
        raise ConfigError("TRADING_MODE=sim 时 broker 必须为 sim")
    if mode in ("paper", "live") and settings.broker != "tiger":
        raise ConfigError(f"TRADING_MODE={mode} 时 broker 必须为 tiger")
    return settings
