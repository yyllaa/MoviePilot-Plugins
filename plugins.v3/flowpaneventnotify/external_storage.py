"""MoviePilot adapter for Flowpan's account-scoped external storage API."""

from __future__ import annotations

import hashlib
import posixpath
from concurrent.futures import CancelledError
from pathlib import Path
from typing import Optional

from app.runtime.progress import ProgressHelper
from app.runtime.stop import runtime_stop_state
from app.schemas import FileItem
from app.sdk.logging import logger

from .flowpan_storage import MoviePilotStorage
from .flowpan_storage_sdk import FlowpanStorageClient


class ExternalStorageAPI(MoviePilotStorage):
    def __init__(self, base_url: str, token: str, disk_name: str, provider: str,
                 account: str, list_cache_ttl: int):
        super().__init__(disk_name, provider, list_cache_ttl)
        self._client = FlowpanStorageClient(base_url, token, provider=provider, account=account,
                                            checkpoint_dir=self._data_dir / "checkpoints")

    def probe_connection(self) -> dict:
        caps = self._client.capabilities()
        result = {"driver": caps.get("driver") or self._storage_backend,
                  "user_name": caps.get("account"), "actions": caps["actions"]}
        if "usage" in caps["actions"]:
            space = self._client.space()
            if space.get("total") is not None and space.get("free") is not None:
                result.update(total=space["total"], available=space["free"])
                if space.get("used") is not None:
                    result["used"] = space["used"]
        return result

    def support_transtype(self) -> dict:
        actions = self._client.capabilities()["actions"]
        return {op: text for op, text in (("copy", "复制"), ("move", "移动")) if op in actions}

    @property
    def transtype(self):
        return self.support_transtype()

    def _require(self, action: str) -> None:
        if action not in self._client.capabilities()["actions"]:
            raise ValueError(f"{self._disk_name} 未开放 {action} 权限或网盘不支持该操作")

    @staticmethod
    def _file_id(item: FileItem) -> str:
        value = getattr(item, "fileid", None)
        return str(value) if value is not None else ""

    def _root(self) -> FileItem:
        root_id = self._client.capabilities()["root_id"]
        return FileItem(storage=self._disk_name, path="/", name="/", type="dir", fileid=str(root_id))

    def _item(self, row: dict, parent: str) -> FileItem:
        name = row["name"]
        if name in ("", ".", "..") or "/" in name or "\\" in name or not str(row.get("id") or ""):
            raise ValueError("网盘返回了无效的文件名或文件 ID")
        folder = row.get("is_dir", False)
        return FileItem(
            storage=self._disk_name, fileid=str(row["id"]),
            parent_fileid=str(row.get("parent_id") or ""),
            path=posixpath.join(parent, name) + ("/" if folder else ""),
            name=name, type="dir" if folder else "file",
            basename=name if folder else Path(name).stem,
            extension=None if folder else Path(name).suffix[1:] or None,
            size=row.get("size"), modify_time=row.get("modified"),
        )

    def get_item(self, path: Path, fileitem: Optional[FileItem] = None) -> Optional[FileItem]:
        normalized = self._normalize_dir_path(path.as_posix())
        if normalized == "/":
            return self._root()
        if self._file_id(fileitem):
            row = self._client.stat(self._file_id(fileitem))
            return self._item(row, posixpath.dirname(normalized))
        current = self._root()
        for part in normalized.strip("/").split("/"):
            if current.type != "dir":
                return None
            matches = [item for item in self.list(current) if item.name == part]
            if not matches:
                return None
            if len(matches) != 1:
                raise ValueError(f"目录存在同名文件，请指定文件 ID：{part}")
            current = matches[0]
        return current

    def _directory(self, item: FileItem) -> FileItem:
        if getattr(item, "path", None) == "/":
            return self._root()
        if not self._file_id(item):
            item = self.get_item(Path(item.path))
        if not item or getattr(item, "type", None) == "file":
            raise ValueError("目录不存在或不可用")
        return item

    def _pages(self, parent, keyword=""):
        """Follow opaque cursors even when an intermediate page has no matches."""
        cursor = ""
        offset = 0
        seen = set()
        while True:
            page = self._client.list(parent, offset=offset, cursor=cursor, keyword=keyword)
            rows = page.get("items") or []
            if not page.get("has_more"):
                yield rows, False
                return
            next_cursor = page.get("next_cursor") or ""
            if next_cursor:
                marker = ("cursor", next_cursor)
                offset = 0
            else:
                if cursor or not rows:
                    raise ValueError("网盘目录缺少下一页位置")
                marker = ("offset", rows[-1]["id"])
                offset += len(rows)
            if marker in seen:
                raise ValueError("网盘目录分页未推进")
            seen.add(marker)
            cursor = next_cursor
            yield rows, True

    def list(self, fileitem: FileItem) -> list[FileItem]:
        if getattr(fileitem, "type", None) == "file":
            return [fileitem]
        folder = self._directory(fileitem)
        cache_key = self._list_cache_key(folder)
        cached = self._get_list_cache(cache_key)
        if cached is not None:
            return cached
        items = []
        for rows, _ in self._pages(folder.fileid):
            items.extend(self._item(row, folder.path) for row in rows)
        self._set_list_cache(cache_key, items)
        return items

    def search(self, keyword: str, cid=None, offset: int = 0, limit: int = 100, *, path: str = "/") -> dict:
        self._require("search")
        parent = cid if cid is not None else self._root().fileid
        # MP offsets count matches, while a provider cursor may also skip non-matching files.
        items = []
        matched = 0
        total = -1
        for rows, has_more in self._pages(parent, keyword):
            start = max(0, offset - matched)
            for row in rows[start:start + limit - len(items)]:
                folder = posixpath.dirname((row.get("path") or "").rstrip("/")) or path
                items.append(self._item(row, folder))
            matched += len(rows)
            if not has_more:
                total = matched
            if len(items) >= limit:
                break
        return {"keyword": keyword, "cid": parent, "offset": offset, "limit": limit,
                "total": total, "items": items}

    def get_folder(self, path: Path) -> Optional[FileItem]:
        folder_path = self._normalize_dir_path(path.as_posix())
        if folder_path == "/":
            return self._root()
        cached = self._get_folder_cache(folder_path)
        if cached is not None:
            return cached
        if "dir/ensure" not in self._client.capabilities()["actions"]:
            existing = self.get_item(path)
            return existing if existing and existing.type == "dir" else None
        row = self._client.ensure_dir(folder_path.strip("/"))
        folder = self._item(row, posixpath.dirname(folder_path))
        self._clear_list_cache()
        self._set_folder_cache(folder_path, folder)
        return folder

    def _source_id(self, item: FileItem) -> str:
        source = self._file_id(item)
        if not source and getattr(item, "path", None):
            source = self._file_id(self.get_item(Path(item.path)))
        if not source or source == self._root().fileid:
            raise ValueError("请选择根目录下的文件或文件夹")
        return source

    def delete_many(self, fileitems: list[FileItem]) -> bool:
        self._require("delete")
        sources = dict.fromkeys(self._source_id(item) for item in fileitems)
        try:
            for source in sources:
                self._client.delete(source)
            return bool(sources)
        finally:
            self._clear_all_cache()

    def rename(self, fileitem: FileItem, name: str) -> bool:
        self._require("rename")
        self._client.rename(self._source_id(fileitem), name)
        self._clear_all_cache()
        return True

    def _copy_or_move_many(self, fileitems, target_dir, action) -> bool:
        self._require(action)
        sources = dict.fromkeys(self._source_id(item) for item in fileitems)
        if not sources:
            return False
        folder = self.get_folder(Path(target_dir))
        if not folder:
            return False
        operate = self._client.copy if action == "copy" else self._client.move
        try:
            for source in sources:
                operate(source, folder.fileid)
            return True
        finally:
            self._clear_all_cache()

    def _copy_or_move(self, fileitem, target_dir, new_name, action) -> bool:
        self._require(action)
        source = self._source_id(fileitem)
        rename = new_name and new_name != fileitem.name
        if rename:
            self._require("rename")
        folder = self.get_folder(Path(target_dir))
        if not folder:
            return False
        if action == "copy" and rename:
            fileitem = self._item(self._client.stat(source), "/")
            self._clear_list_cache()
            if any(item.name in (fileitem.name, new_name) for item in self.list(folder)):
                return False
        if action == "copy":
            self._client.copy(source, folder.fileid)
        else:
            self._client.move(source, folder.fileid)
        self._clear_all_cache()
        if not rename:
            return True
        if action == "copy":
            copies = [item for item in self.list(folder) if item.name == fileitem.name and item.fileid != source]
            return len(copies) == 1 and self.rename(copies[0], new_name)
        self._client.rename(source, new_name)
        return True

    def _download_detail(self, fileitem: FileItem) -> Optional[FileItem]:
        return fileitem if self._file_id(fileitem) else self.detail(fileitem)

    def _download_link(self, detail: FileItem):
        agent = "MoviePilot/3"
        link = self._client.download_link(detail.fileid, user_agent=agent)
        return link["url"], {"User-Agent": agent, **(link.get("headers") or {})}

    def upload(self, target_dir: FileItem, local_path: Path, new_name: Optional[str] = None) -> Optional[FileItem]:
        local_path = Path(local_path)
        progress_path = local_path.as_posix()
        progress = ProgressHelper(hashlib.md5(progress_path.encode("utf-8")).hexdigest())
        uploaded = None

        def update(sent, total):
            if runtime_stop_state.consume_transfer_stop(progress_path):
                raise CancelledError()
            percent = min(99, round(sent * 100 / max(total, 1), 2))
            progress.update(value=percent, text=f"{progress_path} 进度：{percent}%")

        try:
            progress.start()
            update(0, 1)
            self._require("upload/init")
            folder = self._directory(target_dir)
            row = self._client.upload(local_path, folder.fileid, name=new_name or local_path.name, progress=update)
            self._clear_list_cache()
            uploaded = self._item(row, folder.path)
            return uploaded
        except CancelledError:
            logger.info("【Flowpan存储】已取消上传 %s", progress_path)
        except Exception as error:
            logger.error("【Flowpan存储】上传失败 %s %s", progress_path, type(error).__name__)
        finally:
            progress.end(value=100 if uploaded else None)
        return None
