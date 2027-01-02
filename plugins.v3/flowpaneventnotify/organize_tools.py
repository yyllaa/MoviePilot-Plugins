"""Account-scoped Flowpan organization tools for the MoviePilot administrator."""

import json
import re
import uuid
from typing import Annotated, Optional, Type

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from app.agent.tools.base import MoviePilotTool, run_agent_blocking
from app.sdk.logging import logger

from .agent_tools import StorageInput, _dump, _get_plugin, _tool_tags
from .resource_search import _error_code, _failure, _public_text, agent_client


RecordID = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,18}$")]
RecordIDs = Annotated[list[RecordID], Field(min_length=1, max_length=30)]
TASK_PATTERN = r"^[A-Z2-7]{26}$"


class OrganizeListInput(StorageInput):
    model_config = ConfigDict(extra="forbid")
    record_ids: Optional[RecordIDs] = Field(default=None, description="按原存储的整理记录编号查询，省略时分页列出")
    page: int = Field(default=1, ge=1, le=100000, description="从 1 开始")
    page_size: int = Field(default=20, ge=1, le=50, description="每页记录数")


class CompletedInput(OrganizeListInput):
    query: Optional[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]] = Field(
        default=None, description="按片名查找已完成记录，最多 120 字；翻页保持片名和存储一致",
    )


class RecordsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    storage: str = Field(min_length=1, description="查询失败记录时返回的原 MP 存储名称")
    record_ids: RecordIDs = Field(description="flowpan_organize_failures 返回的记录 id，1 至 30 个，按字符串传入")


class CompletedRecordsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    storage: str = Field(min_length=1, description="查询已完成记录时返回的原 MP 存储名称")
    record_ids: RecordIDs = Field(description="flowpan_organize_completed 返回的记录 id，1 至 30 个，按字符串传入")


class RetryInput(RecordsInput):
    recognition_name: Optional[str] = Field(
        default=None, min_length=1, max_length=180, pattern=r"^[^/\\\x00-\x1f]+$",
        description="仅单条记录需要纠正片名时填写识别名称，可带季集号，禁止填写路径",
    )


class StatusInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    storage: str = Field(min_length=1, description="发起重试或重新整理的原 MP 存储名称")
    task_id: str = Field(pattern=TASK_PATTERN, description="flowpan_organize_retry 或 flowpan_organize_reorganize 返回的批次 task_id")


PERMISSIONS = {
    "failures": "organize_read", "status": "organize_retry 或 organize_reorganize", "completed": "organize_history",
    "retry": "organize_retry", "delete": "organize_delete",
    "reorganize": "organize_reorganize", "delete_completed": "organize_delete_completed",
}
WRITE_ACTIONS = {"retry", "delete", "reorganize", "delete_completed"}
LIST_ACTIONS = {"failures", "completed"}
ITEM_STATES = {
    "failures": {"failed", "recognition_pending", "interrupted"},
    "completed": {"moved", "skipped"},
    "retry": {"submitted", "failed"},
    "reorganize": {"submitted", "failed"},
    "delete": {"deleted", "failed"},
    "delete_completed": {"deleted", "failed"},
    "status": {"queued", "running", "succeeded", "failed"},
}
RECORD_TEXT_FIELDS = {
    "file_name": 180, "parent_name": 100, "group_name": 100, "media_kind": 24,
    "updated_at": 40, "delete_blocked_reason": 120,
}
LIST_TEXT_FIELDS = {
    "failures": {**RECORD_TEXT_FIELDS, "reason": 240, "error_category": 48},
    "completed": {**RECORD_TEXT_FIELDS, "new_name": 180, "title": 100},
}


def _record_details(action, row):
    fields = LIST_TEXT_FIELDS.get(action, {"message": 240, "outcome": 48})
    item = {"id": row["id"], "status": row["status"]}
    for field, limit in fields.items():
        value = row.get(field)
        if _public_text(value):
            item[field] = " ".join(value.split())[:limit]
    if action in LIST_ACTIONS:
        item["can_delete"] = row.get("can_delete") is True
        if action == "completed":
            item["can_reorganize"] = row.get("can_reorganize") is True
        else:
            item["can_retry"] = row.get("can_retry") is True
            item["recognition_actionable"] = row.get("recognition_actionable") is True
        for field in ("season", "episode", "season_num", "episode_num", "size_bytes"):
            value = row.get(field)
            if type(value) is int and value >= 0:
                item[field] = value
        if re.fullmatch(r"[1-9][0-9]{0,19}", str(row.get("tmdb_id"))):
            item["tmdb_id"] = str(row["tmdb_id"])
    elif isinstance(row.get("record_deleted"), bool):
        item["record_deleted"] = row["record_deleted"]
    return item


