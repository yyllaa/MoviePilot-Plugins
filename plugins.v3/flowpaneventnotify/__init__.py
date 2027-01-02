import re
import time
from functools import partial
from pathlib import Path
from threading import RLock, Timer, current_thread
from time import monotonic
from typing import Any, Dict, List, Optional, Tuple, Type
from urllib.parse import quote, unquote, urlsplit

from app.runtime.progress import ProgressHelper
from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger
from app.sdk.services import StorageHelper
from app.sdk.plugin import _PluginBase
from app.schemas import FileItem, StorageOperSelectionEventData, StorageUsage
from app.schemas.types import ChainEventType, EventType, ProgressKey

from .agent_tools import (
    FlowpanResourceSearchTool,
    FlowpanResourceStatusTool,
    FlowpanResourceSubmitTool,
    FlowpanStorageCheckTool,
    FlowpanStorageFolderTool,
    FlowpanStorageItemTool,
    FlowpanStorageListTool,
    FlowpanStorageManageTool,
    FlowpanStorageSearchTool,
    FlowpanStorageUsageTool,
)
from .episode_tools import FlowpanResourceEpisodesTool
from .flowpan_storage import FlowpanStorageAPI, MoviePilotStorage
from .organize_tools import (
    FlowpanOrganizeCompletedTool,
    FlowpanOrganizeDeleteCompletedTool,
    FlowpanOrganizeDeleteTool,
    FlowpanOrganizeFailuresTool,
    FlowpanOrganizeReorganizeTool,
    FlowpanOrganizeRetryTool,
    FlowpanOrganizeStatusTool,
)
from .external_storage import ExternalStorageAPI
from .resource_search import PROVIDER_ID, ResourceClient


DEFAULT_STORAGE_NAME = "Flowpan-115"
DEFAULT_STORAGE_BACKEND = "auto"
DEFAULT_STORAGE_CACHE_TTL_SECONDS = 300
DEFAULT_UPLOAD_STATE_TTL_SECONDS = 7 * 86400
DRIVERS = {"auto": "自动", "cookie": "Cookie", "open": "OpenAPI"}
BATCH_STATES = {
    "active": "接收中", "waiting": "等待合并", "syncing": "同步中", "skipped": "已跳过",
    "indexing": "索引中",
    "partial": "部分完成", "completed": "已完成", "failed": "失败", "idle": "暂无任务",
}


def _field(item, name):
    return item.get(name) if isinstance(item, dict) else getattr(item, name, None)


def _count(data, key: str) -> int:
    value = data.get(key) if isinstance(data, dict) else None
    return value if type(value) is int and value >= 0 else 0


def _log_batch(storage: str, receipt: dict) -> None:
    # Only log known states and counters. Server messages may include private paths.
    batch = str(receipt.get("batch_id", ""))
    if not re.fullmatch(r"[0-9a-f]{32}", batch):
        return
    states = [str(receipt.get(key, "")) for key in ("status", "index_status", "library_status")]
    status, index, library = [BATCH_STATES.get(state, "待处理") for state in states]
    submitted, failed = _count(receipt, "submitted"), _count(receipt, "failed")
    media = receipt.get("media")
    videos, indexed, cataloged, missing, unverified = (
        _count(media, key) for key in ("videos", "indexed", "cataloged", "missing", "unverified")
    )
    summary = ""
    if videos:
        summary = (f"。视频回执 {videos} 个，已索引 {indexed} 个，已入库 {cataloged} 个，"
                   f"未入库 {missing} 个，待核实 {unverified} 个")
    warn = failed or missing or unverified or {"partial", "failed"}.intersection(states)
    log = logger.warning if warn else logger.info
    log("【Flowpan存储】%s 批次 %s %s，已提交 %d，失败 %d，索引 %s，媒体库 %s%s",
        storage, batch[:12], status, submitted, failed, index, library, summary)


