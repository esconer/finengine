"""
Optional Local Broker WebSocket Adapter Plugin.

Normalizes real-time market ticks from Indian broker WebSocket feeds
(Upstox, Zerodha Kite, DhanHQ) or an offline deterministic mock generator
into strict JSON-safe ``NormalizedTick`` payloads.

Selection is driven by environment variables:
- ``BROKER_WS_PROVIDER``: ``upstox`` | ``kite`` | ``dhan`` | ``mock`` (unset = no-op)
- ``BROKER_WS_TOKEN``: API access token required for live broker providers

When unconfigured, ``create_broker_adapter()`` returns ``None`` cleanly without
raising errors or opening any network sockets.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import random
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from app.utils.logger import setup_logger

logger = setup_logger(__name__)

_DISABLED_PROVIDER_VALUES = frozenset({"", "none", "off", "disabled", "false", "0"})
_LIVE_PROVIDERS = frozenset({"upstox", "kite", "dhan"})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _scrub_float(value: Any) -> float | None:
    """Return a finite float or ``None`` (scrubbing NaN, +/-Inf, and non-numeric values)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    return numeric if math.isfinite(numeric) else None


def _scrub_int(value: Any) -> int | None:
    """Return an int for finite numeric inputs, else ``None``."""
    numeric = _scrub_float(value)
    if numeric is None:
        return None
    return int(numeric)


def _normalize_timestamp(value: Any) -> str:
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        numeric = _scrub_float(value)
        if numeric is not None and numeric > 0:
            # Handle millisecond timestamps (> 1e12) as well as epoch seconds.
            seconds = numeric / 1000.0 if numeric > 1e12 else numeric
            try:
                return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat()
            except (OverflowError, OSError, ValueError):
                return _utc_now_iso()
    if isinstance(value, str) and value.strip():
        return value.strip()
    return _utc_now_iso()


def _normalize_symbol(symbol: Any) -> str:
    if not isinstance(symbol, str):
        symbol = "" if symbol is None else str(symbol)
    return symbol.strip().upper()