def _organize_result(action, data, args):
    """Keep only the requested records and bounded fields from the SDK response."""
    rows = data.get("items")
    allowed = set(args.get("record_ids", []))
    if not isinstance(rows, list) or len(rows) > args.get("page_size", 30):
        raise ValueError("Unexpected organization receipt")
    items = []
    seen = set()
    for row in rows:
        key = row["id"]
        if not re.fullmatch(r"[1-9][0-9]{0,18}", key) or key in seen or (allowed and key not in allowed):
            raise ValueError("Unexpected organization record ID")
        seen.add(key)
        if row.get("status") not in ITEM_STATES[action]:
            raise ValueError("Unexpected organization record status")
        items.append(_record_details(action, row))

    result = {"items": items}
    if action in LIST_ACTIONS:
        page = data.get("page", args["page"])
        if type(data.get("total")) is not int or data["total"] < len(items) or type(page) is not int or page < 1:
            raise ValueError("Invalid organization page")
        result.update(success=True, total=data["total"], page=page, page_size=args["page_size"],
                      has_more=page * args["page_size"] < data["total"])
    elif action in WRITE_ACTIONS:
        if seen != allowed:
            raise ValueError("Incomplete organization receipt")
        submitted = sum(item["status"] == "submitted" for item in items)
        if submitted:
            if not re.fullmatch(TASK_PATTERN, data["task_id"]):
                raise ValueError("Invalid organization task ID")
            result.update(status="running", task_id=data["task_id"], submitted_count=submitted,
                          execution_outcome="pending", done=False)
        else:
            deleted = sum(item["status"] == "deleted" for item in items)
            success = deleted == len(items)
            status = "completed" if success else "partial" if deleted else "failed"
            result.update(status=status, success=success, done=True, execution_outcome="succeeded" if success else "failed")
    else:
        outcomes = {"running": "pending", "completed": "succeeded", "failed": "failed", "partial": "failed"}
        status = data["status"]
        if not items or data.get("task_id", args["task_id"]) != args["task_id"] or status not in outcomes:
            raise ValueError("Unexpected organization task status")
        result.update(task_id=args["task_id"], status=status, done=status != "running", execution_outcome=outcomes[status])
        if result["done"]:
            result["success"] = status == "completed"
            result["moved_count"] = sum(item.get("outcome") == "moved" for item in items if item["status"] == "succeeded")
    return result


