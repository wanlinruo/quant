import { useMemo, useState } from "react";
import type { CompareExecutionRow, CompareHoldingRow, CompareSideFill, PortfolioCompareOut } from "../../api/types";
import { LineChart } from "../../charts/LineChart";
import { ApiState } from "../../components/ApiState";
import { DataTable } from "../../components/DataTable";
import { EmptyState } from "../../components/EmptyState";
import { Panel } from "../../components/Panel";
import { Tabs } from "../../components/Tabs";
import { useApi } from "../../hooks/useApi";
import { money, pct, qty, signedPct } from "../../lib/format";

const STATUS_LABEL: Record<PortfolioCompareOut["status"], string> = {
  ready: "可对比",
  no_baseline: "尚未建立基准",
  missing_data: "数据缺失",
  flat_position: "当前均为空仓",
};

const STATUS_PILL: Record<PortfolioCompareOut["status"], string> = {
  ready: "ok",
  no_baseline: "warn",
  missing_data: "warn",
  flat_position: "info",
};

function fmtSideFill(side: CompareSideFill): string {
  if (side.status === "unfilled") return "未成交";
  const px = side.avg_price == null ? "均价 未知" : money(side.avg_price);
  const slip = side.slippage == null ? "滑点 未知" : `滑点 ${signedPct(side.slippage)}`;
  const comm = side.commission == null ? "费用 未知" : `费用 ${money(side.commission)}`;
  return `${px} · ${slip} · ${comm}`;
}

/** 模拟盘（paper）vs 实盘（live）只读对比面板（#145 / #72）。 */
export function ComparePanel({ live }: { live: boolean }) {
  const res = useApi<PortfolioCompareOut>("/api/portfolio/compare", undefined, 3 * 60_000);
  const [tab, setTab] = useState<"curve" | "holdings" | "executions">("curve");

  const series = useMemo(() => {
    const pts = res.data?.curve ?? [];
    if (pts.length === 0) return [];
    const paper = pts
      .filter((p) => p.paper_nav != null)
      .map((p) => ({ time: p.date, value: p.paper_nav as number }));
    const livePts = pts
      .filter((p) => p.live_nav != null)
      .map((p) => ({ time: p.date, value: p.live_nav as number }));
    const out = [];
    if (paper.length) out.push({ name: "模拟盘 (基准 100)", color: "#2962ff", points: paper });
    if (livePts.length) out.push({ name: "实盘 (基准 100)", color: "#f59e0b", points: livePts });
    return out;
  }, [res.data]);

  const data = res.data;
  const right = data ? (
    <span className="row" style={{ gap: 8 }}>
      <span className={`pill ${STATUS_PILL[data.status]}`}>{STATUS_LABEL[data.status]}</span>
      {data.common_start ? <span className="muted sm">共同起算 {data.common_start}</span> : null}
    </span>
  ) : undefined;

  return (
    <Panel title="模拟盘 vs 实盘对比" right={right} live={live}>
      <ApiState result={res}>
        {(d) => (
          <div data-testid="portfolio-compare">
            {d.note ? (
              <div className="muted sm" style={{ marginBottom: 10 }}>
                {d.note}（模拟盘截至 {d.paper_as_of ?? "未建基准"} · 实盘截至 {d.live_as_of ?? "未建基准"}）
              </div>
            ) : null}
            <div style={{ marginBottom: 10 }}>
              <Tabs<"curve" | "holdings" | "executions">
                value={tab}
                onChange={setTab}
                ariaLabel="模拟盘与实盘对比视图"
                tabs={[
                  { key: "curve", label: `归一净值 (${d.curve?.length ?? 0})` },
                  { key: "holdings", label: `持仓权重差 (${d.holdings?.length ?? 0})` },
                  { key: "executions", label: `同信号成交 (${d.executions?.length ?? 0})` },
                ]}
              />
            </div>

            {tab === "curve" &&
              (series.length > 0 ? (
                <LineChart series={series} height={260} />
              ) : (
                <EmptyState note={`${STATUS_LABEL[d.status]}：${d.note || "暂无共同交易日净值快照"}`} />
              ))}

            {tab === "holdings" &&
              ((d.holdings?.length ?? 0) > 0 ? (
                <DataTable<CompareHoldingRow>
                  maxHeight={300}
                  rowKey={(r) => r.symbol}
                  rows={d.holdings ?? []}
                  columns={[
                    { key: "symbol", label: "标的" },
                    {
                      key: "paper_qty",
                      label: "模拟盘股数",
                      align: "right",
                      render: (r) => (r.paper_qty == null ? "无基准" : qty(r.paper_qty)),
                    },
                    {
                      key: "paper_weight",
                      label: "模拟盘权重",
                      align: "right",
                      render: (r) => (r.paper_weight == null ? "无基准" : pct(r.paper_weight, 1)),
                    },
                    {
                      key: "live_qty",
                      label: "实盘股数",
                      align: "right",
                      render: (r) => (r.live_qty == null ? "无基准" : qty(r.live_qty)),
                    },
                    {
                      key: "live_weight",
                      label: "实盘权重",
                      align: "right",
                      render: (r) => (r.live_weight == null ? "无基准" : pct(r.live_weight, 1)),
                    },
                    {
                      key: "weight_diff",
                      label: "权重差 (实-模)",
                      align: "right",
                      render: (r) =>
                        r.weight_diff == null
                          ? r.paper_weight == null || r.live_weight == null
                            ? "无基准"
                            : "—"
                          : signedPct(r.weight_diff, 1),
                    },
                  ]}
                />
              ) : (
                <EmptyState note={`${STATUS_LABEL[d.status]}：${d.note || "两侧当前均无持仓"}`} />
              ))}

            {tab === "executions" &&
              ((d.executions?.length ?? 0) > 0 ? (
                <DataTable<CompareExecutionRow>
                  maxHeight={300}
                  rowKey={(r) => `${r.trade_date}-${r.strategy}-${r.symbol}-${r.side}`}
                  rows={d.executions ?? []}
                  columns={[
                    { key: "trade_date", label: "交易日" },
                    { key: "strategy", label: "策略", render: (r) => r.strategy || "—" },
                    { key: "symbol", label: "标的" },
                    { key: "side", label: "方向" },
                    { key: "paper", label: "模拟盘成交", render: (r) => fmtSideFill(r.paper) },
                    { key: "live", label: "实盘成交", render: (r) => fmtSideFill(r.live) },
                    {
                      key: "price_diff_pct",
                      label: "价差 (实-模)",
                      align: "right",
                      render: (r) => (r.price_diff_pct == null ? "未知" : signedPct(r.price_diff_pct, 2)),
                    },
                  ]}
                />
              ) : (
                <EmptyState note="暂无同信号成交记录（出现模拟盘/实盘订单后将自动按同信号配对）" />
              ))}
          </div>
        )}
      </ApiState>
    </Panel>
  );
}
