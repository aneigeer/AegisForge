// @vitest-environment jsdom
/** MissionAuthModal 组件渲染测试（离线、jsdom）。 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";

import MissionAuthModal, {
  type MissionAuthModalProps,
} from "./MissionAuthModal";

afterEach(() => {
  cleanup();
});

function baseProps(
  overrides: Partial<MissionAuthModalProps> = {}
): MissionAuthModalProps {
  return {
    modalMode: "auth",
    onClose: vi.fn(),
    principal: null,
    username: "",
    setUsername: vi.fn(),
    password: "",
    setPassword: vi.fn(),
    tenantId: "",
    setTenantId: vi.fn(),
    otp: "",
    setOtp: vi.fn(),
    onLogin: vi.fn(),
    onLogout: vi.fn(),
    newName: "patrol",
    setNewName: vi.fn(),
    newDomains: "database,appsec",
    setNewDomains: vi.fn(),
    newAssets: "lab_mysql_01",
    setNewAssets: vi.fn(),
    onCreateMission: vi.fn(),
    missions: [],
    selectedMission: "",
    onSelectMission: vi.fn(),
    onMissionAction: vi.fn(),
    ...overrides,
  };
}

describe("MissionAuthModal", () => {
  it("auth 模式显示主体信息并响应 LOGIN / LOGOUT / CLOSE", () => {
    const props = baseProps({
      principal: {
        user_id: "alice",
        tenant_id: "t1",
        auth_method: "token",
      },
    });
    render(<MissionAuthModal {...props} />);

    expect(screen.getByText("COOKIE SESSION AUTHENTICATION")).toBeTruthy();
    expect(screen.getByText(/alice@t1 \(token\)/)).toBeTruthy();

    fireEvent.click(screen.getByText("COOKIE LOGIN"));
    expect(props.onLogin).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByText("LOGOUT"));
    expect(props.onLogout).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByText("CLOSE"));
    expect(props.onClose).toHaveBeenCalledTimes(1);
  });

  it("mission 模式渲染列表、选中项与操作按钮", () => {
    const props = baseProps({
      modalMode: "mission",
      missions: [
        { mission_id: "m1", name: "patrol", status: "ACTIVE" },
        { mission_id: "m2", name: "audit", status: "PAUSED" },
      ],
      selectedMission: "m1",
    });
    render(<MissionAuthModal {...props} />);

    expect(screen.getByText("MISSION CONTROL & LAUNCHER")).toBeTruthy();
    expect(screen.getByText("EXISTING MISSIONS (2)")).toBeTruthy();
    expect(screen.getByText("patrol")).toBeTruthy();
    expect(screen.getByText("audit")).toBeTruthy();

    fireEvent.click(screen.getByText("audit"));
    expect(props.onSelectMission).toHaveBeenCalledWith("m2");

    fireEvent.click(screen.getByText("CREATE & RUN"));
    expect(props.onCreateMission).toHaveBeenCalledWith(true);
    fireEvent.click(screen.getByText("CREATE ONLY"));
    expect(props.onCreateMission).toHaveBeenCalledWith(false);

    fireEvent.click(screen.getByText("RUN"));
    expect(props.onMissionAction).toHaveBeenCalledWith("run");
    fireEvent.click(screen.getByText("DELETE"));
    expect(props.onMissionAction).toHaveBeenCalledWith("delete");
  });

  it("未选中 Mission 时操作按钮禁用", () => {
    render(<MissionAuthModal {...baseProps({ modalMode: "mission" })} />);
    for (const label of ["RUN", "PAUSE", "RESUME", "DELETE"]) {
      const button = screen.getByText(label) as HTMLButtonElement;
      expect(button.disabled).toBe(true);
    }
  });
});
