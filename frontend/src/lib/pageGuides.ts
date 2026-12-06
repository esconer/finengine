/**
 * Centralized Page Guide Registry & "Where do I...?" Task Directory for FinEngine.
 * Covers all 28 workspace routes with plain-English summaries, 3-step workflows,
 * Indian market context, Simple-vs-Pro comparisons, and MetricHelp glossary links.
 */

export interface PageGuideEntry {
  route: string;
  title: string;
  hub: string;
  mode: 'simple' | 'pro';
  summary: string;
  steps: [string, string, string];
  indianContext: string;
  simpleVsPro: string;
  glossaryKeys: string[];
}

export interface FeatureTaskEntry {
  id: string;
  question: string;
  description: string;
  route: string;
  hub: string;
  mode: 'simple' | 'pro';
  keywords: string[];
}

export const PAGE_GUIDES: Record<string, PageGuideEntry> = {
  '/dashboard': {
    route: '/dashboard',
    title: 'Portfolio Summary',
    hub: 'Overview',
    mode: 'simple',
    summary:
      'Your daily home screen combining total INR portfolio value, TRI benchmark comparison, health brief alerts, and top risk indicators.',
    steps: [
      'Review the Portfolio Health Brief strip at the top for concentration, tax cliff, or drawdown flags.',
      'Compare your cumulative return chart against the Nifty 50 TRI benchmark to verify true dividend-adjusted alpha.',
      'Click any holding row to jump straight into its Equity Research dossier or open Manage Holdings to update positions.',
    ],
    indianContext:
      'Benchmarks use SEBI-mandated Total Return Index (TRI) data and format currency in Indian ₹ Lakhs / Crores.',
    simpleVsPro:
      'Simple Mode highlights core valuation, health brief, and top holdings; Pro Mode unlocks deep risk, factor, and derivatives workspaces.',
    glossaryKeys: ['portfolio_value', 'tri_benchmark', 'annual_volatility', 'diversification_score'],
  },
  '/dashboard/action-center': {
    route: '/dashboard/action-center',
    title: 'Portfolio Decision & Action Center',
    hub: 'Overview',
    mode: 'simple',
    summary:
      'Turns portfolio risk, optimization, and Indian FIFO tax lots into prioritized buy, trim, tax-harvest, and fresh-cash deployment actions plus a 4-cap Trade Evaluator.',
    steps: [
      'Enter any fresh INR cash you want to invest and keep Tax-Smart Mode on to generate an inflow-first, tax-aware action plan.',
      'Review Do Now, Wait (Save Tax), and Fresh Cash Buys cards — or switch to Pro Mode for the full Quantitative Driver Matrix and Before/After Risk Decomposition.',
      'Open the Trade Evaluator tab to check any BUY or SELL (or leave amount blank on BUY to answer "How much should I buy?").',
    ],
    indianContext:
      'Applies exact Indian Sec 2(42A)/111A/112A LTCG cliff checks (20% STCG vs 12.5% LTCG), ₹1.25L LTCG harvesting, and NSE/BSE statutory delivery charges.',
    simpleVsPro:
      'Simple Mode shows plain-English action cards, 3 KPI delta pills, and a traffic-light Trade Fit badge; Pro Mode unlocks 6 target optimizers, box/sector/risk-budget sliders, CSV driver matrix, and full 4-cap sizing math.',
    glossaryKeys: ['inflow_rebalance', 'ltcg_harvest', 'statutory_charges', 'diversification_score'],
  },
  '/portfolio/manage': {
    route: '/portfolio/manage',
    title: 'Holdings & Import',
    hub: 'Portfolio & Tax',
    mode: 'simple',
    summary:
      'Add, edit, or bulk-import your NSE/BSE equity and mutual fund holdings from broker CSVs to keep every analytics page accurate.',
    steps: [
      'Click Import CSV to upload a Zerodha, Groww, Upstox, or generic holdings export, or click Add Position for manual entry.',
      'Use inline Edit or Delete actions on any row to adjust quantities, average buy price, or ticker symbols.',
      'Switch to the Ledger & FIFO Lots or Tax & Family View tabs above to inspect realized gains and tax harvesting.',
    ],
    indianContext:
      'Supports NSE (.NS) and BSE (.BO) tickers including special symbols like M&M.NS and L&T.NS with INR cost basis.',
    simpleVsPro:
      'Available identically in Simple and Pro modes so portfolio maintenance is always one click away.',
    glossaryKeys: ['portfolio_value', 'portfolio_xirr'],
  },
  '/dashboard/ledger': {
    route: '/dashboard/ledger',
    title: 'Ledger & FIFO Lots',
    hub: 'Portfolio & Tax',
    mode: 'simple',
    summary:
      'Full transaction blotter, FIFO tax-lot engine, ₹1.25L LTCG tax-harvest planner, CAMS/KFintech CAS PDF import, and ITR-2 Schedule 112A export.',
    steps: [
      'Import your CAMS/KFintech CAS PDF or record buy/sell trades so every lot carries an exact acquisition date.',
      'Check the Tax Harvest Planner for remaining ₹1.25L annual LTCG exemption and upcoming 365-day STCG-to-LTCG cliff alerts.',
      'Select a financial year in the ITR-2 & TDS card to preview JSON or download Schedule 112A CSV for filing.',
    ],
    indianContext:
      'Applies Indian FIFO lot matching, 20% STCG (<12m), 12.5% LTCG above ₹1.25L exemption, Sec 112A Jan-31-2018 grandfathering, and Sec 194 dividend TDS checks.',
    simpleVsPro:
      'Both modes get full FIFO tax-lot tracking, CAS PDF import, LTCG harvesting, and ITR-2 export.',
    glossaryKeys: ['tax_stcg_ltcg', 'ltcg_harvest', 'sec112a_grandfathering', 'portfolio_xirr'],
  },
  '/dashboard/portfolio': {
    route: '/dashboard/portfolio',
    title: 'Tax & Family View',
    hub: 'Portfolio & Tax',
    mode: 'simple',
    summary:
      'Consolidates holdings with Indian capital-gains tax reports, broker tradebook CSV import, and split/bonus/demerger corporate actions.',
    steps: [
      'Upload a broker tradebook CSV or inspect current holdings and unrealized tax liability by lot.',
      'Log corporate actions (splits, bonuses, or demergers) so historical quantities and cost bases stay adjusted.',
      'Generate the capital-gains summary to verify realized STCG and LTCG before advance tax deadlines.',
    ],
    indianContext:
      'Handles Indian equity splits, bonus issues, demergers, and financial-year (April–March) tax grouping.',
    simpleVsPro:
      'Accessible in Simple Mode via the Portfolio & Tax hub tabs and in Pro Mode directly from the sidebar.',
    glossaryKeys: ['tax_stcg_ltcg', 'statutory_charges'],
  },
  '/dashboard/risk-studio': {
    route: '/dashboard/risk-studio',
    title: 'Risk Studio',
    hub: 'Risk & Crash Lab',
    mode: 'simple',
    summary:
      'Unified multi-model risk canvas showing which holdings drive portfolio volatility, tail crashes (EVT), copula co-movement, and volatility cones.',
    steps: [
      'Inspect Euler Risk Attribution to see whether one or two stocks generate a disproportionate share of your total risk.',
      'Review Extreme Value Theory (EVT) tail metrics and volatility cones to check if current turbulence is historically elevated.',
      'In Pro Mode, toggle the Copula correlation method to Kendall-τ for outlier-resistant crash dependence.',
    ],
    indianContext:
      'Captures fat-tailed NSE mid/small-cap crash correlations where linear Pearson correlation understates downside co-movement.',
    simpleVsPro:
      'Simple Mode shows clean attribution and tail summaries; Pro Mode unlocks Kendall-τ Student-t copula controls and full risk-lab sibling tabs.',
    glossaryKeys: ['risk_score', 'cvar_95', 'kendall_copula'],
  },
  '/dashboard/stress-testing': {
    route: '/dashboard/stress-testing',
    title: 'Stress Testing',
    hub: 'Risk & Crash Lab',
    mode: 'simple',
    summary:
      'Simulates how your current portfolio would react to historic Indian and global crashes (2008 GFC, 2020 COVID, Demonetization, Taper Tantrum) or custom shocks.',
    steps: [
      'Click Run All Scenarios to score your holdings across historical crisis templates.',
      'Toggle Custom Shock to model a bespoke Nifty sell-off percentage and inspect stock-level rupee losses.',
      'Check the Stress Basis Disclosure to review sector elasticity and volatility multipliers used in the estimate.',
    ],
    indianContext:
      'Includes India-specific shock regimes alongside global crises, with loss impacts reported directly in INR.',
    simpleVsPro:
      'Available in Simple Mode as your primary crash check; Pro Mode adds sibling access to GARCH forecasts, concentration, and liquidity labs.',
    glossaryKeys: ['stress_impact', 'max_drawdown', 'cvar_95'],
  },
  '/dashboard/realized-risk': {
    route: '/dashboard/realized-risk',
    title: 'Realized Risk',
    hub: 'Risk & Crash Lab',
    mode: 'pro',
    summary:
      'Measures actual historical Sharpe, Sortino, annualized volatility, VaR, CVaR, and underwater drawdown curves from your book’s realized price history.',
    steps: [
      'Check the Section Provenance bar to confirm the exact measurement date and ticker coverage.',
      'Compare Sharpe and Sortino ratios alongside Max Drawdown to judge whether returns compensated for downside pain.',
      'Inspect the underwater drawdown chart to see recovery durations and peak-to-trough depth.',
    ],
    indianContext:
      'Uses India 91-day T-Bill / RBI repo (~6.5%) as the risk-free hurdle rather than US Treasury rates.',
    simpleVsPro:
      'Pro Quant Lab workspace; hidden from the Simple Mode sidebar to keep everyday navigation focused.',
    glossaryKeys: ['sharpe_ratio', 'sortino_ratio', 'annual_volatility', 'max_drawdown', 'var_95'],
  },
  '/dashboard/forecast-risk': {
    route: '/dashboard/forecast-risk',
    title: 'Forecast Risk (GARCH)',
    hub: 'Risk & Crash Lab',
    mode: 'pro',
    summary:
      'Projects forward volatility, VaR, and Expected Shortfall over custom horizons using asymmetric GJR-GARCH and fat-tailed Student-t shocks.',
    steps: [
      'Adjust the Custom Horizon slider (days) to project short- or medium-term forward Value-at-Risk.',
      'Review GJR-GARCH leverage parameters to see whether sell-offs amplify volatility faster than rallies.',
      'Compare parametric vs. Student-t Expected Shortfall to gauge crash tail exposure.',
    ],
    indianContext:
      'Models volatility clustering common around RBI policy days, Union Budget sessions, and quarterly earnings.',
    simpleVsPro:
      'Pro Quant Lab workspace; accessible via the Risk & Crash Lab hub tabs or CommandBar mnemonic FORECAST / GARCH.',
    glossaryKeys: ['gjr_garch', 'var_95', 'cvar_95'],
  },
  '/dashboard/risk-contribution': {
    route: '/dashboard/risk-contribution',
    title: 'Risk Contribution',
    hub: 'Risk & Crash Lab',
    mode: 'pro',
    summary:
      'Breaks down total portfolio volatility and CVaR tail risk into exact additive Euler contributions per holding.',
    steps: [
      'Sort positions by Volatility Risk Share vs. Capital Weight to spot silent risk hogs.',
      'Compare Marginal VaR and CVaR tail attribution to identify holdings that amplify crash days.',
      'Use these findings in Optimizer or Volatility Sizing to trim oversized risk contributors.',
    ],
    indianContext:
      'Helpful when high-beta PSU, mid-cap, or cyclical NSE names carry 2–3× more risk share than their rupee weight.',
    simpleVsPro:
      'Pro Quant Lab workspace; jump here anytime via Risk & Crash Lab tabs or CommandBar ATTRIB.',
    glossaryKeys: ['cvar_95', 'annual_volatility', 'risk_score'],
  },
  '/dashboard/concentration': {
    route: '/dashboard/concentration',
    title: 'Concentration & HHI',
    hub: 'Risk & Crash Lab',
    mode: 'pro',
    summary:
      'Audits single-stock, sector, and cumulative top-N concentration using the Herfindahl-Hirschman Index (HHI) and Effective Positions (1/HHI).',
    steps: [
      'Review Effective Positions (1/HHI) — a 15-stock portfolio can behave like 4 stocks if weights are skewed.',
      'Check the cumulative top-3 and top-5 weight curve to verify no single sector breaches your comfort cap.',
      'Export the concentration table to CSV for investment committee or personal review records.',
    ],
    indianContext:
      'Flags common Indian portfolio clustering in private banks, IT services, or single promoter groups.',
    simpleVsPro:
      'Pro Quant Lab workspace; summary diversification is shown on /dashboard while full HHI decomposition lives here.',
    glossaryKeys: ['hhi_concentration', 'diversification_score'],
  },
  '/dashboard/liquidity': {
    route: '/dashboard/liquidity',
    title: 'Liquidity & ADV Limits',
    hub: 'Risk & Crash Lab',
    mode: 'pro',
    summary:
      'Estimates days-to-liquidate for every holding based on Average Daily Volume (ADV) participation limits so you never get trapped in illiquid counters.',
    steps: [
      'Inspect the Overall Liquidity Score and weighted days-to-liquidate at 10% ADV participation.',
      'Spot any low-score or unscored micro-cap holdings that could suffer heavy impact cost during an exit.',
      'Verify scored vs. unscored holding coverage before assuming instant exitability.',
    ],
    indianContext:
      'Crucial for NSE/BSE small-cap and SME counters where lower-circuit locks and thin turnover inflate slippage.',
    simpleVsPro:
      'Pro Quant Lab workspace; jump via Risk & Crash Lab tabs or CommandBar LIQ.',
    glossaryKeys: ['adv_liquidity', 'statutory_charges'],
  },
  '/dashboard/volatility-sizing': {
    route: '/dashboard/volatility-sizing',
    title: 'Volatility Sizing',
    hub: 'Risk & Crash Lab',
    mode: 'pro',
    summary:
      'Computes inverse-volatility target weights so calm compounders earn larger allocations and erratic stocks are automatically sized smaller.',
    steps: [
      'Review each holding’s current weight vs. volatility-adjusted target and explicit Buy/Sell/Hold action label.',
      'Check the Net Cash Exposure banner and Turnover Delta to confirm the rebalance stays within budget.',
      'Click Execute Rebalance to inspect the staged trade ticket before committing any changes.',
    ],
    indianContext:
      'Balances high-volatility Indian cyclicals against steadier large-cap defensives without manual spreadsheet sizing.',
    simpleVsPro:
      'Pro Quant Lab workspace; accessible via Risk & Crash Lab tabs or CommandBar VOLSIZE.',
    glossaryKeys: ['annual_volatility', 'statutory_charges'],
  },
  '/dashboard/monte-carlo': {
    route: '/dashboard/monte-carlo',
    title: 'Goal & SIP Planner',
    hub: 'Strategy & Goals',
    mode: 'simple',
    summary:
      'Simulates thousands of market paths to calculate the probability of reaching your financial goal via step-up SIPs after Indian LTCG tax and CPI inflation.',
    steps: [
      'Open the Goal & SIP Planner tab and enter your Monthly SIP (₹), annual step-up %, horizon, and target corpus.',
      'Leave CPI inflation blank to pull live MoSPI inflation or override with your personal inflation assumption.',
      'Run the simulation and aim for ≥80% real post-tax success probability; increase SIP or horizon if below 60%.',
    ],
    indianContext:
      'Deducts 12.5% Indian LTCG above the ₹1.25L exemption and deflates outcomes into today’s INR purchasing power using MoSPI CPI.',
    simpleVsPro:
      'Core Simple Mode planner; Pro Mode adds sibling Strategy & Goals tabs for Optimizer, Walk-Forward Backtest, and Tear-Sheet.',
    glossaryKeys: ['real_post_tax_sip', 'tax_stcg_ltcg'],
  },
  '/dashboard/optimize': {
    route: '/dashboard/optimize',
    title: 'Portfolio Optimizer',
    hub: 'Strategy & Goals',
    mode: 'pro',
    summary:
      'Generates optimal weights across Max Sharpe, Min Volatility, Risk Parity, and Equal Weight strategies with Indian statutory cost & tax-drag previews.',
    steps: [
      'Choose an optimization strategy and optionally enter a New Cash Only (Inflow) amount in ₹ to rebalance without selling winners.',
      'Inspect the Rebalance Cost & Tax Summary to verify STT, stamp duty, and STCG/LTCG drag before acting.',
      'Click Apply these trades to simulate or confirm the generated rebalance ticket.',
    ],
    indianContext:
      'Models exact NSE/BSE delivery charges (STT, stamp duty, exchange fee, SEBI fee, 18% GST) and supports tax-free inflow rebalancing.',
    simpleVsPro:
      'Simple Mode exposes clean strategy selection and New Cash Only rebalancing; Pro Mode unlocks Ledoit-Wolf / OAS covariance shrinkage.',
    glossaryKeys: ['cov_shrinkage', 'inflow_rebalance', 'statutory_charges', 'sharpe_ratio'],
  },
  '/dashboard/backtest': {
    route: '/dashboard/backtest',
    title: 'Walk-Forward Strategy Backtest',
    hub: 'Strategy & Goals',
    mode: 'pro',
    summary:
      'Tests portfolio weighting rules out-of-sample with Point-in-Time (PIT) universe masking, realistic one-way transaction costs, and slippage.',
    steps: [
      'Select Strategy / Weighting, Rebalance Frequency, and realistic Indian Transaction Cost + Slippage in bps.',
      'Keep Point-in-Time (PIT) Universe Masking enabled to prevent look-ahead and survivorship bias.',
      'Click Run Backtest to evaluate CAGR, Sharpe, Sortino, Max Drawdown, Calmar, and turnover.',
    ],
    indianContext:
      'Model ~12–25 bps round-trip NSE delivery friction so backtested alpha survives real Indian statutory costs.',
    simpleVsPro:
      'Pro Quant Lab workspace; launch instantly via Strategy & Goals tabs or CommandBar BTST / BACKTEST.',
    glossaryKeys: ['sharpe_ratio', 'sortino_ratio', 'max_drawdown', 'statutory_charges'],
  },
  '/dashboard/tear-sheet': {
    route: '/dashboard/tear-sheet',
    title: 'Performance Tear-Sheet',
    hub: 'Strategy & Goals',
    mode: 'pro',
    summary:
      'Institutional quantstats-style performance report comparing your book against Nifty 50 across return distributions, rolling metrics, and monthly heatmaps.',
    steps: [
      'Verify coverage and observation window in Section Provenance at the top.',
      'Compare risk-adjusted ratios (Sharpe, Sortino, Calmar) and monthly return consistency vs. Nifty 50.',
      'Use Header Export PDF to generate a downloadable institutional review package.',
    ],
    indianContext:
      'Benchmarked against Nifty 50 with Indian calendar/financial-year performance inspection.',
    simpleVsPro:
      'Pro Quant Lab workspace; jump via Strategy & Goals tabs or CommandBar TEAR.',
    glossaryKeys: ['sharpe_ratio', 'sortino_ratio', 'max_drawdown', 'tri_benchmark'],
  },
  '/dashboard/equity-research': {
    route: '/dashboard/equity-research',
    title: 'Equity Research',
    hub: 'Research & Quant',
    mode: 'simple',
    summary:
      'Bloomberg-style Indian equity terminal with 10–13Y Ind AS financials, quarterly results, promoter/FII/DII shareholding, concalls, and AI Memo.',
    steps: [
      'Search any NSE/BSE ticker (or press Cmd+K and type RELIANCE FA or HDFCBANK OWN).',
      'Switch across Overview, Financials, Shareholding, and Concalls tabs to audit growth, ROE, debt, and pledge trends.',
      'Click AI Memo to synthesize a structured investment research brief grounded in local filings.',
    ],
    indianContext:
      'Built for Indian Ind AS standalone/consolidated statements, SEBI shareholding patterns, and promoter pledge tracking.',
    simpleVsPro:
      'Core Simple Mode research terminal; Pro Mode adds sibling Research & Quant tabs for Screener, Derivatives, Pairs, and Factors.',
    glossaryKeys: ['factor_beta', 'delivery_spike'],
  },
  '/dashboard/mutual-funds': {
    route: '/dashboard/mutual-funds',
    title: 'Mutual Funds Explorer',
    hub: 'Research & Quant',
    mode: 'simple',
    summary:
      'Search AMFI schemes, inspect NAV history and risk metrics, run Portfolio X-Ray stock overlap, and quantify 10-year Regular-vs-Direct TER drag.',
    steps: [
      'Search any AMFI scheme by name or AMC to inspect NAV history, rolling returns, and drawdown.',
      'Open the Portfolio X-Ray tab and click Run Portfolio X-Ray to uncover hidden stock overlap across funds and direct equities.',
      'Check the TER Savings highlight to see how much Regular plan commissions leak over 10 years vs. Direct plans.',
    ],
    indianContext:
      'Powered by AMFI NAVs and Indian scheme disclosures, contrasting Direct vs. Regular expense ratios and ISIN look-through overlap.',
    simpleVsPro:
      'Full AMFI Explorer, X-Ray overlap, and TER drag calculator are available in both Simple and Pro modes.',
    glossaryKeys: ['mf_xray_overlap', 'ter_drag_10y', 'tri_benchmark'],
  },
  '/dashboard/screener-studio': {
    route: '/dashboard/screener-studio',
    title: 'Screener Studio',
    hub: 'Research & Quant',
    mode: 'pro',
    summary:
      'Filter the Indian equity universe using Coffee Can, Magic Formula, quality compounder, and custom multi-factor fundamental screens.',
    steps: [
      'Pick a built-in preset (Coffee Can, Magic Formula, Quality Compounders) or customize fundamental thresholds.',
      'Sort matching stocks by ROE, ROCE, revenue growth, valuation, or market cap.',
      'Click any ticker to open its full Equity Research dossier immediately.',
    ],
    indianContext:
      'Calibrated for Indian corporate accounting (ROCE, promoter holding, debt-to-equity, and Ind AS earnings quality).',
    simpleVsPro:
      'Pro Quant Lab workspace; unlock Pro Mode or use CommandBar EQS / SCREENER.',
    glossaryKeys: ['factor_beta', 'hhi_concentration'],
  },
  '/dashboard/derivatives': {
    route: '/dashboard/derivatives',
    title: 'Derivatives & Options Desk (OMON)',
    hub: 'Research & Quant',
    mode: 'pro',
    summary:
      'Split Call/Put option chain with Black-Scholes & QuantLib American FD pricing, Greeks, IV smile/skew, PCR, Max Pain, and multi-leg payoff builder.',
    steps: [
      'Choose an underlying (e.g. NIFTY or BANKNIFTY) and expiry to inspect OI, PCR, Max Pain, and IV smile skew.',
      'Add legs to the Strategy Payoff Builder (iron condor, straddle, spread) to visualize expiry P&L and breakevens.',
      'Toggle American FD (QuantLib) in the pricer to inspect early-exercise premium alongside European BSM Greeks.',
    ],
    indianContext:
      'Tailored for NSE F&O lot sizes, NIFTY/BANKNIFTY weekly & monthly expiries, and OI-based Max Pain / Put-Call Ratio.',
    simpleVsPro:
      'Pro Quant Lab workspace; jump here directly with CommandBar NIFTY OMON or BANKNIFTY OMON.',
    glossaryKeys: ['option_greeks', 'pcr_max_pain', 'american_early_exercise'],
  },
  '/dashboard/pairs': {
    route: '/dashboard/pairs',
    title: 'Cointegration & Pairs Scanner',
    hub: 'Research & Quant',
    mode: 'pro',
    summary:
      'Scans pairs of stocks for statistical cointegration using Engle-Granger & Johansen rank tests, spread z-scores, and Ornstein-Uhlenbeck half-lives.',
    steps: [
      'Run the cointegration scan across your holdings or sector peers to surface stationary spreads.',
      'Filter for low p-values and practical OU half-lives (typically 5–30 trading days).',
      'Inspect the spread z-score chart to judge whether a pair is stretched beyond ±2σ.',
    ],
    indianContext:
      'Ideal for intra-sector NSE pairs such as private banks, IT majors, or telecom/FMCG peers.',
    simpleVsPro:
      'Pro Quant Lab workspace; launch via Research & Quant tabs or CommandBar PAIRS.',
    glossaryKeys: ['cointegration_half_life', 'annual_volatility'],
  },
  '/dashboard/factor-exposure': {
    route: '/dashboard/factor-exposure',
    title: 'Factor Exposure',
    hub: 'Research & Quant',
    mode: 'pro',
    summary:
      'Decomposes portfolio returns into Market, Size, Value, Momentum, and Quality factor betas alongside systematic vs. idiosyncratic variance.',
    steps: [
      'Review Factor Betas and R² to see how much of your return comes from broad market/style tilts vs. stock picking.',
      'Check whether unintended size or momentum tilts are driving recent outperformance or drawdowns.',
      'Click Help on the page header for model notes and inspect Section Provenance for coverage.',
    ],
    indianContext:
      'Captures Indian market style cycles where Small-Cap, Momentum, and Value factors rotate sharply.',
    simpleVsPro:
      'Pro Quant Lab workspace; jump via Research & Quant tabs or CommandBar FACTOR.',
    glossaryKeys: ['factor_beta', 'sharpe_ratio'],
  },
  '/dashboard/alerts': {
    route: '/dashboard/alerts',
    title: 'Filings, Alerts & Lake Sync',
    hub: 'Macro & Wire',
    mode: 'simple',
    summary:
      'Live wire of NSE/BSE corporate filings, bulk/block deals, local price/drawdown/pledge alert rules, and local data-lake freshness status.',
    steps: [
      'Filter the Corporate Filings & Bulk/Block Deals wire by ticker (or press Cmd+K and type RELIANCE NEWS).',
      'Open the Alerts tab to create local threshold rules for price, drawdown, or promoter pledge spikes.',
      'Check the Lake Sync tab to verify local Parquet/DuckDB freshness and trigger updates.',
    ],
    indianContext:
      'Tracks exchange-disclosed Indian corporate announcements, NSE/BSE bulk & block deals, and promoter pledge alerts locally.',
    simpleVsPro:
      'Core Simple Mode monitoring hub; Pro Mode adds sibling tabs for Macro & FX, NSE Flows, and Market Regime.',
    glossaryKeys: ['delivery_spike', 'adv_liquidity'],
  },
  '/dashboard/macro': {
    route: '/dashboard/macro',
    title: 'India Macro, FX & FPI Flows',
    hub: 'Macro & Wire',
    mode: 'pro',
    summary:
      'Monitors INR FX cross-rates (USD/EUR/GBP/JPY), India 10Y G-Sec sovereign yields, RBI repo policy rates, and monthly NSDL FPI equity/debt flows.',
    steps: [
      'Track USD/INR and 10Y G-Sec yields to gauge macro tailwinds or headwinds for IT, banks, and duration assets.',
      'Inspect RBI policy rate trajectory alongside CPI inflation to assess real interest rates.',
      'Review NSDL FPI sector inflows/outflows to see where foreign institutional capital is rotating.',
    ],
    indianContext:
      'Combines RBI policy & FBIL FX benchmarks with CCIL/G-Sec yields and NSDL FPI flow disclosures.',
    simpleVsPro:
      'Accessible from the Macro & Wire hub tabs in Simple Mode and directly in the sidebar in Pro Mode.',
    glossaryKeys: ['hmm_regime', 'tri_benchmark'],
  },
  '/dashboard/india-flows': {
    route: '/dashboard/india-flows',
    title: 'India Flows & Microstructure',
    hub: 'Macro & Wire',
    mode: 'pro',
    summary:
      'Surfaces NSE delivery-percentage spikes, FII/DII cash-segment flows, and stock-level microstructure liquidity signals.',
    steps: [
      'Scan NSE delivery % spikes to distinguish genuine institutional accumulation from intraday churn.',
      'Compare FII vs. DII net cash flows to read domestic mutual fund support against foreign selling.',
      'Cross-check flagged tickers in Equity Research or Liquidity before sizing a position.',
    ],
    indianContext:
      'Uses NSE Bhavcopy delivery % and provisional FII/DII cash market turnover unique to Indian equities.',
    simpleVsPro:
      'Pro Quant Lab workspace; launch via Macro & Wire tabs or CommandBar FLOWS.',
    glossaryKeys: ['delivery_spike', 'adv_liquidity'],
  },
  '/dashboard/regime': {
    route: '/dashboard/regime',
    title: 'Market Regime (HMM)',
    hub: 'Macro & Wire',
    mode: 'pro',
    summary:
      'Classifies Nifty 50 into Hidden Markov Model regimes (Calm Bull, High-Vol Chop, Crisis Drawdown) and shows how your portfolio behaves in each state.',
    steps: [
      'Check the active HMM regime probability to see whether Nifty is in a low-volatility trend or stressed state.',
      'Review your portfolio’s conditional return and volatility inside each historical regime.',
      'Pair regime shifts with Stress Testing or Volatility Sizing to tighten risk during Crisis states.',
    ],
    indianContext:
      'Trained on Nifty 50 daily return and volatility regimes across Indian bull, sideways, and crisis cycles.',
    simpleVsPro:
      'Pro Quant Lab workspace; accessible via Macro & Wire tabs or CommandBar REGIME.',
    glossaryKeys: ['hmm_regime', 'annual_volatility', 'max_drawdown'],
  },
  '/dashboard/ai-context': {
    route: '/dashboard/ai-context',
    title: 'AI Context Export',
    hub: 'System & Export',
    mode: 'pro',
    summary:
      'Generates a clean, structured JSON or Markdown snapshot of your holdings, risk metrics, and provenance ready to paste into an external LLM.',
    steps: [
      'Choose JSON or Markdown output format depending on your analysis workflow.',
      'Review the generated snapshot to verify holdings, weights, and analytics sections.',
      'Copy or download the file to ask follow-up questions in your preferred AI assistant.',
    ],
    indianContext:
      'Runs 100% locally — your Indian portfolio and tax data stay on your machine until you explicitly copy or export.',
    simpleVsPro:
      'Pro Quant Lab utility; launch anytime via CommandBar AI.',
    glossaryKeys: ['portfolio_value', 'risk_score'],
  },
  '/dashboard/settings': {
    route: '/dashboard/settings',
    title: 'Settings & Data Sources',
    hub: 'System & Export',
    mode: 'simple',
    summary:
      'Configure local data-lake paths, sync jobs, theme preferences, risk-free rate defaults, and system diagnostics.',
    steps: [
      'Verify local SQLite and DuckDB/Parquet lake status and run a Lake Sync when new EOD data is ready.',
      'Adjust display preferences, theme mode, and analytics defaults for your workflow.',
      'Inspect backend health and cache controls if you want to force a clean data reload.',
    ],
    indianContext:
      'Local-first architecture designed for zero cloud lock-in with bfinance-datalake Parquet/DuckDB datasets.',
    simpleVsPro:
      'Pinned at the bottom of the sidebar in both Simple and Pro modes.',
    glossaryKeys: ['portfolio_value'],
  },
};

