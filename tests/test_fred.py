"""FRED 客户端（#69 第 2 批 Task 1）。不访问网络。"""

import asyncio
import http.client
import json
import logging
from collections.abc import Mapping
from datetime import UTC, date, datetime
from typing import Any

import pytest
from pydantic import SecretStr

from fakes import FakeFetch
from quant.data.providers.base import DataUnavailableError
from quant.data.providers.fred import (
    FredAuthError,
    FredClient,
    FredHttpError,
    FredParseError,
    FredUnreachable,
    Obs,
)


def client(fetch: object, key: str = "k") -> FredClient:
    return FredClient(SecretStr(key), fetch, sleep=lambda s: None)  # type: ignore[arg-type]


def test_observations_parses_and_skips_missing() -> None:
    body = {"observations": [{"date": "2026-10-28", "value": "17.1"},
                             {"date": "2026-10-29", "value": "."},
                             {"date": "2026-10-30", "value": "17.2"}]}  # fmt: skip
    fetch = FakeFetch((200, body))
    got = client(fetch).observations("VIXCLS", date(2026, 8, 1))
    assert got == [Obs(date(2026, 10, 28), 17.1), Obs(date(2026, 10, 30), 17.2)]
    assert "series_id=VIXCLS" in fetch.calls[0][0]
    assert "observation_start=2026-08-01" in fetch.calls[0][0]


def test_last_updated_parses_offset() -> None:
    body = {"seriess": [{"last_updated": "2026-10-02 08:24:33-05"}]}
    got = client(FakeFetch((200, body))).last_updated("PAYEMS")
    assert got == datetime(2026, 10, 2, 13, 24, 33, tzinfo=UTC)


def test_bad_key_is_auth_error_without_key_in_message() -> None:
    msg = "Bad Request.  The value for variable api_key is not registered."
    body = {"error_code": 400, "error_message": msg}
    with pytest.raises(FredAuthError) as e:
        client(FakeFetch((400, body)), "SECRET").observations("X", date(2026, 1, 1))
    assert "SECRET" not in str(e.value) and "api_key=" not in str(e.value)


def test_other_error_is_unavailable() -> None:
    with pytest.raises(DataUnavailableError) as e:
        client(FakeFetch((500, "oops")), "SECRET").observations("X", date(2026, 1, 1))
    assert not isinstance(e.value, FredAuthError) and "SECRET" not in str(e.value)


def test_network_error_message_has_no_url() -> None:
    def boom(url: str, headers: object) -> None:
        raise OSError(f"failed {url}")

    with pytest.raises(DataUnavailableError) as e:
        client(boom, "SECRET").observations("X", date(2026, 1, 1))
    assert "SECRET" not in str(e.value)
    assert e.value.__cause__ is None and e.value.__suppress_context__


@pytest.mark.parametrize("status", [500, 503, 429])
def test_server_errors_are_unreachable(status: int) -> None:
    with pytest.raises(FredUnreachable):
        client(FakeFetch((status, "oops")), "SECRET").observations("X", date(2026, 1, 1))


def test_client_error_is_not_unreachable() -> None:
    with pytest.raises(FredHttpError) as e:
        client(FakeFetch((404, {"error_message": "Bad series"})), "SECRET").observations(
            "X", date(2026, 1, 1)
        )
    assert not isinstance(e.value, FredUnreachable)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"observations": [{"date": "bad", "value": "1"}]},
        {"observations": [{"date": "2026-10-30", "value": "bad"}]},
    ],
)
def test_observation_parse_errors_are_distinct(body: object) -> None:
    with pytest.raises(FredParseError):
        client(FakeFetch((200, body))).observations("X", date(2026, 1, 1))


def test_non_json_success_body_is_parse_error() -> None:
    with pytest.raises(FredParseError):
        client(FakeFetch((200, "<html>"))).observations("X", date(2026, 1, 1))


def test_network_error_is_unreachable() -> None:
    def boom(url: str, headers: Mapping[str, str]) -> tuple[int, Any]:
        raise OSError("timeout")

    with pytest.raises(FredUnreachable):
        FredClient(SecretStr("K"), fetch=boom, sleep=lambda s: None).observations(
            "X", date(2026, 1, 1)
        )


def _fake_clock() -> tuple[list[float], Any, Any]:
    now = [0.0]
    sleeps: list[float] = []

    def sleep(dt: float) -> None:
        sleeps.append(dt)
        now[0] += dt

    return sleeps, sleep, lambda: now[0]


