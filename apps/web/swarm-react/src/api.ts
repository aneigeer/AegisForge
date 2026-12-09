const base = "/v1/swarm";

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

export async function getRuns(): Promise<Record<string, unknown>[]> {
  const data = await fetchJson<unknown>(`${base}/runs?limit=20`);
  if (Array.isArray(data)) return data as Record<string, unknown>[];
  const obj = data as Record<string, unknown>;
  return (obj.items ?? obj.runs ?? []) as Record<string, unknown>[];
}

export const getGraph = (runId: string, seq?: number | null) =>
  fetchJson<Record<string, unknown>>(
    `${base}/runs/${encodeURIComponent(runId)}/graph${
      seq == null ? "" : `?seq=${seq}`
    }`
  );

export const getEvents = (runId: string) =>
  fetchJson<Record<string, unknown>[]>(
    `${base}/runs/${encodeURIComponent(runId)}/events?limit=200`
  );

export const pauseRun = (runId: string) =>
  fetchJson(`${base}/runs/${encodeURIComponent(runId)}/pause`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: "{}",
  });

export const resumeRun = (runId: string) =>
  fetchJson(`${base}/runs/${encodeURIComponent(runId)}/resume`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: "{}",
  });

export const killRun = (runId: string) =>
  fetchJson(`${base}/runs/${encodeURIComponent(runId)}/kill`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ reason: "canvas" }),
  });

export async function getApprovals(): Promise<Record<string, unknown>[]> {
  const data = await fetchJson<Record<string, unknown>>(
    "/v1/approvals?status=PENDING&limit=20"
  );
  return (data.items ?? []) as Record<string, unknown>[];
}

export const getApproval = (approvalId: string) =>
  fetchJson<Record<string, unknown>>(
    `/v1/approvals/${encodeURIComponent(approvalId)}`
  );

export const approveApproval = (approvalId: string) =>
  fetchJson(`/v1/approvals/${encodeURIComponent(approvalId)}/approve`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ reason: "canvas-approve" }),
  });

export const rejectApproval = (approvalId: string, reason: string) =>
  fetchJson(`/v1/approvals/${encodeURIComponent(approvalId)}/reject`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ reason }),
  });

export async function getMissions(): Promise<Record<string, unknown>[]> {
  const data = await fetchJson<unknown>(`${base}/missions`);
  if (Array.isArray(data)) return data as Record<string, unknown>[];
  const obj = data as Record<string, unknown>;
  return (obj.items ?? []) as Record<string, unknown>[];
}

export const createMission = (
  name: string,
  domains: string[],
  assets: string[],
  autonomy: string
) =>
  fetchJson<Record<string, unknown>>(`${base}/missions`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      name,
      scope: { domains, assets },
      policy: { autonomy_level: autonomy, approval_roles: ["Approver"] },
    }),
  });

export const runMission = (missionId: string) =>
  fetchJson<Record<string, unknown>>(
    `${base}/missions/${encodeURIComponent(missionId)}/run`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}",
    }
  );

export const pauseMission = (missionId: string) =>
  fetchJson(`${base}/missions/${encodeURIComponent(missionId)}/pause`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: "{}",
  });

export const resumeMission = (missionId: string) =>
  fetchJson(`${base}/missions/${encodeURIComponent(missionId)}/resume`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: "{}",
  });

export const deleteMission = (missionId: string) =>
  fetchJson(`${base}/missions/${encodeURIComponent(missionId)}`, {
    method: "DELETE",
  });
