import { MarkerType, Position, type Edge, type Node } from "@xyflow/react";

export type Row = Record<string, unknown>;

export const STATUS_TONE: Record<
  string,
  { border: string; background: string; color: string; glow: string }
> = {
  SUCCEEDED: {
    border: "#8ec07c",
    background: "#131710",
    color: "#d7e8c8",
    glow: "rgba(142, 192, 124, 0.18)",
  },
  RUNNING: {
    border: "#f5be72",
    background: "#1c130a",
    color: "#ffe3b8",
    glow: "rgba(245, 190, 114, 0.35)",
  },
  CLAIMED: {
    border: "#f0a854",
    background: "#1a120a",
    color: "#ffd9a0",
    glow: "rgba(240, 168, 84, 0.25)",
  },
  WAITING: {
    border: "#e88d5d",
    background: "#1a100c",
    color: "#ffd0b5",
    glow: "rgba(232, 141, 93, 0.22)",
  },
  READY: {
    border: "#d49a54",
    background: "#15100b",
    color: "#f3c78d",
    glow: "rgba(212, 154, 84, 0.18)",
  },
  QUEUED: {
    border: "#7a5e42",
    background: "#110c08",
    color: "#cbb090",
    glow: "transparent",
  },
  FAILED: {
    border: "#f26b5b",
    background: "#1e0d0b",
    color: "#ffc5be",
    glow: "rgba(242, 107, 91, 0.28)",
  },
  CANCELLED: {
    border: "#c45749",
    background: "#190c0b",
    color: "#e8a59e",
    glow: "transparent",
  },
  NEEDS_RECONCILIATION: {
    border: "#f26b5b",
    background: "#200e0b",
    color: "#ffd2cc",
    glow: "rgba(242, 107, 91, 0.3)",
  },
};

const DEFAULT_TONE = {
  border: "#4d3826",
  background: "#110c08",
  color: "#d8bd9c",
  glow: "transparent",
};

export function parseStringList(raw: unknown): string[] {
  if (Array.isArray(raw)) {
    return raw.map((item) => String(item ?? "").trim()).filter(Boolean);
  }
  if (typeof raw === "string" && raw.trim()) {
    try {
      const parsed = JSON.parse(raw);
      if (Array.isArray(parsed)) {
        return parsed.map((item) => String(item ?? "").trim()).filter(Boolean);
      }
    } catch {
      return [];
    }
  }
  return [];
}

export function buildAgentLookup(tasks: Row[], agents: Row[]): Map<string, string> {
  const map = new Map<string, string>();
  const taskIdToKey = new Map<string, string>();
  const roleToKeys = new Map<string, string[]>();

  for (const task of tasks) {
    const key = String(task.node_key ?? "");
    if (!key) continue;
    if (task.swarm_task_id) taskIdToKey.set(String(task.swarm_task_id), key);
    if (task.active_agent_id) map.set(String(task.active_agent_id), key);
    const role = String(task.role ?? "").toUpperCase();
    if (role) {
      const list = roleToKeys.get(role) ?? [];
      list.push(key);
      roleToKeys.set(role, list);
    }
  }

  for (const agent of agents) {
    const agentId = String(agent.agent_id ?? "");
    if (!agentId || map.has(agentId)) continue;
    const taskId = agent.current_task_id ? String(agent.current_task_id) : "";
    const byTask = taskId ? taskIdToKey.get(taskId) : undefined;
    if (byTask) {
      map.set(agentId, byTask);
      continue;
    }
    const role = String(agent.role ?? "").toUpperCase();
    const candidates = roleToKeys.get(role);
    if (candidates && candidates.length === 1) {
      map.set(agentId, candidates[0]);
    }
  }

  for (const [role, keys] of roleToKeys.entries()) {
    if (keys.length === 1 && !map.has(role)) {
      map.set(role, keys[0]);
    }
  }
  if (roleToKeys.has("ORCHESTRATOR")) {
    map.set("ORCHESTRATOR", roleToKeys.get("ORCHESTRATOR")![0]);
  }
  return map;
}

function computeLayers(
  nodeKeys: string[],
  parentsByKey: Map<string, string[]>
): Map<string, number> {
  const layers = new Map<string, number>();
  const visiting = new Set<string>();

  function depth(key: string): number {
    const cached = layers.get(key);
    if (cached !== undefined) return cached;
    if (visiting.has(key)) return 0;
    visiting.add(key);
    let maxParent = -1;
    for (const parent of parentsByKey.get(key) ?? []) {
      if (parent !== key) {
        maxParent = Math.max(maxParent, depth(parent));
      }
    }
    visiting.delete(key);
    const assigned = maxParent + 1;
    layers.set(key, assigned);
    return assigned;
  }

  for (const key of nodeKeys) {
    depth(key);
  }
  return layers;
}

