import errno
import hashlib
import json
import math
import os
import posixpath
import tempfile
import time
import traceback
from concurrent.futures import CancelledError, Future
from dataclasses import dataclass, field
from http.client import IncompleteRead
from pathlib import Path
from threading import RLock, Timer
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
from uuid import uuid4

import requests

from app.sdk.logging import logger
from app.runtime.progress import ProgressHelper
from app.runtime.settings import get_runtime_setting
from app.runtime.stop import runtime_stop_state
from app.schemas import FileItem, StorageUsage

from .flowpan115 import Flowpan115Client, Flowpan115Error, RetryPolicy, StorageResponse

FLOWPAN_API_RETRY_DELAYS = (0.0, 0.6, 1.5)
UPLOAD_HEARTBEAT_SECONDS = 90
FLOWPAN_PART_RETRY_DELAYS = (0.0, 1.0, 3.0)
FLOWPAN_EXISTS_FALLBACK_DELAYS = (0.0, 0.3, 1.2)
FLOWPAN_RETRY_STATUS_CODES = {408, 429, 500, 502, 503, 504}
FLOWPAN_RETRY_EXCEPTIONS = (
    requests.exceptions.ConnectionError,
    requests.exceptions.Timeout,
    requests.exceptions.ChunkedEncodingError,
    requests.exceptions.ContentDecodingError,
)


