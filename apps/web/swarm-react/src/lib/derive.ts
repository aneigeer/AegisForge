/**
 * App.tsx 的纯派生计算（无 React 依赖，可离线单测）。
 *
 * 拆分目的：把原 48KB 单组件中的纯函数与计数逻辑移出，降低 App.tsx 体积并便于回归。
 */
import type { Row } from "../api";

/** 审批披露三节的展示摘要（缺省/未提供均返回中文占位，不抛异常）。 */
export function disclosureSummary(detail: Row | null, section: string): string {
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

/** 事件流中的最大 seq（空列表返回 0）。 */
export function maxEventSeq(events: Row[]): number {
  if (!events.length) return 0;
  return Math.max(...events.map((event) => Number(event.seq ?? 0)));
}

/** 按 domain（缺省回退 role，再回退 control）统计任务数量，保持首次出现顺序。 */
export function countTasksByDomain(tasks: Row[]): [string, number][] {
  const counts = new Map<string, number>();
  for (const task of tasks) {
    const domain = String(task.domain || task.role || "control");
    counts.set(domain, (counts.get(domain) ?? 0) + 1);
  }
  return [...counts.entries()];
}

/** 流水线完成度（total / succeeded / 百分比，四舍五入）。 */
export function pipelineProgress(tasks: Row[]): {
  total: number;
  succeeded: number;
  pct: number;
} {
  const total = tasks.length;
  const succeeded = tasks.filter(
    (task) => String(task.status ?? "") === "SUCCEEDED"
  ).length;
  const pct = total ? Math.round((succeeded / total) * 100) : 0;
  return { total, succeeded, pct };
}

/** 待审批（PENDING）数量统计。 */
export function countPendingApprovals(approvals: Row[]): number {
  return approvals.filter((a) => String(a.status ?? "") === "PENDING").length;
}
