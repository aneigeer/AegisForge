"""V7-04 单测：真实隔离沙箱运行时 + WORM/OTLP/SIEM + KMS 信封轮换。

覆盖验收口径：
- 容器启动参数严格包含只读根文件系统、禁用特权、无外网、CPU/内存/PID 限制；
- TTL 到期强制回收；无守护进程时 sandbox_runtime_verified=NOT_VERIFIED；
- 影子库初始化只使用 schema-only DDL + 脱敏样本，生产真实行不进入影子环境；
- WORM 主链路装配（本地/S3）、OTLP Span JSON payload、SIEM SSRF/HMAC；
- 多版本 KMS 密钥无损轮换与 BYOK 仓库批量重加密。
"""

from __future__ import annotations

import hashlib
import hmac
import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from core.audit.events import AuditEventType, make_event
from core.audit.service import AuditService
from core.audit.worm import ArchiveDispatcher, build_archive_dispatcher
from core.config import Settings
from core.errors import SsrfBlockedError
from core.models.provider_registry import ModelProviderRepository
from core.plugins.sandbox_manager import SandboxManager
from core.plugins.sandbox_runtime import (
    RUNTIME_NOT_VERIFIED,
    RUNTIME_VERIFIED,
    DryRunFallbackRuntime,
    EphemeralContainerRuntime,
    KindVClusterDryRunRuntime,
    RuntimeResult,
    ShadowDbCloneRuntime,
)
from core.security.kms import (
    HttpVaultKmsProvider,
    KmsKeyVersionUnknown,
    LocalFernetKmsProvider,
    cipher_version,
    reencrypt_ciphertexts,
)
from core.telemetry.tracing import SiemWebhookSender, export_otlp


