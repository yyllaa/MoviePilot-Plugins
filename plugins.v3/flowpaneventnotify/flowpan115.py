"""Small standard-library client for Flowpan's external 115 storage API."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Optional
from urllib.parse import quote


__version__ = "0.3.0"

DRIVER_AUTO = "auto"
DRIVER_OPEN = "open"
DRIVER_COOKIE = "cookie"
_VALID_DRIVERS = frozenset({DRIVER_AUTO, DRIVER_OPEN, DRIVER_COOKIE})
_DEFAULT_MAX_RESPONSE_BODY = 4 * 1024 * 1024
_UPLOAD_PATH_ACTIONS = {"upload/init", "upload/start", "upload/resume", "upload/complete", "upload/heartbeat"}
_FILE_WRITES = {"dir/ensure", "move", "copy", "paste", "rename", "delete", "star", "upload/file"}
_RECEIPT_ACTIONS = _FILE_WRITES | {
    "upload/init", "upload/complete", "organize/retry", "organize/delete",
    "organize/reorganize", "organize/delete_completed",
}
_RETRYABLE_ACTIONS = frozenset(
    {
        "dir/list",
        "dir/list-page",
        "search",
        "item",
        "usage",
        "download-url",
        "move/check-conflict",
        "upload/list-parts",
        "upload/part-url",
        "upload/part",
        "batch/status",
        "batch/result",
    }
)


@dataclass
class StorageResponse:
    driver: str
    result: Any
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RetryPolicy:
    """Transient retry policy for safe API actions."""

    max_attempts: int = 3
    initial_delay: float = 0.2
    max_delay: float = 2.0
    retryable: Optional[
        Callable[[str, int, int, Optional[BaseException]], bool]
    ] = None

    def should_retry(
        self,
        action: str,
        attempt: int,
        status_code: int,
        error: Optional[BaseException],
    ) -> bool:
        if attempt >= max(1, self.max_attempts):
            return False
        if self.retryable is not None:
            return self.retryable(action, attempt, status_code, error)
        if action not in _RETRYABLE_ACTIONS:
            return False
        if status_code in {408, 425, 429, 500, 502, 503, 504}:
            return True
        return isinstance(error, urllib.error.URLError)

    def delay(self, attempt: int, retry_after: str = "") -> float:
        parsed = _parse_retry_after(retry_after)
        if parsed > 0:
            return min(parsed, max(0.0, self.max_delay))
        delay = max(0.0, self.initial_delay)
        for _ in range(1, attempt):
            delay = min(max(0.0, self.max_delay), delay * 2)
        return min(delay, max(0.0, self.max_delay))


@dataclass
class UploadInitRequest:
    name: str
    size: int
    sha1: str
    target_cid: int
    preid: str = ""
    sign_key: str = ""
    sign_val: str = ""
    pickcode: str = ""

    def to_payload(self) -> dict[str, Any]:
        return _compact(asdict(self))


@dataclass
class UploadPart:
    part_number: int
    etag: str
    size: int = 0

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "UploadPart":
        return cls(
            part_number=int(value.get("part_number") or 0),
            etag=str(value.get("etag") or ""),
            size=int(value.get("size") or 0),
        )


@dataclass
class UploadSession:
    session_id: str = ""
    name: str = ""
    size: int = 0
    sha1: str = ""
    preid: str = ""
    target_cid: int = 0
    target: str = ""
    reused: bool = False
    requires_sign: bool = False
    status: int = 0
    code: int = 0
    sign_key: str = ""
    sign_check: str = ""
    range_start: int = 0
    range_end: int = 0
    file_id: int = 0
    pickcode: str = ""
    bucket: str = ""
    object: str = ""
    upload_url: str = ""
    callback: dict[str, str] = field(default_factory=dict)
    upload_id: str = ""
    part_size: int = 0
    uploaded: int = 0
    parts: list[UploadPart] = field(default_factory=list)
    response: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, value: Any) -> "UploadSession":
        if not isinstance(value, Mapping):
            raise Flowpan115Error("Flowpan upload result is not an object")
        parts = [
            UploadPart.from_mapping(part)
            for part in value.get("parts") or []
            if isinstance(part, Mapping)
        ]
        raw_callback = value.get("callback")
        callback = (
            {
                str(key): str(item)
                for key, item in raw_callback.items()
            }
            if isinstance(raw_callback, Mapping)
            else {}
        )
        raw_response = value.get("response")
        response = dict(raw_response) if isinstance(raw_response, Mapping) else {}
        return cls(
            session_id=str(value.get("session_id") or ""),
            name=str(value.get("name") or ""),
            size=int(value.get("size") or 0),
            sha1=str(value.get("sha1") or ""),
            preid=str(value.get("preid") or ""),
            target_cid=int(value.get("target_cid") or 0),
            target=str(value.get("target") or ""),
            reused=bool(value.get("reused")),
            requires_sign=bool(value.get("requires_sign")),
            status=int(value.get("status") or 0),
            code=int(value.get("code") or 0),
            sign_key=str(value.get("sign_key") or ""),
            sign_check=str(value.get("sign_check") or ""),
            range_start=int(value.get("range_start") or 0),
            range_end=int(value.get("range_end") or 0),
            file_id=int(value.get("file_id") or 0),
            pickcode=str(value.get("pickcode") or ""),
            bucket=str(value.get("bucket") or ""),
            object=str(value.get("object") or ""),
            upload_url=str(value.get("upload_url") or ""),
            callback=callback,
            upload_id=str(value.get("upload_id") or ""),
            part_size=int(value.get("part_size") or 0),
            uploaded=int(value.get("uploaded") or 0),
            parts=parts,
            response=response,
        )

    def to_payload(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class UploadPartURL:
    method: str
    url: str
    headers: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, value: Any) -> "UploadPartURL":
        if not isinstance(value, Mapping):
            raise Flowpan115Error("Flowpan upload part URL result is not an object")
        return cls(
            method=str(value.get("method") or ""),
            url=str(value.get("url") or ""),
            headers=(
                {
                    str(key): str(item)
                    for key, item in raw_headers.items()
                }
                if isinstance(
                    raw_headers := value.get("headers"),
                    Mapping,
                )
                else {}
            ),
        )


class Flowpan115Error(RuntimeError):
    """Raised for HTTP errors or non-200 Flowpan response codes."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 0,
        code: int = 0,
        body: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.body = body


