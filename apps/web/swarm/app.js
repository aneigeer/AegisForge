const state = {
  runId: null,
  abort: null,
  reloadTimer: null,
  maxSeq: 0,
  replay: false,
};

const $ = (id) => document.getElementById(id);
const statusEl = $("status");
const canvasEl = $("canvas");
const runsEl = $("runs");
const eventsEl = $("events");
const residentEl = $("resident");
const metricsEl = $("metrics");
const inspectorEl = $("inspector");
const approvalsEl = $("approvals");
const replayEl = $("replay");
const replayLabelEl = $("replay-label");
const drawerEl = $("drawer");
const drawerBodyEl = $("drawer-body");
const drawerTitleEl = $("drawer-title");

async function api(path, options = {}) {
  const response = await fetch(path, Object.assign({ credentials: "include" }, options));
  if (!response.ok) {
    const text = await response.text();
    throw new Error(`${response.status} ${text.slice(0, 200)}`);
  }
  return response.headers.get("content-type")?.includes("application/json")
    ? response.json()
    : response.text();
}

function setStatus(text) {
  statusEl.textContent = text;
}

function renderRuns(runs) {
  runsEl.replaceChildren();
  if (!runs.length) {
    const p = document.createElement("p");
    p.textContent = "暂无 Run。先创建 Mission 并触发运行。";
    runsEl.appendChild(p);
    return;
  }
  for (const run of runs) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = `${run.run_id.slice(0, 18)} · ${run.status}`;
    button.className = run.run_id === state.runId ? "active" : "";
    button.addEventListener("click", () => openRun(run.run_id));
    runsEl.appendChild(button);
  }
}

function renderResident(items) {
  residentEl.replaceChildren();
  for (const item of items) {
    const row = document.createElement("div");
    row.className = "resident-row";
    row.textContent = `${item.role_id} · ${item.health_status}`;
    residentEl.appendChild(row);
  }
}

function renderGraph(graph) {
  state.graph = graph;
  state.maxSeq = Number(graph.seq || 0);
  if (!state.replay) {
    replayEl.max = String(Math.max(0, state.maxSeq));
    replayEl.value = String(Math.max(0, state.maxSeq));
    replayLabelEl.textContent = `seq ${Math.max(0, state.maxSeq)}`;
  }
  canvasEl.replaceChildren();
  const nodes = graph.nodes || [];
  const width = Math.max(canvasEl.clientWidth, 500);
  const height = Math.max(canvasEl.clientHeight, 420);
  const centerX = width / 2;
  const centerY = height / 2;
  const radius = Math.min(width, height) * 0.36;
  const indexed = new Map();
  nodes.forEach((node, index) => {
    const role = node.role || "?";
    const isOrchestrator = role === "ORCHESTRATOR";
    const angle = (index / Math.max(nodes.length, 1)) * Math.PI * 2;
    const x = isOrchestrator ? centerX : centerX + Math.cos(angle) * radius;
    const y = isOrchestrator ? centerY : centerY + Math.sin(angle) * radius;
    indexed.set(node.agent_id, { x, y });
    const el = document.createElement("div");
    el.className = `node ${node.status || "IDLE"}`;
    el.style.left = `${x}px`;
    el.style.top = `${y}px`;
    const strong = document.createElement("strong");
    strong.textContent = role;
    const small = document.createElement("small");
    small.textContent = node.status || "IDLE";
    el.append(strong, small);
    el.addEventListener("click", () => showInspector(node));
    canvasEl.appendChild(el);
  });
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("width", String(width));
  svg.setAttribute("height", String(height));
  svg.setAttribute("style", "position:absolute;inset:0;pointer-events:none");
  for (const edge of graph.edges || []) {
    const from = indexed.get(edge.from_agent_id);
    const to = indexed.get(edge.to_agent_id);
    if (!from || !to) continue;
    const line = document.createElementNS("http://www.w3.org/2000/svg", "line");
    line.setAttribute("x1", from.x);
    line.setAttribute("y1", from.y);
    line.setAttribute("x2", to.x);
    line.setAttribute("y2", to.y);
    line.setAttribute("stroke", edge.type === "challenge" ? "#dc2626" : "#475569");
    line.setAttribute("stroke-width", "1");
    line.setAttribute("stroke-dasharray", edge.type === "challenge" ? "4 3" : "0");
    svg.appendChild(line);
  }
  canvasEl.appendChild(svg);
}

