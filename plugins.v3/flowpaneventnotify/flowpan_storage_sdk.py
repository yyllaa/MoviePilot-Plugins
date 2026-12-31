"""Account-scoped Flowpan storage client for 139 and plugin providers."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

if __package__:
    from .flowpan115 import Flowpan115Error, RetryPolicy, _StorageGateway, _save_checkpoint, _validate_action
else:
    from flowpan115 import Flowpan115Error, RetryPolicy, _StorageGateway, _save_checkpoint, _validate_action


def _entry(row):
    object_id = (row.get("ref") or {}).get("object_id") or row.get("id")
    if not object_id:
        raise Flowpan115Error("网盘回执缺少文件 ID")
    return {**row, "id": str(object_id)}


def _blocks(stream, length):
    while length:
        chunk = stream.read(min(length, 1024 * 1024))
        if not chunk:
            raise OSError("上传期间本地文件长度发生变化")
        length -= len(chunk)
        yield chunk


class FlowpanStorageClient(_StorageGateway):
    def __init__(self, base_url, token, *, provider, account, timeout=60, checkpoint_dir=None,
                 enable_batch=True, client_name="MoviePilot"):
        provider = "p139" if provider == "139" else provider
        if provider in ("115", "p115"):
            raise ValueError("115 原生上传请使用 Flowpan115Client")
        for part in (provider, account):
            if not part or any(c.isspace() or c in "./\\?#" for c in part):
                raise ValueError("无效的网盘类型或账号 ID")
        base_url = base_url.rstrip("/")
        if not token.strip() or urlsplit(base_url).scheme not in ("http", "https"):
            raise ValueError("请填写 Flowpan 地址与账号的外部 API Token")
        self.provider = provider
        self.default_driver = "139" if provider == "p139" else provider
        prefix = "139" if provider == "p139" else "plugins/" + quote(provider, safe="")
        self.endpoint = f"{base_url}/api/v1/storage/{prefix}/{quote(account, safe='')}/"
        self.token = token.strip()
        self.timeout = timeout
        self.user_agent = "Flowpan-Storage/1.0"
        self.max_response_body = 8 * 1024 * 1024
        self.retry_policy = RetryPolicy()
        self._uploads = set()
        self._init_batch(enable_batch, client_name, checkpoint_dir)

    def call(self, action, payload=None, *, timeout=None, idempotency_key=""):
        endpoint = self.endpoint + _validate_action(action)
        body = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
        return self._post(endpoint, action, body, self.default_driver, timeout, idempotency_key=idempotency_key)

    def list(self, parent_id, offset=0, limit=200, cursor="", keyword=""):
        params = {"parent_id": str(parent_id), "limit": limit, "keyword": keyword}
        # The cursor already contains the provider's position, including skipped rows.
        if cursor:
            params["cursor"] = cursor
        else:
            params["offset"] = offset
        page = self.call("search" if keyword else "dir/list-page", params).result
        return {**page, "items": [_entry(row) for row in page.get("items") or []]}

    def stat(self, object_id):
        return _entry(self.call("item", {"id": str(object_id)}).result)

    def ensure_dir(self, path):
        root = self.capabilities()["root_id"]
        path = path.strip("/")
        if not path:
            return {"id": root, "is_dir": True, "name": "/", "parent_id": ""}
        with self._operation(counted=False):
            return _entry(self.call("dir/ensure", {"parent_id": root, "path": path}).result)

    def rename(self, object_id, name):
        with self._operation():
            return self.call("rename", {"id": str(object_id), "name": name}).result

    def move(self, object_id, parent_id):
        with self._operation():
            return self.call("move", {"id": str(object_id), "parent_id": str(parent_id)}).result

    def copy(self, object_id, parent_id):
        with self._operation():
            return self.call("copy", {"id": str(object_id), "parent_id": str(parent_id)}).result

    def delete(self, object_id):
        with self._operation():
            return self.call("delete", {"id": str(object_id)}).result

    def download_link(self, object_id, user_agent=""):
        data = self.call("download-url", {"id": str(object_id), "user_agent": user_agent}).result
        url = data.get("url") or data.get("URL")
        if not url:
            raise Flowpan115Error("网盘未返回下载地址")
        # Go's http.Header represents each value as an array.
        headers = {}
        for key, value in (data.get("headers") or data.get("Headers") or {}).items():
            if value:
                headers[key] = value[0] if isinstance(value, list) else value
        return {"url": url, "headers": headers}

    def download_url(self, object_id, user_agent=""):
        return self.download_link(object_id, user_agent)["url"]

    def space(self):
        return self.call("usage").result

    @contextmanager
    def _checkpoint(self, metadata):
        raw = json.dumps([self.endpoint, self.token, metadata], sort_keys=True)
        key = hashlib.sha256(raw.encode()).hexdigest()
        with self._lock:
            if key in self._uploads:
                raise Flowpan115Error("同一目标文件正在上传")
            self._uploads.add(key)
        try:
            path = self.checkpoint_dir / (key + ".json") if self.checkpoint_dir else None
            state = {}
            if path:
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                if path.exists():
                    state = json.loads(path.read_text(encoding="utf-8"))

            def save(**record):
                if not path:
                    return
                # Store the signed session and next part only, never upload URLs.
                _save_checkpoint(path, record)

            yield state, save
            if path:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    # A stale checkpoint can recover the same completion receipt.
                    pass
        finally:
            with self._lock:
                self._uploads.discard(key)

    def upload(self, local_path, parent_id, name="", progress=None):
        path = Path(local_path)
        with self._operation(), path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            size = info.st_size
            digest = hashlib.sha256()
            for block in _blocks(stream, size):
                digest.update(block)
            if os.fstat(stream.fileno()).st_mtime_ns != info.st_mtime_ns:
                raise OSError("哈希计算期间文件发生变化")
            metadata = {"parent_id": str(parent_id), "name": name or path.name,
                        "size": size, "sha256": digest.hexdigest()}
            with self._checkpoint(metadata) as (state, save):
                if self.provider == "p139":
                    return self._upload139(stream, metadata, state, save, progress)
                return self._upload_plugin(stream, metadata, state, save, progress)

    def _upload_plugin(self, stream, metadata, state, save, progress):
        session_id = state.get("session_id")
        if session_id:
            reply = self.call("upload/resume", {"session_id": session_id}).result
        else:
            reply = self.call("upload/init", metadata).result
            session_id = reply["session_id"]
            save(session_id=session_id)
        size, offset, part_size = metadata["size"], reply["offset"], reply["part_size"]
        if reply["size"] != size or not 0 <= offset <= size or not 0 < part_size <= 64 << 20:
            raise Flowpan115Error("分片会话与当前文件不匹配")
        stream.seek(offset)
        while offset < size:
            chunk = stream.read(min(part_size, size - offset))
            if not chunk:
                raise OSError("上传期间本地文件长度发生变化")
            query = urlencode({"session_id": session_id, "offset": offset})
            reply = self._post(self.endpoint + "upload/part?" + query, "upload/part", chunk,
                               self.default_driver, part_sha256=hashlib.sha256(chunk).hexdigest()).result
            if reply["offset"] != offset + len(chunk):
                raise Flowpan115Error("分片接收进度与本地偏移不一致")
            offset = reply["offset"]
            if progress:
                progress(offset, size)
        if not reply.get("completed"):
            # The host uploads the staged file through the plugin during complete.
            reply = self.call("upload/complete", {"session_id": session_id}, timeout=max(3600, self.timeout)).result
        if not reply.get("completed") or not reply.get("entry"):
            raise Flowpan115Error("插件网盘尚未确认文件落位")
        return _entry(reply["entry"])

    @contextmanager
    def _lease139(self, session):
        stop = threading.Event()

        def renew():
            while not stop.wait(60):
                try:
                    self.call("upload/heartbeat", {"session": session}, timeout=5)
                except (Flowpan115Error, OSError) as exc:
                    self.last_batch_error = str(exc)

        pulse = threading.Thread(target=renew, daemon=True)
        pulse.start()
        try:
            yield
        finally:
            stop.set()

    def _upload139(self, stream, metadata, state, save, progress):
        size = metadata["size"]
        part_size = (512 if size > 30 << 30 else 100) << 20
        count = max(1, (size + part_size - 1) // part_size)
        number = state.get("next_part", 1)
        session = state.get("session")
        if session:
            if session["state"]["sha256"] != metadata["sha256"] or not 1 <= number <= count + 1:
                raise Flowpan115Error("移动云盘断点与文件不匹配")
            parts = {}
        else:
            reply = self.call("upload/init", metadata).result
            session = reply["session"]
            parts = {part["partNumber"]: part["uploadUrl"] for part in reply.get("parts") or []}
            save(session=session, next_part=number)
        if not session["state"].get("complete"):
            with self._lease139(session):
                while number <= count:
                    start = (number - 1) * part_size
                    length = min(part_size, size - start)
                    for attempt in range(3):
                        if number not in parts:
                            reply = self.call("upload/part-url", {"session": session, "part_number": number}).result
                            parts = {p["partNumber"]: p["uploadUrl"] for p in reply.get("parts") or []}
                        url = parts.pop(number, "")
                        if urlsplit(url).scheme not in ("http", "https"):
                            raise Flowpan115Error("移动云盘未返回对应分片地址")
                        stream.seek(start)
                        try:
                            self._put139(url, stream, length)
                            break
                        except (OSError, Flowpan115Error):
                            if attempt == 2:
                                raise
                            time.sleep(0.5 * (attempt + 1))
                    number += 1
                    save(session=session, next_part=number)
                    if progress:
                        progress(start + length, size)
            reply = self.call("upload/complete", {"session": session}).result
            session = reply["session"]
        entry = session["state"]
        if not entry.get("complete") or not entry.get("file_id"):
            raise Flowpan115Error("移动云盘未确认上传完成")
        return {"id": entry["file_id"], "name": entry["name"], "size": entry["size"],
                "parent_id": session["parent_id"], "is_dir": False}

    def _put139(self, url, stream, length):
        # Upload directly with the provider's signed URL; no gateway token.
        request = urllib.request.Request(url, method="PUT", data=_blocks(stream, length), headers={
            "Content-Length": str(length), "Content-Type": "application/octet-stream",
            "Origin": "https://yun.139.com", "Referer": "https://yun.139.com/",
        })
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                if not 200 <= response.status < 300:
                    raise Flowpan115Error(f"移动云盘分片上传失败 HTTP {response.status}")
        except urllib.error.HTTPError as exc:
            raise Flowpan115Error(f"移动云盘分片上传失败 HTTP {exc.code}") from None
