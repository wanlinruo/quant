// 由 python -m quant.api.openapi --ts 生成（make api-types），请勿手改

export type Mode = "sim" | "paper" | "live";

export interface AccountInfo {
  mode: "sim" | "paper" | "live";
  label: string;
  has_data: boolean;
}

export interface AccountPoint {
  date: string;
  cash: number;
  net_liquidation: number;
}

export interface BacktestAnalysis {
  id: number;
  strategy: string;
  status: string;
  start: string;
  end: string;
  error: string | null;
  initial_cash: number | null;
  duration_s: number | null;
  oos_start: string;
  bench_note?: string | null;
  stats?: BtStatOut[];
  series?: BtSeriesOut | null;
  overview?: BtOverviewOut | null;
  returns?: BtReturnsOut | null;
  risk?: BtRiskOut | null;
  params?: BtParamOut[];
  repro?: BtReproOut | null;
}

export interface BacktestCompare {
  note?: string | null;
  start?: string | null;
  end?: string | null;
  skipped?: number[];
  runs?: BtCompareRun[];
  dates?: string[];
  series?: Record<string, (number | null)[]>;
  drawdown?: Record<string, (number | null)[]>;
  metrics?: BtCompareMetric[];
  params?: BtCompareParam[];
  corr?: ((number | null)[])[];
}

export interface BacktestDataStatus {
  source: "yfinance" | "tiingo";
  data_end?: string | null;
  fixed?: Progress | null;
  current?: Progress | null;
  delisted?: Progress | null;
  unavailable?: string[];
  quota?: QuotaOut | null;
  earnings?: "complete" | "partial" | "none" | null;
}

export interface BacktestDefaults {
  strategies: string[];
  universe_options: string[];
  universe: string[];
  safe_asset: string;
  lookback: number;
  top_k: number;
  sma_window: number;
  cash: string;
  commission_per_share: string | null;
  min_commission: string | null;
  slippage: string;
  start: string;
  end: string;
  data_end?: string | null;
  min_start?: string | null;
}

export interface BacktestPositions {
  note?: string | null;
  daily?: BtDailyPosOut[];
  timing?: BtTimingOut[];
  day?: string | null;
  holdings?: BtHoldingOut[];
  longest?: BtLongestOut[];
}

export interface BacktestRunOut {
  id: number;
  strategy: string;
  status: string;
  start: string;
  end: string;
  params: Record<string, unknown>;
  costs: Record<string, string> | null;
  initial_cash: number | null;
  metrics: Record<string, unknown>;
  error: string;
  created_at: string;
  finished_at: string | null;
  robust?: RobustProgressOut | null;
}

export interface BacktestSubmit {
  strategy: string;
  start: string;
  end: string;
  universe: string[];
  safe_asset: string;
  lookback: number;
  top_k: number;
  sma_window: number;
  cash: number | string;
  costs: CostsIn;
  params?: Record<string, unknown> | null;
  robustness?: boolean;
}

export interface BacktestTrades {
  note?: string | null;
  summary?: BtTradesSummary | null;
  trades?: BtTradeOut[];
  by_reason?: BtReasonOut[];
  by_symbol?: BtSymbolOut[];
}

export interface Bar {
  date: string;
  open: number;
  high: number;
  low: number;
  close: number;
  adj_close: number;
  volume: number;
}

export interface BarsOut {
  adjusted: boolean;
  bars: Bar[];
}

export interface BreadthOut {
  advancers: StatOut;
  decliners: StatOut;
  unchanged: StatOut;
  new_highs: StatOut;
  new_lows: StatOut;
  above_50: StatOut;
  above_200: StatOut;
  up_volume_ratio: StatOut;
}

export interface BtBestWorstOut {
  period: string;
  best: number | null;
  best_at: string;
  worst: number | null;
  worst_at: string;
}

export interface BtBetaOut {
  date: string;
  beta: number | null;
}

