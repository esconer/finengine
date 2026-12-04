"""Adversarial regression tests for FINAL-BUG-HUNT across core services.

Covers:
1. tradebook_importer.py: csv.Error handling (>131KB fields, NUL bytes, malformed quotes)
   and strict finite positive quantity/price & non-negative fees checks.
2. derivatives_service.py: subnormal sigma*sqrt(T) underflow, extreme T (>100y),
   extreme |r|/|q| (>10.0), discount-factor overflow, and tiny-T IV solver safety.
3. ledger_service.py: retroactive DEMERGER with post-effective_date partial/full sells
   and splits, plus exact cost-basis conservation without rounding drift.
4. filings_alerts_service.py: RELIANCE <-> RELIANCE.NS/.BO ticker normalization in
   evaluate_rules(), NaN/Inf metric rejection across all rule types, and zero leaked
   SQLite connection handles.
"""

from __future__ import annotations

import csv
import json
import math
import sqlite3
from typing import AsyncGenerator, List

import pytest
import pytest_asyncio
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.db.database import Base
from app.services.derivatives_service import (
    DerivativesService,
    _bs_price_greeks_python,
    _implied_volatility_python,
    _norm_pdf,
)
from app.services.filings_alerts_service import (
    FilingsAlertsService,
    _check_rule_condition,
)
from app.services.ledger_service import (
    apply_corporate_action,
    get_realized_gains,
    get_tax_lots,
    record_transaction,
)
from app.services.tradebook_importer import (
    import_tradebook_csv,
    parse_tradebook_csv,
)