export const FEATURE_TASKS: FeatureTaskEntry[] = [
  {
    id: 'import-broker-csv',
    question: 'Import my Zerodha, Groww, or Upstox holdings CSV',
    description: 'Upload broker CSV holdings or manually add/edit NSE & BSE positions.',
    route: '/portfolio/manage',
    hub: 'Portfolio & Tax',
    mode: 'simple',
    keywords: ['csv', 'zerodha', 'groww', 'upstox', 'import', 'holdings', 'add position', 'broker'],
  },
  {
    id: 'import-cas-pdf',
    question: 'Import CAMS / KFintech CAS PDF & check Sec 112A grandfathering',
    description: 'Parse local CAS PDF statements into FIFO tax lots with Jan 31, 2018 grandfathering.',
    route: '/dashboard/ledger',
    hub: 'Portfolio & Tax',
    mode: 'simple',
    keywords: ['cas', 'pdf', 'cams', 'kfintech', 'fifo', '112a', 'grandfathering', 'lots'],
  },
  {
    id: 'harvest-ltcg',
    question: 'Harvest ₹1.25L tax-free LTCG & export ITR-2 Schedule 112A',
    description: 'See remaining annual LTCG exemption, 365-day cliff alerts, STCL offsets, and ITR-2 CSV/JSON.',
    route: '/dashboard/ledger',
    hub: 'Portfolio & Tax',
    mode: 'simple',
    keywords: ['ltcg', 'stcg', 'tax', 'harvest', '1.25l', 'itr2', 'itr-2', 'tds', '194'],
  },
  {
    id: 'stress-test-crash',
    question: 'Stress-test my portfolio for a 2008 / COVID crash',
    description: 'Simulate historical crises or a custom Nifty drop and inspect rupee losses per holding.',
    route: '/dashboard/stress-testing',
    hub: 'Risk & Crash Lab',
    mode: 'simple',
    keywords: ['crash', 'stress', '2008', 'covid', 'shock', 'drawdown', 'risk'],
  },
  {
    id: 'plan-sip-goal',
    question: 'Plan a real post-tax Indian SIP & financial goal',
    description: 'Monte Carlo step-up SIP simulator adjusted for Indian LTCG tax and MoSPI CPI inflation.',
    route: '/dashboard/monte-carlo',
    hub: 'Strategy & Goals',
    mode: 'simple',
    keywords: ['sip', 'goal', 'monte carlo', 'retirement', 'inflation', 'cpi', 'corpus'],
  },
  {
    id: 'mf-xray-ter',
    question: 'Check Mutual Fund X-Ray overlap & Regular vs Direct TER drag',
    description: 'Uncover overlapping stocks across AMFI schemes and 10-year commission leakage.',
    route: '/dashboard/mutual-funds',
    hub: 'Research & Quant',
    mode: 'simple',
    keywords: ['mutual fund', 'mf', 'amfi', 'xray', 'x-ray', 'overlap', 'ter', 'regular', 'direct'],
  },
  {
    id: 'research-stock',
    question: 'Research a company’s 10Y Ind AS financials, shareholding & concalls',
    description: 'Bloomberg-style equity terminal with promoter pledge tracking and AI research memo.',
    route: '/dashboard/equity-research',
    hub: 'Research & Quant',
    mode: 'simple',
    keywords: ['stock', 'equity', 'financials', 'ind as', 'concall', 'shareholding', 'promoter', 'fa'],
  },
  {
    id: 'filings-alerts',
    question: 'Track NSE/BSE corporate filings, bulk/block deals & alert rules',
    description: 'Monitor exchange announcements, local price/pledge alerts, and data-lake freshness.',
    route: '/dashboard/alerts',
    hub: 'Macro & Wire',
    mode: 'simple',
    keywords: ['filings', 'news', 'bulk', 'block', 'deals', 'alerts', 'pledge', 'lake'],
  },
  {
    id: 'action-center-decisions',
    question: 'Decide what to buy, trim, tax-harvest, or how much of a stock to buy',
    description: 'Prioritized action tickets, tax-free fresh cash deployment, LTCG cliff alerts, and 4-cap trade sizing.',
    route: '/dashboard/action-center',
    hub: 'Overview',
    mode: 'simple',
    keywords: ['action center', 'decide', 'act', 'buy', 'sell', 'trim', 'fresh cash', 'how much', 'ltcg cliff', 'sizing'],
  },
  {
    id: 'inflow-rebalance',
    question: 'Rebalance my portfolio using New Cash Only (zero tax trigger)',
    description: 'Optimize target weights and allocate fresh SIP cash into underweight holdings.',
    route: '/dashboard/optimize',
    hub: 'Strategy & Goals',
    mode: 'pro',
    keywords: ['rebalance', 'optimize', 'inflow', 'new cash', 'sharpe', 'stt', 'charges'],
  },
  {
    id: 'nifty-options-payoff',
    question: 'Build a Nifty / BankNifty option payoff & check Max Pain / Greeks',
    description: 'Split option chain, IV smile skew, PCR, Max Pain, and QuantLib American FD pricing.',
    route: '/dashboard/derivatives',
    hub: 'Research & Quant',
    mode: 'pro',
    keywords: ['options', 'nifty', 'banknifty', 'omon', 'greeks', 'max pain', 'pcr', 'payoff', 'iv'],
  },
  {
    id: 'walk-forward-backtest',
    question: 'Run a PIT-masked walk-forward strategy backtest',
    description: 'Test weighting rules out-of-sample with realistic Indian transaction costs and slippage.',
    route: '/dashboard/backtest',
    hub: 'Strategy & Goals',
    mode: 'pro',
    keywords: ['backtest', 'btst', 'pit', 'walk-forward', 'strategy', 'cagr', 'calmar'],
  },
  {
    id: 'nse-delivery-flows',
    question: 'Scan NSE delivery % spikes & FII/DII institutional flows',
    description: 'Spot institutional accumulation spikes and monitor NSDL FPI / RBI macro indicators.',
    route: '/dashboard/india-flows',
    hub: 'Macro & Wire',
    mode: 'pro',
    keywords: ['delivery', 'nse', 'fii', 'dii', 'flows', 'microstructure', 'accumulation'],
  },
  {
    id: 'garch-hmm-regime',
    question: 'Check GJR-GARCH volatility forecast & HMM Market Regime',
    description: 'Inspect forward tail VaR/ES and whether Nifty is in a Calm Bull or Crisis regime.',
    route: '/dashboard/forecast-risk',
    hub: 'Risk & Crash Lab',
    mode: 'pro',
    keywords: ['garch', 'forecast', 'var', 'regime', 'hmm', 'volatility', 'tail'],
  },
  {
    id: 'screen-compounders',
    question: 'Screen Indian stocks with Coffee Can & Magic Formula filters',
    description: 'Run fundamental compounder screens and jump straight into Equity Research.',
    route: '/dashboard/screener-studio',
    hub: 'Research & Quant',
    mode: 'pro',
    keywords: ['screener', 'coffee can', 'magic formula', 'compounder', 'eqs', 'filter'],
  },
];

export function getPageGuide(pathname: string): PageGuideEntry | undefined {
  if (!pathname) return undefined;
  const normalized = pathname.length > 1 && pathname.endsWith('/') ? pathname.slice(0, -1) : pathname;
  return PAGE_GUIDES[normalized];
}
