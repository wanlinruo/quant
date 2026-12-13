import { useMemo, useState, type ReactNode } from "react";
import { Link, useNavigate, useParams } from "react-router";
import type { BarsOut, StockExtras, StockProfile } from "../api/types";
import { ApiState } from "../components/ApiState";
import { EmptyState } from "../components/EmptyState";
import { Cell, Grid } from "../components/Grid";
import { Panel } from "../components/Panel";
import { RangeBar } from "../components/RangeBar";
import { StockNews } from "../components/StockNews";
import { Tabs } from "../components/Tabs";
import { CandleChart, type TradeMark } from "../charts/CandleChart";
import { useApi } from "../hooks/useApi";
import { toCandles } from "../lib/candles";
import { compact, num, pct, qty, signedPct } from "../lib/format";
import { etParts, etYearsAgo, formatDateTimeET, toETDate } from "../lib/time";
import { useShell } from "../shell";

const YEARS = [1, 2, 3, 5, 10, 20];
const MAS = [10, 20, 120];
const PERIOD_KEYS = ["1D", "1W", "1M", "3M", "6M", "YTD", "1Y"] as const;
const PERIOD_TEXT: Record<string, string> = { "1D": "1日", "1W": "1周", "1M": "1月", "3M": "3月", "6M": "6月", YTD: "今年", "1Y": "1年" };
const SLEEVE_TEXT: Record<string, string> = { momentum: "动量仓", swing: "波段仓", both: "波段+动量", exit: "待卖出" };

function tone(v: number | null | undefined): string {
  return v == null || v === 0 ? "" : v > 0 ? "up" : "down";
}

function sp(v: number | null | undefined, digits = 2): string {
  return v == null ? "—" : signedPct(v, digits);
}

function updatedAt(value: string): string {
  const { date, time } = etParts(value);
  return `更新于 ${date.slice(5)} ${time} ET`;
}

const UNCOVERED = "仅覆盖标普 500 成分股与持仓";

/** 估值、新闻、同板块：未覆盖、已取到但为空、尚未取到时的说明；有数据时为 null。 */
function extrasNote(x: StockExtras | null, has: boolean, pending: string, empty?: string | false): ReactNode {
  if (x && !x.covered) return <EmptyState note={UNCOVERED} />;
  if (!has && empty) return <EmptyState note={empty} />;
  if (!has) return <EmptyState kind="pending" note={x ? pending : undefined} />;
  return null;
}

function yesNo(v: boolean | null | undefined, yes: string, no: string): ReactNode {
  if (v == null) return <span className="muted">—</span>;
  return <span className={`pill ${v ? "ok" : "err"}`}>{v ? yes : no}</span>;
}

