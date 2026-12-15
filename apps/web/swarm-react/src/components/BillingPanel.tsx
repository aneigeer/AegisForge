/** 计费与 30 日用量面板（从 App.tsx 抽出）。 */
import type { Row } from "../api";
import { BillingChart, formatCompact, formatMoney } from "./TelemetryWidgets";

export interface BillingPanelProps {
  items: Row[];
  totals: Row;
}

export default function BillingPanel({ items, totals }: BillingPanelProps) {
  return (
    <section className="panel panel-billing">
      <div className="panel-head">
        <div className="panel-title">
          <span className="badge-num">06</span>
          <span>BILLING &amp; USAGE-30D</span>
        </div>
        <span className="status-tag">
          {Number(totals.cost_known_runs ?? 0) > 0 ? "PRICED" : "UNPRICED"}
        </span>
      </div>

      <div className="billing-body">
        <div className="billing-chart-col">
          <BillingChart items={items} />
          <div className="chart-caption">
            <span>runs / day (bars) · tokens (line)</span>
          </div>
        </div>

        <div className="billing-stats-col">
          <div className="stat-kv">
            <span>RUNS (30D)</span>
            <span>{String(totals.runs ?? 0)}</span>
          </div>
          <div className="stat-kv">
            <span>TOKENS</span>
            <span>{formatCompact(totals.tokens_used ?? 0)}</span>
          </div>
          <div className="stat-kv">
            <span>TOOL CALLS</span>
            <span>{formatCompact(totals.tool_calls_used ?? 0)}</span>
          </div>
          <div className="stat-kv">
            <span>COST (USD)</span>
            <span>{formatMoney(totals.cost_usd)}</span>
          </div>
          <div className="stat-kv">
            <span>COST KNOWN</span>
            <span>{String(totals.cost_known_runs ?? 0)} runs</span>
          </div>
          <a className="csv-link" href="/v1/swarm/reports/daily.csv" download>
            $ export swarm-daily.csv
          </a>
        </div>
      </div>
    </section>
  );
}