@pytest_asyncio.fixture
async def ledger_db() -> AsyncGenerator[AsyncSession, None]:
    """Isolated async SQLite in-memory database with FK enforcement enabled."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        echo=False,
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine.sync_engine, "connect")
    def _enable_fk(dbapi_connection, _connection_record):
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with session_factory() as session:
        yield session

    await engine.dispose()


# ---------------------------------------------------------------------------
# 1. tradebook_importer.py — csv.Error & strict numeric validation
# ---------------------------------------------------------------------------


def test_tradebook_importer_handles_oversized_field_csv_error():
    oversized = "X" * (csv.field_size_limit() + 1024)
    csv_text = (
        "date,ticker,side,quantity,price,fees,currency,notes\n"
        "2024-01-10,RELIANCE,BUY,10,2500.0,10.0,INR,valid row\n"
        f"2024-01-11,TCS,BUY,5,3900.0,5.0,INR,{oversized}\n"
    )
    res = parse_tradebook_csv(csv_text)
    assert res["format"] == "generic"
    assert res["parsed_count"] == 1
    assert res["rows"][0]["ticker"] == "RELIANCE.NS"
    assert len(res["errors"]) == 1
    assert res["errors"][0]["row"] == 3
    assert "CSV parse error" in res["errors"][0]["error"]


def test_tradebook_importer_handles_nul_bytes_in_header_and_body():
    nul_header = "date,tic\x00ker,side,quantity,price\n2024-01-10,RELIANCE,BUY,10,2500\n"
    res_hdr = parse_tradebook_csv(nul_header)
    assert res_hdr["parsed_count"] == 0
    assert len(res_hdr["errors"]) == 1
    assert res_hdr["errors"][0]["row"] == 1
    assert "CSV parse error" in res_hdr["errors"][0]["error"]

    nul_body = (
        "date,ticker,side,quantity,price,fees,currency\n"
        "2024-01-10,INFY,BUY,10,1500.0,5.0,INR\n"
        "2024-01-11,TC\x00S,BUY,5,3900.0,5.0,INR\n"
    )
    res_body = parse_tradebook_csv(nul_body)
    assert res_body["parsed_count"] == 1
    assert len(res_body["errors"]) == 1
    assert res_body["errors"][0]["row"] == 3
    assert "CSV parse error" in res_body["errors"][0]["error"]


@pytest.mark.asyncio
async def test_tradebook_importer_handles_malformed_quotes_without_crash(ledger_db: AsyncSession):
    malformed = (
        "date,ticker,side,quantity,price,fees,currency\n"
        "2024-01-10,INFY,BUY,10,1500.0,5.0,INR\n"
        '2024-01-11,"RELIANCE"BROKEN,BUY,5,2500.0,5.0,INR\n'
    )
    parsed = parse_tradebook_csv(malformed)
    assert parsed["parsed_count"] == 1
    assert len(parsed["errors"]) == 1
    assert "CSV parse error" in parsed["errors"][0]["error"]

    imported = await import_tradebook_csv(ledger_db, "p1", malformed)
    assert imported["imported_count"] == 1
    assert imported["error_count"] == 1


def test_tradebook_importer_strict_finite_positive_and_non_negative_checks():
    bad_rows = (
        "date,ticker,side,quantity,price,fees,taxes,currency\n"
        "2024-01-10,INFY,BUY,0,1500.0,0.0,0.0,INR\n"
        "2024-01-11,INFY,BUY,-5,1500.0,0.0,0.0,INR\n"
        "2024-01-12,INFY,BUY,nan,1500.0,0.0,0.0,INR\n"
        "2024-01-13,INFY,BUY,inf,1500.0,0.0,0.0,INR\n"
        "2024-01-14,INFY,BUY,5,0,0.0,0.0,INR\n"
        "2024-01-15,INFY,BUY,5,-100,0.0,0.0,INR\n"
        "2024-01-16,INFY,BUY,5,inf,0.0,0.0,INR\n"
        "2024-01-17,INFY,BUY,5,1500.0,-0.01,0.0,INR\n"
        "2024-01-18,INFY,BUY,5,1500.0,nan,0.0,INR\n"
        "2024-01-19,INFY,BUY,5,1500.0,0.0,-1.0,INR\n"
        "2024-01-20,INFY,BUY,5,1500.0,-0.0,0.0,INR\n"
    )
    res = parse_tradebook_csv(bad_rows)
    assert res["parsed_count"] == 1
    assert len(res["errors"]) == 10
    # -0.0 fee normalized cleanly to +0.0
    assert res["rows"][0]["fees"] == 0.0
    assert not math.copysign(1.0, res["rows"][0]["fees"]) < 0


# ---------------------------------------------------------------------------
# 2. derivatives_service.py — underflow, extreme T / rate, overflow guards
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "spot,strike,T,sigma,opt",
    [
        (100.0, 100.0, 1e-200, 1e-200, "call"),
        (105.0, 100.0, 1e-200, 1e-200, "call"),
        (95.0, 100.0, 1e-200, 1e-200, "put"),
        (100.0, 100.0, 1e-250, 1e-200, "call"),
        (100.0, 100.0, 1e-300, 1e-300, "put"),
        (1e-10, 1e-10, 1e-200, 1e-200, "call"),
    ],
)
def test_bsm_subnormal_sigma_sqrt_t_never_raises_zero_division(
    spot: float, strike: float, T: float, sigma: float, opt: str
):
    py_res = _bs_price_greeks_python(spot, strike, T, 0.065, sigma, opt)
    assert all(math.isfinite(v) for v in py_res.values())
    assert py_res["gamma"] == 0.0
    assert py_res["vega"] == 0.0

    svc_res = DerivativesService.bs_price_greeks(spot, strike, T, 0.065, sigma, opt)
    for k in ("price", "delta", "gamma", "vega", "theta", "rho"):
        assert math.isfinite(svc_res[k])


def test_bsm_and_iv_reject_extreme_time_rate_and_exp_overflow():
    # Extreme time_to_expiry > 100 years
    for bad_t in (100.01, 500.0, 1e6):
        with pytest.raises(ValueError):
            _bs_price_greeks_python(100.0, 100.0, bad_t, 0.05, 0.2, "call")
        with pytest.raises(ValueError):
            DerivativesService.bs_price_greeks(100.0, 100.0, bad_t, 0.05, 0.2, "call")
        with pytest.raises(ValueError):
            _implied_volatility_python(10.0, 100.0, 100.0, bad_t, 0.05, "call")
        with pytest.raises(ValueError):
            DerivativesService.implied_volatility(10.0, 100.0, 100.0, bad_t, 0.05, "call")

    # Extreme |r| > 10.0 or |q| > 10.0
    for bad_r in (10.01, -10.01, 50.0, -50.0):
        with pytest.raises(ValueError):
            _bs_price_greeks_python(100.0, 100.0, 1.0, bad_r, 0.2, "call")
        with pytest.raises(ValueError):
            DerivativesService.bs_price_greeks(100.0, 100.0, 1.0, bad_r, 0.2, "call")
        with pytest.raises(ValueError):
            DerivativesService.bs_price_greeks(100.0, 100.0, 1.0, 0.05, 0.2, "call", dividend_yield=bad_r)
        with pytest.raises(ValueError):
            DerivativesService.implied_volatility(10.0, 100.0, 100.0, 1.0, bad_r, "call")

    # Discount factor exp(-r * T) overflow within |r| <= 10, T <= 100 (e.g. r=-10, T=100 -> exp(1000))
    with pytest.raises(ValueError):
        _bs_price_greeks_python(100.0, 100.0, 100.0, -10.0, 0.2, "call")
    with pytest.raises(ValueError):
        DerivativesService.bs_price_greeks(100.0, 100.0, 100.0, -10.0, 0.2, "call")
    with pytest.raises(ValueError):
        _implied_volatility_python(10.0, 100.0, 100.0, 100.0, -10.0, "call")

    # Large positive r=10, T=100 underflows exp(-1000) cleanly to 0.0 without OverflowError
    res_pos = DerivativesService.bs_price_greeks(100.0, 100.0, 100.0, 10.0, 0.2, "call")
    assert all(math.isfinite(res_pos[k]) for k in ("price", "delta", "gamma", "vega", "theta", "rho"))

    # Tiny positive T in IV solver returns None cleanly (no ZeroDivisionError / OverflowError)
    assert _implied_volatility_python(1.0, 100.0, 100.0, 1e-200, 0.065, "call") is None
    assert DerivativesService.implied_volatility(1.0, 100.0, 100.0, 1e-200, 0.065, "call") is None

    # _norm_pdf never overflows on extreme inputs
    assert _norm_pdf(1e200) == 0.0
    assert _norm_pdf(-1e200) == 0.0
    assert _norm_pdf(float("inf")) == 0.0
    assert _norm_pdf(float("nan")) == 0.0


# ---------------------------------------------------------------------------
# 3. ledger_service.py — retroactive DEMERGER with post-effective sells & drift
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_demerger_with_partial_sell_after_effective_date_conserves_cost_basis(
    ledger_db: AsyncSession,
):
    # Buy 100 RELIANCE.NS @ 2500 + 100 fees on 2023-01-10 (total net cost = 250,100)
    await record_transaction(
        ledger_db,
        {
            "ticker": "RELIANCE.NS",
            "txn_type": "BUY",
            "trade_date": "2023-01-10",
            "quantity": 100,
            "price": 2500.0,
            "fees": 100.0,
            "currency": "INR",
        },
    )
    # Partial SELL of 40 shares AFTER demerger effective_date (2023-09-15 > 2023-07-20)
    await record_transaction(
        ledger_db,
        {
            "ticker": "RELIANCE.NS",
            "txn_type": "SELL",
            "trade_date": "2023-09-15",
            "quantity": 40,
            "price": 2600.0,
            "fees": 40.0,
            "currency": "INR",
        },
    )

    # Now record retroactive DEMERGER effective 2023-07-20 (1:1 JIOFIN.NS, 4.68% cost alloc)
    res = await apply_corporate_action(
        ledger_db,
        portfolio_id="default",
        ticker="RELIANCE.NS",
        action_type="DEMERGER",
        ratio=1.0,
        effective_date="2023-07-20",
        cost_allocation_pct=4.68,
        demerged_ticker="JIOFIN.NS",
    )

    # Holder owned ALL 100 shares on 2023-07-20, so must receive 100 JIOFIN.NS (not 60!)
    assert len(res["demerged_lots"]) == 1
    dem_lot = res["demerged_lots"][0]
    assert dem_lot["remaining_quantity"] == pytest.approx(100.0)
    assert dem_lot["acquired_date"].startswith("2023-01-10")

    # Parent remaining lot has 60 shares at reduced cost 2500 * (1 - 0.0468) = 2383.0
    assert len(res["parent_lots"]) == 1
    par_lot = res["parent_lots"][0]
    assert par_lot["remaining_quantity"] == pytest.approx(60.0)
    assert par_lot["unit_cost"] == pytest.approx(2500.0 * 0.9532, rel=1e-12)

    # Post-demerger disposal of 40 shares must use the post-demerger cost basis 2383.0
    gains = await get_realized_gains(ledger_db, ticker="RELIANCE.NS")
    assert len(gains["disposals"]) == 1
    disp = gains["disposals"][0]
    assert disp["quantity_disposed"] == pytest.approx(40.0)
    assert disp["cost_basis_unit"] == pytest.approx(2500.0 * 0.9532, rel=1e-12)

    # Strict gross and net cost-basis conservation across remaining + disposed + demerged
    parent_rem_gross = par_lot["remaining_quantity"] * par_lot["unit_cost"]
    parent_disp_gross = disp["quantity_disposed"] * disp["cost_basis_unit"]
    dem_gross = dem_lot["remaining_quantity"] * dem_lot["unit_cost"]
    assert parent_rem_gross + parent_disp_gross + dem_gross == pytest.approx(250_000.0, abs=1e-9)

    parent_rem_net = par_lot["remaining_quantity"] * par_lot["unit_cost_net"]
    # disposed net buy cost = disposed gross + buy-side fee portion (allocated_fees - sell fees 40.0)
    parent_disp_net = parent_disp_gross + (disp["allocated_fees"] - 40.0)
    dem_net = dem_lot["remaining_quantity"] * dem_lot["unit_cost_net"]
    assert parent_rem_net + parent_disp_net + dem_net == pytest.approx(250_100.0, abs=1e-9)


@pytest.mark.asyncio
async def test_demerger_after_full_sell_and_post_effective_split_and_fractional_ratio(
    ledger_db: AsyncSession,
):
    # Buy 100 @ 1000 on 2023-01-01
    await record_transaction(
        ledger_db,
        {
            "ticker": "ITC.NS",
            "txn_type": "BUY",
            "trade_date": "2023-01-01",
            "quantity": 100,
            "price": 1000.0,
            "fees": 30.0,
            "currency": "INR",
        },
    )
    # Sell 10 BEFORE demerger (2023-03-01) -> 90 shares open on effective_date 2023-06-01
    await record_transaction(
        ledger_db,
        {
            "ticker": "ITC.NS",
            "txn_type": "SELL",
            "trade_date": "2023-03-01",
            "quantity": 10,
            "price": 1100.0,
            "currency": "INR",
        },
    )
    # Sell remaining 90 AFTER demerger (2023-09-01) -> lot is CLOSED before demerger is applied
    await record_transaction(
        ledger_db,
        {
            "ticker": "ITC.NS",
            "txn_type": "SELL",
            "trade_date": "2023-09-01",
            "quantity": 90,
            "price": 1200.0,
            "currency": "INR",
        },
    )

    # Apply retroactive DEMERGER with non-terminating ratio (1/3) and alloc (33.333333333333336%)
    ratio = 1.0 / 3.0
    alloc_pct = 100.0 / 3.0
    res = await apply_corporate_action(
        ledger_db,
        portfolio_id="default",
        ticker="ITC.NS",
        action_type="DEMERGER",
        ratio=ratio,
        effective_date="2023-06-01",
        cost_allocation_pct=alloc_pct,
        demerged_ticker="ITCHOTELS.NS",
    )

    # 90 shares open on 2023-06-01 * (1/3) = 30 demerged shares
    dem_lots = await get_tax_lots(ledger_db, ticker="ITCHOTELS.NS")
    assert len(dem_lots) == 1
    assert dem_lots[0]["remaining_quantity"] == pytest.approx(30.0, abs=1e-9)

    gains = await get_realized_gains(ledger_db, ticker="ITC.NS")
    assert len(gains["disposals"]) == 2
    pre_disp, post_disp = gains["disposals"]
    # Pre-demerger disposal keeps original cost 1000.0
    assert pre_disp["cost_basis_unit"] == pytest.approx(1000.0, abs=1e-9)
    # Post-demerger disposal gets adjusted cost 1000 * (2/3)
    assert post_disp["cost_basis_unit"] == pytest.approx(1000.0 * (2.0 / 3.0), abs=1e-9)

    # Strict cost-basis conservation for the 90 shares present at demerger (gross = 90,000, net = 90,027)
    post_gross = post_disp["quantity_disposed"] * post_disp["cost_basis_unit"]
    dem_gross = dem_lots[0]["remaining_quantity"] * dem_lots[0]["unit_cost"]
    assert post_gross + dem_gross == pytest.approx(90_000.0, abs=1e-9)

    post_net = post_gross + post_disp["allocated_fees"]
    dem_net = dem_lots[0]["remaining_quantity"] * dem_lots[0]["unit_cost_net"]
    assert post_net + dem_net == pytest.approx(90_027.0, abs=1e-9)
    assert res["demerged_lots"][0]["remaining_quantity"] == pytest.approx(30.0, abs=1e-9)


# ---------------------------------------------------------------------------
# 4. filings_alerts_service.py — ticker normalization, NaN/Inf, zero leaked handles
# ---------------------------------------------------------------------------


def test_alert_rules_ticker_normalization_reliance_vs_ns_and_bo(tmp_path):
    svc = FilingsAlertsService(db_path=tmp_path / "norm_alerts.db", bfinance_loader=lambda: None)

    r_bare = svc.create_rule(ticker="RELIANCE", rule_type="price_above", threshold=2900.0)
    r_ns = svc.create_rule(ticker="TCS.NS", rule_type="price_below", threshold=4000.0)
    r_bo_only = svc.create_rule(ticker="INFY.NS", rule_type="price_above", threshold=1000.0)

    report = svc.evaluate_rules(
        metrics_by_ticker={
            "reliance.ns": {"price": 3050.0},
            "tcs": {"price": 3850.0},
            "INFY.BO": {"price": 1500.0},
        }
    )

    by_id = {item["rule_id"]: item for item in report["results"]}
    # Bare rule RELIANCE matched RELIANCE.NS
    assert by_id[r_bare["id"]]["triggered"] is True
    assert by_id[r_bare["id"]]["value"] == pytest.approx(3050.0)
    # Suffixed rule TCS.NS matched bare TCS
    assert by_id[r_ns["id"]]["triggered"] is True
    assert by_id[r_ns["id"]]["value"] == pytest.approx(3850.0)
    # INFY.NS must NOT cross-match conflicting exchange INFY.BO
    assert by_id[r_bo_only["id"]]["triggered"] is False
    assert by_id[r_bo_only["id"]]["status"] == "skipped_missing_metric"

    # Bare rule also matches .BO when .NS is absent
    r_bo_fallback = svc.create_rule(ticker="INFY", rule_type="price_above", threshold=1000.0)
    report2 = svc.evaluate_rules(metrics_by_ticker={"INFY.BO": {"price": 1500.0}})
    by_id2 = {item["rule_id"]: item for item in report2["results"]}
    assert by_id2[r_bo_fallback["id"]]["triggered"] is True


def test_alert_rules_nan_and_inf_never_trigger_across_all_rule_types(tmp_path):
    svc = FilingsAlertsService(db_path=tmp_path / "nan_alerts.db", bfinance_loader=lambda: None)

    svc.create_rule(ticker="RELIANCE", rule_type="price_above", threshold=100.0)
    svc.create_rule(ticker="RELIANCE", rule_type="price_below", threshold=100.0)
    svc.create_rule(ticker="RELIANCE", rule_type="drawdown_pct", threshold=5.0)
    svc.create_rule(ticker="RELIANCE", rule_type="promoter_pledge_gt", threshold=1.0)

    for bad_val in (float("nan"), float("inf"), float("-inf")):
        report = svc.evaluate_rules(
            metrics_by_ticker={
                "RELIANCE.NS": {
                    "price": bad_val,
                    "drawdown_pct": bad_val,
                    "promoter_pledge_pct": bad_val,
                }
            }
        )
        assert report["triggered_count"] == 0
        assert all(r["triggered"] is False for r in report["results"])
        assert all(r["status"] == "skipped_invalid_metric" for r in report["results"])
        json.dumps(report, allow_nan=False)

    # Direct condition guard also rejects NaN/Inf
    for rule_type in ("price_above", "price_below", "drawdown_pct", "promoter_pledge_gt"):
        assert _check_rule_condition(rule_type, float("nan"), 10.0) is False
        assert _check_rule_condition(rule_type, float("inf"), 10.0) is False
        assert _check_rule_condition(rule_type, float("-inf"), 10.0) is False
        assert _check_rule_condition(rule_type, 10.0, float("nan")) is False


def test_filings_alerts_service_closes_all_sqlite_connections(tmp_path):
    opened: List[sqlite3.Connection] = []
    orig_connect = FilingsAlertsService._connect

    def _tracking_connect(self: FilingsAlertsService) -> sqlite3.Connection:
        conn = orig_connect(self)
        opened.append(conn)
        return conn

    svc = FilingsAlertsService(db_path=tmp_path / "handles.db", bfinance_loader=lambda: None)
    svc._connect = _tracking_connect.__get__(svc, FilingsAlertsService)  # type: ignore[method-assign]

    rule = svc.create_rule(ticker="RELIANCE", rule_type="price_above", threshold=2500.0)
    svc.list_rules()
    svc.get_rule(rule["id"])
    svc.evaluate_rules({"RELIANCE.NS": {"price": 2600.0}})
    svc.toggle_rule(rule["id"], False)
    svc.delete_rule(rule["id"])

    assert len(opened) >= 6
    for conn in opened:
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")
