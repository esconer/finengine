"""
Optional Local Broker WebSocket Adapter Plugin.

Normalizes real-time market ticks from Indian broker WebSocket feeds
(Upstox, Zerodha Kite, DhanHQ) or an offline deterministic mock generator
into strict JSON-safe ``NormalizedTick`` payloads.

Includes zero-dependency binary/wire decoders:
- ``decode_kite_binary_packet`` for Zerodha Kite Connect big-endian packets
  (8-byte LTP, 44-byte quote, 184-byte full with OI and top-of-book depth)
- ``decode_upstox_protobuf_frame`` for Upstox V3 ``FeedResponse`` protobuf
  frames with safe UTF-8 JSON fallback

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
import struct
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from app.utils.logger import redact_secrets, setup_logger

logger = setup_logger(__name__)

_WS_MAX_MESSAGE_BYTES = 2 * 1024 * 1024  # 2 MiB
_WS_PING_INTERVAL_SECONDS = 20.0
_WS_PING_TIMEOUT_SECONDS = 20.0
_DISABLED_PROVIDER_VALUES = frozenset({"", "none", "off", "disabled", "false", "0"})
_LIVE_PROVIDERS = frozenset({"upstox", "kite", "dhan"})
_KITE_EQUITY_DIVISOR = 100.0
_SUPPORTED_MODES: dict[str, list[str]] = {
    "kite": ["ltp", "quote", "full", "json"],
    "upstox": ["ltpc", "full", "protobuf_v3", "json"],
    "dhan": ["json"],
    "mock": ["deterministic"],
}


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


# ---------------------------------------------------------------------------
# Zerodha Kite Binary Packet Decoder (Big-Endian)
# ---------------------------------------------------------------------------


def decode_kite_binary_packet(
    payload: bytes,
    token_map: Mapping[int, str] | None = None,
    *,
    divisor: float = _KITE_EQUITY_DIVISOR,
) -> list[NormalizedTick]:
    """Decode Zerodha Kite Connect big-endian binary WebSocket frames.

    Frame layout:
    - Bytes 0..2: unsigned short ``packet_count`` (``>H``)
    - Repeated ``packet_count`` times:
      - 2-byte unsigned short ``packet_len`` (``>H``)
      - ``packet_len`` payload bytes:
        - 8 bytes (LTP mode): ``[token:I, ltp_paise:I]``
        - 28/32 bytes (Index mode): ``[token:I, ltp_paise:I, ...]`` (+ optional ts at 28..32)
        - 44 bytes (Quote mode): 11x ``>I`` (token, ltp, ltq, atp, volume, buy_q, sell_q, ohlc)
        - 184 bytes (Full mode): 44-byte quote + ltt(4) + oi(4) + oi_high(4) + oi_low(4)
          + exchange_ts(4) + 5 buy depth entries (60B) + 5 sell depth entries (60B)

    Truncated or heartbeat frames (e.g. 1-byte ping) are skipped safely without raising.
    """
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        return []
    data = bytes(payload)
    total_len = len(data)
    if total_len < 2:
        return []

    safe_divisor = _scrub_float(divisor)
    if safe_divisor is None or safe_divisor <= 0:
        safe_divisor = _KITE_EQUITY_DIVISOR

    lookup = token_map or {}
    packet_count = struct.unpack_from(">H", data, 0)[0]
    offset = 2
    ticks: list[NormalizedTick] = []

    for _ in range(packet_count):
        if offset + 2 > total_len:
            break
        packet_len = struct.unpack_from(">H", data, offset)[0]
        offset += 2
        if packet_len == 0 or offset + packet_len > total_len:
            break

        pkt = data[offset : offset + packet_len]
        offset += packet_len

        if packet_len < 8:
            continue

        token, ltp_raw = struct.unpack_from(">II", pkt, 0)
        symbol = _normalize_symbol(lookup.get(token, str(token)))
        if not symbol:
            continue

        ltp = ltp_raw / safe_divisor
        volume: int | None = None
        bid: float | None = None
        ask: float | None = None
        oi: int | None = None
        ts: Any = ""

        if packet_len == 8:
            pass
        elif packet_len in (28, 32):
            if packet_len == 32:
                exch_ts = struct.unpack_from(">I", pkt, 28)[0]
                if exch_ts > 0:
                    ts = exch_ts
        elif packet_len == 44:
            # Fields: token(0), ltp(4), ltq(8), atp(12), volume(16)
            volume = struct.unpack_from(">I", pkt, 16)[0]
        elif packet_len >= 184:
            volume = struct.unpack_from(">I", pkt, 16)[0]
            ltt, oi_val, _oi_high, _oi_low, exch_ts = struct.unpack_from(">IIIII", pkt, 44)
            oi = oi_val
            if exch_ts > 0:
                ts = exch_ts
            elif ltt > 0:
                ts = ltt
            # Top-of-book depth: 5 buy entries @ 64..124 (12B each), 5 sell entries @ 124..184
            _buy_qty, buy_price_raw, _buy_orders = struct.unpack_from(">IIH", pkt, 64)
            _sell_qty, sell_price_raw, _sell_orders = struct.unpack_from(">IIH", pkt, 124)
            if buy_price_raw > 0:
                bid = buy_price_raw / safe_divisor
            if sell_price_raw > 0:
                ask = sell_price_raw / safe_divisor
        else:
            # Unknown packet length; ignore safely rather than misinterpreting offsets.
            continue

        ticks.append(
            NormalizedTick(
                symbol=symbol,
                ltp=ltp,
                volume=volume,
                bid=bid,
                ask=ask,
                oi=oi,
                ts=ts,
                provider="kite",
            )
        )

    return ticks


# ---------------------------------------------------------------------------
# Zero-Dependency Upstox V3 Protobuf Wire-Type Parser + JSON Fallback
# ---------------------------------------------------------------------------


def _pb_read_varint(buf: bytes, offset: int) -> tuple[int, int] | None:
    """Read an unsigned LEB128 varint; return ``(value, next_offset)`` or ``None`` if malformed."""
    result = 0
    shift = 0
    end = len(buf)
    pos = offset
    while pos < end and shift < 70:
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return result, pos
        shift += 7
    return None


def _pb_parse_fields(buf: bytes) -> list[tuple[int, int, Any]]:
    """Parse protobuf wire fields into ``(field_number, wire_type, value)`` tuples.

    Supports wire types:
    - 0: varint (``int``)
    - 1: 64-bit fixed (8-byte ``bytes``)
    - 2: length-delimited (``bytes``)
    - 5: 32-bit fixed (4-byte ``bytes``)

    Stops cleanly on truncated or invalid wire data without raising.
    """
    fields: list[tuple[int, int, Any]] = []
    pos = 0
    end = len(buf)
    while pos < end:
        tag_res = _pb_read_varint(buf, pos)
        if tag_res is None:
            break
        tag, pos = tag_res
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num == 0:
            break

        if wire_type == 0:
            val_res = _pb_read_varint(buf, pos)
            if val_res is None:
                break
            val, pos = val_res
            fields.append((field_num, wire_type, val))
        elif wire_type == 1:
            if pos + 8 > end:
                break
            fields.append((field_num, wire_type, buf[pos : pos + 8]))
            pos += 8
        elif wire_type == 2:
            len_res = _pb_read_varint(buf, pos)
            if len_res is None:
                break
            length, pos = len_res
            if length < 0 or pos + length > end:
                break
            fields.append((field_num, wire_type, buf[pos : pos + length]))
            pos += length
        elif wire_type == 5:
            if pos + 4 > end:
                break
            fields.append((field_num, wire_type, buf[pos : pos + 4]))
            pos += 4
        else:
            break
    return fields


def _pb_double(raw: bytes) -> float | None:
    if len(raw) != 8:
        return None
    return _scrub_float(struct.unpack("<d", raw)[0])


def _pb_parse_ltpc(buf: bytes) -> tuple[float | None, int | None]:
    ltp: float | None = None
    ltt: int | None = None
    for fnum, wtype, val in _pb_parse_fields(buf):
        if fnum == 1 and wtype == 1:
            ltp = _pb_double(val)
        elif fnum == 2 and wtype == 0:
            ltt = int(val)
    return ltp, ltt


def _pb_parse_quote(buf: bytes) -> tuple[float | None, float | None]:
    bid: float | None = None
    ask: float | None = None
    for fnum, wtype, val in _pb_parse_fields(buf):
        if fnum == 2 and wtype == 1:
            bid = _pb_double(val)
        elif fnum == 4 and wtype == 1:
            ask = _pb_double(val)
    return bid, ask


def _pb_parse_market_level(buf: bytes) -> tuple[float | None, float | None]:
    for fnum, wtype, val in _pb_parse_fields(buf):
        if fnum == 1 and wtype == 2:
            bid, ask = _pb_parse_quote(val)
            if bid is not None or ask is not None:
                return bid, ask
    return None, None


def _pb_parse_market_ff(buf: bytes) -> dict[str, Any]:
    out: dict[str, Any] = {"ltp": None, "ltt": None, "volume": None, "bid": None, "ask": None, "oi": None}
    for fnum, wtype, val in _pb_parse_fields(buf):
        if fnum == 1 and wtype == 2:
            out["ltp"], out["ltt"] = _pb_parse_ltpc(val)
        elif fnum == 2 and wtype == 2:
            out["bid"], out["ask"] = _pb_parse_market_level(val)
        elif fnum == 6 and wtype == 0:
            out["volume"] = int(val)
        elif fnum == 7:
            if wtype == 1:
                out["oi"] = _pb_double(val)
            elif wtype == 0:
                out["oi"] = int(val)
    return out


def _pb_parse_first_level_with_greeks(buf: bytes) -> dict[str, Any]:
    out: dict[str, Any] = {"ltp": None, "ltt": None, "volume": None, "bid": None, "ask": None, "oi": None}
    for fnum, wtype, val in _pb_parse_fields(buf):
        if fnum == 1 and wtype == 2:
            out["ltp"], out["ltt"] = _pb_parse_ltpc(val)
        elif fnum == 2 and wtype == 2:
            out["bid"], out["ask"] = _pb_parse_quote(val)
        elif fnum == 4 and wtype == 0:
            out["volume"] = int(val)
        elif fnum == 5:
            if wtype == 1:
                out["oi"] = _pb_double(val)
            elif wtype == 0:
                out["oi"] = int(val)
    return out


def _pb_parse_feed(buf: bytes) -> dict[str, Any]:
    out: dict[str, Any] = {"ltp": None, "ltt": None, "volume": None, "bid": None, "ask": None, "oi": None}
    for fnum, wtype, val in _pb_parse_fields(buf):
        if fnum == 1 and wtype == 2:
            out["ltp"], out["ltt"] = _pb_parse_ltpc(val)
        elif fnum == 2 and wtype == 2:
            # FullFeed: field 1 = marketFF, field 2 = indexFF
            for ff_num, ff_wtype, ff_val in _pb_parse_fields(val):
                if ff_num == 1 and ff_wtype == 2:
                    parsed = _pb_parse_market_ff(ff_val)
                    out.update({k: v for k, v in parsed.items() if v is not None})
                elif ff_num == 2 and ff_wtype == 2:
                    # IndexFullFeed: field 1 = ltpc
                    for idx_num, idx_wtype, idx_val in _pb_parse_fields(ff_val):
                        if idx_num == 1 and idx_wtype == 2:
                            ltp, ltt = _pb_parse_ltpc(idx_val)
                            if ltp is not None:
                                out["ltp"] = ltp
                            if ltt is not None:
                                out["ltt"] = ltt
        elif fnum == 3 and wtype == 2:
            parsed = _pb_parse_first_level_with_greeks(val)
            out.update({k: v for k, v in parsed.items() if v is not None})
    return out


def _decode_upstox_json_payload(
    parsed: Any,
    symbol_hint: str | None = None,
) -> list[NormalizedTick]:
    adapter = UpstoxTickAdapter()
    ticks: list[NormalizedTick] = []

    if isinstance(parsed, Mapping):
        feeds = parsed.get("feeds")
        if isinstance(feeds, Mapping) and feeds:
            for feed_key, feed_val in feeds.items():
                if isinstance(feed_val, Mapping):
                    envelope = {"symbol": feed_key, **feed_val}
                    tick = adapter.normalize_raw_tick(envelope)
                    if tick is not None and tick.symbol:
                        ticks.append(tick)
            return ticks

        raw_dict = dict(parsed)
        if symbol_hint and not (raw_dict.get("symbol") or raw_dict.get("instrument_key")):
            raw_dict["symbol"] = symbol_hint
        tick = adapter.normalize_raw_tick(raw_dict)
        if tick is not None and tick.symbol:
            ticks.append(tick)
        return ticks

    if isinstance(parsed, list):
        for item in parsed:
            if isinstance(item, Mapping):
                raw_dict = dict(item)
                if symbol_hint and not (raw_dict.get("symbol") or raw_dict.get("instrument_key")):
                    raw_dict["symbol"] = symbol_hint
                tick = adapter.normalize_raw_tick(raw_dict)
                if tick is not None and tick.symbol:
                    ticks.append(tick)
    return ticks


def decode_upstox_protobuf_frame(
    payload: bytes,
    symbol_hint: str | None = None,
) -> list[NormalizedTick]:
    """Decode an Upstox V3 ``FeedResponse`` protobuf binary frame into ``NormalizedTick`` items.

    Falls back safely to UTF-8 JSON parsing when ``payload`` is JSON text.
    Never raises on truncated, corrupt, or non-finite binary payloads.
    """
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        return []
    data = bytes(payload)
    if not data:
        return []

    # Fast-path UTF-8 JSON fallback for text/JSON payloads
    stripped = data.lstrip()
    if stripped.startswith((b"{", b"[")):
        try:
            text = data.decode("utf-8")
            parsed_json = json.loads(text)
            return _decode_upstox_json_payload(parsed_json, symbol_hint=symbol_hint)
        except (UnicodeDecodeError, json.JSONDecodeError):
            pass

    top_fields = _pb_parse_fields(data)
    if not top_fields:
        return []

    current_ts: int | None = None
    map_entries: list[bytes] = []
    for fnum, wtype, val in top_fields:
        if fnum == 2 and wtype == 2:
            map_entries.append(val)
        elif fnum == 3 and wtype == 0:
            current_ts = int(val)

    ticks: list[NormalizedTick] = []
    for entry_bytes in map_entries:
        entry_key = ""
        feed_bytes = b""
        for fnum, wtype, val in _pb_parse_fields(entry_bytes):
            if fnum == 1 and wtype == 2:
                entry_key = val.decode("utf-8", errors="ignore")
            elif fnum == 2 and wtype == 2:
                feed_bytes = val

        sym = _normalize_symbol(entry_key or symbol_hint or "")
        if not sym or not feed_bytes:
            continue

        parsed_feed = _pb_parse_feed(feed_bytes)
        if (
            parsed_feed["ltp"] is None
            and parsed_feed["volume"] is None
            and parsed_feed["bid"] is None
            and parsed_feed["ask"] is None
            and parsed_feed["oi"] is None
        ):
            continue

        ts_val: Any = parsed_feed["ltt"] if parsed_feed["ltt"] else (current_ts or "")
        ticks.append(
            NormalizedTick(
                symbol=sym,
                ltp=parsed_feed["ltp"],
                volume=parsed_feed["volume"],
                bid=parsed_feed["bid"],
                ask=parsed_feed["ask"],
                oi=parsed_feed["oi"],
                ts=ts_val,
                provider="upstox",
            )
        )

    # Direct standalone LTPC submessage fallback when symbol_hint is explicitly supplied
    if not ticks and symbol_hint:
        ltp, ltt = _pb_parse_ltpc(data)
        if ltp is not None:
            ticks.append(
                NormalizedTick(
                    symbol=symbol_hint,
                    ltp=ltp,
                    ts=ltt if ltt else (current_ts or ""),
                    provider="upstox",
                )
            )

    return ticks


# ---------------------------------------------------------------------------
# Broker Adapter Base & Concrete Implementations
# ---------------------------------------------------------------------------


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

    def decode_frame(self, raw_msg: bytes | str) -> list[NormalizedTick]:
        """Decode a single raw WebSocket message (JSON text or UTF-8 bytes) into ticks."""
        text = raw_msg.decode("utf-8", errors="ignore") if isinstance(raw_msg, (bytes, bytearray, memoryview)) else raw_msg
        if not isinstance(text, str) or not text.strip():
            return []
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return []

        ticks: list[NormalizedTick] = []
        if isinstance(parsed, Mapping):
            tick = self.normalize_raw_tick(parsed)
            if tick is not None and tick.symbol:
                ticks.append(tick)
        elif isinstance(parsed, list):
            for item in parsed:
                if isinstance(item, Mapping):
                    tick = self.normalize_raw_tick(item)
                    if tick is not None and tick.symbol:
                        ticks.append(tick)
        return ticks

    async def _stream_json_websocket(
        self,
        url: str,
        headers: dict[str, str],
        subscribe_payload: dict[str, Any],
        *,
        stop_event: asyncio.Event | None = None,
    ) -> AsyncIterator[NormalizedTick]:
        """Shared optional WebSocket reader (JSON + provider binary frames) for live adapters."""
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
            async with websockets.connect(
                url,
                additional_headers=headers,
                max_size=_WS_MAX_MESSAGE_BYTES,
                ping_interval=_WS_PING_INTERVAL_SECONDS,
                ping_timeout=_WS_PING_TIMEOUT_SECONDS,
            ) as ws:
                await ws.send(json.dumps(subscribe_payload))
                while stop_event is None or not stop_event.is_set():
                    try:
                        raw_msg = await asyncio.wait_for(ws.recv(), timeout=1.0)
                    except asyncio.TimeoutError:
                        continue
                    for tick in self.decode_frame(raw_msg):
                        if tick.symbol:
                            yield tick
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Broker WS stream '%s' stopped: %s",
                self.provider_name,
                redact_secrets(str(exc)),
            )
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
    """Adapter for Upstox Market Data Feed v2/v3 payloads (protobuf binary + JSON)."""

    provider_name = "upstox"
    DEFAULT_WS_URL = "wss://api.upstox.com/v2/feed/market-data-feed"

    def decode_frame(self, raw_msg: bytes | str) -> list[NormalizedTick]:
        if isinstance(raw_msg, (bytes, bytearray, memoryview)):
            return decode_upstox_protobuf_frame(bytes(raw_msg))
        if isinstance(raw_msg, str) and raw_msg.strip():
            try:
                parsed = json.loads(raw_msg)
            except json.JSONDecodeError:
                return []
            return _decode_upstox_json_payload(parsed)
        return []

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
    """Adapter for Zerodha Kite Connect WebSocket tick payloads (binary + JSON)."""

    provider_name = "kite"
    DEFAULT_WS_URL = "wss://ws.kite.trade"

    def __init__(
        self,
        token: str | None = None,
        ws_url: str | None = None,
        token_map: Mapping[int, str] | None = None,
    ) -> None:
        super().__init__(token=token, ws_url=ws_url)
        self.token_map: dict[int, str] = {
            int(k): _normalize_symbol(v)
            for k, v in (token_map or {}).items()
            if _normalize_symbol(v)
        }

    def decode_frame(self, raw_msg: bytes | str) -> list[NormalizedTick]:
        if isinstance(raw_msg, (bytes, bytearray, memoryview)):
            raw_bytes = bytes(raw_msg)
            if raw_bytes.lstrip().startswith((b"{", b"[")):
                json_ticks = super().decode_frame(raw_bytes)
                if json_ticks:
                    return json_ticks
            return decode_kite_binary_packet(raw_bytes, self.token_map)
        return super().decode_frame(raw_msg)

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
        reverse_tokens = {sym: token for token, sym in self.token_map.items()}
        instrument_tokens: list[int] = []
        for s in symbols:
            norm = _normalize_symbol(s)
            if not norm:
                continue
            token = reverse_tokens.get(norm)
            if token is not None:
                instrument_tokens.append(token)
            elif norm.isdigit():
                instrument_tokens.append(int(norm))
        if not instrument_tokens:
            logger.warning(
                "KiteTickAdapter has no mapped integer instrument tokens for %s",
                list(symbols),
            )
            return
        subscribe_payload = {
            "a": "subscribe",
            "v": instrument_tokens,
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
        scrubbed_interval = _scrub_float(interval_seconds)
        self.interval_seconds = (
            max(0.0, scrubbed_interval) if scrubbed_interval is not None else 0.05
        )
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


def get_broker_ws_status() -> dict[str, Any]:
    """Return safe, non-secret status of the local broker WebSocket configuration."""
    raw_provider = os.environ.get("BROKER_WS_PROVIDER", "")
    normalized = str(raw_provider or "").strip().lower()
    clean_token = str(os.environ.get("BROKER_WS_TOKEN", "") or "").strip()
    token_configured = bool(clean_token)

    if normalized in _DISABLED_PROVIDER_VALUES:
        configured_provider: str | None = None
        enabled = False
        error: str | None = None
    elif normalized == "mock":
        configured_provider = "mock"
        enabled = True
        error = None
    elif normalized in _LIVE_PROVIDERS:
        configured_provider = normalized
        enabled = token_configured
        error = None if token_configured else "BROKER_WS_TOKEN is required for live broker providers"
    else:
        configured_provider = normalized
        enabled = False
        error = (
            f"Unsupported BROKER_WS_PROVIDER '{raw_provider}'. "
            f"Supported providers: {', '.join(sorted(_ADAPTER_REGISTRY))}"
        )

    return {
        "provider": configured_provider,
        "enabled": enabled,
        "token_configured": token_configured,
        "supported_providers": sorted(_ADAPTER_REGISTRY.keys()),
        "supported_modes": {k: list(v) for k, v in _SUPPORTED_MODES.items()},
        "binary_decoders": {
            "kite": "big_endian_binary",
            "upstox": "protobuf_v3_wire",
        },
        "error": error,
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
