"""审计归档端口与本地追加式实现（ADR-0006 §5）。

**口径（对外表述必须照抄）**：本模块只是"本地追加式 + 每批哈希链"，**不是 WORM**，
不具备任何对象锁、保留期强制或第三方合规认证。`ObjectStorageArchiveSink` 仅为
预留占位（未实测），默认不装配，避免"看起来支持对象存储"的假象。

接口预留的目的：W07 之后接入 S3/MinIO Object Lock 时**不需要改审计业务代码**。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Mapping, Protocol, Sequence, runtime_checkable
from urllib.parse import quote, urlsplit

import httpx

if TYPE_CHECKING:
    from core.audit.spool import BoundedDiskSpool

from core.errors import RequestInvalidError
from core.logging import get_logger
from core.security.canonical import CanonicalizationError, canonical_json, canonical_digest, sha256_hex

logger = get_logger(__name__)

ARCHIVE_RECORD_VERSION = "w06-v1"


@dataclass(frozen=True)
class ArchiveRef:
    """一次追加产生的引用；`root` 是该批次累计链根，可用于外部锚定。"""

    location: str
    sequence: int
    count: int
    root: str
    previous_root: str | None


@runtime_checkable
class AuditArchivePort(Protocol):
    """归档端口：只追加，不可改写；`verify` 用于事后核对。"""

    def append(self, records: Sequence[Mapping[str, Any]]) -> ArchiveRef:
        """追加一批审计记录并返回链根引用。"""
        ...

    def verify(self, ref: ArchiveRef) -> bool:
        """核对归档内容是否仍与 `ref` 记录的链根一致。"""
        ...


def _reject_datetime(value: Any) -> Any:
    """把 datetime 归一化为 ISO-8601 字符串：规范化的输入纪律要求先转字符串。"""
    if isinstance(value, datetime):
        from core.security.canonical import normalize_timestamp

        return normalize_timestamp(value)
    return value


class LocalArchiveSink:
    """本地追加式文件归档：每批一行 JSON，行内保存链根，可离线校验。

    - 只以 `a` 模式追加，不提供任何改写/删除方法；
    - 每批 `root = sha256(canonical_json({version, sequence, previous_root, records}))`；
    - 该实现**不阻止**有文件系统权限的人改写文件——它只保证"篡改可发现"，
      因此不得表述为 WORM（ADR-0006 已知限制 1/6）。
    """

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)

    @property
    def path(self) -> Path:
        return self._path

    # ---- 端口实现 ------------------------------------------------------
    def append(self, records: Sequence[Mapping[str, Any]]) -> ArchiveRef:
        if not records:
            raise RequestInvalidError("归档批次不能为空")
        batch = [self._normalize(record) for record in records]
        sequence, previous_root = self._head()
        root = self._root(sequence=sequence, previous_root=previous_root, records=batch)
        node = {
            "archive_version": ARCHIVE_RECORD_VERSION,
            "sequence": sequence,
            "previous_root": previous_root,
            "root": root,
            "count": len(batch),
            "records": batch,
        }
        line = canonical_json(node)
        with self._path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(line + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        return ArchiveRef(
            location=str(self._path),
            sequence=sequence,
            count=len(batch),
            root=root,
            previous_root=previous_root,
        )

    def verify(self, ref: ArchiveRef) -> bool:
        """重算链根并与 `ref` 比对；任何结构损坏都返回 False（fail closed）。"""
        nodes = self._read_nodes()
        if ref.sequence < 0 or ref.sequence >= len(nodes):
            return False
        previous_root: str | None = None
        for index, node in enumerate(nodes):
            records = node.get("records")
            if not isinstance(records, list):
                return False
            expected = self._root(
                sequence=index, previous_root=previous_root, records=records
            )
            if node.get("root") != expected or node.get("previous_root") != previous_root:
                return False
            if index == ref.sequence:
                return node.get("root") == ref.root and node.get("count") == ref.count
            previous_root = expected
        return False

    # ---- 内部 ----------------------------------------------------------
    @staticmethod
    def _normalize(record: Mapping[str, Any]) -> dict[str, Any]:
        """落盘前把 datetime 转字符串；其余非法类型由规范化器直接拒绝。"""
        normalized: dict[str, Any] = {}
        for key, value in record.items():
            if not isinstance(key, str):
                raise RequestInvalidError("归档记录键必须是字符串")
            normalized[key] = _reject_datetime(value)
        return normalized

    @staticmethod
    def _root(
        *, sequence: int, previous_root: str | None, records: Sequence[Mapping[str, Any]]
    ) -> str:
        try:
            return canonical_digest(
                {
                    "archive_version": ARCHIVE_RECORD_VERSION,
                    "sequence": sequence,
                    "previous_root": previous_root,
                    "records": list(records),
                }
            )
        except CanonicalizationError as exc:
            raise RequestInvalidError(
                "归档记录无法规范化，拒绝写入", details={"reason": exc.message}
            ) from None

    def _read_nodes(self) -> list[dict[str, Any]]:
        if not self._path.exists():
            return []
        nodes: list[dict[str, Any]] = []
        for line in self._path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                parsed = json.loads(line)
            except ValueError:
                return nodes + [{"records": None}]
            if not isinstance(parsed, dict):
                return nodes + [{"records": None}]
            nodes.append(parsed)
        return nodes

    def _head(self) -> tuple[int, str | None]:
        nodes = self._read_nodes()
        if not nodes:
            return 0, None
        last = nodes[-1]
        root = last.get("root")
        return len(nodes), str(root) if root else None


class ObjectStorageArchiveSink:
    """对象存储（S3 Object Lock / MinIO）归档**占位实现**。

    默认构造不装配，直接抛 `NotImplementedError` 保持 ADR-0006 §5 既有边界。
    已配置 S3/MinIO Object Lock 时请显式使用 :class:`S3ObjectLockArchiveSink`。
    """

    def __init__(self, *_: Any, **__: Any) -> None:
        raise NotImplementedError(
            "ObjectStorageArchiveSink 默认占位不装配；请使用显式配置的 S3ObjectLockArchiveSink"
        )


ObjectLockMode = Literal["GOVERNANCE", "COMPLIANCE"]


@dataclass(frozen=True)
class S3ObjectLockConfig:
    """S3/MinIO Object Lock 归档配置（P4-T2）。"""

    endpoint_url: str
    bucket: str
    access_key: str
    secret_key: str
    region: str = "us-east-1"
    prefix: str = "audit-worm"
    retention_mode: ObjectLockMode = "COMPLIANCE"
    retention_days: int = 30
    timeout_s: float = 10.0

    def __post_init__(self) -> None:
        if not self.endpoint_url.strip():
            raise RequestInvalidError("endpoint_url 不能为空")
        if not self.bucket.strip():
            raise RequestInvalidError("bucket 不能为空")
        if self.retention_mode not in ("GOVERNANCE", "COMPLIANCE"):
            raise RequestInvalidError(
                "retention_mode 仅支持 GOVERNANCE 或 COMPLIANCE",
                details={"retention_mode": self.retention_mode},
            )
        if self.retention_days < 1:
            raise RequestInvalidError("retention_days 必须 >= 1")


def _sign_sigv4(
    *,
    method: str,
    url: str,
    headers: Mapping[str, str],
    payload: bytes,
    access_key: str,
    secret_key: str,
    region: str,
    service: str = "s3",
    now: datetime | None = None,
) -> dict[str, str]:
    """AWS Signature Version 4（零第三方 SDK，纯标准库 hmac/hashlib）。"""
    moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    amz_date = moment.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = moment.strftime("%Y%m%d")

    parsed = urlsplit(url)
    canonical_uri = quote(parsed.path or "/", safe="/~")
    canonical_querystring = parsed.query
    payload_hash = hashlib.sha256(payload).hexdigest()

    merged: dict[str, str] = {k.lower(): str(v).strip() for k, v in headers.items()}
    merged["host"] = parsed.netloc
    merged["x-amz-date"] = amz_date
    merged["x-amz-content-sha256"] = payload_hash

    sorted_keys = sorted(merged)
    canonical_headers = "".join(f"{k}:{merged[k]}\n" for k in sorted_keys)
    signed_headers = ";".join(sorted_keys)
    canonical_request = "\n".join(
        [
            method.upper(),
            canonical_uri,
            canonical_querystring,
            canonical_headers,
            signed_headers,
            payload_hash,
        ]
    )

    credential_scope = f"{date_stamp}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            credential_scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )

    def _hmac(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()

    k_date = _hmac(f"AWS4{secret_key}".encode("utf-8"), date_stamp)
    k_region = _hmac(k_date, region)
    k_service = _hmac(k_region, service)
    k_signing = _hmac(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    out = dict(headers)
    out["Host"] = parsed.netloc
    out["x-amz-date"] = amz_date
    out["x-amz-content-sha256"] = payload_hash
    out["Authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    return out


class S3ObjectLockArchiveSink:
    """P4-T2：S3/MinIO Object Lock 合规 WORM 归档实现。

    每批写入带 `Content-MD5`、`x-amz-object-lock-mode` 与
    `x-amz-object-lock-retain-until-date`；`verify()` 同时校验远端对象
    哈希链根与 Object Lock 保留期响应头，任一缺失/篡改即返回 False。
    """

    def __init__(
        self,
        config: S3ObjectLockConfig,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._cfg = config
        self._endpoint = config.endpoint_url.rstrip("/")
        self._prefix = config.prefix.strip("/")
        self._client = httpx.Client(timeout=config.timeout_s, transport=transport)
        self._sequence = 0
        self._previous_root: str | None = None

    def close(self) -> None:
        self._client.close()

    def _object_key(self, sequence: int) -> str:
        name = f"batch-{sequence:08d}.json"
        return f"{self._prefix}/{name}" if self._prefix else name

    def _object_url(self, key: str) -> str:
        return f"{self._endpoint}/{self._cfg.bucket}/{key.lstrip('/')}"

    def _bucket_url(self) -> str:
        return f"{self._endpoint}/{self._cfg.bucket}"

    def _request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        content: bytes = b"",
    ) -> httpx.Response:
        signed = _sign_sigv4(
            method=method,
            url=url,
            headers=headers or {},
            payload=content,
            access_key=self._cfg.access_key,
            secret_key=self._cfg.secret_key,
            region=self._cfg.region,
        )
        return self._client.request(method, url, headers=signed, content=content)

    def ensure_bucket_with_object_lock(self) -> int:
        """创建启用 Object Lock 的桶（幂等：200/409 均视为可用）。"""
        resp = self._request(
            "PUT",
            self._bucket_url(),
            headers={"x-amz-bucket-object-lock-enabled": "true"},
        )
        if resp.status_code not in (200, 204, 409):
            raise RequestInvalidError(
                f"创建 Object Lock 桶失败：HTTP {resp.status_code}",
                details={"status_code": resp.status_code, "bucket": self._cfg.bucket},
            )
        return resp.status_code

    def append(self, records: Sequence[Mapping[str, Any]]) -> ArchiveRef:
        if not records:
            raise RequestInvalidError("归档批次不能为空")
        batch = [LocalArchiveSink._normalize(record) for record in records]
        sequence = self._sequence
        previous_root = self._previous_root
        root = LocalArchiveSink._root(
            sequence=sequence, previous_root=previous_root, records=batch
        )
        node = {
            "archive_version": ARCHIVE_RECORD_VERSION,
            "sequence": sequence,
            "previous_root": previous_root,
            "root": root,
            "count": len(batch),
            "records": batch,
        }
        body = (canonical_json(node) + "\n").encode("utf-8")
        content_md5 = base64.b64encode(hashlib.md5(body).digest()).decode("ascii")
        retain_until = (
            datetime.now(timezone.utc) + timedelta(days=self._cfg.retention_days)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")

        key = self._object_key(sequence)
        url = self._object_url(key)
        resp = self._request(
            "PUT",
            url,
            headers={
                "Content-Type": "application/json",
                "Content-MD5": content_md5,
                "x-amz-object-lock-mode": self._cfg.retention_mode,
                "x-amz-object-lock-retain-until-date": retain_until,
            },
            content=body,
        )
        if resp.status_code not in (200, 201):
            raise RequestInvalidError(
                f"WORM 归档写入失败：HTTP {resp.status_code}",
                details={"status_code": resp.status_code, "key": key},
            )

        self._sequence = sequence + 1
        self._previous_root = root
        return ArchiveRef(
            location=f"s3://{self._cfg.bucket}/{key}",
            sequence=sequence,
            count=len(batch),
            root=root,
            previous_root=previous_root,
        )

    def _url_from_ref(self, ref: ArchiveRef) -> str:
        prefix = f"s3://{self._cfg.bucket}/"
        if ref.location.startswith(prefix):
            return self._object_url(ref.location[len(prefix):])
        return self._object_url(self._object_key(ref.sequence))

    def verify(self, ref: ArchiveRef) -> bool:
        """核对远端对象内容链根与 Object Lock 保留期头均有效。"""
        url = self._url_from_ref(ref)
        head = self._request("HEAD", url)
        if head.status_code != 200:
            return False
        mode = head.headers.get("x-amz-object-lock-mode", "").upper()
        retain = head.headers.get("x-amz-object-lock-retain-until-date", "")
        if mode != self._cfg.retention_mode or not retain:
            return False

        get_resp = self._request("GET", url)
        if get_resp.status_code != 200:
            return False
        try:
            node = json.loads(get_resp.text)
        except ValueError:
            return False
        if not isinstance(node, dict) or not isinstance(node.get("records"), list):
            return False
        recomputed = LocalArchiveSink._root(
            sequence=int(node.get("sequence", -1)),
            previous_root=node.get("previous_root"),
            records=node["records"],
        )
        return (
            recomputed == ref.root
            and node.get("root") == ref.root
            and node.get("previous_root") == ref.previous_root
            and int(node.get("count", -1)) == ref.count
        )

    def attempt_delete(self, ref: ArchiveRef) -> int:
        """合规负测辅助：尝试删除保留期内对象（Object Lock 生效时应返回 403）。"""
        url = self._url_from_ref(ref)
        # 带 versionId（若远端开启版本化）才能触发真正的永久删除拦截；无版本则普通 DELETE。
        head = self._request("HEAD", url)
        version_id = head.headers.get("x-amz-version-id")
        target_url = f"{url}?versionId={quote(version_id, safe='')}" if version_id else url
        resp = self._request("DELETE", target_url)
        return resp.status_code


ALERT_ARCHIVE_WRITE_FAILED = "ARCHIVE_WRITE_FAILED"


class ArchiveDispatcher:
    """V7-04B：非阻塞、批次锚定的审计归档调度器。

    ``submit`` 只入内存缓冲（不阻塞请求/任务主链路），按批量或时间间隔触发
    ``sink.append``；归档失败**绝不抛出**，只记录结构化降级告警并保留待重试
    批次（上限 ``max_pending``，超限丢弃最旧记录并告警，避免无界内存）。
    """

    def __init__(
        self,
        sink: AuditArchivePort,
        *,
        batch_size: int = 20,
        flush_interval_s: float = 5.0,
        max_pending: int = 500,
        clock: Callable[[], float] | None = None,
        spool: "BoundedDiskSpool | None" = None,
    ) -> None:
        self._sink = sink
        self._spool = spool
        self._batch_size = max(1, int(batch_size))
        self._flush_interval_s = max(0.0, float(flush_interval_s))
        self._max_pending = max(self._batch_size, int(max_pending))
        self._clock = clock or time.monotonic
        self._pending: list[dict[str, Any]] = []
        self._last_flush_at = self._clock()
        self._flushed_batches = 0
        self._failed_flushes = 0
        self._last_error: str | None = None
        self._lock = threading.Lock()

    def submit(self, record: Mapping[str, Any]) -> None:
        with self._lock:
            self._pending.append(dict(record))
            if len(self._pending) > self._max_pending:
                overflow = len(self._pending) - self._max_pending
                dropped = self._pending[:overflow]
                del self._pending[:overflow]
                if not self._spill_batch_locked(dropped):
                    logger.error(
                        "审计归档缓冲超限且无法落盘，丢弃最旧记录",
                        extra={"alert": ALERT_ARCHIVE_WRITE_FAILED, "dropped": overflow},
                    )
            due_by_size = len(self._pending) >= self._batch_size
            due_by_time = (
                self._flush_interval_s > 0
                and (self._clock() - self._last_flush_at) >= self._flush_interval_s
            )
            if due_by_size or due_by_time:
                self._flush_locked()

    def flush(self) -> list[ArchiveRef]:
        """同步冲刷全部待归档批次；失败时返回已成功批次并保留待重试记录。"""

        with self._lock:
            return self._flush_locked()

    def _flush_locked(self) -> list[ArchiveRef]:
        refs: list[ArchiveRef] = []
        if self._spool is not None:
            drained, ok = self._drain_spool_locked()
            refs.extend(drained)
            if not ok:
                # Spool 回放失败（通常 sink 不可用）时不能把内存批次留在
                # 进程内，否则重启即丢；整批按 batch_size 切块落盘后再返回。
                self._spill_pending_locked()
                self._last_flush_at = self._clock()
                return refs
        while self._pending:
            batch = self._pending[: self._batch_size]
            try:
                ref = self._sink.append(batch)
            except Exception as exc:  # noqa: BLE001 - 归档失败不得阻断关键事务
                self._failed_flushes += 1
                self._last_error = f"{type(exc).__name__}: {exc}"
                logger.error(
                    "审计归档写入失败（保留待重试批次）",
                    extra={
                        "alert": ALERT_ARCHIVE_WRITE_FAILED,
                        "pending": len(self._pending),
                        "reason": self._last_error,
                    },
                )
                if self._spill_batch_locked(batch):
                    del self._pending[: len(batch)]
                break
            del self._pending[: len(batch)]
            self._flushed_batches += 1
            refs.append(ref)
        self._last_flush_at = self._clock()
        return refs

    def _spill_batch_locked(self, records: Sequence[Mapping[str, Any]]) -> bool:
        """把待重试批次写入有界磁盘 Spool；无 Spool 或落盘失败返回 False。"""
        if self._spool is None or not records:
            return False
        try:
            self._spool.append(
                {"kind": "worm_batch", "records": [dict(record) for record in records]}
            )
        except Exception as exc:  # noqa: BLE001 - 落盘失败必须告警而非抛出
            self._last_error = f"{type(exc).__name__}: {exc}"
            logger.error(
                "审计归档 Spool 落盘失败（fail-closed 告警）",
                extra={"alert": ALERT_ARCHIVE_WRITE_FAILED, "reason": self._last_error},
            )
            return False
        return True

    def _spill_pending_locked(self) -> None:
        """把全部内存 pending 按 ``batch_size`` 分块落盘后清空。

        块必须整体落盘成功才从内存删除，落盘失败立即停止以保留剩余记录。
        """
        while self._pending:
            batch = self._pending[: self._batch_size]
            if not self._spill_batch_locked(batch):
                return
            del self._pending[: len(batch)]

    def _drain_spool_locked(self) -> tuple[list[ArchiveRef], bool]:
        """按 FIFO 回放 Spool 中未确认批次；整批 sink.append 成功后才会 ack。"""
        refs: list[ArchiveRef] = []
        if self._spool is None:
            return refs, True
        handled: set[int] = set()
        while True:
            entries = [entry for entry in self._spool.peek(limit=100) if entry.seq not in handled]
            if not entries:
                return refs, True
            for entry in entries:
                handled.add(entry.seq)
                payload = entry.payload if isinstance(entry.payload, Mapping) else {}
                if str(payload.get("kind", "")) != "worm_batch":
                    self._spool.ack(entry.seq)
                    continue
                records = list(payload.get("records") or [])
                try:
                    ref = self._sink.append(records)
                except Exception as exc:  # noqa: BLE001 - 保留未确认条目待下次重试
                    self._failed_flushes += 1
                    self._last_error = f"{type(exc).__name__}: {exc}"
                    logger.error(
                        "审计归档 Spool 回放失败（保留未确认批次）",
                        extra={
                            "alert": ALERT_ARCHIVE_WRITE_FAILED,
                            "pending": self._spool.pending_count(),
                            "reason": self._last_error,
                        },
                    )
                    return refs, False
                self._spool.ack(entry.seq)
                self._flushed_batches += 1
                refs.append(ref)

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "pending": len(self._pending),
                "flushed_batches": self._flushed_batches,
                "failed_flushes": self._failed_flushes,
                "last_error": self._last_error,
                "batch_size": self._batch_size,
                "spool_pending": self._spool.pending_count() if self._spool is not None else 0,
            }

    def close(self) -> None:
        """停机清理：先冲刷缓冲，再关闭底层 sink 与 Spool（若支持）。"""

        self.flush()
        with self._lock:
            self._spill_pending_locked()
        close = getattr(self._sink, "close", None)
        if callable(close):
            close()
        if self._spool is not None:
            self._spool.close()


def _secret_value(value: Any) -> str:
    if value is None:
        return ""
    if hasattr(value, "get_secret_value"):
        return str(value.get_secret_value())
    return str(value)


def build_archive_dispatcher(settings: Any) -> ArchiveDispatcher:
    """按 Settings 装配 WORM 归档调度器（local / s3_object_lock）。"""

    backend = str(getattr(settings, "worm_backend", "local") or "local").lower()
    if backend == "local":
        sink: AuditArchivePort = LocalArchiveSink(
            str(getattr(settings, "worm_local_path", "runs/audit-archive.jsonl"))
        )
    elif backend == "s3_object_lock":
        endpoint = str(getattr(settings, "worm_s3_endpoint", "") or "").strip()
        bucket = str(getattr(settings, "worm_s3_bucket", "") or "").strip()
        access_key = _secret_value(getattr(settings, "worm_s3_access_key", None))
        secret_key = _secret_value(getattr(settings, "worm_s3_secret_key", None))
        if not endpoint or not bucket or not access_key or not secret_key:
            raise RequestInvalidError(
                "S3 Object Lock 归档配置不完整",
                details={"backend": backend},
            )
        sink = S3ObjectLockArchiveSink(
            S3ObjectLockConfig(
                endpoint_url=endpoint,
                bucket=bucket,
                access_key=access_key,
                secret_key=secret_key,
                region=str(getattr(settings, "worm_s3_region", "us-east-1") or "us-east-1"),
                prefix=str(getattr(settings, "worm_s3_prefix", "audit-worm") or "audit-worm"),
                retention_mode=str(
                    getattr(settings, "worm_retention_mode", "COMPLIANCE") or "COMPLIANCE"
                ),  # type: ignore[arg-type]
                retention_days=int(getattr(settings, "worm_retention_days", 730) or 730),
            )
        )
    else:
        raise RequestInvalidError(
            "不支持的 WORM 后端", details={"worm_backend": backend}
        )
    spool = None
    spool_dir = getattr(settings, "worm_spool_dir", None)
    if spool_dir:
        from core.audit.spool import BoundedDiskSpool

        spool = BoundedDiskSpool(
            str(spool_dir),
            max_bytes=int(getattr(settings, "worm_spool_max_bytes", 16_777_216) or 16_777_216),
        )
    return ArchiveDispatcher(
        sink,
        batch_size=int(getattr(settings, "worm_batch_size", 20) or 20),
        flush_interval_s=float(getattr(settings, "worm_flush_interval_s", 5.0) or 5.0),
        spool=spool,
    )


def root_digest_of(records: Sequence[Mapping[str, Any]]) -> str:
    """对一组记录取链根摘要（供外部锚定使用），统一走规范化入口。"""
    return sha256_hex(canonical_json([dict(record) for record in records]))


__all__ = [
    "ALERT_ARCHIVE_WRITE_FAILED",
    "ARCHIVE_RECORD_VERSION",
    "ArchiveDispatcher",
    "ArchiveRef",
    "AuditArchivePort",
    "LocalArchiveSink",
    "ObjectStorageArchiveSink",
    "S3ObjectLockArchiveSink",
    "S3ObjectLockConfig",
    "build_archive_dispatcher",
    "root_digest_of",
]