async def _organize(action, schema, kwargs):
    plugin, _, error = _get_plugin(listing=True)
    if not plugin or not plugin._resource_agent_enabled:
        return _dump(_failure("disabled", error or "请启用 MP 智能助手资源和整理工具"))
    try:
        args = schema(**kwargs).model_dump(exclude_none=True)
    except ValidationError:
        return _dump(_failure("invalid_input", "请核对原存储、整理记录编号、任务编号或查询范围"))
    storage = args.pop("storage", "").strip()
    if not storage and action in LIST_ACTIONS:
        storage = plugin._resource_storage
    api = plugin._storages.get(storage)
    if not api:
        return _dump({**_failure("storage_required", "请从 storages 选择原存储名称填入 storage"),
                      "storages": list(plugin._storages)})
    if "record_ids" in args:
        args["record_ids"] = list(dict.fromkeys(args["record_ids"]))
        if action in LIST_ACTIONS and "page_size" not in kwargs:
            args["page_size"] = max(args["page_size"], len(args["record_ids"]))
    if "recognition_name" in args:
        args["recognition_name"] = args["recognition_name"].strip()
        if not args["recognition_name"] or len(args["record_ids"]) != 1:
            return _dump(_failure("invalid_input", "纠正片名时请只提交一条记录并填写有效识别名称"))

    def send():
        client = agent_client(api._client)
        key = uuid.uuid4().hex if action in WRITE_ACTIONS else ""
        return client.call(f"organize/{action}", args, timeout=15, idempotency_key=key).result

    try:
        data = await run_agent_blocking("storage", send)
        result = _organize_result(action, data, args)
    except Exception as exc:
        code = _error_code(exc)
        if code == 401:
            result = _failure("unauthorized", "请核对原存储账号的外部 API 地址和 Token")
        elif code == 403:
            result = _failure("permission_denied", f"请给原存储账号的外部 API 开启 {PERMISSIONS[action]} 权限")
        elif code == 400:
            result = _failure("invalid_input", "请核对原存储、记录编号、识别名称和查询条件")
        elif code == 404:
            result = _failure("not_found", "请核对原存储、任务编号及 Flowpan 服务版本")
        elif code == 409:
            result = _failure("organize_conflict", "请核对原账号的授权和整理记录。已有批次时只查询原任务进度，勿重复提交")
        elif code == 410:
            result = _failure("receipt_expired", "整理回执已过期，请停止轮询并核对原存储的整理记录，勿重复提交")
        else:
            logger.warning("【Flowpan存储】整理工具 %s 未取得完整回执 %s", action, type(exc).__name__)
            result = _failure("receipt_unknown", "请用原存储核对整理记录或查询原任务进度，勿重复提交")
            result["execution_outcome"] = "unknown"
    return json.dumps({"storage": storage, **result}, ensure_ascii=False, separators=(",", ":"))


class FlowpanOrganizeFailuresTool(MoviePilotTool):
    name: str = "flowpan_organize_failures"
    tags: list[str] = _tool_tags("Read", "Media", "Transfer", "Admin")
    description: str = (
        "查 Flowpan 媒体整理失败、待识别或异常中断的记录和具体原因。用 error_category 和 reason 诊断。"
        "仅有 S01E03 等集号时，用 parent_name、group_name、tmdb_id 和季集信息核对作品。"
        "记录 id 仅用于整理工具。仅检查问题时到此为止。用户要求重试或清记录时按 can_retry 或 can_delete "
        "筛选原存储和指定范围，按 has_more 先收齐各页编号再分批操作，避免翻页漏项。"
    )
    require_admin: bool = True
    args_schema: Type[BaseModel] = OrganizeListInput

    def get_tool_message(self, **kwargs) -> str:
        return "查询 Flowpan 整理失败原因"

    async def run(self, **kwargs) -> str:
        return await _organize("failures", self.args_schema, kwargs)


class FlowpanOrganizeCompletedTool(MoviePilotTool):
    name: str = "flowpan_organize_completed"
    tags: list[str] = _tool_tags("Read", "Media", "Transfer", "Admin")
    description: str = (
        "查询 Flowpan 整理已完成记录，包括 moved、skipped。指定片名时传 query，按 title、new_name、父目录和季集核对作品。"
        "按 has_more 收齐原存储中符合用户范围的编号。重新整理按 can_reorganize 选择，交给 flowpan_organize_reorganize。"
        "仅清已完成记录按 can_delete 选择，交给 flowpan_organize_delete_completed。"
    )
    require_admin: bool = True
    args_schema: Type[BaseModel] = CompletedInput

    def get_tool_message(self, **kwargs) -> str:
        return "核对 Flowpan 已完成整理记录"

    async def run(self, **kwargs) -> str:
        return await _organize("completed", self.args_schema, kwargs)


class FlowpanOrganizeRetryTool(MoviePilotTool):
    name: str = "flowpan_organize_retry"
    tags: list[str] = _tool_tags("Write", "Media", "Transfer", "Admin")
    description: str = (
        "重试失败或待识别的整理任务，提交 flowpan_organize_failures 中可重试的原记录。每批最多 30 条。"
        "若仍需重试，勿先删除失败记录。已完成记录重新整理用 flowpan_organize_reorganize。"
        "单项 recognition_actionable=true 且已核实正确片名和季集时，可用 recognition_name 纠正识别。"
        "submitted 只表示已提交，"
        "用 flowpan_organize_status 查原 task_id 至完成，逐项核对失败原因，勿重复提交。"
    )
    require_admin: bool = True
    args_schema: Type[BaseModel] = RetryInput

    def get_tool_message(self, **kwargs) -> str:
        return "重新整理 Flowpan 失败记录"

    async def run(self, **kwargs) -> str:
        return await _organize("retry", self.args_schema, kwargs)