/** 个股详情页（设计 5.4）：报价头部 + 区间表现 + 日线 + 我的策略；右栏关键数据与财报。 */
export function StockPage() {
  const symbol = (useParams().symbol ?? "").toUpperCase();
  const { account } = useShell();
  const navigate = useNavigate();
  const [years, setYears] = useState(2);
  const [adjust, setAdjust] = useState(false);
  const [tab, setTab] = useState<"strategy" | "news" | "earnings" | "backtest">("strategy");
  const [focus, setFocus] = useState<string | null>(null);
  const start = useMemo(() => etYearsAgo(years), [years]);
  const res = useApi<BarsOut>(`/api/market/bars/${encodeURIComponent(symbol)}`, { start });
  const prof = useApi<StockProfile>(`/api/stock/${encodeURIComponent(symbol)}/profile`, { mode: account });
  const ext = useApi<StockExtras>(`/api/stock/${encodeURIComponent(symbol)}/extras`);
  const p = prof.data;
  const x = ext.data;
  const news = x?.news ?? [];
  const metrics = x?.metrics ?? [];
  const peers = x?.peers ?? [];
  const newsUpd = x?.news_updated ? updatedAt(x.news_updated) : null;
  const list = res.data?.bars;

  const candles = useMemo(() => toCandles(list ?? [], adjust), [list, adjust]);
  const trades = useMemo<TradeMark[]>(
    () => (p?.trades ?? []).map((t) => ({ date: toETDate(t.filled_at), side: t.side === "BUY" ? "BUY" : "SELL" })),
    [p],
  );
  const earningsDates = useMemo(() => [...(p?.earnings.history.map((e) => e.date) ?? []), ...(p?.earnings.next ? [p.earnings.next] : [])], [p]);
  const periods = useMemo(() => p?.holding_periods ?? [], [p]);
  const last = list?.at(-1);
  const prev = list && list.length > 1 ? list.at(-2) : undefined;
  const q = p?.quote;
  const rel = p?.relation;
  const link = (sym: string) => ({ pathname: `/stock/${sym}`, search: `?account=${account}` });

  return (
    <div className="page">
      {prof.error && <div className="error-box" role="alert">个股资料请求失败：{prof.error.message}</div>}
      {ext.error && <div className="error-box" role="alert">扩展数据请求失败：{ext.error.message}</div>}
      <Grid>
        <Cell span={12}>
          <section className="panel">
            <div className="quote-h">
              <button type="button" className="btn2" onClick={() => navigate(-1)}>返回</button>
              <h1 style={{ margin: 0, fontSize: 22, color: "#fff" }}>{symbol}</h1>
              {last && (
                <>
                  <span className="num" style={{ fontSize: 26, color: "#fff", fontWeight: 700 }}>{num(last.close)}</span>
                  {prev && <span className={`num ${tone(last.close - prev.close)}`} style={{ fontSize: 15 }}>{signedPct(last.close / prev.close - 1)}</span>}
                  <span className="muted sm">{last.date} 收盘</span>
                </>
              )}
              {rel && (
                <span className="chips-row">
                  <span className={`chip2${rel.held ? " on" : ""}`}>
                    {rel.held ? `持有中 · ${rel.sleeve ? SLEEVE_TEXT[rel.sleeve] ?? rel.sleeve : "—"} · ${pct(rel.weight, 1)}` : "未持有"}
                  </span>
                  {rel.momentum_rank != null && <span className="chip2">动量排名 {rel.momentum_rank} / {rel.universe_size ?? "—"}</span>}
                  {rel.in_sp500 && <span className="chip2">标普 500 成分</span>}
                  {rel.swing_universe && <span className="chip2">波段股票池</span>}
                </span>
              )}
              <span style={{ flex: 1 }} />
              {rel?.prev_holding && <Link to={link(rel.prev_holding)}>‹ 上一只 {rel.prev_holding}</Link>}
              {rel?.next_holding && <Link to={link(rel.next_holding)}>下一只 {rel.next_holding} ›</Link>}
            </div>
            {q && (
              <div className="quote-stats muted" style={{ marginTop: 8 }}>
                <span>开 <b className="num">{num(q.open)}</b></span>
                <span>高 <b className="num">{num(q.high)}</b></span>
                <span>低 <b className="num">{num(q.low)}</b></span>
                <span>量 <b className="num">{compact(q.volume)}</b></span>
                <span>额 <b className="num">${compact(q.turnover)}</b></span>
                <span>52 周 <b className="num">{num(q.low_52w)} – {num(q.high_52w)}</b></span>
                <span>1 月 <b className={`num ${tone(q.ret_1m)}`}>{sp(q.ret_1m)}</b></span>
                <span>今年 <b className={`num ${tone(q.ytd)}`}>{sp(q.ytd)}</b></span>
              </div>
            )}
          </section>
        </Cell>
      </Grid>
      <Grid>
        <Cell span={9}>
          <div style={{ display: "flex", flexDirection: "column", gap: 12, height: "100%" }}>
            <Panel title="区间表现" right={<span className="muted sm">对比纳指 100（QQQ）</span>}>
              {p && Object.keys(p.periods).length ? (
                <table className="dt compact">
                  <thead>
                    <tr><th scope="col" />{PERIOD_KEYS.map((k) => <th key={k} scope="col" className="r">{PERIOD_TEXT[k]}</th>)}</tr>
                  </thead>
                  <tbody>
                    <tr><td>{symbol}</td>{PERIOD_KEYS.map((k) => <td key={k} className={`r num ${tone(p.periods[k])}`}>{sp(p.periods[k])}</td>)}</tr>
                    <tr><td className="muted">QQQ</td>{PERIOD_KEYS.map((k) => <td key={k} className={`r num ${tone(p.periods_qqq[k])}`}>{sp(p.periods_qqq[k])}</td>)}</tr>
                    {x?.sector_etf ? (
                      <tr>
                        <td className="muted">{`板块 ETF · ${x.sector_etf} ${x.sector ?? ""}`}{x.sector_as_of && p.as_of && x.sector_as_of !== p.as_of && <span className="pill warn" style={{ marginLeft: 6 }}>截至 {x.sector_as_of.slice(5)}</span>}</td>
                        {PERIOD_KEYS.map((k) => {
                          const v = x.sector_periods?.[k];
                          return <td key={k} className={`r num ${tone(v)}`}>{sp(v)}</td>;
                        })}
                      </tr>
                    ) : (
                      <tr><td className="muted">板块 ETF</td><td colSpan={PERIOD_KEYS.length} className="r muted">{x ? "—" : "数据接入中"}</td></tr>
                    )}
                  </tbody>
                </table>
              ) : (
                <EmptyState />
              )}
            </Panel>
            <Panel
              title="日线"
              right={
                <span style={{ display: "flex", gap: 6, alignItems: "center" }}>
                  {res.data && !res.data.adjusted && <span className="pill hold">未复权</span>}
                  <span className="sm"><span style={{ color: "#f5a623" }}>MA10</span> <span style={{ color: "#22d3ee" }}>MA20</span> <span style={{ color: "#a855f7" }}>MA120</span></span>
                  {YEARS.map((y) => (
                    <button key={y} type="button" className="btn2" aria-pressed={y === years} onClick={() => setYears(y)}>{y}年</button>
                  ))}
                  <label className="sm"><input type="checkbox" checked={adjust} onChange={(e) => setAdjust(e.target.checked)} /> 含分红复权</label>
                </span>
              }
            >
              <ApiState result={res} emptyWhen={(d) => d.bars.length === 0}>
                {() => <CandleChart height={420} bars={candles} mas={MAS} periods={periods} trades={trades} earnings={earningsDates} focus={focus} />}
              </ApiState>
            </Panel>
            <Panel
              grow
              title={tab === "strategy" ? "我的策略" : tab === "news" ? "新闻" : tab === "earnings" ? "财报" : "回测中的表现"}
              right={<Tabs ariaLabel="个股详情标签" tabs={[{ key: "strategy", label: "我的策略" }, { key: "news", label: "新闻" }, { key: "earnings", label: "财报" }, { key: "backtest", label: "回测中的表现" }]} value={tab} onChange={setTab} />}
            >
              {tab === "strategy" && <StrategyTab p={p} account={account} focus={focus} onFocus={setFocus} />}
              {tab === "news" && (extrasNote(x, news.length > 0, "每天收盘后更新", !!x?.news_updated && "近 7 天无相关新闻") ?? <StockNews items={news} testId="stock-news-tab" />)}
              {tab === "earnings" && <EarningsHistory p={p} />}
              {tab === "backtest" && <EmptyState kind="pending" note="随回测页上线（#67）" />}
            </Panel>
          </div>
        </Cell>
        <Cell span={3}>
          <div style={{ display: "flex", flexDirection: "column", gap: 12, height: "100%" }}>
            <Panel title="关键数据">
              {p && q ? (
                <>
                  <RangeBar low={q.low_52w} high={q.high_52w} value={q.close} />
                  <table className="dt compact kv">
                    <tbody>
                      <tr><td className="muted">量比</td><td className="r num">{num(p.key_stats.volume_ratio)}</td></tr>
                      <tr><td className="muted">Beta（1 年，对 SPY）</td><td className="r num">{num(p.key_stats.beta_1y)}</td></tr>
                      <tr><td className="muted">20 日年化波动</td><td className="r num">{pct(p.key_stats.vol_20d, 1)}</td></tr>
                      <tr><td className="muted">距 52 周高点</td><td className="r num">{sp(p.key_stats.from_high)}</td></tr>
                      <tr><td className="muted">距 120 日线</td><td className="r num">{sp(p.key_stats.to_ma120)}</td></tr>
                      <tr><td className="muted">下次财报</td><td className="r num">{p.key_stats.next_earnings ?? "—"}</td></tr>
                      <tr><td className="muted">市值</td><td className="r num">{x?.market_cap != null ? `$${compact(x.market_cap)}` : "—"}</td></tr>
                      <tr><td className="muted">板块</td><td className="r">{x?.sector ? <span title={x.sub_industry ?? undefined}>{x.sector}</span> : "—"}</td></tr>
                    </tbody>
                  </table>
                </>
              ) : (
                <EmptyState />
              )}
            </Panel>
            <Panel title="估值与财务" right={x?.metrics_updated ? <span className="muted sm">更新于 {x.metrics_updated.slice(5)}</span> : undefined}>
              {extrasNote(x, metrics.length > 0, "每天补 120 只，约一周覆盖全部") ?? (
                <table className="dt compact kv" data-testid="metrics">
                  <tbody>
                    {metrics.map((m) => (
                      <tr key={m.key}>
                        <td className="muted">{m.label}</td>
                        <td className="r num">{m.value == null ? "—" : m.kind === "pct" ? pct(m.value, 1) : `${num(m.value)}×`}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </Panel>
            <Panel title={p?.key_stats.days_to_earnings != null ? `财报 · 还有 ${p.key_stats.days_to_earnings} 个交易日` : "财报"}>
              {p?.earnings.next || p?.earnings.history.length ? (
                <div className="sm">
                  <div>下次：<b className="num">{p.earnings.next ?? "—"}</b>{p.earnings.held_through && <span className="pill hold" style={{ marginLeft: 6 }}>财报前持有中</span>}</div>
                  <div className="muted" style={{ margin: "6px 0 4px" }}>过去 {p.earnings.history.length} 次财报当天涨跌</div>
                  <div className="chips-row">
                    {p.earnings.history.map((e) => <span key={e.date} className={`chip2 num ${tone(e.move)}`}>{sp(e.move, 1)}</span>)}
                  </div>
                </div>
              ) : (
                <EmptyState />
              )}
            </Panel>
            <Panel title="相关新闻" right={newsUpd && <span className="muted sm">{newsUpd}</span>}>
              {extrasNote(x, news.length > 0, "每天收盘后更新", !!x?.news_updated && "近 7 天无相关新闻") ?? <StockNews items={news} limit={5} testId="stock-news-side" />}
            </Panel>
            <Panel title="同板块" right={x?.sub_industry ? <span className="muted sm">同子行业优先</span> : undefined} grow>
              {extrasNote(x, peers.length > 0, "随首页市场数据更新", x?.in_sp500 === false && "非标普 500 成分股，无同板块数据") ?? (
                <table className="dt compact" data-testid="peers">
                  <thead>
                    <tr><th scope="col">代码</th><th scope="col" className="r">市值</th><th scope="col" className="r">1日</th><th scope="col" className="r">今年</th></tr>
                  </thead>
                  <tbody>
                    {peers.map((r) => (
                      <tr key={r.symbol}>
                        <td title={r.name ?? undefined}><Link to={link(r.symbol)}>{r.symbol}</Link></td>
                        <td className="r num">{r.market_cap != null ? `$${compact(r.market_cap)}` : "—"}</td>
                        <td className={`r num ${tone(r.d1)}`}>{sp(r.d1)}</td>
                        <td className={`r num ${tone(r.ytd)}`}>{sp(r.ytd)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </Panel>
          </div>
        </Cell>
      </Grid>
    </div>
  );
}

function StrategyTab({ p, account, focus, onFocus }: { p: StockProfile | null; account: string; focus: string | null; onFocus: (d: string) => void }) {
  if (!p) return <EmptyState />;
  const t = p.technicals;
  const ranks = p.rank_history.filter((r) => r.rank != null);
  return (
    <Grid>
      <Cell span={4}>
        <Panel title="波段信号" right={<span className="muted sm">V2 规则</span>}>
          <table className="dt compact kv">
            <tbody>
              <tr><td className="muted">站上 120 日线且向上</td><td className="r">{yesNo(p.swing.trend_up, "满足", "不满足")}</td></tr>
              <tr><td className="muted">20 日线支撑</td><td className="r">{yesNo(p.swing.above_support, "站上", "跌破")}</td></tr>
              <tr><td className="muted">距 10 日线（退出线）</td><td className={`r num ${tone(p.swing.dist_exit)}`}>{sp(p.swing.dist_exit, 1)}</td></tr>
            </tbody>
          </table>
        </Panel>
      </Cell>
      <Cell span={4}>
        <Panel title="动量排名" right={<span className="muted sm">{p.relation.universe_size ? `在候选池 ${p.relation.universe_size} 只中` : ""}</span>}>
          {ranks.length ? (
            <div className="chips-row">
              {ranks.slice(-12).map((r) => <span key={r.date} className="chip2 num" title={r.date}>{r.rank}</span>)}
            </div>
          ) : (
            <div className="muted sm">近期不在前 50 名</div>
          )}
        </Panel>
      </Cell>
      <Cell span={4}>
        <Panel title="技术面" right={<span className="muted sm">由日线计算</span>}>
          <table className="dt compact kv">
            <tbody>
              <tr><td className="muted">RSI(14)</td><td className="r num">{num(t.rsi14, 1)}</td></tr>
              <tr><td className="muted">ATR(14) / 价格</td><td className="r num">{pct(t.atr14_pct, 2)}</td></tr>
              <tr><td className="muted">相对 QQQ · 20 日</td><td className="r num">{sp(t.rs_20d, 1)}</td></tr>
              <tr><td className="muted">相对 QQQ · 60 日</td><td className="r num">{sp(t.rs_60d, 1)}</td></tr>
              <tr><td className="muted">距 MA10 / MA20</td><td className="r num">{sp(t.dist_ma10, 1)} / {sp(t.dist_ma20, 1)}</td></tr>
              <tr><td className="muted">距 MA120</td><td className="r num">{sp(t.dist_ma120, 1)}</td></tr>
            </tbody>
          </table>
        </Panel>
      </Cell>
      <Cell span={12}>
        <Panel title="交易记录" right={<span className="muted sm">{account === "live" ? "实盘" : account === "paper" ? "模拟盘" : "本地模拟"} · 点击行在图上定位</span>}>
          {p.trades.length ? (
            <div className="table-wrap" style={{ maxHeight: 220 }} tabIndex={0} role="region" aria-label="交易记录">
              <table className="dt" data-testid="trades">
                <thead><tr><th scope="col">时间 (ET)</th><th scope="col">方向</th><th scope="col" className="r">数量</th><th scope="col" className="r">价格</th><th scope="col" className="r">佣金</th></tr></thead>
                <tbody>
                  {p.trades.map((f, i) => {
                    const d = toETDate(f.filled_at);
                    return (
                      <tr key={`${f.filled_at}-${i}`} className="click" aria-selected={focus === d} onClick={() => onFocus(d)}>
                        <td>
                          <button
                            type="button"
                            className="row-btn"
                            aria-pressed={focus === d}
                            onClick={(e) => {
                              e.stopPropagation();
                              onFocus(d);
                            }}
                          >
                            {formatDateTimeET(f.filled_at)}
                          </button>
                        </td>
                        <td><span className={`pill ${f.side === "BUY" ? "ok" : "err"}`}>{f.side === "BUY" ? "买入" : "卖出"}</span></td>
                        <td className="r num">{qty(f.qty)}</td>
                        <td className="r num">{num(f.price)}</td>
                        <td className="r num">{num(f.commission)}</td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          ) : (
            <EmptyState />
          )}
        </Panel>
      </Cell>
    </Grid>
  );
}

function EarningsHistory({ p }: { p: StockProfile | null }) {
  if (!p || p.earnings.history.length === 0) return <EmptyState />;
  return (
    <table className="dt compact">
      <thead><tr><th scope="col">反应日</th><th scope="col" className="r">当天涨跌</th></tr></thead>
      <tbody>
        {p.earnings.history.toReversed().map((e) => (
          <tr key={e.date}><td>{e.date}</td><td className={`r num ${tone(e.move)}`}>{sp(e.move, 1)}</td></tr>
        ))}
      </tbody>
    </table>
  );
}
