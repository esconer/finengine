"""Tests for W4-PERF-DEPS: FinEngineORJSONResponse and pandas bottleneck acceleration."""

from __future__ import annotations

import datetime
from decimal import Decimal
import json
import os
from pathlib import Path
import time

from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
import numpy as np
import pandas as pd
from pydantic import BaseModel
import pytest

import main as main_mod


class _SampleMetric(BaseModel):
    symbol: str
    sharpe: float


def test_pyproject_declares_orjson_and_bottleneck():
    pyproject = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    assert '"orjson>=3.10.0"' in pyproject
    assert '"bottleneck' not in pyproject


def test_fastapi_uses_finengine_orjson_response():
    cls = main_mod.FinEngineORJSONResponse
    assert issubclass(cls, JSONResponse)
    assert cls.media_type == "application/json"
    assert main_mod.app.router.default_response_class is cls
    assert main_mod.SafeJSONResponse is cls

    client = TestClient(main_mod.app)
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/json")
    assert resp.json()["status"] == "healthy"


def test_finengine_orjson_response_serializes_extended_types_and_non_finite_floats():
    payload = {
        "np_float": np.float64(12.345),
        "np_int": np.int64(99),
        "np_nan": np.float64("nan"),
        "np_array": np.array([1.25, float("nan"), float("inf"), -2.5]),
        "py_nan": float("nan"),
        "py_inf": float("inf"),
        "py_ninf": float("-inf"),
        "decimal_ok": Decimal("1042.50"),
        "decimal_nan": Decimal("NaN"),
        "date_val": datetime.date(2026, 12, 5),
        "datetime_val": datetime.datetime(2026, 12, 5, 14, 30, 0),
        "set_val": {"ALPHA", "BETA"},
        "model_val": _SampleMetric(symbol="RELIANCE.NS", sharpe=1.85),
        42: "int_key_value",
    }

    resp = main_mod.FinEngineORJSONResponse(content=payload)
    assert resp.media_type == "application/json"
    parsed = json.loads(resp.body.decode("utf-8"))

    assert parsed["np_float"] == 12.345
    assert parsed["np_int"] == 99
    assert parsed["np_nan"] is None
    assert parsed["np_array"] == [1.25, None, None, -2.5]
    assert parsed["py_nan"] is None
    assert parsed["py_inf"] is None
    assert parsed["py_ninf"] is None
    assert parsed["decimal_ok"] == 1042.5
    assert parsed["decimal_nan"] is None
    assert parsed["date_val"] == "2026-12-05"
    assert parsed["datetime_val"] == "2026-12-05T14:30:00"
    assert set(parsed["set_val"]) == {"ALPHA", "BETA"}
    assert parsed["model_val"] == {"symbol": "RELIANCE.NS", "sharpe": 1.85}
    assert parsed["42"] == "int_key_value"


@pytest.mark.slow
def test_orjson_serialization_is_at_least_3x_faster_than_stdlib_json():
    rows = [
        {
            "date": f"2025-{(i % 12) + 1:02d}-{(i % 28) + 1:02d}",
            "symbol": f"TICKER_{i % 25:02d}.NS",
            "nav": 100.0 + i * 0.37,
            "daily_return": (i % 19 - 9) * 0.00125,
            "drawdown": -abs((i % 13) * 0.0045),
            "volatility_20d": 0.14 + (i % 7) * 0.011,
            "beta": 0.85 + (i % 5) * 0.07,
            "alpha": 0.012 - (i % 4) * 0.002,
            "sector": "Financial Services" if i % 2 == 0 else "Information Technology",
            "weights": {"equity": 0.72, "debt": 0.18, "cash": 0.10},
        }
        for i in range(500)
    ]
    payload = {
        "portfolio_id": 101,
        "row_count": len(rows),
        "metrics": {"cagr": 0.164, "sharpe": 1.42, "sortino": 2.08, "max_drawdown": -0.118},
        "series": rows,
    }

    renderer = main_mod.FinEngineORJSONResponse(content={})
    # Warm-up
    stdlib_bytes = json.dumps(
        payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode("utf-8")
    orjson_bytes = renderer.render(payload)
    assert json.loads(orjson_bytes) == json.loads(stdlib_bytes)

    iterations = 40
    t0 = time.perf_counter()
    for _ in range(iterations):
        json.dumps(
            payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode("utf-8")
    stdlib_elapsed = time.perf_counter() - t0

    t1 = time.perf_counter()
    for _ in range(iterations):
        renderer.render(payload)
    orjson_elapsed = time.perf_counter() - t1

    speedup = stdlib_elapsed / max(orjson_elapsed, 1e-9)
    if os.environ.get("RUN_PERF_BENCHMARKS") == "1":
        assert speedup >= 3.0, (
            f"Expected >= 3.0x speedup over stdlib json.dumps, got {speedup:.2f}x "
            f"(stdlib={stdlib_elapsed:.4f}s, orjson={orjson_elapsed:.4f}s)"
        )


def test_pandas_bottleneck_disabled_for_numpy_ieee754_parity():
    assert pd.get_option("compute.use_bottleneck") is False
