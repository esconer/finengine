"""End-to-end cross-repo integration & data-accuracy verification:
bfinance-datalake (producer + LakeDoctor + strict release staging)
  -> bfinance v3 (MIT LakeClient + bf.policy + Upstox V3 + Ticker.profile)
    -> finengine (MarketDataGateway + Mutual Funds + Derivatives + FIFO Ledger/XIRR + finengine-core Rust).
"""

from __future__ import annotations

import sys
from datetime import date, timedelta
from pathlib import Path

import bfinance as bf
import httpx
import numpy as np
import pandas as pd
import pytest

from app.services import rust_accel
from main import app


def _ensure_datalake_importable() -> bool:
    dl_src = Path(__file__).resolve().parents[3] / "bfinance-datalake" / "src"
    if dl_src.exists() and str(dl_src) not in sys.path:
        sys.path.insert(0, str(dl_src))
    try:
        import datalake  # noqa: F401
        return True
    except ImportError:
        return False


def _build_contract_v1_lake(lake_dir: Path) -> None:
    """Produce a real Contract v1.0.0 Parquet lake using bfinance-datalake's own storage/sync APIs."""
    from datalake.config import LakeConfig
    from datalake.doctor import LakeDoctor
    from datalake.storage import write_parquet_atomic
    from datalake.sync import build_unified_security_master, prepare_release_staging

    # 1. Security masters + symbol rename (ZOMATO -> ETERNAL)
    write_parquet_atomic(
        pd.DataFrame(
            [
                {"SYMBOL": "ETERNAL", "NAME OF COMPANY": "Eternal Limited", "SERIES": "EQ", "DATE OF LISTING": "2021-07-23", "FACE VALUE": 1.0, "ISIN NUMBER": "INE758T01015"},
                {"SYMBOL": "TCS", "NAME OF COMPANY": "Tata Consultancy Services", "SERIES": "EQ", "DATE OF LISTING": "2004-08-25", "FACE VALUE": 1.0, "ISIN NUMBER": "INE467B01029"},
            ]
        ),
        lake_dir / "universe" / "nse_equity_master.parquet",
    )
    write_parquet_atomic(
        pd.DataFrame([{"OldSymbol": "ZOMATO", "NewSymbol": "ETERNAL", "ChangeDate": "2025-04-09"}]),
        lake_dir / "universe" / "nse_symbol_changes.parquet",
    )

    # 2. Clean NSE equity EOD (healthy VWAP invariant, no unexplained jumps)
    today = date.today()
    dates = [today - timedelta(days=i) for i in range(40, 0, -1) if (today - timedelta(days=i)).weekday() < 5]
    eq_rows = []
    for i, d in enumerate(dates):
        p = 3500.0 + i * 5.0
        eq_rows.append(
            {
                "Date": pd.Timestamp(d),
                "Symbol": "TCS",
                "Series": "EQ",
                "ISIN": "INE467B01029",
                "Open": p - 5.0,
                "High": p + 10.0,
                "Low": p - 10.0,
                "Close": p,
                "PrevClose": p - 5.0 if i > 0 else p,
                "Volume": 10000,
                "TurnoverValue": p * 10000.0,
                "DeliverableQty": 6000,
                "DeliveryPct": 60.0,
            }
        )
    write_parquet_atomic(pd.DataFrame(eq_rows), lake_dir / "equities" / f"nse_cm_{today.year}.parquet")

    # 3. Indices (NIFTY 50 TRI + NIFTY 1D RATE) including a Saturday Muhurat row to test weekend filtering
    sat = today - timedelta(days=(today.weekday() - 5) % 7)
    idx_rows = [
        {"IndexName": "NIFTY 50", "Date": pd.Timestamp(d), "Close": 24000.0 + i * 10.0, "TRI": 35000.0 + i * 15.0}
        for i, d in enumerate(dates)
    ]
    idx_rows.append({"IndexName": "NIFTY 50", "Date": pd.Timestamp(sat), "Close": 24999.0, "TRI": 36000.0})
    write_parquet_atomic(pd.DataFrame(idx_rows), lake_dir / "indices" / "nifty_30y_ohlc_tri_pe.parquet")

    # 4. AMFI Mutual Fund NAV history (25+ sessions for real vol & drawdown metrics)
    mf_rows = [
        {
            "Date": pd.Timestamp(d),
            "SchemeCode": "122639",
            "SchemeName": "Parag Parikh Flexi Cap Fund - Direct Plan - Growth",
            "AMC": "PPFAS Mutual Fund",
            "Category": "Equity Scheme - Flexi Cap Fund",
            "NAV": 75.0 + i * 0.4 + ((-1) ** i) * 0.15,
        }
        for i, d in enumerate(dates)
    ]
    write_parquet_atomic(pd.DataFrame(mf_rows), lake_dir / "mutual_funds" / f"amfi_nav_{today.year}.parquet")

    # 5. Derivatives: NSE F&O option chain + futures + ban list + participant OI
    exp = today + timedelta(days=20)
    fo_rows = [
        {"Date": pd.Timestamp(dates[-1]), "Symbol": "NIFTY", "OptionType": "CE", "StrikePrice": 24000.0, "ExpiryDate": pd.Timestamp(exp), "Close": 450.0, "OpenInterest": 100000.0, "Volume": 50000.0},
        {"Date": pd.Timestamp(dates[-1]), "Symbol": "NIFTY", "OptionType": "PE", "StrikePrice": 24000.0, "ExpiryDate": pd.Timestamp(exp), "Close": 320.0, "OpenInterest": 150000.0, "Volume": 60000.0},
        {"Date": pd.Timestamp(dates[-1]), "Symbol": "NIFTY", "OptionType": "CE", "StrikePrice": 24500.0, "ExpiryDate": pd.Timestamp(exp), "Close": 180.0, "OpenInterest": 200000.0, "Volume": 70000.0},
        {"Date": pd.Timestamp(dates[-1]), "Symbol": "NIFTY", "OptionType": "PE", "StrikePrice": 24500.0, "ExpiryDate": pd.Timestamp(exp), "Close": 510.0, "OpenInterest": 90000.0, "Volume": 40000.0},
        {"Date": pd.Timestamp(dates[-2]), "Symbol": "NIFTY", "OptionType": "XX", "StrikePrice": 0.0, "ExpiryDate": pd.Timestamp(exp), "Close": 24310.0, "OpenInterest": 500000.0, "Volume": 120000.0},
        {"Date": pd.Timestamp(dates[-1]), "Symbol": "NIFTY", "OptionType": "XX", "StrikePrice": 0.0, "ExpiryDate": pd.Timestamp(exp), "Close": 24420.0, "OpenInterest": 520000.0, "Volume": 130000.0},
    ]
    write_parquet_atomic(pd.DataFrame(fo_rows), lake_dir / "derivatives" / f"nse_fo_{today.year}.parquet")
    write_parquet_atomic(pd.DataFrame([{"Date": pd.Timestamp(dates[-1]), "Symbol": "RBLBANK"}]), lake_dir / "derivatives" / "fo_ban_list.parquet")
    write_parquet_atomic(
        pd.DataFrame(
            [
                {"Date": pd.Timestamp(dates[-1]), "Client Type": "FII", "FutureIndexLong": 85000.0, "FutureIndexShort": 60000.0},
                {"Date": pd.Timestamp(dates[-1]), "Client Type": "DII", "FutureIndexLong": 40000.0, "FutureIndexShort": 30000.0},
            ]
        ),
        lake_dir / "flows" / f"fao_participant_oi_{today.year}.parquet",
    )

    # 6. Run bfinance-datalake producer quality gate + strict staging
    build_unified_security_master(lake_dir)
    q_rep = LakeDoctor(LakeConfig(root_dir=lake_dir)).audit_data_quality()
    assert q_rep["vwap_unit_anomalies"] == 0
    assert q_rep["likely_missing_actions"] == 0
    staging = lake_dir.parent / "staging"
    manifest = prepare_release_staging(lake_dir, staging, strict=True)
    assert manifest["contract_version"] == "1.0.0"
    assert (lake_dir / "manifest.json").exists() or (staging / "manifest.json").exists()


