/** 顶栏：品牌区、KPI 条与主操作（从 App.tsx 抽出）。 */
import type { Row } from "../api";
import { formatCompact } from "./TelemetryWidgets";

export interface TopbarProps {
  missions: Row[];
  runs: Row[];
  billingTotals: Row;
  approvals: Row[];
  pendingCount: number;
  principal: Row | null;
  onSync: () => void;
  onOpenModal: (mode: "auth" | "mission") => void;
}

export default function Topbar({
  missions,
  runs,
  billingTotals,
  approvals,
  pendingCount,
  principal,
  onSync,
  onOpenModal,
}: TopbarProps) {
  return (
    <header className="topbar">
      <div className="brand-block">
        <div className="brand-title">
          AEGISFORGE · DBGUARDIAN SWARM · LIVE TELEMETRY
        </div>
        <nav className="brand-sub">
          <span>topology</span>
          <span>constellation</span>
          <span>pipeline</span>
          <span>plugins</span>
          <span>billing</span>
          <span>approvals</span>
          <span>sla</span>
        </nav>
      </div>

      <div className="kpi-strip">
        <div className="kpi-cell">
          <span className="kpi-label">MISSIONS</span>
          <span className="kpi-val">{missions.length}</span>
          <span className="kpi-sub">
            {missions.filter((m) => String(m.status) === "ACTIVE").length} active
          </span>
        </div>
        <div className="kpi-cell">
          <span className="kpi-label">RUNS (30D)</span>
          <span className="kpi-val">{formatCompact(billingTotals.runs ?? runs.length)}</span>
          <span className="kpi-sub">{runs.length} recent</span>
        </div>
        <div className="kpi-cell">
          <span className="kpi-label">TOKENS (30D)</span>
          <span className="kpi-val">{formatCompact(billingTotals.tokens_used ?? 0)}</span>
          <span className="kpi-sub">real metered</span>
        </div>
        <div className="kpi-cell">
          <span className="kpi-label">TOOL CALLS</span>
          <span className="kpi-val">
            {formatCompact(billingTotals.tool_calls_used ?? 0)}
          </span>
          <span className="kpi-sub">read/write</span>
        </div>
        <div className="kpi-cell">
          <span className="kpi-label">APPROVALS</span>
          <span className="kpi-val">{pendingCount}</span>
          <span className="kpi-sub">{approvals.length} total</span>
        </div>
      </div>

      <div className="topbar-actions">
        <button type="button" className="btn-ghost" onClick={() => onSync()}>
          SYNC
        </button>
        <button
          type="button"
          className="btn-ghost"
          onClick={() => onOpenModal("auth")}
        >
          {principal
            ? `${String(principal.user_id ?? "user")}@${String(
                principal.tenant_id ?? "-"
              )}`
            : "LOGIN"}
        </button>
        <button
          type="button"
          className="btn-cta"
          onClick={() => onOpenModal("mission")}
        >
          <span className="cta-main">SWARM CONSOLE</span>
          <span className="cta-sub">
            {missions.length} MISSIONS · + LAUNCH
          </span>
        </button>
      </div>
    </header>
  );
}
