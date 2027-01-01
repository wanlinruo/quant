"""Alpaca Market Data 免费扩展时段提供者测试（#93）。"""

from collections.abc import Mapping
from datetime import UTC, date, datetime
from typing import Any

import pytest
from pydantic import SecretStr

from quant.data.providers.alpaca import AlpacaAuthError, AlpacaClient
from quant.data.providers.base import DataUnavailableError


def _snap(
    trade_p: float,
    trade_t: str,
    *,
    daily_c: float | None = None,
    daily_t: str | None = None,
    prev_c: float | None = None,
    prev_t: str | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "latestTrade": {"p": trade_p, "t": trade_t},
        "latestQuote": {"bp": 1.0, "ap": 9999.0, "t": trade_t},  # 极宽盘口，绝不能使用
    }
    if daily_c is not None and daily_t is not None:
        item["dailyBar"] = {"c": daily_c, "t": daily_t}
    if prev_c is not None and prev_t is not None:
        item["prevDailyBar"] = {"c": prev_c, "t": prev_t}
    return item


def test_delayed_sip_matches_exact_ref_close_date_and_chunks() -> None:
    calls: list[tuple[str, Mapping[str, str]]] = []

    def fetch(url: str, headers: Mapping[str, str]) -> tuple[int, Any]:
        calls.append((url, headers))
        if "SPY" in url:
            return 200, {
                "SPY": _snap(
                    505.0,
                    "2026-11-02T22:10:00Z",
                    daily_c=502.0,
                    daily_t="2026-11-02T05:00:00Z",
                    prev_c=500.0,
                    prev_t="2026-10-30T05:00:00Z",
                ),
                "QQQ": _snap(
                    400.0,
                    "2026-11-02T22:10:00Z",
                    # 两个 bar 日期都不是 2026-10-30：不猜测旧基准价
                    daily_c=395.0,
                    daily_t="2026-10-20T05:00:00Z",
                    prev_c=390.0,
                    prev_t="2026-10-19T05:00:00Z",
                ),
            }
        return 200, {
            "NVDA": _snap(
                135.0,
                "2026-11-02T22:15:00Z",
                daily_c=130.0,
                daily_t="2026-10-30T05:00:00Z",
            )
        }

    client = AlpacaClient(
        SecretStr("pk_secret_key"),
        SecretStr("sk_secret_val"),
        fetch=fetch,
        sleep=lambda _: None,
        batch_size=2,
    )
    out = client.snapshots(
        ["SPY", "QQQ", "NVDA"],
        feed="delayed_sip",
        ref_close_date=date(2026, 10, 30),
    )
    assert len(calls) == 2
    assert calls[0][1]["APCA-API-KEY-ID"] == "pk_secret_key"
    assert out["SPY"].price == 505.0
    assert out["SPY"].prev_close == 500.0
    assert out["SPY"].change_pct == pytest.approx(0.01)
    assert out["SPY"].time == datetime(2026, 11, 2, 22, 10, tzinfo=UTC)
    assert out["QQQ"].price == 400.0
    assert out["QQQ"].prev_close is None and out["QQQ"].change_pct is None
    assert out["NVDA"].prev_close == 130.0


def test_overnight_uses_verified_ref_closes_not_overnight_daily_bar() -> None:
    def fetch(url: str, headers: Mapping[str, str]) -> tuple[int, Any]:
        if "feed=delayed_sip" in url:
            return 200, {
                "SPY": _snap(
                    502.0,
                    "2026-11-03T00:59:00Z",
                    daily_c=500.0,
                    daily_t="2026-11-02T05:00:00Z",
                )
            }
        return 200, {
            "SPY": _snap(
                505.0,
                "2026-11-03T02:30:00Z",
                # overnight 的 dailyBar 不是常规收盘价，不能使用
                daily_c=999.0,
                daily_t="2026-11-02T05:00:00Z",
            )
        }

    client = AlpacaClient(SecretStr("k"), SecretStr("s"), fetch=fetch, sleep=lambda _: None)
    refs = client.reference_closes(["SPY"], date(2026, 11, 2))
    assert refs == {"SPY": 500.0}
    out = client.snapshots(["SPY"], feed="overnight", ref_closes=refs)
    assert out["SPY"].prev_close == 500.0
    assert out["SPY"].change_pct == pytest.approx(0.01)
    # 未传 ref_closes 时夜盘不猜基准价
    out_no_ref = client.snapshots(["SPY"], feed="overnight")
    assert out_no_ref["SPY"].prev_close is None and out_no_ref["SPY"].change_pct is None


def test_auth_error_redacts_secrets_and_partial_batch_preserves_first() -> None:
    def auth_fail(url: str, headers: Mapping[str, str]) -> tuple[int, Any]:
        return 401, {"message": "forbidden"}

    client = AlpacaClient(
        SecretStr("MY_KEY_123"), SecretStr("MY_SECRET_456"), fetch=auth_fail, sleep=lambda _: None
    )
    with pytest.raises(AlpacaAuthError) as exc:
        client.snapshots(["SPY"], feed="delayed_sip")
    assert "MY_KEY_123" not in str(exc.value) and "MY_SECRET_456" not in str(exc.value)

    step = 0

    def partial_fail(url: str, headers: Mapping[str, str]) -> tuple[int, Any]:
        nonlocal step
        step += 1
        if step == 1:
            return 200, {"SPY": _snap(500.0, "2026-11-02T22:00:00Z")}
        return 429, {"message": "rate limit"}

    c2 = AlpacaClient(
        SecretStr("k"), SecretStr("s"), fetch=partial_fail, sleep=lambda _: None, batch_size=1
    )
    out = c2.snapshots(["SPY", "QQQ"], feed="delayed_sip")
    assert list(out) == ["SPY"] and c2.rate_limit_count == 1

    # 首批即失败时抛出 DataUnavailableError
    c3 = AlpacaClient(
        SecretStr("k"),
        SecretStr("s"),
        fetch=lambda u, h: (500, {}),
        sleep=lambda _: None,
    )
    with pytest.raises(DataUnavailableError):
        c3.snapshots(["SPY"], feed="delayed_sip")
