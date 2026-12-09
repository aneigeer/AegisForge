const state = { token: localStorage.getItem("dg_portal_token") || "" };

const $ = (id) => document.getElementById(id);
const statusEl = $("status");
const slaEl = $("sla");
const billingEl = $("billing");

function token() {
  const value = $("token").value.trim() || state.token;
  if (value) {
    state.token = value;
    localStorage.setItem("dg_portal_token", value);
  }
  return value;
}

async function api(path) {
  const response = await fetch(path, {
    headers: { "Authorization": `Bearer ${token()}` },
  });
  if (!response.ok) {
    throw new Error(`${response.status} ${(await response.text()).slice(0, 200)}`);
  }
  return response.json();
}

function monthValue() {
  const el = $("month");
  if (el.value) return el.value;
  const now = new Date();
  return `${now.getUTCFullYear()}-${String(now.getUTCMonth() + 1).padStart(2, "0")}`;
}

function pct(value) {
  if (value === null || value === undefined) return "—";
  return `${(Number(value) * 100).toFixed(2)}%`;
}

function money(value) {
  if (value === null || value === undefined) return "—";
  return `$${Number(value).toFixed(4)}`;
}

function num(value) {
  if (value === null || value === undefined) return "—";
  return String(value);
}

function card(label, value, tone) {
  const wrapper = document.createElement("dl");
  wrapper.className = `card${tone ? " " + tone : ""}`;
  const dt = document.createElement("dt");
  dt.textContent = label;
  const dd = document.createElement("dd");
  dd.textContent = value;
  wrapper.append(dt, dd);
  return wrapper;
}

async function loadSla() {
  const data = await api(`/v1/swarm/reports/monthly?month=${encodeURIComponent(monthValue())}`);
  slaEl.replaceChildren();
  const tone = data.sla_met === null ? "" : data.sla_met ? "good" : "warn";
  slaEl.append(
    card("Run 总数", num(data.runs_total)),
    card("成功率", pct(data.success_rate), tone),
    card("MTTR", data.mttr_s === null ? "—" : `${data.mttr_s}s`),
    card("Token", num(data.tokens_used)),
    card("工具调用", num(data.tool_calls_used)),
    card("成本", money(data.cost_usd)),
  );
  const note = $("sla-note");
  const parts = [];
  if (data.sla_met === null) parts.push("本月无 Run，成功率与达标判定为空（不按 0 处理）");
  else parts.push(`SLA 目标 ${pct(data.sla_target)}，${data.sla_met ? "达标" : "未达标"}`);
  if (data.cost_known_runs === 0) parts.push("成本单价未配置，成本显示为 —（不估算）");
  parts.push(`生成于 ${data.generated_at}（UTC）`);
  note.textContent = parts.join("；");
}

async function loadBilling() {
  const data = await api("/v1/swarm/billing?days=30");
  billingEl.replaceChildren();
  if (!data.items.length) {
    billingEl.textContent = "近 30 天无用量记录";
    return;
  }
  const table = document.createElement("table");
  const head = document.createElement("thead");
  const headRow = document.createElement("tr");
  for (const label of ["日期", "Run", "Token", "工具调用", "成本"]) {
    const th = document.createElement("th");
    th.textContent = label;
    headRow.appendChild(th);
  }
  head.appendChild(headRow);
  const body = document.createElement("tbody");
  for (const item of data.items) {
    const row = document.createElement("tr");
    for (const value of [
      item.day,
      item.runs,
      item.tokens_used,
      item.tool_calls_used,
      money(item.cost_usd),
    ]) {
      const cell = document.createElement("td");
      cell.textContent = String(value);
      row.appendChild(cell);
    }
    body.appendChild(row);
  }
  table.append(head, body);
  billingEl.appendChild(table);
  const totals = data.totals;
  $("billing-note").textContent =
    `合计：Run ${totals.runs}，Token ${totals.tokens_used}，工具调用 ${totals.tool_calls_used}，` +
    `成本 ${money(totals.cost_usd)}（成本已知 Run ${totals.cost_known_runs} 个）`;
}

async function reload() {
  statusEl.textContent = "加载中…";
  try {
    await Promise.all([loadSla(), loadBilling()]);
    statusEl.textContent = "只读视图：数据来自服务端实测";
  } catch (error) {
    statusEl.textContent = String(error.message || error);
  }
}

$("reload").addEventListener("click", reload);
$("month").addEventListener("change", () => loadSla().catch((error) => {
  statusEl.textContent = String(error.message || error);
}));
$("token").addEventListener("change", token);

const now = new Date();
$("month").value = `${now.getUTCFullYear()}-${String(now.getUTCMonth() + 1).padStart(2, "0")}`;
reload();