class MoviePilotStorage:
    """Shared MP directory cache, transfer helpers and download progress."""

    def __init__(self, disk_name: str, backend: str, list_cache_ttl: int) -> None:
        self._disk_name = disk_name
        self._storage_backend = backend
        self._data_dir = Path(os.environ.get("CONFIG_DIR") or "/config") / "plugins" / "flowpan-storage"
        self._list_cache: Dict[str, Tuple[float, List[FileItem]]] = {}
        self._list_pending: Dict[str, Future] = {}
        self._folder_cache: Dict[str, Tuple[float, FileItem]] = {}
        self._list_cache_lock = RLock()
        # Only MP's transfer interceptor adds work here. Direct storage uploads
        # keep the SDK's normal idle timeout and never start a queue watcher.
        self._transfers: dict[tuple[str, str], float] = {}
        self._transfer_deadline = 0.0
        self._queue_seen_busy = False
        try:
            cache_ttl = int(list_cache_ttl)
        except (TypeError, ValueError):
            cache_ttl = 300
        self._list_cache_ttl = max(0, min(cache_ttl, 86400))

    def close(self) -> None:
        self._client.close()

    def begin_transfer(self, source: tuple[str, str]) -> None:
        self._client.begin_group("mp:queue")
        self._transfer_deadline = time.monotonic() + 180
        self._transfers[source] = self._transfer_deadline

    def has_transfer(self, source: tuple[str, str]) -> bool:
        return source in self._transfers

    def end_transfer(self, source: tuple[str, str]) -> None:
        del self._transfers[source]
        self._transfer_deadline = time.monotonic() + 180

    def release_transfer_queue(self, queue_busy: Optional[bool]) -> bool:
        if queue_busy:
            self._queue_seen_busy = True
        now = time.monotonic()
        self._transfers = {key: until for key, until in self._transfers.items() if until > now}
        # FileTransfer is global. Unrelated storage work or a lost completion
        # must not pin this account indefinitely.
        drained = self._queue_seen_busy and queue_busy is False
        if now < self._transfer_deadline and (queue_busy or (self._transfers and not drained)):
            return False
        if self._client.operations_pending:
            return False
        self._transfers.clear()
        self._queue_seen_busy = False
        self._client.end_group("mp:queue")
        return True

    def capabilities(self) -> dict:
        return self._client.capabilities()

    def batch_status(self, batch_id: str = "") -> dict:
        if not batch_id and not self._client.last_batch_id:
            return {"status": "idle"}
        return self._client.batch_status(batch_id)

    @property
    def last_batch_id(self) -> str:
        return self._client.last_batch_id

    def create_folder(self, fileitem: FileItem, name: str) -> Optional[FileItem]:
        parent = self._dir_path(fileitem)
        folder_path = posixpath.join(parent.rstrip("/") or "/", name.strip())
        return self.get_folder(Path(folder_path))

    def get_item_strict(self, path: Path) -> Optional[FileItem]:
        return self.get_item(path)

    def resolve_item(self, path: Path) -> Optional[FileItem]:
        """Resolve a path for the Agent, propagating storage failures."""
        return self.get_item(path)

    def detail(self, fileitem: FileItem) -> Optional[FileItem]:
        return self.get_item(Path(fileitem.path), fileitem)

    def exists(self, fileitem: FileItem) -> Optional[bool]:
        return self.get_item(Path(fileitem.path)) is not None

    def iter_files(self, fileitem: FileItem) -> List[FileItem]:
        return list(self.walk_files(fileitem))

    def walk_files(self, fileitem: FileItem, *, strict: bool = False) -> Iterator[FileItem]:
        entries = self.list_directory(fileitem) if strict else self.list(fileitem)
        for item in entries:
            if item.type == "dir":
                yield from self.walk_files(item, strict=strict)
            else:
                yield item

    def any_files(self, fileitem: FileItem, extensions: list = None) -> bool:
        for item in self.list(fileitem):
            if item.type == "file":
                if not extensions:
                    return True
                ext = f".{(item.extension or '').lower()}"
                if ext in extensions:
                    return True
            if item.type == "dir" and self.any_files(item, extensions):
                return True
        return False

    def delete(self, fileitem: FileItem) -> bool:
        return self.delete_many([fileitem])

    def copy(self, fileitem: FileItem, path: Path, new_name: Optional[str] = None) -> bool:
        return self._copy_or_move(fileitem, path, new_name, action="copy")

    def move(self, fileitem: FileItem, path: Path, new_name: Optional[str] = None) -> bool:
        return self._copy_or_move(fileitem, path, new_name, action="move")

    def copy_many(self, fileitems: List[FileItem], path: Path) -> bool:
        return self._copy_or_move_many(fileitems, path, action="copy")

    def move_many(self, fileitems: List[FileItem], path: Path) -> bool:
        return self._copy_or_move_many(fileitems, path, action="move")

    def download(self, fileitem: FileItem, path: Path = None) -> Optional[Path]:
        if getattr(fileitem, "type", "") == "dir":
            return None
        detail = self._download_detail(fileitem)
        name = str(getattr(detail, "name", "") or Path(fileitem.path).name)
        if not detail or name in ("", ".", "..") or any(char in name for char in "/\\:\0"):
            return None
        progress_path = Path(fileitem.path).as_posix()
        progress = ProgressHelper(hashlib.md5(progress_path.encode("utf-8")).hexdigest())
        destination = None
        complete = False
        try:
            progress.start()
            folder = Path(path or get_runtime_setting("TEMP_PATH"))
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / name
            if path is not None and target.exists():
                logger.warning(f"【Flowpan存储】下载目标已存在: {target}")
                return None
            url, headers = self._download_link(detail)
            if not url.startswith(("https://", "http://")):
                raise ValueError("无效的下载链接")
            with requests.get(url, headers=headers, stream=True, timeout=60) as response:
                response.raise_for_status()
                expected = int(getattr(detail, "size", 0) or response.headers.get("Content-Length") or 0)
                downloaded = 0
                if path is None:
                    output = tempfile.NamedTemporaryFile(dir=folder, suffix=target.suffix, delete=False)
                else:
                    output = target.open("xb")
                with output:
                    destination = Path(output.name)
                    for chunk in response.iter_content(chunk_size=1024 * 1024):
                        if runtime_stop_state.consume_transfer_stop(progress_path):
                            raise CancelledError()
                        output.write(chunk)
                        downloaded += len(chunk)
                        if expected:
                            percent = min(99, round(downloaded * 100 / expected, 2))
                            progress.update(value=percent, text=f"{progress_path} 进度：{percent}%")
                if expected and downloaded != expected:
                    raise IOError("下载文件大小不符")
            complete = True
            return destination
        except CancelledError:
            logger.info(f"【Flowpan存储】下载已取消: {progress_path}")
        except Exception as error:
            # HTTP exceptions may contain a signed URL.
            logger.error(f"【Flowpan存储】下载失败: {progress_path} type={type(error).__name__}")
        finally:
            progress.end(value=100 if complete else None)
            if not complete and destination is not None:
                destination.unlink(missing_ok=True)
        return None

    def storage_usage(self) -> StorageUsage:
        try:
            data = self.probe_connection()
            return StorageUsage(
                total=float(data.get("total") or 0),
                available=float(data.get("available") or 0),
            )
        except Exception as error:
            logger.warning(f"【Flowpan存储】读取容量失败: {error}")
            return StorageUsage(total=0, available=0)

    def list_cache_stats(self) -> Dict[str, Any]:
        """
        返回当前目录缓存统计信息。
        """
        now = time.time()
        with self._list_cache_lock:
            entries: List[Dict[str, Any]] = []
            folder_entries: List[Dict[str, Any]] = []
            expired_keys: List[str] = []
            for key, cached in self._list_cache.items():
                cached_at, items = cached
                age_seconds = max(0.0, now - cached_at)
                if self._list_cache_ttl <= 0:
                    expired_keys.append(key)
                    continue
                if age_seconds >= self._list_cache_ttl:
                    expired_keys.append(key)
                    continue
                entries.append(
                    {
                        "key": key,
                        "cached_at": int(cached_at),
                        "age_seconds": int(age_seconds),
                        "remaining_seconds": int(max(self._list_cache_ttl - age_seconds, 0)),
                        "item_count": len(items),
                    }
                )
            for key, cached in self._folder_cache.items():
                cached_at, item = cached
                age_seconds = max(0.0, now - cached_at)
                if self._list_cache_ttl <= 0:
                    expired_keys.append(key)
                    continue
                if age_seconds >= self._list_cache_ttl:
                    expired_keys.append(key)
                    continue
                folder_entries.append(
                    {
                        "key": key,
                        "cached_at": int(cached_at),
                        "age_seconds": int(age_seconds),
                        "remaining_seconds": int(max(self._list_cache_ttl - age_seconds, 0)),
                        "path": getattr(item, "path", ""),
                        "fileid": getattr(item, "fileid", ""),
                    }
                )
            for key in expired_keys:
                self._list_cache.pop(key, None)
                self._folder_cache.pop(key, None)
            entries.sort(key=lambda item: item["cached_at"], reverse=True)
            folder_entries.sort(key=lambda item: item["cached_at"], reverse=True)
            all_cached_at = [int(item["cached_at"]) for item in entries + folder_entries]
            latest_cached_at = max(all_cached_at) if all_cached_at else 0
            oldest_cached_at = min(all_cached_at) if all_cached_at else 0
            return {
                "enabled": self._list_cache_ttl > 0,
                "ttl_seconds": self._list_cache_ttl,
                "entry_count": len(entries) + len(folder_entries),
                "list_entry_count": len(entries),
                "folder_entry_count": len(folder_entries),
                "latest_cached_at": latest_cached_at,
                "oldest_cached_at": oldest_cached_at,
                "entries": entries,
                "folder_entries": folder_entries,
            }

    def clear_list_cache(self) -> None:
        """
        清空目录缓存。
        """
        self._clear_all_cache()

    def support_transtype(self) -> dict:
        return self.transtype

    def is_support_transtype(self, transtype: str) -> bool:
        return transtype in self.support_transtype()

    def _list_cache_key(self, fileitem: FileItem) -> str:
        prefix = f"{self._storage_backend}:{self._disk_name}"
        file_id = self._file_id(fileitem)
        if file_id is not None:
            return f"{prefix}:cid:{file_id}"
        path = self._normalize_dir_path(getattr(fileitem, "path", "/") or "/")
        return f"{prefix}:path:{path}"

    def _folder_cache_key(self, folder_path: str) -> str:
        prefix = f"{self._storage_backend}:{self._disk_name}"
        return f"{prefix}:folder:{self._normalize_dir_path(folder_path)}"

    def list_directory(self, folder: FileItem) -> List[FileItem]:
        """Read a resolved directory. Let the caller decide how to handle errors."""
        if self._list_cache_ttl <= 0:
            return self._read_directory(folder)
        key = self._list_cache_key(folder)
        with self._list_cache_lock:
            cached = self._list_cache.get(key)
            if cached:
                cached_at, items = cached
                if time.time() - cached_at < self._list_cache_ttl:
                    return list(items)
                del self._list_cache[key]
            pending = self._list_pending.get(key)
            owner = pending is None
            if owner:
                pending = self._list_pending[key] = Future()
        if not owner:
            return list(pending.result())

        try:
            items = self._read_directory(folder)
            pending.set_result(items)
        except BaseException as error:
            pending.set_exception(error)
            raise
        finally:
            with self._list_cache_lock:
                # A write detaches older reads, even if a new read has already started.
                if self._list_pending.get(key) is pending:
                    del self._list_pending[key]
                    if pending.exception() is None:
                        self._list_cache[key] = (time.time(), items)
        return list(items)

    def _get_folder_cache(self, folder_path: str) -> Optional[FileItem]:
        if self._list_cache_ttl <= 0:
            return None
        key = self._folder_cache_key(folder_path)
        now = time.time()
        with self._list_cache_lock:
            cached = self._folder_cache.get(key)
            if not cached:
                return None
            cached_at, item = cached
            if now - cached_at < self._list_cache_ttl:
                return item
            self._folder_cache.pop(key, None)
        return None

    def _set_folder_cache(self, folder_path: str, item: FileItem) -> None:
        if self._list_cache_ttl <= 0 or item is None:
            return
        with self._list_cache_lock:
            self._folder_cache[self._folder_cache_key(folder_path)] = (time.time(), item)

    def _clear_list_cache(self) -> None:
        with self._list_cache_lock:
            self._list_cache.clear()
            self._list_pending.clear()

    def _clear_folder_cache(self) -> None:
        with self._list_cache_lock:
            self._folder_cache.clear()

    def _clear_all_cache(self) -> None:
        with self._list_cache_lock:
            self._clear_list_cache()
            self._folder_cache.clear()

    @staticmethod
    def _dir_path(fileitem: FileItem) -> str:
        value = str(getattr(fileitem, "path", "") or "/").replace("\\", "/")
        if not value.startswith("/"):
            value = "/" + value
        return value if value.endswith("/") else value + "/"

    @staticmethod
    def _normalize_dir_path(value: str) -> str:
        value = str(value or "/").replace("\\", "/").strip()
        if not value.startswith("/"):
            value = "/" + value
        cleaned = posixpath.normpath(value)
        if cleaned in ("", "."):
            cleaned = "/"
        return cleaned

    @staticmethod
    def _ensure_trailing_slash(value: str) -> str:
        return value if value.endswith("/") else value + "/"