@pytest.mark.parametrize("status", [500, 502, 503])
def test_5xx_retries_with_exponential_backoff_then_succeeds(
    status: int, caplog: pytest.LogCaptureFixture
) -> None:
    ok_body = {"observations": [{"date": "2026-12-10", "value": "70.5"}]}
    fetch = FakeFetch((status, "err"), (status, "err"), (200, ok_body))
    sleeps, sleep, clock = _fake_clock()
    c = FredClient(SecretStr("TOPSECRET"), fetch, sleep=sleep, clock=clock)
    with caplog.at_level(logging.WARNING, logger="quant.data.providers.fred"):
        got = c.observations("DCOILWTICO", date(2026, 12, 1))
    assert got == [Obs(date(2026, 12, 10), 70.5)]
    assert len(fetch.calls) == 3
    assert sleeps == [1.0, 2.0]  # delay >= min_interval(0.6)，不双重 sleep
    assert len(caplog.records) == 2
    for rec in caplog.records:
        assert "TOPSECRET" not in rec.message and "api_key=" not in rec.message


@pytest.mark.parametrize(
    "exc",
    [OSError("reset by peer"), http.client.RemoteDisconnected("closed")],
)
def test_transport_error_retries_then_succeeds(
    exc: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    ok_body = {"observations": [{"date": "2026-12-10", "value": "315.2"}]}
    fetch = FakeFetch(exc, (200, ok_body))
    sleeps, sleep, clock = _fake_clock()
    c = FredClient(SecretStr("TOPSECRET"), fetch, sleep=sleep, clock=clock)
    with caplog.at_level(logging.WARNING, logger="quant.data.providers.fred"):
        got = c.observations("CPIAUCSL", date(2026, 12, 1))
    assert got == [Obs(date(2026, 12, 10), 315.2)]
    assert len(fetch.calls) == 2
    assert sleeps == [1.0]  # 退避在 finally 之外执行，不双重 sleep
    assert all("TOPSECRET" not in r.message and "api_key=" not in r.message for r in caplog.records)


def test_5xx_and_transport_exhaust_retries_with_redacted_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    fetch_502 = FakeFetch((502, "bad gateway"))
    sleeps, sleep, clock = _fake_clock()
    c = FredClient(SecretStr("TOPSECRET"), fetch_502, sleep=sleep, clock=clock)
    with (
        caplog.at_level(logging.WARNING, logger="quant.data.providers.fred"),
        pytest.raises(FredUnreachable) as e1,
    ):
        c.observations("DCOILWTICO", date(2026, 12, 1))
    assert len(fetch_502.calls) == 3
    assert sleeps == [1.0, 2.0]
    assert "TOPSECRET" not in str(e1.value) and "api_key=" not in str(e1.value)
    assert e1.value.__cause__ is None and e1.value.__context__ is None

    def boom(url: str, headers: Mapping[str, str]) -> tuple[int, Any]:
        raise OSError(f"timeout {url}")

    calls = 0

    def counting_boom(url: str, headers: Mapping[str, str]) -> tuple[int, Any]:
        nonlocal calls
        calls += 1
        return boom(url, headers)

    c2 = FredClient(SecretStr("TOPSECRET"), counting_boom, sleep=lambda _: None)
    with pytest.raises(FredUnreachable) as e2:
        c2.observations("DCOILWTICO", date(2026, 12, 1))
    assert calls == 3
    assert "TOPSECRET" not in str(e2.value) and "api_key=" not in str(e2.value)
    assert e2.value.__cause__ is None and e2.value.__suppress_context__ is True
    assert all("TOPSECRET" not in r.message and "api_key=" not in r.message for r in caplog.records)


@pytest.mark.parametrize(
    ("resp", "expected_exc"),
    [
        ((429, "rate limit"), FredUnreachable),
        ((400, {"error_message": "api_key invalid"}), FredAuthError),
        ((404, {"error_message": "not found"}), FredHttpError),
        ((403, {"error_message": "forbidden"}), FredHttpError),
        ((200, "<html>not dict</html>"), FredParseError),
    ],
)
def test_non_retryable_status_calls_once_and_redacts(
    resp: tuple[int, Any], expected_exc: type[Exception]
) -> None:
    fetch = FakeFetch(resp)
    c = FredClient(SecretStr("TOPSECRET"), fetch, sleep=lambda _: None)
    with pytest.raises(expected_exc) as e:
        c.observations("VIXCLS", date(2026, 12, 1))
    assert len(fetch.calls) == 1
    assert "TOPSECRET" not in str(e.value) and "api_key=" not in str(e.value)
    assert e.value.__cause__ is None and e.value.__context__ is None


def test_json_decode_error_is_parse_error_and_not_retried() -> None:
    calls = 0

    def bad_json(url: str, headers: Mapping[str, str]) -> tuple[int, Any]:
        nonlocal calls
        calls += 1
        raise json.JSONDecodeError(f"bad {url}", "", 0)

    c = FredClient(SecretStr("TOPSECRET"), bad_json, sleep=lambda _: None)
    with pytest.raises(FredParseError) as e:
        c.observations("VIXCLS", date(2026, 12, 1))
    assert calls == 1
    assert "TOPSECRET" not in str(e.value) and "api_key=" not in str(e.value)
    assert e.value.__cause__ is None and e.value.__suppress_context__ is True


@pytest.mark.parametrize("exc_cls", [KeyboardInterrupt, asyncio.CancelledError])
def test_base_exceptions_propagate_without_retry(exc_cls: type[BaseException]) -> None:
    calls = 0

    def interrupt(url: str, headers: Mapping[str, str]) -> tuple[int, Any]:
        nonlocal calls
        calls += 1
        raise exc_cls()

    c = FredClient(SecretStr("TOPSECRET"), interrupt, sleep=lambda _: None)
    with pytest.raises(exc_cls):
        c.observations("VIXCLS", date(2026, 12, 1))
    assert calls == 1


def test_backoff_smaller_than_min_interval_and_param_validation() -> None:
    ok_body = {"observations": [{"date": "2026-12-10", "value": "1.0"}]}
    fetch = FakeFetch((500, "err"), (200, ok_body))
    sleeps, sleep, clock = _fake_clock()
    c = FredClient(
        SecretStr("K"), fetch, sleep=sleep, clock=clock, min_interval=0.6, retry_backoff=0.2
    )
    c.observations("X", date(2026, 12, 1))
    # 先退避 0.2s，再由限流补齐 0.4s，总间隔保持 0.6s
    assert len(sleeps) == 2
    assert sleeps[0] == pytest.approx(0.2)
    assert sleeps[1] == pytest.approx(0.4)

    fetch0 = FakeFetch((500, "err"))
    c0 = FredClient(SecretStr("K"), fetch0, sleep=lambda _: None, max_retries=0)
    with pytest.raises(FredUnreachable):
        c0.observations("X", date(2026, 12, 1))
    assert len(fetch0.calls) == 1

    with pytest.raises(ValueError, match="min_interval"):
        FredClient(SecretStr("K"), min_interval=-0.1)
    with pytest.raises(ValueError, match="max_retries"):
        FredClient(SecretStr("K"), max_retries=-1)
    with pytest.raises(ValueError, match="retry_backoff"):
        FredClient(SecretStr("K"), retry_backoff=-0.5)


def test_unexpected_exception_not_retried_and_redacted() -> None:
    calls = 0

    def boom(url: str, headers: Mapping[str, str]) -> tuple[int, Any]:
        nonlocal calls
        calls += 1
        raise RuntimeError(f"boom {url}")

    c = FredClient(SecretStr("TOPSECRET"), boom, sleep=lambda _: None)
    with pytest.raises(FredUnreachable) as e:
        c.observations("VIXCLS", date(2026, 12, 1))
    assert calls == 1
    assert "TOPSECRET" not in str(e.value) and "api_key=" not in str(e.value)
    assert e.value.__cause__ is None and e.value.__suppress_context__ is True


def test_sensitive_series_input_is_redacted_in_logs_and_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    fetch = FakeFetch((502, "err"))
    c = FredClient(SecretStr("TOPSECRET"), fetch, sleep=lambda _: None)
    bad_series = "https://api.stlouisfed.org/fred?api_key=TOPSECRET"
    with (
        caplog.at_level(logging.WARNING, logger="quant.data.providers.fred"),
        pytest.raises(FredUnreachable) as e,
    ):
        c.observations(bad_series, date(2026, 12, 1))
    assert "TOPSECRET" not in str(e.value) and "https://" not in str(e.value)
    assert all("TOPSECRET" not in r.message and "https://" not in r.message for r in caplog.records)
