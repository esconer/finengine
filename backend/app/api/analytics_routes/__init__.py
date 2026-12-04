"""Modular FastAPI sub-routers extracted from `app.api.analytics`."""

from app.api.analytics_routes.concentration_liquidity import (
    router as concentration_liquidity_router,
    get_concentration_metrics,
    get_liquidity_metrics,
    get_liquidity_limits,
)
from app.api.analytics_routes.stress_volatility import (
    router as stress_volatility_router,
    run_stress_test,
    run_correlated_monte_carlo_stress,
    get_volatility_sizing,
    get_volatility_cone,
)
from app.api.analytics_routes.factor_regime import (
    router as factor_regime_router,
    get_factor_exposure,
    get_regime,
    run_monte_carlo,
    get_correlation_stability,
    get_tail_risk_and_copula,
    screen_pairs_fast,
)
from app.api.analytics_routes.india_market import (
    router as india_market_router,
    get_india_institutional_flows,
    get_delivery_anomalies,
)
from app.api.analytics_routes.optimization_backtest import (
    router as optimization_backtest_router,
    run_optimization,
    run_hrp_fast,
    run_backtest,
    post_marginal_trade_impact,
)
from app.api.analytics_routes.risk_contribution import (
    router as risk_contribution_router,
    get_risk_contribution,
)
from app.api.analytics_routes.cointegration_routes import (
    router as cointegration_routes_router,
    get_cointegration_pairs,
)
from app.api.analytics_routes.risk_overview import (
    router as risk_overview_router,
    get_realized_risk,
    get_forecast_risk,
    get_risk_score,
    get_analytics_summary,
)
from app.api.analytics_routes.performance_tearsheet import (
    router as performance_tearsheet_router,
    get_performance_history,
    get_tear_sheet,
)

__all__ = [
    "concentration_liquidity_router",
    "stress_volatility_router",
    "factor_regime_router",
    "india_market_router",
    "optimization_backtest_router",
    "risk_contribution_router",
    "cointegration_routes_router",
    "risk_overview_router",
    "performance_tearsheet_router",
    "get_concentration_metrics",
    "get_liquidity_metrics",
    "get_liquidity_limits",
    "run_stress_test",
    "run_correlated_monte_carlo_stress",
    "get_volatility_sizing",
    "get_volatility_cone",
    "get_factor_exposure",
    "get_regime",
    "run_monte_carlo",
    "get_correlation_stability",
    "get_tail_risk_and_copula",
    "screen_pairs_fast",
    "get_india_institutional_flows",
    "get_delivery_anomalies",
    "run_optimization",
    "run_hrp_fast",
    "run_backtest",
    "post_marginal_trade_impact",
    "get_risk_contribution",
    "get_cointegration_pairs",
    "get_realized_risk",
    "get_forecast_risk",
    "get_risk_score",
    "get_analytics_summary",
    "get_performance_history",
    "get_tear_sheet",
]
