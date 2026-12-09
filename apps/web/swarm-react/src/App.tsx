import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Background,
  Controls,
  MiniMap,
  ReactFlow,
  type Edge,
  type Node,
} from "@xyflow/react";
import { getGraph, getRuns, killRun, pauseRun, resumeRun } from "./api";

type RunRow = Record<string, unknown>;

export default function App() {
  const [runs, setRuns] = useState<RunRow[]>([]);
  const [selected, setSelected] = useState("");
  const [graph, setGraph] = useState<Record<string, unknown> | null>(null);
  const [inspector, setInspector] = useState<Node | null>(null);
  const [error, setError] = useState("");

  const loadRuns = useCallback(async () => {
    try {
      setRuns(await getRuns());
      setError("");
    } catch (err) {
      setError(String(err));
    }
  }, []);

  useEffect(() => {
    void loadRuns();
  }, [loadRuns]);

  const loadGraph = useCallback(async (runId: string) => {
    try {
      setGraph(await getGraph(runId));
      setError("");
    } catch (err) {
      setError(String(err));
    }
  }, []);

  useEffect(() => {
    if (selected) void loadGraph(selected);
  }, [selected, loadGraph]);

  const { nodes, edges } = useMemo(() => {
    const tasks = (graph?.tasks ?? []) as Record<string, unknown>[];
    const cols = 4;
    const ns: Node[] = tasks.map((task, index) => ({
      id: String(task.node_key ?? index),
      position: {
        x: (index % cols) * 220,
        y: Math.floor(index / cols) * 130,
      },
      data: {
        label: `${String(task.role ?? "TASK")} · ${String(task.status ?? "")}`,
      },
      style: { width: 180, padding: 8, fontSize: 12 },
    }));
    const rawEdges = (graph?.edges ?? []) as Record<string, unknown>[];
    const es: Edge[] = rawEdges.map((edge, index) => ({
      id: `e${index}`,
      source: String(edge.from ?? edge.source ?? ""),
      target: String(edge.to ?? edge.target ?? ""),
      animated: true,
    }));
    return { nodes: ns, edges: es };
  }, [graph]);

  async function act(kind: "pause" | "resume" | "kill") {
    if (!selected) return;
    try {
      if (kind === "pause") await pauseRun(selected);
      if (kind === "resume") await resumeRun(selected);
      if (kind === "kill") await killRun(selected);
      await loadGraph(selected);
      await loadRuns();
    } catch (err) {
      setError(String(err));
    }
  }

  return (
    <div className="layout">
      <aside className="sidebar">
        <h1>蜂群画布</h1>
        <button onClick={() => void loadRuns()}>刷新 Run</button>
        <ul>
          {runs.map((run, index) => {
            const id = String(run.run_id ?? run.id ?? index);
            return (
              <li
                key={id}
                className={id === selected ? "active" : ""}
                onClick={() => setSelected(id)}
              >
                <div>{id}</div>
                <small>{String(run.status ?? "")}</small>
              </li>
            );
          })}
        </ul>
        {error && <p className="error">{error}</p>}
      </aside>
      <main className="canvas">
        <div className="toolbar">
          <span>Run: {selected || "未选择"}</span>
          <button disabled={!selected} onClick={() => void act("pause")}>
            暂停
          </button>
          <button disabled={!selected} onClick={() => void act("resume")}>
            恢复
          </button>
          <button disabled={!selected} onClick={() => void act("kill")}>
            Kill
          </button>
        </div>
        <div className="flow">
          <ReactFlow
            nodes={nodes}
            edges={edges}
            onNodeClick={(_, node) => setInspector(node)}
            onlyRenderVisibleElements
            fitView
          >
            <Background />
            <Controls />
            <MiniMap />
          </ReactFlow>
        </div>
        {inspector && (
          <pre className="inspector">{JSON.stringify(inspector.data, null, 2)}</pre>
        )}
      </main>
    </div>
  );
}