_GROUP_IDLE_SECONDS = 180
_WATCH_LIFETIME = 3600
_RECEIPT_TERMINAL = {"completed", "partial", "failed", "skipped"}


@dataclass
class _BatchWatch:
    driver: str
    due: float
    expires: float
    last_status: str = ""


class _StorageGateway:
    """Shared request and batch lifecycle for the standalone and bundled clients."""

    def _init_batch(self, enabled: bool, client_name: str, checkpoint_dir=None) -> None:
        self._batch_enabled = enabled
        self._client_name = client_name
        self._lock = threading.RLock()
        self._pulse = None
        self._idle = None
        self._idle_token = None
        self._groups = {}
        self._batch_callback = None
        self._watches = {}
        self._poll_timer = None
        self._poll_token = None
        self._pending = self._total = self._failed = 0
        self._batch_id = self.last_batch_id = ""
        self._batch_driver = self.default_driver
        self._caps = None
        self._caps_until = 0.0
        self._closed = False
        self.last_batch_error = ""
        self.checkpoint_dir = Path(checkpoint_dir) if checkpoint_dir else None
        self._receipt_path = None
        if self.checkpoint_dir:
            identity = "\0".join((self.endpoint, self.default_driver, self.token))
            key = hashlib.sha256(identity.encode()).hexdigest()
            self._receipt_path = self.checkpoint_dir / f"batch-{key}.json"
            try:
                record = json.loads(self._receipt_path.read_text(encoding="utf-8"))
                self.last_batch_id = uuid.UUID(record["batch_id"]).hex
                self._batch_driver = record.get("driver") or self.default_driver
                now = time.time()
                for key, row in record.get("pending", {}).items():
                    watch = _BatchWatch(**row)
                    if isinstance(watch.driver, str) and watch.due <= watch.expires and now < watch.expires <= now + _WATCH_LIFETIME:
                        self._watches[uuid.UUID(key).hex] = watch
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                self.last_batch_id = ""

    def _save_receipt(self):
        if self._receipt_path:
            try:
                pending = {key: asdict(watch) for key, watch in self._watches.items()}
                if self._batch_id and self._batch_callback:
                    # Recover an interrupted MP upload after the host's five-minute idle timeout.
                    now = time.time()
                    pending[self._batch_id] = asdict(_BatchWatch(self._batch_driver, now + 300, now + _WATCH_LIFETIME))
                _save_checkpoint(self._receipt_path, {
                    "batch_id": self.last_batch_id, "driver": self._batch_driver, "pending": pending,
                })
            except OSError:
                self.last_batch_error = "本地批次记录保存失败，可在 Flowpan 查询"

    @property
    def batch_active(self) -> bool:
        return bool(self._batch_id)

    @property
    def operations_pending(self) -> bool:
        with self._lock:
            return self._pending > 0

    def capabilities(self) -> dict:
        with self._lock:
            if time.monotonic() >= self._caps_until:
                caps = self.call("capabilities", timeout=5).result
                if not isinstance(caps, dict) or not isinstance(caps.get("actions"), list):
                    raise Flowpan115Error("存储接口未返回有效能力")
                self._caps = caps
                self._caps_until = time.monotonic() + 60
            return dict(self._caps)

    def _control(self, action, batch_id, *, driver=None, **fields):
        # A newer auto batch may have selected a different 115 driver.
        options = {"driver": driver} if self.default_driver == DRIVER_AUTO and driver in _VALID_DRIVERS else {}
        return self.call("batch/" + action, {"batch_id": batch_id, **fields}, timeout=5, **options).result

    def batch_status(self, batch_id: str = "") -> dict:
        with self._lock:
            batch_id = batch_id or self.last_batch_id
            watch = self._watches.get(batch_id)
            driver = watch.driver if watch else None
        return self._control("status", batch_id, driver=driver) if batch_id else {}

    def set_batch_callback(self, callback: Optional[Callable[[dict], None]]) -> None:
        """Track finished batches in the background and report status changes."""
        with self._lock:
            if self._closed:
                return
            self._batch_callback = callback
            if self._poll_timer:
                self._poll_timer.cancel()
                self._poll_timer = self._poll_token = None
            self._schedule_poll()

    def _schedule_poll(self):
        if self._closed or not self._batch_callback or self._poll_timer or not self._watches:
            return
        batch_id = min(self._watches, key=lambda key: self._watches[key].due)
        delay = max(2, self._watches[batch_id].due - time.time())
        self._poll_token = object()
        self._poll_timer = self._timer(delay, self._poll_receipt, self._poll_token, batch_id)

    def _poll_receipt(self, token, batch_id):
        with self._lock:
            if token is not self._poll_token:
                return
            watch = self._watches[batch_id]
        receipt = None
        try:
            if time.time() < watch.expires:
                reply = self.batch_status(batch_id)
                if isinstance(reply, dict) and reply.get("batch_id") == batch_id and isinstance(reply.get("status"), str):
                    receipt = reply
        except (OSError, Flowpan115Error, ValueError, TypeError):
            # Retry the read later. A status failure must never resubmit the upload.
            self.last_batch_error = "批次回执暂不可用，稍后重试"
        with self._lock:
            if token is not self._poll_token:
                return
            self._poll_timer = self._poll_token = None
            now = time.time()
            status = receipt.get("status") if receipt else None
            changed = now < watch.expires and status and status != watch.last_status
            if status in _RECEIPT_TERMINAL or now >= watch.expires:
                del self._watches[batch_id]
                self._save_receipt()
            else:
                watch.due = now + (15 if status in {"indexing", "syncing", "waiting"} else 60)
                if changed:
                    watch.last_status = status
                    self._save_receipt()
            callback = self._batch_callback
            self._schedule_poll()
        if changed and callback:
            fields = ("batch_id", "status", "index_status", "library_status", "message",
                      "total", "submitted", "failed", "changed_dirs", "media")
            try:
                callback({key: receipt[key] for key in fields if key in receipt})
            except Exception:
                self.last_batch_error = "批次回执处理失败，可在 Flowpan 查询"

    @staticmethod
    def _timer(delay, fn, *args):
        timer = threading.Timer(delay, fn, args=args)
        timer.daemon = True
        timer.start()
        return timer

    def _heartbeat(self, batch_id):
        with self._lock:
            if batch_id != self._batch_id:
                return
            driver = self._batch_driver
            counts = {"total": self._total, "failed": self._failed}
        try:
            self._control("heartbeat", batch_id, driver=driver, **counts)
        except (Flowpan115Error, OSError) as exc:
            self.last_batch_error = str(exc)
        with self._lock:
            if batch_id == self._batch_id:
                self._pulse = self._timer(90, self._heartbeat, batch_id)

    def _schedule_finish(self):
        if self._idle:
            self._idle.cancel()
        self._idle_token = object()
        delay = _GROUP_IDLE_SECONDS if self._groups else 10
        self._idle = self._timer(delay, self.finish_batch, self._idle_token)

    def begin_group(self, key: str) -> None:
        """Keep the current batch open between MP transfer events without starting a write."""
        with self._lock:
            if self._closed or not self._batch_enabled or not key:
                return
            now = time.monotonic()
            self._groups = {k: until for k, until in self._groups.items() if until > now}
            self._groups[key] = now + _GROUP_IDLE_SECONDS
            if self._batch_id and not self._pending:
                self._schedule_finish()

    def end_group(self, key: str) -> None:
        with self._lock:
            if self._groups.pop(key, None) is None:
                return
            if self._batch_id and not self._pending and not self._groups:
                self._schedule_finish()

    def begin_operation(self, *, counted=True) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("存储客户端已关闭")
            if self._idle:
                self._idle.cancel()
                self._idle = self._idle_token = None
            if self._batch_enabled and not self._batch_id and not self._pending:
                now = time.monotonic()
                self._groups = {key: until for key, until in self._groups.items() if until > now}
                try:
                    caps = self.capabilities()
                    if caps.get("batch"):
                        batch_id = uuid.uuid4().hex
                        response = self.call("batch/start", {"batch_id": batch_id, "client": self._client_name}, timeout=5)
                        reply = response.result
                        if isinstance(reply, dict) and reply.get("batch_id") == batch_id and reply.get("status") == "active":
                            self._batch_driver = response.driver
                            self.last_batch_id = self._batch_id = batch_id
                            self.last_batch_error = ""
                            self._save_receipt()
                            self._total = self._failed = 0
                            self._pulse = self._timer(90, self._heartbeat, batch_id)
                except (Flowpan115Error, OSError) as exc:
                    # Older hosts still support ordinary file operations.
                    self.last_batch_error = str(exc)
                    if getattr(exc, "status_code", None) == 404:
                        self._batch_enabled = False
            self._pending += 1
            self._total += int(counted)

    def end_operation(self, success: bool = True) -> None:
        with self._lock:
            if not self._pending:
                return
            self._pending -= 1
            self._failed += int(not success)
            if self._pending or not self._batch_id:
                return
            if not self._closed:
                self._schedule_finish()
                return
        self.finish_batch()

    @contextmanager
    def _operation(self, counted=True):
        self.begin_operation(counted=counted)
        success = False
        try:
            yield
            success = True
        finally:
            self.end_operation(success)

    def finish_batch(self, _token=None) -> dict:
        with self._lock:
            if _token is not None and _token is not self._idle_token:
                return {}
            if self._pending or not self._batch_id:
                return {}
            batch_id, self._batch_id = self._batch_id, ""
            driver = self._batch_driver
            counts = {"total": self._total, "failed": self._failed}
            for timer in (self._idle, self._pulse):
                if timer:
                    timer.cancel()
            self._idle = self._idle_token = self._pulse = None
            self._groups.clear()
            if self._batch_callback:
                now = time.time()
                self._watches[batch_id] = _BatchWatch(driver, now + 65, now + _WATCH_LIFETIME)
                self._save_receipt()
                self._schedule_poll()
        try:
            return self._control("finish", batch_id, driver=driver, **counts)
        except (Flowpan115Error, OSError) as exc:
            # The host also drains abandoned batches. Never re-run the write.
            self.last_batch_error = str(exc)
            return {}

    def close(self) -> None:
        with self._lock:
            self._closed = True
            if self._poll_timer:
                self._poll_timer.cancel()
                self._poll_timer = self._poll_token = None
            self._groups.clear()
        self.finish_batch()

    def _post(self, endpoint, action, body, selected_driver, timeout=None, path_hint="",
              idempotency_key="", part_sha256=""):
        headers = {}
        if action in _RECEIPT_ACTIONS and (idempotency_key or self._batch_id):
            headers["Idempotency-Key"] = idempotency_key or uuid.uuid4().hex
        if self._batch_id and selected_driver in (self.default_driver, self._batch_driver) and (
            action in _FILE_WRITES or action.startswith("upload/")
        ):
            headers["X-Flowpan-Batch-ID"] = self._batch_id
        if part_sha256:
            headers["X-Flowpan-Part-SHA256"] = part_sha256
        policy = self.retry_policy
        for attempt in range(1, max(1, policy.max_attempts) + 1):
            request = urllib.request.Request(
                endpoint,
                data=body,
                method="POST",
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/octet-stream" if part_sha256 else "application/json; charset=utf-8",
                    "User-Agent": self.user_agent,
                },
            )
            request.add_unredirected_header("Authorization", f"Bearer {self.token}")
            for name, value in headers.items():
                request.add_unredirected_header(name, value)
            if path_hint:
                # Only the configured gateway may receive the directory hint.
                request.add_unredirected_header("X-Flowpan-Upload-Path", path_hint)
            try:
                with urllib.request.urlopen(request, timeout=self.timeout if timeout is None else timeout) as response:
                    status_code = response.status
                    response_bytes = response.read(self.max_response_body + 1)
                    retry_after = response.headers.get("Retry-After", "")
                    heartbeat = response.headers.get("X-Flowpan-Upload-Heartbeat") == "1"
            except urllib.error.HTTPError as exc:
                response_bytes = exc.read(self.max_response_body + 1)
                if len(response_bytes) > self.max_response_body:
                    raise Flowpan115Error(
                        f"Flowpan response exceeds {self.max_response_body} bytes",
                        status_code=exc.code,
                    ) from exc
                response_body = response_bytes.decode("utf-8", errors="replace")
                try:
                    envelope = self._decode_envelope(response_body)
                except Flowpan115Error:
                    envelope = {}
                error = self._api_error(
                    status_code=exc.code,
                    envelope=envelope,
                    body=response_body,
                )
                if policy.should_retry(action, attempt, exc.code, error):
                    time.sleep(policy.delay(attempt, exc.headers.get("Retry-After", "")))
                    continue
                raise error from exc
            except OSError as exc:
                error = Flowpan115Error(f"Flowpan request failed: {getattr(exc, 'reason', exc)}")
                if policy.should_retry(action, attempt, 0, exc) or (
                    "Idempotency-Key" in headers and "X-Flowpan-Batch-ID" in headers and attempt < policy.max_attempts
                ):
                    time.sleep(policy.delay(attempt))
                    continue
                raise error from exc

            if len(response_bytes) > self.max_response_body:
                raise Flowpan115Error(
                    f"Flowpan response exceeds {self.max_response_body} bytes",
                    status_code=status_code,
                )
            response_body = response_bytes.decode("utf-8", errors="replace")
            envelope = self._decode_envelope(response_body)
            if status_code < 200 or status_code >= 300:
                error = self._api_error(
                    status_code=status_code,
                    envelope=envelope,
                    body=response_body,
                )
                if policy.should_retry(action, attempt, status_code, error):
                    time.sleep(policy.delay(attempt, retry_after))
                    continue
                raise error
            if envelope.get("code") != 200:
                error = self._api_error(
                    status_code=status_code,
                    envelope=envelope,
                    body=response_body,
                )
                if policy.should_retry(action, attempt, status_code, error):
                    time.sleep(policy.delay(attempt, retry_after))
                    continue
                raise error

            data = envelope.get("data") or {}
            if not isinstance(data, dict):
                raise Flowpan115Error("Flowpan response data is not an object")
            if not action.startswith("batch/"):
                self.supports_upload_heartbeat = heartbeat
            return StorageResponse(
                driver=str(data.get("driver") or selected_driver),
                result=data.get("result"),
                data=data,
            )

    @staticmethod
    def _decode_envelope(body: str) -> dict[str, Any]:
        try:
            value = json.loads(body)
        except json.JSONDecodeError as exc:
            raise Flowpan115Error(f"Flowpan response is not JSON: {exc}") from exc
        if not isinstance(value, dict):
            raise Flowpan115Error("Flowpan response is not an object")
        return value

    @staticmethod
    def _api_error(
        *,
        status_code: int,
        envelope: dict[str, Any],
        body: str,
    ) -> Flowpan115Error:
        code = int(envelope.get("code") or 0)
        message = str(
            envelope.get("msg")
            or envelope.get("message")
            or envelope.get("error")
            or f"HTTP {status_code}"
        )
        return Flowpan115Error(
            f"Flowpan API error: status={status_code} code={code} msg={message}",
            status_code=status_code,
            code=code,
            body=body.strip(),
        )


