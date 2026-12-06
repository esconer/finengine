"""
Unit tests for Analytics Engine
"""

import pytest
import pandas as pd
import numpy as np
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch, Mock

from app.api.analytics import get_forecast_risk
from app.config import settings
from app.services.analytics_engine import AnalyticsEngine, GlobalAnalyticsEngine

WITHHELD_ON_AN_EMPTY_BOOK = (
    "largest_position",
    "top_3",
    "top_5",
    "top_10",
    "herfindahl_index",
    "effective_positions",
    "diversification_score",
    "diversification_ratio",
    "gini_coefficient",
)


@pytest.mark.unit
class TestAnalyticsEngine:
    """Test cases for AnalyticsEngine class"""
    
    def test_analytics_engine_initialization(self):
        """Test analytics engine initialization"""
        engine = AnalyticsEngine()
        assert engine.risk_free_rate == settings.risk_free_rate
        # previous-score tracking initializes lazily inside risk_scoring
        assert not hasattr(engine, '_previous_risk_score')
    
    @pytest.mark.asyncio
    async def test_calculate_portfolio_metrics_empty_data(self):
        """Test portfolio metrics calculation with empty data"""
        engine = AnalyticsEngine()
        empty_df = pd.DataFrame()
        weights = {"AAPL": 0.5, "MSFT": 0.5}
        
        result = await engine.calculate_portfolio_metrics(empty_df, weights)
        
        assert result["error"] == "Insufficient data for calculations"
        assert result["annual_return"] is None
        assert result["annual_volatility"] is None
    
    @pytest.mark.asyncio
    async def test_calculate_portfolio_metrics_with_data(self, mock_price_dataframe, sample_portfolio_weights):
        """Test portfolio metrics calculation with real data"""
        engine = AnalyticsEngine()
        
        result = await engine.calculate_portfolio_metrics(mock_price_dataframe, sample_portfolio_weights)
        
        # Check that required metrics are present
        assert "annual_return" in result
        assert "annual_volatility" in result
        assert "sharpe_ratio" in result
        assert "sortino_ratio" in result
        assert "var_95" in result
        assert "cvar_95" in result
        assert "max_drawdown" in result
        assert "positions" in result
        
        # Check that values are reasonable
        assert isinstance(result["annual_return"], (int, float))
        assert isinstance(result["annual_volatility"], (int, float))
        assert isinstance(result["sharpe_ratio"], (int, float))
    
    @pytest.mark.asyncio
    async def test_calculate_portfolio_metrics_no_weights(self, mock_price_dataframe):
        """Test portfolio metrics calculation without explicit weights"""
        engine = AnalyticsEngine()
        
        result = await engine.calculate_portfolio_metrics(mock_price_dataframe, None)
        
        # Should use equal weights
        assert "annual_return" in result
        assert "positions" in result
    
    @pytest.mark.asyncio
    async def test_forecast_volatility_garch(self, mock_returns_series):
        """Test GARCH volatility forecasting"""
        engine = AnalyticsEngine()
        
        with patch('app.services.analytics_engine.arch_model') as mock_arch:
            # Mock the GARCH model
            mock_model = Mock()
            mock_fitted_model = Mock()
            mock_forecast = Mock()
            
            mock_fitted_model.forecast.return_value = mock_forecast
            mock_forecast.variance.values = np.array([[0.04]])  # 20% annualized volatility
            mock_arch.return_value = mock_model
            mock_model.fit.return_value = mock_fitted_model
            mock_model.return_value = mock_fitted_model
            
            result = await engine.forecast_volatility(mock_returns_series, model="GARCH", horizon=5)
            
            assert result["model"] == "GARCH"
            assert result["horizon"] == 5
            assert "volatility_forecast" in result
            assert "var_forecast" in result
            assert "cvar_forecast" in result
            assert "confidence_interval" in result
    
    @pytest.mark.asyncio
    async def test_forecast_volatility_insufficient_data(self):
        """Test volatility forecasting with insufficient data"""
        engine = AnalyticsEngine()
        
        # Create short returns series
        short_returns = pd.Series([0.01, -0.02, 0.03])  # Only 3 data points
        
        result = await engine.forecast_volatility(short_returns, model="GARCH")
        
        assert result["error"] == "Insufficient data for forecast"
        assert result["volatility_forecast"] is None
    
    @pytest.mark.asyncio
    async def test_egarch_low_variance_forecast_is_not_floored(self):
        """A finite, low-variance EGARCH fit must not become a fallback value."""
        engine = AnalyticsEngine()
        returns = pd.Series(np.linspace(-1e-5, 1e-5, 30))

        model = Mock()
        fitted = Mock()
        forecast = Mock()
        forecast.variance.values = np.array([[1e-8]])
        fitted.forecast.return_value = forecast
        model.fit.return_value = fitted

        with patch("app.services.analytics_engine.arch_model", return_value=model):
            result = await engine.forecast_volatility(
                returns, model="EGARCH", horizon=1
            )

        expected_volatility = np.sqrt(1e-8 * 252.0) / 100.0
        expected_var = -np.sqrt(1e-8) / 100.0 * 1.645
        expected_cvar = -np.sqrt(1e-8) / 100.0 * 2.06
        assert result["volatility_forecast"] == pytest.approx(expected_volatility)
        assert result["var_forecast"] == pytest.approx(expected_var)
        assert result["cvar_forecast"] == pytest.approx(expected_cvar)
        assert result["term_structure"] == [pytest.approx(expected_volatility)]
        assert result["volatility_forecast"] < 0.05
        assert result["var_forecast"] > -0.001

    @pytest.mark.asyncio
    async def test_forecast_route_propagates_unavailable_error(self):
        dates = pd.bdate_range("2025-01-01", periods=31)
        prices = pd.Series(np.linspace(100.0, 101.0, len(dates)), index=dates)

        async def allocation(_tickers, _db):
            return ["A"], {"A": 1.0}

        engine = SimpleNamespace(
            forecast_volatility=AsyncMock(return_value={
                "volatility_forecast": None,
                "var_forecast": None,
                "cvar_forecast": None,
                "confidence_interval": None,
                "term_structure": None,
                "model_params": None,
                "error": "EGARCH forecast failed",
            })
        )
        with patch("app.api.analytics.resolve_allocation", side_effect=allocation), \
             patch(
                 "app.api.analytics._fetch_price_series_dict",
                 new=AsyncMock(return_value={"A": prices}),
             ), \
             patch(
                 "app.api.analytics._forecast_portfolio_uncertainty",
                 return_value={"status": "not_computed", "estimates": {}},
             ), \
             patch(
                 "app.api.analytics._forecast_leg_uncertainty",
                 return_value=None,
             ):
            result = await get_forecast_risk(
                model="EGARCH", horizon=1, tickers="A",
                start=str(dates[0].date()), end=str(dates[-1].date()),
                db=Mock(), data_service=Mock(), analytics_engine=engine,
            )

        assert result["portfolio"]["volatility_forecast"] is None
        assert result["positions"]["A"]["volatility_forecast"] is None
        assert result["error"] == "EGARCH forecast failed"

    @pytest.mark.asyncio
    async def test_concentration_analysis(self, sample_portfolio_weights):
        """Test portfolio concentration analysis"""
        engine = AnalyticsEngine()
        
        result = await engine.concentration_analysis(sample_portfolio_weights)
        
        assert "largest_position" in result
        assert "top_3" in result
        assert "top_5" in result
        assert "herfindahl_index" in result
        assert "effective_positions" in result
        assert "diversification_ratio" in result
        assert "by_weight" in result
        
        # Check that values are reasonable
        assert 0 <= result["largest_position"] <= 1
        assert 0 <= result["herfindahl_index"] <= 1
        assert result["effective_positions"] >= 1
    
    @pytest.mark.asyncio
    async def test_concentration_analysis_empty_weights(self):
        """Test concentration analysis with empty weights.

        Every concentration statistic is None, not 0.0. The index first (HHI is
        the sum of squared weights, and for any book of n holdings that sum is
        bounded below by 1/n > 0, so 0.0 is unreachable for a book that
        exists); then all eight siblings, which measured nothing here either.
        Publishing a number here would say "concentration was measured and
        found to be zero", which is a claim about a book that was never
        measured. None is the honest answer.

        Looped over the imported `WITHHELD_ON_AN_EMPTY_BOOK` rather than
        key-by-key: this test used to name `herfindahl_index` alone and passed
        green while its eight siblings were still fabricating 0.0/1.0 on the
        same dict -- a hand-written key is checked against nothing but itself.
        See tests/test_concentration_empty_hhi_absent.py, which pins the same
        contract at the route and pins the complementary `n == 1` invariant
        (`herfindahl_index == 1.0`, `diversification_score == 0.0`) -- note that
        a single holding IS a measured book, so its 0.0 diversification score
        stays correct and must not follow this field to None.
        """
        engine = AnalyticsEngine()
        
        result = await engine.concentration_analysis({})
        
        assert result["error"] == "No position data available"
        for key in WITHHELD_ON_AN_EMPTY_BOOK:
            assert key in result, (
                f"{key} is missing from the engine's no-book shape; the field "
                "must be present and null, not dropped"
            )
            assert result[key] is None, (
                f"the engine's no-book shape publishes {result[key]!r} for {key}. "
                "Every one of these is a value some real book measures, so none "
                "of them is reachable here"
            )
        # The count is the one number that stays 0: a count of zero IS the
        # measurement, and it is the reason the nine above are null.
        assert result["n_holdings"] == 0
    
    @pytest.mark.asyncio
    async def test_factor_exposure_analysis(self, mock_price_dataframe):
        """Test factor exposure analysis"""
        engine = AnalyticsEngine()
        
        # Create deterministic mock benchmark data
        rng = np.random.default_rng(42)
        benchmark_returns = pd.Series(
            rng.standard_normal(len(mock_price_dataframe)) * 0.015,
            index=mock_price_dataframe.index
        )
        
        result = await engine.factor_exposure_analysis(mock_price_dataframe, benchmark_returns)
        
        assert "portfolio" in result
        assert "r_squared" in result
        assert "adjusted_r_squared" in result
        
        # Check portfolio exposures
        portfolio_exposures = result["portfolio"]
        assert "market" in portfolio_exposures
        assert "alpha" in portfolio_exposures
        
        # Check R-squared values (adjusted R^2 can be legitimately negative)
        assert 0 <= result["r_squared"] <= 1
        assert np.isfinite(result["adjusted_r_squared"])
        assert result["adjusted_r_squared"] <= 1.0
    
    @pytest.mark.asyncio
    async def test_liquidity_analysis(self):
        """Test portfolio liquidity analysis"""
        engine = AnalyticsEngine()
        
        # Create deterministic mock price data with volume information
        rng = np.random.default_rng(42)
        price_data = {}
        for ticker in ["AAPL", "MSFT", "GOOGL"]:
            dates = pd.date_range(start="2023-01-01", periods=30, freq="D")
            df = pd.DataFrame({
                'Close': rng.standard_normal(30) * 2 + 100,
                'Volume': rng.integers(500000, 2000000, 30)
            }, index=dates)
            price_data[ticker] = df
        
        result = await engine.liquidity_analysis(price_data)
        
        assert "overall_score" in result
        assert "liquidation_time_days" in result
        assert "risk_level" in result
        assert "by_position" in result
        assert "volume_stats" in result
        
        # Check that all positions have scores
        assert len(result["by_position"]) > 0
        
        # Check overall score range
        assert 1 <= result["overall_score"] <= 10
    
    @pytest.mark.asyncio
    async def test_stress_test(self, mock_price_dataframe, sample_portfolio_weights):
        """Test stress testing functionality"""
        engine = AnalyticsEngine()
        
        result = await engine.stress_test(
            mock_price_dataframe, 
            sample_portfolio_weights, 
            "2020_covid"
        )
        
        assert "scenario" in result
        assert "scenario_description" in result
        assert "max_drawdown" in result
        assert "portfolio_impact" in result
        assert "position_impacts" in result
        assert "recovery_time" in result
        assert "confidence_level" in result
        
        # Check that drawdown is negative
        assert result["max_drawdown"] < 0
        assert result["portfolio_impact"] < 0
        
        # Check that position impacts are calculated
        assert len(result["position_impacts"]) > 0
    
    @pytest.mark.asyncio
    async def test_volatility_sizing(self, mock_price_dataframe, sample_portfolio_weights):
        """Test volatility-adjusted position sizing"""
        engine = AnalyticsEngine()
        
        result = await engine.volatility_sizing(
            mock_price_dataframe,
            sample_portfolio_weights,
            model="EWMA",
            target_volatility=0.15
        )
        
        assert "current_weights" in result
        assert "recommended_weights" in result
        assert "trades" in result
        assert "target_volatility" in result
        assert "current_volatility" in result
        assert "volatilities" in result
        
        # Check that trades are generated
        assert len(result["trades"]) > 0
        
        # Scale-to-target: recommended weights sum to the scale factor,
        # with the remainder held as cash (fully-invested sum only if levered)
        assert abs(sum(result["recommended_weights"].values()) - result["scale_factor"]) < 1e-4
        assert result["cash_weight"] == pytest.approx(max(0.0, 1.0 - result["scale_factor"]))
        assert "cash" in result["methodology"]
    
    @pytest.mark.asyncio
    async def test_risk_scoring(self, mock_price_dataframe, sample_portfolio_weights):
        """Test comprehensive risk scoring"""
        engine = AnalyticsEngine()
        
        result = await engine.risk_scoring(mock_price_dataframe, sample_portfolio_weights)
        
        assert "overall_score" in result
        assert "risk_level" in result
        assert "change" in result
        assert "components" in result
        assert "alerts" in result
        assert "methodology" in result
        
        # Check risk level
        assert result["risk_level"] in ["LOW", "MEDIUM", "HIGH"]
        
        # Check components (factor leg excluded without a benchmark)
        components = result["components"]
        assert "concentration" in components
        assert "volatility" in components
        assert "correlation" in components
        assert "factor_risk" in components
        assert "market_risk" in components
        assert components["factor_risk"] is None
        assert result["excluded_components"] == ["factor_risk"]
        
        # Check that active component scores are reasonable
        for score in components.values():
            if score is not None:
                assert 0 <= score <= 30
    
    @pytest.mark.asyncio
    async def test_risk_scoring_with_previous_score(self, mock_price_dataframe, sample_portfolio_weights):
        """Test risk scoring is stateless (no singleton score bleed)"""
        engine = AnalyticsEngine()
        
        result1 = await engine.risk_scoring(mock_price_dataframe, sample_portfolio_weights)
        result2 = await engine.risk_scoring(mock_price_dataframe, sample_portfolio_weights)

        # Stateless: identical inputs give identical scores, and no
        # cross-request memory is stored on the shared engine. Because no prior
        # score is persisted, there is no genuine delta to report: `change` is an
        # explicit null with a reason, never a 0 that reads as "unchanged".
        assert result1["overall_score"] == result2["overall_score"]
        assert result1["change"] is None
        assert result2["change"] is None
        assert result1["change_status"] == "unavailable"
        assert result1["change_reason"] == "no_persisted_prior_score"
        assert not hasattr(engine, "_previous_risk_score")
    
    def test_calculate_portfolio_returns(self, mock_price_dataframe, sample_portfolio_weights):
        """Test portfolio return calculation"""
        engine = AnalyticsEngine()
        
        returns = mock_price_dataframe.pct_change().dropna()
        portfolio_returns = engine._calculate_portfolio_returns(returns, sample_portfolio_weights)
        
        assert isinstance(portfolio_returns, pd.Series)
        assert len(portfolio_returns) == len(returns)
        assert not portfolio_returns.isna().any()
    
    def test_calculate_basic_metrics(self, mock_returns_series):
        """Test basic metrics calculation"""
        engine = AnalyticsEngine()
        
        metrics = engine._calculate_basic_metrics(mock_returns_series)
        
        assert "annual_return" in metrics
        assert "annual_volatility" in metrics
        assert "sharpe_ratio" in metrics
        assert "sortino_ratio" in metrics
        assert "hit_ratio" in metrics
        
        # Check that values are reasonable
        assert isinstance(metrics["annual_return"], (int, float))
        assert isinstance(metrics["annual_volatility"], (int, float))
        assert 0 <= metrics["hit_ratio"] <= 1
    
    def test_calculate_basic_metrics_empty_returns(self):
        """Test basic metrics calculation with empty returns"""
        engine = AnalyticsEngine()
        
        empty_returns = pd.Series(dtype=float)
        metrics = engine._calculate_basic_metrics(empty_returns)
        
        assert metrics == {}
    
    def test_calculate_risk_metrics(self, mock_returns_series):
        """Test risk metrics calculation"""
        engine = AnalyticsEngine()
        
        metrics = engine._calculate_risk_metrics(mock_returns_series)
        
        assert "var_95" in metrics
        assert "cvar_95" in metrics
        
        # VaR should be negative for a typical return series
        assert metrics["var_95"] < 0
        assert metrics["cvar_95"] <= metrics["var_95"]  # CVaR is at least as extreme
    
    def test_calculate_drawdown_metrics(self, mock_returns_series):
        """Test drawdown metrics calculation"""
        engine = AnalyticsEngine()
        
        metrics = engine._calculate_drawdown_metrics(mock_returns_series)
        
        assert "max_drawdown" in metrics
        
        # Max drawdown should be negative
        assert metrics["max_drawdown"] <= 0
    
    def test_calculate_return_distribution(self, mock_returns_series):
        """Test return distribution metrics"""
        engine = AnalyticsEngine()
        
        metrics = engine._calculate_return_distribution(mock_returns_series)
        
        assert "skewness" in metrics
        assert "kurtosis" in metrics
        
        # Check that values are finite
        assert abs(metrics["skewness"]) < 10
        assert abs(metrics["kurtosis"]) < 50
    
    def test_empty_result_methods(self):
        """Test all empty result methods return expected structure"""
        engine = AnalyticsEngine()
        
        # Test all empty methods
        empty_metrics = engine._empty_metrics()
        empty_forecast = engine._empty_forecast()
        empty_factor = engine._empty_factor_exposure()
        empty_concentration = engine._empty_concentration()
        empty_liquidity = engine._empty_liquidity()
        empty_stress = engine._empty_stress_test()
        empty_vol_sizing = engine._empty_volatility_sizing()
        empty_risk_score = engine._empty_risk_score()
        
        # Check that all contain error messages
        assert "error" in empty_metrics
        assert "error" in empty_forecast
        assert "error" in empty_factor
        assert "error" in empty_concentration
        assert "error" in empty_liquidity
        assert "error" in empty_stress
        assert "error" in empty_vol_sizing
        assert "error" in empty_risk_score
        
        # An unavailable liquidity result claims nothing: a fabricated
        # overall_score=5.0 / "Medium" / "5-10" was indistinguishable from a
        # measured mid-liquidity portfolio.
        assert empty_liquidity["overall_score"] is None
        assert empty_liquidity["risk_level"] is None
        assert empty_liquidity["liquidation_time_days"] is None
        
        # The stress proxy tags are absent claims, not real ones.
        assert empty_stress["confidence_level"] is None
        assert empty_stress["confidence_basis"] is None
        assert empty_stress["impact_basis"] is None
        assert empty_stress["shock_inputs"] is None
        assert empty_stress["units"] is None