class FlowpanStorageAPI(MoviePilotStorage):
    """
    MoviePilot storage adapter for Flowpan's external 115 SDK.
    File bytes travel directly between MoviePilot and the signed storage URL.
    """

    def __init__(
        self,
        flowpan_url: str,
        token: str,
        disk_name: str = "Flowpan-115",
        storage_backend: str = "auto",
        part_size_mb: int = 10,
        list_cache_ttl: int = 300,
        upload_state_ttl_seconds: int = 7 * 86400,
    ) -> None:
        super().__init__((disk_name or "Flowpan-115").strip(), self._normalize_storage_backend(storage_backend), list_cache_ttl)
        self._client = Flowpan115Client(
            (flowpan_url or "").strip(), token or "",
            default_driver=self._storage_backend,
            timeout=60,
            enable_batch=True,
            checkpoint_dir=self._data_dir / "checkpoints",
            # Keep retry boundaries cancellable, including upload/resume.
            retry_policy=RetryPolicy(max_attempts=1),
            # dir/list returns the entire directory in a single response.
            max_response_body=64 * 1024 * 1024,
        )
        self._part_size = max(5, min(128, int(part_size_mb or 10))) * 1024 * 1024
        connection = f"{self._client.base_url}\0{self._client.token}".encode("utf-8")
        self._state_dir = self._data_dir / "upload-state" / hashlib.sha256(connection).hexdigest()
        self._last_upload_error: Dict[str, Any] = {}
        self._upload_lock = RLock()
        self._upload_targets: Dict[int, _UploadTarget] = {}
        self._upload_timer: Optional[Timer] = None
        self._upload_stopped = False
        try:
            upload_state_ttl = int(upload_state_ttl_seconds)
        except (TypeError, ValueError):
            upload_state_ttl = 7 * 86400
        self._upload_state_ttl = max(0, min(upload_state_ttl, 30 * 86400))
        self.transtype = {"copy": "复制", "move": "移动"}

    def _track_upload(
        self, task_id: str, cid: Optional[int], driver: str, *, upload_path: str = "", receipt: bool = False,
    ) -> None:
        if self._client.batch_active or not cid or cid < 0 or not self._client.supports_upload_heartbeat:
            return
        with self._upload_lock:
            if self._upload_stopped:
                return
            target = self._upload_targets.get(cid)
            if target is None:
                target = self._upload_targets[cid] = _UploadTarget(driver, time.monotonic())
            elif receipt:
                target.driver = driver
                target.last_activity = time.monotonic()
            if upload_path and upload_path != "/":
                target.upload_path = upload_path
            target.tasks.add(task_id)
            self._schedule_upload_check()

    def _schedule_upload_check(self) -> None:
        # Keep one timer across closely spaced files, regardless of part count.
        if self._upload_timer is None and self._upload_targets:
            self._upload_timer = Timer(UPLOAD_HEARTBEAT_SECONDS, self._check_uploads)
            self._upload_timer.daemon = True
            try:
                self._upload_timer.start()
            except RuntimeError:
                self._upload_timer = None
                logger.warning("【Flowpan存储】无法启动上传活动检查")

    def _check_uploads(self) -> None:
        with self._upload_lock:
            directories = list(self._upload_targets)
        for cid in directories:
            with self._upload_lock:
                target = self._upload_targets.get(cid)
                if self._client.batch_active or not target or not self._client.supports_upload_heartbeat:
                    continue
                # Normal SDK operations already extend the host's quiet period.
                if time.monotonic() - target.last_activity < UPLOAD_HEARTBEAT_SECONDS:
                    continue
                driver = target.driver
                upload_path = target.upload_path
            try:
                self._client.upload_heartbeat(cid, driver=driver, upload_path=upload_path)
            except Exception as error:
                logger.warning("【Flowpan存储】上传活动上报失败 %s", type(error).__name__)
        with self._upload_lock:
            self._upload_timer = None
            self._schedule_upload_check()

    def _finish_upload(self, task_id: str, cid: Optional[int]) -> None:
        with self._upload_lock:
            target = self._upload_targets.get(cid)
            if target is not None:
                target.tasks.discard(task_id)
                if not target.tasks:
                    del self._upload_targets[cid]

    def stop_upload_heartbeats(self) -> None:
        with self._upload_lock:
            self._upload_stopped = True
            self._upload_targets.clear()
            if self._upload_timer:
                self._upload_timer.cancel()
                self._upload_timer = None

    def close(self) -> None:
        self.stop_upload_heartbeats()
        super().close()

    def _download_detail(self, fileitem: FileItem) -> Optional[FileItem]:
        return fileitem if getattr(fileitem, "pickcode", None) else self.detail(fileitem)

    def _download_link(self, detail: FileItem) -> Tuple[str, dict]:
        if not getattr(detail, "pickcode", None):
            raise ValueError("缺少下载标识")
        user_agent = self._client.user_agent
        data = self._api(self._client.download_url, detail.pickcode, user_agent=user_agent, retryable=True).result
        return data.get("url") or "", {"User-Agent": user_agent}

    def upload(
        self,
        target_dir: FileItem,
        local_path: Path,
        new_name: Optional[str] = None,
    ) -> Optional[FileItem]:
        local_path = Path(local_path)
        if not local_path.exists() or not local_path.is_file():
            logger.error(f"【Flowpan存储】本地文件不存在: {local_path}")
            return None

        target_name = new_name or local_path.name
        target_dir_path = self._dir_path(target_dir)
        upload_path = self._normalize_dir_path(target_dir_path)
        target_path = posixpath.join(target_dir_path.rstrip("/") or "/", target_name)
        file_size = local_path.stat().st_size
        progress_path = local_path.as_posix()
        progress = ProgressHelper(hashlib.md5(progress_path.encode("utf-8")).hexdigest())
        task_id = uuid4().hex
        started_at = time.monotonic()
        stage = "hash"

        def check_cancelled() -> None:
            if runtime_stop_state.consume_transfer_stop(progress_path):
                raise CancelledError("上传已取消，已保留断点")

        def progress_callback(percent: float) -> None:
            check_cancelled()
            percent_value = round(percent, 2)
            progress.update(value=percent_value, text=f"{progress_path} 进度：{percent_value}%")

        driver = self._storage_backend
        target_cid = self._file_id(target_dir)
        if target_cid is None:
            target_cid = self._file_id(self._get_folder_cache(target_dir_path))

        def upload_api(method: Callable, *args: Any, retryable: bool = False, **kwargs: Any) -> Dict[str, Any]:
            nonlocal driver
            response = self._api(
                method, *args, retryable=retryable, cancel_check=check_cancelled, driver=driver, **kwargs
            )
            # An auto-selected driver must stay the same for the entire upload.
            driver = response.driver
            self._track_upload(task_id, target_cid, driver, upload_path=upload_path, receipt=True)
            return response.result

        uploaded_item = None
        logger.info(f"【Flowpan存储】开始原生上传: {local_path} -> {target_path} task={task_id}")
        self._client.begin_operation()
        try:
            progress.start()
            progress_callback(1)
            self._track_upload(task_id, target_cid, driver, upload_path=upload_path)
            logger.info(f"【Flowpan存储】计算文件 hash: {target_name} size={file_size} task={task_id}")
            file_sha1, file_preid = self._sha1_file_pair(
                local_path, progress_callback, base=1, span=7
            )
            progress_callback(8)
            stage = "target"
            resolved_cid = self._target_cid(target_dir, target_dir_path)
            if resolved_cid is None:
                self._remember_upload_error(
                    RuntimeError("目标目录不可用或无法解析 CID"),
                    local_path=local_path,
                    target_path=target_path,
                    task_id=task_id,
                    stage=stage,
                )
                return None
            if resolved_cid != target_cid:
                self._finish_upload(task_id, target_cid)
                target_cid = resolved_cid
            progress_callback(9)
            state_key = self._state_key(local_path, target_path, file_size, file_sha1)
            session = self._load_state(state_key) or {}
            resumed_with_parts = False
            if session:
                if driver == "auto" and session.get("resolved_driver") in ("cookie", "open"):
                    driver = session["resolved_driver"]
                saved_part_size = session.get("part_size")
                try:
                    stage = "upload/resume"
                    session = upload_api(
                        self._client.upload_resume, self._upload_payload(session), retryable=True, upload_path=upload_path
                    )
                    if not (
                        session.get("upload_id") or session.get("completed") is True or session.get("reused")
                    ):
                        raise RuntimeError("Flowpan 未返回有效的上传恢复结果，已保留断点")
                    if not session.get("part_size") and saved_part_size:
                        session["part_size"] = saved_part_size
                    resumed_with_parts = isinstance(session.get("parts"), list) and isinstance(
                        session.get("uploaded"), int
                    )
                    logger.info(f"【Flowpan存储】恢复断点上传: {target_name} task={task_id}")
                except FlowpanAPIError as error:
                    if not self._requires_upload_restart(error):
                        raise
                    self._drop_state(state_key)
                    logger.warning(f"【Flowpan存储】断点会话已失效，重新初始化: {target_name} task={task_id}")
                    session = {}
            if not session:
                stage = "upload/init"
                init = {
                    "name": target_name, "size": file_size, "sha1": file_sha1,
                    "preid": file_preid, "target_cid": target_cid,
                }
                session = upload_api(self._client.upload_init, init, upload_path=upload_path)
                if session.get("requires_sign"):
                    stage = "proof"
                    logger.info(f"【Flowpan存储】计算 115 秒传二次校验: {target_name} task={task_id}")
                    sign_val = self._sha1_range(
                        local_path,
                        int(session.get("range_start") or 0),
                        int(session.get("range_end") or 0),
                    )
                    stage = "upload/init"
                    session = upload_api(
                        self._client.upload_init,
                        {**init, "sign_key": session.get("sign_key"), "sign_val": sign_val},
                        upload_path=upload_path,
                    )

            completed = session.get("completed") is True
            if completed or session.get("reused"):
                self._drop_state(state_key)
                self._clear_list_cache()
                self._last_upload_error = {}
                if completed:
                    logger.info(f"【Flowpan存储】{target_name} 已核对上传完成 task={task_id}")
                else:
                    logger.info(f"【Flowpan存储】{target_name} 秒传成功 task={task_id}")
                uploaded_item = self._file_item_from_session(target_path, target_name, file_size, session)
                return uploaded_item

            if not session.get("upload_id"):
                session["part_size"] = self._part_size
                stage = "upload/start"
                session = upload_api(self._client.upload_start, session, upload_path=upload_path)
            elif not resumed_with_parts:
                resumed_part_size = session.get("part_size")
                stage = "upload/list-parts"
                session = upload_api(self._client.upload_list_parts, session, retryable=True)
                if not session.get("part_size") and resumed_part_size:
                    session["part_size"] = resumed_part_size
            session = self._annotate_upload_state(
                session=session,
                local_path=local_path,
                target_path=target_path,
                state_key=state_key,
            )
            session["resolved_driver"] = driver
            upload_id = session.get("upload_id")
            if upload_id:
                self._save_state(state_key, session)
            progress_callback(10)
            if not upload_id:
                logger.error(f"【Flowpan存储】初始化分片失败: {target_name} task={task_id}")
                self._remember_upload_error(
                    RuntimeError("初始化分片失败，Flowpan 未返回 upload_id"),
                    local_path=local_path,
                    target_path=target_path,
                    task_id=task_id,
                    stage=stage,
                )
                return None

            part_size = int(session.get("part_size") or self._part_size)
            existing_parts = {
                int(part.get("part_number")): part
                for part in (session.get("parts") or [])
                if part.get("part_number") and part.get("etag")
            }
            parts: List[Dict[str, Any]] = [
                {
                    "part_number": int(part["part_number"]),
                    "etag": str(part["etag"]),
                    "size": int(part.get("size") or 0),
                }
                for part in existing_parts.values()
            ]
            total_parts = int(math.ceil(file_size / part_size))
            uploaded = sum(int(part.get("size") or 0) for part in parts)
            if uploaded:
                progress_callback(self._upload_progress(uploaded, file_size))

            with local_path.open("rb") as fileobj:
                for part_number in range(1, total_parts + 1):
                    check_cancelled()
                    offset = (part_number - 1) * part_size
                    chunk_size = min(part_size, file_size - offset)
                    if part_number in existing_parts:
                        continue
                    fileobj.seek(offset)
                    chunk = fileobj.read(chunk_size)
                    if part_number == 1 or part_number == total_parts or part_number % 10 == 0:
                        logger.info(
                            f"【Flowpan存储】上传分片 {part_number}/{total_parts}: {target_name} task={task_id}"
                        )
                    stage = "upload/part-url"
                    signed = upload_api(
                        self._client.upload_part_url, self._upload_payload(session), part_number, retryable=True
                    )
                    stage = "oss/put"
                    etag = self._put_upload_part(signed, chunk, part_number, cancel_check=check_cancelled)
                    parts.append(
                        {
                            "part_number": part_number,
                            "etag": etag,
                            "size": chunk_size,
                        }
                    )
                    session["parts"] = sorted(parts, key=lambda p: p["part_number"])
                    session["uploaded"] = uploaded + chunk_size
                    session = self._annotate_upload_state(
                        session=session,
                        local_path=local_path,
                        target_path=target_path,
                        state_key=state_key,
                    )
                    self._save_state(state_key, session)
                    uploaded += chunk_size
                    progress_callback(self._upload_progress(uploaded, file_size))

            try:
                stage = "upload/complete"
                session = upload_api(
                    self._client.upload_complete,
                    self._upload_payload(session),
                    sorted(parts, key=lambda p: p["part_number"]),
                    upload_path=upload_path,
                )
            except FlowpanAPIError as error:
                if self._requires_upload_restart(error):
                    self._drop_state(state_key)
                    logger.warning(
                        f"【Flowpan存储】断点会话已失效，已清理状态等待重新初始化: {target_name} task={task_id}"
                    )
                raise
            self._drop_state(state_key)
            self._clear_list_cache()
            self._last_upload_error = {}
            elapsed = time.monotonic() - started_at
            logger.info(
                f"【Flowpan存储】{target_name} 上传完成 task={task_id} "
                f"bytes={file_size} elapsed={elapsed:.2f}s"
            )
            uploaded_item = self._file_item_from_session(target_path, target_name, file_size, session)
            return uploaded_item
        except CancelledError as error:
            self._remember_upload_error(error, local_path, target_path, task_id=task_id, stage=stage)
            logger.info(f"【Flowpan存储】上传已取消: {local_path} task={task_id} stage={stage}")
            return None
        except Exception as error:
            classified = self._remember_upload_error(error, local_path, target_path, task_id=task_id, stage=stage)
            origin = traceback.extract_tb(error.__traceback__, limit=-1)[0]
            logger.error(
                f"【Flowpan存储】上传失败: {local_path} - "
                f"{classified['category']}：{classified['message']} "
                f"type={type(error).__name__} errno={getattr(error, 'errno', None)} "
                f"source={Path(origin.filename).name}:{origin.lineno}:{origin.name} task={task_id} stage={stage}"
            )
            return None
        finally:
            self._finish_upload(task_id, target_cid)
            self._client.end_operation(success=uploaded_item is not None)
            if uploaded_item is not None:
                runtime_stop_state.consume_transfer_stop(progress_path)
            progress.end(value=100 if uploaded_item is not None else None)

    def get_folder(self, path: Path) -> Optional[FileItem]:
        folder_path = self._normalize_dir_path(Path(path).as_posix())
        cached = self._get_folder_cache(folder_path)
        if cached is not None:
            return cached
        try:
            data = self._api(self._client.ensure_dir, folder_path).result
            item = self._folder_item_from_data(folder_path, data)
            self._clear_list_cache()
            self._set_folder_cache(folder_path, item)
            return item
        except Exception as error:
            if self._is_already_exists_error(error):
                item = self._get_existing_folder_after_conflict(folder_path)
                if item is not None:
                    self._clear_list_cache()
                    self._set_folder_cache(folder_path, item)
                    return item
            logger.error(f"【Flowpan存储】创建目录失败 {folder_path}: {error}")
            return None

    def get_item(self, path: Path, fileitem: Optional[FileItem] = None) -> Optional[FileItem]:
        try:
            return self.resolve_item(path, fileitem)
        except Exception:
            return None

    def resolve_item(self, path: Path, fileitem: Optional[FileItem] = None) -> Optional[FileItem]:
        fallback = fileitem
        if fallback is None:
            fallback = FileItem(
                storage=self._disk_name,
                path=Path(path).as_posix(),
                type="file" if Path(path).suffix else None,
            )
        try:
            payload: Dict[str, Any] = {"path": Path(path).as_posix(), "storage": self._disk_name}
            if fileitem is not None:
                file_id = self._file_id(fileitem)
                if file_id is not None:
                    payload["cid"] = file_id
                item_type = str(getattr(fileitem, "type", "") or "").strip().lower()
                if item_type:
                    payload["type"] = item_type
            data = self._api(self._client.item, retryable=True, **payload).result
        except FlowpanAPIError as error:
            # Both 115 drivers report missing paths as 400, as they do for API failures.
            if str(error).startswith(("未找到目录：", "未找到目标：", "OpenAPI 未找到目标", "父路径不是目录")):
                return None
            raise
        item = self._file_item_from_data(data)
        if item is None:
            raise FlowpanAPIError("Flowpan 未返回有效的文件信息")
        return self._merge_file_detail(item, self._find_file_detail_from_cache(fallback), fallback)

    def list(self, fileitem: FileItem) -> List[FileItem]:
        if self._should_return_file_detail(fileitem):
            cached_item = self._find_file_detail_from_cache(fileitem)
            item = None
            if self._file_detail_needs_parent(cached_item):
                item = self.detail(fileitem)
            item = self._merge_file_detail(item, cached_item, fileitem)
            if item is not None and getattr(item, "type", "") != "dir":
                return [item]
            if str(getattr(fileitem, "type", "") or "").lower() == "file":
                return [fileitem]
        try:
            return self.list_directory(fileitem)
        except Exception as error:
            logger.warning(f"【Flowpan存储】浏览目录失败 {getattr(fileitem, 'path', '/')}: {error}")
            return []

    def _read_directory(self, fileitem: FileItem) -> List[FileItem]:
        payload = {
            "path": getattr(fileitem, "path", "/") or "/",
            "storage": self._disk_name,
        }
        file_id = self._file_id(fileitem)
        if file_id is not None:
            payload["cid"] = file_id
        data = self._api(self._client.list_dir, retryable=True, **payload).result
        # Both drivers return an array for dir/list and a page for search.
        rows = data if isinstance(data, list) else data.get("items")
        if not isinstance(rows, list):
            raise FlowpanAPIError("Flowpan 未返回有效的目录列表")
        return [
            item
            for item in (self._file_item_from_data(raw) for raw in rows)
            if item is not None
        ]

    def search(
        self,
        keyword: str,
        cid: int = 0,
        offset: int = 0,
        limit: int = 100,
    ) -> Dict[str, Any]:
        keyword = str(keyword or "").strip()
        payload = {
            "keyword": keyword,
            "cid": max(int(cid or 0), 0),
            "offset": max(int(offset or 0), 0),
            "limit": max(1, min(int(limit or 100), 200)),
            "storage": self._disk_name,
        }
        data = self._api(self._client.search, retryable=True, **payload).result
        items = [
            item
            for item in (self._file_item_from_data(raw) for raw in data.get("items") or [])
            if item is not None
        ]
        return {
            "keyword": keyword,
            "cid": payload["cid"],
            "offset": int(data.get("offset") or payload["offset"]),
            "limit": int(data.get("limit") or payload["limit"]),
            "total": int(data.get("total") or len(items)),
            "items": items,
        }

    def delete_many(self, fileitems: List[FileItem]) -> bool:
        file_ids = self._file_ids(fileitems)
        if not file_ids:
            return False
        try:
            self._api(self._client.delete, file_ids)
            self._clear_all_cache()
            return True
        except Exception as error:
            logger.error(f"【Flowpan存储】删除失败 ids={file_ids}: {error}")
            return False

    def rename(self, fileitem: FileItem, name: str) -> bool:
        file_id = self._file_id(fileitem)
        name = (name or "").strip()
        if not file_id or not name:
            return False
        try:
            self._api(self._client.rename, file_id, name)
            self._clear_all_cache()
            return True
        except Exception as error:
            logger.error(f"【Flowpan存储】重命名失败 {getattr(fileitem, 'path', '')}: {error}")
            return False

    def probe_connection(self) -> Dict[str, Any]:
        """
        探测 Flowpan / 115 存储桥连通性与鉴权状态。
        """
        response = self._api(self._client.usage, retryable=True)
        return {**response.result, "backend": self._storage_backend, "driver": response.driver}

    def upload_state_stats(self) -> Dict[str, Any]:
        """
        返回当前上传断点状态统计。
        """
        entries = self._upload_state_entries()
        current = [item for item in entries if item.get("backend") in ("", self._storage_backend)]
        current.sort(key=lambda item: int(item.get("updated_at") or 0), reverse=True)
        total_size = sum(int(item.get("size") or 0) for item in current)
        total_uploaded = sum(int(item.get("uploaded") or 0) for item in current)
        return {
            "backend": self._storage_backend,
            "state_dir": self._state_dir.as_posix(),
            "entry_count": len(current),
            "all_entry_count": len(entries),
            "uploaded": total_uploaded,
            "size": total_size,
            "entries": current,
            "last_error": dict(self._last_upload_error),
        }

    def clear_upload_states(self, current_backend_only: bool = True) -> int:
        """
        清理上传断点状态文件。
        """
        removed = 0
        for entry in self._upload_state_entries():
            if current_backend_only and entry.get("backend") not in ("", self._storage_backend):
                continue
            state_file = Path(str(entry.get("file") or ""))
            if not state_file.exists():
                continue
            try:
                state_file.unlink()
                removed += 1
            except Exception as error:
                logger.warning(f"【Flowpan存储】清理断点状态失败 {state_file}: {error}")
        return removed

    def cleanup_expired_upload_states(self, current_backend_only: bool = True) -> int:
        """清理超过保留期且属于当前链路的断点状态。"""
        if self._upload_state_ttl <= 0:
            return 0
        cutoff = int(time.time()) - self._upload_state_ttl
        removed = 0
        for entry in self._upload_state_entries():
            if current_backend_only and entry.get("backend") not in ("", self._storage_backend):
                continue
            updated_at = int(entry.get("updated_at") or 0)
            if not updated_at or updated_at >= cutoff:
                continue
            state_file = Path(str(entry.get("file") or ""))
            if not state_file.exists():
                continue
            try:
                state_file.unlink()
                removed += 1
            except Exception as error:
                logger.warning(f"【Flowpan存储】清理过期断点失败 {state_file}: {error}")
        return removed

    def _copy_or_move(
        self,
        fileitem: FileItem,
        target_dir: Path,
        new_name: Optional[str],
        action: str,
    ) -> bool:
        file_id = self._file_id(fileitem)
        if not file_id:
            return False
        target_dir_path = self._normalize_dir_path(Path(target_dir).as_posix())
        target_name = (new_name or getattr(fileitem, "name", "") or Path(getattr(fileitem, "path", "")).name).strip()
        if not target_name:
            return False
        try:
            target_cid = self._target_cid_for_path(target_dir_path)
            if target_cid is None:
                return False
            self._transfer_ids(action, [file_id], target_cid)
            current_name = (getattr(fileitem, "name", "") or Path(getattr(fileitem, "path", "")).name).strip()
            requested_name = (new_name or "").strip()
            if requested_name and requested_name != current_name:
                if action == "move":
                    return self.rename(fileitem, requested_name)
                target_item = self.get_item(Path(posixpath.join(target_dir_path.rstrip("/") or "/", current_name)))
                if target_item is not None:
                    return self.rename(target_item, requested_name)
                return False
            return True
        except Exception as error:
            logger.error(f"【Flowpan存储】{self.transtype.get(action, action)}失败 {getattr(fileitem, 'path', '')}: {error}")
            return False

    def _copy_or_move_many(
        self,
        fileitems: List[FileItem],
        target_dir: Path,
        action: str,
    ) -> bool:
        file_ids = self._file_ids(fileitems)
        if not file_ids:
            return False
        target_dir_path = self._normalize_dir_path(Path(target_dir).as_posix())
        try:
            target_cid = self._target_cid_for_path(target_dir_path)
            if target_cid is None:
                return False
            self._transfer_ids(action, file_ids, target_cid)
            return True
        except Exception as error:
            logger.error(f"【Flowpan存储】{self.transtype.get(action, action)}批量失败 ids={file_ids}: {error}")
            return False

    def _transfer_ids(self, action: str, file_ids: List[int], target_cid: int) -> None:
        if action == "move":
            # Only the explicit Cookie route guarantees conflict-check support.
            if self._storage_backend == "cookie":
                self._api(self._client.move_check_conflict, file_ids, target_cid, retryable=True)
            self._api(self._client.move, file_ids, target_cid)
        else:
            self._api(self._client.copy, file_ids, target_cid)
        self._clear_all_cache()

    @staticmethod
    def _upload_payload(session: Dict[str, Any]) -> Dict[str, Any]:
        # Keep local paths and checkpoint metadata off the wire. Parts are
        # authoritative on the server and sent separately only for completion.
        local_keys = {
            "parts", "created_at", "updated_at", "state_key", "storage_backend",
            "resolved_driver", "local_path", "target_path", "target_name",
        }
        return {key: value for key, value in session.items() if key not in local_keys}

    def _api(
        self,
        method: Callable[..., StorageResponse],
        *args: Any,
        retryable: bool = False,
        cancel_check: Optional[Callable[[], None]] = None,
        **kwargs: Any,
    ) -> StorageResponse:
        delays = FLOWPAN_API_RETRY_DELAYS if retryable else (0.0,)
        for attempt, delay in enumerate(delays, start=1):
            if delay:
                time.sleep(delay)
            if cancel_check:
                cancel_check()
            try:
                response = method(*args, **kwargs)
                if not isinstance(response.result, (dict, list)):
                    raise FlowpanAPIError("Flowpan 未返回有效的存储结果")
                return response
            except Flowpan115Error as exc:
                # The SDK keeps structured API errors in the raw JSON body.
                try:
                    body = json.loads(exc.body)
                except ValueError:
                    body = {}
                if not isinstance(body, dict):
                    body = {}
                details = body.get("data")
                if not isinstance(details, dict):
                    details = {}
                message = str(body.get("msg") or exc)
                error = FlowpanAPIError(message, str(details.get("error_code") or ""))
                if self._should_clear_cache(exc.status_code, exc.code, message):
                    self._clear_all_cache()
                retry = details.get("retryable")
                if not isinstance(retry, bool):
                    retry = (
                        self._should_retry_status(exc.status_code)
                        or self._should_retry_status(exc.code)
                        or (not exc.status_code and isinstance(exc.__cause__, OSError))
                    )
                if not retry or attempt >= len(delays):
                    raise error from exc
                self._log_retry("api", getattr(method, "__name__", "storage"), attempt, message)
            except (TimeoutError, ConnectionError, IncompleteRead) as exc:
                if self._should_clear_cache(0, 0, str(exc)):
                    self._clear_all_cache()
                if attempt >= len(delays):
                    raise
                self._log_retry("api", getattr(method, "__name__", "storage"), attempt, str(exc))
        raise RuntimeError("Flowpan request failed")

    def _put_upload_part(
        self, signed: Dict[str, Any], chunk: bytes, part_number: int,
        cancel_check: Optional[Callable[[], None]] = None,
    ) -> str:
        url = str(signed.get("url") or "")
        if not url:
            raise RuntimeError(f"part {part_number} missing upload url")
        headers = {
            key: value for key, value in (signed.get("headers") or {}).items()
            if key.lower() != "x-flowpan-upload-path"
        }
        last_error: Optional[Exception] = None
        for attempt, delay in enumerate(FLOWPAN_PART_RETRY_DELAYS, start=1):
            if delay > 0:
                time.sleep(delay)
            if cancel_check:
                cancel_check()
            response = None
            try:
                response = requests.put(url, data=chunk, headers=headers, timeout=300)
                status_code = int(response.status_code or 0)
                if 200 <= status_code < 300:
                    etag = response.headers.get("ETag")
                    if not etag:
                        raise RuntimeError(f"part {part_number} missing ETag")
                    return etag
                response_text = response.text[:200]
                if self._should_retry_status(status_code) and attempt < len(FLOWPAN_PART_RETRY_DELAYS):
                    self._log_retry("part", str(part_number), attempt, f"HTTP {status_code}")
                    continue
                raise RuntimeError(f"part {part_number} HTTP {status_code}: {response_text}")
            except FLOWPAN_RETRY_EXCEPTIONS + (OSError,) as error:
                if not isinstance(error, FLOWPAN_RETRY_EXCEPTIONS) and error.errno not in (
                    errno.EAGAIN, errno.EWOULDBLOCK
                ):
                    raise
                last_error = error
                if attempt < len(FLOWPAN_PART_RETRY_DELAYS):
                    self._log_retry("part", str(part_number), attempt, str(error))
                    continue
                raise
            finally:
                if response is not None:
                    response.close()
        if last_error is not None:
            raise last_error
        raise RuntimeError(f"part {part_number} upload failed")

    @staticmethod
    def _should_retry_status(status_code: int) -> bool:
        return int(status_code or 0) in FLOWPAN_RETRY_STATUS_CODES

    @staticmethod
    def _should_clear_cache(status_code: int, api_code: int, message: str) -> bool:
        if int(status_code or 0) in {401, 403}:
            return True
        if int(api_code or 0) in {40140117, 40140137}:
            return True
        text = str(message or "").lower()
        return "context canceled" in text or "refresh_token" in text

    @staticmethod
    def _int_value(value: Any) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _log_retry(kind: str, target: str, attempt: int, reason: str) -> None:
        logger.warning(
            "【Flowpan存储】%s retry attempt=%d target=%s reason=%s",
            kind,
            attempt + 1,
            target,
            reason,
        )

    def _get_existing_folder_after_conflict(self, folder_path: str) -> Optional[FileItem]:
        for delay in FLOWPAN_EXISTS_FALLBACK_DELAYS:
            if delay > 0:
                time.sleep(delay)
            item = self.get_item(Path(folder_path))
            if item is not None and getattr(item, "type", "") == "dir":
                return item
        return None

    def _folder_item_from_data(self, folder_path: str, data: Dict[str, Any]) -> FileItem:
        return FileItem(
            storage=self._disk_name,
            fileid=str(data.get("cid") or data.get("id") or data.get("file_id") or 0),
            path=self._ensure_trailing_slash(data.get("path") or folder_path),
            name="/" if folder_path == "/" else posixpath.basename(folder_path.rstrip("/")),
            basename="/" if folder_path == "/" else posixpath.basename(folder_path.rstrip("/")),
            type="dir",
        )

    @staticmethod
    def _is_already_exists_error(error: Exception) -> bool:
        text = str(error or "").lower()
        return "20004" in text or "already exists" in text or "已存在" in text

    def _target_cid(self, target_dir: FileItem, target_dir_path: str) -> Optional[int]:
        target_dir_path = self._normalize_dir_path(target_dir_path)
        try:
            if getattr(target_dir, "fileid", None) not in (None, ""):
                parsed = int(target_dir.fileid)
                if parsed > 0 or target_dir_path == "/":
                    return parsed
        except Exception:
            pass
        return self._target_cid_for_path(target_dir_path)

    def _target_cid_for_path(self, target_dir_path: str) -> Optional[int]:
        target_dir_path = self._normalize_dir_path(target_dir_path)
        if target_dir_path == "/":
            return 0
        return self._file_id(self.get_folder(Path(target_dir_path)))

    @staticmethod
    def _file_id(fileitem: FileItem) -> Optional[int]:
        try:
            value = getattr(fileitem, "fileid", None)
            if value not in (None, ""):
                parsed = int(value)
                return parsed if parsed > 0 else None
        except Exception:
            return None
        return None

    def _file_ids(self, fileitems: List[FileItem]) -> List[int]:
        file_ids: List[int] = []
        seen: set[int] = set()
        for fileitem in fileitems or []:
            file_id = self._file_id(fileitem)
            if not file_id or file_id in seen:
                continue
            seen.add(file_id)
            file_ids.append(file_id)
        return file_ids

    @staticmethod
    def _should_return_file_detail(fileitem: FileItem) -> bool:
        item_type = str(getattr(fileitem, "type", "") or "").lower()
        if item_type == "file":
            return True
        if item_type == "dir":
            return False
        if getattr(fileitem, "extension", None):
            return True
        item_path = str(getattr(fileitem, "path", "") or "")
        return bool(item_path and not item_path.endswith("/") and Path(item_path).suffix)

    def _find_file_detail_from_cache(self, fileitem: FileItem) -> Optional[FileItem]:
        item_path = str(getattr(fileitem, "path", "") or "").replace("\\", "/")
        if not item_path or item_path.endswith("/"):
            return None
        target_name = str(getattr(fileitem, "name", "") or posixpath.basename(item_path))
        target_id = str(getattr(fileitem, "fileid", "") or "")
        now = time.time()
        expired_keys: List[str] = []
        with self._list_cache_lock:
            for key, cached in self._list_cache.items():
                cached_at, items = cached
                if self._list_cache_ttl <= 0 or now - cached_at >= self._list_cache_ttl:
                    expired_keys.append(key)
                    continue
                for item in items:
                    if getattr(item, "type", "") == "dir":
                        continue
                    if target_id and str(getattr(item, "fileid", "") or "") == target_id:
                        return item
                    if str(getattr(item, "path", "") or "").rstrip("/") == item_path.rstrip("/"):
                        return item
                    if target_name and getattr(item, "name", "") == target_name:
                        return item
            for key in expired_keys:
                self._list_cache.pop(key, None)
        return None

    @staticmethod
    def _file_detail_needs_parent(fileitem: Optional[FileItem]) -> bool:
        if fileitem is None:
            return True
        if getattr(fileitem, "type", "") == "dir":
            return False
        return FlowpanStorageAPI._missing_number(getattr(fileitem, "size", None)) or FlowpanStorageAPI._missing_number(
            getattr(fileitem, "modify_time", None)
        )

    @staticmethod
    def _missing_number(value: Any) -> bool:
        try:
            return int(value or 0) <= 0
        except (TypeError, ValueError):
            return True

    def _merge_file_detail(
        self,
        primary: Optional[FileItem],
        parent: Optional[FileItem],
        fallback: FileItem,
    ) -> Optional[FileItem]:
        item = primary or parent or fallback
        if item is None:
            return None
        sources = [source for source in (parent, primary, fallback) if source is not None and source is not item]
        for attr in ("fileid", "parent_fileid", "name", "path", "pickcode"):
            if getattr(item, attr, None):
                continue
            for source in sources:
                value = getattr(source, attr, None)
                if value:
                    setattr(item, attr, value)
                    break
        if not getattr(item, "basename", None) and getattr(item, "name", None):
            item.basename = Path(str(item.name)).stem
        if not getattr(item, "extension", None) and getattr(item, "name", None):
            item.extension = Path(str(item.name)).suffix[1:] or None
        if not getattr(item, "type", None):
            item.type = "file"
        for attr in ("size", "modify_time"):
            if not self._missing_number(getattr(item, attr, None)):
                continue
            for source in sources:
                value = getattr(source, attr, None)
                if not self._missing_number(value):
                    setattr(item, attr, value)
                    break
        return item

    @staticmethod
    def _normalize_storage_backend(value: str) -> str:
        value = str(value or "auto").strip().lower()
        return value if value in {"auto", "open", "cookie"} else "auto"

    @staticmethod
    def _sha1_file_pair(
        path: Path,
        progress_callback: Optional[Callable[[float], None]] = None,
        base: float = 0,
        span: float = 100,
    ) -> tuple[str, str]:
        full_digest = hashlib.sha1()
        prefix_digest = hashlib.sha1()
        total = path.stat().st_size
        done = 0
        prefix_limit = 128 * 1024 * 1024
        prefix_done = 0
        next_report = 16 * 1024 * 1024
        with path.open("rb") as fileobj:
            for chunk in iter(lambda: fileobj.read(1024 * 1024), b""):
                full_digest.update(chunk)
                if prefix_done < prefix_limit:
                    prefix_remaining = prefix_limit - prefix_done
                    prefix_chunk = chunk[:prefix_remaining]
                    if prefix_chunk:
                        prefix_digest.update(prefix_chunk)
                        prefix_done += len(prefix_chunk)
                done += len(chunk)
                if progress_callback and (done >= next_report or done >= total):
                    progress_callback(FlowpanStorageAPI._scaled_progress(done, total, base, span))
                    next_report = done + 16 * 1024 * 1024
        return full_digest.hexdigest().upper(), prefix_digest.hexdigest().upper()

    @staticmethod
    def _sha1_range(path: Path, start: int, end: int) -> str:
        if end < start:
            raise ValueError(f"invalid range {start}-{end}")
        digest = hashlib.sha1()
        with path.open("rb") as fileobj:
            fileobj.seek(start)
            remaining = end - start + 1
            while remaining > 0:
                chunk = fileobj.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                digest.update(chunk)
                remaining -= len(chunk)
        if remaining:
            raise IOError(f"range read incomplete, remaining={remaining}")
        return digest.hexdigest().upper()

    @staticmethod
    def _scaled_progress(done: int, total: int, base: float, span: float) -> float:
        if total <= 0:
            return base + span
        return min(base + span, base + (done * span / total))

    @staticmethod
    def _upload_progress(uploaded: int, total: int) -> float:
        return FlowpanStorageAPI._scaled_progress(uploaded, total, 10, 89)

    def _file_item_from_session(
        self,
        target_path: str,
        target_name: str,
        size: int,
        session: Dict[str, Any],
    ) -> FileItem:
        return FileItem(
            storage=self._disk_name,
            fileid=str(session.get("file_id") or ""),
            parent_fileid=str(session.get("target_cid") or ""),
            name=target_name,
            basename=Path(target_name).stem,
            extension=Path(target_name).suffix[1:] or None,
            type="file",
            path=target_path,
            size=size,
            pickcode=session.get("pickcode") or None,
        )

    def _file_item_from_data(self, data: Dict[str, Any]) -> Optional[FileItem]:
        if not data or data.get("file_id") in (None, ""):
            return None
        item_path = data.get("path") or "/"
        item_type = data.get("type") or "file"
        item_name = data.get("name") or (
            "/" if str(item_path).rstrip("/") == "" else posixpath.basename(str(item_path).rstrip("/"))
        )
        if item_type == "dir":
            item_path = self._ensure_trailing_slash(item_path)
        return FileItem(
            storage=self._disk_name,
            fileid=str(data["file_id"]),
            parent_fileid=str(data.get("parent_id") or ""),
            name=item_name,
            basename=Path(item_name).stem if item_type == "file" else item_name,
            extension=(Path(item_name).suffix[1:] or None) if item_type == "file" else None,
            type=item_type,
            path=item_path,
            size=data.get("size") if item_type == "file" else None,
            modify_time=self._int_value(
                data.get("modify_time")
                or data.get("update_time")
                or data.get("utime")
                or data.get("mtime")
                or data.get("time")
            ),
            pickcode=data.get("pickcode") or None,
        )

    def _annotate_upload_state(
        self,
        session: Dict[str, Any],
        local_path: Path,
        target_path: str,
        state_key: str,
    ) -> Dict[str, Any]:
        session = dict(session or {})
        now = int(time.time())
        session.setdefault("created_at", now)
        session["updated_at"] = now
        session["state_key"] = state_key
        session["storage_backend"] = self._storage_backend
        session["local_path"] = local_path.as_posix()
        session["target_path"] = target_path
        session["target_name"] = Path(target_path).name
        return session

    def _upload_state_entries(self) -> List[Dict[str, Any]]:
        if not self._state_dir.exists():
            return []
        entries: List[Dict[str, Any]] = []
        for state_file in sorted(self._state_dir.glob("*.json")):
            try:
                with state_file.open("r", encoding="utf-8") as fileobj:
                    data = json.load(fileobj)
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            parts = data.get("parts") or []
            uploaded = int(data.get("uploaded") or 0)
            if not uploaded:
                uploaded = sum(int(part.get("size") or 0) for part in parts if isinstance(part, dict))
            size = int(data.get("size") or 0)
            percent = round(uploaded * 100 / size, 1) if size > 0 else 0
            entries.append(
                {
                    "key": data.get("state_key") or state_file.stem,
                    "file": state_file.as_posix(),
                    "backend": str(data.get("storage_backend") or "").strip().lower(),
                    "name": data.get("target_name") or data.get("name") or "",
                    "local_path": data.get("local_path") or "",
                    "target_path": data.get("target_path") or data.get("target") or "",
                    "upload_id": data.get("upload_id") or "",
                    "size": size,
                    "uploaded": uploaded,
                    "percent": percent,
                    "part_size": int(data.get("part_size") or 0),
                    "part_count": len(parts),
                    "created_at": int(data.get("created_at") or 0),
                    "updated_at": int(data.get("updated_at") or 0),
                }
            )
        return entries

    def _state_key(self, local_path: Path, target_path: str, size: int, sha1: str) -> str:
        raw = f"{self._storage_backend}|{local_path.as_posix()}|{target_path}|{size}|{sha1}"
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()

    def _state_file(self, key: str) -> Path:
        return self._state_dir / f"{key}.json"

    def _load_state(self, key: str) -> Optional[Dict[str, Any]]:
        state_file = self._state_file(key)
        if not state_file.exists():
            return None
        try:
            with state_file.open("r", encoding="utf-8") as fileobj:
                data = json.load(fileobj)
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def _save_state(self, key: str, session: Dict[str, Any]) -> None:
        try:
            self._state_dir.mkdir(parents=True, exist_ok=True)
            tmp = self._state_file(key).with_suffix(".tmp")
            with tmp.open("w", encoding="utf-8") as fileobj:
                json.dump(session, fileobj, ensure_ascii=False)
            tmp.replace(self._state_file(key))
        except Exception as error:
            logger.warning(f"【Flowpan存储】保存断点状态失败: {error}")

    def _drop_state(self, key: str) -> None:
        try:
            self._state_file(key).unlink(missing_ok=True)
        except Exception:
            pass

    def _remember_upload_error(
        self,
        error: Exception,
        local_path: Path,
        target_path: str,
        task_id: str = "",
        stage: str = "",
    ) -> Dict[str, Any]:
        classified = self._classify_upload_error(error)
        classified.update(
            {
                "at": int(time.time()),
                "backend": self._storage_backend,
                "local_path": Path(local_path).as_posix(),
                "target_path": target_path,
                "task_id": task_id,
                "stage": stage,
            }
        )
        self._last_upload_error = classified
        return classified

    @staticmethod
    def _requires_upload_restart(error: "FlowpanAPIError") -> bool:
        if error.error_code:
            return error.error_code == "restart_required"
        message = str(error).strip()
        return (
            message == "upload bridge session expired or unknown; restart upload init"
            or message.startswith("restart_required:")
        )

    @staticmethod
    def _classify_upload_error(error: Exception) -> Dict[str, str]:
        raw = str(error or "").strip()
        lowered = raw.lower()
        if isinstance(error, CancelledError):
            category = "上传取消"
            message = raw
        elif isinstance(error, FlowpanAPIError) and FlowpanStorageAPI._requires_upload_restart(error):
            category = "断点会话失效"
            message = "115 OSS 分片会话或签名已失效，已清理断点状态，请重新上传。"
        elif "openapi access token" in lowered or "open" in lowered and "login" in lowered:
            category = "Open 未登录"
            message = "Flowpan OpenAPI 登录态不可用，请在 Flowpan-light 重新登录 Open。"
        elif "cookie" in lowered and ("未登录" in raw or "login" in lowered or "required" in lowered):
            category = "Cookie 未登录"
            message = "Flowpan Cookie 登录态不可用，请更新 115 Cookie。"
        elif "part " in lowered and "http" in lowered:
            category = "OSS 分片上传失败"
            message = raw
        elif "missing etag" in lowered:
            category = "OSS 分片响应异常"
            message = "115 OSS 已响应但缺少 ETag，无法安全完成分片上传。"
        elif "target cid" in lowered or "目标目录" in raw or "解析目标目录" in raw:
            category = "目标目录异常"
            message = "目标目录不可用或无法解析 CID，请重新选择上传目录。"
        elif "upload_id" in lowered or "初始化分片" in raw:
            category = "分片初始化失败"
            message = "Flowpan 未返回有效 upload_id，请检查当前链路上传初始化接口。"
        elif "sign" in lowered or "秒传" in raw:
            category = "秒传校验失败"
            message = raw
        elif "flowpan http" in lowered:
            category = "Flowpan 接口失败"
            message = raw
        else:
            category = "上传失败"
            message = raw or error.__class__.__name__
        return {"category": category, "message": message}


@dataclass
class _UploadTarget:
    driver: str
    last_activity: float
    upload_path: str = ""
    tasks: set[str] = field(default_factory=set)


class FlowpanAPIError(RuntimeError):
    def __init__(self, message: str, error_code: str = "") -> None:
        super().__init__(message)
        self.error_code = error_code
