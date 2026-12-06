'use client';

import React, { useState, useRef, useEffect } from 'react';
import { HelpCircle, ChevronDown, ChevronUp, X } from 'lucide-react';
import { cn } from '@/lib/utils';

export interface MetricGlossaryEntry {
  label: string;
  plainEnglish: string;
  goodRange: string;
  formula: string;
  proNote?: string;
}

export const METRIC_GLOSSARY: Record<string, MetricGlossaryEntry> = {
  portfolio_value: {
    label: 'Total Portfolio Value',
    plainEnglish: 'Current market worth of all your holdings converted into your base currency.',
    goodRange: 'Compare against Total Cost Basis to track cumulative gain or loss.',
    formula: 'Sum(quantity_i × last_price_i × fx_rate_i)',
    proNote: 'Uses latest delivered daily close or live quote snapshot per holding.',
  },
  sharpe_ratio: {
    label: 'Sharpe Ratio',
    plainEnglish: 'How much extra return you earn for each unit of total volatility (risk). Higher is better.',
    goodRange: '< 0.5 Weak · 0.5–1.0 Fair · 1.0–2.0 Strong · > 2.0 Excellent',
    formula: '(Annualized Return − Risk-Free Rate) / Annualized Volatility',
    proNote: 'Sensitive to the active risk-free rate (India 91-day T-Bill / RBI repo ≈ 6.5%).',
  },
  sortino_ratio: {
    label: 'Sortino Ratio',
    plainEnglish: 'Like Sharpe, but only penalizes downside (losing) swings instead of upside surges.',
    goodRange: '> 1.0 Good · > 2.0 Strong downside-adjusted performance',
    formula: '(Annualized Return − Risk-Free Rate) / Downside Deviation',
    proNote: 'Preferred over Sharpe for asymmetric equity or momentum portfolios.',
  },
  annual_volatility: {
    label: 'Annualized Volatility',
    plainEnglish: 'Typical yearly price swing (up or down) of your portfolio around its average return.',
    goodRange: '< 12% Calm · 12–20% Normal Indian Large-Cap · > 25% High Volatility',
    formula: 'StdDev(Daily Returns) × √252',
    proNote: 'Computed on complete-case overlapping trading days in the active window.',
  },
  max_drawdown: {
    label: 'Maximum Drawdown',
    plainEnglish: 'Worst peak-to-trough drop your portfolio experienced during the measured window.',
    goodRange: '0% to −10% Mild · −10% to −20% Normal Correction · < −25% Deep Drawdown',
    formula: 'min_t ((Equity_t − RunningPeak_t) / RunningPeak_t)',
    proNote: 'Shows historical pain tolerance required to stay invested.',
  },
  var_95: {
    label: 'Value at Risk (95%, 1-Day)',
    plainEnglish: 'Worst expected 1-day loss on 95% of normal trading days (1 in 20 days can be worse).',
    goodRange: '−0.8% to −1.8% Typical for diversified Indian equities',
    formula: '5th percentile of historical daily portfolio returns',
    proNote: 'Does not capture tail severity beyond the 5% cutoff — pair with CVaR.',
  },
  cvar_95: {
    label: 'CVaR / Expected Shortfall (95%)',
    plainEnglish: 'Average loss on the worst 5% of trading days when markets actually sell off sharply.',
    goodRange: 'Closer to VaR means thinner crash tails; wide gap signals fat-tail risk.',
    formula: 'Mean(r_t | r_t ≤ VaR_95)',
    proNote: 'Coherent tail-risk measure used in institutional crash budgeting.',
  },
  risk_score: {
    label: 'Overall Risk Score',
    plainEnglish: 'Composite 0–100 health gauge combining concentration, volatility, correlation, and market risk.',
    goodRange: '0–35 Low · 35–65 Moderate · 65–100 Elevated Risk',
    formula: 'Weighted blend of Concentration, Volatility, Correlation, Factor & Market sub-scores',
    proNote: 'Inspect Risk Studio or Risk Contribution to see which holding drives the score.',
  },
  diversification_score: {
    label: 'Diversification Score & HHI',
    plainEnglish: 'Measures how evenly capital is spread across your holdings (100 = equal weight; 0 = single stock).',
    goodRange: 'Check Effective Positions (1/HHI): 10+ is broadly diversified; < 5 is concentrated.',
    formula: '((1 − HHI) / (1 − 1/N)) × 100, where HHI = Σ w_i²',
    proNote: 'Normalized relative to N holdings — always read alongside Effective Positions (1/HHI).',
  },
  stress_impact: {
    label: 'Stress Scenario Impact',
    plainEnglish: 'Estimated portfolio drop under a historical or custom market crash scenario.',
    goodRange: 'Use to check whether a sudden 20–40% crash breaches your comfort limit.',
    formula: 'Σ (weight_i × clip(market_shock × sector_elasticity_i × vol_adj_i, −0.75, −0.02))',
    proNote: 'Deterministic factor-proxy shock (not a Monte Carlo path); max drawdown applies a 1.15× uplift.',
  },
  tax_stcg_ltcg: {
    label: 'Indian Capital Gains (STCG / LTCG)',
    plainEnglish: 'FIFO tax estimate: stocks held < 12 months are STCG (20%); ≥ 12 months are LTCG (12.5% above ₹1.25L exemption).',
    goodRange: 'Harvesting gains under the ₹1.25L annual LTCG exemption can reduce future tax.',
    formula: 'FIFO lot matching per ticker with proportional brokerage/fee allocation',
    proNote: 'Supports Section 112A Jan-2018 grandfathering FMV when supplied.',
  },
  option_greeks: {
    label: 'Option Greeks (Δ, Γ, Θ, ν)',
    plainEnglish: 'Delta = price move per ₹1 spot move · Theta = daily time decay · Vega = sensitivity to IV · Gamma = Delta speed.',
    goodRange: 'Call Δ ∈ [0, 1], Put Δ ∈ [−1, 0]; Γ ≥ 0 and ν ≥ 0 for long options.',
    formula: 'Black-Scholes-Merton closed-form partials computed in Rust finengine-core',
    proNote: 'Verify pricing sanity via Call-Put Parity: C − P = S − K·e^(−rT).',
  },
  cov_shrinkage: {
    label: 'Covariance Shrinkage (Ledoit-Wolf / OAS)',
    plainEnglish: 'Blends noisy historical stock correlations toward a clean target so the optimizer avoids extreme, unstable portfolio weights.',
    goodRange: 'Use Ledoit-Wolf for general multi-stock portfolios; OAS shines when you hold many stocks with shorter history.',
    formula: 'Σ_shrunk = (1 − δ)·Σ_sample + δ·μ·I',
    proNote: 'Reduces estimation error in matrix inversion (Markowitz / Max Sharpe / Black-Litterman) without distorting true sector structure.',
  },
  kendall_copula: {
    label: 'Kendall-τ Rank-Invariant Copula',
    plainEnglish: 'Measures crash co-movement using return rankings instead of raw daily percentages, so one-day outlier spikes do not distort tail risk.',
    goodRange: 'Use Kendall-τ for fat-tailed or skewed Indian equities; Pearson assumes linear correlation around the mean.',
    formula: 'ρ = sin(π · τ / 2), mapped into bivariate Student-t tail dependence λ_L',
    proNote: 'Rank-invariant under any strictly increasing marginal transformation, making Student-t copula λ_L robust to heavy tails.',
  },
  gjr_garch: {
    label: 'GJR-GARCH Asymmetric Leverage + Student-t VaR/ES',
    plainEnglish: 'Forecasts next-day volatility by reacting harder to market drops than rallies (leverage effect) and using fat-tailed Student-t shocks.',
    goodRange: 'Positive γ (leverage) confirms sell-offs amplify volatility faster than equal-sized up days.',
    formula: 'σ_t² = ω + (α + γ·I_{ε_{t-1}<0})·ε_{t-1}² + β·σ_{t-1}²',
    proNote: 'Student-t innovations produce heavier 95%/99% VaR and Expected Shortfall tails than Gaussian GARCH.',
  },
  american_early_exercise: {
    label: 'American FD Early-Exercise Premium (QuantLib)',
    plainEnglish: 'Extra value an American option holds over a European option because you can exercise early — especially on deep ITM puts or before cash dividends.',
    goodRange: 'Always ≥ ₹0. Zero for non-dividend calls; largest for deep ITM puts under high interest rates or calls just before a dividend.',
    formula: 'Early Exercise Premium = Price_American(FD) − Price_European(BSM)',
    proNote: 'Solved via QuantLib FdBlackScholesVanillaEngine Crank-Nicolson finite-difference grid with optional discrete dividends.',
  },
  tri_benchmark: {
    label: 'Total Return Index (TRI) Benchmark',
    plainEnglish: 'Includes both share-price gains and reinvested dividends, giving an apples-to-apples yardstick for Indian equity portfolios.',
    goodRange: 'SEBI mandates TRI (e.g. Nifty 50 TRI) because price-only indices understate benchmark returns by ~1.2–1.5% per year.',
    formula: 'TRI_t = TRI_{t-1} × (Price_t + Dividends_t) / Price_{t-1}',
    proNote: 'Comparing your portfolio against Price Return Index (PRI) can overstate alpha by the dividend yield.',
  },
  ltcg_harvest: {
    label: 'LTCG Tax Harvesting (₹1.25L Exemption)',
    plainEnglish: 'Sell long-term equity lots (held ≥ 365 days) up to ₹1.25 lakh of profit each financial year tax-free under Section 112A, then buy back to step up your cost basis.',
    goodRange: 'Worthwhile when the 12.5% future LTCG tax saved comfortably exceeds round-trip Indian delivery charges (~0.25%).',
    formula: 'Net Tax Benefit = min(LTCG_Gain, Remaining_Exemption) × 12.5% − RoundTrip_Statutory_Charges',
    proNote: 'Watch LTCG Cliff Alerts: waiting a few days past 365 days drops the tax rate from 20% STCG to 12.5% LTCG (or 0% within exemption).',
  },
  statutory_charges: {
    label: 'Indian Statutory Delivery Charges',
    plainEnglish: 'Government and exchange fees on NSE/BSE equity delivery trades: STT, stamp duty, exchange transaction charge, SEBI turnover fee, and 18% GST.',
    goodRange: 'Typically ~0.12% on buys and ~0.105% on sells (~22–25 bps round-trip) at zero-brokerage discount brokers.',
    formula: 'STT (0.1% buy+sell) + Stamp Duty (0.015% buy) + Exchange (0.00297%) + SEBI (0.0001%) + 18% GST on fees',
    proNote: 'Combined with STCG/LTCG tax drag, total friction in basis points shows whether a rebalance actually pays for itself.',
  },
  inflow_rebalance: {
    label: 'New Cash Only (Inflow) Rebalancing',
    plainEnglish: 'Directs fresh SIP or lump-sum cash into your underweight holdings to move toward target weights without selling winners.',
    goodRange: 'Ideal when you want zero capital-gains tax trigger and zero exit STT while gradually correcting portfolio drift.',
    formula: 'Buy_i = Inflow_INR × max(0, Target_i − Current_i) / Σ max(0, Target_j − Current_j)',
    proNote: 'Leaves overweight positions untouched; if drift is larger than your cash inflow, it closes as much of the gap as cash allows.',
  },
  mf_xray_overlap: {
    label: 'Portfolio X-Ray & Fund Overlap',
    plainEnglish: 'Looks through your mutual funds to their underlying stocks and combines them with your direct equities to reveal hidden concentration and overlapping schemes.',
    goodRange: '< 25% pair overlap is well diversified · 25–50% moderate · > 50% redundant funds',
    formula: 'Overlap(A, B) = Σ min(w_{A,i}, w_{B,i}) across common ISINs',
    proNote: 'Aggregates direct equity and mutual fund look-through weights by ISIN and sector.',
  },
  ter_drag_10y: {
    label: 'Regular vs. Direct TER 10-Year Drag',
    plainEnglish: 'Shows how much extra annual distributor commission (TER spread) Regular mutual fund plans cost you and how much more wealth Direct plans can compound over 10 years.',
    goodRange: '0% spread on Direct plans; Regular equity plans typically leak 0.50%–1.10% per year.',
    formula: '10Y Savings = Value × [(1 + CAGR)^10 − (1 + CAGR − TER_spread)^10]',
    proNote: 'Switching from Regular to Direct may trigger exit load or STCG/LTCG tax — check FIFO lots first.',
  },
  real_post_tax_sip: {
    label: 'Real Post-Tax SIP & Goal Planner',
    plainEnglish: 'Simulates your step-up SIP across market paths, deducts Indian LTCG tax, and deflates by CPI inflation so outcomes reflect true future purchasing power in today’s rupees.',
    goodRange: '≥ 80% probability of success is a resilient plan; < 60% needs a higher SIP, step-up, or horizon.',
    formula: 'Real Corpus = (Nominal Corpus − LTCG Tax) / (1 + CPI)^T',
    proNote: 'Defaults to live MoSPI CPI inflation when left blank and applies 12.5% Indian LTCG above ₹1.25L exemption.',
  },
  sec112a_grandfathering: {
    label: 'Section 112A Grandfathering (Jan 31, 2018)',
    plainEnglish: 'For Indian equities and equity mutual funds bought before Feb 1, 2018, gains accrued up to Jan 31, 2018 are tax-exempt by stepping up cost basis to that day’s fair market value.',
    goodRange: 'Applies automatically to pre-Feb-2018 equity lots when full CAS history is imported.',
    formula: 'Cost Basis = max(Actual Buy Price, min(Jan 31 2018 FMV, Sale Price))',
    proNote: 'Local CAS PDF import preserves exact historical purchase dates so pre-2018 lots qualify for grandfathering.',
  },
  hhi_concentration: {
    label: 'HHI Concentration & Effective Positions',
    plainEnglish: 'Measures how heavily your capital is packed into your largest bets; 1/HHI translates it into the equivalent number of equal-sized stocks.',
    goodRange: 'HHI < 0.10 (10+ effective positions) = broad · 0.10–0.20 = moderate · > 0.25 = highly concentrated',
    formula: 'HHI = Σ w_i², Effective Positions = 1 / HHI',
    proNote: 'A 20-stock portfolio where top 3 stocks hold 65% still behaves like fewer than 6 effective positions.',
  },
  adv_liquidity: {
    label: 'ADV Liquidity & Days-to-Liquidate',
    plainEnglish: 'Estimates how many trading days it would take to exit a position without moving the market, assuming you trade at most 10% of Average Daily Volume.',
    goodRange: '< 1 day Highly Liquid · 1–3 days Normal · > 5 days Illiquid (elevated impact cost)',
    formula: 'Days to Liquidate = Position Value / (0.10 × 20D Average Daily Traded Value)',
    proNote: 'Critical in Indian small-cap and SME counters where thin order books amplify exit slippage.',
  },
  factor_beta: {
    label: 'Multi-Factor Beta & R²',
    plainEnglish: 'Shows how strongly your portfolio moves with broad market and style factors (Market, Size, Value, Momentum, Quality) rather than stock-specific alpha.',
    goodRange: 'Market β ≈ 0.8–1.2 for core equity books; R² > 80% means returns are mostly systematic factor exposure.',
    formula: 'r_p − r_f = α + Σ β_k · F_k + ε_t',
    proNote: 'High idiosyncratic share (1 − R²) indicates genuine stock-selection risk — verify it is intentional.',
  },
  hmm_regime: {
    label: 'Hidden Markov Model (HMM) Regime',
    plainEnglish: 'Infers the hidden market state (Calm Bull, Volatile Chop, or Crisis Drawdown) directly from recent Nifty return and volatility dynamics.',
    goodRange: 'Calm Bull favors staying invested; Crisis state signals elevated correlation and crash tail risk.',
    formula: 'P(S_t = k | r_{1:t}) via Gaussian HMM forward-backward inference',
    proNote: 'Regime probabilities are smoothed state estimates, not short-term market-timing guarantees.',
  },
  cointegration_half_life: {
    label: 'Cointegration & OU Half-Life',
    plainEnglish: 'Tests whether two stocks move together long-term so their price gap reverts to normal, and estimates how many days it takes to close halfway.',
    goodRange: 'p-value < 0.05 with OU half-life of 5–30 trading days is actionable; > 60 days ties up capital too long.',
    formula: 'Half-Life = −ln(2) / ln(1 + λ) from Δs_t = α + λ·s_{t-1} + ε_t',
    proNote: 'Always pair Engle-Granger / Johansen cointegration checks with fundamental news so structural breaks are excluded.',
  },
  pcr_max_pain: {
    label: 'Put-Call Ratio (PCR) & Max Pain',
    plainEnglish: 'PCR compares total Put open interest to Call open interest to gauge sentiment; Max Pain is the expiry strike where option buyers suffer the largest aggregate loss.',
    goodRange: 'PCR 0.8–1.2 Neutral · > 1.3 Heavy put writing (bullish support / overbought) · < 0.7 Bearish call overhang',
    formula: 'PCR = Σ OI_Put / Σ OI_Call · Max Pain = argmin_K Σ [OI_C·max(0, K−S_i) + OI_P·max(0, S_i−K)]',
    proNote: 'Most informative near NSE weekly/monthly expiry when institutional option-writer positioning peaks.',
  },
  delivery_spike: {
    label: 'NSE Delivery % Spike',
    plainEnglish: 'Flags days when a much higher share of traded volume results in actual demat delivery rather than intraday speculation — often signaling institutional accumulation or distribution.',
    goodRange: 'Delivery % > 50% with > 1.5×–2.0× 20-day average delivery volume marks a notable conviction move.',
    formula: 'Delivery Ratio = Deliverable Quantity / Total Traded Quantity (NSE Bhavcopy)',
    proNote: 'Combine delivery spikes with price direction and bulk/block deal disclosures before acting.',
  },
  portfolio_xirr: {
    label: 'Portfolio XIRR (Money-Weighted Return)',
    plainEnglish: 'Your true annualized return accounting for the exact dates and rupee sizes of every buy, SIP installment, dividend, and partial sale.',
    goodRange: 'Compare against Nifty 50 TRI XIRR over identical cash-flow dates to measure true investor alpha.',
    formula: 'Σ CF_i / (1 + XIRR)^{(t_i − t_0)/365} = 0',
    proNote: 'Unlike simple CAGR, XIRR reflects real-world cash-flow timing across staggered Indian SIPs and withdrawals.',
  },
};