class FlowpanEventNotify(_PluginBase):
    """保留插件 ID 以便从原版本直接升级。"""

    plugin_name = "Flowpan 存储"
    plugin_desc = "通过 Flowpan SDK 接入 115、移动及插件网盘，支持多账号文件管理和批量上传。MP 智能助手可选片转存、按集补片、排查并重试失败任务、重新整理已完成的文件和清理记录。"
    plugin_icon = "https://raw.githubusercontent.com/jxxghp/MoviePilot-Frontend/main/public/plugin.png"
    plugin_version = "3.6.0"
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
        self._storage_api: Optional[MoviePilotStorage] = None
        self._resource_agent_enabled = False
        self._resource_storage = ""
        self._resources: dict[str, ResourceClient] = {}
        self._storages: dict[str, MoviePilotStorage] = {}
        self._storage_ids: dict[str, str] = {}
        self._source_ids: dict[str, str] = {}
        self._transfer_lock = RLock()
        self._transfer_queues: set[MoviePilotStorage] = set()
        self._transfer_timer: Optional[Timer] = None
        self._extra_rows = [1]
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
        self._resource_agent_enabled = saved.get("resource_agent_enabled", True) is True
        search_storage = str(saved.get("resource_search_storage") or "").strip()
        search_provider = str(saved.get("resource_search_provider") or "").strip() or "all"
        normalized = {
            "enabled": self._enabled,
            "flowpan_url": self._flowpan_url,
            "external_api_token": token,
            "storage_name": self._storage_name,
            "storage_backend": self._storage_backend,
            "storage_part_size_mb": part_size,
            "storage_cache_ttl_seconds": self._storage_cache_ttl_seconds,
            "upload_state_ttl_seconds": state_ttl,
            "resource_agent_enabled": self._resource_agent_enabled,
            "resource_search_storage": search_storage,
            "resource_search_provider": search_provider,
        }
        rows = sorted({int(m[1]) for key in saved
                       if (m := re.fullmatch(r"storage_([1-9][0-9]*)_(name|url|token)", key))})
        connections = []
        if token:
            connections.append((self._storage_name, f"{self._flowpan_url}/api/v1/storage/115/{self._storage_backend}", token))
        for number in rows:
            values = tuple(str(saved.get(f"storage_{number}_{field}") or "").strip()
                           for field in ("name", "url", "token"))
            if not any(values):
                continue
            connections.append(values)
            for field, value in zip(("name", "url", "token"), values):
                normalized[f"storage_{number}_{field}"] = value
        self._extra_rows = [n for n in rows if f"storage_{n}_url" in normalized]
        self._extra_rows.append(max(self._extra_rows, default=0) + 1)
        if saved and normalized != saved:
            self.update_config(normalized)
        if not self._enabled:
            self._setup_message = "请先启用插件"
            return
        if not connections:
            self._setup_message = "请填写 115 项目地址与 Token，或添加其他网盘的调用地址与 Token"
            return
        helper = StorageHelper()
        current = {item.type: item for item in helper.get_storagies()}
        errors = []
        for name, url, secret in connections:
            endpoint = self._endpoint(url)
            if not name or not endpoint or not secret:
                errors.append(f"{name or '新增存储'} 请检查存储名称、调用地址和外部 API Token")
                continue
            if name in self._storages:
                errors.append(f"{name} 名称重复，请为每个账号设置独立的 MP 存储名称")
                continue
            base_url, provider, account = endpoint
            backend = account if provider == "p115" else provider
            existing = current.get(name)
            previous = (existing.config or {}) if existing else {}
            if existing and previous.get("driver") not in {"flowpan_115_bridge", "flowpan_115_sdk", "flowpan_storage_sdk"}:
                errors.append(f"{name} 已有其他存储使用此名称，请更换 MP 存储名称")
                continue
            conf = {
                "enabled": True, "driver": "flowpan_115_sdk" if provider == "p115" else "flowpan_storage_sdk",
                "display_name": name, "flowpan_url": base_url, "storage_backend": backend,
                "plugin_version": self.plugin_version,
            }
            api = None
            try:
                if provider == "p115":
                    conf["part_size_mb"] = part_size
                    api = FlowpanStorageAPI(base_url, secret, name, backend, part_size,
                                            self._storage_cache_ttl_seconds, state_ttl)
                    api.cleanup_expired_upload_states()
                else:
                    conf["account"] = account
                    api = ExternalStorageAPI(base_url, secret, name, provider, account, self._storage_cache_ttl_seconds)
                if not existing:
                    helper.add_storage(storage=name, name=name, conf=conf)
                elif previous != conf:
                    helper.set_storage(existing.id or name, conf)
                api._client.set_batch_callback(partial(_log_batch, name))
                self._storages[name] = api
            except Exception as error:
                if api:
                    api.close()
                errors.append(f"{name} 初始化失败，请检查存储配置")
                logger.error("【Flowpan存储】%s 初始化失败 %s", name, type(error).__name__)
        # Completion events project source IDs to storage types, including
        # non-Flowpan sources. Only configured accounts may route a write.
        self._source_ids = {item.id: item.type for item in helper.get_storagies() if item.id}
        self._storage_ids = {key: name for key, name in self._source_ids.items() if name in self._storages}
        if self._storages:
            self._storage_name, self._storage_api = next(iter(self._storages.items()))
            self._storage_backend = self._storage_api._storage_backend
            if self._resource_agent_enabled:
                self._resource_storage = search_storage or (self._storage_name if len(self._storages) == 1 else "")
                if PROVIDER_ID.fullmatch(search_provider):
                    self._resources = {name: ResourceClient(api._client, search_provider)
                                       for name, api in self._storages.items()}
                else:
                    errors.append("请填写有效的资源插件 ID 或 all")
                if search_storage and search_storage not in self._storages:
                    errors.append("智能助手的资源和整理工具默认存储不可用，请重新选择账号")
        self._setup_message = "；".join(errors)

    def _endpoint(self, url: str) -> Optional[tuple[str, str, str]]:
        prefix = "/api/v1/storage/"
        if url.startswith(prefix):
            url = self._flowpan_url + url
        base, marker, route = self._project_url(url).rpartition(prefix)
        if not marker or not self._project_url(base):
            return None
        parts = [unquote(part) for part in route.split("/")]
        if any(not part or part in (".", "..") or re.search(r"[\\/\s]", part) for part in parts):
            return None
        if len(parts) == 2 and parts[0] == "115" and parts[1] in DRIVERS:
            return base, "p115", parts[1]
        if len(parts) == 2 and parts[0] == "139":
            return base, "p139", parts[1]
        if len(parts) == 3 and parts[0] == "plugins" and parts[1] not in {"115", "139", "p115", "p139"}:
            return base, parts[1], parts[2]
        return None

    def _api_for(self, name: str) -> Optional[MoviePilotStorage]:
        return self._storages.get(self._storage_ids.get(name, name))

    def _transfer_source(self, item) -> Optional[tuple[str, str]]:
        path = _field(item, "path")
        if not path:
            return None
        storage = _field(item, "storage") or ""
        return self._source_ids.get(storage, storage), str(path)

    @eventmanager.register(ChainEventType.TransferIntercept)
    def transfer_started(self, event: Event) -> None:
        data = event.event_data
        target = _field(data, "target_storage")
        api = self._api_for(target)
        if not self._enabled or _field(data, "cancel") or not api:
            return
        with self._transfer_lock:
            if api is not self._api_for(target):
                return
            source = self._transfer_source(_field(data, "fileitem"))
            if source:
                api.begin_transfer(source)
                self._transfer_queues.add(api)
                self._schedule_transfer_check()

    @eventmanager.register([
        EventType.TransferComplete, EventType.TransferFailed,
        EventType.SubtitleTransferComplete, EventType.SubtitleTransferFailed,
        EventType.AudioTransferComplete, EventType.AudioTransferFailed,
    ])
    def transfer_finished(self, event: Event) -> None:
        if not self._transfer_queues:
            return
        data = event.event_data
        info = _field(data, "transferinfo")
        target = (_field(_field(info, "target_item"), "storage")
                  or _field(_field(info, "target_diritem"), "storage"))
        with self._transfer_lock:
            source = self._transfer_source(_field(data, "fileitem") or _field(info, "fileitem"))
            if not source:
                return
            # A failed transfer may have no destination. Never settle another account by guessing.
            candidates = [self._api_for(target)] if target else self._transfer_queues
            matching = [api for api in candidates if api and api.has_transfer(source)]
            if len(matching) == 1:
                matching[0].end_transfer(source)

    def _schedule_transfer_check(self) -> None:
        if self._transfer_queues and not self._transfer_timer:
            self._transfer_timer = Timer(5, self._check_transfer_queues)
            self._transfer_timer.daemon = True
            self._transfer_timer.start()

    def _check_transfer_queues(self) -> None:
        # One local snapshot for all participating accounts. MP's synchronous
        # workflow and cancelled tasks can omit the per-file completion event.
        try:
            busy = _field(ProgressHelper(ProgressKey.FileTransfer).get(), "enable")
        except Exception:
            busy = None
        with self._transfer_lock:
            if self._transfer_timer is not current_thread():
                return
            self._transfer_timer = None
            for api in tuple(self._transfer_queues):
                if api.release_transfer_queue(busy if isinstance(busy, bool) else None):
                    self._transfer_queues.remove(api)
            self._schedule_transfer_check()

    def stop_service(self) -> None:
        with self._transfer_lock:
            self._enabled = False
            self._resource_agent_enabled = False
            self._resources = {}
            self._resource_storage = ""
            if self._transfer_timer:
                self._transfer_timer.cancel()
                self._transfer_timer = None
            self._transfer_queues.clear()
            storages, self._storages = self._storages, {}
            self._storage_ids = {}
            self._source_ids = {}
        self._storage_api = None
        self._last_connection_test = None
        self._setup_message = ""
        for api in storages.values():
            try:
                api.close()
            except Exception as error:
                logger.warning("【Flowpan存储】关闭连接失败 %s", type(error).__name__)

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
                "description": "测试 Flowpan 存储连通性、鉴权与目录缓存状态",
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
            {
                "path": "/batch_status", "endpoint": self.batch_status, "auth": "bear",
                "methods": ["POST"], "summary": "上传批次回执",
                "description": "查看当前存储的写入批次、定向索引和媒体库处理状态",
            },
        ]

    def get_page(self) -> List[Dict[str, Any]]:
        def action(label, endpoint, name, disabled=False):
            return {
                "component": "VBtn",
                "props": {"color": "primary", "size": "small", "variant": "tonal", "disabled": disabled},
                "text": label,
                "events": {"click": {"api": f"plugin/FlowpanEventNotify/{endpoint}?storage={quote(name, safe='')}",
                                      "method": "post"}},
            }

        def alert(text, tone):
            return {"component": "VAlert", "props": {"type": tone, "variant": "tonal", "density": "compact",
                                                       "class": "mt-3"}, "text": text}

        cards = []
        if self._setup_message:
            cards.append(alert(self._setup_message, "warning"))
        if self._last_connection_test:
            check = self._last_connection_test
            cards.append(alert(check["message"], check["tone"]))
        for name, api in self._storages.items():
            backend = api._storage_backend
            buttons = [action("连接测试", "test_connection", name), action("清理缓存", "clear_cache", name)]
            if api.last_batch_id:
                buttons.append(action("批次回执", "batch_status", name))
            cache = self._build_cache_summary(api)
            content = [
                {"component": "div", "props": {"class": "text-subtitle-1 font-weight-bold mb-3"},
                 "text": f"{name} · {DRIVERS.get(backend, backend)}"},
                {"component": "div", "props": {"class": "d-flex flex-wrap ga-2"}, "content": buttons},
                alert(cache["summary"], cache["tone"]),
            ]
            if isinstance(api, FlowpanStorageAPI):
                uploads = self._build_upload_state_summary(api)
                buttons.append(action("清理当前链路断点", "clear_upload_states", name, not uploads["entry_count"]))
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
            cards.append({"component": "VCard", "props": {"variant": "outlined"},
                          "content": [{"component": "VCardText", "content": content}]})
        return cards

    def batch_status(self, storage: str = "", batch_id: str = "") -> Dict[str, Any]:
        api = self._api_for(storage) if storage else self._storage_api
        if not api:
            return {"success": False, "message": "请选择可用的存储", "data": None}
        try:
            data = api.batch_status(batch_id)
        except Exception as error:
            logger.warning("【Flowpan存储】读取批次回执失败 %s", type(error).__name__)
            return {"success": False, "message": "读取批次回执失败，请检查连接和批次编号", "data": None}
        message = "暂无写入批次"
        if data.get("batch_id"):
            status = BATCH_STATES.get(data.get("status"), "待核实")
            index = BATCH_STATES.get(data.get("index_status"), "待处理")
            library = BATCH_STATES.get(data.get("library_status"), "待处理")
            media = data.get("media")
            if _count(media, "videos"):
                index += f"（已索引视频 {_count(media, 'indexed')} 个）"
            message = (f"{api._disk_name} · {status} · 已提交 {data.get('submitted', 0)}，"
                       f"失败 {data.get('failed', 0)}，索引{index}，媒体库{library}。{data.get('message', '')}")
        return {"success": True, "message": message, "data": data}

    def get_module(self) -> Dict[str, Any]:
        """
        让 MoviePilot 文件管理器可以调用 Flowpan 存储。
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
        tools = [
            FlowpanStorageUsageTool,
            FlowpanStorageListTool,
            FlowpanStorageItemTool,
            FlowpanStorageCheckTool,
            FlowpanStorageSearchTool,
            FlowpanStorageFolderTool,
            FlowpanStorageManageTool,
        ]
        if self._resource_agent_enabled:
            tools.extend([
                FlowpanResourceSearchTool, FlowpanResourceEpisodesTool, FlowpanResourceSubmitTool, FlowpanResourceStatusTool,
                FlowpanOrganizeFailuresTool, FlowpanOrganizeRetryTool, FlowpanOrganizeStatusTool, FlowpanOrganizeDeleteTool,
                FlowpanOrganizeCompletedTool, FlowpanOrganizeReorganizeTool, FlowpanOrganizeDeleteCompletedTool,
            ])
        return tools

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
            field("flowpan_url", "Flowpan 项目地址", 6, placeholder="http://flowpan:8080",
                  hint="115 主号可直接填项目地址和 Token。其他账号请填写下方的调用地址。"),
            field("external_api_token", "115 主号外部 API Token", 6, type="password", autocomplete="new-password",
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
        defaults = {
            "enabled": False,
            "flowpan_url": "",
            "external_api_token": "",
            "storage_name": DEFAULT_STORAGE_NAME,
            "storage_backend": DEFAULT_STORAGE_BACKEND,
            "storage_part_size_mb": 10,
            "storage_cache_ttl_seconds": DEFAULT_STORAGE_CACHE_TTL_SECONDS,
            "upload_state_ttl_seconds": DEFAULT_UPLOAD_STATE_TTL_SECONDS,
            "resource_agent_enabled": True,
            "resource_search_storage": "",
            "resource_search_provider": "all",
        }
        for index in self._extra_rows:
            prefix = f"storage_{index}_"
            fields.extend([
                field(prefix + "name", f"MP 存储名称（账号 {index}）", 3),
                field(prefix + "url", "调用地址", 5, placeholder="/api/v1/storage/139/账号/",
                      hint="粘贴 Flowpan 外部 API 调用地址。相对路径沿用项目地址。保存后可继续添加账号。"),
                field(prefix + "token", "外部 API Token", 4, type="password", autocomplete="new-password"),
            ])
            defaults.update({prefix + suffix: "" for suffix in ("name", "url", "token")})
        fields.extend([
            field("resource_agent_enabled", "为 MP 智能助手提供 Flowpan 资源和整理工具", 12, "VSwitch",
                  hint="供 MP 管理员选集转存、诊断并重试失败任务、查询已完成记录和重新整理。各项操作需在 Flowpan 对应账号授权。单独清理记录会保留网盘文件。"),
            field("resource_search_storage", "资源和整理工具默认存储", 6, "VSelect",
                  items=[{"title": "单账号自动选，多账号按需指定", "value": ""}] +
                        [{"title": name, "value": name} for name in self._storages]),
            field("resource_search_provider", "资源来源", 6, placeholder="all", maxlength=96,
                  hint="all 自动查询 Flowpan 已启用的全部来源。填写单个资源插件 ID 可限定来源。"),
        ])
        return [{"component": "VForm", "content": [{"component": "VRow", "content": fields}]}], defaults

    def test_connection(self, storage: str = "") -> Dict[str, Any]:
        check, details = self._test_storage_connection(storage)
        success = check["status"] == "ok"
        self._last_connection_test = check
        return {
            "success": success,
            "message": ("连接测试成功。 " if success else "连接测试失败。 ") + check["message"],
            "data": {"tested_at": time.strftime("%Y-%m-%d %H:%M:%S"), "storage": check, **details},
        }

    def _test_storage_connection(self, storage: str = "") -> Tuple[Dict[str, Any], Dict[str, Any]]:
        if not self._enabled:
            return {"status": "disabled", "tone": "info", "message": "存储未启用"}, {}
        api = self._api_for(storage) if storage else self._storage_api
        if not api:
            return {"status": "error", "tone": "error", "message": self._setup_message or "请配置 Flowpan 地址和外部 API Token"}, {}
        try:
            started_at = monotonic()
            usage = api.probe_connection()
            latency_ms = max(1, round((monotonic() - started_at) * 1000))
            cache = api.list_cache_stats()
            capacity = "未提供容量"
            if usage.get("total") is not None and usage.get("available") is not None:
                used = usage.get("used")
                if used is None:
                    used = max(0, int(usage["total"]) - int(usage["available"]))
                capacity = (
                    f"容量 {self._format_size_text(usage['total'])}，已用 {self._format_size_text(used)}，"
                    f"可用 {self._format_size_text(usage['available'])}"
                )
            cache_state = "启用" if cache.get("enabled") else "关闭"
            cache_count = int(cache.get("entry_count") or 0)
            cache_ttl = int(cache.get("ttl_seconds") or 0)
            logger.info(
                "【Flowpan存储】连接测试成功，延时=%d ms，缓存条数=%d，TTL=%d 秒",
                latency_ms,
                cache_count,
                cache_ttl,
            )
            account = " ".join(str(usage.get("user_name") or usage.get("user_id") or "").split())[:120]
            account_label = f"，账号 {account}" if account else ""
            requested = api._storage_backend if storage else self._storage_backend
            driver = usage.get("driver") or requested
            backend = DRIVERS.get(driver, driver)
            check = {
                "status": "ok",
                "tone": "success",
                "account": account,
                "message": (
                    f"{api._disk_name} 已连接（{backend}{account_label}），延时 {latency_ms} ms，"
                    f"{capacity}，目录缓存{cache_state}，TTL {cache_ttl} 秒，当前 {cache_count} 条"
                ),
            }
            return check, {"backend": requested, "driver": driver, "latency_ms": latency_ms, "usage": usage, "cache": cache}
        except Exception as error:
            logger.error("【Flowpan存储】连接测试失败 %s", type(error).__name__)
            return {"status": "error", "tone": "error", "message": f"{api._disk_name}连接失败（{error}）"}, {}

    def clear_upload_states(self, storage: str = "") -> Dict[str, Any]:
        """
        清理当前链路上传断点。
        """
        api = self._api_for(storage) if storage else self._storage_api
        if not api or not hasattr(api, "clear_upload_states"):
            return {
                "success": False,
                "message": "存储未初始化，无法清理上传断点",
                "data": None,
            }
        try:
            removed = api.clear_upload_states(current_backend_only=True)
            return {
                "success": True,
                "message": f"已清理当前链路上传断点 {removed} 条",
                "data": {"removed": removed, "backend": api._storage_backend if storage else self._storage_backend},
            }
        except Exception as error:
            logger.error(f"【Flowpan存储】清理上传断点失败: {error}", exc_info=True)
            return {
                "success": False,
                "message": f"清理上传断点失败: {error}",
                "data": None,
            }

    def clear_cache(self, storage: str = "") -> Dict[str, Any]:
        """清理当前存储链路的目录缓存。"""
        api = self._api_for(storage) if storage else self._storage_api
        if not api:
            return {"success": False, "message": "存储未初始化，无法清理目录缓存", "data": None}
        try:
            api.clear_list_cache()
            logger.info("【Flowpan存储】已手动清理目录缓存，链路=%s", api._storage_backend)
            return {
                "success": True,
                "message": f"已清理 {api._storage_backend} 链路目录缓存",
                "data": {"backend": api._storage_backend if storage else self._storage_backend},
            }
        except Exception as error:
            logger.error(f"【Flowpan存储】清理目录缓存失败: {error}", exc_info=True)
            return {"success": False, "message": f"清理目录缓存失败: {error}", "data": None}

    @eventmanager.register(ChainEventType.StorageOperSelection)
    def storage_oper_selection(self, event: Event) -> None:
        """
        MP 选择 Flowpan 存储时，把操作对象切到桥接适配器。
        """
        event_data: StorageOperSelectionEventData = event.event_data
        api = self._api_for(event_data.storage)
        if api:
            event_data.storage_oper = api

    def list_files(self, fileitem: FileItem, recursion: bool = False):
        api = self._api_for(getattr(fileitem, "storage", ""))
        if not api:
            return None
        if recursion:
            return api.iter_files(fileitem)
        return api.list(fileitem)

    def search_files(self, storage: str, keyword: str, path: str = "/", offset: int = 0, limit: int = 100):
        api = self._api_for(storage)
        if not api:
            return None
        cid = None
        if str(path or "/").strip("/") not in ("", "."):
            scope = api.get_item(Path(path))
            if not scope or scope.type != "dir" or not scope.fileid:
                raise ValueError("搜索目录不存在或不可用")
            cid = scope.fileid
        if isinstance(api, ExternalStorageAPI):
            return api.search(keyword=keyword, cid=cid, offset=offset, limit=limit, path=path)
        if cid is not None and (not str(cid).isdigit() or int(cid) <= 0):
            raise ValueError("搜索目录不存在或不可用")
        return api.search(keyword=keyword, cid=int(cid or 0), offset=offset, limit=limit)

    def any_files(self, fileitem: FileItem, extensions: list = None):
        api = self._api_for(getattr(fileitem, "storage", ""))
        if not api:
            return None
        return api.any_files(fileitem, extensions)

    def create_folder(self, fileitem: FileItem, name: str):
        api = self._api_for(getattr(fileitem, "storage", ""))
        if not api:
            return None
        return api.create_folder(fileitem, name)

    def get_folder(self, storage: str, path: Path):
        api = self._api_for(storage)
        if not api:
            return None
        return api.get_folder(path)

    def upload_file(self, fileitem: FileItem, path: Path, new_name: Optional[str] = None):
        api = self._api_for(getattr(fileitem, "storage", ""))
        if not api:
            return None
        return api.upload(fileitem, path, new_name)

    def download_file(self, fileitem: FileItem, path: Path = None):
        api = self._api_for(getattr(fileitem, "storage", ""))
        if not api:
            return None
        return api.download(fileitem, path)

    def delete_file(self, fileitem: FileItem):
        api = self._api_for(getattr(fileitem, "storage", ""))
        if not api:
            return None
        return api.delete(fileitem)

    def delete_files(self, fileitems: List[FileItem]):
        api = self._batch_api(fileitems)
        if not api:
            return None
        return api.delete_many(fileitems)

    def rename_file(self, fileitem: FileItem, name: str):
        api = self._api_for(getattr(fileitem, "storage", ""))
        if not api:
            return None
        return api.rename(fileitem, name)

    def copy_file(self, fileitem: FileItem, path: Path, new_name: Optional[str] = None):
        api = self._api_for(getattr(fileitem, "storage", ""))
        if not api:
            return None
        return api.copy(fileitem, path, new_name)

    def move_file(self, fileitem: FileItem, path: Path, new_name: Optional[str] = None):
        api = self._api_for(getattr(fileitem, "storage", ""))
        if not api:
            return None
        return api.move(fileitem, path, new_name)

    def copy_files(self, fileitems: List[FileItem], path: Path):
        api = self._batch_api(fileitems)
        if not api:
            return None
        return api.copy_many(fileitems, path)

    def move_files(self, fileitems: List[FileItem], path: Path):
        api = self._batch_api(fileitems)
        if not api:
            return None
        return api.move_many(fileitems, path)

    def get_file_item(self, storage: str, path: Path):
        api = self._api_for(storage)
        if not api:
            return None
        return api.get_item(path)

    def get_item(self, storage: str, path: Path):
        return self.get_file_item(storage, path)

    def get_item_strict(self, storage: str, path: Path):
        api = self._api_for(storage)
        if not api:
            return None
        return api.get_item_strict(path)

    def get_parent_item(self, fileitem: FileItem):
        api = self._api_for(getattr(fileitem, "storage", ""))
        if not api:
            return None
        parent = Path(str(fileitem.path).rstrip("/")).parent
        return api.get_item(parent)

    def exists(self, fileitem: FileItem):
        api = self._api_for(getattr(fileitem, "storage", ""))
        if not api:
            return None
        return api.exists(fileitem)

    def storage_manage(self, storage: str, action: str, **params) -> Optional[Dict[str, Any]]:
        """接入 V3 统一存储管理契约；其他存储留给宿主处理。"""
        api = self._api_for(storage)
        if not api and storage != self._storage_name:
            return None
        if not api:
            return {"success": False, "message": "Flowpan 存储未启用或初始化失败"}
        if action == "support_transtype":
            return {"success": True, "data": {"transtype": api.support_transtype()}}
        if action == "usage":
            try:
                # 直接查询以保留错误，避免旧容量接口将连接失败转换成零容量。
                data = api.probe_connection()
                if "total" not in data:
                    return {"success": False, "message": "该存储未开放容量查询"}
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
            "message": "请在 Flowpan 中管理账号，在存储插件中配置连接",
        }

    def storage_usage(self, storage: str = ""):
        api = self._api_for(storage) if storage else self._storage_api
        return api.storage_usage() if api else None

    def support_transtype(self, storage: str = ""):
        api = self._api_for(storage) if storage else self._storage_api
        return api.support_transtype() if api else None

    def _build_cache_summary(self, api) -> Dict[str, str]:
        if not api:
            return {}
        stats = api.list_cache_stats()
        count = int(stats.get("entry_count") or 0)
        ttl = int(stats.get("ttl_seconds") or 0)
        return {
            "tone": "info",
            "summary": f"目录缓存 {count} 条，有效期 {ttl} 秒" if stats.get("enabled") else "目录缓存已关闭",
        }

    def _build_upload_state_summary(self, api) -> Dict[str, Any]:
        if not api:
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
        stats = api.upload_state_stats()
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
                f"当前 {api._storage_backend} 链路保留 {entry_count} 条断点，"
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

    def _batch_api(self, items: List[FileItem]) -> Optional[MoviePilotStorage]:
        if not items:
            return None
        api = self._api_for(items[0].storage)
        if api and not all(self._api_for(item.storage) is api for item in items):
            raise ValueError("批量操作不能混用不同的网盘账号")
        return api

    @staticmethod
    def _bounded_int(raw: Any, default: int, minimum: int, maximum: int) -> int:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            value = default
        return max(minimum, min(maximum, value))