@pytest.mark.asyncio
async def test_full_three_repo_e2e_accuracy(tmp_path: Path) -> None:
    if not _ensure_datalake_importable():
        pytest.skip("bfinance-datalake repo not present alongside finengine")

    lake_dir = tmp_path / "lake"
    _build_contract_v1_lake(lake_dir)

    # Configure bfinance v3 strictly offline against the produced Lake
    bf.configure(lake_dir=lake_dir, lake_url=None, policy="lake_only")
    try:
        from bfinance.lake.client import default_lake

        lake = default_lake()
        # Verify bfinance v3 cherry-picks directly against datalake output
        assert lake.resolve("ZOMATO").symbol == "ETERNAL"
        tdays = lake.trading_days()
        assert all(d.weekday() < 5 for d in tdays)
        assert len(lake.trading_days(include_weekends=True)) == len(tdays) + 1

        # Verify compiled Rust finengine-core is active & exact
        assert rust_accel.is_rust_available() is True
        xirr_val = rust_accel.compute_xirr([-1000.0, 1100.0], [0.0, 365.0])
        assert xirr_val is not None and abs(xirr_val - 0.10) < 1e-12

        # Exercise live FinEngine FastAPI endpoints over ASGI
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Lake health endpoint
            r_health = await client.get("/api/v1/data/lake/health")
            assert r_health.status_code == 200
            h_body = r_health.json()
            assert h_body["data_status"] == "available"
            assert h_body["has_local"] is True
            assert h_body["policy"] == "lake_only"
            assert h_body["parquet_files"] >= 6

            # 2. Mutual Funds search & detail
            r_mfs = await client.get("/api/v1/mutual-funds/search", params={"q": "Parag"})
            assert r_mfs.status_code == 200
            mfs = r_mfs.json()
            assert mfs["data_status"] == "available"
            assert mfs["count"] == 1
            assert mfs["schemes"][0]["scheme_code"] == "122639"

            r_mfd = await client.get("/api/v1/mutual-funds/122639", params={"days": 365})
            assert r_mfd.status_code == 200
            mfd = r_mfd.json()
            assert mfd["data_status"] == "available"
            assert mfd["return_1y_pct"] is None  # only 25 sessions (< 1Y) -> must not fabricate 1Y return
            assert mfd["annualized_vol_pct"] is not None and mfd["annualized_vol_pct"] > 0
            assert mfd["max_drawdown_pct"] is not None and mfd["max_drawdown_pct"] <= 0
            assert len(mfd["history"]) >= 20

            # 3. Derivatives & F&O summary (PCR = 240k / 300k = 0.8)
            r_drv = await client.get("/api/v1/derivatives/summary", params={"symbol": "NIFTY"})
            assert r_drv.status_code == 200
            drv = r_drv.json()
            assert drv["data_status"] == "available"
            assert drv["total_call_oi"] == 300000.0
            assert drv["total_put_oi"] == 240000.0
            assert abs(drv["pcr_oi"] - 0.8) < 1e-4
            assert drv["max_pain_strike"] in (24000.0, 24500.0)
            assert "RBLBANK" in drv["fo_ban_list"]
            assert len(drv["futures"]) == 2
            assert len(drv["participant_oi"]) == 2
            fii_row = next(x for x in drv["participant_oi"] if x["client_type"] == "FII")
            assert fii_row["net_idx_fut"] == 25000.0
    finally:
        bf.reset_config()
