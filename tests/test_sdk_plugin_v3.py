"""Contract checks for the SDK-backed V3 Flowpan storage plugin."""

import ast
import asyncio
import importlib.util
import json
import sys
import urllib.request
from io import BytesIO
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import BaseModel


ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins.v3" / "flowpaneventnotify"


def test_v3_package_uses_external_api_token_and_no_notification_entrypoints():
    package = json.loads((ROOT / "package.v3.json").read_text(encoding="utf-8"))["FlowpanEventNotify"]
    source = (PLUGIN / "__init__.py").read_text(encoding="utf-8-sig")

    assert package["version"] == "3.6.0"
    assert package["name"] == "Flowpan 存储"
    assert "external_api_token" in source
    assert "Flowpan115Client" in (PLUGIN / "flowpan115.py").read_text(encoding="utf-8")
    assert "retry_notification" not in source
    assert "flowpan_sync" not in source
    assert "_notify_flowpan" not in source
    assert "FlowpanStorageRecycleTool" not in source
    assert "FlowpanStorageVideoHistoryTool" not in source


def test_v3_agent_tools_are_the_sdk_supported_set():
    source = ast.parse((PLUGIN / "agent_tools.py").read_text(encoding="utf-8"))
    exported = next(node for node in source.body if isinstance(node, ast.Assign)
                    and any(isinstance(target, ast.Name) and target.id == "__all__"
                            for target in node.targets))
    names = {elt.value for elt in exported.value.elts if isinstance(elt, ast.Constant)}
    assert names == {
        "FlowpanResourceSearchTool", "FlowpanResourceSubmitTool", "FlowpanResourceStatusTool",
        "FlowpanStorageUsageTool", "FlowpanStorageListTool", "FlowpanStorageItemTool",
        "FlowpanStorageCheckTool", "FlowpanStorageSearchTool", "FlowpanStorageFolderTool",
        "FlowpanStorageManageTool",
    }


def test_v3_form_requests_external_token_and_auto_driver():
    source = (PLUGIN / "__init__.py").read_text(encoding="utf-8-sig")
    assert 'field("external_api_token"' in source
    assert 'DEFAULT_STORAGE_BACKEND = "auto"' in source
    assert '"external_api_token": ""' in source


