/** lib/derive.ts 纯函数单元测试（离线、无 DOM）。 */
import { describe, expect, it } from "vitest";

import {
  countPendingApprovals,
  countTasksByDomain,
  disclosureSummary,
  maxEventSeq,
  pipelineProgress,
} from "./derive";
import type { Row } from "../api";

describe("lib/derive.ts", () => {
  it("disclosureSummary renders each section and handles missing data safely", () => {
    expect(disclosureSummary(null, "操作")).toBe("未选择审批项");
    expect(disclosureSummary({}, "操作")).toBe("未提供");

    const detail: Row = {
      disclosure: {
        操作: { tool_name: "update_orders" },
        目标对象: { items: [{ table: "orders" }] },
        风险等级: { effective_risk: "R2" },
        补偿方案: { action: "restore", description: "回滚订单" },
        验证计划: { assertion_count: 2, min_assertions: 2 },
      },
    };
    expect(disclosureSummary(detail, "操作")).toBe("update_orders");
    expect(disclosureSummary(detail, "目标对象")).toBe('{"table":"orders"}');
    expect(disclosureSummary(detail, "风险等级")).toBe("R2");
    expect(disclosureSummary(detail, "补偿方案")).toBe("restore · 回滚订单");
    expect(disclosureSummary(detail, "验证计划")).toBe("assertions=2/2");

    const emptyTargets: Row = { disclosure: { 目标对象: { object_count: 3 } } };
    expect(disclosureSummary(emptyTargets, "目标对象")).toBe("3 targets");

    const notProvided: Row = { disclosure: { 操作: { provided: false, reason: "无权限" } } };
    expect(disclosureSummary(notProvided, "操作")).toBe("未提供（无权限）");
    expect(disclosureSummary({ disclosure: { 操作: { provided: false } } }, "操作")).toBe("未提供");

    // 缺 disclosure 包装时直接读取 detail 顶层字段
    expect(disclosureSummary({ 风险等级: { effective_risk: "R1" } }, "风险等级")).toBe("R1");

    // 未识别的 section 回退为 JSON
    expect(disclosureSummary({ disclosure: { extra: { a: 1 } } }, "extra")).toBe('{"a":1}');
    expect(disclosureSummary({ disclosure: { extra: "not-object" } }, "extra")).toBe("未提供");
  });

  it("maxEventSeq returns 0 for empty input and the maximum numeric seq otherwise", () => {
    expect(maxEventSeq([])).toBe(0);
    expect(maxEventSeq([{ seq: 2 }, { seq: 9 }, {}])).toBe(9);
    expect(maxEventSeq([{ seq: null }, { seq: "4" }])).toBe(4);
  });

  it("countTasksByDomain groups by domain, then role, then control", () => {
    const tasks: Row[] = [
      { domain: "database" },
      { domain: "database" },
      { role: "appsec" },
      { role: "k8s" },
      {},
      { domain: "" , role: "" },
    ];
    expect(countTasksByDomain(tasks)).toEqual([
      ["database", 2],
      ["appsec", 1],
      ["k8s", 1],
      ["control", 2],
    ]);
    expect(countTasksByDomain([])).toEqual([]);
  });

  it("pipelineProgress computes totals, succeeded count and rounded percentage", () => {
    expect(pipelineProgress([])).toEqual({ total: 0, succeeded: 0, pct: 0 });
    expect(
      pipelineProgress([
        { status: "SUCCEEDED" },
        { status: "SUCCEEDED" },
        { status: "RUNNING" },
      ])
    ).toEqual({ total: 3, succeeded: 2, pct: 67 });
    expect(pipelineProgress([{ status: "FAILED" }])).toEqual({
      total: 1,
      succeeded: 0,
      pct: 0,
    });
  });

  it("countPendingApprovals counts only PENDING rows", () => {
    expect(countPendingApprovals([])).toBe(0);
    expect(
      countPendingApprovals([
        { status: "PENDING" },
        { status: "APPROVED" },
        { status: "PENDING" },
        {},
      ])
    ).toBe(2);
  });
});
