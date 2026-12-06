"""
Currency conversion service for portfolio management.

The service supports the currencies it can actually quote: INR and USD (plus
their inverse).  A hard-coded emergency rate is never represented as a live
quote: it is returned as a float-compatible ``FXRate`` carrying explicit
provenance and age, and it is not written to the live-rate cache.
"""

import asyncio
import math
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Optional, Union

from app.services.cache_service import (
    CacheService,
    ProviderUnavailableError,
    cache_generation_is_current,
    get_cache_generation,
    get_runtime_cache_snapshot,
)
from app.utils.logger import setup_logger

logger = setup_logger(__name__)

# Served (never cached as live) when the live FX vendor is unreachable.
FALLBACK_USD_INR = 83.0
FALLBACK_RATES_TO_INR: Dict[str, float] = {
    "USD": FALLBACK_USD_INR,
    "EUR": 90.0,
    "GBP": 105.0,
    "JPY": 0.55,
}
SUPPORTED_CURRENCIES = ("INR", "USD", "EUR", "GBP", "JPY")

_BF_FX_COLUMN_MAP: Dict[str, str] = {
    "USD": "USDINR",
    "EUR": "EURINR",
    "GBP": "GBPINR",
    "JPY": "JPYINR",
}
_YF_FX_TICKER_MAP: Dict[str, str] = {
    "USD": "USDINR=X",
    "EUR": "EURINR=X",
    "GBP": "GBPINR=X",
    "JPY": "JPYINR=X",
}
_CURRENCY_SYMBOLS: Dict[str, str] = {
    "INR": "₹",
    "USD": "$",
    "EUR": "€",
    "GBP": "£",
    "JPY": "¥",
}

#: Whether a DATED rate can be resolved for an arbitrary historical date.
#: It cannot, and the reason is structural rather than a missing feed: this
#: service caches exactly ONE spot rate per pair under a 30-minute TTL
#: (`_cache_duration`, `get_exchange_rate`). There is no dated series table and
#: no producer of one, so "the rate on 2024-03-01" is not a lookup this service
#: can answer - it can only answer "the rate most recently observed", which is a
#: PRESENT-DAY fact.
#:
#: Published as a flag so a caller asking about a historical window has to
#: handle the answer rather than fall through to the snapshot rate and publish
#: today's number as if it had been observed then.
HISTORICAL_FX_AVAILABLE = False

HISTORICAL_FX_UNAVAILABLE_REASON = (
    "This service resolves one spot rate per pair under a 30-minute cache. It "
    "stores no dated FX series, so it cannot return the rate observed on a "
    "past date. The cached rate is valid for the present moment only and must "
    "not be used to value a historical window."
)


class CurrencyUnavailableError(ProviderUnavailableError):
    """A portfolio FX conversion could not be completed from a live quote."""

    def __init__(self, message: str = "Live FX unavailable") -> None:
        super().__init__(message, provider="currency")


class FXRate(float):
    """Float-compatible rate with honest provenance metadata.

    Existing numeric callers remain source-compatible, while new callers can
    inspect ``provenance``/``fetched_at`` instead of treating 83.0 as live.
    """

    def __new__(
        cls,
        value: float,
        *,
        provenance: str = "live",
        source: str = "yfinance",
        fetched_at: Optional[datetime] = None,
    ) -> "FXRate":
        obj = float.__new__(cls, value)
        obj.provenance = provenance
        obj.source = source
        obj.fetched_at = fetched_at or datetime.now(timezone.utc)
        obj.is_fallback = provenance == "fallback"
        return obj

    @property
    def age_seconds(self) -> float:
        age = datetime.now(timezone.utc) - self.fetched_at
        return max(0.0, age.total_seconds())

    def as_dict(self) -> Dict[str, Any]:
        return {
            "rate": float(self),
            "provenance": self.provenance,
            "source": self.source,
            "is_fallback": self.is_fallback,
            "fetched_at": self.fetched_at.isoformat(),
            "age_seconds": round(self.age_seconds, 3),
        }


