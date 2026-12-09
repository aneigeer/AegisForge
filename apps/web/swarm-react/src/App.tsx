import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Background,
  Controls,
  ReactFlow,
  type Node,
} from "@xyflow/react";
import {
  approveApproval,
  createMission,
  deleteMission,
  getApproval,
  getApprovals,
  getAuditEvents,
  getBilling,
  getEvents,
  getGraph,
  getMe,
  getMetrics,
  getMissions,
  getModelProviders,
  getMonthlySla,
  getQuotas,
  getResident,
  getRuns,
  getSecopsPlugins,
  killRun,
  loginSession,
  logoutSession,
  pauseMission,
  pauseRun,
  rejectApproval,
  resumeMission,
  resumeRun,
  runMission,
  subscribeRunStream,
  type Row,
} from "./api";
import ConstellationCanvas from "./components/ConstellationCanvas";
import {
  ActivityMatrix,
  BillingChart,
  SlaRingGauge,
  formatCompact,
  formatMoney,
  formatPct,
} from "./components/TelemetryWidgets";
import { buildFlowGraph } from "./graph";

const GRAPH_REFRESH_EVENTS = new Set([
  "agent.spawned",
  "agent.status",
  "task.updated",
  "edge.created",
  "change.attached",
  "run.started",
  "run.paused",
  "run.resumed",
  "run.finished",
  "run.killed",
  "resync.required",
]);

function disclosureSummary(detail: Row | null, section: string): string {
  if (!detail) return "未选择审批项";
  const d = (detail.disclosure as Row | undefined) ?? detail;
  const block = d[section];
  if (!block || typeof block !== "object") return "未提供";
  const obj = block as Row;
  if (obj.provided === false) {
    return obj.reason ? `未提供（${String(obj.reason)}）` : "未提供";
  }
  switch (section) {
    case "操作":
      return String(obj.tool_name ?? "未提供");
    case "目标对象": {
      const items = Array.isArray(obj.items) ? obj.items : [];
      return items.length
        ? items.map((item) => JSON.stringify(item)).join("; ")
        : `${String(obj.object_count ?? 0)} targets`;
    }
    case "风险等级":
      return String(obj.effective_risk ?? "未提供");
    case "补偿方案":
      return obj.action
        ? `${String(obj.action)}${obj.description ? " · " + String(obj.description) : ""}`
        : "未提供";
    case "验证计划":
      return `assertions=${String(obj.assertion_count ?? 0)}/${String(obj.min_assertions ?? "-")}`;
    default:
      return JSON.stringify(obj);
  }
}

