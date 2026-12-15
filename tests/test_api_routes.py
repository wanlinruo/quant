"""面板接口路由。带 db 标记的测试需要 QUANT_TEST_DATABASE_URL。"""

import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, ClassVar

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from api_fixtures import needs_db, seed, valid_submit_body
from quant.api import queries
from quant.api.app import create_app
from quant.api.backtests import build_submission, param_schema
from quant.api.deps import get_engine, get_settings
from quant.api.routes import backtests as backtest_routes
from quant.api.routes import market
from quant.api.schemas import BacktestSubmit, CostsIn
from quant.broker.sim import CostModel
from quant.core.settings import ConfigError, CostSettings, Settings
from quant.db.models import (
    AccountSnapshotRow,
    BacktestRun,
    Fill,
    JobRun,
    Order,
    PositionSnapshot,
    Signal,
)
from quant.engine.runner import BacktestSpec
from quant.strategies import STRATEGIES


def _clear() -> None:
    get_settings.cache_clear()
    get_engine.cache_clear()


@pytest.fixture
def client_no_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[TestClient]:
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("QUANT_DATABASE_URL", raising=False)
    monkeypatch.delenv("TIGER_PROPS_PATH", raising=False)
    monkeypatch.setenv("TRADING_MODE", "sim")
    _clear()
    yield TestClient(create_app())
    _clear()