class _Completed:
    def __init__(self, returncode: int = 0, stdout: str = "cid-1", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


# --------------------------------------------------------------------------- #
# V7-04A：容器运行时安全参数与降级
# --------------------------------------------------------------------------- #


def test_ephemeral_container_uses_strict_security_flags_and_teardown() -> None:
    calls: list[list[str]] = []

    def runner(args, *, input_text=None, timeout_s=None):
        calls.append(list(args))
        return _Completed(stdout="container-abc")

    runtime = EphemeralContainerRuntime(cli="docker", runner=runner)
    lease = {"lease_id": "sbx-0001", "quota_cpu": 1.5, "quota_mem_mb": 1024, "ttl_sec": 60}
    result = runtime.provision(lease)

    assert result.verified is True
    assert result.sandbox_runtime_verified == RUNTIME_VERIFIED
    assert result.metadata["user"] == "65534:65534"
    args = calls[0]
    assert args[0] == "docker"
    assert args[1] == "run"
    for flag in (
        "--read-only",
        "--security-opt=no-new-privileges",
        "--cap-drop=ALL",
        "--network=none",
        "--user",
        "--cpus",
        "--memory",
        "--pids-limit",
    ):
        assert flag in args, flag
    assert "65534:65534" in args
    assert "1.5" in args
    assert "1024m" in args
    assert "sleep" in args and "60" in args

    runtime.teardown(lease, result)
    assert calls[-1][:3] == ["docker", "rm", "-f"]
    assert calls[-1][3] == "container-abc"


def test_ephemeral_container_without_cli_is_not_verified(monkeypatch) -> None:
    monkeypatch.setattr(
        "core.plugins.sandbox_runtime.detect_container_cli", lambda: None
    )
    runtime = EphemeralContainerRuntime(cli=None)
    result = runtime.provision({"lease_id": "sbx-0002", "ttl_sec": 30})
    assert result.verified is False
    assert result.sandbox_runtime_verified == RUNTIME_NOT_VERIFIED


def test_dry_run_fallback_never_claims_isolation() -> None:
    result = DryRunFallbackRuntime("no docker").provision({"lease_id": "x"})
    assert result.verified is False
    assert result.sandbox_runtime_verified == RUNTIME_NOT_VERIFIED
    assert "NOT_VERIFIED" in result.detail


def test_kind_vcluster_uses_server_side_dry_run() -> None:
    calls: list[list[str]] = []

    def runner(args, *, input_text=None, timeout_s=None):
        calls.append(list(args))
        assert input_text and "Namespace" in input_text
        return _Completed(stdout="namespace/test created (server dry run)")

    runtime = KindVClusterDryRunRuntime(kubectl="kubectl", runner=runner)
    result = runtime.provision(
        {
            "lease_id": "sbx-k8s",
            "payload": {"manifest": "apiVersion: v1\nkind: Namespace\nmetadata:\n  name: test\n"},
        }
    )
    assert result.verified is True
    assert "--dry-run=server" in calls[0]
    assert "-f" in calls[0]


class _FakeContainerRuntime:
    runtime_name = "fake_container"

    def __init__(self) -> None:
        self.last_lease: dict | None = None
        self.teardown_called = False

    def provision(self, lease):
        self.last_lease = dict(lease)
        return RuntimeResult(
            runtime_name=self.runtime_name,
            verified=True,
            detail="fake container started",
            sandbox_runtime_verified=RUNTIME_VERIFIED,
            container_id="cid-shadow",
        )

    def teardown(self, lease, result=None) -> None:
        self.teardown_called = True


def test_shadow_db_clone_never_includes_raw_rows() -> None:
    raw_rows = [{"email": "real@example.com", "phone": "13812345678"}]

    def masker(rows):
        return [{"email": "***", "phone": "***"} for _row in rows]

    inner = _FakeContainerRuntime()
    runtime = ShadowDbCloneRuntime(
        schema_provider=lambda asset_id: "CREATE TABLE customers (id INT, email VARCHAR(255));",
        sample_provider=lambda asset_id: list(raw_rows),
        masker=masker,
        container_runtime=inner,
    )
    spec = runtime.prepare_clone("db-1")
    assert spec.contains_raw_rows is False
    assert "INSERT" not in spec.schema_ddl
    assert spec.masked_rows == ({"email": "***", "phone": "***"},)

    result = runtime.provision({"lease_id": "sbx-shadow", "asset_id": "db-1"})
    assert result.verified is True
    assert inner.last_lease is not None
    payload = inner.last_lease["payload"]
    assert payload["shadow_clone"] is True
    assert "real@example.com" not in json.dumps(payload, ensure_ascii=False)
    assert payload["masked_rows"][0]["email"] == "***"
    runtime.teardown({"lease_id": "sbx-shadow", "asset_id": "db-1"}, result)
    assert inner.teardown_called is True


class _FakeRuntime:
    runtime_name = "fake"

    def __init__(self) -> None:
        self.teardown_calls: list[str] = []

    def provision(self, lease):
        return RuntimeResult(
            runtime_name="fake",
            verified=True,
            detail="ok",
            sandbox_runtime_verified=RUNTIME_VERIFIED,
            container_id="cid-manager",
        )

    def teardown(self, lease, result=None) -> None:
        self.teardown_calls.append(lease["lease_id"])


def test_sandbox_manager_attaches_runtime_and_reaps() -> None:
    clock = [0.0]
    runtime = _FakeRuntime()
    manager = SandboxManager(max_concurrent=1, clock=lambda: clock[0], runtime=runtime)
    lease = manager.acquire(domain="database", asset_id="db-1", engine="mysql")
    assert lease["sandbox_runtime_verified"] == RUNTIME_VERIFIED
    assert lease["runtime"]["container_id"] == "cid-manager"

    clock[0] = lease["ttl_sec"] + 1
    reclaimed = manager.reap()
    assert reclaimed[0]["lease_id"] == lease["lease_id"]
    assert runtime.teardown_calls == [lease["lease_id"]]


def test_sandbox_manager_without_runtime_marks_not_verified() -> None:
    lease = SandboxManager(clock=lambda: 0.0).acquire(domain="database", asset_id="db-x")
    assert lease["sandbox_runtime_verified"] == RUNTIME_NOT_VERIFIED


# --------------------------------------------------------------------------- #
# V7-04B：WORM / OTLP / SIEM
# --------------------------------------------------------------------------- #


class _RecordingSink:
    def __init__(self) -> None:
        self.batches: list[list[dict]] = []

    def append(self, records):
        self.batches.append([dict(record) for record in records])
        return f"ref-{len(self.batches)}"

    def verify(self, ref) -> bool:
        return True


class _FailingSink:
    def append(self, records):
        raise RuntimeError("sink down")

    def verify(self, ref) -> bool:
        return False


def test_archive_dispatcher_batches_and_flushes() -> None:
    sink = _RecordingSink()
    dispatcher = ArchiveDispatcher(sink, batch_size=2, flush_interval_s=0)
    dispatcher.submit({"event_id": "e1"})
    assert sink.batches == []
    dispatcher.submit({"event_id": "e2"})
    assert len(sink.batches) == 1
    assert [item["event_id"] for item in sink.batches[0]] == ["e1", "e2"]

    dispatcher.submit({"event_id": "e3"})
    dispatcher.flush()
    assert [item["event_id"] for item in sink.batches[1]] == ["e3"]
    assert dispatcher.status()["pending"] == 0


def test_archive_dispatcher_failure_does_not_raise() -> None:
    dispatcher = ArchiveDispatcher(_FailingSink(), batch_size=1, flush_interval_s=0)
    dispatcher.submit({"event_id": "e1"})
    status = dispatcher.status()
    assert status["failed_flushes"] == 1
    assert "RuntimeError" in str(status["last_error"])
    assert status["pending"] == 1


def test_build_archive_dispatcher_local_appends_file(tmp_path) -> None:
    settings = SimpleNamespace(
        worm_backend="local",
        worm_local_path=str(tmp_path / "audit-archive.jsonl"),
        worm_batch_size=2,
        worm_flush_interval_s=0,
    )
    dispatcher = build_archive_dispatcher(settings)
    dispatcher.submit({"event_id": "e1"})
    dispatcher.submit({"event_id": "e2"})
    dispatcher.flush()
    content = (tmp_path / "audit-archive.jsonl").read_text(encoding="utf-8")
    assert '"event_id": "e1"' in content or '"event_id":"e1"' in content


def _settings(**overrides):
    values = {
        "ro_dsn": "mysql://dg_ro:secret_ro@127.0.0.1:3306/dg_lab",
        "rw_dsn": "mysql://dg_rw:secret_rw@127.0.0.1:3306/dg_lab",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


def test_worm_s3_compliance_requires_730_days() -> None:
    with pytest.raises(ValidationError):
        _settings(
            worm_backend="s3_object_lock",
            worm_s3_endpoint="https://minio.example.com",
            worm_s3_bucket="audit",
            worm_s3_access_key="ak",
            worm_s3_secret_key="sk",
            worm_retention_mode="COMPLIANCE",
            worm_retention_days=30,
        )
    settings = _settings(
        worm_backend="s3_object_lock",
        worm_s3_endpoint="https://minio.example.com",
        worm_s3_bucket="audit",
        worm_s3_access_key="ak",
        worm_s3_secret_key="sk",
        worm_retention_mode="COMPLIANCE",
        worm_retention_days=730,
    )
    assert settings.worm_retention_days == 730


def test_export_otlp_payload_shape_and_transport() -> None:
    captured: dict = {}

    def transport(url, body, headers, timeout_s):
        captured["url"] = url
        captured["payload"] = json.loads(body.decode("utf-8"))
        return 200

    result = export_otlp(
        "https://otel.example.com",
        spans=[
            {
                "name": "tool.execute",
                "duration_ms": 12.5,
                "status": "OK",
                "attributes": {"tool": "get_query_stats", "rows": 3},
            }
        ],
        transport=transport,
        resolver=lambda host, port: ("203.0.113.10",),
    )
    assert result["exported"] is True
    assert result["span_count"] == 1
    assert captured["url"].endswith("/v1/traces")
    span = captured["payload"]["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
    assert span["name"] == "tool.execute"
    assert {item["key"] for item in span["attributes"]} == {"tool", "rows"}


def test_export_otlp_without_endpoint_keeps_env_otel_error() -> None:
    with pytest.raises(RuntimeError) as excinfo:
        export_otlp()
    assert "ENV-OTEL" in str(excinfo.value)


def test_siem_webhook_signature_and_delivery() -> None:
    captured: dict = {}

    def transport(url, body, headers, timeout_s):
        captured.update({"url": url, "body": body, "headers": dict(headers)})
        return 202

    sender = SiemWebhookSender(
        "https://siem.example.com/hook",
        "topsecret",
        transport=transport,
        resolver=lambda host, port: ("203.0.113.10",),
    )
    result = sender.send({"event": "TOOL_CALL_DENIED", "risk": "R2"})
    assert result.delivered is True
    timestamp = captured["headers"]["X-AegisForge-Timestamp"]
    expected = "sha256=" + hmac.new(
        b"topsecret", timestamp.encode("ascii") + b"." + captured["body"], hashlib.sha256
    ).hexdigest()
    assert captured["headers"]["X-AegisForge-Signature"] == expected


def test_siem_webhook_blocks_metadata_ssrf() -> None:
    with pytest.raises(SsrfBlockedError):
        SiemWebhookSender("https://169.254.169.254/latest/meta-data", "s")


def test_siem_failure_does_not_raise() -> None:
    def transport(url, body, headers, timeout_s):
        raise OSError("down")

    sender = SiemWebhookSender(
        "https://siem.example.com/hook",
        "s",
        transport=transport,
        resolver=lambda host, port: ("203.0.113.10",),
    )
    result = sender.send({"event": "x"})
    assert result.delivered is False
    assert result.status_code is None


class _FakeArchive:
    def __init__(self, fail: bool = False) -> None:
        self.records: list[dict] = []
        self.fail = fail

    def submit(self, record) -> None:
        if self.fail:
            raise RuntimeError("archive down")
        self.records.append(dict(record))


class _FakeTaskRepository:
    def __init__(self) -> None:
        self.events = []

    def insert_event(self, event, **kwargs):
        self.events.append(event)
        return event


def test_audit_service_submits_archive_without_blocking() -> None:
    archive = _FakeArchive()
    service = AuditService(_FakeTaskRepository(), archive=archive)  # type: ignore[arg-type]
    event = make_event(
        AuditEventType.TOOL_CALL_STARTED,
        task_id="task-1",
        run_id="run-1",
        payload={"tool": "get_query_stats"},
    )
    returned = service.emit_required(event, tenant_id="tenant-1")
    assert returned is event
    assert archive.records[0]["event_type"] == "TOOL_CALL_STARTED"


def test_audit_service_archive_failure_is_best_effort() -> None:
    service = AuditService(
        _FakeTaskRepository(),  # type: ignore[arg-type]
        archive=_FakeArchive(fail=True),
    )
    event = make_event(
        AuditEventType.TOOL_CALL_STARTED, task_id="task-2", run_id="run-2", payload={}
    )
    assert service.emit_required(event, tenant_id="tenant-1") is event


# --------------------------------------------------------------------------- #
# V7-04C：KMS 多版本无损轮换
# --------------------------------------------------------------------------- #


def test_local_kms_multi_version_rotation_is_lossless() -> None:
    provider = LocalFernetKmsProvider(
        {"v1": "a" * 32, "v2": "b" * 32}, current_version="v2"
    )
    new_cipher = provider.encrypt("new-secret")
    assert cipher_version(new_cipher) == "v2"
    assert provider.decrypt(new_cipher) == "new-secret"

    old_provider = LocalFernetKmsProvider({"v1": "a" * 32}, current_version="v1")
    old_cipher = old_provider.encrypt("old-secret")
    assert provider.decrypt(old_cipher) == "old-secret"
    rotated = provider.reencrypt(old_cipher)
    assert cipher_version(rotated) == "v2"
    assert provider.decrypt(rotated) == "old-secret"


def test_kms_unknown_version_fails_closed() -> None:
    provider = LocalFernetKmsProvider({"v1": "a" * 32}, current_version="v1")
    with pytest.raises(KmsKeyVersionUnknown):
        provider.decrypt("v9:not-a-token")


def test_reencrypt_ciphertexts_reports_partial_failure() -> None:
    provider = LocalFernetKmsProvider(
        {"v1": "a" * 32, "v2": "b" * 32}, current_version="v2"
    )
    old = LocalFernetKmsProvider({"v1": "a" * 32}, current_version="v1").encrypt("x")
    results, summary = reencrypt_ciphertexts(provider, [old, "v9:bad"])
    assert cipher_version(results[0]) == "v2"
    assert results[1] == "v9:bad"
    assert summary.rotated == 1
    assert summary.failed == 1


class _FakeControlClient:
    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows
        self.executed: list[tuple[str, tuple]] = []

    def fetch_all(self, sql, params=None):
        return [dict(row) for row in self._rows]

    def execute(self, sql, params=None):
        self.executed.append((str(sql), tuple(params or ())))
        return 1


def test_provider_repository_rotates_old_cipher_to_current_version() -> None:
    old_provider = LocalFernetKmsProvider({"v1": "a" * 32}, current_version="v1")
    client = _FakeControlClient(
        [
            {
                "provider_id": "p1",
                "root_id": "p1",
                "revision": 1,
                "tenant_id": "tenant-1",
                "name": "prov",
                "provider_type": "openai_compat",
                "base_url": "https://api.example.com",
                "api_key_cipher": old_provider.encrypt("sk-secret"),
                "api_key_preview": "sk-***cret",
                "role_models_json": "{}",
                "timeout_s": 60,
                "stream": 0,
                "active": 1,
                "status": "ACTIVE",
                "ssrf_checked_version": "ssrf-v1",
                "created_at": "2026-01-01 00:00:00",
                "updated_at": "2026-01-01 00:00:00",
            }
        ]
    )
    repo = ModelProviderRepository(
        client,
        kms=LocalFernetKmsProvider(
            {"v1": "a" * 32, "v2": "b" * 32}, current_version="v2"
        ),
    )
    summary = repo.rotate_tenant_ciphers("tenant-1", apply=True)
    assert summary["rotated"] == 1
    assert client.executed
    new_cipher = client.executed[0][1][7]
    assert str(new_cipher).startswith("v2:")


def test_http_vault_kms_provider_roundtrip() -> None:
    import base64

    calls: list[tuple[str, dict]] = []

    def transport(url, body, headers, timeout_s):
        payload = json.loads(body.decode("utf-8"))
        calls.append((url, payload))
        if "/encrypt/" in url:
            return 200, json.dumps({"data": {"ciphertext": "vault:v1:abc"}}).encode()
        return 200, json.dumps(
            {"data": {"plaintext": base64.b64encode(b"hello").decode("ascii")}}
        ).encode()

    provider = HttpVaultKmsProvider(
        "https://vault.example.com",
        "token",
        transport=transport,
        resolver=lambda host, port: ("203.0.113.10",),
    )
    cipher = provider.encrypt("hello")
    assert cipher == "vault:v1:abc"
    assert provider.decrypt(cipher) == "hello"
    assert len(calls) == 2


def test_settings_rejects_metadata_siem_webhook() -> None:
    with pytest.raises(ValidationError):
        _settings(siem_webhook_url="https://169.254.169.254/latest/meta-data")