export interface MetricHelpProps {
  metricKey?: keyof typeof METRIC_GLOSSARY | string;
  metric?: keyof typeof METRIC_GLOSSARY | string;
  reading?: string;
  provenance?: string | null;
  className?: string;
  align?: 'left' | 'right';
}

export function MetricHelp({
  metricKey,
  metric,
  reading,
  provenance,
  className,
  align = 'left',
}: MetricHelpProps) {
  const [open, setOpen] = useState(false);
  const [showMath, setShowMath] = useState(false);
  const containerRef = useRef<HTMLDivElement>(null);

  const resolvedKey = metricKey ?? metric ?? '';
  const entry = METRIC_GLOSSARY[resolvedKey];

  useEffect(() => {
    if (!open) return;
    const handleClickOutside = (e: MouseEvent) => {
      if (containerRef.current && !containerRef.current.contains(e.target as Node)) {
        setOpen(false);
      }
    };
    const handleEsc = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setOpen(false);
    };
    document.addEventListener('mousedown', handleClickOutside);
    document.addEventListener('keydown', handleEsc);
    return () => {
      document.removeEventListener('mousedown', handleClickOutside);
      document.removeEventListener('keydown', handleEsc);
    };
  }, [open]);

  if (!entry) return null;

  return (
    <div ref={containerRef} className={cn('relative inline-flex items-center', className)}>
      <button
        type="button"
        onClick={(e) => {
          e.preventDefault();
          e.stopPropagation();
          setOpen((prev) => !prev);
        }}
        aria-label={`What is ${entry.label}?`}
        aria-expanded={open}
        data-testid={`metric-help-${resolvedKey}`}
        className="inline-flex items-center justify-center rounded-full p-0.5 text-slate-400 hover:text-blue-600 dark:text-slate-500 dark:hover:text-blue-400 transition-colors focus:outline-none focus:ring-2 focus:ring-blue-500/40"
        title={`What is ${entry.label}?`}
      >
        <HelpCircle className="w-3.5 h-3.5" />
      </button>

      {open && (
        <div
          role="dialog"
          aria-label={`${entry.label} explanation`}
          className={cn(
            'absolute z-50 top-full mt-2 w-72 sm:w-80 rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 shadow-xl p-3.5 text-left text-xs text-slate-700 dark:text-slate-200',
            align === 'right' ? 'right-0' : 'left-0'
          )}
        >
          <div className="flex items-start justify-between gap-2 mb-1.5">
            <span className="font-semibold text-slate-900 dark:text-white text-xs">
              {entry.label}
            </span>
            <button
              type="button"
              onClick={() => setOpen(false)}
              aria-label="Close help"
              className="text-slate-400 hover:text-slate-600 dark:hover:text-slate-200"
            >
              <X className="w-3.5 h-3.5" />
            </button>
          </div>

          <p className="text-slate-600 dark:text-slate-300 leading-relaxed mb-2">
            {entry.plainEnglish}
          </p>

          {reading && (
            <div className="rounded-lg bg-blue-50 dark:bg-blue-950/40 border border-blue-200/70 dark:border-blue-800/50 px-2.5 py-1.5 mb-2 text-[11px] text-blue-800 dark:text-blue-200 font-medium">
              Your reading: {reading}
            </div>
          )}

          <div className="text-[11px] text-slate-500 dark:text-slate-400 mb-2">
            <span className="font-medium text-slate-700 dark:text-slate-300">Guide: </span>
            {entry.goodRange}
          </div>

          <button
            type="button"
            onClick={() => setShowMath((s) => !s)}
            className="flex items-center gap-1 text-[11px] font-medium text-blue-600 dark:text-blue-400 hover:underline"
          >
            {showMath ? <ChevronUp className="w-3 h-3" /> : <ChevronDown className="w-3 h-3" />}
            {showMath ? 'Hide formula & details' : 'Show formula & pro details'}
          </button>

          {showMath && (
            <div className="mt-2 pt-2 border-t border-slate-100 dark:border-slate-800 space-y-1.5 text-[11px]">
              <div className="font-mono bg-slate-50 dark:bg-slate-950 rounded px-2 py-1 text-slate-800 dark:text-slate-200 break-words">
                {entry.formula}
              </div>
              {entry.proNote && (
                <p className="text-slate-500 dark:text-slate-400 leading-snug">{entry.proNote}</p>
              )}
              {provenance && (
                <p className="text-slate-500 dark:text-slate-400 leading-snug italic">{provenance}</p>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
