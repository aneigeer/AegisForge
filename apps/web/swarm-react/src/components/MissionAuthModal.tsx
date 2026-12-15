/** Mission 控制 / Cookie 登录模态框（从 App.tsx 抽出）。 */
import type { Row } from "../api";

export type ModalMode = "mission" | "auth";

export interface MissionAuthModalProps {
  modalMode: ModalMode;
  onClose: () => void;
  principal: Row | null;
  username: string;
  setUsername: (value: string) => void;
  password: string;
  setPassword: (value: string) => void;
  tenantId: string;
  setTenantId: (value: string) => void;
  otp: string;
  setOtp: (value: string) => void;
  onLogin: () => void;
  onLogout: () => void;
  newName: string;
  setNewName: (value: string) => void;
  newDomains: string;
  setNewDomains: (value: string) => void;
  newAssets: string;
  setNewAssets: (value: string) => void;
  onCreateMission: (alsoRun: boolean) => void;
  missions: Row[];
  selectedMission: string;
  onSelectMission: (missionId: string) => void;
  onMissionAction: (kind: "run" | "pause" | "resume" | "delete") => void;
}

export default function MissionAuthModal(props: MissionAuthModalProps) {
  const {
    modalMode,
    onClose,
    principal,
    username,
    setUsername,
    password,
    setPassword,
    tenantId,
    setTenantId,
    otp,
    setOtp,
    onLogin,
    onLogout,
    newName,
    setNewName,
    newDomains,
    setNewDomains,
    newAssets,
    setNewAssets,
    onCreateMission,
    missions,
    selectedMission,
    onSelectMission,
    onMissionAction,
  } = props;

  return (
    <div className="modal-backdrop" onClick={() => onClose()}>
      <div className="modal-card" onClick={(e) => e.stopPropagation()}>
        <div className="panel-head">
          <div className="panel-title">
            <span className="badge-num">{modalMode === "auth" ? "AUTH" : "SWARM"}</span>
            <span>
              {modalMode === "auth"
                ? "COOKIE SESSION AUTHENTICATION"
                : "MISSION CONTROL & LAUNCHER"}
            </span>
          </div>
          <button type="button" onClick={() => onClose()}>
            CLOSE
          </button>
        </div>

        {modalMode === "auth" ? (
          <div className="modal-body">
            <p className="hint-line">
              当前主体：
              {principal
                ? `${String(principal.user_id ?? "-")}@${String(
                    principal.tenant_id ?? "-"
                  )} (${String(principal.auth_method ?? "-")})`
                : "未登录"}
            </p>
            <div className="form-grid">
              <input
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                placeholder="用户名"
                autoComplete="username"
              />
              <input
                type="password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder="密码"
                autoComplete="current-password"
              />
              <input
                value={tenantId}
                onChange={(e) => setTenantId(e.target.value)}
                placeholder="租户 ID（可选）"
              />
              <input
                value={otp}
                onChange={(e) => setOtp(e.target.value)}
                placeholder="OTP 动态码（可选）"
              />
            </div>
            <div className="modal-actions">
              <button
                type="button"
                className="btn-cta-sm"
                onClick={() => onLogin()}
              >
                COOKIE LOGIN
              </button>
              <button
                type="button"
                className="danger"
                onClick={() => onLogout()}
              >
                LOGOUT
              </button>
            </div>
          </div>
        ) : (
          <div className="modal-body">
            <div className="form-grid">
              <input
                value={newName}
                onChange={(e) => setNewName(e.target.value)}
                placeholder="Mission 名称"
              />
              <input
                value={newDomains}
                onChange={(e) => setNewDomains(e.target.value)}
                placeholder="域（逗号分隔，如 database,appsec）"
              />
              <input
                value={newAssets}
                onChange={(e) => setNewAssets(e.target.value)}
                placeholder="资产（如 lab_mysql_01）"
              />
            </div>
            <div className="modal-actions">
              <button
                type="button"
                className="btn-cta-sm"
                onClick={() => onCreateMission(true)}
              >
                CREATE &amp; RUN
              </button>
              <button type="button" onClick={() => onCreateMission(false)}>
                CREATE ONLY
              </button>
            </div>

            <div className="sub-list-title">EXISTING MISSIONS ({missions.length})</div>
            <ul className="modal-mission-list">
              {missions.map((m) => {
                const id = String(m.mission_id ?? "");
                return (
                  <li
                    key={id}
                    className={id === selectedMission ? "active" : ""}
                    onClick={() => onSelectMission(id)}
                  >
                    <span>{String(m.name ?? id)}</span>
                    <span>{String(m.status ?? "")}</span>
                  </li>
                );
              })}
            </ul>
            <div className="modal-actions">
              <button
                type="button"
                disabled={!selectedMission}
                onClick={() => onMissionAction("run")}
              >
                RUN
              </button>
              <button
                type="button"
                disabled={!selectedMission}
                onClick={() => onMissionAction("pause")}
              >
                PAUSE
              </button>
              <button
                type="button"
                disabled={!selectedMission}
                onClick={() => onMissionAction("resume")}
              >
                RESUME
              </button>
              <button
                type="button"
                className="danger"
                disabled={!selectedMission}
                onClick={() => onMissionAction("delete")}
              >
                DELETE
              </button>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