@dataclass(frozen=True, slots=True)
class NormalizedTick:
    """Canonical broker tick with strict NaN/Inf scrubbing."""

    symbol: str
    ltp: float | None
    volume: int | None = None
    bid: float | None = None
    ask: float | None = None
    oi: int | None = None
    ts: str = ""
    provider: str = "mock"

    def __post_init__(self) -> None:
        object.__setattr__(self, "symbol", _normalize_symbol(self.symbol))
        object.__setattr__(self, "ltp", _scrub_float(self.ltp))
        object.__setattr__(self, "volume", _scrub_int(self.volume))
        object.__setattr__(self, "bid", _scrub_float(self.bid))
        object.__setattr__(self, "ask", _scrub_float(self.ask))
        object.__setattr__(self, "oi", _scrub_int(self.oi))
        object.__setattr__(self, "ts", _normalize_timestamp(self.ts))
        provider_clean = str(self.provider or "unknown").strip().lower()
        object.__setattr__(self, "provider", provider_clean or "unknown")

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a strict JSON-safe dictionary."""
        return {
            "symbol": self.symbol,
            "ltp": self.ltp,
            "volume": self.volume,
            "bid": self.bid,
            "ask": self.ask,
            "oi": self.oi,
            "ts": self.ts,
            "provider": self.provider,
        }


class BrokerTickAdapter(ABC):
    """Base interface for optional local broker WebSocket tick adapters."""

    provider_name: str = "base"

    def __init__(self, token: str | None = None, ws_url: str | None = None) -> None:
        self.token = token.strip() if isinstance(token, str) and token.strip() else None
        self.ws_url = ws_url
        self._connected = False

    @property
    def is_connected(self) -> bool:
        return self._connected

    async def connect(self) -> None:
        self._connected = True

    async def disconnect(self) -> None:
        self._connected = False

    @abstractmethod
    def normalize_raw_tick(self, raw: Mapping[str, Any]) -> NormalizedTick | None:
        """Convert a provider-specific payload dictionary into a ``NormalizedTick``."""

    async def _stream_json_websocket(
        self,
        url: str,
        headers: dict[str, str],
        subscribe_payload: dict[str, Any],
        *,
        stop_event: asyncio.Event | None = None,
    ) -> AsyncIterator[NormalizedTick]:
        """Shared optional WebSocket JSON reader for live broker adapters."""
        try:
            import websockets  # type: ignore[import-not-found]
        except ImportError:
            logger.warning(
                "Broker WS adapter '%s' skipped: optional 'websockets' package is not installed",
                self.provider_name,
            )
            return

        await self.connect()
        try:
            async with websockets.connect(url, additional_headers=headers) as ws:
                await ws.send(json.dumps(subscribe_payload))
                while stop_event is None or not stop_event.is_set():
                    try:
                        raw_msg = await asyncio.wait_for(ws.recv(), timeout=1.0)
                    except asyncio.TimeoutError:
                        continue
                    if isinstance(raw_msg, bytes):
                        raw_msg = raw_msg.decode("utf-8", errors="ignore")
                    try:
                        parsed = json.loads(raw_msg)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(parsed, Mapping):
                        tick = self.normalize_raw_tick(parsed)
                        if tick is not None and tick.symbol:
                            yield tick
                    elif isinstance(parsed, list):
                        for item in parsed:
                            if isinstance(item, Mapping):
                                tick = self.normalize_raw_tick(item)
                                if tick is not None and tick.symbol:
                                    yield tick
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("Broker WS stream '%s' stopped: %s", self.provider_name, exc)
        finally:
            await self.disconnect()

    @abstractmethod
    def stream_ticks(
        self,
        symbols: Sequence[str],
        *,
        stop_event: asyncio.Event | None = None,
    ) -> AsyncIterator[NormalizedTick]:
        """Yield normalized ticks for ``symbols`` until cancelled or ``stop_event`` is set."""


class UpstoxTickAdapter(BrokerTickAdapter):
    """Adapter for Upstox Market Data Feed v2/v3 payloads."""

    provider_name = "upstox"
    DEFAULT_WS_URL = "wss://api.upstox.com/v2/feed/market-data-feed"

    def normalize_raw_tick(self, raw: Mapping[str, Any]) -> NormalizedTick | None:
        if not isinstance(raw, Mapping):
            return None

        # Support both single-instrument dicts and Upstox {"feeds": {symbol: {...}}} envelopes.
        payload: Mapping[str, Any] = raw
        symbol = raw.get("symbol") or raw.get("instrument_key")
        feeds = raw.get("feeds")
        if not symbol and isinstance(feeds, Mapping) and feeds:
            first_key, first_val = next(iter(feeds.items()))
            symbol = first_key
            if isinstance(first_val, Mapping):
                payload = first_val

        norm_symbol = _normalize_symbol(symbol)
        if not norm_symbol:
            return None

        ff = payload.get("ff") if isinstance(payload.get("ff"), Mapping) else payload
        market_ff = ff.get("marketFF") if isinstance(ff.get("marketFF"), Mapping) else ff
        ltpc = market_ff.get("ltpc") if isinstance(market_ff.get("ltpc"), Mapping) else {}
        market_level = (
            market_ff.get("marketLevel") if isinstance(market_ff.get("marketLevel"), Mapping) else {}
        )
        quotes = market_level.get("bidAskQuote")
        top_quote = quotes[0] if isinstance(quotes, list) and quotes and isinstance(quotes[0], Mapping) else {}

        ltp = ltpc.get("ltp", payload.get("ltp", payload.get("last_price")))
        volume = market_ff.get("vtt", payload.get("volume", payload.get("vtt")))
        bid = top_quote.get("bp", payload.get("bid"))
        ask = top_quote.get("ap", payload.get("ask"))
        oi = market_ff.get("oi", payload.get("oi"))
        ts = ltpc.get("ltt", payload.get("ts", payload.get("timestamp")))

        return NormalizedTick(
            symbol=norm_symbol,
            ltp=ltp,
            volume=volume,
            bid=bid,
            ask=ask,
            oi=oi,
            ts=ts,
            provider=self.provider_name,
        )

    async def stream_ticks(
        self,
        symbols: Sequence[str],
        *,
        stop_event: asyncio.Event | None = None,
    ) -> AsyncIterator[NormalizedTick]:
        if not self.token or not symbols:
            return
        url = self.ws_url or self.DEFAULT_WS_URL
        headers = {"Authorization": f"Bearer {self.token}"}
        subscribe_payload = {
            "guid": "finengine-local",
            "method": "sub",
            "data": {"mode": "full", "instrumentKeys": [_normalize_symbol(s) for s in symbols]},
        }
        async for tick in self._stream_json_websocket(
            url, headers, subscribe_payload, stop_event=stop_event
        ):
            yield tick


class KiteTickAdapter(BrokerTickAdapter):
    """Adapter for Zerodha Kite Connect WebSocket tick payloads."""

    provider_name = "kite"
    DEFAULT_WS_URL = "wss://ws.kite.trade"

    def normalize_raw_tick(self, raw: Mapping[str, Any]) -> NormalizedTick | None:
        if not isinstance(raw, Mapping):
            return None

        symbol = raw.get("tradingsymbol") or raw.get("symbol") or raw.get("instrument_token")
        norm_symbol = _normalize_symbol(symbol)
        if not norm_symbol:
            return None

        depth = raw.get("depth") if isinstance(raw.get("depth"), Mapping) else {}
        buys = depth.get("buy") if isinstance(depth.get("buy"), list) else []
        sells = depth.get("sell") if isinstance(depth.get("sell"), list) else []
        top_bid = buys[0].get("price") if buys and isinstance(buys[0], Mapping) else raw.get("bid")
        top_ask = sells[0].get("price") if sells and isinstance(sells[0], Mapping) else raw.get("ask")

        return NormalizedTick(
            symbol=norm_symbol,
            ltp=raw.get("last_price", raw.get("ltp")),
            volume=raw.get("volume_traded", raw.get("volume")),
            bid=top_bid,
            ask=top_ask,
            oi=raw.get("oi"),
            ts=raw.get("exchange_timestamp", raw.get("timestamp", raw.get("ts"))),
            provider=self.provider_name,
        )

    async def stream_ticks(
        self,
        symbols: Sequence[str],
        *,
        stop_event: asyncio.Event | None = None,
    ) -> AsyncIterator[NormalizedTick]:
        if not self.token or not symbols:
            return
        base_url = self.ws_url or self.DEFAULT_WS_URL
        url = f"{base_url}?access_token={self.token}" if "access_token=" not in base_url else base_url
        subscribe_payload = {
            "a": "subscribe",
            "v": [_normalize_symbol(s) for s in symbols],
        }
        async for tick in self._stream_json_websocket(
            url, {}, subscribe_payload, stop_event=stop_event
        ):
            yield tick


class DhanTickAdapter(BrokerTickAdapter):
    """Adapter for DhanHQ live market feed payloads."""

    provider_name = "dhan"
    DEFAULT_WS_URL = "wss://api-feed.dhan.co"

    def normalize_raw_tick(self, raw: Mapping[str, Any]) -> NormalizedTick | None:
        if not isinstance(raw, Mapping):
            return None

        symbol = raw.get("symbol") or raw.get("security_id") or raw.get("SecurityId")
        norm_symbol = _normalize_symbol(symbol)
        if not norm_symbol:
            return None

        return NormalizedTick(
            symbol=norm_symbol,
            ltp=raw.get("LTP", raw.get("ltp", raw.get("last_price"))),
            volume=raw.get("volume", raw.get("LTQ", raw.get("total_traded_quantity"))),
            bid=raw.get("best_bid_price", raw.get("bid")),
            ask=raw.get("best_ask_price", raw.get("ask")),
            oi=raw.get("open_interest", raw.get("oi")),
            ts=raw.get("LTT", raw.get("ts", raw.get("timestamp"))),
            provider=self.provider_name,
        )

    async def stream_ticks(
        self,
        symbols: Sequence[str],
        *,
        stop_event: asyncio.Event | None = None,
    ) -> AsyncIterator[NormalizedTick]:
        if not self.token or not symbols:
            return
        url = self.ws_url or self.DEFAULT_WS_URL
        headers = {"access-token": self.token}
        subscribe_payload = {
            "RequestCode": 15,
            "InstrumentCount": len(symbols),
            "InstrumentList": [{"SecurityId": _normalize_symbol(s)} for s in symbols],
        }
        async for tick in self._stream_json_websocket(
            url, headers, subscribe_payload, stop_event=stop_event
        ):
            yield tick


class MockTickAdapter(BrokerTickAdapter):
    """Offline deterministic tick generator for local testing and development."""

    provider_name = "mock"

    def __init__(
        self,
        token: str | None = None,
        *,
        seed: int = 42,
        interval_seconds: float = 0.05,
        max_ticks: int | None = None,
        base_prices: Mapping[str, float] | None = None,
    ) -> None:
        super().__init__(token=token)
        self.seed = int(seed)
        self.interval_seconds = max(0.0, float(interval_seconds))
        self.max_ticks = max_ticks
        self.base_prices = {
            _normalize_symbol(k): float(v)
            for k, v in (base_prices or {}).items()
            if _scrub_float(v) is not None
        }

    def normalize_raw_tick(self, raw: Mapping[str, Any]) -> NormalizedTick | None:
        if not isinstance(raw, Mapping):
            return None
        norm_symbol = _normalize_symbol(raw.get("symbol"))
        if not norm_symbol:
            return None
        return NormalizedTick(
            symbol=norm_symbol,
            ltp=raw.get("ltp"),
            volume=raw.get("volume"),
            bid=raw.get("bid"),
            ask=raw.get("ask"),
            oi=raw.get("oi"),
            ts=raw.get("ts", _utc_now_iso()),
            provider=self.provider_name,
        )

    async def stream_ticks(
        self,
        symbols: Sequence[str],
        *,
        stop_event: asyncio.Event | None = None,
    ) -> AsyncIterator[NormalizedTick]:
        clean_symbols = [_normalize_symbol(s) for s in symbols if _normalize_symbol(s)]
        if not clean_symbols:
            return

        rng = random.Random(self.seed)
        prices: dict[str, float] = {}
        volumes: dict[str, int] = {}
        for idx, sym in enumerate(clean_symbols):
            prices[sym] = self.base_prices.get(sym, round(1000.0 + idx * 250.0, 2))
            volumes[sym] = 10_000 + idx * 1_000

        await self.connect()
        emitted = 0
        try:
            while stop_event is None or not stop_event.is_set():
                for sym in clean_symbols:
                    if stop_event is not None and stop_event.is_set():
                        return
                    if self.max_ticks is not None and emitted >= self.max_ticks:
                        return
                    drift = rng.uniform(-0.004, 0.004)
                    next_price = max(1.0, round(prices[sym] * (1.0 + drift), 2))
                    prices[sym] = next_price
                    volumes[sym] += rng.randint(50, 500)
                    spread = max(0.05, round(next_price * 0.0005, 2))
                    tick = NormalizedTick(
                        symbol=sym,
                        ltp=next_price,
                        volume=volumes[sym],
                        bid=round(next_price - spread, 2),
                        ask=round(next_price + spread, 2),
                        oi=rng.randint(50_000, 150_000),
                        ts=_utc_now_iso(),
                        provider=self.provider_name,
                    )
                    emitted += 1
                    yield tick
                if self.max_ticks is not None and emitted >= self.max_ticks:
                    return
                if self.interval_seconds > 0:
                    await asyncio.sleep(self.interval_seconds)
                else:
                    await asyncio.sleep(0)
        finally:
            await self.disconnect()


_ADAPTER_REGISTRY: dict[str, type[BrokerTickAdapter]] = {
    "upstox": UpstoxTickAdapter,
    "kite": KiteTickAdapter,
    "dhan": DhanTickAdapter,
    "mock": MockTickAdapter,
}


def create_broker_adapter(
    provider: str | None = None,
    token: str | None = None,
    **kwargs: Any,
) -> BrokerTickAdapter | None:
    """Instantiate the configured broker tick adapter, or return ``None`` when unconfigured.

    Reads ``BROKER_WS_PROVIDER`` and ``BROKER_WS_TOKEN`` from the environment when
    explicit arguments are omitted. Live providers (``upstox``, ``kite``, ``dhan``)
    return ``None`` cleanly if no token is configured.
    """
    resolved_provider = (
        provider if provider is not None else os.environ.get("BROKER_WS_PROVIDER", "")
    )
    normalized = str(resolved_provider or "").strip().lower()
    if normalized in _DISABLED_PROVIDER_VALUES:
        return None

    adapter_cls = _ADAPTER_REGISTRY.get(normalized)
    if adapter_cls is None:
        raise ValueError(
            f"Unsupported BROKER_WS_PROVIDER '{resolved_provider}'. "
            f"Supported providers: {', '.join(sorted(_ADAPTER_REGISTRY))}"
        )

    resolved_token = token if token is not None else os.environ.get("BROKER_WS_TOKEN", "")
    clean_token = str(resolved_token or "").strip() or None
    if normalized in _LIVE_PROVIDERS and not clean_token:
        logger.warning(
            "BROKER_WS_PROVIDER='%s' configured without BROKER_WS_TOKEN; broker WS disabled",
            normalized,
        )
        return None

    return adapter_cls(token=clean_token, **kwargs)