@pytest.fixture
def moviepilot(monkeypatch, tmp_path):
    """Load the actual package with an isolated MoviePilot host and no network."""
    helper = Mock()
    helper.get_storagies.return_value = []
    manager = SimpleNamespace(running_plugins={})
    events = Mock()
    events.register.return_value = lambda handler: handler
    logger = Mock()
    send = Mock(side_effect=AssertionError("unexpected SDK request"))

    async def run_agent_blocking(bucket, fn):
        assert bucket == "storage"
        return await asyncio.to_thread(fn)

    monkeypatch.setattr(urllib.request, "urlopen", send)
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))

    class PluginBase:
        def __init__(self):
            self.update_config = Mock()

    class Usage(BaseModel):
        total: float
        available: float

    modules = {
        "app.sdk.plugin": SimpleNamespace(_PluginBase=PluginBase, PluginManager=lambda: manager),
        "app.sdk.services": SimpleNamespace(StorageHelper=lambda: helper),
        "app.sdk.events": SimpleNamespace(Event=SimpleNamespace, eventmanager=events),
        "app.sdk.logging": SimpleNamespace(logger=logger),
        "app.schemas": SimpleNamespace(
            FileItem=SimpleNamespace, StorageUsage=Usage, StorageOperSelectionEventData=SimpleNamespace
        ),
        "app.schemas.types": SimpleNamespace(
            ChainEventType=SimpleNamespace(StorageOperSelection="select", TransferIntercept="before"),
            EventType=SimpleNamespace(
                TransferComplete="done", TransferFailed="failed",
                SubtitleTransferComplete="sub-done", SubtitleTransferFailed="sub-failed",
                AudioTransferComplete="audio-done", AudioTransferFailed="audio-failed",
            ),
            ProgressKey=SimpleNamespace(FileTransfer="filetransfer"),
        ),
        "app.agent.tools.base": SimpleNamespace(MoviePilotTool=BaseModel, run_agent_blocking=run_agent_blocking),
        "app.agent.tools.tags": SimpleNamespace(ToolTag=SimpleNamespace(Read="read", Admin="admin", Write="write")),
        "app.runtime.progress": SimpleNamespace(ProgressHelper=Mock()),
        "app.runtime.settings": SimpleNamespace(get_runtime_setting=lambda key: tmp_path),
        "app.runtime.stop": SimpleNamespace(runtime_stop_state=Mock()),
    }
    for name, stub in modules.items():
        monkeypatch.setitem(sys.modules, name, stub)

    package = "test_moviepilot_flowpaneventnotify"
    spec = importlib.util.spec_from_file_location(package, PLUGIN / "__init__.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, package, module)
    try:
        spec.loader.exec_module(module)
        for name in ("agent_tools", "flowpan_storage", "flowpan115"):
            assert Path(sys.modules[f"{package}.{name}"].__file__).resolve() == PLUGIN / f"{name}.py"
        plugin = module.FlowpanEventNotify()
        manager.running_plugins["FlowpanEventNotify"] = plugin
        yield SimpleNamespace(
            plugin=plugin, helper=helper, logger=logger, send=send, events=events, module=module,
            config={
                "enabled": True, "storage_name": "媒体", "storage_backend": "auto",
                "flowpan_url": "https://flowpan.invalid/base/", "external_api_token": "fixture-external-key",
            },
        )
    finally:
        for key in tuple(sys.modules):
            if key.startswith(package + "."):
                sys.modules.pop(key)


def test_legacy_settings_cannot_authorize_storage(moviepilot):
    host = moviepilot
    plugin = host.plugin
    plugin.init_plugin({
        "enabled": True, "flowpan_url": "https://flowpan.invalid", "token": "fixture-old-key",
        "storage_name": "媒体", "storage_backend": "open", "storage_bridge_enabled": True,
        "notify_url": "https://flowpan.invalid/callback", "quiet_seconds": 50,
    })
    normalized = plugin.update_config.call_args.args[0]
    assert normalized["external_api_token"] == ""
    assert normalized["storage_name"] == "媒体" and normalized["storage_backend"] == "open"
    assert not {"token", "notify_url", "quiet_seconds", "storage_bridge_enabled"} & normalized.keys()
    assert plugin.get_module() == {} and plugin.get_agent_tools() == []
    assert not plugin.test_connection()["success"]
    assert "fixture-old-key" not in str([normalized, plugin.get_page(), host.logger.method_calls])
    host.helper.add_storage.assert_not_called()
    host.helper.set_storage.assert_not_called()
    host.send.assert_not_called()


def test_entry_registers_sdk_storage_only_while_running(moviepilot):
    host = moviepilot
    plugin = host.plugin
    plugin.init_plugin(host.config)
    assert plugin.get_state()
    assert [call.args[0] for call in host.events.register.call_args_list] == [
        "before", ["done", "failed", "sub-done", "sub-failed", "audio-done", "audio-failed"], "select",
    ]
    host.helper.add_storage.assert_called_once()
    registration = host.helper.add_storage.call_args.kwargs
    assert registration["storage"] == registration["name"] == "媒体"
    assert registration["conf"]["driver"] == "flowpan_115_sdk"
    assert registration["conf"]["flowpan_url"] == "https://flowpan.invalid/base"
    assert isinstance(plugin._storage_api._client, host.module.flowpan115.Flowpan115Client)
    assert {"list_files", "upload_file", "download_file", "storage_manage"} <= plugin.get_module().keys()
    assert {tool().name for tool in plugin.get_agent_tools()} == {
        f"flowpan_storage_{name}" for name in ("usage", "list", "item", "check", "search", "folder", "manage")
    } | {
        "flowpan_resource_search", "flowpan_resource_episodes", "flowpan_resource_submit", "flowpan_resource_status",
        "flowpan_organize_failures", "flowpan_organize_retry", "flowpan_organize_status", "flowpan_organize_delete",
        "flowpan_organize_completed", "flowpan_organize_reorganize", "flowpan_organize_delete_completed",
    }
    assert {entry["path"] for entry in plugin.get_api()} == {
        "/test_connection", "/clear_upload_states", "/clear_cache", "/batch_status"
    }
    form, defaults = plugin.get_form()
    fields = form[0]["content"][0]["content"]
    inputs = {item["content"][0]["props"]["model"]: item["content"][0]["props"] for item in fields}
    assert inputs["external_api_token"]["type"] == "password"
    assert defaults["external_api_token"] == "" and defaults["storage_backend"] == "auto"
    assert defaults["resource_agent_enabled"] is True
    assert not {"search_torrents", "async_search_torrents"} & plugin.get_module().keys()
    assert set(inputs) == set(defaults)
    assert host.config["external_api_token"] not in str([registration, form, plugin.get_page(), host.logger.method_calls])
    event = SimpleNamespace(event_data=SimpleNamespace(storage="other", storage_oper=None))
    plugin.storage_oper_selection(event)
    assert event.event_data.storage_oper is None
    event.event_data.storage = "媒体"
    plugin.storage_oper_selection(event)
    assert event.event_data.storage_oper is plugin._storage_api
    plugin.stop_service()
    event.event_data.storage_oper = None
    plugin.storage_oper_selection(event)
    assert event.event_data.storage_oper is None
    assert not plugin.get_state() and not plugin.get_module() and not plugin.get_agent_tools()
    assert not plugin.test_connection()["success"]
    host.send.assert_not_called()


def _sdk_reply(**result):
    response = BytesIO(json.dumps({"code": 200, "data": {"result": result}}).encode())
    response.status, response.headers = 200, {}
    return response


def _resource(provider="re0", selection="A" * 26):
    return {
        "provider": provider, "media_type": "tv", "tmdb_id": "42", "media_title": "示例",
        "title": "示例 S01E03", "resolution": "1080p", "pan_type": "115", "size": "1.5 GiB",
        "points": 0, "list_points": 8, "is_unlocked": True, "effects": ["HDR10"],
        "selection_id": selection, "id": "private", "share_url": "https://private.invalid",
    }


def _resource_tool(host, action):
    classes = {tool().name: tool for tool in host.plugin.get_agent_tools()}
    return classes["flowpan_resource_" + action]()


def _invoke(tool, **kwargs):
    return json.loads(asyncio.run(tool.run(**kwargs)))


def _organize_tool(host, action):
    return next(tool() for tool in host.plugin.get_agent_tools() if tool().name == "flowpan_organize_" + action)


def test_organize_account_scoped_diagnostics_and_record_deletion(moviepilot):
    host = moviepilot
    config = dict(host.config, storage_1_name="联通", storage_1_token="fixture-other-key",
                  storage_1_url="/api/v1/storage/plugins/wopan/unicom/")
    host.plugin.init_plugin(config)
    query, delete = _organize_tool(host, "failures"), _organize_tool(host, "delete")
    assert query.require_admin and delete.require_admin and "read" in query.tags and "write" in delete.tags
    assert _invoke(query)["code"] == "storage_required"
    assert _invoke(delete, record_ids=["42"])["code"] == "invalid_input"
    assert _invoke(delete, storage="联通", record_ids=[])["code"] == "invalid_input"
    assert _invoke(delete, storage="联通", record_ids=["42"], delete_files=True)["code"] == "invalid_input"
    host.send.assert_not_called()
    host.send.side_effect = [
        _sdk_reply(total=1, items=[{"id": "42", "file_name": "测试剧.mkv", "reason": "片名无法识别",
                                    "parent_name": "测试剧 S01", "group_name": "测试剧", "tmdb_id": "123",
                                    "season": 1, "episode": 3, "media_kind": "tv", "size_bytes": 2600,
                                    "recognition_actionable": True, "error_category": "recognition",
                                    "can_retry": True, "can_delete": True, "status": "failed",
                                    "path": "https://private.invalid", "token": "fixture-other-key"}]),
        _sdk_reply(items=[{"id": "42", "status": "deleted"}]),
    ]
    result = _invoke(query, storage="联通", record_ids=["42"])
    row, = result["items"]
    assert result["storage"] == "联通" and row["file_name"] == "测试剧.mkv" and row["reason"] == "片名无法识别"
    assert row["can_retry"] and row["can_delete"] and "private" not in str(result) and "fixture-" not in str(result)
    assert row["recognition_actionable"] and row["error_category"] == "recognition"
    assert row["parent_name"] == "测试剧 S01" and row["group_name"] == "测试剧" and row["tmdb_id"] == "123"
    assert row["season"] == 1 and row["episode"] == 3 and row["media_kind"] == "tv" and row["size_bytes"] == 2600
    result = _invoke(delete, storage="联通", record_ids=["42", "42"])
    assert result["done"] and result["success"] and result["items"][0]["status"] == "deleted"
    first, second = [call.args[0] for call in host.send.call_args_list]
    assert first.full_url.endswith("/plugins/wopan/unicom/organize/failures")
    assert second.full_url.endswith("/plugins/wopan/unicom/organize/delete")
    assert second.get_header("Authorization") == "Bearer fixture-other-key"
    assert json.loads(second.data) == {"record_ids": ["42"]}
    assert second.get_header("Idempotency-key")
    host.plugin.init_plugin(dict(config, resource_agent_enabled=False))
    assert not any(tool().name.startswith("flowpan_organize_") for tool in host.plugin.get_agent_tools())
    assert _invoke(delete, storage="联通", record_ids=["42"])["code"] == "disabled"
    assert host.send.call_count == 2


def test_organize_completed_uses_one_compound_request_then_checks_original_receipt(moviepilot):
    host = moviepilot
    host.plugin.init_plugin(host.config)
    query = _organize_tool(host, "completed")
    reorganize = _organize_tool(host, "reorganize")
    status = _organize_tool(host, "status")
    assert query.require_admin and reorganize.require_admin and "read" in query.tags and "write" in reorganize.tags
    assert _invoke(query, query="片" * 121)["code"] == "invalid_input"
    assert _invoke(query, query="   ")["code"] == "invalid_input"
    assert _invoke(reorganize, record_ids=["71"])["code"] == "invalid_input"
    assert _invoke(reorganize, storage="媒体", record_ids=["71"], recognition_name="新片名")["code"] == "invalid_input"
    assert _invoke(reorganize, storage="媒体", record_ids=["71"] * 31)["code"] == "invalid_input"
    host.send.assert_not_called()
    task = "Z" * 26
    host.send.side_effect = [
        _sdk_reply(total=3, page=1, items=[
            {"id": "71", "status": "moved", "file_name": "S01E03.mkv", "new_name": "测试剧 S01E03.mkv",
             "group_name": "测试剧", "parent_name": "第一季", "title": "测试剧", "tmdb_id": "123",
             "season_num": 1, "episode_num": 3, "can_reorganize": True, "can_delete": True,
             "updated_at": "2026-12-28", "target_path": "https://private.invalid"},
            {"id": "72", "status": "skipped", "can_reorganize": True, "can_delete": True},
        ]),
        _sdk_reply(task_id=task, status="running", items=[{"id": "71", "status": "submitted"},
                                                          {"id": "72", "status": "submitted"}]),
        _sdk_reply(task_id=task, status="partial", items=[
            {"id": "71", "status": "succeeded", "outcome": "moved", "record_deleted": True},
            {"id": "72", "status": "failed", "message": "原文件已变化", "record_deleted": False},
        ]),
    ]
    result = _invoke(query, query=" 测试剧 ", page_size=2)
    row = result["items"][0]
    assert result["storage"] == "媒体" and result["has_more"] and "private" not in str(result)
    assert row["title"] == "测试剧" and row["new_name"] == "测试剧 S01E03.mkv" and row["updated_at"] == "2026-12-28"
    assert row["season_num"] == 1 and row["episode_num"] == 3 and row["tmdb_id"] == "123"
    assert row["can_reorganize"] and row["can_delete"] and "can_retry" not in row
    submitted = _invoke(reorganize, storage=result["storage"], record_ids=["71", "72", "71"])
    assert submitted["task_id"] == task and submitted["submitted_count"] == 2 and not submitted["done"]
    receipt = _invoke(status, storage=result["storage"], task_id=task)
    assert receipt["done"] and receipt["status"] == "partial" and receipt["moved_count"] == 1
    assert receipt["items"][0]["record_deleted"] and receipt["items"][1]["record_deleted"] is False
    assert receipt["items"][1]["message"] == "原文件已变化"
    requests = [call.args[0] for call in host.send.call_args_list]
    assert [req.full_url.rsplit("/", 1)[1] for req in requests] == ["completed", "reorganize", "status"]
    assert json.loads(requests[0].data) == {"page": 1, "page_size": 2, "query": "测试剧"}
    assert requests[1].get_header("Idempotency-key") and json.loads(requests[1].data) == {"record_ids": ["71", "72"]}


def test_organize_delete_completed_only_clears_selected_account_records(moviepilot):
    host = moviepilot
    host.plugin.init_plugin(dict(host.config, storage_1_name="联通", storage_1_token="fixture-other-key",
                                 storage_1_url="/api/v1/storage/plugins/wopan/unicom/"))
    delete = _organize_tool(host, "delete_completed")
    assert delete.require_admin and "write" in delete.tags
    assert _invoke(delete, storage="联通", record_ids=["90"], delete_files=True)["code"] == "invalid_input"
    host.send.assert_not_called()
    host.send.side_effect = [
        _sdk_reply(status="partial", items=[{"id": "90", "status": "deleted"},
                                             {"id": "91", "status": "failed", "message": "记录已变化"}]),
    ]
    result = _invoke(delete, storage="联通", record_ids=["90", "91"])
    assert result["done"] and not result["success"] and result["status"] == "partial"
    assert result["items"][0]["status"] == "deleted" and result["items"][1]["message"] == "记录已变化"
    request = host.send.call_args.args[0]
    assert host.send.call_count == 1 and request.full_url.endswith("/plugins/wopan/unicom/organize/delete_completed")
    assert request.get_header("Idempotency-key") and request.get_header("Authorization") == "Bearer fixture-other-key"


def test_organize_retry_uses_task_receipts_and_never_retransfers(moviepilot):
    host = moviepilot
    host.plugin.init_plugin(host.config)
    retry, status = _organize_tool(host, "retry"), _organize_tool(host, "status")
    assert retry.require_admin and status.require_admin and "write" in retry.tags and "read" in status.tags
    for args in (dict(record_ids=["42", "43"], recognition_name="测试剧"),
                 dict(record_ids=["42"], recognition_name="../测试剧"),
                 dict(record_ids=["0"]), dict(record_ids=["1"] * 31)):
        assert _invoke(retry, storage="媒体", **args)["code"] == "invalid_input"
    host.send.assert_not_called()
    task = "A" * 26
    host.send.side_effect = [
        _sdk_reply(task_id=task, items=[{"id": "42", "status": "submitted", "task_id": task}]),
        _sdk_reply(task_id=task, status="running", items=[{"id": "42", "status": "queued"}]),
        _sdk_reply(task_id=task, status="completed", items=[{"id": "42", "status": "succeeded", "outcome": "redundant"}]),
    ]
    result = _invoke(retry, storage="媒体", record_ids=["42"], recognition_name=" 测试剧 S01E03 ")
    assert result["task_id"] == task and not result["done"] and result["execution_outcome"] == "pending"
    assert result["submitted_count"] == 1 and "success" not in result
    request = host.send.call_args.args[0]
    assert request.full_url.endswith("/115/auto/organize/retry") and request.get_header("Idempotency-key")
    assert json.loads(request.data) == {"record_ids": ["42"], "recognition_name": "测试剧 S01E03"}
    pending = _invoke(status, storage="媒体", task_id=task)
    assert pending["execution_outcome"] == "pending" and not pending["done"]
    assert "success" not in pending
    complete = _invoke(status, storage="媒体", task_id=task)
    assert complete["execution_outcome"] == "succeeded" and complete["done"]
    assert complete["items"][0]["outcome"] == "redundant" and complete["moved_count"] == 0
    assert host.send.call_count == 3
    assert all(call.args[0].full_url.endswith("/organize/status") for call in host.send.call_args_list[1:])


def test_organize_partial_failures_keep_reasons_and_uncertain_writes_are_not_retried(moviepilot):
    host = moviepilot
    host.plugin.init_plugin(host.config)
    retry, status = _organize_tool(host, "retry"), _organize_tool(host, "status")
    task = "A" * 26
    def error(code):
        reply = BytesIO(json.dumps({"code": code, "msg": "private"}).encode())
        reply.status, reply.headers = 200, {}
        return reply

    host.send.side_effect = [
        error(403), TimeoutError("private"),
        _sdk_reply(task_id=task, items=[{"id": "42", "status": "submitted"},
                                        {"id": "43", "status": "failed", "message": "文件已移动"}]),
        _sdk_reply(task_id=task, status="partial", items=[{"id": "42", "status": "succeeded", "outcome": "moved"},
                                                         {"id": "43", "status": "failed", "message": "文件已移动"}]),
        error(409), error(410),
    ]
    denied = _invoke(retry, storage="媒体", record_ids=["42"])
    assert "organize_retry" in denied["message"] and "private" not in str(denied)
    lost = _invoke(retry, storage="媒体", record_ids=["42"])
    assert lost["execution_outcome"] == "unknown" and "private" not in str(lost) and host.send.call_count == 2
    submitted = _invoke(retry, storage="媒体", record_ids=["42", "43"])
    assert not submitted["done"] and submitted["items"][1]["message"] == "文件已移动"
    result = _invoke(status, storage="媒体", task_id=task)
    assert result["done"] and result["status"] == "partial" and not result["success"]
    assert result["moved_count"] == 1 and result["items"][1]["message"] == "文件已移动"
    assert _invoke(retry, storage="媒体", record_ids=["42"])["code"] == "organize_conflict"
    assert _invoke(status, storage="媒体", task_id=task)["code"] == "receipt_expired"


def test_agent_discovers_enabled_sources_and_honors_new_protocols(moviepilot):
    host = moviepilot
    host.plugin.init_plugin(host.config)
    search = _resource_tool(host, "search")
    source = {"id": "new_index.v1", "name": "新来源", "kinds": ["cloud", "future"]}
    item = dict(_resource(source["id"]), pan_type="future", target_match=True, can_submit=True)
    blocked = dict(item, selection_id="B" * 26, pan_type="115", target_match=False)
    host.send.side_effect = [
        _sdk_reply(sources=[dict(source, token="private")], items=[item, blocked], unavailable_providers=["err"]),
        _sdk_reply(sources=[source, {"id": "x", "name": "单字母", "kinds": ["cloud"]}]),
        _sdk_reply(sources=[source], items=[item]),
    ]
    result = _invoke(search, keyword="示例")
    host.send.assert_called_once()
    assert json.loads(host.send.call_args.args[0].data) == {"keyword": "示例", "media_type": "", "all_providers": True}
    assert result["sources"] == [source] and result["providers"] == [source["id"]]
    assert result["unavailable_providers"] == ["err"] and result["partial"]
    assert result["items"][0]["provider_name"] == source["name"] and result["items"][0]["can_submit"]
    assert result["items"][1]["blocked_reason"] == "target_unsupported"
    assert "private" not in str(result)
    listed = _invoke(search, list_providers=True)
    assert listed["providers"] == [source["id"], "x"] and not listed["items"]
    assert json.loads(host.send.call_args.args[0].data) == {"list_providers": True}
    assert _invoke(search, list_providers=True) == listed
    selected = _invoke(search, keyword="示例", provider=source["id"])
    assert selected["providers"] == [source["id"]]
    assert json.loads(host.send.call_args.args[0].data) == {"keyword": "示例", "media_type": "", "providers": [source["id"]]}
    assert host.send.call_count == 3


def test_dynamic_config_restricts_listing_and_search_to_one_source(moviepilot):
    host = moviepilot
    host.plugin.init_plugin(dict(host.config, resource_search_provider="x"))
    search = _resource_tool(host, "search")
    sources = [{"id": "x", "name": "指定来源", "kinds": ["cloud"]}, {"id": "re0", "name": "RE0"}]
    host.send.side_effect = [
        _sdk_reply(sources=sources, unavailable_providers=["re0"]),
        _sdk_reply(sources=sources, items=[_resource(), _resource("x", selection="B" * 26)]),
    ]
    assert _invoke(search, keyword="示例", provider="re0")["code"] == "provider_disabled"
    assert _invoke(search, list_providers=True, provider="re0")["code"] == "provider_disabled"
    assert _invoke(search, keyword="示例", provider="bad/id")["code"] == "invalid_input"
    assert _invoke(search, keyword="示例", list_providers=True)["code"] == "invalid_query"
    host.send.assert_not_called()
    result = _invoke(search, list_providers=True)
    assert result["sources"] == sources[:1] and not result["unavailable_providers"]
    assert json.loads(host.send.call_args.args[0].data) == {"list_providers": True, "providers": ["x"]}
    result = _invoke(search, keyword="示例")
    assert result["total"] == 1 and result["items"][0]["provider"] == "x"
    assert json.loads(host.send.call_args.args[0].data)["providers"] == ["x"]
    assert host.send.call_count == 2


def test_legacy_pair_only_retried_for_all_source_search_on_explicit_400(moviepilot):
    host = moviepilot
    host.plugin.init_plugin(host.config)
    search = _resource_tool(host, "search")

    def error(code):
        reply = BytesIO(json.dumps({"code": code, "msg": "private"}).encode())
        reply.status, reply.headers = 200, {}
        return reply

    host.send.side_effect = [
        error(400), _sdk_reply(items=[_resource()]), error(400), error(400), error(403), TimeoutError("private"),
    ]
    result = _invoke(search, tmdb_id=42, season=1, episodes=[3])
    assert result["items"][0]["provider_name"] == "RE0"
    assert host.send.call_count == 2
    payload = json.loads(host.send.call_args.args[0].data)
    assert payload == {"keyword": "", "media_type": "tv", "tmdb_id": "42", "season": 1,
                       "episodes": [3], "providers": ["re0", "resource-dian-openapi"]}
    assert _invoke(search, keyword="示例", provider="new_index")["code"] == "invalid_query"
    assert _invoke(search, list_providers=True)["code"] == "discovery_unavailable"
    assert _invoke(search, keyword="示例")["code"] == "permission_denied"
    assert _invoke(search, keyword="示例")["code"] == "search_failed"
    assert host.send.call_count == 6


@pytest.mark.parametrize("route", ["139/mobile", "plugins/wopan/unicom"])
def test_resource_search_uses_only_the_selected_connection(moviepilot, route):
    host = moviepilot
    config = dict(host.config, storage_1_name="其他", storage_1_token="fixture-other-key",
                  storage_1_url=f"https://private.invalid/mp/api/v1/storage/{route}/",
                  resource_search_provider="resource-dian-openapi")
    host.plugin.init_plugin(config)
    search = _resource_tool(host, "search")
    missing = _invoke(search, keyword="示例")
    assert missing["storages"] == ["媒体", "其他"]
    target = "139" if route.startswith("139/") else "wopan"
    assert missing["target_providers"] == {"媒体": "115", "其他": target}
    usage = next(tool() for tool in host.plugin.get_agent_tools() if tool().name == "flowpan_storage_usage")
    storages = _invoke(usage, action="list")["storages"]
    assert {row["name"]: row["target_provider"] for row in storages} == missing["target_providers"]
    assert _invoke(search, keyword="示例", provider="re0", storage="其他")["code"] == "provider_disabled"
    host.send.assert_not_called()
    host.plugin.init_plugin(dict(config, resource_search_storage="其他"))
    saved = host.plugin.update_config.call_args.args[0]
    assert saved["resource_search_storage"] == "其他" and saved["resource_agent_enabled"]
    host.plugin.init_plugin(saved)
    item = _resource("resource-dian-openapi")
    assert _invoke(search, keyword="示例", season=1, episodes=[3])["code"] == "unsupported_storage"
    host.send.side_effect = [_sdk_reply(target_provider=target, items=[
        _resource(), item, item, dict(item, selection_id="invalid"),
        dict(item, selection_id="C" * 26, title="https://private.invalid"),
    ])]
    result = _invoke(search, keyword=" 示例 ", media_type="tv", tmdb_id="42", year=2026)
    host.send.assert_called_once()
    request = host.send.call_args.args[0]
    assert request.full_url == f"https://private.invalid/mp/api/v1/storage/{route}/resources/search"
    assert request.get_header("Authorization") == "Bearer fixture-other-key"
    assert request.get_method() == "POST" and 0 < host.send.call_args.kwargs["timeout"] <= 15
    assert json.loads(request.data) == {"keyword": "示例", "media_type": "tv", "year": "2026", "tmdb_id": "42",
                                        "providers": ["resource-dian-openapi"]}
    assert result["total"] == 1 and result["storage"] == "其他" and result["target_provider"] == target
    row, = result["items"]
    assert row["title"] == item["title"] and row["size"] == "1.5 GiB"
    assert row["provider_name"] == "癫影" and row["effects"] == ["HDR10"] and row["pan_type"] == "115"
    assert row["points"] == 0 and row["list_points"] == 8 and row["is_unlocked"]
    assert not row["can_submit"] and row["blocked_reason"] == "target_unsupported"
    blocked = _invoke(_resource_tool(host, "submit"), storage="其他", selection_id=row["selection_id"])
    assert blocked["code"] == "target_unsupported" and not blocked["submitted"]
    assert "private" not in str(result) and "fixture-" not in str([result, host.logger.method_calls])
    host.plugin.init_plugin(dict(config, resource_search_storage="已移除"))
    assert _invoke(search, keyword="示例")["code"] == "storage_required"
    host.plugin.init_plugin(dict(config, resource_agent_enabled=False))
    assert "search_torrents" not in host.plugin.get_module() and "list_files" in host.plugin.get_module()
    assert not any(t().name.startswith("flowpan_resource_") for t in host.plugin.get_agent_tools())
    assert _invoke(search, keyword="示例")["code"] == "disabled"
    host.send.assert_called_once()


def test_agent_episode_filters_singleflight_and_pagination(moviepilot):
    host = moviepilot
    host.plugin.init_plugin(host.config)
    search = _resource_tool(host, "search")
    started, release = Event(), Event()
    unknown = _resource()
    del unknown["is_unlocked"]
    matched = dict(_resource(selection="B" * 26), episode_match="matched", matched_episodes=[2, 3, 5])

    def reply(request, **kwargs):
        started.set()
        assert release.wait(3)
        return _sdk_reply(items=[unknown, matched], partial=True, unavailable_providers=["resource-dian-openapi"])

    host.send.side_effect = reply

    async def pages():
        first = asyncio.create_task(search.run(tmdb_id=42, season=1, episodes=[5, 3, 3], page_size=1))
        assert await asyncio.to_thread(started.wait, 2)
        other = asyncio.create_task(search.run(tmdb_id=42, season=1, episodes=[3, 5], page=2, page_size=1))
        await asyncio.sleep(0)
        release.set()
        return [json.loads(reply) for reply in await asyncio.gather(first, other)]

    first, second = asyncio.run(pages())
    assert first["target_provider"] == "115"
    assert first["total"] == 2 and first["has_more"] and not second["has_more"]
    assert first["items"][0]["matched_episodes"] == [3, 5] and first["items"][0]["episode_match"] == "matched"
    assert second["items"][0]["episode_match"] == "unknown" and "is_unlocked" not in second["items"][0]
    assert first["partial"] and first["unavailable_providers"] == ["resource-dian-openapi"]
    host.send.assert_called_once()
    request = host.send.call_args.args[0]
    assert request.full_url.endswith("/115/auto/resources/search")
    assert json.loads(request.data) == {"keyword": "", "media_type": "tv", "tmdb_id": "42",
                                       "season": 1, "episodes": [3, 5], "all_providers": True}


def test_resource_search_errors_and_115_upload_heartbeat_isolation(moviepilot):
    host = moviepilot
    host.plugin.init_plugin(dict(host.config, resource_search_provider="re0"))
    client = host.plugin._storage_api._client
    client.supports_upload_heartbeat = True
    denied = BytesIO(b'{"code":403,"msg":"private"}')
    denied.status, denied.headers = 200, {}
    host.send.side_effect = [denied, TimeoutError("private"), _sdk_reply(items=[], unavailable_providers=["re0"]),
                             _sdk_reply(items=[_resource()])]
    search = _resource_tool(host, "search")
    assert _invoke(search, keyword="示例")["code"] == "permission_denied"
    assert _invoke(search, keyword="示例")["code"] == "search_failed"
    assert _invoke(search, keyword="示例")["code"] == "providers_unavailable"
    assert _invoke(search, keyword="示例")["total"] == 1 and host.send.call_count == 4
    assert json.loads(host.send.call_args.args[0].data)["providers"] == ["re0"]
    assert "private" not in str(host.logger.method_calls)
    assert "list_files" in host.plugin.get_module() and client.supports_upload_heartbeat


def test_resource_submit_filters_price_and_episode_support_before_writing(moviepilot, monkeypatch):
    host = moviepilot
    host.plugin.init_plugin(host.config)
    search, submit = _resource_tool(host, "search"), _resource_tool(host, "submit")
    now = 100
    monkeypatch.setattr(host.module.resource_search, "monotonic", lambda: now)
    paid = dict(_resource(), points=8, is_unlocked=False, episode_match="matched", matched_episodes=[3])
    other = dict(_resource(selection="B" * 26), pan_type="bt")
    unlocked = dict(_resource(selection="C" * 26), episode_match="matched", matched_episodes=[3])
    free = dict(_resource(selection="D" * 26), is_unlocked=False, list_points=0)
    refused = dict(_resource(selection="E" * 26), can_submit=False, target_match=True,
                   blocked_reason="transfer_directory_missing")
    host.send.side_effect = [
        _sdk_reply(items=[paid, other, free, unlocked, refused], transfer_authorized=True),
        _sdk_reply(status="running", done=False), _sdk_reply(status="completed", done=True),
    ]
    result = _invoke(search, keyword="示例", season=1, episodes=[3])
    assert result["submittable_total"] == 2 and result["total"] == 5 and result["transfer_authorized"]
    assert not result["points_authorized"] and "更新主程序" in result["message"]
    assert [row["selection_id"] for row in result["items"][:2]] == ["C" * 26, "D" * 26]
    assert all(row["can_submit"] for row in result["items"][:2])
    now += 60  # Search cache expired, selections are still valid.
    reasons = {"A": "points_required", "B": "episode_selection_unsupported", "E": "transfer_directory_missing"}
    for row in result["items"][2:]:
        reason = reasons[row["selection_id"][0]]
        assert not row["can_submit"] and row["blocked_reason"] == reason
        rejected = _invoke(submit, storage="媒体", selection_id=row["selection_id"], max_points=10)
        assert rejected["code"] == reason and rejected["done"] and not rejected["submitted"]
    host.send.assert_called_once()
    assert _invoke(submit, storage="媒体", selection_id=unlocked["selection_id"])["status"] == "running"
    assert _invoke(submit, storage="媒体", selection_id=free["selection_id"])["status"] == "completed"
    assert host.send.call_count == 3


def test_points_require_permission_current_quote_and_explicit_limit(moviepilot, monkeypatch):
    host = moviepilot
    host.plugin.init_plugin(dict(host.config, storage_1_name="其他", storage_1_token="fixture-other-key",
                                 storage_1_url="/api/v1/storage/139/mobile/"))
    search, submit, status = (_resource_tool(host, name) for name in ("search", "submit", "status"))
    properties = submit.args_schema.model_json_schema()["properties"]
    assert properties["max_points"]["default"] == 0 and properties["max_points"]["minimum"] == 0
    assert "max_points" not in status.args_schema.model_json_schema()["properties"]
    now = 100
    monkeypatch.setattr(host.module.resource_search, "monotonic", lambda: now)
    paid = dict(_resource(), points=8, is_unlocked=False, can_submit=True)
    second = dict(paid, selection_id="B" * 26)
    free = dict(_resource(selection="C" * 26), can_submit=True)
    selection = {"storage": "媒体", "selection_id": paid["selection_id"]}
    host.send.side_effect = [
        _sdk_reply(items=[paid], transfer_authorized=True, points_authorized=False),
        _sdk_reply(items=[paid, second, free], transfer_authorized=True, points_authorized=True),
        _sdk_reply(status="running", done=False), _sdk_reply(status="completed", done=True),
        _sdk_reply(status="running", done=False),
    ]
    refused = _invoke(search, storage="媒体", keyword="示例")
    assert not refused["points_authorized"] and "resource_points" in refused["message"]
    assert _invoke(submit, **selection, max_points=8)["code"] == "points_required"
    assert _invoke(search, storage="媒体", keyword="示例") == refused
    host.send.assert_called_once()
    result = _invoke(search, storage="媒体", keyword="示例", refresh=True)
    assert "refresh" not in json.loads(host.send.call_args.args[0].data)
    assert result["points_authorized"] and result["submittable_total"] == 3
    assert [row["requires_points"] for row in result["items"]] == [False, True, True]
    assert _invoke(submit, **selection)["code"] == "points_limit_required"
    assert _invoke(submit, **selection, max_points=7)["code"] == "points_limit_required"
    for invalid in (-1, 0.5, True, 2**63):
        assert _invoke(submit, **selection, max_points=invalid)["code"] == "invalid_input"
    assert _invoke(status, **selection, max_points=8)["code"] == "invalid_input"
    assert _invoke(submit, storage="其他", selection_id=paid["selection_id"], max_points=8)["code"] == "selection_expired"
    assert host.send.call_count == 2
    assert _invoke(submit, **selection, max_points=10)["status"] == "running"
    assert json.loads(host.send.call_args.args[0].data) == {"selection_id": paid["selection_id"], "max_points": 10}
    assert _invoke(submit, **selection, max_points=10)["status"] == "running"
    assert _invoke(status, **selection)["status"] == "completed"
    assert json.loads(host.send.call_args.args[0].data) == {"selection_id": paid["selection_id"]}
    assert _invoke(submit, storage="媒体", selection_id=free["selection_id"], max_points=10)["status"] == "running"
    assert json.loads(host.send.call_args.args[0].data) == {"selection_id": free["selection_id"]}
    now += 601
    assert _invoke(submit, storage="媒体", selection_id=second["selection_id"], max_points=8)["code"] == "selection_expired"
    assert host.send.call_count == 5


def test_agent_simultaneous_submissions_do_not_repeat_write(moviepilot):
    host = moviepilot
    host.plugin.init_plugin(host.config)
    submit = _resource_tool(host, "submit")
    started, release = Event(), Event()
    selection = {"storage": "媒体", "selection_id": "A" * 26}

    def reply(request, **kwargs):
        started.set()
        assert release.wait(5)
        return _sdk_reply(status="running", done=False)

    host.send.side_effect = reply

    async def submit_twice():
        first = asyncio.create_task(submit.run(**selection))
        assert await asyncio.to_thread(started.wait, 3)
        try:
            second = json.loads(await submit.run(**selection))
        finally:
            release.set()
        assert json.loads(await first)["status"] == second["status"] == "running"

    asyncio.run(submit_twice())
    host.send.assert_called_once()


@pytest.mark.parametrize("stale", [
    {"status": "not_submitted", "code": "not_submitted", "submitted": False, "done": True},
    {"status": "running", "done": False},
])
def test_late_status_cannot_reverse_a_completed_submission(moviepilot, stale):
    host = moviepilot
    host.plugin.init_plugin(host.config)
    submit, status = _resource_tool(host, "submit"), _resource_tool(host, "status")
    started, release = Event(), Event()
    selection = {"storage": "媒体", "selection_id": "A" * 26}

    def reply(request, **kwargs):
        if request.full_url.endswith("/resources/status"):
            started.set()
            assert release.wait(5)
            return _sdk_reply(**stale)
        return _sdk_reply(status="completed", submitted=True, done=True, task_ids=["42"])

    async def out_of_order():
        earlier = asyncio.create_task(status.run(**selection))
        assert await asyncio.to_thread(started.wait, 3)
        try:
            completed = json.loads(await submit.run(**selection))
        finally:
            release.set()
        assert completed["status"] == "completed"
        assert json.loads(await earlier) == completed
        assert json.loads(await submit.run(**selection)) == completed

    host.send.side_effect = reply
    asyncio.run(out_of_order())
    assert host.send.call_count == 2


def test_search_can_regain_transfer_authorization(moviepilot, monkeypatch):
    host = moviepilot
    host.plugin.init_plugin(host.config)
    search, submit = _resource_tool(host, "search"), _resource_tool(host, "submit")
    now = 100
    monkeypatch.setattr(host.module.resource_search, "monotonic", lambda: now)
    host.send.side_effect = [
        _sdk_reply(items=[_resource()], transfer_authorized=False),
        _sdk_reply(items=[_resource()], transfer_authorized=True), _sdk_reply(status="running", done=False),
    ]
    result = _invoke(search, keyword="示例")
    assert result["success"] and not result["transfer_authorized"] and not result["submittable_total"]
    assert "resource_transfer" in result["message"]
    assert _invoke(submit, storage="媒体", selection_id="A" * 26)["code"] == "resource_transfer_required"
    host.send.assert_called_once()
    now += 60
    assert _invoke(search, keyword="示例")["items"][0]["can_submit"]
    assert _invoke(submit, storage="媒体", selection_id="A" * 26)["status"] == "running"


@pytest.mark.parametrize("status, code", [("not_submitted", "target_invalid"), ("failed", "share_expired")])
def test_agent_never_resubmits_terminated_selection(moviepilot, status, code):
    host = moviepilot
    host.plugin.init_plugin(host.config)
    search, submit, check = (_resource_tool(host, name) for name in ("search", "submit", "status"))
    selection = {"storage": "媒体", "selection_id": "A" * 26}
    host.send.side_effect = [
        _sdk_reply(items=[_resource()]), _sdk_reply(status="running", done=False),
        _sdk_reply(status=status, code=code, done=True, submitted=False),
    ]
    assert _invoke(search, keyword="示例")["submittable_total"] == 1
    assert _invoke(submit, **selection)["status"] == "running"
    assert _invoke(submit, **selection)["status"] == "running"
    stopped = _invoke(check, **selection)
    assert stopped["code"] == code and stopped["done"]
    assert _invoke(submit, **selection) == stopped
    refreshed = _invoke(search, keyword="示例")
    assert not refreshed["submittable_total"] and refreshed["items"][0]["blocked_reason"] == code
    assert host.send.call_count == 3


def test_resource_search_cache_expires_and_rejects_ambiguous_seasons(moviepilot, monkeypatch):
    host = moviepilot
    host.plugin.init_plugin(host.config)
    search = _resource_tool(host, "search")
    now = 100
    monkeypatch.setattr(host.module.resource_search, "monotonic", lambda: now)
    host.send.side_effect = [_sdk_reply(items=[]), _sdk_reply(items=[_resource()]),
                             _sdk_reply(items=[dict(_resource(), episode_match="matched")])]
    assert _invoke(search, tmdb_id=42)["code"] == "missing_media_type"
    assert _invoke(search, keyword="示例", episodes=[2])["code"] == "season_required"
    special = _invoke(search, keyword="示例", season=0, episodes=list(range(1, 18)))
    assert special["code"] == "invalid_input" and "特别篇" in special["message"]
    assert _invoke(search, keyword="示例", season=1, episodes=[])["code"] == "invalid_input"
    assert _invoke(search, keyword="示例", season=1, media_type="movie")["code"] == "invalid_media_type"
    host.send.assert_not_called()
    assert not _invoke(search, keyword="示例")["items"]
    assert not _invoke(search, keyword="示例")["items"]
    now += 60
    assert _invoke(search, keyword="示例")["items"]
    assert _invoke(search, tmdb_id=42, season=1)["items"][0]["episode_match"] == "matched"
    payload = json.loads(host.send.call_args.args[0].data)
    assert payload["tmdb_id"] == "42" and payload["media_type"] == "tv" and "episodes" not in payload
    assert host.send.call_count == 3


def test_agent_resource_submission_and_status_use_one_bound_selection(moviepilot):
    host = moviepilot
    host.plugin.init_plugin(dict(host.config, storage_1_name="其他", storage_1_token="fixture-other-key",
                                 storage_1_url="/api/v1/storage/139/mobile/"))
    submit, status = _resource_tool(host, "submit"), _resource_tool(host, "status")
    selection = {"storage": "其他", "selection_id": "A" * 26}
    assert _invoke(submit, **selection, allow_paid=True)["code"] == "invalid_input"
    assert _invoke(submit, selection_id=selection["selection_id"])["code"] == "invalid_input"
    assert _invoke(submit, storage="其他", selection_id="private")["code"] == "invalid_input"
    host.send.assert_not_called()
    host.send.side_effect = [
        _sdk_reply(status="running", submitted=True, done=False, task_ids=["9007199254740993"], private_key="private"),
        _sdk_reply(status="completed", submitted=True, done=True, success=2, total=2, completed=2, organize_requested=True,
                   organize_task_id=8, matched_episodes=[3, 5], episode_summary="S01E03,E05", message="https://private.invalid/file"),
        _sdk_reply(status="not_submitted", code="points_required", submitted=False, done=True, points=5),
        TimeoutError("private"),
    ]
    pending = _invoke(submit, **selection)
    assert pending["execution_outcome"] == "pending" and pending["task_ids"] == ["9007199254740993"] and not pending["done"]
    done = _invoke(status, **selection)
    assert done["execution_outcome"] == "succeeded" and done["success_count"] == 2 and done["organize_task_id"] == 8
    assert done["matched_episodes"] == [3, 5]
    assert done["episode_summary"] == "S01E03,E05" and done["total"] == done["completed"] == 2
    assert _invoke(submit, **selection) == done
    paid = _invoke(submit, storage="其他", selection_id="B" * 26)
    assert not paid["submitted"] and paid["code"] == "points_required" and paid["execution_outcome"] == "failed"
    assert _invoke(submit, storage="其他", selection_id="B" * 26) == paid
    unknown = _invoke(submit, storage="其他", selection_id="C" * 26)
    assert unknown["execution_outcome"] == "unknown" and not unknown["done"]
    assert _invoke(submit, storage="其他", selection_id="C" * 26) == unknown
    assert "private" not in str([pending, done, paid, unknown, host.logger.method_calls])
    assert host.send.call_count == 4
    for call, action, letter in zip(host.send.call_args_list, ("submit", "status", "submit", "submit"), "AABC"):
        request = call.args[0]
        assert request.full_url.endswith("/139/mobile/resources/" + action)
        assert request.get_header("Authorization") == "Bearer fixture-other-key"
        assert json.loads(request.data) == {"selection_id": letter * 26}


@pytest.mark.parametrize("code, reason", [(403, "permission_denied"), (404, "selection_expired"), (410, "receipt_expired")])
def test_resource_receipt_failure_does_not_retry_submission(moviepilot, code, reason):
    host = moviepilot
    host.plugin.init_plugin(host.config)
    status = _resource_tool(host, "status")
    reply = BytesIO(json.dumps({"code": code, "msg": "private"}).encode())
    reply.status, reply.headers = 200, {}
    host.send.side_effect = [reply]
    result = _invoke(status, storage="媒体", selection_id="A" * 26)
    assert result["code"] == reason and "private" not in str([result, host.logger.method_calls])
    host.send.assert_called_once()
    assert host.send.call_args.args[0].full_url.endswith("/resources/status")


def test_mp_transfer_group_follows_local_queue_and_ignores_unrelated_events(moviepilot, monkeypatch):
    host = moviepilot
    plugin = host.plugin
    timers = Mock(side_effect=lambda *args: Mock())
    monkeypatch.setattr(host.module, "Timer", timers)
    monkeypatch.setattr(host.module, "current_thread", lambda: plugin._transfer_timer)
    progress = host.module.ProgressHelper.return_value.get
    host.helper.get_storagies.return_value = [
        SimpleNamespace(id="mp-media", type="媒体", config={"driver": "flowpan_115_sdk"}),
        SimpleNamespace(id="mp-local", type="local", config={}),
    ]
    plugin.init_plugin(host.config)
    api = plugin._storage_api
    item = SimpleNamespace(storage="mp-local", path="/movie.mkv")
    for target, cancel in (("other", False), ("媒体", True)):
        plugin.transfer_started(SimpleNamespace(event_data=dict(fileitem=item, target_storage=target, cancel=cancel)))
    timers.assert_not_called()
    for path in ("/movie.mkv", "/movie.srt"):
        data = SimpleNamespace(fileitem=SimpleNamespace(storage="mp-local", path=path), target_storage="mp-media")
        plugin.transfer_started(SimpleNamespace(event_data=data))
    assert timers.call_count == 1 and not api._client.batch_active
    assert "mp:queue" in api._client._groups
    for path in ("/movie.mkv", "/movie.mkv", "/movie.srt"):
        info = {"target_item": {"storage": "媒体"}} if path.endswith(".mkv") else {}
        plugin.transfer_finished(SimpleNamespace(event_data={
            "fileitem": {"storage": "local", "path": path}, "transferinfo": info,
        }))
    assert not api._transfers
    progress.return_value = {"enable": True}
    plugin._check_transfer_queues()
    assert "mp:queue" in api._client._groups
    progress.return_value = {"enable": False}
    plugin._check_transfer_queues()
    assert not api._client._groups and not plugin._transfer_timer
    host.send.assert_not_called()
    plugin.stop_service()


def test_mp_missing_result_and_ambiguous_target_have_bounded_hold(moviepilot, monkeypatch):
    host = moviepilot
    plugin = host.plugin
    monkeypatch.setattr(host.module, "Timer", Mock())
    monkeypatch.setattr(host.module, "current_thread", lambda: plugin._transfer_timer)
    host.module.ProgressHelper.return_value.get.side_effect = RuntimeError
    plugin.init_plugin({
        **host.config, "storage_1_name": "移动", "storage_1_url": "/api/v1/storage/139/main",
        "storage_1_token": "mobile-secret",
    })
    source = {"storage": "local", "path": "/identical.mkv"}
    for target in ("媒体", "移动"):
        plugin.transfer_started(SimpleNamespace(event_data={"target_storage": target, "fileitem": source}))
    plugin.transfer_finished(SimpleNamespace(event_data={"fileitem": source}))
    plugin._check_transfer_queues()
    assert len(plugin._transfer_queues) == 2
    external = plugin._storages["移动"]
    external._transfer_deadline = 0
    plugin._check_transfer_queues()
    assert plugin._transfer_queues == {plugin._storage_api} and not external._client._groups
    external._client._batch_callback({
        "batch_id": "a" * 32, "status": "partial", "index_status": "completed",
        "library_status": "mobile-secret", "submitted": 1, "failed": 1, "message": "mobile-secret",
    })
    log = str(host.logger.warning.call_args)
    assert "移动" in log and "部分完成" in log and "mobile-secret" not in log
    external._client._batch_callback({
        "batch_id": "b" * 32, "status": "completed",
        "media": {"videos": 4, "indexed": 3, "cataloged": 2, "missing": 1, "unverified": 1, "path": "mobile-secret"},
    })
    log = str(host.logger.warning.call_args)
    assert "视频回执 4 个，已索引 3 个，已入库 2 个，未入库 1 个，待核实 1 个" in log
    assert "mobile-secret" not in log
    timer = plugin._transfer_timer
    plugin.stop_service()
    timer.cancel.assert_called_once()
    assert not plugin._transfer_queues
    host.send.assert_not_called()


@pytest.mark.parametrize("previous", ["flowpan_115_bridge", "flowpan_115_sdk", "other"])
def test_entry_only_updates_its_own_storage(moviepilot, previous):
    host = moviepilot
    existing = SimpleNamespace(id="existing", type="媒体", config={"driver": previous})
    host.helper.get_storagies.return_value = [existing]
    host.plugin.init_plugin(host.config)
    host.helper.add_storage.assert_not_called()
    if previous == "other":
        host.helper.set_storage.assert_not_called()
        assert not host.plugin.get_module() and not host.plugin.get_agent_tools()
        assert "已有其他存储" in str(host.plugin.get_page())
    else:
        host.helper.set_storage.assert_called_once()
        storage_id, config = host.helper.set_storage.call_args.args
        assert storage_id == "existing" and config["driver"] == "flowpan_115_sdk"
        assert host.config["external_api_token"] not in str(config)
        existing.config = config
        host.plugin.init_plugin(host.config)
        host.helper.set_storage.assert_called_once()
        assert host.plugin.get_module()
    host.send.assert_not_called()


@pytest.mark.parametrize("authorized", [True, False])
def test_entry_connection_uses_external_sdk_and_reports_result(moviepilot, authorized):
    host = moviepilot
    plugin = host.plugin
    plugin.init_plugin(host.config)
    host.send.assert_not_called()
    usage = {"total": 1024, "available": 512, "user_name": "测试账号"}
    body = (
        {"code": 200, "data": {"driver": "open", "result": usage}}
        if authorized else {"code": 403, "msg": "外部 API 权限不足", "data": {}}
    )
    reply = BytesIO(json.dumps(body).encode())
    reply.status, reply.headers = 200, {}
    host.send.side_effect = None
    host.send.return_value = reply
    result = plugin.test_connection()
    host.send.assert_called_once()
    request = host.send.call_args.args[0]
    assert request.full_url == "https://flowpan.invalid/base/api/v1/storage/115/auto/usage"
    assert request.get_method() == "POST" and json.loads(request.data) == {}
    assert request.get_header("Authorization") == "Bearer " + host.config["external_api_token"]
    assert result["success"] is authorized
    page = plugin.get_page()
    assert host.config["external_api_token"] not in str([result, page, host.logger.method_calls])
    if authorized:
        assert result["data"]["driver"] == "open" and result["data"]["usage"]["available"] == 512
        assert "测试账号" in str(page) and "OpenAPI" in str(page)
    else:
        assert "权限不足" in str(page) and result["data"]["storage"]["status"] == "error"
    plugin.stop_service()
    assert plugin._last_connection_test is None


@pytest.mark.parametrize("route", ["139/mobile", "plugins/wopan/unicom"])
def test_directory_cursor_round_trip_and_cache(moviepilot, route):
    host = moviepilot
    host.plugin.init_plugin({
        "enabled": True, "flowpan_url": "https://flowpan.invalid",
        "storage_1_name": "云盘", "storage_1_url": f"/api/v1/storage/{route}/",
        "storage_1_token": "fixture",
    })
    api = host.plugin._storages["云盘"]
    folder = SimpleNamespace(storage="云盘", type="dir", path="/large/", fileid="dir:01")
    pages = {"": (0, 200, "opaque/1"), "opaque/1": (200, 400, "opaque/2"), "opaque/2": (400, 401, "")}

    def reply(request, **kwargs):
        assert request.full_url.endswith(f"/{route}/dir/list-page")
        params = json.loads(request.data)
        assert params["parent_id"] == "dir:01" and params["limit"] == 200
        assert params.get("offset", 0) == 0
        first, end, cursor = pages[params.get("cursor", "")]
        rows = [{"ref": {"object_id": f"file:{i}"}, "name": f"{i}.mkv"} for i in range(first, end)]
        result = {"items": rows, "next_cursor": cursor, "has_more": bool(cursor),
                  "offset": first, "total": -1 if cursor else end}
        response = BytesIO(json.dumps({"code": 200, "data": {"result": result}}).encode())
        response.status, response.headers = 200, {}
        return response

    host.send.side_effect = reply
    items = host.plugin.list_files(folder)
    assert [item.fileid for item in items] == [f"file:{i}" for i in range(401)]
    assert host.plugin.list_files(folder) == items
    assert host.send.call_count == 3
    api.clear_list_cache()
    api._client.list = Mock(side_effect=[
        {"items": [{"id": "1", "name": "1.mkv"}], "has_more": True, "next_cursor": "loop"},
        {"items": [], "has_more": True, "next_cursor": "loop"},
    ])
    with pytest.raises(ValueError, match="分页未推进"):
        host.plugin.list_files(folder)
    assert api.list_cache_stats()["list_entry_count"] == 0


def test_external_search_skips_empty_pages_and_counts_only_matches(moviepilot):
    plugin = moviepilot.plugin
    plugin.init_plugin({
        "enabled": True, "flowpan_url": "https://flowpan.invalid",
        "storage_1_name": "云盘", "storage_1_url": "/api/v1/storage/plugins/wopan/a1/",
        "storage_1_token": "fixture",
    })
    client = plugin._storages["云盘"]._client
    client.capabilities = Mock(return_value={"root_id": "r", "actions": ["search", "usage"]})
    client.list = Mock(side_effect=[
        {"items": [{"id": "1", "name": "剧1"}], "has_more": True, "next_cursor": "a"},
        {"items": [], "has_more": True, "next_cursor": "b"},
        {"items": [{"id": "2", "name": "剧2"}], "has_more": False, "total": 401},
    ])
    result = plugin.search_files("云盘", "剧", offset=1, limit=1)
    assert [item.fileid for item in result["items"]] == ["2"]
    assert result["total"] == 2
    assert [call.kwargs["cursor"] for call in client.list.call_args_list] == ["", "a", "b"]
    assert all(call.kwargs["offset"] == 0 and call.kwargs["keyword"] == "剧"
               for call in client.list.call_args_list)


@pytest.mark.parametrize("stage", ["item", "list", "child"])
def test_agent_directory_errors_are_not_empty_results(moviepilot, monkeypatch, stage):
    host = moviepilot
    host.plugin.init_plugin(host.config)
    monkeypatch.setattr(host.module.flowpan_storage, "FLOWPAN_API_RETRY_DELAYS", (0,))
    tool = host.module.FlowpanStorageListTool()
    folder = {"file_id": 9, "path": "/media/", "type": "dir"}
    replies = []
    if stage != "item":
        replies.append(_sdk_reply(**folder))
    if stage == "child":
        replies.append(_sdk_reply(items=[
            {"file_id": 10, "path": "/media/one.mkv"},
            {"file_id": 11, "path": "/media/sub/", "type": "dir"},
        ]))
    host.send.side_effect = [*replies, TimeoutError("private.invalid")]
    result = _invoke(tool, path="/media/", recursive=stage == "child")
    assert not result["success"] and result["code"] == "storage_error"
    assert "items" not in result and "private.invalid" not in str(result)
    assert host.send.call_count == len(replies) + 1

    if stage == "list":
        item = SimpleNamespace(storage="媒体", path="/media/", type="dir", fileid="9")
        host.send.side_effect = [TimeoutError(), _sdk_reply(**folder), _sdk_reply(items=[])]
        assert host.plugin.list_files(item) == []
        empty = _invoke(tool, path="/media/")
        assert empty["success"] and empty["items"] == []


@pytest.mark.parametrize("message", ["未找到目标：media", "未找到目录：/media", "OpenAPI 未找到目标"])
def test_agent_reports_missing_directory_separately(moviepilot, message):
    host = moviepilot
    host.plugin.init_plugin(host.config)
    error = BytesIO(json.dumps({"code": 400, "msg": message, "data": {}}).encode())
    error.status, error.headers = 400, {}
    host.send.side_effect = [error]
    result = _invoke(host.module.FlowpanStorageListTool(), path="/media/")
    assert not result["success"] and result["code"] == "directory_not_found"
    assert "逐级核对" in result["message"]
    host.send.assert_called_once()


def test_recursive_agent_list_stops_after_matching_limit(moviepilot):
    host = moviepilot
    host.plugin.init_plugin(host.config)
    root = {"file_id": 0, "path": "/", "type": "dir"}
    host.send.side_effect = [
        _sdk_reply(**root),
        _sdk_reply(items=[
            {"file_id": 1, "path": "/skip.txt"},
            {"file_id": 2, "path": "/first", "type": "dir"},
            {"file_id": 3, "path": "/later", "type": "dir"},
        ]),
        _sdk_reply(items=[{"file_id": 4, "path": "/first/movie.mkv"}]),
        _sdk_reply(items=[{"file_id": 5, "path": "/later/last.mkv"}]),
    ]
    tool = host.module.FlowpanStorageListTool()
    result = _invoke(tool, recursive=True, extensions=[".MKV"], limit=1)
    assert [item["path"] for item in result["items"]] == ["/first/movie.mkv"]
    assert host.send.call_count == 3

    folder = SimpleNamespace(storage="媒体", path="/", type="dir", fileid="0")
    items = host.plugin.list_files(folder, recursion=True)
    assert isinstance(items, list)
    assert [item.path for item in items] == ["/skip.txt", "/first/movie.mkv", "/later/last.mkv"]
    assert host.send.call_count == 4


def test_external_storage_distinguishes_unknown_full_and_shared_quota(moviepilot):
    plugin = moviepilot.plugin
    plugin.init_plugin({
        "enabled": True, "flowpan_url": "https://flowpan.invalid",
        "storage_1_name": "云盘", "storage_1_url": "/api/v1/storage/139/mobile/",
        "storage_1_token": "fixture",
    })
    client = plugin._storages["云盘"]._client
    client.capabilities = Mock(return_value={"root_id": "r", "actions": ["usage"]})
    client.space = Mock(return_value={"total": None, "free": None})
    assert "未提供容量" in plugin.test_connection("云盘")["message"]
    client.space.return_value = {"total": 1024, "free": 0}
    assert plugin.storage_manage("云盘", "usage")["data"]["available"] == 0
    client.space.return_value = {"total": 655360 << 20, "used": 389109 << 20, "free": 266251 << 20}
    assert "容量 640.00 GB，已用 379.99 GB，可用 260.01 GB" in plugin.test_connection("云盘")["message"]
    data = plugin.storage_manage("云盘", "usage")["data"]
    assert data["total"] == 640 << 30 and data["available"] == 266251 << 20


def test_external_accounts_are_isolated_and_keep_opaque_ids(moviepilot):
    host = moviepilot
    plugin = host.plugin
    plugin.init_plugin({
        **host.config,
        "storage_1_name": "移动", "storage_1_url": "/api/v1/storage/139/139-main/", "storage_1_token": "mobile-secret",
        "storage_2_name": "联通", "storage_2_url": "https://other.invalid/api/v1/storage/plugins/wopan/a1/",
        "storage_2_token": "plugin-secret",
    })
    assert list(plugin._storages) == ["媒体", "移动", "联通"]
    assert len(host.helper.add_storage.call_args_list) == 3
    assert "plugin-secret" not in str([host.helper.method_calls, plugin.get_page(), plugin.get_form()])
    assert plugin.get_form()[1]["storage_3_token"] == ""
    host.send.assert_not_called()
    mobile, unicom = plugin._storages["移动"], plugin._storages["联通"]
    unicom._client = Mock(last_batch_id="mp-batch")
    unicom._client.capabilities.return_value = {"root_id": "root:001", "actions": ["dir/list-page", "move", "search"]}
    unicom._client.list.return_value = {
        "items": [{"id": "v1:abc", "parent_id": "root:001", "name": "剧", "is_dir": True}], "has_more": False,
    }
    assert plugin.support_transtype("联通") == {"move": "移动"}
    item = plugin.get_item_strict("联通", Path("/剧"))
    assert item.fileid == "v1:abc" and item.path == "/剧/"
    assert plugin.search_files("联通", "剧", "/剧")["cid"] == "v1:abc"
    with pytest.raises(ValueError):
        plugin.delete_files([item, SimpleNamespace(storage="移动", fileid="v1:abc")])
    unicom._client.delete.assert_not_called()
    unicom._client.batch_status.return_value = {
        "batch_id": "mp-batch", "status": "syncing", "submitted": 2, "index_status": "completed",
        "library_status": "syncing",
    }
    receipt = plugin.batch_status("联通")
    assert receipt["data"]["submitted"] == 2 and receipt["data"]["status"] == "syncing"
    assert "索引已完成，媒体库同步中" in receipt["message"]
    assert mobile is not unicom
    plugin.stop_service()
    unicom._client.close.assert_called_once()
