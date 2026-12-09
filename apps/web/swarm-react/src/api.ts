const swarmBase = "/v1/swarm";

export type Row = Record<string, unknown>;

export async function fetchJson<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, {
    credentials: "include",
    ...init,
  });
  if (!res.ok) {
    throw new Error(`${res.status} ${(await res.text()).slice(0, 200)}`);
  }
  return (await res.json()) as T;
}

export async function fetchOptional<T>(
  url: string,
  fallback: T
): Promise<{ data: T; error: string | null }> {
  try {
    return { data: await fetchJson<T>(url), error: null };
  } catch (err) {
    return { data: fallback, error: String(err) };
  }
}

export const getMe = () => fetchJson<Row>("/v1/auth/me");

export const loginSession = (params: {
  username: string;
  password: string;
  tenant_id?: string;
  otp?: string;
}) =>
  fetchJson<Row>("/v1/auth/login", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(params),
  });

export const logoutSession = () =>
  fetchJson<Row>("/v1/auth/logout", { method: "POST" });

export async function getRuns(): Promise<Row[]> {
  const data = await fetchJson<unknown>(`${swarmBase}/runs?limit=24`);
  if (Array.isArray(data)) return data as Row[];
  const obj = data as Row;
  return (obj.items ?? obj.runs ?? []) as Row[];
}

export const getGraph = (runId: string, seq?: number | null) =>
  fetchJson<Row>(
    `${swarmBase}/runs/${encodeURIComponent(runId)}/graph${
      seq == null ? "" : `?seq=${seq}`
    }`
  );

export const getEvents = (runId: string) =>
  fetchJson<Row[]>(
    `${swarmBase}/runs/${encodeURIComponent(runId)}/events?limit=200`
  );

export const pauseRun = (runId: string) =>
  fetchJson(`${swarmBase}/runs/${encodeURIComponent(runId)}/pause`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: "{}",
  });

export const resumeRun = (runId: string) =>
  fetchJson(`${swarmBase}/runs/${encodeURIComponent(runId)}/resume`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: "{}",
  });

export const killRun = (runId: string) =>
  fetchJson(`${swarmBase}/runs/${encodeURIComponent(runId)}/kill`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ reason: "cockpit" }),
  });

export async function getMissions(): Promise<Row[]> {
  const data = await fetchJson<unknown>(`${swarmBase}/missions`);
  if (Array.isArray(data)) return data as Row[];
  const obj = data as Row;
  return (obj.items ?? []) as Row[];
}

export const createMission = (
  name: string,
  domains: string[],
  assets: string[],
  autonomy: string
) =>
  fetchJson<Row>(`${swarmBase}/missions`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      name,
      scope: { domains, assets },
      policy: { autonomy_level: autonomy, approval_roles: ["Approver"] },
    }),
  });

export const runMission = (missionId: string) =>
  fetchJson<Row>(`${swarmBase}/missions/${encodeURIComponent(missionId)}/run`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: "{}",
  });

export const pauseMission = (missionId: string) =>
  fetchJson(`${swarmBase}/missions/${encodeURIComponent(missionId)}/pause`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: "{}",
  });

export const resumeMission = (missionId: string) =>
  fetchJson(`${swarmBase}/missions/${encodeURIComponent(missionId)}/resume`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: "{}",
  });

export const deleteMission = (missionId: string) =>
  fetchJson(`${swarmBase}/missions/${encodeURIComponent(missionId)}`, {
    method: "DELETE",
  });

export async function getApprovals(): Promise<Row[]> {
  const data = await fetchJson<Row>("/v1/approvals?status=PENDING&limit=20");
  return (data.items ?? []) as Row[];
}

export const getApproval = (approvalId: string) =>
  fetchJson<Row>(`/v1/approvals/${encodeURIComponent(approvalId)}`);

export const approveApproval = (approvalId: string) =>
  fetchJson(`/v1/approvals/${encodeURIComponent(approvalId)}/approve`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ reason: "cockpit-approve" }),
  });