export function buildFlowGraph(
  graph: Row | null,
  collapsed: Set<string>,
  selectedNodeKey?: string | null
): { nodes: Node[]; edges: Edge[] } {
  const tasks = (graph?.tasks ?? []) as Row[];
  const agents = (graph?.nodes ?? []) as Row[];
  const rawEdges = (graph?.edges ?? []) as Row[];
  if (!tasks.length && !agents.length) {
    return { nodes: [], edges: [] };
  }

  const agentLookup = buildAgentLookup(tasks, agents);
  const agentById = new Map<string, Row>();
  for (const agent of agents) {
    if (agent.agent_id) agentById.set(String(agent.agent_id), agent);
  }

  const nodeKeys: string[] = [];
  const taskByKey = new Map<string, Row>();
  for (let i = 0; i < tasks.length; i += 1) {
    const task = tasks[i];
    const key = String(task.node_key ?? `task_${i}`);
    if (!taskByKey.has(key)) {
      nodeKeys.push(key);
      taskByKey.set(key, task);
    }
  }
  const keySet = new Set(nodeKeys);

  const parentsByKey = new Map<string, string[]>();
  const edges: Edge[] = [];
  const edgeKeys = new Set<string>();

  for (const key of nodeKeys) {
    const task = taskByKey.get(key)!;
    const status = String(task.status ?? "");
    const deps = parseStringList(task.depends_on_json).filter((dep) =>
      keySet.has(dep)
    );
    parentsByKey.set(key, deps);
    for (const dep of deps) {
      const dedupKey = `dag:${dep}->${key}`;
      if (edgeKeys.has(dedupKey)) continue;
      edgeKeys.add(dedupKey);
      const isLive = status === "RUNNING" || status === "CLAIMED";
      edges.push({
        id: dedupKey,
        source: dep,
        target: key,
        animated: isLive,
        markerEnd: {
          type: MarkerType.ArrowClosed,
          color: isLive ? "#f5be72" : "#785739",
        },
        style: {
          stroke: isLive ? "#f5be72" : "#6c4e32",
          strokeWidth: isLive ? 1.8 : 1.2,
        },
      });
    }
  }

  for (let i = 0; i < rawEdges.length; i += 1) {
    const raw = rawEdges[i];
    const fromRaw = String(raw.from_agent_id ?? raw.from ?? raw.source ?? "");
    const toRaw = String(raw.to_agent_id ?? raw.to ?? raw.target ?? "");
    const source = agentLookup.get(fromRaw) ?? (keySet.has(fromRaw) ? fromRaw : "");
    const target = agentLookup.get(toRaw) ?? (keySet.has(toRaw) ? toRaw : "");
    if (!source || !target || source === target) continue;

    const edgeType = String(raw.type ?? "link");
    const dedupKey = `msg:${source}->${target}:${edgeType}`;
    if (edgeKeys.has(dedupKey)) continue;
    edgeKeys.add(dedupKey);

    if (edgeType !== "challenge") {
      const currentParents = parentsByKey.get(target) ?? [];
      if (!currentParents.includes(source)) {
        parentsByKey.set(target, [...currentParents, source]);
      }
    }
    const isChallenge = edgeType === "challenge";
    edges.push({
      id: String(raw.edge_id ?? `e_${i}`),
      source,
      target,
      label: edgeType,
      animated: !isChallenge,
      labelStyle: { fill: "#d49a54", fontSize: 10, fontFamily: "monospace" },
      labelBgStyle: { fill: "#120c08", fillOpacity: 0.9 },
      markerEnd: {
        type: MarkerType.ArrowClosed,
        color: isChallenge ? "#f26b5b" : "#e88d5d",
      },
      style: isChallenge
        ? { stroke: "#f26b5b", strokeDasharray: "4 3", strokeWidth: 1.4 }
        : { stroke: "#e88d5d", strokeWidth: 1.4 },
    });
  }

  const layers = computeLayers(nodeKeys, parentsByKey);
  const buckets = new Map<number, string[]>();
  for (const key of nodeKeys) {
    const layer = layers.get(key) ?? 0;
    const list = buckets.get(layer) ?? [];
    list.push(key);
    buckets.set(layer, list);
  }

  const nodes: Node[] = [];
  for (const [layer, keys] of [...buckets.entries()].sort((a, b) => a[0] - b[0])) {
    const startY = -((keys.length - 1) * 84) / 2;
    keys.forEach((key, rowIndex) => {
      const task = taskByKey.get(key)!;
      const role = String(task.role ?? "TASK");
      const status = String(task.status ?? "");
      const domain = String(task.domain ?? "");
      const asset = String(task.asset_id ?? "");
      const activeAgent = task.active_agent_id
        ? agentById.get(String(task.active_agent_id))
        : undefined;
      const tone = STATUS_TONE[status] ?? DEFAULT_TONE;
      const isSelected = selectedNodeKey === key;
      const meta = [domain, asset, status].filter(Boolean).join(" · ");
      nodes.push({
        id: key,
        sourcePosition: Position.Right,
        targetPosition: Position.Left,
        position: { x: layer * 190, y: Math.round(startY + rowIndex * 84) },
        data: {
          label: collapsed.has(key) ? role : `${role}\n${meta || status}`,
          task,
          agent: activeAgent ?? null,
        },
        style: {
          width: 158,
          padding: "6px 8px",
          fontSize: 10.5,
          fontFamily: "ui-monospace, Consolas, monospace",
          whiteSpace: "pre-line",
          borderRadius: 2,
          color: tone.color,
          border: `1px solid ${isSelected ? "#ffe3b8" : tone.border}`,
          background: tone.background,
          boxShadow: isSelected
            ? "0 0 0 1px #f5be72, 0 0 16px rgba(245, 190, 114, 0.32)"
            : tone.glow !== "transparent"
            ? `0 0 12px ${tone.glow}`
            : undefined,
        },
      });
    });
  }

  return { nodes, edges };
}