@pytest.mark.unit
class TestGlobalAnalyticsEngine:
    """Test cases for GlobalAnalyticsEngine"""
    
    def test_global_analytics_engine_initialization(self):
        """Test global analytics engine initialization"""
        global_engine = GlobalAnalyticsEngine()
        assert hasattr(global_engine, '_analytics_engine')
        assert isinstance(global_engine._analytics_engine, AnalyticsEngine)
    
    def test_get_engine(self):
        """Test get_engine method"""
        global_engine = GlobalAnalyticsEngine()
        engine = global_engine.get_engine()
        
        assert isinstance(engine, AnalyticsEngine)
        assert engine is global_engine._analytics_engine


@pytest.mark.unit
class TestAnalyticsEngineEdgeCases:
    """Test edge cases and error handling"""
    
    @pytest.mark.asyncio
    async def test_calculate_portfolio_metrics_exception_handling(self):
        """Test exception handling in portfolio metrics calculation"""
        engine = AnalyticsEngine()
        
        # Data containing inf must degrade gracefully (computed, not crashed)
        bad_data = pd.DataFrame({'A': [1, 2, 3], 'B': [4, 5, np.inf]})

        result = await engine.calculate_portfolio_metrics(bad_data, {"A": 1.0})

        assert "annual_return" in result
    
    @pytest.mark.asyncio
    async def test_forecast_volatility_exception_handling(self, mock_returns_series):
        """Test exception handling in volatility forecasting"""
        engine = AnalyticsEngine()
        
        # Mock arch_model to raise exception
        with patch('app.services.analytics_engine.arch_model', side_effect=Exception("Test error")):
            result = await engine.forecast_volatility(mock_returns_series)
            
            # Should return empty forecast on error
            assert "error" in result
    
    @pytest.mark.asyncio
    async def test_factor_exposure_analysis_exception_handling(self):
        """Test exception handling in factor exposure analysis"""
        engine = AnalyticsEngine()
        
        # NaN-bearing data falls back to the neutral factor payload
        bad_data = pd.DataFrame({'A': [1, 2, np.nan]})

        result = await engine.factor_exposure_analysis(bad_data)

        assert "portfolio" in result and "r_squared" in result
    
    @pytest.mark.asyncio
    async def test_concentration_analysis_exception_handling(self):
        """Test exception handling in concentration analysis"""
        engine = AnalyticsEngine()
        
        # Test with weights that sum to zero
        bad_weights = {"AAPL": 0, "MSFT": 0}
        
        result = await engine.concentration_analysis(bad_weights)
        
        # Should return empty concentration on error
        assert "error" in result
    
    @pytest.mark.asyncio
    async def test_liquidity_analysis_exception_handling(self):
        """Test exception handling in liquidity analysis"""
        engine = AnalyticsEngine()
        
        # Test with empty price data
        result = await engine.liquidity_analysis({})
        
        # Should return empty liquidity on error
        assert "error" in result
    
    @pytest.mark.asyncio
    async def test_stress_test_exception_handling(self):
        """Test exception handling in stress testing"""
        engine = AnalyticsEngine()
        
        # Test with empty data
        result = await engine.stress_test(pd.DataFrame(), {}, "test")
        
        # Should return empty stress test on error
        assert "error" in result
    
    @pytest.mark.asyncio
    async def test_volatility_sizing_exception_handling(self):
        """Test exception handling in volatility sizing"""
        engine = AnalyticsEngine()
        
        # Test with empty data
        result = await engine.volatility_sizing(pd.DataFrame(), {}, "EWMA")
        
        # Should return empty volatility sizing on error
        assert "error" in result
    
    @pytest.mark.asyncio
    async def test_risk_scoring_exception_handling(self):
        """Test exception handling in risk scoring"""
        engine = AnalyticsEngine()
        
        # Test with empty data
        result = await engine.risk_scoring(pd.DataFrame(), {})
        
        # Should return empty risk score on error
        assert "error" in result