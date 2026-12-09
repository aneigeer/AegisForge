import type { Row } from "../graph";

export function formatCompact(value: unknown): string {
  if (value === null || value === undefined || value === "") return "—";
  const num = Number(value);
  if (!Number.isFinite(num)) return "—";
  if (num >= 1_000_000) return `${(num / 1_000_000).toFixed(1)}M`;
  if (num >= 1_000) return `${(num / 1_000).toFixed(1)}K`;
  return String(num);
}

export function formatPct(value: unknown): string {
  if (value === null || value === undefined || value === "") return "—";
  const num = Number(value);
  if (!Number.isFinite(num)) return "—";
  return `${(num * 100).toFixed(1)}%`;
}

export function formatMoney(value: unknown): string {
  if (value === null || value === undefined || value === "") return "—";
  const num = Number(value);
  if (!Number.isFinite(num)) return "—";
  return `$${num.toFixed(4)}`;
}

export function BillingChart({ items }: { items: Row[] }) {
  const recent = items.slice(-14);
  const w = 210;
  const h = 110;
  const padX = 8;
  const padY = 10;

  if (!recent.length) {
    return (
      <div className="chart-empty">
        <span>近 30 天无 Run 记录</span>
      </div>
    );
  }

  const maxRuns = Math.max(1, ...recent.map((row) => Number(row.runs ?? 0)));
  const maxTokens = Math.max(
    1,
    ...recent.map((row) => Number(row.tokens_used ?? 0))
  );
  const barSlot = (w - padX * 2) / recent.length;
  const barWidth = Math.max(4, Math.min(18, barSlot * 0.62));

  const points = recent
    .map((row, idx) => {
      const tokens = Number(row.tokens_used ?? 0);
      const x = padX + idx * barSlot + barSlot / 2;
      const y = h - padY - (tokens / maxTokens) * (h - padY * 2);
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(" ");

  return (
    <svg viewBox={`0 0 ${w} ${h}`} className="billing-svg" role="img" aria-label="Billing Trend">
      <line x1={padX} y1={h - padY} x2={w - padX} y2={h - padY} stroke="#35261a" />
      {recent.map((row, idx) => {
        const runs = Number(row.runs ?? 0);
        const bh = Math.max(2, (runs / maxRuns) * (h - padY * 2));
        const x = padX + idx * barSlot + (barSlot - barWidth) / 2;
        const y = h - padY - bh;
        const isLast = idx === recent.length - 1;
        return (
          <rect
            key={String(row.day ?? idx)}
            x={x}
            y={y}
            width={barWidth}
            height={bh}
            rx="1"
            fill={isLast ? "#f5be72" : "#996543"}
            fillOpacity={isLast ? 0.95 : 0.72}
          >
            <title>
              {`${String(row.day ?? "")}: ${runs} runs, ${String(
                row.tokens_used ?? 0
              )} tokens, cost ${formatMoney(row.cost_usd)}`}
            </title>
          </rect>
        );
      })}
      {recent.length > 1 && (
        <polyline
          fill="none"
          stroke="#ffe3b8"
          strokeWidth="1.2"
          points={points}
        />
      )}
    </svg>
  );
}

export function SlaRingGauge({
  runsTotal,
  successRate,
  slaTarget,
}: {
  runsTotal: number;
  successRate: number | null;
  slaTarget: number | null;
}) {
  const ticks = 48;
  const ratio = successRate !== null ? Math.max(0, Math.min(1, successRate)) : 0;
  const activeTicks = successRate !== null ? Math.round(ratio * ticks) : 0;
  const needleAngle = -Math.PI / 2 + ratio * Math.PI * 2;
  const nx = 75 + Math.cos(needleAngle) * 44;
  const ny = 75 + Math.sin(needleAngle) * 44;

  return (
    <svg viewBox="0 0 150 150" className="sla-ring-svg" role="img" aria-label="SLA Radial Gauge">
      <circle cx="75" cy="75" r="56" fill="none" stroke="#241910" strokeWidth="1" />
      <circle cx="75" cy="75" r="34" fill="#100b07" stroke="#35261a" strokeWidth="1" />

      {Array.from({ length: ticks }).map((_, idx) => {
        const angle = (idx / ticks) * Math.PI * 2 - Math.PI / 2;
        const lit = idx < activeTicks;
        const x1 = 75 + Math.cos(angle) * 40;
        const y1 = 75 + Math.sin(angle) * 40;
        const x2 = 75 + Math.cos(angle) * (lit ? 52 : 48);
        const y2 = 75 + Math.sin(angle) * (lit ? 52 : 48);
        return (
          <line
            key={idx}
            x1={x1}
            y1={y1}
            x2={x2}
            y2={y2}
            stroke={lit ? "#f5be72" : "#3a291b"}
            strokeWidth={lit ? 2 : 1.2}
          />
        );
      })}

      {successRate !== null && (
        <>
          <line x1="75" y1="75" x2={nx} y2={ny} stroke="#ffe3b8" strokeWidth="1.4" />
          <circle cx="75" cy="75" r="2.5" fill="#ffe3b8" />
        </>
      )}

      <text
        x="75"
        y="71"
        textAnchor="middle"
        fill="#ffe3b8"
        fontSize="16"
        fontWeight="700"
        fontFamily="ui-monospace, Consolas, monospace"
      >
        {successRate !== null ? formatPct(successRate) : String(runsTotal)}
      </text>
      <text
        x="75"
        y="86"
        textAnchor="middle"
        fill="#9c7853"
        fontSize="8.5"
        fontFamily="ui-monospace, Consolas, monospace"
      >
        {successRate !== null
          ? `SLA TARGET ${slaTarget !== null ? formatPct(slaTarget) : "—"}`
          : "RUNS THIS MONTH"}
      </text>
    </svg>
  );
}

export function ActivityMatrix({ items }: { items: Row[] }) {
  const mapByDay = new Map<string, Row>();
  for (const row of items) {
    if (row.day) mapByDay.set(String(row.day), row);
  }
  const cells = Array.from({ length: 28 }).map((_, idx) => {
    const d = new Date();
    d.setUTCDate(d.getUTCDate() - (27 - idx));
    const key = d.toISOString().slice(0, 10);
    const match = mapByDay.get(key);
    const runs = Number(match?.runs ?? 0);
    return { key, runs, tokens: Number(match?.tokens_used ?? 0) };
  });
  const maxRuns = Math.max(1, ...cells.map((c) => c.runs));

  return (
    <div className="matrix-grid" aria-label="28-day real run matrix">
      {cells.map((cell) => {
        const level =
          cell.runs === 0
            ? 0
            : Math.min(3, Math.ceil((cell.runs / maxRuns) * 3));
        return (
          <span
            key={cell.key}
            className={`matrix-cell lvl-${level}`}
            title={`${cell.key}: ${cell.runs} runs · ${cell.tokens} tokens`}
          />
        );
      })}
    </div>
  );
}
