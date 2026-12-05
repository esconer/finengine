"""
Options & Derivatives Analytics Desk service.

Provides:
- Black-Scholes-Merton pricing and full Greeks (delta, gamma, vega, theta, rho)
- Hybrid Newton-Raphson + Brent/bisection implied volatility solver
- Option chain retrieval (via bfinance / lake derivatives) enriched with Greeks,
  IV, OI, Put-Call Ratio (OI & Volume), and Max Pain strike
- Multi-leg options strategy payoff grid, net premium, max profit/loss, and exact
  piecewise-linear breakeven prices

Delegates compute kernels to ``app.services.rust_accel`` when available, with
exact pure-Python fallbacks and strict NaN/Inf sanitization throughout.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import copy
from datetime import date, datetime, timezone
import math
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.services import rust_accel
from app.core.observability import record_cache_event
from app.services.cache_service import (
    cache_generation_is_current,
    get_cache_generation,
    get_runtime_cache_snapshot,
)
from app.services.market_data_gateway import MarketDataGateway
from app.utils.logger import setup_logger

logger = setup_logger(__name__)

_SQRT_2 = math.sqrt(2.0)
_SQRT_2PI = math.sqrt(2.0 * math.pi)
_DEFAULT_RISK_FREE_RATE = 0.065
_IV_MIN = 1e-6
_IV_MAX = 5.0
_IV_TOL = 1e-8
_IV_MAX_ITER = 100
_EPS = 1e-12
_MAX_TIME_TO_EXPIRY = 100.0
_MAX_ABS_RATE = 10.0
_MAX_EXP_ARG = 700.0
_SIGMA_SQRT_T_MIN = 1e-15


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / _SQRT_2))


def _norm_pdf(x: float) -> float:
    if not math.isfinite(x) or abs(x) > 40.0:
        return 0.0
    return math.exp(-0.5 * x * x) / _SQRT_2PI


def _validate_bsm_bounds(
    time_to_expiry: float,
    risk_free_rate: float,
    dividend_yield: float = 0.0,
) -> None:
    if time_to_expiry > _MAX_TIME_TO_EXPIRY:
        raise ValueError(f"time_to_expiry must be <= {_MAX_TIME_TO_EXPIRY:g} years")
    if abs(risk_free_rate) > _MAX_ABS_RATE:
        raise ValueError(f"risk_free_rate must be within [-{_MAX_ABS_RATE:g}, {_MAX_ABS_RATE:g}]")
    if abs(dividend_yield) > _MAX_ABS_RATE:
        raise ValueError(f"dividend_yield must be within [-{_MAX_ABS_RATE:g}, {_MAX_ABS_RATE:g}]")


def _safe_discount_factor(rate: float, time_to_expiry: float, name: str) -> float:
    arg = -rate * time_to_expiry
    if not math.isfinite(arg) or arg > _MAX_EXP_ARG:
        raise ValueError(f"{name} and time_to_expiry cause discount factor overflow")
    if arg < -_MAX_EXP_ARG:
        return 0.0
    return math.exp(arg)


def _safe_float(value: Any, default: Optional[float] = None) -> Optional[float]:
    if value is None:
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def _require_finite(name: str, value: Any) -> float:
    num = _safe_float(value)
    if num is None:
        raise ValueError(f"{name} must be a finite number")
    return num


def _normalize_option_type(raw: str, *, allow_underlying: bool = False) -> str:
    token = str(raw or "").strip().lower()
    if token in ("call", "ce", "c"):
        return "call"
    if token in ("put", "pe", "p"):
        return "put"
    if allow_underlying and token in ("stock", "equity", "future", "futures", "underlying"):
        return "underlying"
    allowed = "call/put/underlying" if allow_underlying else "call/put"
    raise ValueError(f"Unsupported option_type {raw!r}; expected {allowed}")


def _normalize_side(raw: str) -> int:
    token = str(raw or "long").strip().lower()
    if token in ("long", "buy", "b", "+1", "1"):
        return 1
    if token in ("short", "sell", "s", "-1"):
        return -1
    raise ValueError(f"Unsupported side {raw!r}; expected 'long'/'buy' or 'short'/'sell'")


def _clean_symbol(symbol: str) -> str:
    cleaned = str(symbol or "").strip().upper()
    if not cleaned:
        raise ValueError("symbol must not be empty")
    if cleaned.endswith(".NS") or cleaned.endswith(".BO"):
        return cleaned[:-3]
    return cleaned


def _bs_price_greeks_python(
    spot: float,
    strike: float,
    time_to_expiry: float,
    risk_free_rate: float,
    volatility: float,
    option_type: str,
    dividend_yield: float = 0.0,
) -> Dict[str, float]:
    """Pure-Python Black-Scholes-Merton price and full Greeks.

    Conventions:
    - ``delta``: dPrice / dSpot
    - ``gamma``: d^2Price / dSpot^2
    - ``vega``:  dPrice / d(1% vol)  (i.e. raw vega * 0.01)
    - ``theta``: dPrice / d(1 calendar day) (i.e. annual theta / 365)
    - ``rho``:   dPrice / d(1% rate) (i.e. raw rho * 0.01)
    """
    S = spot
    K = strike
    T = time_to_expiry
    r = risk_free_rate
    sigma = volatility
    q = dividend_yield
    is_call = option_type == "call"

    _validate_bsm_bounds(T, r, q)

    if T <= 0.0:
        intrinsic = max(0.0, S - K) if is_call else max(0.0, K - S)
        if is_call:
            delta = 1.0 if S > K else (0.5 if S == K else 0.0)
        else:
            delta = -1.0 if S < K else (-0.5 if S == K else 0.0)
        return {
            "price": intrinsic,
            "delta": delta,
            "gamma": 0.0,
            "vega": 0.0,
            "theta": 0.0,
            "rho": 0.0,
        }

    df_r = _safe_discount_factor(r, T, "risk_free_rate")
    df_q = _safe_discount_factor(q, T, "dividend_yield")

    sqrt_t = math.sqrt(T)
    sigma_sqrt_t = sigma * sqrt_t
    denom_gamma = S * sigma_sqrt_t

    if (
        sigma <= 0.0
        or not math.isfinite(sigma_sqrt_t)
        or sigma_sqrt_t <= _SIGMA_SQRT_T_MIN
        or not math.isfinite(denom_gamma)
        or denom_gamma <= 0.0
    ):
        fwd_diff = S * df_q - K * df_r
        if is_call:
            price = max(0.0, fwd_diff)
            delta = df_q if fwd_diff > 0.0 else (0.5 * df_q if fwd_diff == 0.0 else 0.0)
            rho = (K * T * df_r / 100.0) if fwd_diff > 0.0 else 0.0
            theta = ((-r * K * df_r + q * S * df_q) / 365.0) if fwd_diff > 0.0 else 0.0
        else:
            price = max(0.0, -fwd_diff)
            delta = -df_q if fwd_diff < 0.0 else (-0.5 * df_q if fwd_diff == 0.0 else 0.0)
            rho = (-K * T * df_r / 100.0) if fwd_diff < 0.0 else 0.0
            theta = ((r * K * df_r - q * S * df_q) / 365.0) if fwd_diff < 0.0 else 0.0
        result = {
            "price": price,
            "delta": delta,
            "gamma": 0.0,
            "vega": 0.0,
            "theta": theta,
            "rho": rho,
        }
        if not all(math.isfinite(v) for v in result.values()):
            raise ValueError("Black-Scholes inputs produce non-finite result")
        return result

    d1 = (math.log(S / K) + (r - q + 0.5 * sigma * sigma) * T) / sigma_sqrt_t
    d2 = d1 - sigma_sqrt_t

    nd1 = _norm_cdf(d1)
    nd2 = _norm_cdf(d2)
    pdf_d1 = _norm_pdf(d1)

    if is_call:
        price = max(0.0, S * df_q * nd1 - K * df_r * nd2)
        delta = df_q * nd1
        theta_annual = (
            -(S * df_q * pdf_d1 * sigma) / (2.0 * sqrt_t)
            - r * K * df_r * nd2
            + q * S * df_q * nd1
        )
        rho = K * T * df_r * nd2 / 100.0
    else:
        n_neg_d1 = _norm_cdf(-d1)
        n_neg_d2 = _norm_cdf(-d2)
        price = max(0.0, K * df_r * n_neg_d2 - S * df_q * n_neg_d1)
        delta = df_q * (nd1 - 1.0)
        theta_annual = (
            -(S * df_q * pdf_d1 * sigma) / (2.0 * sqrt_t)
            + r * K * df_r * n_neg_d2
            - q * S * df_q * n_neg_d1
        )
        rho = -K * T * df_r * n_neg_d2 / 100.0

    gamma = (df_q * pdf_d1 / denom_gamma) if pdf_d1 > 0.0 else 0.0
    vega = S * df_q * pdf_d1 * sqrt_t / 100.0
    theta = theta_annual / 365.0

    result = {
        "price": price,
        "delta": delta,
        "gamma": gamma,
        "vega": vega,
        "theta": theta,
        "rho": rho,
    }
    if not all(math.isfinite(v) for v in result.values()):
        raise ValueError("Black-Scholes inputs produce non-finite result")
    return result


def _implied_volatility_python(
    market_price: float,
    spot: float,
    strike: float,
    time_to_expiry: float,
    risk_free_rate: float,
    option_type: str,
    dividend_yield: float = 0.0,
) -> Optional[float]:
    """Solve Black-Scholes implied volatility via Newton-Raphson + bisection fallback."""
    _validate_bsm_bounds(time_to_expiry, risk_free_rate, dividend_yield)
    if time_to_expiry <= 0.0 or market_price <= 0.0:
        return None

    df_r = _safe_discount_factor(risk_free_rate, time_to_expiry, "risk_free_rate")
    df_q = _safe_discount_factor(dividend_yield, time_to_expiry, "dividend_yield")
    if option_type == "call":
        intrinsic = max(0.0, spot * df_q - strike * df_r)
        upper_bound = spot * df_q
    else:
        intrinsic = max(0.0, strike * df_r - spot * df_q)
        upper_bound = strike * df_r

    if market_price < intrinsic - 1e-9 or market_price >= upper_bound - 1e-9:
        return None

    def _f(sig: float) -> Tuple[float, float]:
        res = _bs_price_greeks_python(
            spot, strike, time_to_expiry, risk_free_rate, sig, option_type, dividend_yield
        )
        # vega returned by _bs_price_greeks_python is per 1% vol -> multiply by 100 for dP/dSigma
        return res["price"] - market_price, res["vega"] * 100.0

    low = _IV_MIN
    high = _IV_MAX
    f_low, _ = _f(low)
    if abs(f_low) <= _IV_TOL:
        return low
    f_high, _ = _f(high)
    if abs(f_high) <= _IV_TOL:
        return high
    if f_low * f_high > 0.0:
        return None

    # Initial guess via Brenner-Subrahmanyam approximation clamped to bracket
    try:
        guess = math.sqrt(2.0 * math.pi / time_to_expiry) * (market_price / spot)
    except (OverflowError, ZeroDivisionError, ValueError):
        guess = 0.5
    sigma = min(max(guess, 0.05), 2.0) if math.isfinite(guess) else 0.5

    for _ in range(_IV_MAX_ITER):
        diff, raw_vega = _f(sigma)
        if abs(diff) <= _IV_TOL:
            return sigma if math.isfinite(sigma) else None
        if diff < 0.0:
            low = sigma
        else:
            high = sigma

        if raw_vega > 1e-12:
            cand = sigma - diff / raw_vega
            if low < cand < high and math.isfinite(cand):
                sigma = cand
                continue
        sigma = 0.5 * (low + high)
        if high - low <= _IV_TOL:
            return sigma if math.isfinite(sigma) else None

    mid = 0.5 * (low + high)
    diff_mid, _ = _f(mid)
    return mid if (math.isfinite(mid) and abs(diff_mid) <= 1e-4) else None


def _is_rust_bsm_safe(spot: float, time_to_expiry: float, volatility: float) -> bool:
    """Return True when inputs avoid the underflow/zero-vol edge cases handled by Python."""
    if time_to_expiry <= 0.0:
        return True
    if volatility <= 0.0:
        return False
    sigma_sqrt_t = volatility * math.sqrt(time_to_expiry)
    if not math.isfinite(sigma_sqrt_t) or sigma_sqrt_t <= _SIGMA_SQRT_T_MIN:
        return False
    denom_gamma = spot * sigma_sqrt_t
    return math.isfinite(denom_gamma) and denom_gamma > 0.0


def _scale_rust_greeks_tuple(raw: Sequence[Any]) -> Optional[Dict[str, float]]:
    if len(raw) != 6:
        return None
    vals = [_safe_float(v) for v in raw]
    if any(v is None for v in vals):
        return None
    price, delta, gamma, vega_raw, theta_annual, rho_raw = (
        float(vals[0]),  # type: ignore[arg-type]
        float(vals[1]),  # type: ignore[arg-type]
        float(vals[2]),  # type: ignore[arg-type]
        float(vals[3]),  # type: ignore[arg-type]
        float(vals[4]),  # type: ignore[arg-type]
        float(vals[5]),  # type: ignore[arg-type]
    )
    return {
        "price": price,
        "delta": delta,
        "gamma": gamma,
        "vega": vega_raw / 100.0,
        "theta": theta_annual / 365.0,
        "rho": rho_raw / 100.0,
    }


def _try_rust_bs_price_greeks(
    spot: float,
    strike: float,
    time_to_expiry: float,
    risk_free_rate: float,
    volatility: float,
    option_type: str,
    dividend_yield: float,
) -> Optional[Dict[str, float]]:
    fn = getattr(rust_accel, "bs_price_greeks", None)
    if fn is None or not _is_rust_bsm_safe(spot, time_to_expiry, volatility):
        return None
    is_call = option_type == "call"
    try:
        res = fn(
            spot,
            strike,
            time_to_expiry,
            risk_free_rate,
            dividend_yield,
            volatility,
            is_call,
        )
    except Exception:
        return None

    if isinstance(res, dict):
        keys = ("price", "delta", "gamma", "vega", "theta", "rho")
        if all(k in res and _safe_float(res[k]) is not None for k in keys):
            return {k: float(res[k]) for k in keys}
        return None
    if isinstance(res, (tuple, list)):
        return _scale_rust_greeks_tuple(res)
    return None


def _try_rust_option_chain_greeks_batch(
    spots: Sequence[float],
    strikes: Sequence[float],
    t_years: Sequence[float],
    rates: Sequence[float],
    div_yields: Sequence[float],
    sigmas: Sequence[float],
    is_calls: Sequence[bool],
) -> Optional[List[Dict[str, float]]]:
    if not spots:
        return []
    fn = getattr(rust_accel, "option_chain_greeks_batch", None)
    if fn is None:
        return None
    try:
        raw_rows = fn(spots, strikes, t_years, rates, div_yields, sigmas, is_calls)
    except Exception:
        return None
    if not isinstance(raw_rows, (list, tuple)) or len(raw_rows) != len(spots):
        return None
    out: List[Dict[str, float]] = []
    for row in raw_rows:
        if isinstance(row, dict):
            keys = ("price", "delta", "gamma", "vega", "theta", "rho")
            if not all(k in row and _safe_float(row[k]) is not None for k in keys):
                return None
            out.append({k: float(row[k]) for k in keys})
        elif isinstance(row, (tuple, list)):
            scaled = _scale_rust_greeks_tuple(row)
            if scaled is None:
                return None
            out.append(scaled)
        else:
            return None
    return out


def _try_rust_implied_volatility(
    market_price: float,
    spot: float,
    strike: float,
    time_to_expiry: float,
    risk_free_rate: float,
    option_type: str,
    dividend_yield: float,
) -> Tuple[bool, Optional[float]]:
    fn = getattr(rust_accel, "implied_volatility", None)
    if fn is None:
        return False, None
    is_call = option_type == "call"
    try:
        val = fn(
            market_price,
            spot,
            strike,
            time_to_expiry,
            risk_free_rate,
            dividend_yield,
            is_call,
        )
    except Exception:
        return False, None
    return True, _safe_float(val)


class DerivativesService:
    """Institutional-grade options pricing, chain enrichment, and strategy payoff service."""

    _CHAIN_CACHE_TTL_POPULATED = 300.0
    _CHAIN_CACHE_TTL_EMPTY = 60.0
    _CHAIN_CACHE_MAX_ENTRIES = 128
    _chain_cache_lock = threading.RLock()
    _chain_cache: "OrderedDict[Tuple[Any, ...], Tuple[float, int, float, Dict[str, Any]]]" = OrderedDict()

    @classmethod
    def clear_cache(cls) -> None:
        """Clear the in-memory option chain TTL cache."""
        with cls._chain_cache_lock:
            cls._chain_cache.clear()

    @classmethod
    def _chain_cache_get(cls, key: Tuple[Any, ...], generation: int) -> Optional[Dict[str, Any]]:
        runtime_cfg = get_runtime_cache_snapshot()
        if runtime_cfg is not None and not runtime_cfg.enabled:
            record_cache_event("derivatives_chain", False)
            return None
        with cls._chain_cache_lock:
            entry = cls._chain_cache.get(key)
            if entry is None:
                record_cache_event("derivatives_chain", False)
                return None
            ts, entry_gen, ttl, payload = entry
            if entry_gen != generation or not cache_generation_is_current(generation):
                cls._chain_cache.pop(key, None)
                record_cache_event("derivatives_chain", False)
                return None
            if time.monotonic() - ts > ttl:
                cls._chain_cache.pop(key, None)
                record_cache_event("derivatives_chain", False)
                return None
            cls._chain_cache.move_to_end(key)
            record_cache_event("derivatives_chain", True)
            return copy.deepcopy(payload)

    @classmethod
    def _chain_cache_set(
        cls,
        key: Tuple[Any, ...],
        generation: int,
        payload: Dict[str, Any],
        *,
        ttl_seconds: float,
    ) -> None:
        runtime_cfg = get_runtime_cache_snapshot()
        if runtime_cfg is not None and not runtime_cfg.enabled:
            return
        if not cache_generation_is_current(generation):
            return
        with cls._chain_cache_lock:
            cls._chain_cache[key] = (
                time.monotonic(),
                generation,
                float(ttl_seconds),
                copy.deepcopy(payload),
            )
            cls._chain_cache.move_to_end(key)
            while len(cls._chain_cache) > cls._CHAIN_CACHE_MAX_ENTRIES:
                cls._chain_cache.popitem(last=False)

    @classmethod
    def bs_price_greeks(
        cls,
        spot: float,
        strike: float,
        time_to_expiry: float,
        risk_free_rate: float = _DEFAULT_RISK_FREE_RATE,
        volatility: float = 0.20,
        option_type: str = "call",
        dividend_yield: float = 0.0,
    ) -> Dict[str, Any]:
        """Compute Black-Scholes-Merton price and full Greeks."""
        S = _require_finite("spot", spot)
        K = _require_finite("strike", strike)
        T = _require_finite("time_to_expiry", time_to_expiry)
        r = _require_finite("risk_free_rate", risk_free_rate)
        sigma = _require_finite("volatility", volatility)
        q = _require_finite("dividend_yield", dividend_yield)
        opt = _normalize_option_type(option_type)

        if S <= 0.0:
            raise ValueError("spot must be > 0")
        if K <= 0.0:
            raise ValueError("strike must be > 0")
        if T < 0.0:
            raise ValueError("time_to_expiry must be >= 0")
        if sigma < 0.0:
            raise ValueError("volatility must be >= 0")
        _validate_bsm_bounds(T, r, q)
        _safe_discount_factor(r, T, "risk_free_rate")
        _safe_discount_factor(q, T, "dividend_yield")

        rust_res = _try_rust_bs_price_greeks(S, K, T, r, sigma, opt, q)
        out = rust_res if rust_res is not None else _bs_price_greeks_python(S, K, T, r, sigma, opt, q)

        return {
            "option_type": opt,
            "spot": S,
            "strike": K,
            "time_to_expiry": T,
            "risk_free_rate": r,
            "dividend_yield": q,
            "volatility": sigma,
            "price": round(out["price"], 6),
            "delta": round(out["delta"], 6),
            "gamma": round(out["gamma"], 8),
            "vega": round(out["vega"], 6),
            "theta": round(out["theta"], 6),
            "rho": round(out["rho"], 6),
        }

    @classmethod
    def implied_volatility(
        cls,
        market_price: float,
        spot: float,
        strike: float,
        time_to_expiry: float,
        risk_free_rate: float = _DEFAULT_RISK_FREE_RATE,
        option_type: str = "call",
        dividend_yield: float = 0.0,
    ) -> Optional[float]:
        """Solve Black-Scholes implied volatility for a given option market price."""
        mp = _require_finite("market_price", market_price)
        S = _require_finite("spot", spot)
        K = _require_finite("strike", strike)
        T = _require_finite("time_to_expiry", time_to_expiry)
        r = _require_finite("risk_free_rate", risk_free_rate)
        q = _require_finite("dividend_yield", dividend_yield)
        opt = _normalize_option_type(option_type)

        if S <= 0.0 or K <= 0.0 or T < 0.0 or mp < 0.0:
            raise ValueError("spot and strike must be > 0; time_to_expiry and market_price must be >= 0")
        _validate_bsm_bounds(T, r, q)
        _safe_discount_factor(r, T, "risk_free_rate")
        _safe_discount_factor(q, T, "dividend_yield")

        used_rust, rust_iv = _try_rust_implied_volatility(mp, S, K, T, r, opt, q)
        if used_rust:
            return rust_iv
        return _implied_volatility_python(mp, S, K, T, r, opt, q)

    @classmethod
    def calculate_greeks(
        cls,
        spot: float,
        strike: float,
        time_to_expiry: float,
        risk_free_rate: float = _DEFAULT_RISK_FREE_RATE,
        option_type: str = "call",
        volatility: Optional[float] = None,
        market_price: Optional[float] = None,
        dividend_yield: float = 0.0,
    ) -> Dict[str, Any]:
        """Calculate Greeks using explicit volatility or solved implied volatility from market_price."""
        solved_iv: Optional[float] = None
        if market_price is not None:
            solved_iv = cls.implied_volatility(
                market_price=market_price,
                spot=spot,
                strike=strike,
                time_to_expiry=time_to_expiry,
                risk_free_rate=risk_free_rate,
                option_type=option_type,
                dividend_yield=dividend_yield,
            )

        effective_vol = volatility if volatility is not None else solved_iv
        if effective_vol is None:
            raise ValueError(
                "Either volatility must be provided or market_price must admit a valid implied volatility"
            )

        res = cls.bs_price_greeks(
            spot=spot,
            strike=strike,
            time_to_expiry=time_to_expiry,
            risk_free_rate=risk_free_rate,
            volatility=effective_vol,
            option_type=option_type,
            dividend_yield=dividend_yield,
        )
        res["implied_volatility"] = round(solved_iv, 6) if solved_iv is not None else None
        if market_price is not None:
            res["market_price"] = _require_finite("market_price", market_price)
        return res

    @classmethod
    def compute_max_pain(
        cls,
        calls: Sequence[Dict[str, Any]],
        puts: Sequence[Dict[str, Any]],
    ) -> Optional[float]:
        """Compute Max Pain strike minimizing total option buyer payout at expiry."""
        call_oi_by_strike: Dict[float, float] = {}
        put_oi_by_strike: Dict[float, float] = {}

        for row in calls:
            k = _safe_float(row.get("strike"))
            oi = _safe_float(row.get("open_interest"), 0.0) or 0.0
            if k is not None and k > 0.0 and oi >= 0.0:
                call_oi_by_strike[k] = call_oi_by_strike.get(k, 0.0) + oi

        for row in puts:
            k = _safe_float(row.get("strike"))
            oi = _safe_float(row.get("open_interest"), 0.0) or 0.0
            if k is not None and k > 0.0 and oi >= 0.0:
                put_oi_by_strike[k] = put_oi_by_strike.get(k, 0.0) + oi

        strikes = sorted(set(call_oi_by_strike.keys()) | set(put_oi_by_strike.keys()))
        if not strikes:
            return None

        total_oi = sum(call_oi_by_strike.values()) + sum(put_oi_by_strike.values())
        if total_oi <= 0.0:
            return None

        best_strike: Optional[float] = None
        min_pain: Optional[float] = None

        for candidate in strikes:
            pain = 0.0
            for k, oi in call_oi_by_strike.items():
                if candidate > k:
                    pain += (candidate - k) * oi
            for k, oi in put_oi_by_strike.items():
                if k > candidate:
                    pain += (k - candidate) * oi
            if min_pain is None or pain < min_pain:
                min_pain = pain
                best_strike = candidate

        return best_strike

    @classmethod
    def _time_to_expiry_years(
        cls,
        expiry: Optional[str],
        as_of: Optional[date] = None,
    ) -> float:
        if not expiry:
            return 30.0 / 365.0
        ref_date = as_of or datetime.now(timezone.utc).date()
        text = str(expiry).strip()
        exp_date: Optional[date] = None
        for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%m-%Y", "%Y/%m/%d"):
            try:
                exp_date = datetime.strptime(text[:11].strip(), fmt).date()
                break
            except ValueError:
                continue
        if exp_date is None:
            try:
                exp_date = date.fromisoformat(text[:10])
            except ValueError:
                return 30.0 / 365.0
        days = max(0, (exp_date - ref_date).days)
        return min(_MAX_TIME_TO_EXPIRY, max(days / 365.0, 1.0 / 365.0)) if days > 0 else 0.0

    @classmethod
    def enrich_option_chain(
        cls,
        symbol: str,
        spot: Optional[float],
        calls_raw: Sequence[Dict[str, Any]],
        puts_raw: Sequence[Dict[str, Any]],
        expiry: Optional[str] = None,
        expiries: Optional[Sequence[str]] = None,
        risk_free_rate: float = _DEFAULT_RISK_FREE_RATE,
        as_of: Optional[date] = None,
        source: str = "bfinance",
    ) -> Dict[str, Any]:
        """Enrich raw call/put rows with BSM Greeks, IV, PCR (OI & Volume), and Max Pain."""
        clean_sym = _clean_symbol(symbol)
        r = _require_finite("risk_free_rate", risk_free_rate)
        _validate_bsm_bounds(0.0, r, 0.0)
        spot_val = _safe_float(spot)
        if spot_val is not None and spot_val <= 0.0:
            spot_val = None
        tte = cls._time_to_expiry_years(expiry, as_of=as_of)

        _validate_bsm_bounds(tte, r, 0.0)
        _safe_discount_factor(r, tte, "risk_free_rate")

        def _prepare_side(rows: Sequence[Dict[str, Any]], opt_type: str) -> List[Tuple[Dict[str, Any], Optional[float]]]:
            prepared: List[Tuple[Dict[str, Any], Optional[float]]] = []
            for row in rows:
                strike = _safe_float(row.get("strike"))
                if strike is None or strike <= 0.0:
                    continue
                last_price = _safe_float(row.get("last_price") if "last_price" in row else row.get("lastPrice"))
                bid = _safe_float(row.get("bid"))
                ask = _safe_float(row.get("ask"))
                oi = _safe_float(row.get("open_interest") if "open_interest" in row else row.get("openInterest"), 0.0) or 0.0
                vol = _safe_float(row.get("volume"), 0.0) or 0.0
                raw_iv = _safe_float(
                    row.get("implied_volatility") if "implied_volatility" in row else row.get("impliedVolatility")
                )
                # Normalize percentage IVs (e.g. 18.5 -> 0.185) if > 5.0
                if raw_iv is not None and raw_iv > 5.0:
                    raw_iv = raw_iv / 100.0
                if raw_iv is not None and raw_iv <= 0.0:
                    raw_iv = None

                ref_price = last_price
                if (ref_price is None or ref_price <= 0.0) and bid is not None and ask is not None and bid > 0 and ask > 0:
                    ref_price = 0.5 * (bid + ask)

                iv = raw_iv
                if iv is None and spot_val is not None and ref_price is not None and ref_price > 0.0 and tte > 0.0:
                    used_rust_iv, rust_iv = _try_rust_implied_volatility(
                        ref_price, spot_val, strike, tte, r, opt_type, 0.0
                    )
                    iv = rust_iv if used_rust_iv else _implied_volatility_python(
                        ref_price, spot_val, strike, tte, r, opt_type
                    )

                moneyness: Optional[str] = None
                if spot_val is not None:
                    rel = abs(strike - spot_val) / spot_val
                    if rel <= 0.005:
                        moneyness = "ATM"
                    elif (opt_type == "call" and strike < spot_val) or (opt_type == "put" and strike > spot_val):
                        moneyness = "ITM"
                    else:
                        moneyness = "OTM"

                item: Dict[str, Any] = {
                    "strike": strike,
                    "option_type": opt_type,
                    "last_price": last_price,
                    "bid": bid,
                    "ask": ask,
                    "volume": max(0.0, vol),
                    "open_interest": max(0.0, oi),
                    "implied_volatility": round(iv, 6) if iv is not None else None,
                    "moneyness": moneyness,
                    "theoretical_price": None,
                    "delta": None,
                    "gamma": None,
                    "vega": None,
                    "theta": None,
                    "rho": None,
                }
                prepared.append((item, iv))
            return prepared

        prepared_calls = _prepare_side(calls_raw, "call")
        prepared_puts = _prepare_side(puts_raw, "put")

        if spot_val is not None:
            batch_targets: List[Dict[str, Any]] = []
            batch_spots: List[float] = []
            batch_strikes: List[float] = []
            batch_ttes: List[float] = []
            batch_rates: List[float] = []
            batch_divs: List[float] = []
            batch_sigmas: List[float] = []
            batch_is_calls: List[bool] = []
            fallback_targets: List[Tuple[Dict[str, Any], float]] = []

            for item, iv in prepared_calls + prepared_puts:
                if iv is None or iv < 0.0:
                    continue
                if _is_rust_bsm_safe(spot_val, tte, iv):
                    batch_targets.append(item)
                    batch_spots.append(spot_val)
                    batch_strikes.append(item["strike"])
                    batch_ttes.append(tte)
                    batch_rates.append(r)
                    batch_divs.append(0.0)
                    batch_sigmas.append(iv)
                    batch_is_calls.append(item["option_type"] == "call")
                else:
                    fallback_targets.append((item, iv))

            batch_res = _try_rust_option_chain_greeks_batch(
                batch_spots,
                batch_strikes,
                batch_ttes,
                batch_rates,
                batch_divs,
                batch_sigmas,
                batch_is_calls,
            )
            if batch_res is not None:
                for item, bs in zip(batch_targets, batch_res):
                    item["theoretical_price"] = round(bs["price"], 6)
                    item["delta"] = round(bs["delta"], 6)
                    item["gamma"] = round(bs["gamma"], 8)
                    item["vega"] = round(bs["vega"], 6)
                    item["theta"] = round(bs["theta"], 6)
                    item["rho"] = round(bs["rho"], 6)
            else:
                for item, iv in zip(batch_targets, batch_sigmas):
                    fallback_targets.append((item, iv))

            for item, iv in fallback_targets:
                bs = _bs_price_greeks_python(
                    spot=spot_val,
                    strike=item["strike"],
                    time_to_expiry=tte,
                    risk_free_rate=r,
                    volatility=iv,
                    option_type=item["option_type"],
                    dividend_yield=0.0,
                )
                item["theoretical_price"] = round(bs["price"], 6)
                item["delta"] = round(bs["delta"], 6)
                item["gamma"] = round(bs["gamma"], 8)
                item["vega"] = round(bs["vega"], 6)
                item["theta"] = round(bs["theta"], 6)
                item["rho"] = round(bs["rho"], 6)

        calls = [item for item, _ in prepared_calls]
        puts = [item for item, _ in prepared_puts]
        calls.sort(key=lambda item: item["strike"])
        puts.sort(key=lambda item: item["strike"])

        total_call_oi = sum(c["open_interest"] for c in calls)
        total_put_oi = sum(p["open_interest"] for p in puts)
        total_call_vol = sum(c["volume"] for c in calls)
        total_put_vol = sum(p["volume"] for p in puts)

        pcr_oi = round(total_put_oi / total_call_oi, 6) if total_call_oi > 0.0 else None
        pcr_volume = round(total_put_vol / total_call_vol, 6) if total_call_vol > 0.0 else None
        max_pain = cls.compute_max_pain(calls, puts)

        return {
            "status": "ok" if (calls or puts) else "unavailable",
            "symbol": clean_sym,
            "source": source,
            "spot": spot_val,
            "expiry": expiry,
            "expiries": list(expiries) if expiries else ([expiry] if expiry else []),
            "risk_free_rate": r,
            "time_to_expiry_years": round(tte, 6),
            "total_call_oi": total_call_oi,
            "total_put_oi": total_put_oi,
            "total_call_volume": total_call_vol,
            "total_put_volume": total_put_vol,
            "pcr_oi": pcr_oi,
            "pcr_volume": pcr_volume,
            "max_pain_strike": max_pain,
            "calls": calls,
            "puts": puts,
        }

    @classmethod
    def _fetch_bfinance_chain_sync(
        cls, symbol: str, expiry: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        try:
            import bfinance as bf  # type: ignore[import-not-found]
        except Exception:
            return None

        try:
            ticker = bf.Ticker(symbol)
            expiries = list(getattr(ticker, "options", []) or [])
            chosen_expiry = expiry or (expiries[0] if expiries else None)
            chain = ticker.option_chain(chosen_expiry) if chosen_expiry else ticker.option_chain()
        except Exception as exc:
            logger.debug("bfinance option_chain fetch failed for %s: %s", symbol, exc)
            return None

        if chain is None:
            return None

        calls_df = getattr(chain, "calls", None)
        puts_df = getattr(chain, "puts", None)
        calls_raw = calls_df.to_dict(orient="records") if hasattr(calls_df, "to_dict") else list(calls_df or [])
        puts_raw = puts_df.to_dict(orient="records") if hasattr(puts_df, "to_dict") else list(puts_df or [])

        spot = _safe_float(getattr(chain, "underlying_price", None))
        if spot is None:
            try:
                fi = getattr(ticker, "fast_info", None)
                if isinstance(fi, dict):
                    spot = _safe_float(fi.get("last_price") or fi.get("lastPrice"))
                elif fi is not None:
                    spot = _safe_float(getattr(fi, "last_price", None))
            except Exception:
                spot = None

        return {
            "spot": spot,
            "expiry": chosen_expiry or getattr(chain, "expiry", None),
            "expiries": expiries,
            "calls": calls_raw,
            "puts": puts_raw,
            "source": "bfinance",
        }

    @classmethod
    async def get_option_chain(
        cls,
        symbol: str,
        expiry: Optional[str] = None,
        risk_free_rate: float = _DEFAULT_RISK_FREE_RATE,
    ) -> Dict[str, Any]:
        """Retrieve and enrich option chain via bfinance or LakeClient fallback."""
        clean_sym = _clean_symbol(symbol)
        r = _require_finite("risk_free_rate", risk_free_rate)
        _validate_bsm_bounds(0.0, r, 0.0)

        generation = get_cache_generation()
        bf_fetch_id = id(getattr(cls._fetch_bfinance_chain_sync, "__func__", cls._fetch_bfinance_chain_sync))
        gw_fetch_id = id(
            getattr(
                MarketDataGateway.get_derivatives_summary,
                "__func__",
                MarketDataGateway.get_derivatives_summary,
            )
        )
        cache_key = (clean_sym, str(expiry or ""), round(r, 8), bf_fetch_id, gw_fetch_id)
        cached = cls._chain_cache_get(cache_key, generation)
        if cached is not None:
            return cached

        raw = await asyncio.to_thread(cls._fetch_bfinance_chain_sync, clean_sym, expiry)
        if raw and (raw.get("calls") or raw.get("puts")):
            result = cls.enrich_option_chain(
                symbol=clean_sym,
                spot=raw.get("spot"),
                calls_raw=raw.get("calls", []),
                puts_raw=raw.get("puts", []),
                expiry=raw.get("expiry"),
                expiries=raw.get("expiries"),
                risk_free_rate=r,
                source=raw.get("source", "bfinance"),
            )
            cls._chain_cache_set(
                cache_key, generation, result, ttl_seconds=cls._CHAIN_CACHE_TTL_POPULATED
            )
            return result

        # Fallback to LakeClient derivatives summary if available
        try:
            summary = await MarketDataGateway.get_derivatives_summary(symbol=clean_sym)
            rows = summary.get("option_chain") or []
            if rows:
                expiries = summary.get("expiries") or []
                target_exp = expiry or (expiries[0] if expiries else None)
                calls_raw: List[Dict[str, Any]] = []
                puts_raw: List[Dict[str, Any]] = []
                spot: Optional[float] = None
                for row in rows:
                    if target_exp and row.get("expiry") and str(row.get("expiry")) != str(target_exp):
                        continue
                    if spot is None:
                        spot = _safe_float(row.get("underlying") or row.get("spot"))
                    otype = str(row.get("option_type") or row.get("type") or "").upper()
                    mapped = {
                        "strike": row.get("strike"),
                        "last_price": row.get("close") or row.get("last_price") or row.get("ltp"),
                        "open_interest": row.get("open_interest") or row.get("oi") or 0.0,
                        "volume": row.get("volume") or row.get("contracts") or 0.0,
                        "implied_volatility": row.get("iv") or row.get("implied_volatility"),
                    }
                    if otype in ("CE", "C", "CALL"):
                        calls_raw.append(mapped)
                    elif otype in ("PE", "P", "PUT"):
                        puts_raw.append(mapped)
                if calls_raw or puts_raw:
                    if spot is None:
                        spot = _safe_float(summary.get("spot"))
                    if spot is None:
                        fut_rows = summary.get("futures") or []
                        if fut_rows:
                            spot = _safe_float(fut_rows[-1].get("close"))
                    result = cls.enrich_option_chain(
                        symbol=clean_sym,
                        spot=spot,
                        calls_raw=calls_raw,
                        puts_raw=puts_raw,
                        expiry=target_exp,
                        expiries=expiries,
                        risk_free_rate=r,
                        source="lake",
                    )
                    cls._chain_cache_set(
                        cache_key, generation, result, ttl_seconds=cls._CHAIN_CACHE_TTL_POPULATED
                    )
                    return result
        except Exception as exc:
            logger.debug("Lake derivatives fallback failed for %s: %s", clean_sym, exc)

        unavailable = {
            "status": "unavailable",
            "reason": f"Option chain data unavailable for {clean_sym}",
            "symbol": clean_sym,
            "source": None,
            "spot": None,
            "expiry": expiry,
            "expiries": [],
            "risk_free_rate": r,
            "time_to_expiry_years": None,
            "total_call_oi": 0.0,
            "total_put_oi": 0.0,
            "total_call_volume": 0.0,
            "total_put_volume": 0.0,
            "pcr_oi": None,
            "pcr_volume": None,
            "max_pain_strike": None,
            "calls": [],
            "puts": [],
        }
        cls._chain_cache_set(
            cache_key, generation, unavailable, ttl_seconds=cls._CHAIN_CACHE_TTL_EMPTY
        )
        return unavailable

    @classmethod
    def calculate_strategy_payoff(
        cls,
        spot: float,
        legs: Sequence[Dict[str, Any]],
        spot_range_pct: float = 0.25,
        points: int = 81,
    ) -> Dict[str, Any]:
        """Compute multi-leg options strategy expiry payoff, net premium, max P&L, and exact breakevens."""
        S = _require_finite("spot", spot)
        if S <= 0.0:
            raise ValueError("spot must be > 0")
        pct = _require_finite("spot_range_pct", spot_range_pct)
        if pct <= 0.0 or pct > 2.0:
            raise ValueError("spot_range_pct must be in (0, 2.0]")
        pts = int(points)
        if pts < 3 or pts > 2001:
            raise ValueError("points must be between 3 and 2001")
        if not legs:
            raise ValueError("At least one strategy leg is required")

        parsed_legs: List[Dict[str, Any]] = []
        for idx, raw_leg in enumerate(legs):
            if not isinstance(raw_leg, dict):
                raise ValueError(f"Leg {idx} must be a mapping")
            opt_type = _normalize_option_type(
                raw_leg.get("option_type") or raw_leg.get("type") or "",
                allow_underlying=True,
            )
            side = _normalize_side(raw_leg.get("side") or raw_leg.get("action") or "long")
            strike = _require_finite(f"legs[{idx}].strike", raw_leg.get("strike", S))
            if strike <= 0.0:
                raise ValueError(f"legs[{idx}].strike must be > 0")
            premium = _require_finite(f"legs[{idx}].premium", raw_leg.get("premium", 0.0))
            if premium < 0.0:
                raise ValueError(f"legs[{idx}].premium must be >= 0")
            qty = _require_finite(f"legs[{idx}].quantity", raw_leg.get("quantity", 1.0))
            if qty <= 0.0:
                raise ValueError(f"legs[{idx}].quantity must be > 0")
            lot_size = _require_finite(f"legs[{idx}].lot_size", raw_leg.get("lot_size", 1.0))
            if lot_size <= 0.0:
                raise ValueError(f"legs[{idx}].lot_size must be > 0")

            parsed_legs.append(
                {
                    "option_type": opt_type,
                    "side": side,
                    "side_label": "long" if side > 0 else "short",
                    "strike": strike,
                    "premium": premium,
                    "quantity": qty,
                    "lot_size": lot_size,
                    "multiplier": qty * lot_size,
                }
            )

        def _payoff_at(s_val: float) -> float:
            total = 0.0
            for leg in parsed_legs:
                m = leg["multiplier"]
                side = leg["side"]
                k = leg["strike"]
                prem = leg["premium"]
                ot = leg["option_type"]
                if ot == "call":
                    intrinsic = max(0.0, s_val - k)
                    total += side * (intrinsic - prem) * m
                elif ot == "put":
                    intrinsic = max(0.0, k - s_val)
                    total += side * (intrinsic - prem) * m
                else:
                    total += side * (s_val - k) * m
            return total

        s_min = max(0.01, S * (1.0 - pct))
        s_max = S * (1.0 + pct)
        step = (s_max - s_min) / (pts - 1)
        spot_grid = [round(s_min + i * step, 6) for i in range(pts)]

        # Optional Rust acceleration hook for payoff curve evaluation
        rust_payoff_fn = getattr(rust_accel, "strategy_payoff_grid", None)
        payoff_curve: Optional[List[float]] = None
        if rust_payoff_fn is not None:
            try:
                option_legs = [
                    (
                        float(leg["strike"]),
                        float(leg["premium"]),
                        float(leg["multiplier"]),
                        leg["option_type"] == "call",
                        leg["side"] > 0,
                    )
                    for leg in parsed_legs
                    if leg["option_type"] in ("call", "put")
                ]
                underlying_legs = [
                    leg for leg in parsed_legs if leg["option_type"] == "underlying"
                ]
                if option_legs:
                    rust_res = rust_payoff_fn(spot_grid, option_legs)
                    raw_curve = (
                        rust_res[0]
                        if isinstance(rust_res, tuple) and len(rust_res) == 4
                        else rust_res
                    )
                else:
                    raw_curve = [0.0] * len(spot_grid)
                if isinstance(raw_curve, (list, tuple)) and len(raw_curve) == len(spot_grid):
                    if all(_safe_float(v) is not None for v in raw_curve):
                        if underlying_legs:
                            payoff_curve = [
                                round(
                                    float(base)
                                    + sum(
                                        leg["side"] * (x - leg["strike"]) * leg["multiplier"]
                                        for leg in underlying_legs
                                    ),
                                    6,
                                )
                                for x, base in zip(spot_grid, raw_curve)
                            ]
                        else:
                            payoff_curve = [round(float(v), 6) for v in raw_curve]
            except Exception:
                payoff_curve = None

        if payoff_curve is None:
            payoff_curve = [round(_payoff_at(x), 6) for x in spot_grid]

        # Net premium: positive = net credit received, negative = net debit paid
        net_premium = sum(
            (-leg["side"]) * leg["premium"] * leg["multiplier"]
            for leg in parsed_legs
            if leg["option_type"] in ("call", "put")
        )

        # Exact piecewise-linear analysis using strike knots + 0.0 + upper ray
        strikes = sorted({leg["strike"] for leg in parsed_legs if leg["option_type"] in ("call", "put")})
        knots = [0.0] + [k for k in strikes if k > 0.0]
        if len(knots) == 1:
            knots.append(S)

        breakevens: List[float] = []

        def _add_be(val: float) -> None:
            if not math.isfinite(val) or val < 0.0:
                return
            rounded = round(val, 6)
            if not any(abs(existing - rounded) <= 1e-4 for existing in breakevens):
                breakevens.append(rounded)

        knot_payoffs = [_payoff_at(x) for x in knots]
        for i in range(len(knots) - 1):
            x0, x1 = knots[i], knots[i + 1]
            y0, y1 = knot_payoffs[i], knot_payoffs[i + 1]
            if abs(y0) <= 1e-9:
                _add_be(x0)
            if abs(y1) <= 1e-9:
                _add_be(x1)
            if (y0 < -1e-9 and y1 > 1e-9) or (y0 > 1e-9 and y1 < -1e-9):
                root = x0 - y0 * (x1 - x0) / (y1 - y0)
                _add_be(root)

        # Upper ray S > knots[-1]
        upper_slope = sum(
            leg["side"] * leg["multiplier"]
            for leg in parsed_legs
            if leg["option_type"] in ("call", "underlying")
        )
        y_last = knot_payoffs[-1]
        if abs(upper_slope) > _EPS:
            if (y_last < -1e-9 and upper_slope > 0.0) or (y_last > 1e-9 and upper_slope < 0.0):
                root = knots[-1] - y_last / upper_slope
                if root > knots[-1]:
                    _add_be(root)
        breakevens.sort()

        all_eval = knot_payoffs + payoff_curve
        max_profit_unlimited = upper_slope > _EPS
        max_loss_unlimited = upper_slope < -_EPS

        max_profit = None if max_profit_unlimited else round(max(all_eval), 6)
        max_loss = None if max_loss_unlimited else round(min(all_eval), 6)

        return {
            "spot": S,
            "spot_range_pct": pct,
            "points": pts,
            "spot_grid": spot_grid,
            "expiry_payoff": payoff_curve,
            "net_premium": round(net_premium, 6),
            "net_premium_type": "credit" if net_premium > _EPS else ("debit" if net_premium < -_EPS else "zero"),
            "max_profit": max_profit,
            "max_loss": max_loss,
            "max_profit_unlimited": max_profit_unlimited,
            "max_loss_unlimited": max_loss_unlimited,
            "grid_max_profit": round(max(payoff_curve), 6),
            "grid_max_loss": round(min(payoff_curve), 6),
            "breakevens": breakevens,
            "legs_count": len(parsed_legs),
        }