@pytest.fixture
def client_db(db_url: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[TestClient]:
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TRADING_MODE", "sim")
    eng = create_engine(db_url)
    seed(eng, "paper")
    eng.dispose()
    _clear()
    yield TestClient(create_app())
    _clear()


@pytest.fixture
def client_dual(
    db_url: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[TestClient]:
    """两个账户同时有数据，并故意使用相同订单号来验证完整隔离。"""
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TRADING_MODE", "paper")
    eng = create_engine(db_url)
    seed(eng, "paper")
    seed(eng, "live")
    with Session(eng) as s, s.begin():
        live_account = s.scalar(
            select(AccountSnapshotRow).where(
                AccountSnapshotRow.mode == "live",
                AccountSnapshotRow.snapshot_date == date(2026, 10, 28),
            )
        )
        assert live_account is not None
        live_account.net_liquidation = Decimal("202000")
        for position_row in s.scalars(
            select(PositionSnapshot).where(PositionSnapshot.mode == "live")
        ):
            position_row.symbol = (
                "TSLA" if position_row.symbol == "NVDA" else f"L{position_row.symbol}"
            )
        live_signal = s.scalar(select(Signal).where(Signal.mode == "live"))
        assert live_signal is not None
        live_signal.target_weights = {"TSLA": 1.0}
        for order_row in s.scalars(select(Order).where(Order.mode == "live")):
            order_row.symbol = "TSLA"
        live_fill = s.scalar(select(Fill).where(Fill.mode == "live"))
        assert live_fill is not None
        live_fill.symbol = "TSLA"
        live_job = s.scalar(
            select(JobRun).where(JobRun.mode == "live", JobRun.job_name == "daily_signal")
        )
        assert live_job is not None
        live_job.status = "success"
        live_job.error = None
    eng.dispose()
    _clear()
    yield TestClient(create_app())
    _clear()


def test_health_and_meta_without_db(client_no_db: TestClient) -> None:
    assert client_no_db.get("/api/health").json() == {"status": "ok"}
    meta = client_no_db.get("/api/meta").json()
    assert meta["database_configured"] is False
    assert meta["trading_mode"] == "sim"
    assert meta["default_account"] == "sim"
    assert [a["mode"] for a in meta["accounts"]] == ["sim", "paper", "live"]
    assert not any(a["has_data"] for a in meta["accounts"])
    assert "database_url" not in json.dumps(meta)


@needs_db
def test_child_backtest_summary_is_directly_accessible(client_db: TestClient, db_url: str) -> None:
    eng = create_engine(db_url)
    with Session(eng) as s, s.begin():
        parent = s.scalar(select(BacktestRun).where(BacktestRun.parent_id.is_(None)))
        assert parent is not None
        child = BacktestRun(
            strategy=parent.strategy,
            params={"top_n": 9, "_costs": {"slippage": "0.001"}},
            start=parent.start,
            end=parent.end,
            status="done",
            parent_id=parent.id,
            variant={"kind": "grid", "x": 0, "y": 0},
        )
        s.add(child)
        s.flush()
        child_id = child.id
    eng.dispose()

    rows = client_db.get("/api/backtests").json()
    assert child_id not in {r["id"] for r in rows}
    r = client_db.get(f"/api/backtests/{child_id}")
    assert r.status_code == 200
    assert r.json()["id"] == child_id and r.json()["params"] == {"top_n": 9}
    assert client_db.get("/api/backtests/999999").status_code == 404


@pytest.mark.parametrize(
    "path",
    [
        "/api/portfolio/paper/positions",
        "/api/portfolio/paper/curve",
        "/api/signals/latest?mode=paper",
        "/api/backtests",
        "/api/system/jobs",
        "/api/system/queue",
        "/api/system/flags",
    ],
)
def test_endpoints_without_db_return_503(client_no_db: TestClient, path: str) -> None:
    r = client_no_db.get(path)
    assert r.status_code == 503
    assert r.json()["detail"] == "未配置数据库（QUANT_DATABASE_URL）"


@pytest.mark.db
@needs_db
def test_invalid_mode_is_422(client_db: TestClient) -> None:
    assert client_db.get("/api/portfolio/foo/positions").status_code == 422


@pytest.mark.db
@needs_db
def test_equity_rejects_more_than_five(client_db: TestClient) -> None:
    r = client_db.get("/api/backtests/equity", params={"ids": [1, 2, 3, 4, 5, 6]})
    assert r.status_code == 422
    assert client_db.get("/api/backtests/equity", params={"ids": [1]}).json() == []


def test_defaults_without_db(client_no_db: TestClient) -> None:
    d = client_no_db.get("/api/backtests/defaults").json()
    assert "etf_momentum" in d["strategies"] and "combo" in d["strategies"]
    assert d["commission_per_share"] == "0.0039"
    assert d["start"] < d["end"]


def test_market_endpoints_without_data(client_no_db: TestClient) -> None:
    assert client_no_db.get("/api/market/data-status").json() == []
    assert client_no_db.get("/api/market/bars/SPY").json() == {"adjusted": True, "bars": []}


@pytest.mark.db
@needs_db
def test_portfolio_and_meta_with_data(client_db: TestClient) -> None:
    pos = client_db.get("/api/portfolio/paper/positions").json()
    assert {p["symbol"] for p in pos} == {"NVDA", "META"}
    assert client_db.get("/api/portfolio/live/positions").json() == []
    assert len(client_db.get("/api/portfolio/paper/orders", params={"limit": 1}).json()) == 1
    assert client_db.get("/api/portfolio/paper/fills").json()[0]["symbol"] == "NVDA"
    assert client_db.get("/api/signals/latest?mode=paper").json()[0]["strategy"] == "combo"
    meta = client_db.get("/api/meta").json()
    assert meta["database_configured"] is True
    assert meta["default_account"] == "paper"
    assert [a["has_data"] for a in meta["accounts"]] == [False, True, False]
    assert meta["data_as_of"] is not None


@pytest.mark.db
@needs_db
def test_dual_account_api_isolation(client_dual: TestClient) -> None:
    meta = client_dual.get("/api/meta").json()
    assert meta["default_account"] == "live"
    assert [a["has_data"] for a in meta["accounts"]] == [False, True, True]

    paper_positions = client_dual.get("/api/portfolio/paper/positions").json()
    live_positions = client_dual.get("/api/portfolio/live/positions").json()
    assert {p["symbol"] for p in paper_positions} == {"NVDA", "META"}
    assert {p["symbol"] for p in live_positions} == {"TSLA", "LMETA"}
    assert client_dual.get("/api/portfolio/paper/overview").json()["net_liquidation"] == 101000
    assert client_dual.get("/api/portfolio/live/overview").json()["net_liquidation"] == 202000

    assert client_dual.get("/api/portfolio/paper/orders").json()[0]["symbol"] == "AAPL"
    assert client_dual.get("/api/portfolio/live/orders").json()[0]["symbol"] == "TSLA"
    assert client_dual.get("/api/portfolio/paper/fills").json()[0]["symbol"] == "NVDA"
    assert client_dual.get("/api/portfolio/live/fills").json()[0]["symbol"] == "TSLA"
    assert client_dual.get("/api/signals/latest?mode=paper").json()[0]["target_weights"] == {
        "NVDA": 0.6,
        "META": 0.4,
    }
    assert client_dual.get("/api/signals/latest?mode=live").json()[0]["target_weights"] == {
        "TSLA": 1.0
    }

    paper_profile = client_dual.get("/api/stock/NVDA/profile?mode=paper").json()
    live_profile = client_dual.get("/api/stock/TSLA/profile?mode=live").json()
    assert paper_profile["relation"]["held"] is True
    assert live_profile["relation"]["held"] is True
    assert [t["symbol"] for t in paper_profile["trades"]] == ["NVDA"]
    assert [t["symbol"] for t in live_profile["trades"]] == ["TSLA"]

    paper_jobs = client_dual.get("/api/system/jobs?mode=paper").json()
    live_jobs = client_dual.get("/api/system/jobs?mode=live").json()
    assert next(j for j in paper_jobs if j["job_name"] == "daily_signal")["status"] == "failed"
    assert next(j for j in live_jobs if j["job_name"] == "daily_signal")["status"] == "success"


@pytest.mark.db
@needs_db
def test_system_endpoints_with_data(client_db: TestClient) -> None:
    assert client_db.get("/api/system/queue").json() == {
        "queued": 1,
        "running": 0,
        "done": 0,
        "failed": 1,
    }
    flags = client_db.get("/api/system/flags").json()
    assert flags["trading_enabled:paper"] == "false"
    assert flags["trading_enabled:live"] == "false"
    assert "trading_enabled" not in flags
    jobs = {j["job_name"] for j in client_db.get("/api/system/jobs").json()}
    assert jobs == {"daily_data", "daily_signal"}
    paper = client_db.get("/api/system/jobs", params={"mode": "paper"}).json()
    assert {j["job_name"] for j in paper} == {"daily_data", "daily_signal"}
    assert all(j["mode"] == "paper" for j in paper)
    assert client_db.get("/api/system/jobs", params={"mode": "live"}).json() == []
    assert len(client_db.get("/api/system/failures").json()) == 2


@pytest.mark.db
@needs_db
def test_submit_backtest_queues_run(client_db: TestClient, db_url: str) -> None:
    r = client_db.post("/api/backtests", json=valid_submit_body())
    assert r.status_code == 201
    eng = create_engine(db_url)
    with Session(eng) as s:
        run = s.get(BacktestRun, r.json()["id"])
        assert run is not None and run.status == "queued"
        assert run.params["_costs"]["commission_per_share"] == "0.005"
        assert run.params["_cash"] == "100000"
    eng.dispose()


@pytest.mark.db
@needs_db
def test_submit_invalid_does_not_insert(client_db: TestClient, db_url: str) -> None:
    body = valid_submit_body() | {
        "costs": {"commission_per_share": None, "min_commission": None, "slippage": "0.0005"}
    }
    r = client_db.post("/api/backtests", json=body)
    assert r.status_code == 422
    assert any("佣金" in e for e in r.json()["detail"])
    eng = create_engine(db_url)
    with Session(eng) as s:
        n = s.scalar(select(func.count()).select_from(BacktestRun))
        assert n == 2  # 只有 seed 写入的两条
    eng.dispose()


# ---- build_submission（无数据库）----

LAST = date(2026, 10, 28)  # 最近一个已完成交易日

FORM: dict[str, Any] = {
    "strategy": "etf_momentum",
    "universe": ["SPY", "QQQ"],
    "safe_asset": "SHY",
    "lookback": 126,
    "top_k": 1,
    "sma_window": 200,
    "start": date(2016, 1, 4),
    "end": date(2026, 10, 28),
    "cash": Decimal("100000"),
    "costs": {"commission_per_share": "0.005", "min_commission": "1", "slippage": "0.0005"},
}


def _req(**change: Any) -> BacktestSubmit:
    costs = {**FORM["costs"], **change.pop("costs", {})}
    return BacktestSubmit(**{**FORM, **change, "costs": CostsIn(**costs)})


def test_build_submission_ok() -> None:
    params, errors = build_submission(_req(), CostSettings(), LAST)
    assert errors == []
    assert params["universe"] == ["SPY", "QQQ"]
    assert params["_costs"] == {
        "commission_per_share": "0.005",
        "min_commission": "1",
        "slippage": "0.0005",
        "platform_per_share": "0",
        "platform_min": "0",
    }
    assert params["_cash"] == "100000"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"costs": {"commission_per_share": None}}, "佣金"),
        ({"costs": {"min_commission": "-1"}}, "成本参数"),
        ({"top_k": 3}, "策略参数"),
        ({"safe_asset": "SPY"}, "策略参数"),
        ({"universe": []}, "策略参数"),
        ({"start": date(2026, 10, 28)}, "开始日期"),
        ({"strategy": "nope"}, "策略"),
        ({"cash": Decimal("-5")}, "初始资金"),
        ({"cash": Decimal("0")}, "初始资金"),
        ({"cash": Decimal("10000001")}, "初始资金"),
        ({"end": date(2026, 10, 29)}, "结束日期"),
        ({"lookback": 4}, "动量回看"),
        ({"lookback": 505}, "动量回看"),
        ({"top_k": 0}, "持有数量"),
        ({"sma_window": 401}, "均线窗口"),
        ({"universe": ["../../x"]}, "标的池"),
        ({"safe_asset": ""}, "避险资产"),
    ],
)
def test_build_submission_errors(change: dict[str, Any], message: str) -> None:
    _, errors = build_submission(_req(**change), CostSettings(), LAST)
    assert any(message in e for e in errors), errors


