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
)
from app.api.analytics_routes.india_market import (
    router as india_market_router,
    get_india_institutional_flows,
    get_delivery_anomalies,
)
from app.api.analytics_routes.optimization_backtest import (
    router as optimization_backtest_router,
    run_optimization,
    run_backtest,
    post_marginal_trade_impact,
)

__all__ = [
    "concentration_liquidity_router",
    "stress_volatility_router",
    "factor_regime_router",
    "india_market_router",
    "optimization_backtest_router",
    "get_concentration_metrics",
    "get_liquidity_metrics",
    "get_liquidity_limits",
    "run_stress_test",
    "get_volatility_sizing",
    "get_volatility_cone",
    "get_factor_exposure",
    "get_regime",
    "run_monte_carlo",
    "get_correlation_stability",
    "get_tail_risk_and_copula",
    "get_india_institutional_flows",
    "get_delivery_anomalies",
    "run_optimization",
    "run_backtest",
    "post_marginal_trade_impact",
]