export const rejectApproval = (approvalId: string, reason: string) =>
  fetchJson(`/v1/approvals/${encodeURIComponent(approvalId)}/reject`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ reason }),
  });

export const getResident = () => fetchOptional<Row[]>(`${swarmBase}/resident`, []);
export const getMetrics = () => fetchOptional<Row>(`${swarmBase}/metrics?days=7`, { items: [] });
export const getQuotas = () => fetchOptional<Row>(`${swarmBase}/quotas`, {});
export const getMonthlySla = () => fetchOptional<Row>(`${swarmBase}/reports/monthly`, {});
export const getBilling = () => fetchOptional<Row>(`${swarmBase}/billing?days=30`, { items: [], totals: {} });
export const getSecopsPlugins = () => fetchOptional<Row>("/v1/secops/plugins", { domains: [] });
export const getModelProviders = () => fetchOptional<Row[]>("/v1/model-providers", []);
export const getAuditEvents = () => fetchOptional<Row>("/v1/audit/events?limit=8", { items: [] });

export interface StreamHandlers {
  onSnapshot: (graph: Row, lastSeq: number) => void;
  onEvent: (name: string, data: Row, seq: number | null) => void;
  onError: (err: unknown) => void;
}

export function subscribeRunStream(
  runId: string,
  handlers: StreamHandlers
): () => void {
  const controller = new AbortController();
  let lastSeq: number | null = null;
  let retryTimer: ReturnType<typeof setTimeout> | null = null;

  const scheduleReconnect = () => {
    if (controller.signal.aborted) return;
    retryTimer = setTimeout(() => {
      void connect();
    }, 1500);
  };

  async function connect() {
    if (controller.signal.aborted) return;
    try {
      const headers: Record<string, string> = { Accept: "text/event-stream" };
      if (lastSeq != null) {
        headers["Last-Event-ID"] = String(lastSeq);
      }
      const res = await fetch(
        `${swarmBase}/runs/${encodeURIComponent(runId)}/stream`,
        {
          credentials: "include",
          headers,
          signal: controller.signal,
        }
      );
      if (!res.ok || !res.body) {
        throw new Error(`SSE ${res.status}`);
      }
      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      while (!controller.signal.aborted) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true }).replace(/\r\n/g, "\n");
        let splitIdx: number;
        while ((splitIdx = buffer.indexOf("\n\n")) >= 0) {
          const chunk = buffer.slice(0, splitIdx);
          buffer = buffer.slice(splitIdx + 2);
          let name = "message";
          let idVal: number | null = null;
          let rawData = "";
          for (const line of chunk.split("\n")) {
            if (line.startsWith("event:")) {
              name = line.slice(6).trim();
            } else if (line.startsWith("id:")) {
              const parsed = Number(line.slice(3).trim());
              if (Number.isFinite(parsed)) idVal = parsed;
            } else if (line.startsWith("data:")) {
              rawData = line.slice(5).trim();
            }
          }
          if (!rawData && name === "message") continue;
          let parsed: Row = {};
          if (rawData) {
            try {
              parsed = JSON.parse(rawData) as Row;
            } catch {
              parsed = { raw: rawData };
            }
          }
          const seq =
            idVal ??
            (typeof parsed.seq === "number" ? Number(parsed.seq) : null);
          if (seq != null) lastSeq = Math.max(lastSeq ?? 0, seq);
          if (name === "run.snapshot" && parsed.graph) {
            const snapSeq = Number(parsed.last_seq ?? lastSeq ?? 0);
            lastSeq = snapSeq;
            handlers.onSnapshot(parsed.graph as Row, snapSeq);
          } else {
            handlers.onEvent(name, parsed, seq);
          }
        }
      }
      scheduleReconnect();
    } catch (err) {
      if (err instanceof DOMException && err.name === "AbortError") return;
      handlers.onError(err);
      scheduleReconnect();
    }
  }

  void connect();
  return () => {
    controller.abort();
    if (retryTimer) clearTimeout(retryTimer);
  };
}