export default function App() {
  const [principal, setPrincipal] = useState<Row | null>(null);
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [tenantId, setTenantId] = useState("");
  const [otp, setOtp] = useState("");

  const [runs, setRuns] = useState<Row[]>([]);
  const [missions, setMissions] = useState<Row[]>([]);
  const [selectedRun, setSelectedRun] = useState("");
  const [selectedMission, setSelectedMission] = useState("");
  const [graph, setGraph] = useState<Row | null>(null);
  const [events, setEvents] = useState<Row[]>([]);

  const [approvals, setApprovals] = useState<Row[]>([]);
  const [approvalError, setApprovalError] = useState("");
  const [selectedApprovalId, setSelectedApprovalId] = useState("");
  const [approvalDetail, setApprovalDetail] = useState<Row | null>(null);
  const [rawModal, setRawModal] = useState<Row | null>(null);

  const [resident, setResident] = useState<Row[]>([]);
  const [metrics, setMetrics] = useState<Row[]>([]);
  const [quotas, setQuotas] = useState<Row>({});
  const [monthlySla, setMonthlySla] = useState<Row>({});
  const [billing, setBilling] = useState<Row>({ items: [], totals: {} });
  const [plugins, setPlugins] = useState<Row[]>([]);
  const [providers, setProviders] = useState<Row[]>([]);
  const [auditEvents, setAuditEvents] = useState<Row[]>([]);

  const [replaySeq, setReplaySeq] = useState<number | null>(null);
  const [streamLive, setStreamLive] = useState(false);
  const [collapsed, setCollapsed] = useState<Set<string>>(new Set());
  const [selectedNodeKey, setSelectedNodeKey] = useState<string | null>(null);
  const [inspector, setInspector] = useState<Row | null>(null);
  const [error, setError] = useState("");

  const [modalMode, setModalMode] = useState<"none" | "mission" | "auth">("none");
  const [newName, setNewName] = useState("db-appsec-patrol");
  const [newDomains, setNewDomains] = useState("database,appsec");
  const [newAssets, setNewAssets] = useState("lab_mysql_01");

  const refreshTimer = useRef<ReturnType<typeof setTimeout> | null>(null);

  const loadWorkspace = useCallback(async () => {
    try {
      setPrincipal(await getMe());
    } catch {
      setPrincipal(null);
    }

    const [
      runList,
      missionList,
      approvalList,
      resRes,
      metRes,
      quotaRes,
      slaRes,
      billRes,
      plugRes,
      provRes,
      audRes,
    ] = await Promise.all([
      getRuns().catch((e) => {
        setError(String(e));
        return [] as Row[];
      }),
      getMissions().catch(() => [] as Row[]),
      getApprovals()
        .then((items) => {
          setApprovalError("");
          return items;
        })
        .catch((e) => {
          setApprovalError(String(e));
          return [] as Row[];
        }),
      getResident(),
      getMetrics(),
      getQuotas(),
      getMonthlySla(),
      getBilling(),
      getSecopsPlugins(),
      getModelProviders(),
      getAuditEvents(),
    ]);

    setRuns(runList);
    setMissions(missionList);
    setApprovals(approvalList);
    setResident(resRes.data);
    setMetrics(Array.isArray(metRes.data.items) ? (metRes.data.items as Row[]) : []);
    setQuotas(quotaRes.data);
    setMonthlySla(slaRes.data);
    setBilling(billRes.data);
    setPlugins(Array.isArray(plugRes.data.domains) ? (plugRes.data.domains as Row[]) : []);
    setProviders(provRes.data);
    setAuditEvents(Array.isArray(audRes.data.items) ? (audRes.data.items as Row[]) : []);

    setSelectedRun((prev) => {
      if (prev && runList.some((r) => String(r.run_id ?? r.id ?? "") === prev)) {
        return prev;
      }
      return runList.length ? String(runList[0].run_id ?? runList[0].id ?? "") : "";
    });

    setSelectedApprovalId((prev) => {
      if (prev && approvalList.some((a) => String(a.approval_id ?? "") === prev)) {
        return prev;
      }
      return approvalList.length ? String(approvalList[0].approval_id ?? "") : "";
    });
  }, []);

  useEffect(() => {
    void loadWorkspace();
  }, [loadWorkspace]);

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
    if (!selectedApprovalId) {
      setApprovalDetail(null);
      return;
    }
    void getApproval(selectedApprovalId)
      .then((res) => setApprovalDetail(res))
      .catch(() => setApprovalDetail(null));
  }, [selectedApprovalId]);

  useEffect(() => {
    if (!selectedRun) {
      setGraph(null);
      setEvents([]);
      return;
    }
    setEvents([]);
    setCollapsed(new Set());
    setSelectedNodeKey(null);
    setInspector(null);
    void loadGraph(selectedRun, null);
    void loadEvents(selectedRun);
  }, [selectedRun, loadGraph, loadEvents]);

  useEffect(() => {
    if (!selectedRun || replaySeq != null) {
      setStreamLive(false);
      return;
    }
    setStreamLive(true);
    const unsubscribe = subscribeRunStream(selectedRun, {
      onSnapshot: (snapGraph) => {
        setGraph(snapGraph);
        setError("");
      },
      onEvent: (name, data, seq) => {
        if (seq != null) {
          setEvents((prev) => {
            if (prev.some((item) => Number(item.seq) === seq)) return prev;
            return [...prev, { seq, type: name, ...data }];
          });
        }
        if (name === "resync.required") {
          void loadEvents(selectedRun);
        }
        if (GRAPH_REFRESH_EVENTS.has(name)) {
          if (refreshTimer.current) clearTimeout(refreshTimer.current);
          refreshTimer.current = setTimeout(() => {
            void loadGraph(selectedRun, null);
            void loadWorkspace();
          }, 220);
        }
      },
      onError: (err) => setError(String(err)),
    });
    return () => {
      unsubscribe();
      if (refreshTimer.current) clearTimeout(refreshTimer.current);
    };
  }, [selectedRun, replaySeq, loadGraph, loadEvents, loadWorkspace]);

  const maxSeq = useMemo(() => {
    if (!events.length) return 0;
    return Math.max(...events.map((event) => Number(event.seq ?? 0)));
  }, [events]);

  const { nodes, edges } = useMemo(
    () => buildFlowGraph(graph, collapsed, selectedNodeKey),
    [graph, collapsed, selectedNodeKey]
  );

  const tasksList = useMemo(() => (graph?.tasks ?? []) as Row[], [graph]);
  const domainCounts = useMemo(() => {
    const counts = new Map<string, number>();
    for (const task of tasksList) {
      const d = String(task.domain || task.role || "control");
      counts.set(d, (counts.get(d) ?? 0) + 1);
    }
    return [...counts.entries()];
  }, [tasksList]);

  const pipelineStats = useMemo(() => {
    const total = tasksList.length;
    const succeeded = tasksList.filter(
      (t) => String(t.status ?? "") === "SUCCEEDED"
    ).length;
    const pct = total ? Math.round((succeeded / total) * 100) : 0;
    return { total, succeeded, pct };
  }, [tasksList]);

  const billingItems = useMemo(
    () => (billing.items ?? []) as Row[],
    [billing]
  );
  const billingTotals = useMemo(
    () => (billing.totals ?? {}) as Row,
    [billing]
  );

  const pendingCount = useMemo(
    () => approvals.filter((a) => String(a.status ?? "") === "PENDING").length,
    [approvals]
  );

  function toggleCollapse(id: string) {
    setCollapsed((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  async function handleLogin() {
    if (!username.trim() || !password) {
      setError("请输入用户名和密码");
      return;
    }
    try {
      const res = await loginSession({
        username: username.trim(),
        password,
        ...(tenantId.trim() ? { tenant_id: tenantId.trim() } : {}),
        ...(otp.trim() ? { otp: otp.trim() } : {}),
      });
      setPassword("");
      setOtp("");
      setPrincipal((res.principal as Row) ?? null);
      setError("");
      setModalMode("none");
      await loadWorkspace();
    } catch (err) {
      setError(String(err));
    }
  }

  async function handleLogout() {
    try {
      await logoutSession();
    } catch {
      // ignore if cookie already cleared
    }
    setPrincipal(null);
    setRuns([]);
    setMissions([]);
    setApprovals([]);
    setGraph(null);
    setEvents([]);
    setSelectedRun("");
  }

  async function actRun(kind: "pause" | "resume" | "kill") {
    if (!selectedRun) return;
    try {
      if (kind === "pause") await pauseRun(selectedRun);
      if (kind === "resume") await resumeRun(selectedRun);
      if (kind === "kill") await killRun(selectedRun);
      await loadGraph(selectedRun, null);
      await loadEvents(selectedRun);
      await loadWorkspace();
    } catch (err) {
      setError(String(err));
    }
  }

  async function decideApproval(approvalId: string, kind: "approve" | "reject") {
    try {
      if (kind === "approve") await approveApproval(approvalId);
      else await rejectApproval(approvalId, "cockpit-reject");
      setRawModal(null);
      await loadWorkspace();
      if (selectedRun) {
        await loadGraph(selectedRun, null);
        await loadEvents(selectedRun);
      }
    } catch (err) {
      setError(String(err));
    }
  }

  async function handleCreateAndRunMission(alsoRun: boolean) {
    try {
      const created = await createMission(
        newName.trim() || "patrol-mission",
        newDomains.split(",").map((s) => s.trim()).filter(Boolean),
        newAssets.split(",").map((s) => s.trim()).filter(Boolean),
        "L2"
      );
      const mid = String(created.mission_id ?? "");
      if (mid) setSelectedMission(mid);
      if (alsoRun && mid) {
        const res = await runMission(mid);
        const rid = String(res.run_id ?? "");
        if (rid) setSelectedRun(rid);
      }
      setModalMode("none");
      await loadWorkspace();
    } catch (err) {
      setError(String(err));
    }
  }

  async function handleMissionAction(kind: "run" | "pause" | "resume" | "delete") {
    if (!selectedMission) return;
    try {
      if (kind === "run") {
        const result = await runMission(selectedMission);
        const rid = String(result.run_id ?? "");
        if (rid) setSelectedRun(rid);
        setModalMode("none");
      }
      if (kind === "pause") await pauseMission(selectedMission);
      if (kind === "resume") await resumeMission(selectedMission);
      if (kind === "delete") {
        await deleteMission(selectedMission);
        setSelectedMission("");
      }
      await loadWorkspace();
    } catch (err) {
      setError(String(err));
    }
  }

  const maxCapCount = Math.max(
    1,
    ...plugins.map((p) =>
      Array.isArray(p.capabilities) ? p.capabilities.length : 1
    )
  );

  return (
    <div className="cockpit">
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
          <button
            type="button"
            className="btn-ghost"
            onClick={() => void loadWorkspace()}
          >
            SYNC
          </button>
          <button
            type="button"
            className="btn-ghost"
            onClick={() => setModalMode("auth")}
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
            onClick={() => setModalMode("mission")}
          >
            <span className="cta-main">SWARM CONSOLE</span>
            <span className="cta-sub">
              {missions.length} MISSIONS · + LAUNCH
            </span>
          </button>
        </div>
      </header>

      {error && (
        <div className="alert-bar">
          <span>ERR // {error}</span>
          <button type="button" onClick={() => setError("")}>
            DISMISS
          </button>
        </div>
      )}

      <div className="bento-grid">
        {/* ROW 1 LEFT: [02] AGENT DAG + INSPECTOR */}
        <section className="panel panel-dag">
          <div className="panel-head">
            <div className="panel-title">
              <span className="badge-num">02</span>
              <span>AGENT-DAG + BLACKBOARD</span>
            </div>
            <span className="status-tag">
              {replaySeq != null ? `REPLAY #${replaySeq}` : streamLive ? "LIVE" : "READY"}
            </span>
          </div>

          <div className="dag-flow-box">
            <ReactFlow
              nodes={nodes}
              edges={edges}
              onNodeClick={(_, node: Node) => {
                setSelectedNodeKey(node.id);
                setInspector(node.data as Row);
              }}
              onNodeDoubleClick={(_, node: Node) => toggleCollapse(node.id)}
              onlyRenderVisibleElements
              fitView
              fitViewOptions={{ padding: 0.14 }}
            >
              <Background color="#251a10" gap={18} />
              <Controls />
            </ReactFlow>
          </div>

          <div className="sub-terminal">
            <div className="sub-terminal-head">
              <span>
                node/{selectedNodeKey || "select-node-to-inspect"}
              </span>
              <span>
                {inspector && (inspector.task as Row)?.status
                  ? String((inspector.task as Row).status)
                  : `${nodes.length} nodes · ${edges.length} edges`}
              </span>
            </div>
            <pre className="sub-terminal-body">
              {inspector
                ? JSON.stringify(inspector, null, 2)
                : tasksList.length
                ? `已加载 ${tasksList.length} 个 DAG 节点。单击节点查看真实上下文，双击节点折叠标签。`
                : "暂无选中 Run 拓扑；请在右侧 [01] 选择 Run 或点击顶部 SWARM CONSOLE 新建巡检。"}
            </pre>
          </div>
        </section>

        {/* ROW 1 RIGHT: [01] SWARM-RUNS & CONSTELLATION */}
        <section className="panel panel-vault">
          <div className="panel-head">
            <div className="panel-title">
              <span className="badge-num">01</span>
              <span>SWARM-RUNS &amp; CONSTELLATION</span>
            </div>
            <div className="head-right-meta">
              <span className="meta-count">
                {selectedRun ? selectedRun.slice(0, 14) : "NO RUN"}
              </span>
              <span className="status-tag">
                {streamLive ? "SSE STREAM" : "READY"}
              </span>
            </div>
          </div>

          <div className="vault-split">
            <div className="vault-left">
              <div className="domain-list">
                {domainCounts.length > 0 ? (
                  domainCounts.map(([dom, count]) => (
                    <div key={dom} className="domain-row">
                      <span>• {dom}/</span>
                      <span className="num">{count}</span>
                    </div>
                  ))
                ) : (
                  <div className="domain-row dim">
                    <span>• resident_roles/</span>
                    <span className="num">{resident.length}</span>
                  </div>
                )}
              </div>

              <div className="run-list-label">RECENT RUNS ({runs.length})</div>
              <ul className="run-list">
                {runs.map((run, idx) => {
                  const rid = String(run.run_id ?? run.id ?? idx);
                  const st = String(run.status ?? "");
                  return (
                    <li
                      key={rid}
                      className={rid === selectedRun ? "active" : ""}
                      onClick={() => setSelectedRun(rid)}
                    >
                      <span className="run-id">{rid.slice(0, 16)}</span>
                      <span className={`run-st st-${st.toLowerCase()}`}>{st}</span>
                    </li>
                  );
                })}
                {!runs.length && <li className="dim">暂无 Run 记录</li>}
              </ul>

              <div className="run-controls">
                <button
                  type="button"
                  disabled={!selectedRun}
                  onClick={() => void actRun("pause")}
                >
                  PAUSE
                </button>
                <button
                  type="button"
                  disabled={!selectedRun}
                  onClick={() => void actRun("resume")}
                >
                  RESUME
                </button>
                <button
                  type="button"
                  className="danger"
                  disabled={!selectedRun}
                  onClick={() => void actRun("kill")}
                >
                  KILL
                </button>
              </div>

              <div className="recall-log">
                <div className="recall-line">
                  <span className="tag-recall">RECALL</span>
                  <span>
                    seq:{maxSeq} · events:{events.length}
                  </span>
                </div>
                {events.slice(-4).map((ev) => (
                  <div key={String(ev.seq)} className="recall-item">
                    #{String(ev.seq)} {String(ev.type ?? "")}
                  </div>
                ))}
              </div>
            </div>

            <div className="vault-right">
              <ConstellationCanvas
                graph={graph}
                resident={resident}
                selectedNodeKey={selectedNodeKey}
                onSelectNode={(key, task) => {
                  setSelectedNodeKey(key);
                  setInspector(task ? { task } : { resident_node: key });
                }}
              />
              <div className="constellation-footer">
                <span>
                  nodes {nodes.length || resident.length} · links {edges.length} ·
                  events {events.length}
                </span>
                <span>{replaySeq != null ? `SEQ #${replaySeq}` : "REALTIME"}</span>
              </div>
            </div>
          </div>
        </section>

        {/* ROW 2 LEFT: [04] PIPELINE & EVENT TRACE */}
        <section className="panel panel-pipeline">
          <div className="panel-head">
            <div className="panel-title">
              <span className="badge-num">04</span>
              <span>RUN-PIPELINE &amp; REPLAY-TRACE</span>
            </div>
            <div className="head-right-meta">
              <span className="meta-count">{pipelineStats.total} tasks</span>
              <span className="status-tag">
                {selectedRun ? (streamLive ? "ACTIVE" : "REPLAY") : "IDLE"}
              </span>
            </div>
          </div>

          <div className="pipeline-split">
            <div className="trace-pane">
              <div className="replay-row">
                <span>REPLAY</span>
                <input
                  type="range"
                  min={0}
                  max={maxSeq || 0}
                  value={replaySeq ?? maxSeq}
                  disabled={!selectedRun || maxSeq === 0}
                  onChange={(e) =>
                    void loadGraph(selectedRun, Number(e.target.value))
                  }
                />
                <button
                  type="button"
                  disabled={!selectedRun || replaySeq == null}
                  onClick={() => void loadGraph(selectedRun, null)}
                >
                  LIVE
                </button>
              </div>
              <ol className="trace-list">
                {events.map((ev) => {
                  const seq = Number(ev.seq ?? 0);
                  return (
                    <li
                      key={seq}
                      className={seq === replaySeq ? "active" : ""}
                      onClick={() => void loadGraph(selectedRun, seq)}
                    >
                      <span className="seq">#{seq}</span>
                      <span className="ev-type">{String(ev.type ?? "")}</span>
                    </li>
                  );
                })}
                {!events.length && (
                  <li className="dim">选择左侧 Run 后自动订阅实时 SSE 事件流</li>
                )}
              </ol>
            </div>

            <div className="stage-pane">
              <div className="stage-head">
                <span>pipeline</span>
                <span>
                  {pipelineStats.succeeded}/{pipelineStats.total}
                </span>
              </div>
              <ul className="stage-list">
                {tasksList.map((task) => {
                  const key = String(task.node_key ?? "");
                  const st = String(task.status ?? "PENDING");
                  const glyph =
                    st === "SUCCEEDED"
                      ? "✓"
                      : st === "RUNNING" || st === "CLAIMED"
                      ? "◐"
                      : st === "FAILED" || st === "CANCELLED"
                      ? "✕"
                      : "□";
                  return (
                    <li
                      key={key}
                      className={`stage-row st-${st.toLowerCase()}`}
                      onClick={() => {
                        setSelectedNodeKey(key);
                        setInspector({ task });
                      }}
                    >
                      <span className="glyph">{glyph}</span>
                      <span className="stage-role">
                        {String(task.role ?? key)}
                      </span>
                      <span className="stage-status">{st}</span>
                    </li>
                  );
                })}
                {!tasksList.length && (
                  <li className="dim">当前未选中正在运行的 DAG</li>
                )}
              </ul>

              <div className="convergence-box">
                <div className="conv-top">
                  <span>convergence ratio</span>
                  <span>
                    {pipelineStats.succeeded}/{pipelineStats.total} ({pipelineStats.pct}%)
                  </span>
                </div>
                <div className="seg-bar">
                  {Array.from({ length: Math.max(6, Math.min(12, pipelineStats.total || 6)) }).map(
                    (_, i, arr) => {
                      const lit =
                        pipelineStats.total > 0 &&
                        i < Math.round((pipelineStats.succeeded / pipelineStats.total) * arr.length);
                      return (
                        <span
                          key={i}
                          className={`seg-unit ${lit ? "lit" : ""}`}
                        />
                      );
                    }
                  )}
                </div>
              </div>
            </div>
          </div>
        </section>

        {/* ROW 2 RIGHT: [03] PLUGINS & RESIDENT NODES */}
        <section className="panel panel-plugins">
          <div className="panel-head">
            <div className="panel-title">
              <span className="badge-num">03</span>
              <span>PLUGINS &amp; RESIDENT-STATUS</span>
            </div>
            <div className="head-right-meta">
              <span className="meta-count">{plugins.length} domains</span>
              <span className="status-tag">READY</span>
            </div>
          </div>

          <div className="plugins-split">
            <div className="bar-list">
              <div className="subcol-head">
                <span>domains &amp; resident/</span>
                <span>capability · state</span>
              </div>
              {plugins.map((plug) => {
                const capCount = Array.isArray(plug.capabilities)
                  ? plug.capabilities.length
                  : 0;
                const widthPct = Math.round((capCount / maxCapCount) * 100);
                return (
                  <div key={String(plug.domain_id)} className="metric-bar-row">
                    <span className="bar-name">{String(plug.domain_id)}</span>
                    <div className="bar-track">
                      <div
                        className="bar-fill"
                        style={{ width: `${widthPct}%` }}
                      />
                    </div>
                    <span className="bar-val">{capCount}</span>
                  </div>
                );
              })}
              {resident.map((role) => {
                const active = Number(role.active_incidents ?? 0);
                const watched = Number(role.watched_assets ?? 0);
                const pct =
                  role.health_status === "HEALTHY" || role.health_status === "READY"
                    ? 75
                    : 30;
                return (
                  <div key={String(role.role_id)} className="metric-bar-row">
                    <span className="bar-name">
                      {String(role.role_id).toLowerCase()}
                    </span>
                    <div className="bar-track">
                      <div
                        className="bar-fill dim-amber"
                        style={{ width: `${pct}%` }}
                      />
                    </div>
                    <span className="bar-val">
                      {active}/{watched}
                    </span>
                  </div>
                );
              })}
            </div>

            <div className="micro-cards">
              <div className="micro-card">
                <div className="micro-head">resident/</div>
                <div className="micro-body">
                  {resident.slice(0, 5).map((r) => (
                    <div key={String(r.role_id)} className="pill-row">
                      <span>{String(r.role_id)}</span>
                      <span className="pill">{String(r.health_status ?? "-")}</span>
                    </div>
                  ))}
                  {!resident.length && <span className="dim">无常驻记录</span>}
                </div>
              </div>

              <div className="micro-card">
                <div className="micro-head">providers/</div>
                <div className="micro-body">
                  {providers.slice(0, 4).map((p) => (
                    <div key={String(p.provider_id ?? p.name)} className="pill-row">
                      <span>{String(p.name ?? p.provider_type)}</span>
                      <span className="pill">
                        {p.is_active ? "ACTIVE" : String(p.provider_type ?? "CFG")}
                      </span>
                    </div>
                  ))}
                  {!providers.length && (
                    <span className="dim">未配置 BYOK 模型源（走 env 配置）</span>
                  )}
                </div>
              </div>

              <div className="micro-card">
                <div className="micro-head">7d-metrics/</div>
                <div className="micro-body">
                  {metrics.slice(0, 4).map((m) => (
                    <div key={String(m.day)} className="pill-row">
                      <span>{String(m.day)}</span>
                      <span className="pill">{String(m.runs_total ?? 0)} runs</span>
                    </div>
                  ))}
                  {!metrics.length && <span className="dim">暂无 7 日聚合行</span>}
                </div>
              </div>

              <div className="micro-card">
                <div className="micro-head">28d-activity/</div>
                <div className="micro-body">
                  <ActivityMatrix items={billingItems} />
                </div>
              </div>
            </div>
          </div>
        </section>
      </div>

      {/* ROW 3: [06] BILLING, [07] APPROVALS, [05] SLA + QUOTA */}
      <div className="bottom-grid">
        <section className="panel panel-billing">
          <div className="panel-head">
            <div className="panel-title">
              <span className="badge-num">06</span>
              <span>BILLING &amp; USAGE-30D</span>
            </div>
            <span className="status-tag">
              {Number(billingTotals.cost_known_runs ?? 0) > 0 ? "PRICED" : "UNPRICED"}
            </span>
          </div>

          <div className="billing-body">
            <div className="billing-chart-col">
              <BillingChart items={billingItems} />
              <div className="chart-caption">
                <span>runs / day (bars) · tokens (line)</span>
              </div>
            </div>

            <div className="billing-stats-col">
              <div className="stat-kv">
                <span>RUNS (30D)</span>
                <span>{String(billingTotals.runs ?? 0)}</span>
              </div>
              <div className="stat-kv">
                <span>TOKENS</span>
                <span>{formatCompact(billingTotals.tokens_used ?? 0)}</span>
              </div>
              <div className="stat-kv">
                <span>TOOL CALLS</span>
                <span>{formatCompact(billingTotals.tool_calls_used ?? 0)}</span>
              </div>
              <div className="stat-kv">
                <span>COST (USD)</span>
                <span>{formatMoney(billingTotals.cost_usd)}</span>
              </div>
              <div className="stat-kv">
                <span>COST KNOWN</span>
                <span>{String(billingTotals.cost_known_runs ?? 0)} runs</span>
              </div>
              <a className="csv-link" href="/v1/swarm/reports/daily.csv" download>
                $ export swarm-daily.csv
              </a>
            </div>
          </div>
        </section>

        <section className="panel panel-approvals">
          <div className="panel-head">
            <div className="panel-title">
              <span className="badge-num">07</span>
              <span>APPROVAL-GATE &amp; DISCLOSURE</span>
            </div>
            <span className={approvalError ? "status-tag err" : "status-tag"}>
              {approvalError
                ? "ERR / CONFLICT"
                : pendingCount > 0
                ? `${pendingCount} PENDING`
                : "CLEAR"}
            </span>
          </div>

          <div className="approval-tabs">
            {approvals.slice(0, 9).map((item, idx) => {
              const id = String(item.approval_id ?? idx);
              return (
                <button
                  key={id}
                  type="button"
                  className={id === selectedApprovalId ? "tab active" : "tab"}
                  onClick={() => setSelectedApprovalId(id)}
                  title={`${id} (${String(item.status ?? "")})`}
                >
                  {idx + 1}
                </button>
              );
            })}
            {approvalError ? (
              <span className="err-inline">{approvalError}</span>
            ) : (
              !approvals.length && <span className="dim">暂无待审批单</span>
            )}
          </div>

          <div className="disclosure-list">
            <div className="disc-row">
              <span className="disc-tag">APPROVAL</span>
              <span className="disc-val">
                {selectedApprovalId || (approvalError ? "加载受阻" : "暂无待审批项")}
              </span>
            </div>
            <div className="disc-row">
              <span className="disc-tag">RISK / ST</span>
              <span className="disc-val">
                {approvalDetail
                  ? `${disclosureSummary(approvalDetail, "风险等级")} · ${String(
                      approvalDetail.status ?? "—"
                    )}`
                  : "—"}
              </span>
            </div>
            <div className="disc-row">
              <span className="disc-tag">ACTION</span>
              <span className="disc-val">
                {disclosureSummary(approvalDetail, "操作")}
              </span>
            </div>
            <div className="disc-row">
              <span className="disc-tag">TARGET</span>
              <span className="disc-val">
                {disclosureSummary(approvalDetail, "目标对象")}
              </span>
            </div>
            <div className="disc-row">
              <span className="disc-tag">COMPENSATE</span>
              <span className="disc-val">
                {disclosureSummary(approvalDetail, "补偿方案")}
              </span>
            </div>
            <div className="disc-row">
              <span className="disc-tag">VERIFY</span>
              <span className="disc-val">
                {disclosureSummary(approvalDetail, "验证计划")}
              </span>
            </div>
          </div>

          <div className="approval-actions">
            <button
              type="button"
              disabled={!selectedApprovalId}
              onClick={() => void decideApproval(selectedApprovalId, "approve")}
            >
              APPROVE
            </button>
            <button
              type="button"
              className="danger"
              disabled={!selectedApprovalId}
              onClick={() => void decideApproval(selectedApprovalId, "reject")}
            >
              REJECT
            </button>
            <button
              type="button"
              disabled={!approvalDetail}
              onClick={() => approvalDetail && setRawModal(approvalDetail)}
            >
              RAW SNAPSHOT
            </button>
          </div>
        </section>

        <section className="panel panel-sla">
          <div className="panel-head">
            <div className="panel-title">
              <span className="badge-num">05</span>
              <span>SLA &amp; QUOTA-INDEX</span>
            </div>
            <span className="status-tag">
              {monthlySla.sla_met === null
                ? "NO DATA"
                : monthlySla.sla_met
                ? "SLA MET"
                : "SLA MISS"}
            </span>
          </div>

          <div className="sla-body">
            <SlaRingGauge
              runsTotal={Number(monthlySla.runs_total ?? 0)}
              successRate={
                monthlySla.success_rate === null ||
                monthlySla.success_rate === undefined
                  ? null
                  : Number(monthlySla.success_rate)
              }
              slaTarget={
                monthlySla.sla_target === null ||
                monthlySla.sla_target === undefined
                  ? null
                  : Number(monthlySla.sla_target)
              }
            />
            <div className="sla-meta">
              <div className="stat-kv">
                <span>TIER</span>
                <span>{String(quotas.tier ?? "—")}</span>
              </div>
              <div className="stat-kv">
                <span>CONCURRENT CAP</span>
                <span>{String(quotas.max_concurrent_runs ?? "—")}</span>
              </div>
              <div className="stat-kv">
                <span>DAILY TOKENS CAP</span>
                <span>{formatCompact(quotas.max_daily_tokens)}</span>
              </div>
              <div className="stat-kv">
                <span>MONTHLY MTTR</span>
                <span>
                  {monthlySla.mttr_s === null || monthlySla.mttr_s === undefined
                    ? "—"
                    : `${String(monthlySla.mttr_s)}s`}
                </span>
              </div>
            </div>
          </div>

          <div className="audit-mini">
            <div className="audit-mini-head">RECENT WORM AUDIT EVENTS</div>
            {auditEvents.slice(0, 3).map((ev) => (
              <div key={String(ev.event_id ?? ev.seq)} className="audit-mini-row">
                <span>#{String(ev.seq ?? "-")}</span>
                <span>{String(ev.event_type ?? "")}</span>
              </div>
            ))}
            {!auditEvents.length && <div className="dim">暂无近期审计事件</div>}
          </div>
        </section>
      </div>

      {/* COMPACT MISSION / AUTH MODAL */}
      {modalMode !== "none" && (
        <div className="modal-backdrop" onClick={() => setModalMode("none")}>
          <div className="modal-card" onClick={(e) => e.stopPropagation()}>
            <div className="panel-head">
              <div className="panel-title">
                <span className="badge-num">{modalMode === "auth" ? "AUTH" : "SWARM"}</span>
                <span>
                  {modalMode === "auth"
                    ? "COOKIE SESSION AUTHENTICATION"
                    : "MISSION CONTROL & LAUNCHER"}
                </span>
              </div>
              <button type="button" onClick={() => setModalMode("none")}>
                CLOSE
              </button>
            </div>

            {modalMode === "auth" ? (
              <div className="modal-body">
                <p className="hint-line">
                  当前主体：
                  {principal
                    ? `${String(principal.user_id ?? "-")}@${String(
                        principal.tenant_id ?? "-"
                      )} (${String(principal.auth_method ?? "-")})`
                    : "未登录"}
                </p>
                <div className="form-grid">
                  <input
                    value={username}
                    onChange={(e) => setUsername(e.target.value)}
                    placeholder="用户名"
                    autoComplete="username"
                  />
                  <input
                    type="password"
                    value={password}
                    onChange={(e) => setPassword(e.target.value)}
                    placeholder="密码"
                    autoComplete="current-password"
                  />
                  <input
                    value={tenantId}
                    onChange={(e) => setTenantId(e.target.value)}
                    placeholder="租户 ID（可选）"
                  />
                  <input
                    value={otp}
                    onChange={(e) => setOtp(e.target.value)}
                    placeholder="OTP 动态码（可选）"
                  />
                </div>
                <div className="modal-actions">
                  <button
                    type="button"
                    className="btn-cta-sm"
                    onClick={() => void handleLogin()}
                  >
                    COOKIE LOGIN
                  </button>
                  <button
                    type="button"
                    className="danger"
                    onClick={() => void handleLogout()}
                  >
                    LOGOUT
                  </button>
                </div>
              </div>
            ) : (
              <div className="modal-body">
                <div className="form-grid">
                  <input
                    value={newName}
                    onChange={(e) => setNewName(e.target.value)}
                    placeholder="Mission 名称"
                  />
                  <input
                    value={newDomains}
                    onChange={(e) => setNewDomains(e.target.value)}
                    placeholder="域（逗号分隔，如 database,appsec）"
                  />
                  <input
                    value={newAssets}
                    onChange={(e) => setNewAssets(e.target.value)}
                    placeholder="资产（如 lab_mysql_01）"
                  />
                </div>
                <div className="modal-actions">
                  <button
                    type="button"
                    className="btn-cta-sm"
                    onClick={() => void handleCreateAndRunMission(true)}
                  >
                    CREATE &amp; RUN
                  </button>
                  <button
                    type="button"
                    onClick={() => void handleCreateAndRunMission(false)}
                  >
                    CREATE ONLY
                  </button>
                </div>

                <div className="sub-list-title">EXISTING MISSIONS ({missions.length})</div>
                <ul className="modal-mission-list">
                  {missions.map((m) => {
                    const id = String(m.mission_id ?? "");
                    return (
                      <li
                        key={id}
                        className={id === selectedMission ? "active" : ""}
                        onClick={() => setSelectedMission(id)}
                      >
                        <span>{String(m.name ?? id)}</span>
                        <span>{String(m.status ?? "")}</span>
                      </li>
                    );
                  })}
                </ul>
                <div className="modal-actions">
                  <button
                    type="button"
                    disabled={!selectedMission}
                    onClick={() => void handleMissionAction("run")}
                  >
                    RUN
                  </button>
                  <button
                    type="button"
                    disabled={!selectedMission}
                    onClick={() => void handleMissionAction("pause")}
                  >
                    PAUSE
                  </button>
                  <button
                    type="button"
                    disabled={!selectedMission}
                    onClick={() => void handleMissionAction("resume")}
                  >
                    RESUME
                  </button>
                  <button
                    type="button"
                    className="danger"
                    disabled={!selectedMission}
                    onClick={() => void handleMissionAction("delete")}
                  >
                    DELETE
                  </button>
                </div>
              </div>
            )}
          </div>
        </div>
      )}

      {/* APPROVAL RAW SNAPSHOT MODAL */}
      {rawModal && (
        <div className="modal-backdrop" onClick={() => setRawModal(null)}>
          <div className="modal-card wide" onClick={(e) => e.stopPropagation()}>
            <div className="panel-head">
              <div className="panel-title">
                <span className="badge-num">07</span>
                <span>SERVER DISCLOSURE SNAPSHOT · {String(rawModal.approval_id ?? "")}</span>
              </div>
              <button type="button" onClick={() => setRawModal(null)}>
                CLOSE
              </button>
            </div>
            <pre className="raw-json">
              {JSON.stringify(rawModal.disclosure ?? rawModal, null, 2)}
            </pre>
            <div className="modal-actions">
              <button
                type="button"
                className="btn-cta-sm"
                onClick={() =>
                  void decideApproval(String(rawModal.approval_id), "approve")
                }
              >
                APPROVE
              </button>
              <button
                type="button"
                className="danger"
                onClick={() =>
                  void decideApproval(String(rawModal.approval_id), "reject")
                }
              >
                REJECT
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