async function decideApproval(approvalId, action, reasonInput) {
  const reason =
    action === "reject" && reasonInput ? reasonInput.value.trim() : "";
  if (action === "reject" && !reason) {
    setStatus("请输入拒绝原因");
    reasonInput?.focus();
    return;
  }
  try {
    await api(`/v1/approvals/${approvalId}/${action}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ reason: reason || null }),
    });
    await loadApprovals();
  } catch (error) {
    setStatus(String(error.message || error));
  }
}

async function loadApprovals() {
  try {
    const data = await api("/v1/approvals?status=PENDING&limit=20");
    approvalsEl.replaceChildren();
    if (!data.items?.length) {
      approvalsEl.textContent = "暂无";
      return;
    }
    for (const item of data.items) {
      const row = document.createElement("div");
      row.className = "approval-row";
      const title = document.createElement("strong");
      title.textContent = `${item.tool_name || "?"} · ${item.approval_id}`;
      const sub = document.createElement("small");
      sub.textContent = `任务 ${item.task_id || "-"} · 到期 ${item.expires_at || "-"}`;
      const disclosure = document.createElement("button");
      disclosure.type = "button";
      disclosure.textContent = "披露";
      disclosure.addEventListener("click", () => openDisclosure(item.approval_id));
      const approve = document.createElement("button");
      approve.type = "button";
      approve.textContent = "批准";
      approve.addEventListener("click", () => decideApproval(item.approval_id, "approve"));
      const reject = document.createElement("button");
      reject.type = "button";
      reject.textContent = "拒绝";
      reject.className = "danger";
      const reasonInput = document.createElement("input");
      reasonInput.type = "text";
      reasonInput.placeholder = "拒绝原因（拒绝时必填）";
      reasonInput.maxLength = 512;
      reject.addEventListener("click", () =>
        decideApproval(item.approval_id, "reject", reasonInput)
      );
      row.append(title, sub, disclosure, reasonInput, approve, reject);
      approvalsEl.appendChild(row);
    }
  } catch (error) {
    approvalsEl.textContent = String(error.message || error);
  }
}

// ---- G11：审批披露抽屉 -------------------------------------------------
// 三节（风险/补偿/验证计划）只能来自服务端创建时落库的快照；前端只渲染，
// 不改写也不补默认值——缺什么就显示"未提供 + 原因"。

function formatValue(value) {
  if (value === null || value === undefined) return "—";
  if (typeof value === "boolean") return value ? "是" : "否";
  if (Array.isArray(value)) return value.length ? `${value.length} 项` : "—";
  if (typeof value === "object") {
    return Object.entries(value)
      .map(([key, item]) => `${key}=${formatValue(item)}`)
      .join("；");
  }
  return String(value);
}

function sectionElement(title, block) {
  const section = document.createElement("section");
  section.className = "section";
  const head = document.createElement("div");
  head.className = "section-head";
  const heading = document.createElement("h3");
  heading.textContent = title;
  const badge = document.createElement("span");
  const provided = block && block.provided !== false;
  badge.className = `badge ${provided ? "ok" : "missing"}`;
  badge.textContent = provided ? "已提供" : "未提供";
  head.append(heading, badge);
  section.appendChild(head);

  if (!provided) {
    const note = document.createElement("p");
    note.className = "drawer-note";
    note.textContent = (block && block.reason) || "服务端未记录该节";
    section.appendChild(note);
    return section;
  }

  const list = document.createElement("dl");
  list.className = "kv";
  for (const [key, value] of Object.entries(block || {})) {
    if (key === "provided" || key === "reason") continue;
    if (Array.isArray(value)) {
      const dt = document.createElement("dt");
      dt.textContent = key;
      const dd = document.createElement("dd");
      if (value.length === 0) {
        dd.textContent = "—";
      } else {
        const ul = document.createElement("ul");
        ul.className = "items";
        for (const item of value) {
          const li = document.createElement("li");
          li.textContent = formatValue(item);
          ul.appendChild(li);
        }
        dd.appendChild(ul);
      }
      list.append(dt, dd);
      continue;
    }
    const dt = document.createElement("dt");
    dt.textContent = key;
    const dd = document.createElement("dd");
    dd.textContent = formatValue(value);
    list.append(dt, dd);
  }
  if (!list.children.length) {
    const note = document.createElement("p");
    note.className = "drawer-note";
    note.textContent = "该节无字段";
    section.appendChild(note);
  } else {
    section.appendChild(list);
  }
  return section;
}

async function openDisclosure(approvalId) {
  drawerTitleEl.textContent = `审批披露 · ${approvalId}`;
  drawerBodyEl.replaceChildren();
  drawerEl.hidden = false;
  const loading = document.createElement("p");
  loading.className = "drawer-note";
  loading.textContent = "正在加载披露快照…";
  drawerBodyEl.appendChild(loading);
  try {
    const detail = await api(`/v1/approvals/${encodeURIComponent(approvalId)}`);
    drawerBodyEl.replaceChildren();
    const disclosure = detail.disclosure || {};
    for (const [title, block] of Object.entries(disclosure)) {
      drawerBodyEl.appendChild(sectionElement(title, block));
    }
    const missing = detail.missing_required_fields || [];
    if (missing.length) {
      const note = document.createElement("p");
      note.className = "drawer-note";
      note.textContent = `缺必需字段（批准会被拒绝）：${missing.join("、")}`;
      drawerBodyEl.appendChild(note);
    }
    const digest = document.createElement("p");
    digest.className = "drawer-note";
    digest.textContent = `disclosure_digest=${(disclosure["绑定信息"] || {}).disclosure_digest || "—"}`;
    drawerBodyEl.appendChild(digest);
  } catch (error) {
    drawerBodyEl.replaceChildren();
    const failed = document.createElement("p");
    failed.className = "drawer-note";
    failed.textContent = String(error.message || error);
    drawerBodyEl.appendChild(failed);
  }
}

function closeDrawer() {
  drawerEl.hidden = true;
  drawerBodyEl.replaceChildren();
}

if (drawerEl) {
  $("drawer-close").addEventListener("click", closeDrawer);
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !drawerEl.hidden) closeDrawer();
  });
}

function showInspector(node) {
  inspectorEl.replaceChildren();
  const title = document.createElement("strong");
  title.textContent = `${node.role || "?"} · ${node.agent_id || ""}`;
  const lines = [
    `状态：${node.status || "IDLE"}`,
    `任务：${node.current_task_id || "无"}`,
    `Token：${node.tokens_used ?? 0}`,
    `成本：${node.cost_used ?? "未配置单价"}`,
  ];
  inspectorEl.appendChild(title);
  for (const line of lines) {
    const div = document.createElement("div");
    div.textContent = line;
    inspectorEl.appendChild(div);
  }
}

function renderMetrics(data) {
  metricsEl.replaceChildren();
  const items = (data && data.items) || [];
  if (!items.length) {
    const p = document.createElement("p");
    p.textContent = "暂无日汇总";
    metricsEl.appendChild(p);
    return;
  }
  const latest = items[0];
  const fields = [
    ["Runs", latest.runs_total],
    ["MTTR(s)", latest.mttr_s_p95],
    ["Tokens", latest.tokens_total],
    ["成本(USD)", latest.cost_usd ?? "未配置"],
  ];
  for (const [label, value] of fields) {
    const box = document.createElement("div");
    box.className = "metric";
    const strong = document.createElement("strong");
    strong.textContent = String(value ?? 0);
    const small = document.createElement("span");
    small.textContent = label;
    box.append(strong, small);
    metricsEl.appendChild(box);
  }
}

async function loadTimeline(runId) {
  const rows = await api(`/v1/swarm/runs/${runId}/events?limit=200`);
  for (const row of [...rows].reverse()) {
    addEvent(row.type, { seq: row.seq, payload: row.payload });
  }
}

function addEvent(name, data) {
  const row = document.createElement("div");
  row.className = "event-row";
  const seq = data && data.seq !== undefined ? `#${data.seq} ` : "";
  row.textContent = `${seq}${name}`;
  eventsEl.prepend(row);
  while (eventsEl.children.length > 80) eventsEl.lastChild.remove();
}

function scheduleReload() {
  if (state.replay) return;
  if (state.reloadTimer) return;
  state.reloadTimer = setTimeout(async () => {
    state.reloadTimer = null;
    if (state.runId) {
      try {
        renderGraph(await api(`/v1/swarm/runs/${state.runId}/graph`));
      } catch (error) {
        setStatus(String(error.message || error));
      }
    }
  }, 250);
}

async function consumeStream(runId) {
  if (state.abort) state.abort.abort();
  state.abort = new AbortController();
  const response = await fetch(`/v1/swarm/runs/${runId}/stream`, {
    credentials: "include",
    headers: { "Accept": "text/event-stream" },
    signal: state.abort.signal,
  });
  if (!response.ok || !response.body) {
    throw new Error(`SSE ${response.status}`);
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let split;
    while ((split = buffer.indexOf("\n\n")) >= 0) {
      const chunk = buffer.slice(0, split);
      buffer = buffer.slice(split + 2);
      let name = "message";
      let data = {};
      for (const line of chunk.split("\n")) {
        if (line.startsWith("event: ")) name = line.slice(7).trim();
        if (line.startsWith("data: ")) {
          try { data = JSON.parse(line.slice(6)); } catch (_) { data = { raw: line.slice(6) }; }
        }
      }
      addEvent(name, data);
      if (name === "run.snapshot") renderGraph(data.graph);
      if (["agent.spawned", "agent.status", "task.updated", "edge.created", "run.finished", "run.killed"].includes(name)) {
        scheduleReload();
      }
    }
  }
}

async function openRun(runId) {
  state.runId = runId;
  eventsEl.replaceChildren();
  setStatus(`Run ${runId} 连接中…`);
  try {
    renderGraph(await api(`/v1/swarm/runs/${runId}/graph`));
    loadTimeline(runId).catch(() => {});
    setStatus(`Run ${runId} 已连接`);
    consumeStream(runId).catch((error) => {
      if (String(error.name) !== "AbortError") setStatus(String(error.message || error));
    });
  } catch (error) {
    setStatus(String(error.message || error));
  }
}

async function load() {
  try {
    await loadApprovals();
    const [runs, resident, metrics] = await Promise.all([
      api("/v1/swarm/runs?limit=30"),
      api("/v1/swarm/resident"),
      api("/v1/swarm/metrics?days=7"),
    ]);
    renderResident(resident);
    renderMetrics(metrics);
    renderRuns(runs);
    if (!state.runId && runs.length) await openRun(runs[0].run_id);
    setStatus(`已加载 ${runs.length} 个 Run`);
  } catch (error) {
    setStatus(String(error.message || error));
  }
}

replayEl.addEventListener("input", async () => {
  if (!state.runId) return;
  const seq = Number(replayEl.value || 0);
  state.replay = true;
  replayLabelEl.textContent = `seq ${seq}`;
  try {
    renderGraph(await api(`/v1/swarm/runs/${state.runId}/graph?seq=${seq}`));
  } catch (error) {
    setStatus(String(error.message || error));
  }
});

$("live").addEventListener("click", async () => {
  state.replay = false;
  if (!state.runId) return;
  try {
    renderGraph(await api(`/v1/swarm/runs/${state.runId}/graph`));
    setStatus("已回到实时");
  } catch (error) {
    setStatus(String(error.message || error));
  }
});

$("reload").addEventListener("click", load);
$("login").addEventListener("click", async () => {
  const username = $("username").value.trim();
  const password = $("password").value;
  const otp = $("otp").value.trim();
  if (!username || !password) {
    setStatus("请输入用户名和密码");
    return;
  }
  const payload = { username, password };
  if (otp) payload.otp = otp;
  try {
    await api("/v1/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    $("password").value = "";
    $("otp").value = "";
    setStatus("已通过 HttpOnly Cookie 登录");
    await load();
  } catch (error) {
    setStatus(String(error.message || error));
  }
});
$("logout").addEventListener("click", async () => {
  try {
    await api("/v1/auth/logout", { method: "POST" });
  } catch (_) {
    // ignore
  }
  setStatus("已退出登录");
});
$("pause").addEventListener("click", async () => {
  if (!state.runId) return;
  try {
    await api(`/v1/swarm/runs/${state.runId}/pause`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ reason: "manual-pause" }),
    });
    setStatus(`Run ${state.runId} 已暂停`);
  } catch (error) {
    setStatus(String(error.message || error));
  }
});

