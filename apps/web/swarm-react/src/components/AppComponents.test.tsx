// @vitest-environment jsdom
/**
 * 组件级渲染测试：Topbar 与 RawSnapshotModal（离线、jsdom）。
 *
 * 用 React Testing Library 验证关键文本、回调与按钮语义，补足纯函数之外的 UI 覆盖。
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";

import RawSnapshotModal from "./RawSnapshotModal";
import Topbar from "./Topbar";
import BillingPanel from "./BillingPanel";
import type { Row } from "../api";

afterEach(() => {
  cleanup();
});

describe("Topbar", () => {
  const missions: Row[] = [
    { mission_id: "m1", status: "ACTIVE" },
    { mission_id: "m2", status: "PAUSED" },
  ];
  const approvals: Row[] = [{ status: "PENDING" }, { status: "APPROVED" }];

  function renderTopbar(overrides: Partial<Parameters<typeof Topbar>[0]> = {}) {
    const onSync = vi.fn();
    const onOpenModal = vi.fn();
    render(
      <Topbar
        missions={missions}
        runs={[{ run_id: "r1" }, { run_id: "r2" }]}
        billingTotals={{ runs: 7, tokens_used: 1200, tool_calls_used: 42 }}
        approvals={approvals}
        pendingCount={1}
        principal={{ user_id: "alice", tenant_id: "t1" }}
        onSync={onSync}
        onOpenModal={onOpenModal}
        {...overrides}
      />
    );
    return { onSync, onOpenModal };
  }

  it("渲染品牌、KPI 与主体信息，并触发 SYNC / 登录 / 控制台回调", () => {
    const { onSync, onOpenModal } = renderTopbar();

    expect(screen.getByText(/AEGISFORGE · DBGUARDIAN SWARM · LIVE TELEMETRY/)).toBeTruthy();
    expect(screen.getByText("1 active")).toBeTruthy();
    expect(screen.getByText("2 recent")).toBeTruthy();
    expect(screen.getByText("alice@t1")).toBeTruthy();
    expect(screen.getByText("2 MISSIONS · + LAUNCH")).toBeTruthy();

    fireEvent.click(screen.getByText("SYNC"));
    expect(onSync).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByText("alice@t1"));
    expect(onOpenModal).toHaveBeenCalledWith("auth");

    fireEvent.click(screen.getByText("SWARM CONSOLE"));
    expect(onOpenModal).toHaveBeenCalledWith("mission");
  });

  it("未登录时显示 LOGIN，且 KPI 计数渲染正确", () => {
    renderTopbar({ principal: null, missions: [], approvals: [], pendingCount: 0 });

    expect(screen.getByText("LOGIN")).toBeTruthy();
    expect(screen.getAllByText("0 MISSIONS · + LAUNCH")).toHaveLength(1);
    expect(screen.getByText("0 active")).toBeTruthy();
  });
});

describe("BillingPanel", () => {
  it("空数据时展示占位文案并标记 UNPRICED", () => {
    render(<BillingPanel items={[]} totals={{}} />);
    expect(screen.getByText("BILLING & USAGE-30D")).toBeTruthy();
    expect(screen.getByText("近 30 天无 Run 记录")).toBeTruthy();
    expect(screen.getByText("UNPRICED")).toBeTruthy();
  });

  it("有数据时展示 KPI、PRICED 状态与导出链接", () => {
    render(
      <BillingPanel
        items={[{ day: "2026-12-14", runs: 3, tokens_used: 900 }]}
        totals={{ runs: 7, tokens_used: 1200, tool_calls_used: 42, cost_usd: 0.42, cost_known_runs: 2 }}
      />
    );
    expect(screen.getByText("PRICED")).toBeTruthy();
    expect(screen.getByText("7")).toBeTruthy();
    expect(screen.getByText("$0.4200")).toBeTruthy();
    expect(screen.getByText("2 runs")).toBeTruthy();
    const link = screen.getByText("$ export swarm-daily.csv") as HTMLAnchorElement;
    expect(link.getAttribute("href")).toBe("/v1/swarm/reports/daily.csv");
    expect(link.getAttribute("download")).toBe("");
  });
});

describe("RawSnapshotModal", () => {
  const rawModal: Row = {
    approval_id: "apr_7",
    disclosure: { 操作: { tool_name: "update_orders" } },
  };

  it("渲染披露快照并响应 CLOSE / APPROVE / REJECT", () => {
    const onClose = vi.fn();
    const onDecide = vi.fn();
    render(
      <RawSnapshotModal rawModal={rawModal} onClose={onClose} onDecide={onDecide} />
    );

    expect(
      screen.getByText("SERVER DISCLOSURE SNAPSHOT · apr_7")
    ).toBeTruthy();
    expect(screen.getByText(/update_orders/)).toBeTruthy();

    fireEvent.click(screen.getByText("CLOSE"));
    expect(onClose).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByText("APPROVE"));
    expect(onDecide).toHaveBeenCalledWith("apr_7", "approve");

    fireEvent.click(screen.getByText("REJECT"));
    expect(onDecide).toHaveBeenCalledWith("apr_7", "reject");
  });

  it("缺少 disclosure 时回退展示 rawModal 本身", () => {
    render(
      <RawSnapshotModal
        rawModal={{ approval_id: "apr_8", plain: "fallback" }}
        onClose={vi.fn()}
        onDecide={vi.fn()}
      />
    );
    expect(screen.getByText(/fallback/)).toBeTruthy();
  });
});