def coerce_live_fx_rate(candidate: Any) -> tuple[float, Dict[str, Any]]:
    """Validate an FX quote as live, returning its rate and safe metadata.

    API conversion seams must not infer that an unlabelled number is live.  The
    only accepted non-identity quote therefore carries ``provenance="live"``;
    emergency constants and metadata-free adapters fail closed as a typed FX
    outage instead of entering portfolio arithmetic.
    """
    if isinstance(candidate, dict):
        rate_value = candidate.get("rate")
        metadata = {
            key: candidate.get(key)
            for key in ("provenance", "source", "is_fallback", "fetched_at", "age_seconds")
            if key in candidate
        }
    else:
        rate_value = candidate
        metadata = {
            key: getattr(candidate, key)
            for key in ("provenance", "source", "is_fallback", "fetched_at", "age_seconds")
            if hasattr(candidate, key)
        }

    fallback_flag = metadata.get("is_fallback")
    is_fallback = (
        fallback_flag is True
        or str(fallback_flag).strip().lower() in {"1", "true", "yes"}
        or str(metadata.get("provenance", "")).strip().lower() == "fallback"
        or str(metadata.get("source", "")).strip().lower() == "fallback_constant"
    )
    provenance = str(metadata.get("provenance", "")).strip().lower()
    if is_fallback or provenance != "live":
        raise CurrencyUnavailableError()

    try:
        numeric_rate = float(rate_value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise CurrencyUnavailableError() from exc
    if not math.isfinite(numeric_rate) or numeric_rate <= 0:
        raise CurrencyUnavailableError()

    if isinstance(metadata.get("fetched_at"), datetime):
        metadata["fetched_at"] = metadata["fetched_at"].isoformat()
    if "age_seconds" in metadata:
        try:
            metadata["age_seconds"] = round(float(metadata["age_seconds"]), 3)
        except (TypeError, ValueError, OverflowError):
            metadata.pop("age_seconds", None)
    return numeric_rate, metadata


class CurrencyConversionService:
    """USD/INR conversion with explicit live-versus-fallback provenance."""

    def __init__(self, db_session=None):
        self._exchange_rates: Dict[str, float] = {}
        self._rate_metadata: Dict[str, Dict[str, Any]] = {}
        self._last_rate_metadata: Optional[Dict[str, Any]] = None
        self._last_rate_value: Optional[float] = None
        self._last_fetch_source: Optional[str] = None
        self._last_updated: Optional[datetime] = None
        self._pair_updated: Dict[str, float] = {}
        self._cache_duration = timedelta(minutes=30)
        self._refresh_lock = asyncio.Lock()
        self.cache_service = CacheService(db_session) if db_session is not None else None

    @staticmethod
    def _currency(value: str) -> str:
        code = str(value or "").strip().upper()
        if code not in SUPPORTED_CURRENCIES:
            raise ValueError(
                f"No exchange rate configured for {value!r}; supported currencies: {', '.join(SUPPORTED_CURRENCIES)}"
            )
        return code

    async def _cache_enabled(self) -> bool:
        if self.cache_service is not None:
            return (await self.cache_service.get_runtime_config()).enabled
        snapshot = get_runtime_cache_snapshot()
        return snapshot.enabled if snapshot is not None else True

    async def get_exchange_rate(self, from_currency: str, to_currency: str) -> FXRate:
        """Return a float-compatible rate with provenance metadata.

        ``FXRate`` behaves exactly like a float for existing arithmetic callers.
        Consumers that need to distinguish a fallback should inspect
        ``is_fallback``/``provenance`` or use ``get_exchange_rate_info``.
        """
        source = self._currency(from_currency)
        target = self._currency(to_currency)
        if source == target:
            return FXRate(1.0, provenance="identity", source="identity")

        if "INR" not in {source, target}:
            source_to_inr = await self.get_exchange_rate(source, "INR")
            target_to_inr = await self.get_exchange_rate(target, "INR")
            cross_val = float(source_to_inr) / float(target_to_inr)
            is_fb = bool(
                getattr(source_to_inr, "is_fallback", False)
                or getattr(target_to_inr, "is_fallback", False)
            )
            provenance = "fallback" if is_fb else "live"
            if is_fb:
                resolved_source = "fallback_constant"
            elif source_to_inr.source == target_to_inr.source:
                resolved_source = source_to_inr.source
            else:
                resolved_source = f"{source_to_inr.source}+{target_to_inr.source}"
            fetched_at = min(source_to_inr.fetched_at, target_to_inr.fetched_at)
            cross_rate = FXRate(
                cross_val,
                provenance=provenance,
                source=resolved_source,
                fetched_at=fetched_at,
            )
            self._last_rate_value = float(cross_rate)
            return cross_rate

        cache_key = f"{source}_{target}"
        use_cache = await self._cache_enabled()

        if use_cache and self._is_cache_valid(cache_key) and cache_key in self._exchange_rates:
            metadata = self._rate_metadata.get(cache_key, {})
            cached_rate = FXRate(
                self._exchange_rates[cache_key],
                provenance=metadata.get("provenance", "live"),
                source=metadata.get("source", "yfinance"),
                fetched_at=metadata.get("fetched_at"),
            )
            self._last_rate_value = float(cached_rate)
            return cached_rate

        async with self._refresh_lock:
            if use_cache and self._is_cache_valid(cache_key) and cache_key in self._exchange_rates:
                metadata = self._rate_metadata.get(cache_key, {})
                return FXRate(
                    self._exchange_rates[cache_key],
                    provenance=metadata.get("provenance", "live"),
                    source=metadata.get("source", "yfinance"),
                    fetched_at=metadata.get("fetched_at"),
                )

            generation = get_cache_generation()
            self._last_fetch_source = None
            rate_value, is_fallback = await self._fetch_exchange_rate(source, target)
            resolved_source = (
                "fallback_constant"
                if is_fallback
                else (self._last_fetch_source or "yfinance")
            )
            rate = FXRate(
                float(rate_value),
                provenance="fallback" if is_fallback else "live",
                source=resolved_source,
            )
            self._last_rate_value = float(rate)
            if not cache_generation_is_current(generation):
                raise CurrencyUnavailableError("FX result superseded by cache purge")
            if not is_fallback:
                now_ts = time.time()
                self._exchange_rates[cache_key] = float(rate)
                self._pair_updated[cache_key] = now_ts
                inverse = 1.0 / float(rate) if float(rate) > 0 else None
                if inverse is not None:
                    inverse_key = f"{target}_{source}"
                    self._exchange_rates[inverse_key] = inverse
                    self._pair_updated[inverse_key] = now_ts
                    self._rate_metadata[inverse_key] = {
                        "provenance": "live",
                        "source": resolved_source,
                        "fetched_at": rate.fetched_at,
                    }
                self._rate_metadata[cache_key] = {
                    "provenance": "live",
                    "source": resolved_source,
                    "fetched_at": rate.fetched_at,
                }
                self._last_rate_metadata = self._rate_metadata[cache_key]
                self._last_updated = rate.fetched_at
            else:
                self._last_rate_metadata = {
                    "provenance": "fallback",
                    "source": "fallback_constant",
                    "fetched_at": rate.fetched_at,
                }
                logger.warning(
                    "FX fallback served for %s (not cached): live vendor unavailable", cache_key
                )
            return rate

    async def convert_amount(
        self,
        amount: float,
        from_currency: str,
        to_currency: str,
        *,
        allow_fallback: bool = False,
    ) -> float:
        """Convert an amount; live FX is required unless fallback is explicit."""
        self._currency(from_currency)
        self._currency(to_currency)
        value = float(amount)
        if not math.isfinite(value):
            raise ValueError("amount must be finite")
        if value == 0:
            return 0.0
        rate = await self.get_exchange_rate(from_currency, to_currency)
        if bool(getattr(rate, "is_fallback", False)) and not allow_fallback:
            raise CurrencyUnavailableError("Live FX unavailable; fallback conversion refused")
        return value * float(rate)

    async def convert_amount_with_provenance(
        self,
        amount: float,
        from_currency: str,
        to_currency: str,
        *,
        allow_fallback: bool = False,
    ) -> Dict[str, Any]:
        """Return converted value plus rate provenance; fallback is opt-in."""
        rate = await self.get_exchange_rate(from_currency, to_currency)
        value = float(amount)
        if not math.isfinite(value):
            raise ValueError("amount must be finite")
        if bool(getattr(rate, "is_fallback", False)) and not allow_fallback:
            raise CurrencyUnavailableError("Live FX unavailable; fallback conversion refused")
        return {
            "amount": value * float(rate),
            "rate": rate.as_dict(),
            "from_currency": self._currency(from_currency),
            "to_currency": self._currency(to_currency),
        }

    def format_currency(self, amount: float, currency: str) -> str:
        """Format a supported currency without silently labelling others as USD."""
        code = self._currency(currency)
        sign = "-" if amount < 0 else ""
        abs_amount = abs(amount)
        if code == 'INR':
            if abs_amount >= 10000000:
                return f"{sign}₹{abs_amount/10000000:.2f} Cr"
            if abs_amount >= 100000:
                return f"{sign}₹{abs_amount/100000:.2f} L"
            return f"{sign}₹{abs_amount:,.2f}"
        symbol = _CURRENCY_SYMBOLS.get(code, "$")
        return f"{sign}{symbol}{abs_amount:,.2f}"

    def format_currency_indian(self, amount: float, currency: str = 'INR') -> str:
        abs_amount = abs(amount)
        if self._currency(currency) == 'INR' and 1000 <= abs_amount < 100000:
            sign = "-" if amount < 0 else ""
            return f"{sign}₹{abs_amount/1000:.2f} K"
        return self.format_currency(amount, currency)

    def get_currency_symbol(self, currency: str) -> str:
        code = self._currency(currency)
        return _CURRENCY_SYMBOLS.get(code, '$')

    def get_historical_rate_status(
        self,
        from_currency: str,
        to_currency: str,
        *,
        as_of: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """State whether a DATED rate exists. Never returns a rate.

        Deliberately no number in the payload, in any branch. A caller that
        needed a historical rate has no way to mistake this for one: the
        `rate` key is absent entirely rather than null, so there is no value to
        accidentally read.

        `HISTORICAL_FX_AVAILABLE = False` is not a missing feed - a dated USD/INR
        series is obtainable upstream. It is missing HERE because this service
        has no series table and no producer. That is a capability gap, so it is
        reported as one instead of being papered over with the snapshot rate.
        """
        source = self._currency(from_currency)
        target = self._currency(to_currency)
        if source != target and "INR" not in {source, target}:
            raise ValueError(f"No exchange rate configured for {source} to {target}")
        if source == target:
            # Identity holds at every instant, so it is the one case where a
            # dated answer genuinely exists without any series.
            return {
                "available": True,
                "dated": True,
                "reason": "identity_conversion_needs_no_rate",
            }
        return {
            "available": False,
            "dated": False,
            "reason": HISTORICAL_FX_UNAVAILABLE_REASON,
            "requested_pair": f"{source}_{target}",
            "requested_as_of": as_of.isoformat() if isinstance(as_of, datetime) else None,
            "substitute_available": False,
            "substitute_reason": (
                "The cached spot rate is not a substitute: it is a present-day "
                "observation and substituting it would attribute today's rate to "
                "a past date."
            ),
        }

    def get_exchange_rate_info(self) -> Dict[str, Any]:
        """Describe cached live rates and the most recent fallback provenance."""
        usd_meta = self._rate_metadata.get("USD_INR")
        latest_meta = usd_meta or self._last_rate_metadata
        if latest_meta:
            fetched_at = latest_meta.get("fetched_at")
            age = (
                max(0.0, (datetime.now(timezone.utc) - fetched_at).total_seconds())
                if isinstance(fetched_at, datetime)
                else None
            )
        else:
            fetched_at = None
            age = None
        return {
            'last_updated': self._last_updated.isoformat() if self._last_updated else None,
            'cache_duration_minutes': self._cache_duration.total_seconds() / 60,
            'cached_rates': len([k for k in self._exchange_rates if not k.endswith("_meta")]),
            'usd_to_inr': self._exchange_rates.get('USD_INR'),
            'last_served_rate': self._last_rate_value,
            'supported_currencies': list(SUPPORTED_CURRENCIES),
            'provenance': latest_meta.get('provenance') if latest_meta else None,
            'source': latest_meta.get('source') if latest_meta else None,
            'is_fallback': bool(latest_meta and latest_meta.get('provenance') == 'fallback'),
            'fetched_at': fetched_at.isoformat() if isinstance(fetched_at, datetime) else None,
            'age_seconds': round(age, 3) if age is not None else None,
        }

    def _is_cache_valid(self, cache_key: Optional[str] = None) -> bool:
        if cache_key is not None:
            updated_ts = self._pair_updated.get(cache_key)
            if updated_ts is None:
                return False
            return (time.time() - updated_ts) < self._cache_duration.total_seconds()
        if not self._last_updated:
            return False
        age = datetime.now(timezone.utc) - self._last_updated
        return age < self._cache_duration

    @staticmethod
    def _extract_bf_fx_point(
        df: Any, foreign_currency: str
    ) -> Optional[tuple[float, Optional[datetime]]]:
        """Extract the latest finite positive INR rate and observation timestamp from a bf.fx_rates() frame."""
        if df is None or getattr(df, "empty", True):
            return None
        col = _BF_FX_COLUMN_MAP.get(foreign_currency)
        if not col:
            return None
        matched_col = next(
            (c for c in df.columns if str(c).upper() == col),
            None,
        )
        if matched_col is None:
            return None
        series = pd_numeric(df[matched_col])
        if series.empty:
            return None
        # Filter to strictly finite positive values
        for idx in reversed(series.index.tolist()):
            val = float(series.loc[idx])
            if math.isfinite(val) and val > 0.0:
                obs_dt: Optional[datetime] = None
                try:
                    import pandas as pd

                    if isinstance(idx, (pd.Timestamp, datetime, date)):
                        ts = pd.Timestamp(idx)
                        if pd.notna(ts):
                            obs_dt = ts.to_pydatetime().replace(tzinfo=timezone.utc)
                    elif "Date" in df.columns:
                        ts = pd.to_datetime(df.loc[idx, "Date"], errors="coerce")
                        if pd.notna(ts):
                            obs_dt = pd.Timestamp(ts).to_pydatetime().replace(tzinfo=timezone.utc)
                except Exception:
                    obs_dt = None
                return val, obs_dt
        return None

    async def get_historical_exchange_rate(
        self,
        from_currency: str,
        to_currency: str,
        as_of: Union[str, date, datetime],
    ) -> Optional[FXRate]:
        """Look up a dated INR FX rate on or before ``as_of`` via bfinance v3 ``bf.fx_rates()``.

        Returns ``None`` if no dated observation exists on or before ``as_of`` (never
        substitutes today's spot rate or an emergency fallback constant).
        """
        source = self._currency(from_currency)
        target = self._currency(to_currency)
        if source == target:
            return FXRate(1.0, provenance="identity", source="identity")
        if "INR" not in {source, target}:
            raise ValueError(f"No exchange rate configured for {source} to {target}")

        if isinstance(as_of, datetime):
            target_date = as_of.date()
        elif isinstance(as_of, date):
            target_date = as_of
        elif isinstance(as_of, str):
            try:
                target_date = date.fromisoformat(as_of.strip()[:10])
            except ValueError as exc:
                raise ValueError(f"Invalid as_of date: {as_of!r}") from exc
        else:
            raise ValueError(f"Invalid as_of date: {as_of!r}")

        foreign = source if target == "INR" else target
        lookback_start = target_date - timedelta(days=10)

        def _fetch_hist() -> Optional[tuple[float, Optional[datetime]]]:
            try:
                import bfinance as bf

                df = bf.fx_rates(start=lookback_start, end=target_date)
                return self._extract_bf_fx_point(df, foreign)
            except Exception as exc:
                logger.warning("Historical bf.fx_rates lookup failed: %s", type(exc).__name__)
                return None

        point = await asyncio.to_thread(_fetch_hist)
        if point is None:
            return None
        fx_to_inr, obs_dt = point
        rate_val = fx_to_inr if source == foreign else 1.0 / fx_to_inr
        if not math.isfinite(rate_val) or rate_val <= 0.0:
            return None
        return FXRate(
            rate_val,
            provenance="historical",
            source="bfinance_fx_rates",
            fetched_at=obs_dt or datetime(target_date.year, target_date.month, target_date.day, tzinfo=timezone.utc),
        )

    async def _fetch_exchange_rate(self, from_currency: str, to_currency: str) -> tuple[float, bool]:
        """Fetch INR FX rate via bfinance v3 primary -> yfinance secondary -> emergency fallback."""
        source = self._currency(from_currency)
        target = self._currency(to_currency)
        if "INR" not in {source, target} or source == target:
            raise ValueError(f"No exchange rate configured for {source} to {target}")

        foreign = source if target == "INR" else target
        yf_symbol = _YF_FX_TICKER_MAP[foreign]

        def _get_bf_fx_rate() -> Optional[float]:
            try:
                import bfinance as bf

                recent_start = date.today() - timedelta(days=30)
                df = bf.fx_rates(start=recent_start)
                point = self._extract_bf_fx_point(df, foreign)
                if point is None:
                    df_all = bf.fx_rates()
                    point = self._extract_bf_fx_point(df_all, foreign)
                if point is not None:
                    return point[0]
            except Exception as exc:
                logger.warning("bf.fx_rates %sINR fetch failed: %s", foreign, type(exc).__name__)
            return None

        try:
            bf_rate = await asyncio.to_thread(_get_bf_fx_rate)
        except Exception as exc:
            logger.warning("Async bf.fx_rates %sINR fetch failed: %s", foreign, type(exc).__name__)
            bf_rate = None

        if bf_rate is not None and bf_rate > 0.0 and math.isfinite(bf_rate):
            self._last_fetch_source = "bfinance_fx_rates"
            rate = bf_rate if source == foreign else 1.0 / bf_rate
            return rate, False

        def _get_yf_rate() -> Optional[float]:
            try:
                import yfinance as yf

                ticker = yf.Ticker(yf_symbol)
                fast_info = getattr(ticker, "fast_info", None)
                if fast_info:
                    price = getattr(fast_info, "last_price", None) or getattr(
                        fast_info, "regular_market_price", None
                    )
                    if price and float(price) > 0 and math.isfinite(float(price)):
                        return float(price)
                hist = ticker.history(period="5d")
                if not hist.empty and "Close" in hist.columns:
                    closes = pd_numeric(hist["Close"])
                    if not closes.empty and float(closes.iloc[-1]) > 0:
                        return float(closes.iloc[-1])
            except Exception as exc:
                # Never log the upstream text: it can contain a request URL/query.
                logger.warning("Live %s fetch failed: %s", yf_symbol, type(exc).__name__)
            return None

        try:
            live_to_inr = await asyncio.to_thread(_get_yf_rate)
        except Exception as exc:
            logger.warning("Async %s fetch failed: %s", yf_symbol, type(exc).__name__)
            live_to_inr = None

        if live_to_inr is not None and live_to_inr > 0.0 and math.isfinite(live_to_inr):
            self._last_fetch_source = "yfinance"
            rate = live_to_inr if source == foreign else 1.0 / live_to_inr
            return rate, False

        self._last_fetch_source = "fallback_constant"
        base_fallback = FALLBACK_RATES_TO_INR[foreign]
        fallback = base_fallback if source == foreign else 1.0 / base_fallback
        return fallback, True


def pd_numeric(values):
    """Small local coercion helper; avoids importing pandas for one FX series."""
    import pandas as pd

    return pd.to_numeric(values, errors="coerce").dropna()


_currency_service: Optional[CurrencyConversionService] = None


def get_currency_service(db_session=None) -> CurrencyConversionService:
    global _currency_service
    if _currency_service is None:
        _currency_service = CurrencyConversionService(db_session=db_session)
    elif db_session is not None and _currency_service.cache_service is None:
        _currency_service.cache_service = CacheService(db_session)
    return _currency_service


async def convert_portfolio_value(amount: float, target_currency: str = 'INR') -> float:
    return await get_currency_service().convert_amount(amount, 'INR', target_currency)


async def format_portfolio_value(amount: float, currency: str = 'INR') -> str:
    return get_currency_service().format_currency(amount, currency)


async def format_portfolio_value_indian(amount: float, currency: str = 'INR') -> str:
    return get_currency_service().format_currency_indian(amount, currency)


async def get_exchange_rate_usd_inr() -> FXRate:
    return await get_currency_service().get_exchange_rate('USD', 'INR')