export interface BtBinOut {
  lo: number;
  hi: number;
  count: number;
}

export interface BtCheckOut {
  label: string;
  passed: boolean | null;
}

export interface BtCompareMetric {
  key: string;
  label: string;
  kind: "pct" | "ratio" | "int";
  scope: "common" | "full";
  values: Record<string, number | null>;
  best: number | null;
}

export interface BtCompareParam {
  key: string;
  values: Record<string, unknown>;
  differs: boolean;
}

export interface BtCompareRun {
  id: number;
  strategy: string;
  start: string;
  end: string;
}

export interface BtDailyPosOut {
  date: string;
  cash: number;
  sleeves: Record<string, number>;
  timing_factor: number | null;
}

export interface BtEpisodeOut {
  start: string;
  trough: string;
  end: string | null;
  depth: number | null;
  down_days: number;
  recovery_days: number | null;
  qqq: number | null;
}

export interface BtHoldingOut {
  symbol: string;
  sleeve: string;
  weight: number;
}

export interface BtLongestOut {
  symbol: string;
  sleeve: string;
  days: number;
  open_date: string;
  close_date: string | null;
}

export interface BtMonthRowOut {
  year: number;
  months: (number | null)[];
  year_total: number | null;
  qqq_year: number | null;
}

export interface BtOverviewOut {
  checks: BtCheckOut[];
  split: Record<string, Record<string, Record<string, unknown> | null>>;
  yearly: BtYearOut[];
}

export interface BtParamOut {
  key: string;
  value: unknown;
  default: unknown;
  changed: boolean;
}

export interface BtReasonOut {
  reason: string;
  count: number;
  win_rate: number | null;
  avg_ret: number | null;
  pnl: number;
}

export interface BtReproOut {
  source: string | null;
  data_end: string | null;
  coverage: unknown;
  command: string;
  code_version?: string | null;
  log?: string[];
}

export interface BtReturnsOut {
  monthly: BtMonthRowOut[];
  distribution: BtBinOut[];
  best_worst: BtBestWorstOut[];
  rolling: BtRollingOut[];
  sleeves?: BtSleevesOut | null;
}

export interface BtRiskOut {
  episodes: BtEpisodeOut[];
  capture: Record<string, number | null>;
  table: BtRowOut[];
  rolling_beta: BtBetaOut[];
  tail: BtRowOut[];
  timing?: BtTimingOut[];
}

export interface BtRollingOut {
  date: string;
  ret: number | null;
  sharpe: number | null;
}

export interface BtRowOut {
  label: string;
  value: number | null;
  qqq?: number | null;
}

export interface BtSeriesOut {
  dates: string[];
  strategy: number[];
  qqq: (number | null)[] | null;
  spy: (number | null)[] | null;
  drawdown: number[];
  qqq_drawdown: (number | null)[] | null;
}

export interface BtSleevesOut {
  dates: string[];
  series: Record<string, number[]>;
}

export interface BtStatOut {
  key: string;
  label: string;
  value: number | null;
  qqq: number | null;
  kind: "pct" | "ratio" | "int";
}

export interface BtSymbolOut {
  symbol: string;
  trades: number;
  pnl: number;
  win_rate: number | null;
  days: number;
}

export interface BtTimingOut {
  start: string;
  end: string;
  days: number;
  factor: number;
  ret: number | null;
  est_full: number | null;
  saved: number | null;
}

export interface BtTradeOut {
  seq: number;
  symbol: string;
  sleeve: string;
  open_date: string;
  open_price: number;
  close_date: string | null;
  close_price: number | null;
  qty: number;
  ret: number | null;
  pnl: number;
  exit_reason: string | null;
  days: number;
  adjustments: Record<string, unknown>[];
}

export interface BtTradeRef {
  symbol: string;
  pnl: number;
  ret: number | null;
}