class Flowpan115Client(_StorageGateway):
    """Client for /api/v1/storage/115/{driver}/{action}."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        default_driver: str = DRIVER_AUTO,
        timeout: float = 30.0,
        retry_policy: Optional[RetryPolicy] = None,
        user_agent: str = "",
        max_response_body: int = _DEFAULT_MAX_RESPONSE_BODY,
        enable_batch: bool = False,
        client_name: str = "MoviePilot",
        checkpoint_dir=None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token.strip()
        self.default_driver = self._normalize_driver(default_driver)
        self.timeout = timeout
        self.supports_upload_heartbeat = False
        self.retry_policy = retry_policy or RetryPolicy()
        self.user_agent = user_agent.strip() or f"flowpan115-python/{__version__}"
        self.max_response_body = max(1, max_response_body)
        self.endpoint = f"{self.base_url}/api/v1/storage/115/"
        self._init_batch(enable_batch, client_name, checkpoint_dir)

    def set_default_driver(self, driver: str) -> None:
        """Change the driver used when a call does not pass driver=."""
        driver = self._normalize_driver(driver)
        if driver == self.default_driver:
            return
        with self._lock:
            if self._pending:
                raise RuntimeError("当前批次仍有写入，请使用 with_driver 创建独立客户端")
            self.finish_batch()
            callback = self._batch_callback
            self.set_batch_callback(None)
            self.default_driver = driver
            self._init_batch(self._batch_enabled, self._client_name, self.checkpoint_dir)
            self.set_batch_callback(callback)

    def with_driver(self, driver: str) -> "Flowpan115Client":
        """Return a new client sharing base URL/token but using another driver."""
        return Flowpan115Client(
            self.base_url,
            self.token,
            default_driver=self._normalize_driver(driver),
            timeout=self.timeout,
            retry_policy=self.retry_policy,
            user_agent=self.user_agent,
            max_response_body=self.max_response_body,
            enable_batch=self._batch_enabled,
            client_name=self._client_name,
            checkpoint_dir=self.checkpoint_dir,
        )

    def call(
        self,
        action: str,
        payload: Any = None,
        *,
        driver: Optional[str] = None,
        timeout: Optional[float] = None,
        upload_path: str = "",
        idempotency_key: str = "",
    ) -> StorageResponse:
        selected_driver = self._normalize_driver(driver)
        action = _validate_action(action)
        if not self.base_url:
            raise ValueError("Flowpan base URL is empty")
        if not self.token:
            raise ValueError("Flowpan external API token is empty")

        body = json.dumps({} if payload is None else payload, ensure_ascii=False).encode("utf-8")
        path_hint = _upload_path_hint(upload_path) if action in _UPLOAD_PATH_ACTIONS else ""

        def send():
            actual = selected_driver
            # The first auto call selects the driver for the entire batch,
            # including later calls that explicitly name that driver.
            if actual == DRIVER_AUTO and self.default_driver == DRIVER_AUTO:
                if self._batch_id and (action in _FILE_WRITES or action.startswith("upload/")):
                    actual = self._batch_driver
                if action.startswith("batch/") and isinstance(payload, dict) and payload.get("batch_id") == self.last_batch_id:
                    actual = self._batch_driver
            endpoint = self.endpoint + quote(actual, safe="") + "/" + action
            return self._post(endpoint, action, body, actual, timeout, path_hint, idempotency_key)

        if self._batch_enabled and action in _FILE_WRITES and selected_driver == self.default_driver:
            with self._operation(counted=action not in {"dir/ensure", "star"}):
                return send()
        return send()

    def usage(self, *, driver: Optional[str] = None) -> StorageResponse:
        return self.call("usage", {}, driver=driver)

    def ensure_dir(
        self,
        path: str,
        *,
        cid: int = 0,
        driver: Optional[str] = None,
    ) -> StorageResponse:
        return self.call("dir/ensure", {"cid": cid, "path": path}, driver=driver)

    def list_dir(
        self,
        *,
        path: str = "",
        cid: int = 0,
        type: str = "",
        storage: str = "",
        driver: Optional[str] = None,
    ) -> StorageResponse:
        payload = _compact(
            {"path": path, "cid": cid, "type": type, "storage": storage}
        )
        return self.call("dir/list", payload, driver=driver)

    def list_page(
        self,
        *,
        cid: int = 0,
        offset: int = 0,
        limit: int = 100,
        driver: Optional[str] = None,
        **options: Any,
    ) -> StorageResponse:
        payload = _compact({"cid": cid, "offset": offset, "limit": limit, **options})
        return self.call("dir/list-page", payload, driver=driver)

    def search(
        self,
        keyword: str,
        *,
        cid: int = 0,
        offset: int = 0,
        limit: int = 100,
        driver: Optional[str] = None,
        **options: Any,
    ) -> StorageResponse:
        payload = _compact(
            {
                "keyword": keyword,
                "cid": cid,
                "offset": offset,
                "limit": limit,
                **options,
            }
        )
        return self.call("search", payload, driver=driver)

    def item(
        self,
        *,
        path: str = "",
        cid: int = 0,
        type: str = "",
        storage: str = "",
        driver: Optional[str] = None,
    ) -> StorageResponse:
        payload = _compact(
            {"path": path, "cid": cid, "type": type, "storage": storage}
        )
        return self.call("item", payload, driver=driver)

    def rename(
        self,
        file_id: int,
        name: str,
        *,
        driver: Optional[str] = None,
    ) -> StorageResponse:
        return self.call(
            "rename",
            {"file_id": file_id, "name": name},
            driver=driver,
        )

    def move(
        self,
        ids: list[int],
        parent_id: int,
        *,
        driver: Optional[str] = None,
    ) -> StorageResponse:
        return self.call(
            "move",
            {"ids": ids, "parent_id": parent_id},
            driver=driver,
        )

    def copy(
        self,
        ids: list[int],
        parent_id: int,
        *,
        driver: Optional[str] = None,
    ) -> StorageResponse:
        return self.call(
            "copy",
            {"ids": ids, "parent_id": parent_id},
            driver=driver,
        )

    def paste(
        self,
        action: str,
        ids: list[int],
        parent_id: int,
        *,
        driver: Optional[str] = None,
    ) -> StorageResponse:
        return self.call(
            "paste",
            {"action": action, "ids": ids, "parent_id": parent_id},
            driver=driver,
        )

    def delete(
        self,
        ids: list[int],
        *,
        driver: Optional[str] = None,
    ) -> StorageResponse:
        return self.call("delete", {"ids": ids}, driver=driver)

    def star(
        self,
        ids: list[int],
        starred: bool,
        *,
        driver: Optional[str] = None,
    ) -> StorageResponse:
        return self.call(
            "star",
            {"ids": ids, "starred": starred},
            driver=driver,
        )

    def move_check_conflict(
        self,
        ids: list[int],
        parent_id: int,
        *,
        driver: Optional[str] = None,
    ) -> StorageResponse:
        return self.call(
            "move/check-conflict",
            {"ids": ids, "parent_id": parent_id},
            driver=driver,
        )

    def download_url(
        self,
        pickcode: str,
        *,
        user_agent: str = "",
        driver: Optional[str] = None,
    ) -> StorageResponse:
        return self.call(
            "download-url",
            _compact({"pickcode": pickcode, "user_agent": user_agent}),
            driver=driver,
        )

    def upload_heartbeat(
        self, target_cid: int, *, driver: Optional[str] = None, upload_path: str = "",
    ) -> StorageResponse:
        return self.call(
            "upload/heartbeat", {"target_cid": target_cid}, driver=driver, timeout=5, upload_path=upload_path
        )

    def upload_file(
        self,
        local_path: str,
        target_cid: int,
        *,
        name: str = "",
        part_size: int = 0,
    ) -> StorageResponse:
        return self.call(
            "upload/file",
            _compact(
                {
                    "local_path": local_path,
                    "name": name,
                    "target_cid": target_cid,
                    "part_size": part_size,
                }
            ),
            driver=DRIVER_OPEN,
        )

    def upload_init(
        self,
        payload: Any,
        *,
        driver: Optional[str] = None,
        upload_path: str = "",
    ) -> StorageResponse:
        return self.call("upload/init", payload, driver=driver, upload_path=upload_path)

    def upload_start(
        self,
        session: Any,
        *,
        driver: Optional[str] = None,
        upload_path: str = "",
    ) -> StorageResponse:
        return self.call("upload/start", {"session": session}, driver=driver, upload_path=upload_path)

    def upload_resume(
        self,
        session: Any,
        *,
        driver: Optional[str] = None,
        upload_path: str = "",
    ) -> StorageResponse:
        return self.call("upload/resume", {"session": session}, driver=driver, upload_path=upload_path)

    def upload_list_parts(
        self,
        session: Any,
        *,
        driver: Optional[str] = None,
    ) -> StorageResponse:
        return self.call("upload/list-parts", {"session": session}, driver=driver)

    def upload_part_url(
        self,
        session: Any,
        part_number: int,
        *,
        driver: Optional[str] = None,
    ) -> StorageResponse:
        return self.call(
            "upload/part-url",
            {"session": session, "part_number": part_number},
            driver=driver,
        )

    def upload_complete(
        self,
        session: Any,
        parts: Any,
        *,
        driver: Optional[str] = None,
        upload_path: str = "",
    ) -> StorageResponse:
        return self.call(
            "upload/complete",
            {"session": session, "parts": parts},
            driver=driver,
            upload_path=upload_path,
        )

    def upload_init_typed(
        self,
        request: UploadInitRequest,
        *,
        driver: Optional[str] = None,
    ) -> StorageResponse:
        response = self.upload_init(request.to_payload(), driver=driver)
        return StorageResponse(
            driver=response.driver,
            result=UploadSession.from_mapping(response.result),
            data=response.data,
        )

    def upload_start_typed(
        self,
        session: UploadSession,
        *,
        driver: Optional[str] = None,
    ) -> StorageResponse:
        response = self.upload_start(session.to_payload(), driver=driver)
        return StorageResponse(
            driver=response.driver,
            result=UploadSession.from_mapping(response.result),
            data=response.data,
        )

    def upload_resume_typed(
        self,
        session: UploadSession,
        *,
        driver: Optional[str] = None,
    ) -> StorageResponse:
        response = self.upload_resume(session.to_payload(), driver=driver)
        return StorageResponse(
            driver=response.driver,
            result=UploadSession.from_mapping(response.result),
            data=response.data,
        )

    def upload_list_parts_typed(
        self,
        session: UploadSession,
        *,
        driver: Optional[str] = None,
    ) -> StorageResponse:
        response = self.upload_list_parts(session.to_payload(), driver=driver)
        return StorageResponse(
            driver=response.driver,
            result=UploadSession.from_mapping(response.result),
            data=response.data,
        )

    def upload_part_url_typed(
        self,
        session: UploadSession,
        part_number: int,
        *,
        driver: Optional[str] = None,
    ) -> StorageResponse:
        response = self.upload_part_url(
            session.to_payload(),
            part_number,
            driver=driver,
        )
        return StorageResponse(
            driver=response.driver,
            result=UploadPartURL.from_mapping(response.result),
            data=response.data,
        )

    def upload_complete_typed(
        self,
        session: UploadSession,
        parts: list[UploadPart],
        *,
        driver: Optional[str] = None,
    ) -> StorageResponse:
        response = self.upload_complete(
            session.to_payload(),
            [asdict(part) for part in parts],
            driver=driver,
        )
        return StorageResponse(
            driver=response.driver,
            result=UploadSession.from_mapping(response.result),
            data=response.data,
        )

    def _normalize_driver(self, driver: Optional[str]) -> str:
        fallback = getattr(self, "default_driver", DRIVER_AUTO)
        value = (driver if driver is not None else fallback).strip().lower()
        if value not in _VALID_DRIVERS:
            raise ValueError(
                f"Flowpan driver {value!r} is invalid; want auto, open, or cookie"
            )
        return value


def _save_checkpoint(path: Path, record: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as tmp:
        json.dump(record, tmp)
    try:
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def _upload_path_hint(path: str) -> str:
    if not path or path == "/" or not path.startswith("/"):
        return ""
    try:
        encoded = quote(path, safe="/")
    except UnicodeEncodeError:
        return ""
    return encoded if len(encoded) <= 4096 else ""


def _compact(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in payload.items()
        if value is not None
        and value != ""
        and (isinstance(value, bool) or value != 0)
    }


def _parse_retry_after(value: str) -> float:
    try:
        seconds = float(value.strip())
    except (AttributeError, ValueError):
        return 0.0
    return max(0.0, seconds)


def _validate_action(action: str) -> str:
    value = action.strip().strip("/")
    if not value:
        raise ValueError("Flowpan storage action is empty")
    if any(char in value for char in "?#\\") or "//" in value:
        raise ValueError(f"Flowpan storage action is invalid: {value!r}")
    for part in value.split("/"):
        if not part or part in {".", ".."}:
            raise ValueError(f"Flowpan storage action is invalid: {value!r}")
        if not all(char.isalnum() or char in "-_" for char in part):
            raise ValueError(f"Flowpan storage action is invalid: {value!r}")
    return value


__all__ = [
    "DRIVER_AUTO",
    "DRIVER_OPEN",
    "DRIVER_COOKIE",
    "RetryPolicy",
    "UploadInitRequest",
    "UploadPart",
    "UploadPartURL",
    "UploadSession",
    "Flowpan115Client",
    "Flowpan115Error",
    "StorageResponse",
    "__version__",
]
