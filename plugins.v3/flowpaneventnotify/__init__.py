import time
from pathlib import Path
from time import monotonic
from typing import Any, Dict, List, Optional, Tuple, Type
from urllib.parse import urlsplit

from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger
from app.sdk.services import StorageHelper
from app.sdk.plugin import _PluginBase
from app.schemas import FileItem, StorageOperSelectionEventData, StorageUsage
from app.schemas.types import ChainEventType

from .agent_tools import (
    FlowpanStorageCheckTool,
    FlowpanStorageFolderTool,
    FlowpanStorageItemTool,
    FlowpanStorageListTool,
    FlowpanStorageManageTool,
    FlowpanStorageSearchTool,
    FlowpanStorageUsageTool,
)
from .flowpan_storage import FlowpanStorageAPI


DEFAULT_STORAGE_NAME = "Flowpan-115"
DEFAULT_STORAGE_BACKEND = "auto"
DEFAULT_STORAGE_CACHE_TTL_SECONDS = 300
DEFAULT_UPLOAD_STATE_TTL_SECONDS = 7 * 86400
DRIVERS = {"auto": "自动", "cookie": "Cookie", "open": "OpenAPI"}


class FlowpanEventNotify(_PluginBase):
    """保留插件 ID 以便从原版本直接升级。"""

    plugin_name = "Flowpan 115 存储"
    plugin_desc = "通过 Flowpan 115 SDK 接入网盘，支持文件管理、分片上传、断点续传和智能助手。"
    plugin_icon = "https://raw.githubusercontent.com/jxxghp/MoviePilot-Frontend/main/public/plugin.png"
    plugin_version = "3.1.0"
    plugin_author = "yyllaa"
    author_url = "https://github.com/yyllaa"
    plugin_config_prefix = "flowpaneventnotify_"
    plugin_order = 99
    auth_level = 1

    def __init__(self) -> None:
        super().__init__()
        self._enabled = False
        self._flowpan_url = ""
        self._storage_name = DEFAULT_STORAGE_NAME
        self._storage_backend = DEFAULT_STORAGE_BACKEND
        self._storage_cache_ttl_seconds = DEFAULT_STORAGE_CACHE_TTL_SECONDS
        self._storage_api: Optional[FlowpanStorageAPI] = None
        self._last_connection_test: Optional[Dict[str, Any]] = None
        self._setup_message = ""

    def init_plugin(self, config: Optional[Dict[str, Any]] = None) -> None:
        self.stop_service()
        saved = config or {}
        self._flowpan_url = self._project_url(str(saved.get("flowpan_url") or ""))
        token = str(saved.get("external_api_token") or "").strip()
        self._enabled = bool(saved.get("enabled", False))
        self._storage_name = str(saved.get("storage_name") or "").strip() or DEFAULT_STORAGE_NAME
        backend = str(saved.get("storage_backend") or "").strip().lower()
        self._storage_backend = backend if backend in DRIVERS else DEFAULT_STORAGE_BACKEND
        part_size = self._bounded_int(saved.get("storage_part_size_mb"), 10, 5, 128)
        self._storage_cache_ttl_seconds = self._bounded_int(
            saved.get("storage_cache_ttl_seconds"), DEFAULT_STORAGE_CACHE_TTL_SECONDS, 0, 86400
        )
        state_ttl = self._bounded_int(
            saved.get("upload_state_ttl_seconds"), DEFAULT_UPLOAD_STATE_TTL_SECONDS, 0, 30 * 86400
        )
        normalized = {
            "enabled": self._enabled,
            "flowpan_url": self._flowpan_url,
            "external_api_token": token,
            "storage_name": self._storage_name,
            "storage_backend": self._storage_backend,
            "storage_part_size_mb": part_size,
            "storage_cache_ttl_seconds": self._storage_cache_ttl_seconds,
            "upload_state_ttl_seconds": state_ttl,
        }
        if saved and normalized != saved:
            self.update_config(normalized)
        if not self._enabled:
            self._setup_message = "请先启用插件"
            return
        if not self._flowpan_url or not token:
            self._setup_message = "请填写 Flowpan 项目地址和 115 账号的外部 API Token"
            return
        try:
            helper = StorageHelper()
            current = next((item for item in helper.get_storagies() if item.type == self._storage_name), None)
            conf = {
                "enabled": True, "driver": "flowpan_115_sdk", "display_name": self._storage_name,
                "flowpan_url": self._flowpan_url, "storage_backend": self._storage_backend,
                "part_size_mb": part_size, "plugin_version": self.plugin_version,
            }
            if current is not None:
                previous = current.config or {}
                if previous.get("driver") not in {"flowpan_115_bridge", "flowpan_115_sdk"}:
                    self._setup_message = "已有其他存储使用此名称，请更换 MP 存储名称"
                    return
                if previous != conf:
                    helper.set_storage(current.id or self._storage_name, conf)
            else:
                helper.add_storage(storage=self._storage_name, name=self._storage_name, conf=conf)
            self._storage_api = FlowpanStorageAPI(
                flowpan_url=self._flowpan_url,
                token=token,
                disk_name=self._storage_name,
                storage_backend=self._storage_backend,
                part_size_mb=part_size,
                list_cache_ttl=self._storage_cache_ttl_seconds,
                upload_state_ttl_seconds=state_ttl,
            )
            self._setup_message = ""
            removed = self._storage_api.cleanup_expired_upload_states()
            if removed:
                logger.info("【Flowpan 115 存储】自动清理过期上传断点 %d 条", removed)
        except Exception as error:
            self._storage_api = None
            self._setup_message = "存储初始化失败，请检查插件日志"
            logger.error("【Flowpan 115 存储】初始化失败 %s", type(error).__name__)

    def stop_service(self) -> None:
        self._enabled = False
        self._storage_api = None
        self._last_connection_test = None
        self._setup_message = ""

    def get_state(self) -> bool:
        return self._enabled

    @staticmethod
    def _project_url(raw_url: str) -> str:
        try:
            parsed = urlsplit(raw_url.strip())
            if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                    or parsed.username is not None or parsed.password is not None
                    or parsed.port == 0):
                return ""
        except ValueError:
            return ""
        return parsed._replace(path=parsed.path.rstrip("/"), query="", fragment="").geturl()

    def get_api(self) -> List[Dict[str, Any]]:
        """
        返回插件 API 列表

        :return List: 插件 API 列表
        """
        return [
            {
                "path": "/test_connection",
                "endpoint": self.test_connection,
                "auth": "bear",
                "methods": ["POST"],
                "summary": "连接测试",
                "description": "测试 Flowpan 115 存储连通性、鉴权与目录缓存状态",
            },
            {
                "path": "/clear_upload_states",
                "endpoint": self.clear_upload_states,
                "auth": "bear",
                "methods": ["POST"],
                "summary": "清理上传断点",
                "description": "清理当前 Flowpan 链路的上传断点状态",
            },
            {
                "path": "/clear_cache",
                "endpoint": self.clear_cache,
                "auth": "bear",
                "methods": ["POST"],
                "summary": "清理目录缓存",
                "description": "清理当前 所选链路的目录缓存",
            },
        ]

    def get_page(self) -> List[Dict[str, Any]]:
        cache = self._build_cache_summary()
        uploads = self._build_upload_state_summary()

        def action(label, endpoint, disabled=False):
            return {
                "component": "VBtn",
                "props": {"color": "primary", "size": "small", "variant": "tonal", "disabled": disabled},
                "text": label,
                "events": {"click": {"api": f"plugin/FlowpanEventNotify/{endpoint}", "method": "post"}},
            }

        def alert(text, tone):
            return {
                "component": "VAlert",
                "props": {"type": tone, "variant": "tonal", "density": "compact", "class": "mt-3"},
                "text": text,
            }

        content = [
            {"component": "div", "props": {"class": "text-subtitle-1 font-weight-bold mb-3"},
             "text": f"{self._storage_name} · {DRIVERS[self._storage_backend]}"},
            {"component": "div", "props": {"class": "d-flex flex-wrap ga-2"}, "content": [
                action("连接测试", "test_connection", not self._storage_api),
                action("清理缓存", "clear_cache", not self._storage_api),
                action("清理当前链路断点", "clear_upload_states", not uploads["entry_count"]),
            ]},
        ]
        if self._setup_message:
            content.append(alert(self._setup_message, "warning"))
        if self._last_connection_test:
            check = self._last_connection_test
            content.append(alert(check["message"], check["tone"]))
        if self._storage_api:
            content.append(alert(cache["summary"], cache["tone"]))
            content.append(alert(uploads["summary"], uploads["tone"]))
            if uploads["last_error"]:
                last = uploads["last_error"]
                content.append(alert(f"最近上传错误 · {last.get('category', '')} {last.get('message', '')}", "error"))
            for entry in uploads["entries"][:5]:
                content.append({
                    "component": "div", "props": {"class": "text-body-2 text-break mt-3"},
                    "text": (f"{entry['target_path'] or entry['name']} · {entry['percent']}% · "
                             f"{entry['part_count']} 分片 · {entry['updated_text']}"),
                })
        return [{"component": "VCard", "props": {"variant": "outlined"},
                 "content": [{"component": "VCardText", "content": content}]}]

    def get_module(self) -> Dict[str, Any]:
        """
        让 MoviePilot 文件管理器可以调用 Flowpan 115 存储。
        """
        if not self._storage_api:
            return {}
        return {
            "storage_manage": self.storage_manage,
            "list_files": self.list_files,
            "search_files": self.search_files,
            "any_files": self.any_files,
            "download_file": self.download_file,
            "upload_file": self.upload_file,
            "delete_file": self.delete_file,
            "delete_files": self.delete_files,
            "rename_file": self.rename_file,
            "copy_file": self.copy_file,
            "move_file": self.move_file,
            "copy_files": self.copy_files,
            "move_files": self.move_files,
            "get_file_item": self.get_file_item,
            "get_parent_item": self.get_parent_item,
            "get_item_strict": self.get_item_strict,
            "storage_usage": self.storage_usage,
            "support_transtype": self.support_transtype,
            "create_folder": self.create_folder,
            "get_folder": self.get_folder,
            "exists": self.exists,
            "get_item": self.get_item,
        }

    def get_agent_tools(self) -> List[Type]:
        """
        让 MoviePilot 智能体可以直接调用 Flowpan 存储能力。
        """
        if not self._storage_api:
            return []
        return [
            FlowpanStorageUsageTool,
            FlowpanStorageListTool,
            FlowpanStorageItemTool,
            FlowpanStorageCheckTool,
            FlowpanStorageSearchTool,
            FlowpanStorageFolderTool,
            FlowpanStorageManageTool,
        ]

    def get_form(self) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        def field(model, label, width, component="VTextField", **options):
            props = {"model": model, "label": label, **options}
            if "hint" in props:
                props["persistent-hint"] = True
            return {
                "component": "VCol", "props": {"cols": 12, "md": width},
                "content": [{"component": component, "props": props}],
            }

        fields = [
            field("enabled", "启用插件", 12, "VSwitch"),
            field("flowpan_url", "Flowpan 项目地址", 6, placeholder="http://flowpan:8080"),
            field("external_api_token", "外部 API Token", 6, type="password", autocomplete="new-password",
                  hint="在 Flowpan 的 115 账号中启用外部 API，生成 Token 并保存。"),
            field("storage_name", "MP 存储名称", 6),
            field("storage_backend", "115 链路", 6, "VSelect",
                  items=[{"title": label, "value": driver} for driver, label in DRIVERS.items()]),
            field("storage_part_size_mb", "上传分片（MB）", 4, type="number", min=5, max=128),
            field("storage_cache_ttl_seconds", "目录缓存（秒）", 4, type="number", min=0, max=86400,
                  hint="0 表示关闭缓存"),
            field("upload_state_ttl_seconds", "上传断点保留（秒）", 4, type="number", min=0, max=2592000,
                  hint="0 表示不自动清理"),
        ]
        return [{"component": "VForm", "content": [{"component": "VRow", "content": fields}]}], {
            "enabled": False,
            "flowpan_url": "",
            "external_api_token": "",
            "storage_name": DEFAULT_STORAGE_NAME,
            "storage_backend": DEFAULT_STORAGE_BACKEND,
            "storage_part_size_mb": 10,
            "storage_cache_ttl_seconds": DEFAULT_STORAGE_CACHE_TTL_SECONDS,
            "upload_state_ttl_seconds": DEFAULT_UPLOAD_STATE_TTL_SECONDS,
        }

    def test_connection(self) -> Dict[str, Any]:
        storage, details = self._test_storage_connection()
        success = storage["status"] == "ok"
        self._last_connection_test = storage
        return {
            "success": success,
            "message": ("连接测试成功。 " if success else "连接测试失败。 ") + storage["message"],
            "data": {"tested_at": time.strftime("%Y-%m-%d %H:%M:%S"), "storage": storage, **details},
        }

    def _test_storage_connection(self) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        if not self._enabled:
            return {"status": "disabled", "tone": "info", "message": "115 存储未启用"}, {}
        if not self._storage_api:
            return {"status": "error", "tone": "error", "message": self._setup_message or "请配置 Flowpan 地址和外部 API Token"}, {}
        try:
            started_at = monotonic()
            usage = self._storage_api.probe_connection()
            latency_ms = max(1, round((monotonic() - started_at) * 1000))
            cache = self._storage_api.list_cache_stats()
            total = self._format_size_text(usage.get("total"))
            available = self._format_size_text(usage.get("available"))
            cache_state = "启用" if cache.get("enabled") else "关闭"
            cache_count = int(cache.get("entry_count") or 0)
            cache_ttl = int(cache.get("ttl_seconds") or 0)
            logger.info(
                "【Flowpan 115 存储】连接测试成功，延时=%d ms，缓存条数=%d，TTL=%d 秒",
                latency_ms,
                cache_count,
                cache_ttl,
            )
            account = " ".join(str(usage.get("user_name") or usage.get("user_id") or "").split())[:120]
            account_label = f"，账号 {account}" if account else ""
            driver = usage.get("driver") or self._storage_backend
            backend = DRIVERS.get(driver, driver)
            check = {
                "status": "ok",
                "tone": "success",
                "account": account,
                "message": (
                    f"115 存储已连接（{backend}{account_label}），延时 {latency_ms} ms，容量 {total}，可用 {available}，"
                    f"目录缓存{cache_state}，TTL {cache_ttl} 秒，当前 {cache_count} 条"
                ),
            }
            return check, {"backend": self._storage_backend, "driver": driver, "latency_ms": latency_ms, "usage": usage, "cache": cache}
        except Exception as error:
            logger.error(f"【Flowpan 115 存储】连接测试失败: {error}", exc_info=True)
            return {"status": "error", "tone": "error", "message": f"115 存储连接失败（{error}）"}, {}

    def clear_upload_states(self) -> Dict[str, Any]:
        """
        清理当前链路上传断点。
        """
        if not self._storage_api:
            return {
                "success": False,
                "message": "存储未初始化，无法清理上传断点",
                "data": None,
            }
        try:
            removed = self._storage_api.clear_upload_states(current_backend_only=True)
            return {
                "success": True,
                "message": f"已清理当前链路上传断点 {removed} 条",
                "data": {"removed": removed, "backend": self._storage_backend},
            }
        except Exception as error:
            logger.error(f"【Flowpan 115 存储】清理上传断点失败: {error}", exc_info=True)
            return {
                "success": False,
                "message": f"清理上传断点失败: {error}",
                "data": None,
            }

    def clear_cache(self) -> Dict[str, Any]:
        """清理当前存储链路的目录缓存。"""
        if not self._storage_api:
            return {"success": False, "message": "存储未初始化，无法清理目录缓存", "data": None}
        try:
            self._storage_api.clear_list_cache()
            logger.info("【Flowpan 115 存储】已手动清理目录缓存，链路=%s", self._storage_backend)
            return {
                "success": True,
                "message": f"已清理 {self._storage_backend} 链路目录缓存",
                "data": {"backend": self._storage_backend},
            }
        except Exception as error:
            logger.error(f"【Flowpan 115 存储】清理目录缓存失败: {error}", exc_info=True)
            return {"success": False, "message": f"清理目录缓存失败: {error}", "data": None}

    @eventmanager.register(ChainEventType.StorageOperSelection)
    def storage_oper_selection(self, event: Event) -> None:
        """
        MP 选择 Flowpan 存储时，把操作对象切到桥接适配器。
        """
        if not self._storage_api:
            return
        event_data: StorageOperSelectionEventData = event.event_data
        if event_data.storage == self._storage_name:
            event_data.storage_oper = self._storage_api  # noqa

    def list_files(self, fileitem: FileItem, recursion: bool = False):
        if not self._storage_item(fileitem):
            return None
        if recursion:
            return self._storage_api.iter_files(fileitem)
        return self._storage_api.list(fileitem)

    def search_files(self, storage: str, keyword: str, path: str = "/", offset: int = 0, limit: int = 100):
        if storage != self._storage_name or not self._storage_api:
            return None
        cid = 0
        if str(path or "/").strip("/") not in ("", "."):
            scope = self._storage_api.get_item(Path(path))
            if not scope or scope.type != "dir" or not str(scope.fileid or "").isdigit() or int(scope.fileid) <= 0:
                raise ValueError("搜索目录不存在或不可用")
            cid = int(scope.fileid)
        return self._storage_api.search(keyword=keyword, cid=cid, offset=offset, limit=limit)

    def any_files(self, fileitem: FileItem, extensions: list = None):
        if not self._storage_item(fileitem):
            return None
        return self._storage_api.any_files(fileitem, extensions)

    def create_folder(self, fileitem: FileItem, name: str):
        if not self._storage_item(fileitem):
            return None
        return self._storage_api.create_folder(fileitem, name)

    def get_folder(self, storage: str, path: Path):
        if storage != self._storage_name or not self._storage_api:
            return None
        return self._storage_api.get_folder(path)

    def upload_file(self, fileitem: FileItem, path: Path, new_name: Optional[str] = None):
        if not self._storage_item(fileitem):
            return None
        return self._storage_api.upload(fileitem, path, new_name)

    def download_file(self, fileitem: FileItem, path: Path = None):
        if not self._storage_item(fileitem):
            return None
        return self._storage_api.download(fileitem, path)

    def delete_file(self, fileitem: FileItem):
        if not self._storage_item(fileitem):
            return None
        return self._storage_api.delete(fileitem)

    def delete_files(self, fileitems: List[FileItem]):
        if not fileitems:
            return None
        valid_items = [item for item in fileitems if self._storage_item(item)]
        if not valid_items:
            return None
        return self._storage_api.delete_many(valid_items)

    def rename_file(self, fileitem: FileItem, name: str):
        if not self._storage_item(fileitem):
            return None
        return self._storage_api.rename(fileitem, name)

    def copy_file(self, fileitem: FileItem, path: Path, new_name: Optional[str] = None):
        if not self._storage_item(fileitem):
            return None
        return self._storage_api.copy(fileitem, path, new_name)

    def move_file(self, fileitem: FileItem, path: Path, new_name: Optional[str] = None):
        if not self._storage_item(fileitem):
            return None
        return self._storage_api.move(fileitem, path, new_name)

    def copy_files(self, fileitems: List[FileItem], path: Path):
        if not fileitems:
            return None
        valid_items = [item for item in fileitems if self._storage_item(item)]
        if not valid_items:
            return None
        return self._storage_api.copy_many(valid_items, path)

    def move_files(self, fileitems: List[FileItem], path: Path):
        if not fileitems:
            return None
        valid_items = [item for item in fileitems if self._storage_item(item)]
        if not valid_items:
            return None
        return self._storage_api.move_many(valid_items, path)

    def get_file_item(self, storage: str, path: Path):
        if storage != self._storage_name or not self._storage_api:
            return None
        return self._storage_api.get_item(path)

    def get_item(self, storage: str, path: Path):
        return self.get_file_item(storage, path)

    def get_item_strict(self, storage: str, path: Path):
        if storage != self._storage_name or not self._storage_api:
            return None
        return self._storage_api.get_item_strict(path)

    def get_parent_item(self, fileitem: FileItem):
        if not self._storage_item(fileitem):
            return None
        parent = Path(str(fileitem.path).rstrip("/")).parent
        return self._storage_api.get_item(parent)

    def exists(self, fileitem: FileItem):
        if not self._storage_item(fileitem):
            return None
        return self._storage_api.exists(fileitem)

    def storage_manage(self, storage: str, action: str, **params) -> Optional[Dict[str, Any]]:
        """接入 V3 统一存储管理契约；其他存储留给宿主处理。"""
        if storage != self._storage_name:
            return None
        if not self._storage_api:
            return {"success": False, "message": "Flowpan 存储未启用或初始化失败"}
        if action == "support_transtype":
            return {"success": True, "data": {"transtype": self._storage_api.support_transtype()}}
        if action == "usage":
            try:
                # 直接查询以保留错误，避免旧容量接口将连接失败转换成零容量。
                data = self._storage_api.probe_connection()
                usage = StorageUsage(
                    total=float(data.get("total") or 0),
                    available=float(data.get("available") or 0),
                )
                return {"success": True, "data": usage.model_dump()}
            except Exception as error:
                logger.warning(f"【Flowpan存储】V3 容量查询失败: {error}")
                return {"success": False, "message": "Flowpan 容量查询失败，请检查连接配置及插件日志"}
        return {
            "success": False,
            "message": "此操作请在 Flowpan 115 存储插件中配置；115 登录请在 Flowpan 中完成",
        }

    def storage_usage(self, storage: str = ""):
        if storage and storage != self._storage_name:
            return None
        if not self._storage_api:
            return None
        return self._storage_api.storage_usage()

    def support_transtype(self, storage: str = ""):
        if storage and storage != self._storage_name:
            return None
        if not self._storage_api:
            return None
        return self._storage_api.support_transtype()

    def _build_cache_summary(self) -> Dict[str, str]:
        if not self._storage_api:
            return {}
        stats = self._storage_api.list_cache_stats()
        count = int(stats.get("entry_count") or 0)
        ttl = int(stats.get("ttl_seconds") or 0)
        return {
            "tone": "info",
            "summary": f"目录缓存 {count} 条，有效期 {ttl} 秒" if stats.get("enabled") else "目录缓存已关闭",
        }

    def _build_upload_state_summary(self) -> Dict[str, Any]:
        if not self._storage_api:
            return {
                "tone": "warning",
                "summary": "存储未初始化，无法读取上传断点。",
                "entry_count": 0,
                "all_entry_count": 0,
                "uploaded_text": "0 B",
                "size_text": "0 B",
                "last_error": {},
                "entries": [],
            }
        stats = self._storage_api.upload_state_stats()
        entry_count = int(stats.get("entry_count") or 0)
        all_entry_count = int(stats.get("all_entry_count") or 0)
        uploaded = int(stats.get("uploaded") or 0)
        size = int(stats.get("size") or 0)
        last_error = dict(stats.get("last_error") or {})
        if last_error:
            last_error["at_text"] = self._format_ts(int(last_error.get("at") or 0))
        entries: List[Dict[str, Any]] = []
        for item in stats.get("entries") or []:
            updated_at = int(item.get("updated_at") or 0)
            entries.append(
                {
                    "name": item.get("name") or "",
                    "target_path": item.get("target_path") or "",
                    "local_path": item.get("local_path") or "",
                    "percent": item.get("percent") or 0,
                    "part_count": int(item.get("part_count") or 0),
                    "updated_text": self._format_ts(updated_at),
                }
            )
        return {
            "tone": "warning" if entry_count else "success",
            "summary": (
                f"当前 {self._storage_backend} 链路保留 {entry_count} 条断点，"
                f"已记录 {self._format_size_text(uploaded)} / {self._format_size_text(size)}。"
            ),
            "entry_count": entry_count,
            "all_entry_count": all_entry_count,
            "uploaded_text": self._format_size_text(uploaded),
            "size_text": self._format_size_text(size),
            "last_error": last_error,
            "entries": entries,
        }

    @staticmethod
    def _format_ts(timestamp: int) -> str:
        if not timestamp:
            return "无"
        try:
            return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(timestamp))
        except Exception:
            return str(timestamp)

    @staticmethod
    def _format_size_text(raw: Any) -> str:
        try:
            size = float(raw or 0)
        except (TypeError, ValueError):
            return "0 B"
        units = ["B", "KB", "MB", "GB", "TB", "PB"]
        index = 0
        while size >= 1024 and index < len(units) - 1:
            size /= 1024.0
            index += 1
        if index == 0:
            return f"{int(size)} {units[index]}"
        return f"{size:.2f} {units[index]}"

    def _storage_item(self, fileitem: FileItem) -> bool:
        return bool(
            self._storage_api
            and fileitem is not None
            and getattr(fileitem, "storage", None) == self._storage_name
        )

    @staticmethod
    def _bounded_int(raw: Any, default: int, minimum: int, maximum: int) -> int:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            value = default
        return max(minimum, min(maximum, value))
