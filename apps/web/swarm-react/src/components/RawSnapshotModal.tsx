/** 审批披露原始快照模态框（从 App.tsx 抽出）。 */
import type { Row } from "../api";

export interface RawSnapshotModalProps {
  rawModal: Row;
  onClose: () => void;
  onDecide: (approvalId: string, kind: "approve" | "reject") => void;
}

export default function RawSnapshotModal({
  rawModal,
  onClose,
  onDecide,
}: RawSnapshotModalProps) {
  return (
    <div className="modal-backdrop" onClick={() => onClose()}>
      <div className="modal-card wide" onClick={(e) => e.stopPropagation()}>
        <div className="panel-head">
          <div className="panel-title">
            <span className="badge-num">07</span>
            <span>SERVER DISCLOSURE SNAPSHOT · {String(rawModal.approval_id ?? "")}</span>
          </div>
          <button type="button" onClick={() => onClose()}>
            CLOSE
          </button>
        </div>
        <pre className="raw-json">
          {JSON.stringify(rawModal.disclosure ?? rawModal, null, 2)}
        </pre>
        <div className="modal-actions">
          <button
            type="button"
            className="btn-cta-sm"
            onClick={() => onDecide(String(rawModal.approval_id), "approve")}
          >
            APPROVE
          </button>
          <button
            type="button"
            className="danger"
            onClick={() => onDecide(String(rawModal.approval_id), "reject")}
          >
            REJECT
          </button>
        </div>
      </div>
    </div>
  );
}