def test_build_submission_normalizes_symbols() -> None:
    params, errors = build_submission(
        _req(universe=[" spy", "qqq "], safe_asset="shy"), CostSettings(), LAST
    )
    assert errors == []
    assert params["universe"] == ["SPY", "QQQ"] and params["safe_asset"] == "SHY"


def test_build_submission_keeps_configured_platform_fees() -> None:
    """面板只覆盖佣金、最低佣金和滑点；平台费与封顶沿用配置，和命令行回测口径一致。"""
    configured = CostSettings(
        commission_per_share=Decimal("0.0039"),
        min_commission=Decimal("0.99"),
        platform_per_share=Decimal("0.004"),
        platform_min=Decimal("1"),
        max_fee_pct=Decimal("0.005"),
    )
    params, errors = build_submission(_req(), configured, LAST)
    assert errors == []
    spec = BacktestSpec.from_stored(
        "etf_momentum",
        FORM["start"],
        FORM["end"],
        params,
        Settings(broker="sim", TRADING_MODE="sim"),
    )
    expected = configured.model_copy(
        update={"commission_per_share": Decimal("0.005"), "min_commission": Decimal("1")}
    )
    assert spec.costs == CostModel.from_settings(expected)


@pytest.mark.db
@needs_db
def test_submit_type_errors_are_chinese_with_field_names(client_db: TestClient) -> None:
    body = valid_submit_body() | {"cash": "", "lookback": "abc"}
    body["costs"] = {**body["costs"], "slippage": None}
    r = client_db.post("/api/backtests", json=body)
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert all(isinstance(d, str) for d in detail), detail
    assert any(d.startswith("初始资金：") for d in detail), detail
    assert any(d.startswith("动量回看：") for d in detail), detail
    assert any(d.startswith("滑点：") for d in detail), detail