export interface BtTradesSummary {
  trades: number;
  closed: number;
  win_rate: number | null;
  profit_factor: number | null;
  avg_days: number | null;
  avg_ret: number | null;
  best: BtTradeRef | null;
  worst: BtTradeRef | null;
}

export interface BtYearOut {
  year: number;
  strategy: number | null;
  qqq: number | null;
}

export interface CalItemOut {
  time: string;
  date_only: boolean;
  kind: "econ" | "earnings" | "fomc";
  title: string;
  impact: number;
  actual: string | null;
  forecast: string | null;
  previous: string | null;
  symbols: string[];
  held: boolean;
  session: string | null;
}

export interface CalendarDayOut {
  date: string;
  pnl: number | null;
  ret: number | null;
}

export interface CandleOut {
  date: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume?: number | null;
}

export interface ClosedTradeOut {
  symbol: string;
  open_date: string;
  close_date: string;
  qty: number;
  open_price: number;
  close_price: number;
  pnl: number;
  ret: number;
  days: number;
}

export interface ClosedTradesOut {
  trades: ClosedTradeOut[];
  stats: TradeStatsOut;
}

export interface CompareCurvePoint {
  date: string;
  paper_nav?: number | null;
  live_nav?: number | null;
  paper_nlv?: number | null;
  live_nlv?: number | null;
  diff_pct?: number | null;
}

export interface CompareExecutionRow {
  trade_date: string;
  strategy: string;
  symbol: string;
  side: "BUY" | "SELL";
  paper: CompareSideFill;
  live: CompareSideFill;
  price_diff_pct?: number | null;
}

export interface CompareHoldingRow {
  symbol: string;
  paper_qty?: number | null;
  live_qty?: number | null;
  paper_weight?: number | null;
  live_weight?: number | null;
  weight_diff?: number | null;
}

export interface CompareSideFill {
  status: "filled" | "unfilled";
  filled_qty?: number;
  avg_price?: number | null;
  reference_price?: number | null;
  slippage?: number | null;
  commission?: number | null;
}

export interface ContributionRow {
  symbol: string;
  sleeve: "momentum" | "swing" | "both" | "exit" | null;
  pnl: number;
}

export interface CostsIn {
  commission_per_share: number | string | null;
  min_commission: number | string | null;
  slippage: number | string;
}

export interface DataStatusRow {
  symbol: string;
  last_date: string | null;
  rows: number;
  sources: string;
  last_ingested: string | null;
  ok: boolean;
  issues: string;
}

export interface EarningsMove {
  date: string;
  move: number | null;
}

export interface EarningsOut {
  next: string | null;
  held_through: boolean;
  history: EarningsMove[];
}

export interface EquityPoint {
  run_id: number;
  date: string;
  equity: number;
  drawdown: number;
}

export interface FailureOut {
  time: string;
  source: string;
  message: string;
}

export interface FillOut {
  filled_at: string;
  symbol: string;
  side: string;
  qty: number;
  price: number;
  commission: number;
}

export interface HTTPValidationError {
  detail?: ValidationError[];
}

export interface HeatCellOut {
  symbol: string;
  name: string | null;
  sector: string | null;
  market_cap: number;
  ret: number | null;
}

export interface HoldingRow {
  symbol: string;
  sleeve: "momentum" | "swing" | "both" | "exit" | null;
  qty: number;
  avg_cost: number;
  price: number | null;
  change_pct: number | null;
  market_value: number;
  weight: number | null;
  target_weight: number;
  deviation: number | null;
  unrealized_pnl: number | null;
  state: "ok" | "near" | "exit" | null;
  state_note: string;
  next_earnings: string | null;
  holding_days: number;
}

export interface IntradayOut {
  session: "pre" | "regular" | "post" | "overnight" | "closed";
  session_text: string;
  as_of?: string | null;
  stale?: boolean;
  source?: string;
  note?: string;
  quotes?: IntradayQuoteOut[];
  positions?: IntradayPositionOut[];
  day_pnl?: number | null;
  snapshot_date?: string | null;
  complete?: boolean;
  missing_symbols?: string[];
  stale_symbols?: string[];
  market_value?: number | null;
}