$("resume").addEventListener("click", async () => {
  if (!state.runId) return;
  try {
    await api(`/v1/swarm/runs/${state.runId}/resume`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ reason: "manual-resume" }),
    });
    setStatus(`Run ${state.runId} 已恢复`);
  } catch (error) {
    setStatus(String(error.message || error));
  }
});

$("export").addEventListener("click", async () => {
  try {
    const response = await fetch("/v1/swarm/reports/daily.csv", {
      credentials: "include",
    });
    if (!response.ok) throw new Error(`CSV ${response.status}`);
    const blob = await response.blob();
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = "swarm-daily.csv";
    link.click();
    URL.revokeObjectURL(url);
  } catch (error) {
    setStatus(String(error.message || error));
  }
});

$("mission-create").addEventListener("click", async () => {
  const name = $("mission-name").value.trim();
  const interval = Number($("mission-interval").value || "300");
  if (!name) {
    setStatus("请输入巡检 Mission 名称");
    $("mission-name").focus();
    return;
  }
  if (!Number.isFinite(interval) || interval < 60) {
    setStatus("巡检间隔必须是不小于 60 秒的数字");
    $("mission-interval").focus();
    return;
  }
  try {
    const mission = await api("/v1/swarm/missions", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        name,
        trigger: { type: "cron", interval_s: Math.max(60, interval) },
        scope: { domains: ["database"] },
        policy: { autonomy_level: "L2", approval_roles: ["Approver"] },
      }),
    });
    await api(`/v1/swarm/missions/${mission.mission_id}/run`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    });
    $("mission-name").value = "";
    await load();
    setStatus(`Mission ${name} 已创建并触发`);
  } catch (error) {
    setStatus(String(error.message || error));
  }
});

$("kill-run").addEventListener("click", async () => {
  if (!state.runId) {
    setStatus("请先选择一个 Run");
    return;
  }
  const reason = $("kill-reason").value.trim();
  if (!reason) {
    setStatus("请输入终止原因");
    $("kill-reason").focus();
    return;
  }
  try {
    await api(`/v1/swarm/runs/${state.runId}/kill`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ reason }),
    });
    $("kill-reason").value = "";
    setStatus(`Run ${state.runId} 已请求终止`);
  } catch (error) {
    setStatus(String(error.message || error));
  }
});

load();
