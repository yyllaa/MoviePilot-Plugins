"""Run MoviePilot V3 storage tools with an offline plugin and real input schemas."""

import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import BaseModel


TOOLS = Path(__file__).resolve().parents[1] / "plugins.v3" / "flowpaneventnotify" / "agent_tools.py"


@pytest.fixture
def agent(monkeypatch):
    plugin = Mock(_enabled=True, _storage_name="媒体", _storage_backend="auto")
    manager = SimpleNamespace(running_plugins={"FlowpanEventNotify": plugin})

    async def blocking(bucket, func):
        assert bucket == "storage"
        return func()

    modules = {
        "app.agent.tools.base": SimpleNamespace(MoviePilotTool=BaseModel, run_agent_blocking=blocking),
        "app.agent.tools.tags": SimpleNamespace(ToolTag=SimpleNamespace(Admin="admin", Read="read", Write="write")),
        "app.sdk.plugin": SimpleNamespace(PluginManager=lambda: manager),
        "app.sdk.logging": SimpleNamespace(logger=Mock()),
        "app.schemas": SimpleNamespace(FileItem=SimpleNamespace),
    }
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    spec = importlib.util.spec_from_file_location("flowpan_agent_tools", TOOLS)
    tools = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tools)
    instances = [getattr(tools, name)() for name in tools.__all__]
    return plugin, {tool.name: tool for tool in instances}


def invoke(agent, tool_name, **kwargs):
    tool = agent[1]["flowpan_storage_" + tool_name]
    args = tool.args_schema(**kwargs).model_dump()
    return json.loads(asyncio.run(tool.run(**args)))


def test_only_supported_admin_tools_are_exposed(agent):
    _, tools = agent
    assert set(tools) == {
        "flowpan_storage_" + name
        for name in ("usage", "list", "item", "check", "search", "folder", "manage")
    } | {"flowpan_resource_search", "flowpan_resource_submit", "flowpan_resource_status"}
    for tool in tools.values():
        assert tool.require_admin and "admin" in tool.tags
        assert ("write" in tool.tags) == (tool.name in {
            "flowpan_storage_folder", "flowpan_storage_manage", "flowpan_resource_submit",
        })
        assert "通知" not in tool.description


def test_disabled_or_uninitialized_plugin_cannot_execute_writes(agent):
    plugin, _ = agent
    plugin._enabled = False
    assert not invoke(agent, "manage", action="delete", file_id=42)["success"]
    plugin._enabled, plugin._storage_api = True, None
    assert not invoke(agent, "manage", action="delete", file_id=42)["success"]
    plugin.delete_file.assert_not_called()


def test_usage_passes_through_permission_failure_instead_of_reporting_zero(agent):
    plugin, _ = agent
    plugin.storage_manage.return_value = {"success": False, "message": "读取权限不足"}
    assert invoke(agent, "usage") == plugin.storage_manage.return_value
    plugin.storage_manage.assert_called_once_with("媒体", "usage")
    plugin.storage_manage.return_value = {"success": True, "data": {"total": 100, "available": 25}}
    plugin.support_transtype.return_value = {"copy": "复制"}
    result = invoke(agent, "usage")
    assert result["usage"]["available"] == 25 and result["storage_backend"] == "auto"


def test_search_respects_directory_and_does_not_retry_at_root(agent):
    plugin, _ = agent
    item = SimpleNamespace(fileid="9007199254740993", name="测试.mkv")
    plugin.search_files.return_value = {"cid": 9, "items": [item], "total": 1, "offset": 0, "limit": 200}
    result = invoke(agent, "search", keyword=" 测试 ", path="/电影", offset=-1, limit=500)
    plugin.search_files.assert_called_once_with("媒体", keyword="测试", path="/电影", offset=0, limit=200)
    assert result["cid"] == 9 and result["items"][0]["fileid"] == item.fileid
    plugin.search_files.reset_mock()
    plugin.search_files.side_effect = ValueError("搜索目录不存在或不可用")
    assert not invoke(agent, "search", keyword="测试", path="/未知")["success"]
    plugin.search_files.assert_called_once()


def test_browse_filter_check_and_get_parent(agent):
    plugin, _ = agent
    folder = SimpleNamespace(path="/电影/", type="dir", fileid="9")
    movie = SimpleNamespace(path="/电影/测试.mkv", type="file", extension="mkv")
    plugin.get_item_strict.return_value = folder
    plugin.list_files.return_value = [folder, movie]
    result = invoke(agent, "list", path="/电影", recursive=True, extensions=[".MKV"])
    plugin.list_files.assert_called_once_with(folder, recursion=True)
    assert result["items"] == [vars(movie)]
    plugin.get_item.return_value = movie
    plugin.get_parent_item.return_value = folder
    assert invoke(agent, "item", path=movie.path, mode="parent")["item"] == vars(folder)
    assert invoke(agent, "check", path=movie.path, extensions=["mkv"])["any_files"]


def test_folder_and_upload_use_the_configured_storage(agent):
    plugin, _ = agent
    folder = plugin.get_folder.return_value = SimpleNamespace(path="/电影/", type="dir")
    assert invoke(agent, "folder", path="/电影")["success"]
    plugin.get_folder.assert_called_once_with("媒体", Path("/电影"))
    plugin.upload_file.return_value = SimpleNamespace(path="/电影/新.mkv", type="file")
    assert invoke(agent, "manage", action="upload", path="/电影", local_path="/tmp/原.mkv", name="新.mkv")["success"]
    plugin.upload_file.assert_called_once_with(folder, Path("/tmp/原.mkv"), new_name="新.mkv")


def test_agent_writes_only_to_an_explicit_account_when_multiple_exist(agent):
    plugin, _ = agent
    plugin._storages = {"媒体": Mock(last_batch_id="", _storage_backend="cookie"), "联通": Mock(last_batch_id="batch1", _storage_backend="wopan")}
    assert len(invoke(agent, "usage", action="list")["storages"]) == 2
    plugin._storages["联通"].capabilities.return_value = {"driver": "wopan", "actions": ["item"], "batch": True}
    assert invoke(agent, "usage", action="capabilities", storage="联通")["actions"] == ["item"]
    assert not invoke(agent, "manage", action="delete", file_id="obj:xyz")["success"]
    plugin.delete_file.assert_not_called()
    result = invoke(agent, "manage", action="delete", storage="联通", file_id="obj:xyz")
    assert result["success"] and result["batch_id"] == "batch1"
    item = plugin.delete_file.call_args.args[0]
    assert item.storage == "联通" and item.fileid == "obj:xyz"