class FlowpanOrganizeReorganizeTool(MoviePilotTool):
    name: str = "flowpan_organize_reorganize"
    tags: list[str] = _tool_tags("Write", "Media", "Transfer", "Admin")
    description: str = (
        "用户要求重新整理已完成任务，或删记录再重新提交同一任务时，直接使用本工具，一次完成原记录处理和重新整理。"
        "只传 flowpan_organize_completed 中 can_reorganize=true 的原记录，勿先单删、重复转存或操作网盘文件。"
        "失败记录用 flowpan_organize_retry。每批最多 30 条，按原存储分组，跨账号可并行，单账号依次排队。"
        "submitted 表示已受理，用 flowpan_organize_status 查原 task_id 至完成并逐项核对 record_deleted 和 outcome。"
    )
    require_admin: bool = True
    args_schema: Type[BaseModel] = CompletedRecordsInput

    def get_tool_message(self, **kwargs) -> str:
        return "重新整理 Flowpan 已完成任务"

    async def run(self, **kwargs) -> str:
        return await _organize("reorganize", self.args_schema, kwargs)


class FlowpanOrganizeStatusTool(MoviePilotTool):
    name: str = "flowpan_organize_status"
    tags: list[str] = _tool_tags("Read", "Media", "Transfer", "Admin")
    description: str = (
        "用原存储及 flowpan_organize_retry 或 flowpan_organize_reorganize 的 task_id 查询进度。running 时稍后查原编号。"
        "record_deleted 只说明原整理记录是否清除，另看逐项 outcome 核实整理结果。"
        "done=true 时停止查询，partial 时逐项说明处理结果及失败原因。outcome=moved 表示已整理落位，含原目录改名，"
        "skipped、redundant、recognition_pending 分别为跳过、冗余、待识别，勿报为新入库。"
    )
    require_admin: bool = True
    args_schema: Type[BaseModel] = StatusInput

    def get_tool_message(self, **kwargs) -> str:
        return "核实 Flowpan 重新整理结果"

    async def run(self, **kwargs) -> str:
        return await _organize("status", self.args_schema, kwargs)


class FlowpanOrganizeDeleteTool(MoviePilotTool):
    name: str = "flowpan_organize_delete"
    tags: list[str] = _tool_tags("Write", "Media", "Transfer", "Admin")
    description: str = (
        "用户只想清理整理失败记录时，按原存储删除 flowpan_organize_failures 返回且 can_delete=true 的记录。"
        "要重试失败记录时直接用 flowpan_organize_retry，勿先删除。重做已完成记录用 flowpan_organize_reorganize。"
        "每批最多 30 条，逐项核实 deleted。只清整理记录，保留网盘文件，不调用文件删除工具。"
    )
    require_admin: bool = True
    args_schema: Type[BaseModel] = RecordsInput

    def get_tool_message(self, **kwargs) -> str:
        return "清理 Flowpan 整理失败记录"

    async def run(self, **kwargs) -> str:
        return await _organize("delete", self.args_schema, kwargs)


class FlowpanOrganizeDeleteCompletedTool(MoviePilotTool):
    name: str = "flowpan_organize_delete_completed"
    tags: list[str] = _tool_tags("Write", "Media", "Transfer", "Admin")
    description: str = (
        "仅在用户要求单独清理已完成整理记录时，按原存储删除 flowpan_organize_completed 中 can_delete=true 的记录。"
        "每批最多 30 条，逐项核实 deleted，保留网盘文件。若用户还要重做已完成记录，直接用 "
        "flowpan_organize_reorganize，勿先单删。失败记录用 flowpan_organize_delete。"
    )
    require_admin: bool = True
    args_schema: Type[BaseModel] = CompletedRecordsInput

    def get_tool_message(self, **kwargs) -> str:
        return "清理 Flowpan 已完成整理记录"

    async def run(self, **kwargs) -> str:
        return await _organize("delete_completed", self.args_schema, kwargs)
