import { useMemo, useState } from "react";
import { buildAgentLookup, parseStringList, type Row } from "../graph";

interface ConstellationProps {
  graph: Row | null;
  resident: Row[];
  selectedNodeKey: string | null;
  onSelectNode: (nodeKey: string, task: Row | null) => void;
}

interface OrbitNode {
  id: string;
  label: string;
  sub: string;
  role: string;
  status: string;
  x: number;
  y: number;
  r: number;
  task: Row | null;
  isResident: boolean;
}

const ROLE_CLUSTER_ANGLE: Record<string, number> = {
  ORCHESTRATOR: -Math.PI * 0.5,
  TRIAGE: -Math.PI * 0.2,
  DB_SPECIALIST: 0.15,
  APPSEC_SPECIALIST: 0.55,
  K8S_SPECIALIST: 0.9,
  HOST_SPECIALIST: 1.25,
  CRITIC: Math.PI * 0.65,
  FIXER: Math.PI * 0.95,
  VERIFIER: -Math.PI * 0.85,
  REPORTER: -Math.PI * 0.68,
  LIBRARIAN: -Math.PI * 0.45,
};

function statusColor(status: string): string {
  switch (status) {
    case "RUNNING":
    case "CLAIMED":
    case "ACTIVE":
      return "#f5be72";
    case "SUCCEEDED":
    case "HEALTHY":
    case "READY":
      return "#d49a54";
    case "FAILED":
    case "CANCELLED":
    case "NEEDS_RECONCILIATION":
    case "DEGRADED":
      return "#f26b5b";
    default:
      return "#8a6847";
  }
}

