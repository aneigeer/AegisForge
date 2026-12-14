/**
 * graph.ts 纯函数单元测试（离线、无 DOM、无网络）。
 *
 * 覆盖三项契约：
 * 1. parseStringList 对数组 / JSON 串 / 非法输入的安全解析；
 * 2. buildAgentLookup 按 active_agent_id、current_task_id 与唯一 role 建立映射；
 * 3. buildFlowGraph 对空图、DAG 依赖、环路与重复边的容错与去重。
 *
 * 纪律：仅使用纯输入构造，不触碰真实后端、不改动 dist 产物。
 */
import { describe, expect, it } from "vitest";

import {
  buildAgentLookup,
  buildFlowGraph,
  parseStringList,
  type Row,
} from "./graph";

describe("graph.ts", () => {
  it("parseStringList handles arrays, JSON strings, and invalid inputs", () => {
    // 含空白项与空值的数组：trim 后过滤空串
    expect(parseStringList(["node_a", " node_b ", "", null])).toEqual([
      "node_a",
      "node_b",
    ]);

    // 合法 JSON 数组字符串：解析后同样 trim
    expect(parseStringList('["dep_1", " dep_2 "]')).toEqual(["dep_1", "dep_2"]);

    // 非法 JSON、非数组 JSON、null 与 number：一律安全回落为 []
    expect(parseStringList("{not-json")).toEqual([]);
    expect(parseStringList('"plain-string"')).toEqual([]);
    expect(parseStringList(null)).toEqual([]);
    expect(parseStringList(undefined)).toEqual([]);
    expect(parseStringList(42)).toEqual([]);
    expect(parseStringList("")).toEqual([]);
  });

  it("buildAgentLookup resolves active_agent_id, current_task_id, and unique role", () => {
    const tasks: Row[] = [
      {
        node_key: "t_plan",
        role: "ORCHESTRATOR",
        swarm_task_id: "st_1",
        active_agent_id: "agent_active",
      },
      { node_key: "t_exec", role: "EXECUTOR", swarm_task_id: "st_2" },
      { node_key: "t_dup_a", role: "REVIEWER" },
      { node_key: "t_dup_b", role: "REVIEWER" },
    ];
    const agents: Row[] = [
      // 已被 task.active_agent_id 抢先映射，即使 current_task_id 指向别处也不覆盖
      { agent_id: "agent_active", current_task_id: "st_2", role: "PLANNER" },
      // 仅能通过 current_task_id -> swarm_task_id 反查
      { agent_id: "agent_by_task", current_task_id: "st_2", role: "UNKNOWN_ROLE" },
      // 唯一 role 兜底映射
      { agent_id: "agent_orchestrator", role: "ORCHESTRATOR" },
      // 重复 role 不得被猜测映射
      { agent_id: "agent_reviewer", role: "REVIEWER" },
    ];

    const lookup = buildAgentLookup(tasks, agents);

    expect(lookup.get("agent_active")).toBe("t_plan");
    expect(lookup.get("agent_by_task")).toBe("t_exec");
    expect(lookup.get("agent_orchestrator")).toBe("t_plan");
    expect(lookup.has("agent_reviewer")).toBe(false);

    // 唯一 role 直接落位；ORCHESTRATOR 常量键必须指向首个编排节点
    expect(lookup.get("EXECUTOR")).toBe("t_exec");
    expect(lookup.get("ORCHESTRATOR")).toBe("t_plan");
    // 重复 role（REVIEWER）不得产生任何 role 级映射
    expect(lookup.has("REVIEWER")).toBe(false);
  });

  it("buildFlowGraph handles empty input, DAG dependencies, cycle safety, and edge dedup", () => {
    // 空输入：null 与空集合都必须返回空图，不得抛异常
    expect(buildFlowGraph(null, new Set<string>())).toEqual({
      nodes: [],
      edges: [],
    });
    expect(
      buildFlowGraph({ tasks: [], nodes: [], edges: [] }, new Set<string>())
    ).toEqual({ nodes: [], edges: [] });

    // 合法 DAG：RUNNING 节点入边 animated，READY 节点入边静态
    const dag = buildFlowGraph(
      {
        tasks: [
          { node_key: "a", role: "PLAN", status: "SUCCEEDED" },
          { node_key: "b", role: "EXEC", status: "RUNNING", depends_on_json: '["a"]' },
          { node_key: "c", role: "REVIEW", status: "READY", depends_on_json: ["b"] },
        ],
        nodes: [],
        edges: [],
      },
      new Set<string>()
    );

    expect(dag.nodes.map((node) => node.id)).toEqual(["a", "b", "c"]);
    // 分层布局：layer * 190 递增，单节点层垂直居中
    expect(dag.nodes.map((node) => node.position)).toEqual([
      { x: 0, y: 0 },
      { x: 190, y: 0 },
      { x: 380, y: 0 },
    ]);
    expect(dag.edges.map((edge) => edge.id)).toEqual(["dag:a->b", "dag:b->c"]);
    expect(dag.edges[0].animated).toBe(true);
    expect(dag.edges[1].animated).toBe(false);

    // 环路：互为依赖不得死循环，且仍返回完整节点集合
    const cyclic = buildFlowGraph(
      {
        tasks: [
          { node_key: "x", role: "X", depends_on_json: '["y"]' },
          { node_key: "y", role: "Y", depends_on_json: '["x"]' },
        ],
        nodes: [],
        edges: [],
      },
      new Set<string>()
    );
    expect(cyclic.nodes).toHaveLength(2);
    expect(cyclic.edges).toHaveLength(2);
    for (const node of cyclic.nodes) {
      expect(Number.isFinite(node.position.x)).toBe(true);
      expect(Number.isFinite(node.position.y)).toBe(true);
    }

    // 重复消息边：同 source/target/type 只保留首条
    const deduped = buildFlowGraph(
      {
        tasks: [{ node_key: "a", role: "A" }, { node_key: "b", role: "B" }],
        nodes: [],
        edges: [
          { from_agent_id: "a", to_agent_id: "b", type: "link", edge_id: "e_1" },
          { from_agent_id: "a", to_agent_id: "b", type: "link", edge_id: "e_2" },
        ],
      },
      new Set<string>()
    );
    const messageEdges = deduped.edges.filter((edge) => edge.id !== undefined);
    expect(deduped.edges).toHaveLength(1);
    expect(messageEdges[0].source).toBe("a");
    expect(messageEdges[0].target).toBe("b");
    expect(messageEdges[0].animated).toBe(true);
  });
});
