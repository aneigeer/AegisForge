/**
 * api.ts 单元测试（离线，仅 mock 全局 fetch）。
 *
 * 覆盖四项契约：
 * 1. fetchJson 统一携带 httpOnly Cookie 凭据（credentials: "include"）；
 * 2. 非 2xx 抛含状态码的 Error，且响应体截断不超过 200 字符；
 * 3. fetchOptional 在成功/异常两条路径上的返回结构；
 * 4. getRuns 归一化三种载荷形状，getGraph 正确编码 runId 与可选 seq。
 *
 * 纪律：每个用例后统一 vi.unstubAllGlobals() + vi.restoreAllMocks()，
 * 防止全局 fetch mock 跨用例污染；不发起任何真实网络请求。
 */
import { afterEach, describe, expect, it, vi } from "vitest";

import { fetchJson, fetchOptional, getGraph, getRuns, type Row } from "./api";

interface FetchMock {
  mock: { calls: unknown[][] };
}

/** 构造最小可用的 Response 替身，仅实现 fetchJson 实际读取的字段。 */
function makeResponse(payload: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => payload,
    text: async () =>
      typeof payload === "string" ? payload : JSON.stringify(payload),
  } as unknown as Response;
}

/** 安装全局 fetch mock，返回可检查调用参数句柄。 */
function stubFetch(
  impl: (url: string, init?: RequestInit) => Promise<Response>
): FetchMock {
  const mock = vi.fn(impl);
  vi.stubGlobal("fetch", mock);
  return mock as unknown as FetchMock;
}

function firstCall(mock: FetchMock): [string, RequestInit | undefined] {
  return mock.mock.calls[0] as [string, RequestInit | undefined];
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("api.ts", () => {
  it("fetchJson and fetchOptional enforce cookie credentials and error handling", async () => {
    // 200 正常路径：必须带 credentials=include，且原样返回 JSON
    const okMock = stubFetch(async () => makeResponse({ tenant_id: "t_demo" }));
    const payload = await fetchJson<Row>("/v1/auth/me");
    expect(payload).toEqual({ tenant_id: "t_demo" });

    const [url, init] = firstCall(okMock);
    expect(url).toBe("/v1/auth/me");
    expect(init?.credentials).toBe("include");

    // 500 长响应体：抛错含状态码，响应体截断到 200 字符
    const longBody = "E".repeat(512);
    stubFetch(async () => makeResponse(longBody, 500));
    let failure = "";
    try {
      await fetchJson("/v1/swarm/boom");
    } catch (err) {
      failure = (err as Error).message;
    }
    expect(failure.startsWith("500 ")).toBe(true);
    const truncated = failure.slice("500 ".length);
    expect(truncated.length).toBeLessThanOrEqual(200);
    expect(truncated.length).toBe(200);
    expect(truncated).toBe("E".repeat(200));

    // fetchOptional 成功：error 必须为 null
    stubFetch(async () => makeResponse({ items: [] }));
    const optionalOk = await fetchOptional<Row>("/v1/swarm/quotas", {});
    expect(optionalOk).toEqual({ data: { items: [] }, error: null });

    // fetchOptional 网络异常：回落 fallback，并返回非空 error
    stubFetch(async () => {
      throw new Error("network down");
    });
    const optionalFail = await fetchOptional<Row[]>("/v1/swarm/resident", []);
    expect(optionalFail.data).toEqual([]);
    expect(typeof optionalFail.error).toBe("string");
    expect((optionalFail.error ?? "").length).toBeGreaterThan(0);
    expect(optionalFail.error).toContain("network down");
  });

  it("getRuns normalizes payload shapes and getGraph encodes runId and optional seq", async () => {
    // 裸数组
    stubFetch(async () => makeResponse([{ run_id: "r_bare" }]));
    expect(await getRuns()).toEqual([{ run_id: "r_bare" }]);

    // { items: [...] } 包装
    stubFetch(async () => makeResponse({ items: [{ run_id: "r_items" }] }));
    expect(await getRuns()).toEqual([{ run_id: "r_items" }]);

    // { runs: [...] } 包装
    stubFetch(async () => makeResponse({ runs: [{ run_id: "r_runs" }] }));
    expect(await getRuns()).toEqual([{ run_id: "r_runs" }]);

    // 未知包装：安全回落为空数组
    stubFetch(async () => makeResponse({ something: true }));
    expect(await getRuns()).toEqual([]);

    // getGraph 对特殊字符 runId 做 URL 编码，且 seq 为空时不附加查询参数
    const encodedMock = stubFetch(async () => makeResponse({ nodes: [] }));
    await getGraph("run/a b");
    const [encodedUrl] = firstCall(encodedMock);
    expect(encodedUrl).toBe("/v1/swarm/runs/run%2Fa%20b/graph");
    expect(encodedUrl).not.toContain("?seq=");

    // seq 非空时附加 ?seq=<n>
    const seqMock = stubFetch(async () => makeResponse({ nodes: [] }));
    await getGraph("run_1", 7);
    expect(firstCall(seqMock)[0]).toBe("/v1/swarm/runs/run_1/graph?seq=7");

    // seq 为 null 时不得出现 ?seq=
    const nullSeqMock = stubFetch(async () => makeResponse({ nodes: [] }));
    await getGraph("run_1", null);
    expect(firstCall(nullSeqMock)[0]).toBe("/v1/swarm/runs/run_1/graph");
  });
});