export interface IntradayPositionOut {
  symbol: string;
  qty: number;
  price: number | null;
  quote_time?: string | null;
  stale?: boolean;
  change_pct?: number | null;
  day_pnl?: number | null;
  traded_today?: boolean;
}

export interface IntradayQuoteOut {
  symbol: string;
  price: number;
  prev_close?: number | null;
  change_pct?: number | null;
  quote_time: string;
}

export interface JobStatusOut {
  mode: "sim" | "paper" | "live";
  job_name: string;
  trade_date: string;
  status: string;
  started_at: string;
  finished_at: string | null;
  error: string;
}

export interface KeyStatsOut {
  volume_ratio: number | null;
  beta_1y: number | null;
  vol_20d: number | null;
  from_high: number | null;
  to_ma120: number | null;
  next_earnings: string | null;
  days_to_earnings: number | null;
}

export interface MarketCalendar {
  status: "ok" | "pending";
  generated_at?: string | null;
  released?: CalItemOut[];
  upcoming?: CalItemOut[];
}

export interface MarketNews {
  status: "ok" | "pending";
  generated_at?: string | null;
  items?: NewsItemOut[];
}

export interface MarketOverview {
  status: "ok" | "pending";
  as_of?: string | null;
  stale?: boolean;
  generated_at?: string | null;
  members?: number;
  coverage?: number | null;
  strip?: TickerItemOut[];
  highlights?: string;
  breadth?: BreadthOut | null;
  styles?: StylePairOut[];
  sectors?: SectorRowOut[];
  movers?: MoverOut[];
  heatmap?: Record<string, HeatCellOut[]>;
  index_candles?: Record<string, CandleOut[]>;
  macro?: TickerItemOut[];
  sector_periods?: Record<string, Record<string, number | null>>;
  intraday?: boolean;
  intraday_time?: string | null;
  intraday_time_start?: string | null;
  session?: "pre" | "regular" | "post" | "overnight" | "closed";
  quote_delayed?: boolean;
}

export interface Meta {
  trading_mode: "sim" | "paper" | "live";
  broker: string;
  database_configured: boolean;
  accounts: AccountInfo[];
  default_account: "sim" | "paper" | "live";
  data_as_of: string | null;
}

export interface MetricOut {
  key: string;
  label: string;
  kind: "ratio" | "pct";
  value: number | null;
}

export interface MoverOut {
  symbol: string;
  name: string | null;
  sector: string | null;
  market_cap: number | null;
  close: number;
  change_pct: number;
  volume_ratio: number | null;
  signals: string[];
  spark: number[];
  held?: boolean;
  reason?: NewsRefOut | null;
}

export interface NewsItemOut {
  time: string;
  headline: string;
  source: string;
  url: string;
  tags: string[];
  category: "macro" | "company" | "earnings";
}

export interface NewsRefOut {
  headline: string;
  source: string;
  time: string;
  url: string;
}

export interface OrderOut {
  created_at: string;
  client_order_id: string;
  symbol: string;
  side: string;
  order_type: string;
  qty: number;
  limit_price: number | null;
  reference_price: number | null;
  status: string;
  filled_qty: number;
  avg_fill_price: number | null;
  reason: string;
}

export interface ParamField {
  key: string;
  group: string | null;
  type: "int" | "float" | "str" | "bool" | "list";
  default: unknown;
}

export interface PeerOut {
  symbol: string;
  name: string | null;
  market_cap: number | null;
  d1: number | null;
  ytd: number | null;
}

export interface PerfPoint {
  date: string;
  nav: number;
  portfolio: number;
  qqq: number | null;
  spy: number | null;
  drawdown: number;
}

