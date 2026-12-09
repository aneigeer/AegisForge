import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Background,
  Controls,
  MiniMap,
  ReactFlow,
  type Edge,
  type Node,
} from "@xyflow/react";
import {
  approveApproval,
  createMission,
  deleteMission,
  getApproval,
  getApprovals,
  getEvents,
  getGraph,
  getMissions,
  getRuns,
  killRun,
  pauseMission,
  pauseRun,
  rejectApproval,
  resumeMission,
  resumeRun,
  runMission,
} from "./api";

type Row = Record<string, unknown>;

export default function App() {
  const [runs, setRuns] = useState<Row[]>([]);
  const [missions, setMissions] = useState<Row[]>([]);
  const [selected, setSelected] = useState("");
  const [selectedMission, setSelectedMission] = useState("");
  const [graph, setGraph] = useState<Row | null>(null);
  const [events, setEvents] = useState<Row[]>([]);
  const [approvals, setApprovals] = useState<Row[]>([]);
  const [drawer, setDrawer] = useState<Row | null>(null);
  const [replaySeq, setReplaySeq] = useState<number | null>(null);
  const [collapsed, setCollapsed] = useState<Set<string>>(new Set());
  const [inspector, setInspector] = useState<Node | null>(null);
  const [error, setError] = useState("");
  const [newName, setNewName] = useState("canvas-mission");
  const [newDomains, setNewDomains] = useState("database");
  const [newAssets, setNewAssets] = useState("a1,a2");

  const loadRuns = useCallback(async () => {
    try {
      setRuns(await getRuns());
      setError("");
    } catch (err) {
      setError(String(err));
    }
  }, []);

  const loadMissions = useCallback(async () => {
    try {
      setMissions(await getMissions());
    } catch (err) {
      setError(String(err));
    }
  }, []);

  const loadApprovals = useCallback(async () => {
    try {
      setApprovals(await getApprovals());
    } catch (err) {
      setError(String(err));
    }
  }, []);

  useEffect(() => {
    void loadRuns();
    void loadMissions();
    void loadApprovals();
  }, [loadRuns, loadMissions, loadApprovals]);

  const loadGraph = useCallback(async (runId: string, seq: number | null) => {
    try {
      setGraph(await getGraph(runId, seq));
      setReplaySeq(seq);
      setError("");
    } catch (err) {
      setError(String(err));
    }
  }, []);

  const loadEvents = useCallback(async (runId: string) => {
    try {
      setEvents(await getEvents(runId));
    } catch (err) {
      setError(String(err));
    }
  }, []);

  useEffect(() => {
    if (!selected) return;
    setEvents([]);
    setCollapsed(new Set());
    void loadGraph(selected, null);
    void loadEvents(selected);
  }, [selected, loadGraph, loadEvents]);

  useEffect(() => {
    if (!selected || replaySeq != null) return;
    const timer = setInterval(() => {
      void loadGraph(selected, null);
      void loadEvents(selected);
    }, 3000);
    return () => clearInterval(timer);
  }, [selected, replaySeq, loadGraph, loadEvents]);

  const maxSeq = useMemo(() => {
    if (!events.length) return 0;
    return Math.max(...events.map((event) => Number(event.seq ?? 0)));
  }, [events]);

  const { nodes, edges } = useMemo(() => {
    const tasks = (graph?.tasks ?? []) as Row[];
    const cols = 4;
    const ns: Node[] = tasks.map((task, index) => {
      const key = String(task.node_key ?? index);
      const role = String(task.role ?? "TASK");
      const status = String(task.status ?? "");
      return {
        id: key,
        position: {
          x: (index % cols) * 220,
          y: Math.floor(index / cols) * 130,
        },
        data: { label: collapsed.has(key) ? role : `${role} · ${status}` },
        style: { width: 180, padding: 8, fontSize: 12 },
      };
    });
    const rawEdges = (graph?.edges ?? []) as Row[];
    const es: Edge[] = rawEdges.map((edge, index) => ({
      id: `e${index}`,
      source: String(edge.from ?? edge.source ?? ""),
      target: String(edge.to ?? edge.target ?? ""),
      animated: true,
    }));
    return { nodes: ns, edges: es };
  }, [graph, collapsed]);

  function toggleCollapse(id: string) {
    setCollapsed((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  async function act(kind: "pause" | "resume" | "kill") {
    if (!selected) return;
    try {
      if (kind === "pause") await pauseRun(selected);
      if (kind === "resume") await resumeRun(selected);
      if (kind === "kill") await killRun(selected);
      await loadGraph(selected, null);
      await loadEvents(selected);
      await loadRuns();
    } catch (err) {
      setError(String(err));
    }
  }

  async function openApproval(approvalId: string) {
    try {
      setDrawer(await getApproval(approvalId));
    } catch (err) {
      setError(String(err));
    }
  }

  async function decide(approvalId: string, kind: "approve" | "reject") {
    try {
      if (kind === "approve") await approveApproval(approvalId);
      else await rejectApproval(approvalId, "canvas-reject");
      setDrawer(null);
      await loadApprovals();
    } catch (err) {
      setError(String(err));
    }
  }

  async function handleCreateMission() {
    try {
      const created = await createMission(
        newName,
        newDomains.split(",").map((s) => s.trim()).filter(Boolean),
        newAssets.split(",").map((s) => s.trim()).filter(Boolean),
        "L2"
      );
      const id = String(created.mission_id ?? "");
      if (id) setSelectedMission(id);
      await loadMissions();
    } catch (err) {
      setError(String(err));
    }
  }

  async function missionAction(kind: "run" | "pause" | "resume" | "delete") {
    if (!selectedMission) return;
    try {
      if (kind === "run") {
        const result = await runMission(selectedMission);
        const runId = String(result.run_id ?? "");
        if (runId) setSelected(runId);
        await loadRuns();
      }
      if (kind === "pause") await pauseMission(selectedMission);
      if (kind === "resume") await resumeMission(selectedMission);
      if (kind === "delete") {
        await deleteMission(selectedMission);
        setSelectedMission("");
      }
      await loadMissions();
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

        <h2>Mission</h2>
        <div className="mission-form">
          <input value={newName} onChange={(e) => setNewName(e.target.value)} />
          <input
            value={newDomains}
            onChange={(e) => setNewDomains(e.target.value)}
            placeholder="domains"
          />
          <input
            value={newAssets}
            onChange={(e) => setNewAssets(e.target.value)}
            placeholder="assets"
          />
          <button onClick={() => void handleCreateMission()}>创建</button>
        </div>
        <ul>
          {missions.map((mission, index) => {
            const id = String(mission.mission_id ?? index);
            return (
              <li
                key={id}
                className={id === selectedMission ? "active" : ""}
                onClick={() => setSelectedMission(id)}
              >
                <div>{String(mission.name ?? id)}</div>
                <small>{String(mission.status ?? "")}</small>
              </li>
            );
          })}
        </ul>
        <div className="mission-actions">
          <button disabled={!selectedMission} onClick={() => void missionAction("run")}>
            运行
          </button>
          <button disabled={!selectedMission} onClick={() => void missionAction("pause")}>
            暂停
          </button>
          <button disabled={!selectedMission} onClick={() => void missionAction("resume")}>
            恢复
          </button>
          <button disabled={!selectedMission} onClick={() => void missionAction("delete")}>
            删除
          </button>
        </div>

        <h2>待审批</h2>
        <ul>
          {approvals.map((item, index) => {
            const id = String(item.approval_id ?? index);
            return (
              <li key={id} onClick={() => void openApproval(id)}>
                <div>{id}</div>
                <small>{String(item.status ?? "")}</small>
              </li>
            );
          })}
        </ul>
        {!approvals.length && <p className="hint">暂无待审批</p>}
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
          <a className="export" href="/v1/swarm/reports/daily.csv" download>
            导出日报
          </a>
          <label className="replay">
            回放
            <input
              type="range"
              min={0}
              max={maxSeq || 0}
              value={replaySeq ?? maxSeq}
              disabled={!selected || maxSeq === 0}
              onChange={(event) =>
                void loadGraph(selected, Number(event.target.value))
              }
            />
            <span>{replaySeq ?? "实时"}</span>
            <button
              disabled={!selected || replaySeq == null}
              onClick={() => void loadGraph(selected, null)}
            >
              回到实时
            </button>
          </label>
        </div>

        <div className="flow">
          <ReactFlow
            nodes={nodes}
            edges={edges}
            onNodeClick={(_, node) => setInspector(node)}
            onNodeDoubleClick={(_, node) => toggleCollapse(node.id)}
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

      <aside className="timeline">
        <h2>事件时间线</h2>
        <ol>
          {events.map((event) => {
            const seq = Number(event.seq ?? 0);
            return (
              <li
                key={seq}
                className={seq === replaySeq ? "active" : ""}
                onClick={() => void loadGraph(selected, seq)}
              >
                <span className="seq">#{seq}</span>
                <span className="type">{String(event.type ?? "")}</span>
              </li>
            );
          })}
        </ol>
        {!events.length && <p className="hint">选择 Run 后加载事件</p>}
      </aside>

      {drawer && (
        <div className="drawer" onClick={() => setDrawer(null)}>
          <div className="drawer-body" onClick={(e) => e.stopPropagation()}>
            <h2>审批披露 · {String(drawer.approval_id ?? "")}</h2>
            <pre>{JSON.stringify(drawer.disclosure ?? drawer, null, 2)}</pre>
            <div className="drawer-actions">
              <button
                onClick={() =>
                  void decide(String(drawer.approval_id), "approve")
                }
              >
                批准
              </button>
              <button
                onClick={() => void decide(String(drawer.approval_id), "reject")}
              >
                拒绝
              </button>
              <button onClick={() => setDrawer(null)}>关闭</button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
