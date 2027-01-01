"""Flowpan 存储的 MoviePilot Agent 工具。"""

import json
from pathlib import Path
from typing import Annotated, Any, List, Optional, Type
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, ValidationError

from app.agent.tools.base import MoviePilotTool, run_agent_blocking
from app.agent.tools.tags import ToolTag
from app.sdk.plugin import PluginManager
from app.sdk.logging import logger
from app.schemas import FileItem


PLUGIN_ID = "FlowpanEventNotify"


def _tool_tags(*names: str) -> list[str]:
    """兼容不同 MoviePilot 版本的 ToolTag。

    MP 的 ToolTag 枚举在不同版本里并不完全一致，插件不能在 import 阶段
    直接引用可能不存在的 tag，否则会导致插件整体加载失败。
    """
    tags: list[str] = []
    for name in names:
        value = getattr(ToolTag, name, None)
        if value is not None:
            tags.append(value)
    return tags


def _to_plain(value: Any) -> Any:
    """递归转换为可序列化的基础类型。"""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Path):
        return value.as_posix()
    if isinstance(value, list):
        return [_to_plain(item) for item in value]
    if isinstance(value, tuple):
        return [_to_plain(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _to_plain(item) for key, item in value.items()}
    if hasattr(value, "model_dump"):
        return _to_plain(value.model_dump(mode="json", exclude_none=True))
    if hasattr(value, "__dict__"):
        try:
            return _to_plain(vars(value))
        except Exception:
            return str(value)
    return str(value)


def _dump(payload: Any) -> str:
    return json.dumps(_to_plain(payload), ensure_ascii=False, indent=2, default=str)


def _get_plugin(storage="", *, listing=False):
    plugin = PluginManager().running_plugins.get(PLUGIN_ID)
    if not plugin or not getattr(plugin, "_enabled", False):
        return None, "", "Flowpan 存储插件未运行，无法调用存储工具"
    if not getattr(plugin, "_storage_api", None):
        return None, "", "Flowpan 存储未初始化，请检查外部存储 API 配置"
    name = str(storage or "").strip()
    storages = getattr(plugin, "_storages", None)
    if isinstance(storages, dict) and not listing:
        if (not name and len(storages) > 1) or (name and name not in storages):
            return None, "", "请通过 storage 指定 MP 存储，可选：" + "、".join(storages)
    return plugin, name or plugin._storage_name, ""


def _resolve_item(plugin: Any, storage: str, path: str, strict: bool = False):
    path_obj = Path(path or "/")
    if strict and hasattr(plugin, "get_item_strict"):
        return plugin.get_item_strict(storage, path_obj)
    return plugin.get_item(storage, path_obj)


def _item_from_file_id(storage: str, file_id: Optional[str | int], path: str = "", name: str = "") -> Optional[FileItem]:
    if not file_id:
        return None
    item_name = (name or Path(path or "").name or str(file_id)).strip()
    return FileItem(
        storage=storage,
        fileid=str(file_id),
        path=path or item_name,
        name=item_name,
        basename=Path(item_name).stem,
        extension=Path(item_name).suffix[1:] or None,
        type="file",
    )


def _resolve_item_or_id(
    plugin: Any,
    storage: str,
    path: str = "",
    file_id: Optional[str | int] = None,
    strict: bool = False,
    name: str = "",
) -> Optional[FileItem]:
    if file_id:
        return _item_from_file_id(storage, file_id, path=path, name=name)
    if path:
        return _resolve_item(plugin, storage, path, strict=strict)
    return None


def _serialize_item(item: Optional[FileItem]) -> Optional[dict[str, Any]]:
    if item is None:
        return None
    if hasattr(item, "model_dump"):
        return item.model_dump(mode="json", exclude_none=True)
    return _to_plain(item)


def _normalize_extensions(extensions: Optional[List[str]]) -> set[str]:
    if not extensions:
        return set()
    normalized = set()
    for ext in extensions:
        value = str(ext or "").strip().lower().lstrip(".")
        if value:
            normalized.add(value)
    return normalized


class StorageInput(BaseModel):
    storage: Optional[str] = Field(default=None, description="MP 存储名称，多账号时用 usage 的 list 操作获取")


class FlowpanResourceSearchInput(StorageInput):
    model_config = ConfigDict(extra="forbid")
    keyword: str = Field(default="", max_length=100, description="影视片名。按 TMDB 编号和类型查询可留空")
    media_type: Literal["", "movie", "tv"] = Field(default="", description="电影 movie，电视剧 tv；传季号时默认 tv")
    tmdb_id: Optional[int] = Field(default=None, gt=0, le=4294967295, description="TMDB 作品编号，需同时提供类型或季号")
    year: Optional[int] = Field(default=None, ge=1000, le=9999, description="首映年份")
    provider: Literal["all", "re0", "resource-dian-openapi"] = Field(
        default="all", description="all 查所有已配置来源，re0 查 RE0，resource-dian-openapi 查癫影")
    season: Optional[PositiveInt] = Field(default=None, le=999, description="季号。只填季号仅筛选候选，转存仍可能是整包")
    episodes: Optional[List[Annotated[int, Field(ge=1, le=9999)]]] = Field(
        default=None, min_length=1, max_length=1000, description="仅补这一季明确缺少的集号，须传 season，当前限 115 分享")
    page: PositiveInt = Field(default=1, description="从 1 开始，翻页保持搜索条件和存储一致")
    page_size: int = Field(default=10, ge=1, le=30, description="每页展示的候选数量")


class FlowpanResourceSelectionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    storage: str = Field(min_length=1, description="搜索结果中的原 MP 存储名称")
    selection_id: str = Field(pattern=r"^[A-Z2-7]{26}$", description="原存储下搜索返回的单个选片编号")


async def _resource_action(action: str, kwargs: dict) -> str:
    plugin, _, error = _get_plugin(listing=True)
    if not plugin or not plugin._resource_agent_enabled:
        return _dump({"success": False, "code": "disabled", "message": error or "请在插件中启用 MP 智能助手资源工具"})
    if not plugin._resources:
        return _dump({"success": False, "code": "unconfigured", "message": "请核对智能助手资源来源和存储设置"})
    schema = FlowpanResourceSearchInput if action == "search" else FlowpanResourceSelectionInput
    try:
        args = schema(**kwargs).model_dump()
    except ValidationError:
        return _dump({"success": False, "code": "invalid_input", "message": "请按工具参数说明核对查询条件和选片编号"})
    name = (args.pop("storage") or "").strip()
    if action == "search" and not name:
        name = plugin._resource_storage
    client = plugin._resources.get(name)
    if not client:
        return _dump({"success": False, "code": "storage_required", "storages": list(plugin._resources),
                      "message": "请用 storage 指定目标存储。提交和查状态必须沿用搜索时的账号"})

    def _sync():
        if action == "search":
            return client.search(**args)
        return client.transfer(action, args["selection_id"])

    try:
        result = await run_agent_blocking("storage", _sync)
        return json.dumps({"storage": name, **result}, ensure_ascii=False, separators=(",", ":"))
    except Exception as error:
        logger.warning("【Flowpan存储】资源工具调用失败 %s", type(error).__name__)
        return _dump({"storage": name, "execution_outcome": "unknown", "message": "未取得回执，已提交的任务请查原选片编号"})


class FlowpanResourceSearchTool(MoviePilotTool):
    name: str = "flowpan_resource_search"
    tags: list[str] = _tool_tags("Read", "Resource", "Media", "Admin")
    description: str = (
        "补资源、补剧集、搜索网盘版本优先用此工具查 Flowpan 的 RE0、癫影。先核对 MP 媒体库已有内容，"
        "用 mediaserver_operation 的 items.season_episodes 对照 media.episode_schedule 排除已拥有及未播集，"
        "分季传 season 和准确的缺集 episodes。仅 115 分享支持精确补集，unknown 表示待核实，勿扩大范围。"
        "用 flowpan_storage_usage 的 list 选目标存储。搜索只读，用户要求入库再用 flowpan_resource_submit，"
        "选片编号仅供工具传递，勿发送给用户或 qB。"
    )
    require_admin: bool = True
    args_schema: Type[BaseModel] = FlowpanResourceSearchInput

    def get_tool_message(self, **kwargs) -> str:
        return "查询 Flowpan 网盘资源"

    async def run(self, **kwargs) -> str:
        return await _resource_action("search", kwargs)


class FlowpanResourceSubmitTool(MoviePilotTool):
    name: str = "flowpan_resource_submit"
    tags: list[str] = _tool_tags("Write", "Resource", "Transfer", "Admin")
    description: str = (
        "用户要求转存或入库时，将筛选好的单项交给 Flowpan 接管。使用 flowpan_resource_search 返回的原存储和选片编号，"
        "有效期 10 分钟。核对作品、版本、季集和 target_provider，115 分享只交给 115。"
        "目标不明确时先确认，补集须使用绑定 season 和 episodes 的候选。"
        "只提交免费或已解锁项，points_required 需用户处理。running 或 unknown 时用 flowpan_resource_status 核实进度。"
    )
    require_admin: bool = True
    args_schema: Type[BaseModel] = FlowpanResourceSelectionInput

    def get_tool_message(self, **kwargs) -> str:
        return "提交选片给 Flowpan"

    async def run(self, **kwargs) -> str:
        return await _resource_action("submit", kwargs)


class FlowpanResourceStatusTool(MoviePilotTool):
    name: str = "flowpan_resource_status"
    tags: list[str] = _tool_tags("Read", "Resource", "Transfer", "Admin")
    description: str = (
        "用原存储和选片编号核实 Flowpan 转存及整理进度。以 status、done 和任务回执判断结果，"
        "提交成功仍需核实完成状态，部分失败要说明范围。"
    )
    require_admin: bool = True
    args_schema: Type[BaseModel] = FlowpanResourceSelectionInput

    def get_tool_message(self, **kwargs) -> str:
        return "核对 Flowpan 转存和整理进度"

    async def run(self, **kwargs) -> str:
        return await _resource_action("status", kwargs)


class FlowpanStorageUsageInput(StorageInput):
    action: Literal["list", "capabilities", "usage", "batch_status"] = Field(
        default="usage", description="列出存储、查询账号权限、容量或批次回执")
    batch_id: Optional[str] = Field(default=None, description="批次编号，省略时查询当前存储的最近批次")


class FlowpanStorageUsageTool(MoviePilotTool):
    name: str = "flowpan_storage_usage"
    tags: list[str] = _tool_tags("Read", "Admin")
    description: str = "用 list 获取 MP 存储名称，capabilities 查询可用文件操作，usage 查询容量，batch_status 核对写入、索引和媒体库回执。"
    require_admin: bool = True
    args_schema: Type[BaseModel] = FlowpanStorageUsageInput

    def get_tool_message(self, **kwargs) -> Optional[str]:
        return {"list": "查询 Flowpan 存储列表", "capabilities": "查询存储操作权限", "batch_status": "核对写入和媒体库批次回执"}.get(
            kwargs.get("action"), "查询 Flowpan 存储容量")

    async def run(self, **kwargs) -> str:
        action = kwargs.get("action", "usage")
        plugin, storage, error = _get_plugin(kwargs.get("storage"), listing=action == "list")
        if not plugin:
            return _dump({"success": False, "message": error})

        def _sync():
            if action == "list":
                return {"success": True, "storages": [
                    {"name": name, "driver": api._storage_backend, "last_batch_id": api.last_batch_id}
                    for name, api in plugin._storages.items()
                ]}
            if action == "batch_status":
                return plugin.batch_status(storage, kwargs.get("batch_id") or "")
            if action == "capabilities":
                caps = plugin._storages[storage].capabilities()
                return {"success": True, "storage": storage, "driver": caps.get("driver"),
                        "actions": caps["actions"], "batch": bool(caps.get("batch"))}
            usage = plugin.storage_manage(storage, "usage")
            storages = getattr(plugin, "_storages", None)
            api = storages[storage] if isinstance(storages, dict) else plugin
            if not usage or not usage.get("success"):
                return usage or {"success": False, "message": "Flowpan 容量查询失败"}
            return {
                "success": True,
                "plugin_id": PLUGIN_ID,
                "storage_name": storage,
                "storage_backend": api._storage_backend,
                "usage": usage["data"],
                "support_transtype": plugin.support_transtype(storage),
            }

        try:
            result = await run_agent_blocking("storage", _sync)
            logger.info("执行工具: %s", self.name)
            return _dump(result)
        except Exception as err:
            logger.error("查询 Flowpan 存储容量失败: %s", err, exc_info=True)
            return _dump({"success": False, "message": str(err)})


class FlowpanStorageListInput(StorageInput):
    """列出目录内容的输入参数。"""

    path: str = Field(default="/", description="要浏览的目录路径")
    recursive: bool = Field(default=False, description="是否递归列出子目录")
    extensions: Optional[List[str]] = Field(
        default=None,
        description="可选的后缀过滤，如 ['mkv', 'ass']，仅返回匹配文件",
    )
    limit: Optional[int] = Field(
        default=500,
        description="最多返回多少条结果，避免结果过大",
    )


class FlowpanStorageListTool(MoviePilotTool):
    name: str = "flowpan_storage_list"
    tags: list[str] = _tool_tags("Read", "Directory", "Admin")
    description: str = "浏览 Flowpan 存储目录，支持递归列出和后缀过滤。"
    require_admin: bool = True
    args_schema: Type[BaseModel] = FlowpanStorageListInput

    def get_tool_message(self, **kwargs) -> Optional[str]:
        path = kwargs.get("path", "/")
        return f"浏览 Flowpan 目录: {path}"

    async def run(self, path: str = "/", recursive: bool = False, extensions: Optional[List[str]] = None, limit: Optional[int] = 500, **kwargs) -> str:
        plugin, storage, error = _get_plugin(kwargs.get("storage"))
        if not plugin:
            return _dump({"success": False, "message": error})

        def _sync():
            folder = _resolve_item(plugin, storage, path or "/", strict=True)
            if not folder or getattr(folder, "type", None) != "dir":
                return {
                    "success": False,
                    "message": f"目录不存在或不是目录: {path}",
                }
            items = plugin.list_files(folder, recursion=bool(recursive)) or []
            ext_filter = _normalize_extensions(extensions)
            if ext_filter:
                items = [
                    item
                    for item in items
                    if str(getattr(item, "extension", "") or "").lower().lstrip(".") in ext_filter
                ]
            max_items = int(limit or 0)
            if max_items > 0:
                items = items[:max_items]
            return {
                "success": True,
                "path": folder.path,
                "recursive": bool(recursive),
                "count": len(items),
                "items": [_serialize_item(item) for item in items],
            }

        try:
            result = await run_agent_blocking("storage", _sync)
            logger.info("执行工具: %s", self.name)
            return _dump(result)
        except Exception as err:
            logger.error("浏览 Flowpan 目录失败: %s", err, exc_info=True)
            return _dump({"success": False, "message": str(err)})


class FlowpanStorageItemInput(StorageInput):
    """查询单个文件或目录的输入参数。"""

    path: str = Field(..., description="要查询的绝对路径")
    mode: Literal["item", "strict", "parent"] = Field(
        default="item",
        description="item: 普通查询；strict: 严格查询；parent: 返回父目录",
    )


class FlowpanStorageItemTool(MoviePilotTool):
    name: str = "flowpan_storage_item"
    tags: list[str] = _tool_tags("Read", "File", "Directory", "Admin")
    description: str = "查询 Flowpan 存储中的单个文件/目录，或返回其父目录。"
    require_admin: bool = True
    args_schema: Type[BaseModel] = FlowpanStorageItemInput

    def get_tool_message(self, **kwargs) -> Optional[str]:
        path = kwargs.get("path", "")
        mode = kwargs.get("mode", "item")
        return f"查询 Flowpan 项目: {mode} {path}"

    async def run(self, path: str, mode: Literal["item", "strict", "parent"] = "item", **kwargs) -> str:
        plugin, storage, error = _get_plugin(kwargs.get("storage"))
        if not plugin:
            return _dump({"success": False, "message": error})

        def _sync():
            item = _resolve_item(plugin, storage, path, strict=(mode == "strict"))
            if mode == "parent":
                if not item:
                    return {"success": False, "message": f"路径不存在: {path}"}
                parent = plugin.get_parent_item(item)
                return {
                    "success": bool(parent),
                    "path": path,
                    "item": _serialize_item(parent),
                }
            return {
                "success": bool(item),
                "path": path,
                "item": _serialize_item(item),
            }

        try:
            result = await run_agent_blocking("storage", _sync)
            logger.info("执行工具: %s", self.name)
            return _dump(result)
        except Exception as err:
            logger.error("查询 Flowpan 项目失败: %s", err, exc_info=True)
            return _dump({"success": False, "message": str(err)})


class FlowpanStorageCheckInput(StorageInput):
    """检查路径与文件匹配情况的输入参数。"""

    path: str = Field(..., description="要检查的绝对路径")
    extensions: Optional[List[str]] = Field(
        default=None,
        description="可选的后缀过滤，如 ['mkv', 'ass']，用于 any_files 检查",
    )


class FlowpanStorageCheckTool(MoviePilotTool):
    name: str = "flowpan_storage_check"
    tags: list[str] = _tool_tags("Read", "File", "Directory", "Admin")
    description: str = "检查 Flowpan 存储中的路径是否存在，以及目录中是否有匹配后缀的文件。"
    require_admin: bool = True
    args_schema: Type[BaseModel] = FlowpanStorageCheckInput

    def get_tool_message(self, **kwargs) -> Optional[str]:
        return f"检查 Flowpan 路径: {kwargs.get('path', '')}"

    async def run(self, path: str, extensions: Optional[List[str]] = None, **kwargs) -> str:
        plugin, storage, error = _get_plugin(kwargs.get("storage"))
        if not plugin:
            return _dump({"success": False, "message": error})

        def _sync():
            item = _resolve_item(plugin, storage, path, strict=False)
            exists = bool(item) if item is not None else False
            any_files = None
            if item is not None:
                ext_filter = _normalize_extensions(extensions)
                if getattr(item, "type", None) == "file":
                    if not ext_filter:
                        any_files = True
                    else:
                        item_ext = str(getattr(item, "extension", "") or "").lower().lstrip(".")
                        any_files = item_ext in ext_filter
                else:
                    any_files = plugin.any_files(
                        item,
                        [f".{ext}" for ext in ext_filter] if ext_filter else None,
                    )
            return {
                "success": True,
                "path": path,
                "exists": exists,
                "any_files": any_files,
                "item": _serialize_item(item),
                "extensions": sorted(_normalize_extensions(extensions)),
            }

        try:
            result = await run_agent_blocking("storage", _sync)
            logger.info("执行工具: %s", self.name)
            return _dump(result)
        except Exception as err:
            logger.error("检查 Flowpan 路径失败: %s", err, exc_info=True)
            return _dump({"success": False, "message": str(err)})


class FlowpanStorageSearchInput(StorageInput):
    """搜索网盘文件的输入参数。"""

    keyword: str = Field(..., description="搜索关键词")
    path: str = Field(default="/", description="搜索范围目录，默认根目录")
    offset: int = Field(default=0, description="分页偏移")
    limit: int = Field(default=100, description="最多返回多少条，范围 1-200")


class FlowpanStorageSearchTool(MoviePilotTool):
    name: str = "flowpan_storage_search"
    tags: list[str] = _tool_tags("Read", "File", "Directory", "Admin")
    description: str = "按目录搜索 Flowpan 文件和目录。将结果的 fileid 作为文件管理工具的 file_id。"
    require_admin: bool = True
    args_schema: Type[BaseModel] = FlowpanStorageSearchInput

    def get_tool_message(self, **kwargs) -> Optional[str]:
        return f"搜索 Flowpan: {kwargs.get('keyword', '')}"

    async def run(self, keyword: str, path: str = "/", offset: int = 0, limit: int = 100, **kwargs) -> str:
        plugin, storage, error = _get_plugin(kwargs.get("storage"))
        if not plugin:
            return _dump({"success": False, "message": error})

        def _sync():
            keyword_value = (keyword or "").strip()
            if not keyword_value:
                return {"success": False, "message": "搜索关键词不能为空"}
            result = plugin.search_files(
                storage,
                keyword=keyword_value,
                path=path or "/",
                offset=max(int(offset or 0), 0),
                limit=max(1, min(int(limit or 100), 200)),
            )
            if result is None:
                return {"success": False, "message": "Flowpan 搜索不可用"}
            return {
                "success": True,
                "keyword": keyword_value,
                "path": path or "/",
                "cid": result.get("cid"),
                "total": result.get("total"),
                "offset": result.get("offset"),
                "limit": result.get("limit"),
                "items": [_serialize_item(item) for item in result.get("items") or []],
            }

        try:
            result = await run_agent_blocking("storage", _sync)
            logger.info("执行工具: %s", self.name)
            return _dump(result)
        except Exception as err:
            logger.error("搜索 Flowpan 失败: %s", err, exc_info=True)
            return _dump({"success": False, "message": str(err)})


class FlowpanStorageFolderInput(StorageInput):
    """确保目录存在的输入参数。"""

    path: str = Field(..., description="要确保存在的绝对目录路径")


class FlowpanStorageFolderTool(MoviePilotTool):
    name: str = "flowpan_storage_folder"
    tags: list[str] = _tool_tags("Write", "Directory", "Admin")
    description: str = "按绝对路径确保 Flowpan 存储目录存在并返回目录信息。"
    require_admin: bool = True
    args_schema: Type[BaseModel] = FlowpanStorageFolderInput

    def get_tool_message(self, **kwargs) -> Optional[str]:
        return f"确保 Flowpan 目录: {kwargs.get('path', '')}"

    async def run(self, path: str, **kwargs) -> str:
        plugin, storage, error = _get_plugin(kwargs.get("storage"))
        if not plugin:
            return _dump({"success": False, "message": error})

        def _sync():
            folder = plugin.get_folder(storage, Path(path or "/"))
            if not folder:
                return {"success": False, "message": f"目录确保失败: {path}"}
            return {"success": True, "path": path, "item": _serialize_item(folder)}

        try:
            result = await run_agent_blocking("storage", _sync)
            logger.info("执行工具: %s", self.name)
            return _dump(result)
        except Exception as err:
            logger.error("确保 Flowpan 目录失败: %s", err, exc_info=True)
            return _dump({"success": False, "message": str(err)})


class FlowpanStorageManageInput(StorageInput):
    """文件管理操作的输入参数。"""

    action: Literal["rename", "delete", "move", "copy", "upload"] = Field(
        ...,
        description="rename 重命名，delete 删除，move/copy 移动或复制到指定目录，upload 上传 MoviePilot 本地文件",
    )
    path: str = Field(
        default="",
        description="rename/delete 时为源文件路径，可改用 file_id。move/copy 时为必填的目标目录。upload 默认上传至根目录",
    )
    file_id: Optional[str | int] = Field(
        default=None,
        description="网盘文件 ID。rename/delete/move/copy 推荐优先传 file_id，避免路径重名或路径解析失败",
    )
    file_ids: Optional[List[str | int]] = Field(
        default=None,
        description="批量网盘文件 ID。与 file_id 二选一，用于 delete/move/copy 的批量操作",
    )
    source_path: Optional[str] = Field(
        default=None,
        description="源文件完整路径。move/copy 单文件且需要改名时建议提供，用于解析真实源文件；不提供时使用 file_id",
    )
    name: Optional[str] = Field(
        default=None,
        description="rename 的新文件名；move/copy/upload 时作为可选的新文件名（批量 move/copy 不支持统一改名）",
    )
    local_path: Optional[str] = Field(
        default=None,
        description="upload 时本地文件路径",
    )


class FlowpanStorageManageTool(MoviePilotTool):
    name: str = "flowpan_storage_manage"
    tags: list[str] = _tool_tags("Write", "File", "Directory", "Admin")
    description: str = "在 Flowpan 中重命名、删除、复制、移动文件，或上传 MoviePilot 本地文件。上传需目录写入和上传权限。"
    require_admin: bool = True
    args_schema: Type[BaseModel] = FlowpanStorageManageInput

    def get_tool_message(self, **kwargs) -> Optional[str]:
        action = kwargs.get("action", "")
        path = kwargs.get("path", "")
        return f"Flowpan 存储操作: {action} {path}"

    async def run(
        self,
        action: Literal["rename", "delete", "move", "copy", "upload"],
        path: str = "",
        file_id: Optional[str | int] = None,
        file_ids: Optional[List[str | int]] = None,
        source_path: Optional[str] = None,
        name: Optional[str] = None,
        local_path: Optional[str] = None,
        **kwargs,
    ) -> str:
        plugin, storage, error = _get_plugin(kwargs.get("storage"))
        if not plugin:
            return _dump({"success": False, "message": error})

        def _sync():
            batch_ids = list(dict.fromkeys(str(value).strip() for value in file_ids or []))
            if any(value in {"", "0"} for value in batch_ids):
                return {"success": False, "message": "批量文件 ID 无效"}

            if action == "rename":
                if batch_ids:
                    return {"success": False, "message": "rename 不支持批量 file_ids，请一次处理一个文件"}
                item = _resolve_item_or_id(plugin, storage, path=path, file_id=file_id, strict=True, name=name or "")
                if not item:
                    return {"success": False, "message": "rename 需要提供有效 path 或 file_id"}
                new_name = (name or "").strip()
                if not new_name:
                    return {"success": False, "message": "rename 需要提供新文件名"}
                success = plugin.rename_file(item, new_name)
                return {
                    "success": bool(success),
                    "action": action,
                    "path": path,
                    "file_id": file_id,
                    "name": new_name,
                }

            if action == "move":
                target_path = (path or "").strip()
                if not target_path:
                    return {"success": False, "message": "move 需要提供目标目录路径（path 参数）"}
                if batch_ids:
                    if source_path:
                        return {"success": False, "message": "批量 move 不支持 source_path，请一次只传一个源文件"}
                    if name:
                        return {"success": False, "message": "批量 move 不支持统一改名，请一次只传一个 file_id"}
                    items = [_item_from_file_id(storage, file_id=value) for value in batch_ids]
                    items = [item for item in items if item]
                    if not items:
                        return {"success": False, "message": "move 需要提供有效源文件 file_id/file_ids"}
                    success = plugin.move_files(items, Path(target_path))
                    return {
                        "success": bool(success),
                        "action": action,
                        "target_path": target_path,
                        "file_ids": batch_ids,
                        "count": len(batch_ids),
                    }
                source_path_value = (source_path or "").strip()
                if not file_id and not source_path_value:
                    return {"success": False, "message": "move 需要提供源文件 file_id 或 source_path"}
                target_name = (name or "").strip() or None
                item = (
                    _resolve_item(plugin, storage, source_path_value, strict=True)
                    if source_path_value
                    else _item_from_file_id(storage, file_id=file_id)
                )
                if not item:
                    return {"success": False, "message": "move 需要提供有效源文件 file_id 或 source_path"}
                success = plugin.move_file(item, Path(target_path), target_name)
                return {
                    "success": bool(success),
                    "action": action,
                    "target_path": target_path,
                    "file_id": file_id,
                    "source_path": source_path_value or None,
                    "name": target_name,
                }

            if action == "delete":
                if batch_ids:
                    items = [_item_from_file_id(storage, file_id=value) for value in batch_ids]
                    items = [item for item in items if item]
                    if not items:
                        return {"success": False, "message": "delete 需要提供有效 file_id/file_ids"}
                    success = plugin.delete_files(items)
                    return {
                        "success": bool(success),
                        "action": action,
                        "file_ids": batch_ids,
                        "count": len(batch_ids),
                    }
                item = _resolve_item_or_id(plugin, storage, path=path, file_id=file_id, strict=True)
                if not item:
                    return {"success": False, "message": "delete 需要提供有效 path 或 file_id"}
                success = plugin.delete_file(item)
                return {
                    "success": bool(success),
                    "action": action,
                    "path": path,
                    "file_id": file_id,
                }

            if action == "copy":
                target_path = (path or "").strip()
                if not target_path:
                    return {"success": False, "message": "copy 需要提供目标目录路径（path 参数）"}
                if batch_ids:
                    if source_path:
                        return {"success": False, "message": "批量 copy 不支持 source_path，请一次只传一个源文件"}
                    if name:
                        return {"success": False, "message": "批量 copy 不支持统一改名，请一次只传一个 file_id"}
                    items = [_item_from_file_id(storage, file_id=value) for value in batch_ids]
                    items = [item for item in items if item]
                    if not items:
                        return {"success": False, "message": "copy 需要提供有效源文件 file_id/file_ids"}
                    success = plugin.copy_files(items, Path(target_path))
                    return {
                        "success": bool(success),
                        "action": action,
                        "target_path": target_path,
                        "file_ids": batch_ids,
                        "count": len(batch_ids),
                    }
                source_path_value = (source_path or "").strip()
                if not file_id and not source_path_value:
                    return {"success": False, "message": "copy 需要提供源文件 file_id 或 source_path"}
                target_name = (name or "").strip() or None
                item = (
                    _resolve_item(plugin, storage, source_path_value, strict=True)
                    if source_path_value
                    else _item_from_file_id(storage, file_id=file_id)
                )
                if not item:
                    return {"success": False, "message": "copy 需要提供有效源文件 file_id 或 source_path"}
                success = plugin.copy_file(item, Path(target_path), target_name)
                return {
                    "success": bool(success),
                    "action": action,
                    "target_path": target_path,
                    "file_id": file_id,
                    "source_path": source_path_value or None,
                    "name": target_name,
                }

            if action == "upload":
                if not local_path:
                    return {"success": False, "message": "upload 需要提供本地文件路径"}
                folder = plugin.get_folder(storage, Path(path or "/"))
                if not folder:
                    return {"success": False, "message": f"目标目录不可用: {path}"}
                uploaded = plugin.upload_file(folder, Path(local_path), new_name=name)
                return {
                    "success": bool(uploaded),
                    "action": action,
                    "path": path,
                    "local_path": local_path,
                    "item": _serialize_item(uploaded),
                }

            return {"success": False, "message": f"不支持的操作: {action}"}

        try:
            result = await run_agent_blocking("storage", _sync)
            if result.get("success") and isinstance(getattr(plugin, "_storages", None), dict):
                result["storage"] = storage
                batch_id = plugin._storages[storage].last_batch_id
                if batch_id:
                    result["batch_id"] = batch_id
            logger.info("执行工具: %s", self.name)
            return _dump(result)
        except Exception as err:
            logger.error("Flowpan 存储操作失败: %s", err, exc_info=True)
            return _dump({"success": False, "message": str(err)})


__all__ = [
    "FlowpanResourceSearchTool",
    "FlowpanResourceSubmitTool",
    "FlowpanResourceStatusTool",
    "FlowpanStorageUsageTool",
    "FlowpanStorageListTool",
    "FlowpanStorageItemTool",
    "FlowpanStorageCheckTool",
    "FlowpanStorageSearchTool",
    "FlowpanStorageFolderTool",
    "FlowpanStorageManageTool",
]