export interface PerformanceOut {
  points: PerfPoint[];
  rebalance_dates: string[];
}

export interface PeriodOut {
  start: string;
  end: string;
}

export interface PortfolioCompareOut {
  status: "ready" | "no_baseline" | "missing_data" | "flat_position";
  note?: string;
  paper_state: "ready" | "no_baseline" | "flat_position";
  live_state: "ready" | "no_baseline" | "flat_position";
  paper_as_of?: string | null;
  live_as_of?: string | null;
  common_start?: string | null;
  curve?: CompareCurvePoint[];
  holdings?: CompareHoldingRow[];
  executions?: CompareExecutionRow[];
}

export interface PortfolioOverview {
  as_of: string | null;
  net_liquidation: number | null;
  cash: number | null;
  summary: PortfolioSummaryOut;
  risk: RiskOut;
  top5: number | null;
  max_single: number | null;
  exposure: number | null;
  timing: TimingOut | null;
  allocation: SleeveAlloc[];
  earnings_next_week: string[];
  reconcile: ReconcileOut;
}

export interface PortfolioSummaryOut {
  today_pnl: number | null;
  today_return: number | null;
  total_return: number | null;
  qqq_return: number | null;
  spy_return: number | null;
  max_drawdown: number | null;
  current_drawdown: number | null;
  ann_vol: number | null;
  sharpe: number | null;
}

export interface Position {
  snapshot_date: string;
  symbol: string;
  qty: number;
  avg_cost: number;
  market_value: number;
}

export interface PreviewRow {
  side: "BUY" | "SELL";
  symbol: string;
  sleeve: "momentum" | "swing" | "both" | "exit" | null;
  qty: number;
  weight_from: number;
  weight_to: number;
  reason: string;
}

export interface Progress {
  done: number;
  total: number;
}

export interface QueueStatus {
  queued?: number;
  running?: number;
  done?: number;
  failed?: number;
}

export interface QuotaOut {
  hour_used: number;
  hour_limit: number;
  day_used: number;
  day_limit: number;
  month: string;
  month_symbols: number;
  month_limit: number;
}

export interface QuoteOut {
  close: number;
  change: number | null;
  change_pct: number | null;
  open: number;
  high: number;
  low: number;
  volume: number;
  turnover: number;
  high_52w: number;
  low_52w: number;
  ret_1m: number | null;
  ytd: number | null;
}

export interface RankPoint {
  date: string;
  rank: number | null;
}

export interface RbCellOut {
  x: number;
  y: number;
  label: string;
  run_id?: number | null;
  status: string;
  metrics?: RbMetricsOut | null;
  center?: boolean;
  error?: string | null;
}

export interface RbGridOut {
  x_label: string;
  y_label: string;
  x_values: string[];
  y_values: string[];
  cells: RbCellOut[];
}

export interface RbMetricsOut {
  cagr?: number | null;
  sharpe?: number | null;
  max_drawdown?: number | null;
}

export interface RbRowOut {
  label: string;
  run_id?: number | null;
  status: string;
  metrics?: RbMetricsOut | null;
  passed?: boolean | null;
  base?: boolean;
  error?: string | null;
}

export interface RbWfOut {
  train_years: number;
  note?: string;
  segments?: RbWfSegOut[];
  strategy?: RbMetricsOut | null;
  base?: RbMetricsOut | null;
}

export interface RbWfSegOut {
  year: number;
  chosen: string;
  test_return: number;
  base_return: number;
}

export interface RebalancePreview {
  signal_date: string | null;
  rows: PreviewRow[];
  turnover: number;
  est_commission: number | null;
  missing_prices?: string[];
}

export interface ReconcileOut {
  trading_enabled: boolean;
  last_report_status: string | null;
}

