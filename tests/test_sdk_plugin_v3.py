"""Contract checks for the SDK-backed V3 Flowpan storage plugin."""

import ast
import importlib.util
import json
import sys
import urllib.request
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import BaseModel


ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins.v3" / "flowpaneventnotify"


def test_v3_package_uses_external_api_token_and_no_notification_entrypoints():
    package = json.loads((ROOT / "package.v3.json").read_text(encoding="utf-8"))["FlowpanEventNotify"]
    source = (PLUGIN / "__init__.py").read_text(encoding="utf-8-sig")

    assert package["version"] == "3.2.2"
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
        "app.agent.tools.base": SimpleNamespace(MoviePilotTool=BaseModel, run_agent_blocking=Mock()),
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
    }
    assert {entry["path"] for entry in plugin.get_api()} == {
        "/test_connection", "/clear_upload_states", "/clear_cache", "/batch_status"
    }
    form, defaults = plugin.get_form()
    fields = form[0]["content"][0]["content"]
    inputs = {item["content"][0]["props"]["model"]: item["content"][0]["props"] for item in fields}
    assert inputs["external_api_token"]["type"] == "password"
    assert defaults["external_api_token"] == "" and defaults["storage_backend"] == "auto"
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