@pytest.mark.parametrize("symbol", ["^VIX", "1ABC", "BRK-B"])
def test_bars_with_invalid_symbol_is_empty(client_no_db: TestClient, symbol: str) -> None:
    r = client_no_db.get(f"/api/market/bars/{symbol}")
    assert r.status_code == 200
    assert r.json()["bars"] == []


def test_data_status_is_cached(client_no_db: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[date] = []

    def fake(store: object, cal: object, expected: date) -> list[object]:
        calls.append(expected)
        return []

    monkeypatch.setattr(queries, "data_status", fake)
    now = [1000.0]
    monkeypatch.setattr(market, "_now", lambda: now[0])
    client_no_db.get("/api/market/data-status")
    client_no_db.get("/api/market/data-status")
    assert len(calls) == 1
    now[0] += market.DATA_STATUS_TTL + 1
    client_no_db.get("/api/market/data-status")
    assert len(calls) == 2


# ---- 服务器回测数据（#66 Task 4）----


def test_submit_combo_uses_configured_params() -> None:
    configured = {"momentum_weight": 0.4, "swing_weight": 0.6}
    costs = CostSettings(commission_per_share=Decimal("0.005"), min_commission=Decimal("1"))
    req = _req(strategy="combo", lookback=1, universe=[])
    params, errors = build_submission(req, costs, LAST, strategy_params=configured)
    assert errors == []
    assert params["momentum_weight"] == 0.4
    assert "lookback" not in params and "universe" not in params


def test_submit_end_after_data_end_is_422() -> None:
    _, errors = build_submission(_req(), CostSettings(), LAST, data_end=date(2026, 10, 1))
    assert any("回测数据截止日 2026-10-01" in e for e in errors), errors


def test_data_status_yfinance_mode(client_no_db: TestClient) -> None:
    s = client_no_db.get("/api/backtests/data-status").json()
    assert s["source"] == "yfinance" and s["data_end"] is None


@pytest.fixture
def client_tiingo(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[TestClient]:
    from quant.core.calendar import get_calendar
    from quant.core.settings import TiingoSettings
    from quant.data import backtest_data as bd
    from quant.data.quota import QuotaLedger

    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("QUANT_DATA__BACKTEST_SOURCE", "tiingo")
    monkeypatch.delenv("QUANT_DATABASE_URL", raising=False)
    monkeypatch.setenv("TRADING_MODE", "sim")
    cal = get_calendar()
    today = cal.last_completed_trading_day(datetime.now(UTC))
    state = bd.BackfillState.load(bd.state_path(tmp_path))
    ledger = QuotaLedger(bd.quota_path(tmp_path), TiingoSettings())
    for s in bd.fixed_symbols():
        state.symbols[s] = bd.SymbolState(
            "ok", today.isoformat(), today.strftime("%Y-%m"), last_date="2026-10-28"
        )
        ledger.record(s)
    state.save()
    _clear()
    yield TestClient(create_app())
    _clear()


def test_data_status_tiingo_progress(client_tiingo: TestClient) -> None:
    from quant.data.backtest_data import fixed_symbols

    s = client_tiingo.get("/api/backtests/data-status").json()
    n = len(fixed_symbols())
    assert s["source"] == "tiingo" and s["data_end"] == "2026-10-28"
    assert s["fixed"] == {"done": n, "total": n}
    assert s["quota"]["month_symbols"] == n and s["quota"]["month_limit"] == 500
    assert s["earnings"] == "none"


def test_defaults_end_clamped_to_data_end(client_tiingo: TestClient) -> None:
    d = client_tiingo.get("/api/backtests/defaults").json()
    assert d["data_end"] == "2026-10-28" and d["end"] == "2026-10-28"


def test_submit_start_before_min_is_422() -> None:
    _, errors = build_submission(
        _req(start=date(2010, 1, 4)), CostSettings(), LAST, min_start=date(2014, 7, 1)
    )
    assert any("开始日期：不能早于 2014-07-01" in e for e in errors), errors


# ---- #67 C 批：按策略生成的参数表单 ----


def test_param_schema(client_no_db: TestClient) -> None:
    d = client_no_db.get("/api/backtests/param-schema").json()
    combo = {(f["group"], f["key"]): f for f in d["combo"]}
    assert (
        combo[(None, "momentum_weight")]["default"] == 0.4
        and combo[(None, "momentum_weight")]["type"] == "float"
    )
    assert combo[("swing", "exit_ma")]["default"] == 10  # V2 默认，不是 SwingParams 的 5
    assert combo[("swing", "use_inverse")]["type"] == "bool"
    assert (
        combo[("swing", "stocks")]["type"] == "list"
        and "NVDA" in combo[("swing", "stocks")]["default"]
    )
    assert combo[("momentum", "top_n")]["default"] == 4
    swing = {f["key"]: f for f in d["swing_pullback"]}
    assert swing["exit_ma"]["default"] == 5 and all(f["group"] is None for f in d["swing_pullback"])
    assert "momentum" not in {f["key"] for f in d["combo"]}


def test_param_schema_uses_configured(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("QUANT_DATABASE_URL", raising=False)
    monkeypatch.setenv("TRADING_MODE", "sim")
    monkeypatch.setenv("QUANT_STRATEGY__NAME", "combo")
    monkeypatch.setenv(
        "QUANT_STRATEGY__PARAMS", '{"momentum_weight": 0.5, "momentum": {"top_n": 10}}'
    )
    _clear()
    d = TestClient(create_app()).get("/api/backtests/param-schema").json()
    _clear()
    combo = {(f["group"], f["key"]): f for f in d["combo"]}
    assert (
        combo[(None, "momentum_weight")]["default"] == 0.5
        and combo[("momentum", "top_n")]["default"] == 10
    )


def test_param_schema_follows_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    @dataclass(frozen=True)
    class DemoParams:
        window: int = 7

    class DemoStrategy:
        params_type = DemoParams
        param_groups: ClassVar[dict[str, type]] = {}
        param_group_defaults: ClassVar[dict[str, dict[str, Any]]] = {}

    monkeypatch.setitem(STRATEGIES, "demo", DemoStrategy)
    schema = param_schema("etf_momentum", {})
    assert [field.model_dump() for field in schema["demo"]] == [
        {"key": "window", "group": None, "type": "int", "default": 7}
    ]


def test_param_schema_distinguishes_no_params_and_invalid_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class NoParamsStrategy:
        params_type = None
        param_groups: ClassVar[dict[str, type]] = {}
        param_group_defaults: ClassVar[dict[str, dict[str, Any]]] = {}

    monkeypatch.setitem(STRATEGIES, "no_params", NoParamsStrategy)
    assert param_schema("no_params", {})["no_params"] == []
    with pytest.raises(ValueError, match="没有参数"):
        param_schema("no_params", {"unexpected": 1})
    with pytest.raises(ValueError, match="momentum 须为参数组"):
        param_schema("combo", {"momentum": 3})
    with pytest.raises(ValueError, match="top_n 须为整数"):
        param_schema("combo", {"momentum": {"top_n": "ten"}})
    with pytest.raises(ValueError, match="未注册"):
        param_schema("missing", {})


def test_param_schema_reports_config_load_failure(
    client_no_db: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken_settings() -> Settings:
        raise ConfigError("配置文件损坏")

    monkeypatch.setattr(backtest_routes, "get_settings", broken_settings)
    response = client_no_db.get("/api/backtests/param-schema")
    assert response.status_code == 500
    assert response.json()["detail"] == "配置加载失败：配置文件损坏"


def test_submit_combo_with_param_overrides() -> None:
    req = BacktestSubmit(
        **{**valid_submit_body(), "strategy": "combo", "params": {"swing": {"stop_pct": 0.05}}}
    )
    params, errors = build_submission(
        req, CostSettings(), date(2026, 10, 30), strategy_params={"momentum": {"top_n": 10}}
    )
    assert errors == []
    assert params["swing"] == {"stop_pct": 0.05} and params["momentum"] == {"top_n": 10}
    bad = BacktestSubmit(**{**valid_submit_body(), "strategy": "combo", "params": {"nope": 1}})
    _, errors = build_submission(bad, CostSettings(), date(2026, 10, 30))
    assert errors and "nope" in errors[0]
    neg = BacktestSubmit(
        **{**valid_submit_body(), "strategy": "combo", "params": {"momentum_weight": -1}}
    )
    _, errors = build_submission(neg, CostSettings(), date(2026, 10, 30))
    assert errors


@pytest.mark.parametrize(
    "params",
    [
        {"momentum": {"top_n": -1}},
        {"momentum": {"top_n": None}},
        {"momentum": {"top_n": {"x": 1}}},
        {"momentum": {"top_n": 2.5}},
        {"swing": {"stop_pct": "abc"}},
        {"swing": {"stop_pct": float("nan")}},
        {"swing": {"stocks": "AAPL"}},
        {"swing": {"stocks": ["AAPL", "bad sym"]}},
        {"swing": {"confirm": "bogus"}},
        {"swing": {"trend_ma": -500}},
        {"swing": {"use_inverse": "yes"}},
        {"swing": {"nested": {"deep": 1}}},
        {"vol_symbol": "x" * 20000},
    ],
)
def test_submit_rejects_bad_param_values(params: dict[str, object]) -> None:
    base = BacktestSubmit(**{**valid_submit_body(), "strategy": "combo"})
    req = base.model_copy(update={"params": params})  # 绕过请求模型校验，直接测提交逻辑
    _, errors = build_submission(req, CostSettings(), date(2026, 10, 30))
    assert errors, params


def test_submit_accepts_good_param_values() -> None:
    swing = {"stop_pct": 0.05, "stocks": ["aapl", "NVDA"], "confirm": "close_strength"}
    params_in = {"momentum": {"top_n": 8}, "swing": swing}
    req = BacktestSubmit(**{**valid_submit_body(), "strategy": "combo", "params": params_in})
    params, errors = build_submission(req, CostSettings(), date(2026, 10, 30))
    assert errors == [] and params["swing"]["stocks"] == ["AAPL", "NVDA"]


def test_form_strategy_rejects_params() -> None:
    req = BacktestSubmit(
        **{**valid_submit_body(), "strategy": "etf_momentum", "params": {"nope": 1}}
    )
    _, errors = build_submission(req, CostSettings(), date(2026, 10, 30))
    assert errors


# ---- 稳健性检验（#68）----


def test_submit_robustness_marks_parent() -> None:
    costs = CostSettings(commission_per_share=Decimal("0.005"), min_commission=Decimal("1"))
    params, errors = build_submission(_req(strategy="combo", robustness=True), costs, LAST)
    assert errors == [] and params["_robust"] is True
    params, _ = build_submission(_req(strategy="combo"), costs, LAST)
    assert "_robust" not in params


@pytest.mark.db
@needs_db
def test_list_hides_children_and_shows_progress(client_db: TestClient, db_url: str) -> None:
    parent = client_db.post(
        "/api/backtests", json=valid_submit_body() | {"robustness": True}
    ).json()["id"]
    eng = create_engine(db_url)
    with Session(eng) as s, s.begin():
        for st in ("done", "failed", "queued"):
            s.add(
                BacktestRun(
                    strategy="etf_momentum",
                    params={},
                    start=date(2020, 1, 2),
                    end=date(2021, 1, 4),
                    status=st,
                    parent_id=parent,
                    variant={"kind": "cost", "label": "x"},
                )
            )
    eng.dispose()
    rows = client_db.get("/api/backtests").json()
    assert all(r["id"] != parent + 1 for r in rows)
    me = next(r for r in rows if r["id"] == parent)
    assert me["robust"] == {"total": 3, "done": 1, "failed": 1, "queued": 1, "running": 0}
    assert "_robust" not in me["params"]
    other = next(r for r in rows if r["id"] != parent)
    assert other["robust"] is None