export interface RelationOut {
  held: boolean;
  weight: number | null;
  sleeve: "momentum" | "swing" | "both" | "exit" | null;
  momentum_rank: number | null;
  universe_size: number | null;
  in_sp500: boolean;
  swing_universe: boolean;
  prev_holding: string | null;
  next_holding: string | null;
}

export interface RiskOut {
  beta_spy: number | null;
  corr_qqq: number | null;
  var95_1d: number | null;
}

export interface RobustProgressOut {
  total: number;
  done: number;
  failed: number;
  queued: number;
  running: number;
}

export interface RobustnessOut {
  status: "not_requested" | "pending" | "done";
  note?: string;
  progress?: RobustProgressOut | null;
  grid?: RbGridOut | null;
  neighbors?: RbRowOut[];
  neighbors_verdict?: boolean | null;
  neighbors_note?: string;
  walk_forward?: RbWfOut | null;
  costs?: RbRowOut[];
  starts?: RbRowOut[];
}

export interface SectorRowOut {
  symbol: string;
  name: string;
  as_of?: string | null;
  d1: number | null;
  w1: number | null;
  m1: number | null;
  ytd: number | null;
  rel_spy_d1: number | null;
  spark: number[];
}

export interface SignalOut {
  mode: "sim" | "paper" | "live";
  strategy: string;
  signal_date: string;
  data_as_of: string;
  target_weights: Record<string, number>;
  detail?: Record<string, unknown> | null;
}

export interface SleeveAlloc {
  sleeve: "momentum" | "swing" | "cash" | "other";
  actual: number;
  target: number | null;
}

export interface StatOut {
  value: number | null;
  prev: number | null;
}

export interface StockExtras {
  symbol: string;
  covered: boolean;
  in_sp500?: boolean;
  name?: string | null;
  sector?: string | null;
  sub_industry?: string | null;
  market_cap?: number | null;
  sector_etf?: string | null;
  sector_periods?: Record<string, number | null>;
  sector_as_of?: string | null;
  peers?: PeerOut[];
  metrics?: MetricOut[];
  metrics_updated?: string | null;
  news?: NewsItemOut[];
  news_updated?: string | null;
}

export interface StockProfile {
  symbol: string;
  as_of: string | null;
  adjusted: boolean;
  quote: QuoteOut | null;
  relation: RelationOut;
  periods: Record<string, number | null>;
  periods_qqq: Record<string, number | null>;
  key_stats: KeyStatsOut;
  technicals: TechnicalsOut;
  swing: SwingCheckOut;
  rank_history: RankPoint[];
  earnings: EarningsOut;
  holding_periods: PeriodOut[];
  trades: FillOut[];
}

export interface StylePairOut {
  key: string;
  label: string;
  long: string;
  short: string;
  d1: number | null;
  m1: number | null;
}

export interface SubmitResult {
  id: number;
}

export interface SwingCheckOut {
  trend_up: boolean | null;
  above_support: boolean | null;
  dist_exit: number | null;
}

export interface SysAttemptOut {
  attempt: number;
  started_at: string;
  finished_at: string | null;
  duration_s: number | null;
  result: string;
  error: string | null;
}

export interface SysBannerOut {
  level: "ok" | "warn" | "error";
  items?: SysItemOut[];
}

export interface SysCardOut {
  key: string;
  label: string;
  value: string;
  sub?: string;
  level?: "ok" | "warn" | "error" | "info";
}

export interface SysCellOut {
  date: string;
  status: "success" | "retry_success" | "failed" | "running" | "missing" | "pending" | "blocked" | "na";
  attempts?: number;
  duration_s?: number | null;
}

export interface SysContainerOut {
  name: string;
  state?: string | null;
  status?: string | null;
  cpu_pct?: number | null;
  mem_bytes?: number | null;
  mem_limit?: number | null;
  started_at?: string | null;
  restarts?: number | null;
  stale?: boolean;
}

export interface SysDayOut {
  date: string;
  weekday: string;
  tags?: string[];
}