export default function ConstellationCanvas({
  graph,
  resident,
  selectedNodeKey,
  onSelectNode,
}: ConstellationProps) {
  const [hoveredId, setHoveredId] = useState<string | null>(null);

  const { nodes, beams } = useMemo(() => {
    const w = 520;
    const h = 300;
    const cx = w * 0.54;
    const cy = h * 0.5;

    const tasks = (graph?.tasks ?? []) as Row[];
    const agents = (graph?.nodes ?? []) as Row[];
    const rawEdges = (graph?.edges ?? []) as Row[];

    const outNodes: OrbitNode[] = [];
    const byId = new Map<string, OrbitNode>();

    if (tasks.length) {
      const roleGroups = new Map<string, Row[]>();
      for (const task of tasks) {
        const role = String(task.role ?? "TASK").toUpperCase();
        const group = roleGroups.get(role) ?? [];
        group.push(task);
        roleGroups.set(role, group);
      }

      const roles = [...roleGroups.keys()];
      roles.forEach((role, rIdx) => {
        const group = roleGroups.get(role)!;
        const baseAngle =
          ROLE_CLUSTER_ANGLE[role] ?? (rIdx / Math.max(1, roles.length)) * Math.PI * 2;
        const ringRadius = role === "ORCHESTRATOR" ? 26 : 92 + (rIdx % 2) * 34;

        group.forEach((task, idx) => {
          const key = String(task.node_key ?? `${role}_${idx}`);
          const status = String(task.status ?? "");
          const angleOffset =
            group.length > 1 ? ((idx - (group.length - 1) / 2) * 0.34) : 0;
          const a = baseAngle + angleOffset;
          const x = Math.max(36, Math.min(w - 36, cx + Math.cos(a) * ringRadius));
          const y = Math.max(28, Math.min(h - 28, cy + Math.sin(a) * (ringRadius * 0.72)));
          const tokens = Number(
            agents.find((ag) => ag.agent_id === task.active_agent_id)?.tokens_used ?? 0
          );
          const node: OrbitNode = {
            id: key,
            label: role,
            sub: String(task.domain || task.asset_id || status || key),
            role,
            status,
            x,
            y,
            r: role === "ORCHESTRATOR" ? 11 : tokens > 0 ? 9 : 7,
            task,
            isResident: false,
          };
          outNodes.push(node);
          byId.set(key, node);
        });
      });

      const agentLookup = buildAgentLookup(tasks, agents);
      const outBeams: {
        id: string;
        from: OrbitNode;
        to: OrbitNode;
        live: boolean;
        challenge: boolean;
      }[] = [];
      const seen = new Set<string>();

      for (const task of tasks) {
        const key = String(task.node_key ?? "");
        const target = byId.get(key);
        if (!target) continue;
        const isLive = target.status === "RUNNING" || target.status === "CLAIMED";
        for (const dep of parseStringList(task.depends_on_json)) {
          const source = byId.get(dep);
          if (!source) continue;
          const id = `${dep}->${key}`;
          if (seen.has(id)) continue;
          seen.add(id);
          outBeams.push({ id, from: source, to: target, live: isLive, challenge: false });
        }
      }

      for (let i = 0; i < rawEdges.length; i += 1) {
        const edge = rawEdges[i];
        const fromKey =
          agentLookup.get(String(edge.from_agent_id ?? "")) ??
          String(edge.from_agent_id ?? "");
        const toKey =
          agentLookup.get(String(edge.to_agent_id ?? "")) ??
          String(edge.to_agent_id ?? "");
        const from = byId.get(fromKey);
        const to = byId.get(toKey);
        if (!from || !to || from.id === to.id) continue;
        const id = `msg:${from.id}->${to.id}:${String(edge.type ?? "")}`;
        if (seen.has(id)) continue;
        seen.add(id);
        outBeams.push({
          id,
          from,
          to,
          live: true,
          challenge: String(edge.type ?? "") === "challenge",
        });
      }
      return { nodes: outNodes, beams: outBeams };
    }

    // No active Run selected yet: render real resident roles orbiting core
    const total = Math.max(1, resident.length);
    resident.forEach((item, idx) => {
      const role = String(item.role_id ?? `ROLE_${idx}`);
      const angle = (idx / total) * Math.PI * 2 - Math.PI / 2;
      const radius = role === "ORCHESTRATOR" ? 18 : 95;
      const node: OrbitNode = {
        id: `resident:${role}`,
        label: role,
        sub: String(item.health_status ?? "IDLE"),
        role,
        status: String(item.health_status ?? "READY"),
        x: cx + Math.cos(angle) * radius,
        y: cy + Math.sin(angle) * (radius * 0.72),
        r: role === "ORCHESTRATOR" ? 11 : 7.5,
        task: null,
        isResident: true,
      };
      outNodes.push(node);
      byId.set(node.id, node);
    });

    const core = byId.get("resident:ORCHESTRATOR") ?? outNodes[0];
    const outBeams = core
      ? outNodes
          .filter((n) => n.id !== core.id)
          .map((n) => ({
            id: `${core.id}->${n.id}`,
            from: core,
            to: n,
            live: false,
            challenge: false,
          }))
      : [];
    return { nodes: outNodes, beams: outBeams };
  }, [graph, resident]);

  const activeNode = useMemo(() => {
    const focusId = hoveredId ?? selectedNodeKey;
    return nodes.find((n) => n.id === focusId) ?? nodes[0] ?? null;
  }, [nodes, hoveredId, selectedNodeKey]);

  return (
    <div className="constellation-wrap">
      <svg
        viewBox="0 0 520 300"
        className="constellation-svg"
        role="img"
        aria-label="Live Swarm Constellation"
      >
        <defs>
          <radialGradient id="amber-glow" cx="50%" cy="50%" r="50%">
            <stop offset="0%" stopColor="#f5be72" stopOpacity="0.32" />
            <stop offset="100%" stopColor="#f5be72" stopOpacity="0" />
          </radialGradient>
        </defs>

        <circle cx="280" cy="150" r="68" fill="none" stroke="#2c1f14" strokeDasharray="3 4" />
        <circle cx="280" cy="150" r="122" fill="none" stroke="#23180f" strokeDasharray="2 6" />
        <line x1="20" y1="150" x2="500" y2="150" stroke="#1b120b" />
        <line x1="280" y1="14" x2="280" y2="286" stroke="#1b120b" />

        {beams.map((beam) => (
          <line
            key={beam.id}
            x1={beam.from.x}
            y1={beam.from.y}
            x2={beam.to.x}
            y2={beam.to.y}
            stroke={
              beam.challenge
                ? "#f26b5b"
                : beam.live
                ? "#f0a854"
                : "#523a25"
            }
            strokeOpacity={beam.live || beam.challenge ? 0.85 : 0.48}
            strokeWidth={beam.live ? 1.5 : 0.9}
            strokeDasharray={beam.challenge ? "4 3" : undefined}
          />
        ))}

        {nodes.map((node) => {
          const color = statusColor(node.status);
          const selected = selectedNodeKey === node.id || hoveredId === node.id;
          return (
            <g
              key={node.id}
              className="constellation-node"
              onMouseEnter={() => setHoveredId(node.id)}
              onMouseLeave={() => setHoveredId(null)}
              onClick={() => onSelectNode(node.id, node.task)}
            >
              {(selected || node.status === "RUNNING") && (
                <circle cx={node.x} cy={node.y} r={node.r * 2.8} fill="url(#amber-glow)" />
              )}
              <circle
                cx={node.x}
                cy={node.y}
                r={node.r}
                fill={selected ? "#ffe3b8" : color}
                fillOpacity={0.92}
                stroke="#0c0805"
                strokeWidth="1.5"
              />
              <text
                x={node.x + node.r + 5}
                y={node.y + 3}
                fill={selected ? "#ffe3b8" : "#b89066"}
                fontSize="9"
                fontFamily="ui-monospace, Consolas, monospace"
              >
                {node.role}
              </text>
            </g>
          );
        })}

        {activeNode && (
          <g transform={`translate(${Math.min(340, Math.max(12, activeNode.x - 40))}, ${Math.min(266, Math.max(14, activeNode.y + 18))})`}>
            <rect
              width="168"
              height="22"
              rx="2"
              fill="#120c08"
              fillOpacity="0.95"
              stroke="#d49a54"
              strokeWidth="0.9"
            />
            <text
              x="8"
              y="14"
              fill="#f5be72"
              fontSize="9.5"
              fontFamily="ui-monospace, Consolas, monospace"
            >
              {`${activeNode.role} · ${activeNode.status}`}
            </text>
          </g>
        )}
      </svg>

      {!nodes.length && (
        <div className="empty-overlay">暂无在线节点或 Run 数据</div>
      )}
    </div>
  );
}
