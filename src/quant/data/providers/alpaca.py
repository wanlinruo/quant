"""Alpaca Market Data 免费档（#93）：盘前/盘后（delayed_sip）与夜盘（overnight）批量快照。

- 只供面板扩展时段只读查看，不触碰交易链路与券商凭证。
- 凭证只通过请求头 APCA-API-KEY-ID / APCA-API-SECRET-KEY 发送，绝不写入日志或异常信息。
- 成交价严格取 latestTrade.p（不使用买卖价差极宽的 latestQuote）。
- 免费 Basic 档每分钟 200 次，单次批量最多 200 只，全市场约 3 次请求。
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime
from typing import Any, Literal
from urllib.parse import urlencode

from pydantic import SecretStr

from quant.data.providers.base import DataUnavailableError
from quant.data.providers.finnhub import Quote
from quant.data.providers.http import Fetch, http_fetch
from quant.market.session import ET

BASE_URL = "https://data.alpaca.markets/v2"
MAX_BATCH = 200
Feed = Literal["delayed_sip", "overnight"]


class AlpacaAuthError(DataUnavailableError):
    """401/403：Alpaca API 凭证无效或无权限。"""


def _pos_float(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) and f > 0 else None


def _parse_iso(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _bar_close_for_date(item: dict[str, Any], expected_date: date | None) -> float | None:
    """从 dailyBar / prevDailyBar 中精确匹配 expected_date 对应的常规收盘价。"""
    if expected_date is None:
        return None
    for key in ("dailyBar", "prevDailyBar"):
        bar = item.get(key)
        if not isinstance(bar, dict):
            continue
        ts = _parse_iso(bar.get("t"))
        close = _pos_float(bar.get("c"))
        if ts is not None and close is not None and ts.astimezone(ET).date() == expected_date:
            return close
    return None


class AlpacaClient:
    def __init__(
        self,
        api_key: SecretStr,
        api_secret: SecretStr,
        fetch: Fetch = http_fetch,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        min_interval: float = 0.35,
        batch_size: int = MAX_BATCH,
        stop: Callable[[], bool] = lambda: False,
    ) -> None:
        self._key = api_key
        self._secret = api_secret
        self._fetch = fetch
        self._sleep = sleep
        self._clock = clock
        self._min = min_interval
        self._batch_size = max(1, min(batch_size, MAX_BATCH))
        self._stop = stop
        self._last: float | None = None
        self.request_count = 0
        self.rate_limit_count = 0

    def _get(self, path: str, what: str, **params: str) -> Any:
        if self._stop():
            raise DataUnavailableError("Alpaca 采集已停止")
        if self._last is not None:
            wait = self._min - (self._clock() - self._last)
            if wait > 0:
                self._sleep(wait)
        headers = {
            "APCA-API-KEY-ID": self._key.get_secret_value(),
            "APCA-API-SECRET-KEY": self._secret.get_secret_value(),
        }
        try:
            self.request_count += 1
            status, body = self._fetch(f"{BASE_URL}{path}?{urlencode(params, safe='.,')}", headers)
        except Exception as e:
            raise DataUnavailableError(f"Alpaca {what} 请求失败（{type(e).__name__}）") from None
        finally:
            self._last = self._clock()
        if status in (401, 403):
            raise AlpacaAuthError(
                f"Alpaca 拒绝访问（{status}），请检查 ALPACA_API_KEY / ALPACA_SECRET_KEY 与套餐权限"
            )
        if status == 429:
            self.rate_limit_count += 1
        if status != 200:
            raise DataUnavailableError(f"Alpaca {what} 返回 {status}")
        return body

    def reference_closes(self, symbols: Sequence[str], expected_date: date) -> dict[str, float]:
        """用 delayed_sip 批量获取 expected_date 的常规合并收盘价（夜盘参考基准用）。"""
        closes: dict[str, float] = {}
        unique = list(dict.fromkeys(s.strip().upper() for s in symbols if s.strip()))
        for i in range(0, len(unique), self._batch_size):
            if self._stop():
                break
            chunk = unique[i : i + self._batch_size]
            body = self._get(
                "/stocks/snapshots",
                "参考收盘价",
                symbols=",".join(chunk),
                feed="delayed_sip",
            )
            if not isinstance(body, dict):
                continue
            for sym, item in body.items():
                if not isinstance(item, dict):
                    continue
                c = _bar_close_for_date(item, expected_date)
                if c is not None:
                    closes[str(sym)] = c
        return closes

    def snapshots(
        self,
        symbols: Sequence[str],
        *,
        feed: Feed,
        ref_close_date: date | None = None,
        ref_closes: dict[str, float] | None = None,
    ) -> dict[str, Quote]:
        """批量拉取扩展时段快照，返回 `{symbol: Quote}`。"""
        out: dict[str, Quote] = {}
        unique = list(dict.fromkeys(s.strip().upper() for s in symbols if s.strip()))
        for i in range(0, len(unique), self._batch_size):
            if self._stop():
                break
            chunk = unique[i : i + self._batch_size]
            try:
                body = self._get(
                    "/stocks/snapshots",
                    f"{feed} 快照",
                    symbols=",".join(chunk),
                    feed=feed,
                )
            except AlpacaAuthError:
                raise
            except DataUnavailableError:
                if not out:
                    raise
                break
            if not isinstance(body, dict):
                continue
            for sym, item in body.items():
                if not isinstance(item, dict):
                    continue
                trade = item.get("latestTrade")
                if not isinstance(trade, dict):
                    continue
                price = _pos_float(trade.get("p"))
                ts = _parse_iso(trade.get("t"))
                if price is None or ts is None:
                    continue
                if ref_closes is not None:
                    prev_close = _pos_float(ref_closes.get(str(sym)))
                elif feed == "delayed_sip":
                    prev_close = _bar_close_for_date(item, ref_close_date)
                else:
                    # overnight 的 dailyBar 不是常规合并收盘价，未提供 ref_closes 时不猜基准价
                    prev_close = None
                change_pct = (price - prev_close) / prev_close if prev_close is not None else None
                out[str(sym)] = Quote(
                    price=price,
                    prev_close=prev_close,
                    change_pct=change_pct,
                    time=ts,
                )
        return out