export interface SysDiskOut {
  used?: number | null;
  total?: number | null;
  per_day?: number | null;
  days_left?: number | null;
  note?: string;
}

export interface SysEventOut {
  time: string;
  level: "info" | "warn" | "error";
  text: string;
}

export interface SysGridOut {
  dates: string[];
  jobs: SysJobRowOut[];
}

export interface SysItemOut {
  level: "ok" | "warn" | "error";
  text: string;
  command?: string | null;
}

export interface SysJobRowOut {
  job: string;
  cells: SysCellOut[];
  success_rate: number | null;
  avg_s: number | null;
}

export interface SysQueueOut {
  queued?: number;
  running?: number;
  done?: number;
  failed?: number;
  current_id?: number | null;
  current_strategy?: string | null;
  current_started?: string | null;
  last_finished?: string | null;
}

export interface SysResourceOut {
  key: string;
  label: string;
  value?: number | null;
  text?: string;
  level?: "ok" | "warn" | "error" | "info";
  series?: (number | null)[];
}

export interface SysResourcesOut {
  sampled_at?: string | null;
  version?: string | null;
  cards?: SysResourceOut[];
  containers?: SysContainerOut[];
  trends?: SysTrendOut;
  disk?: SysDiskOut;
  items?: SysItemOut[];
}

export interface SysRiskOut {
  label: string;
  used?: number | null;
  limit?: number | null;
  kind?: "pct" | "usd" | "int" | "text";
  text?: string;
}

export interface SysSchedulerOut {
  mode: "sim" | "paper" | "live";
  service: string;
  role: "full" | "account_only";
  container_state?: string | null;
  container_status?: string | null;
  stale?: boolean;
  trading_enabled?: boolean;
  halt_reason?: string | null;
  last_job?: string | null;
  last_job_status?: string | null;
  last_job_date?: string | null;
  last_job_finished?: string | null;
}

export interface SysSourceOut {
  key: string;
  label: string;
  status: "ok" | "stale" | "pending" | "warn";
  updated?: string | null;
  detail?: string;
  progress?: number | null;
}

export interface SysTodayOut {
  job: string;
  planned_at: string;
  trade_date?: string | null;
  status: string;
  duration_s?: number | null;
  error?: string | null;
}

export interface SysTrendOut {
  times?: string[];
  cpu?: (number | null)[];
  mem?: (number | null)[];
  disk?: (number | null)[];
}

export interface SystemOverview {
  mode: string;
  today: string;
  banner: SysBannerOut;
  cards?: SysCardOut[];
  grid?: SysGridOut | null;
  timeline?: SysTodayOut[];
  sources?: SysSourceOut[];
  risk?: SysRiskOut[];
  upcoming?: SysDayOut[];
  events?: SysEventOut[];
  queue?: SysQueueOut | null;
  resources?: SysResourcesOut | null;
  schedulers?: SysSchedulerOut[];
}

export interface TechnicalsOut {
  rsi14: number | null;
  atr14_pct: number | null;
  rs_20d: number | null;
  rs_60d: number | null;
  ma10: number | null;
  ma20: number | null;
  ma120: number | null;
  dist_ma10: number | null;
  dist_ma20: number | null;
  dist_ma120: number | null;
}

export interface TickerItemOut {
  symbol: string;
  label: string;
  close: number | null;
  change: number | null;
  change_pct: number | null;
  spark: number[];
  as_of?: string | null;
  note?: string;
  unit?: "price" | "yield";
}

export interface TimingOut {
  factor: number;
  vol_symbol: string;
  vol_20d: number | null;
  threshold: number;
}

export interface TradeStatsOut {
  count: number;
  win_rate: number | null;
  avg_pnl: number | null;
  avg_slippage: number | null;
}

export interface ValidationError {
  loc: (string | number)[];
  msg: string;
  type: string;
  input?: unknown;
  ctx?: Record<string, unknown>;
}
