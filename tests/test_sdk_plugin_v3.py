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

    assert package["version"] == "3.3.0"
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
    } | {"flowpan_resource_search", "flowpan_resource_submit", "flowpan_resource_status"}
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


@pytest.mark.parametrize("route", ["139/mobile", "plugins/wopan/unicom"])
def test_resource_search_uses_only_the_selected_connection(moviepilot, route):
    host = moviepilot
    config = dict(host.config, storage_1_name="其他", storage_1_token="fixture-other-key",
                  storage_1_url=f"https://private.invalid/mp/api/v1/storage/{route}/",
                  resource_search_provider="resource-dian-openapi")
    host.plugin.init_plugin(config)
    search = _resource_tool(host, "search")
    assert _invoke(search, keyword="示例")["storages"] == ["媒体", "其他"]
    assert _invoke(search, keyword="示例", provider="re0", storage="其他")["code"] == "provider_disabled"
    host.send.assert_not_called()
    host.plugin.init_plugin(dict(config, resource_search_storage="其他"))
    saved = host.plugin.update_config.call_args.args[0]
    assert saved["resource_search_storage"] == "其他" and saved["resource_agent_enabled"]
    host.plugin.init_plugin(saved)
    item = _resource("resource-dian-openapi")
    target = "139" if route.startswith("139/") else "wopan"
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
                                       "season": 1, "episodes": [3, 5], "providers": ["re0", "resource-dian-openapi"]}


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
    paid = _invoke(submit, **selection)
    assert not paid["submitted"] and paid["code"] == "points_required" and paid["execution_outcome"] == "failed"
    unknown = _invoke(submit, **selection)
    assert unknown["execution_outcome"] == "unknown" and not unknown["done"]
    assert "private" not in str([pending, done, paid, unknown, host.logger.method_calls])
    assert host.send.call_count == 4
    for call, action in zip(host.send.call_args_list, ("submit", "status", "submit", "submit")):
        request = call.args[0]
        assert request.full_url.endswith("/139/mobile/resources/" + action)
        assert request.get_header("Authorization") == "Bearer fixture-other-key"
        assert json.loads(request.data) == {"selection_id": selection["selection_id"]}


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
