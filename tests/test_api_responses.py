"""Exercise the public plugin routes through FastAPI, without a cloud account."""

import ast
import os
from pathlib import Path
from threading import Lock
import time
from typing import Any, Dict
from unittest.mock import Mock
from urllib.parse import urlsplit

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest


ROOT = Path(os.environ.get("FLOWPAN_PLUGIN_ROOT", Path(__file__).resolve().parents[1]))
PUBLIC_METHODS = {
    "test_connection", "clear_upload_states", "retry_notification", "clear_cache",
    "_format_size_text", "_load_notification_state", "_project_url",
    "_test_storage_connection", "_test_notification_connection", "_notify_url",
}


@pytest.fixture(params=["v2", "v3"])
def plugin(request):
    if request.param == "v3":
        pytest.skip("V3 已改用 SDK 存储测试，旧通知响应合同不再适用")
    path = ROOT / f"plugins.{request.param}" / "flowpaneventnotify" / "__init__.py"
    module = ast.parse(path.read_text(encoding="utf-8-sig"))
    original = next(n for n in module.body if isinstance(n, ast.ClassDef))
    methods = [n for n in original.body if isinstance(n, ast.FunctionDef) and n.name in PUBLIC_METHODS]
    probe_class = ast.ClassDef(name="Probe", bases=[], keywords=[], body=methods, decorator_list=[])
    ast.fix_missing_locations(probe_class)
    constants = [
        node for node in module.body if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "NOTIFICATION_STATE_TTL_SECONDS"
                for target in node.targets)
    ]
    code = ast.Module(body=[*constants, probe_class], type_ignores=[])
    request_utils = Mock()
    scope = {
        "time": time, "monotonic": time.monotonic, "logger": Mock(), "Dict": Dict, "Any": Any,
        "urlsplit": urlsplit, "RequestUtils": request_utils,
    }
    exec(compile("from __future__ import annotations\n" + ast.unparse(code), str(path), "exec"), scope)
    probe = scope["Probe"]()
    probe.version = request.param
    probe._storage_bridge_enabled = True
    probe._storage_backend = "cookie"
    probe._lock = Lock()
    probe._last_connection_test = None
    probe._last_notification = {}
    probe._queue_notification = Mock(return_value=True)
    probe._enabled = False
    probe._flowpan_url = "http://flowpan:8080/base"
    probe._token = "test-notification-token"
    probe.request_utils = request_utils
    probe._storage_api = Mock()
    probe._storage_api.probe_connection.return_value = {"total": 1024, "available": 512}
    probe._storage_api.list_cache_stats.return_value = {
        "enabled": True, "entry_count": 2, "ttl_seconds": 300,
    }
    probe._storage_api.clear_upload_states.return_value = 3
    return probe


def call_route(plugin, method):
    app = FastAPI()
    # MoviePilot registers plugin endpoints with the ordinary APIRoute; it does
    # not convert plugin-specific response formats into its standard envelope.
    app.add_api_route("/api/v1/plugin/FlowpanEventNotify/" + method, getattr(plugin, method), methods=["POST"])
    with TestClient(app) as client:
        response = client.post("/api/v1/plugin/FlowpanEventNotify/" + method)
    assert response.status_code == 200
    result = response.json()
    # This is the public MoviePilot API contract, also checked by its frontend.
    assert set(result) == {"success", "message", "data"}, result
    assert type(result["success"]) is bool
    assert isinstance(result["message"], str) and result["message"]
    return result


@pytest.mark.parametrize("backend", ["cookie", "open"])
def test_connection_success_preserves_details(plugin, backend):
    plugin._storage_backend = backend
    result = call_route(plugin, "test_connection")
    assert result["success"] is True
    assert "连接测试成功" in result["message"]
    assert result["data"]["backend"] == backend
    assert result["data"]["usage"] == {"total": 1024, "available": 512}
    assert result["data"]["cache"]["entry_count"] == 2
    assert result["data"]["latency_ms"] >= 1
    assert result["data"]["tested_at"]
    if plugin.version == "v3":
        assert result["data"]["storage"]["status"] == "ok"
        assert result["data"]["notification"]["status"] == "disabled"
        assert plugin._last_connection_test["checks"] == [result["data"]["storage"], result["data"]["notification"]]
    else:
        assert plugin._last_connection_test["tone"] == "success"
    plugin._storage_api.probe_connection.assert_called_once_with()


def test_connection_disabled_returns_business_failure_without_probe(plugin):
    plugin._storage_bridge_enabled = False
    result = call_route(plugin, "test_connection")
    if plugin.version == "v3":
        assert result["success"] is False
        assert result["data"]["storage"]["status"] == "disabled"
        assert result["data"]["notification"]["status"] == "disabled"
    else:
        assert result == {"success": False, "message": "请先启用 Flowpan 115 存储桥", "data": None}
    plugin._storage_api.probe_connection.assert_not_called()


def test_connection_uninitialized_returns_business_failure(plugin):
    plugin._storage_api = None
    result = call_route(plugin, "test_connection")
    if plugin.version == "v3":
        assert result["success"] is False
        assert result["data"]["storage"]["message"] == "存储桥未初始化，请检查地址和密钥"
    else:
        assert result == {"success": False, "message": "存储桥未初始化，请检查地址和密钥", "data": None}


@pytest.mark.parametrize("error", [
    "Flowpan HTTP 401: 事件通知密钥无效", "Flowpan HTTP 403: 权限不足",
    "Flowpan HTTP 503: 服务暂不可用", "Flowpan request timed out",
])
def test_connection_failure_preserves_actual_error(plugin, error):
    plugin._storage_api.probe_connection.side_effect = RuntimeError(error)
    result = call_route(plugin, "test_connection")
    if plugin.version == "v3":
        assert result["success"] is False
        assert result["data"]["storage"]["status"] == "error"
        assert error in result["data"]["storage"]["message"]
    else:
        assert result == {"success": False, "message": "连接测试失败：" + error, "data": None}
        assert plugin._last_connection_test == {"tone": "error", "text": result["message"]}
    plugin._storage_api.probe_connection.assert_called_once_with()


@pytest.mark.parametrize("plugin", ["v3"], indirect=True)
@pytest.mark.parametrize(("storage", "http_status", "payload", "notification", "success"), [
    ("disabled", 200, {"code": 200, "data": {"configured": True, "source_name": "媒体盘"}}, "ok", True),
    ("error", 200, {"code": 200, "data": {"configured": True, "source_name": "媒体盘"}}, "ok", False),
    ("ok", 200, {"code": 400}, "error", False),
    ("ok", 401, {"code": 401}, "error", False),
    ("ok", 405, {"code": 405}, "unsupported", True),
    ("disabled", 405, {"code": 405}, "unsupported", False),
    ("ok", 200, {"code": 200, "data": {"accepted": True}}, "error", False),
])
def test_v3_connection_reports_storage_and_notification_independently(plugin, storage, http_status, payload, notification, success):
    plugin._enabled = True
    plugin._storage_bridge_enabled = storage != "disabled"
    if storage == "error":
        plugin._storage_api.probe_connection.side_effect = RuntimeError("storage unavailable")
    if storage == "ok":
        plugin._storage_api.probe_connection.return_value["user_name"] = "上传账号"
    response = Mock(status_code=http_status)
    response.json.return_value = payload
    request = plugin.request_utils.return_value
    request.get_res.return_value = response

    result = call_route(plugin, "test_connection")

    assert result["success"] is success
    assert result["data"]["storage"]["status"] == storage
    assert result["data"]["notification"]["status"] == notification
    if storage == "ok":
        assert "上传账号" in result["message"]
    if notification == "ok":
        assert "媒体盘" in result["message"]
    plugin.request_utils.assert_called_once_with(headers={"Authorization": "Bearer test-notification-token"}, timeout=10)
    request.get_res.assert_called_once_with(
        url="http://flowpan:8080/base/api/video-library/moviepilot/notify", allow_redirects=False,
    )
    request.post_res.assert_not_called()
    response.close.assert_called_once()


@pytest.mark.parametrize("outcome", ["success", "uninitialized", "error"])
def test_clear_upload_states_response(plugin, outcome):
    if outcome == "uninitialized":
        plugin._storage_api = None
    elif outcome == "error":
        plugin._storage_api.clear_upload_states.side_effect = RuntimeError("fixture error")
    result = call_route(plugin, "clear_upload_states")
    assert result["success"] is (outcome == "success")
    if outcome == "success":
        assert result["data"] == {"removed": 3, "backend": "cookie"}
        plugin._storage_api.clear_upload_states.assert_called_once_with(current_backend_only=True)
    else:
        assert result["data"] is None


@pytest.mark.parametrize("outcome", ["success", "uninitialized", "error"])
def test_clear_cache_response(plugin, outcome):
    if plugin.version == "v2":
        pytest.skip("V2 does not expose the clear_cache route")
    if outcome == "uninitialized":
        plugin._storage_api = None
    elif outcome == "error":
        plugin._storage_api.clear_list_cache.side_effect = RuntimeError("fixture error")
    result = call_route(plugin, "clear_cache")
    assert result["success"] is (outcome == "success")
    if outcome == "success":
        assert result["data"] == {"backend": "cookie"}
        plugin._storage_api.clear_list_cache.assert_called_once_with()
    else:
        assert result["data"] is None


@pytest.mark.parametrize("outcome", ["queued", "no_failure", "not_configured"])
def test_retry_notification_response(plugin, outcome):
    if plugin.version == "v2":
        pytest.skip("V2 does not expose the retry_notification route")
    if outcome != "no_failure":
        plugin._last_notification = {"status": "error", "event_count": 4}
    if outcome == "not_configured":
        plugin._queue_notification.return_value = False
    result = call_route(plugin, "retry_notification")
    assert result["success"] is (outcome == "queued")
    assert result["data"] == ({"events": 4} if outcome == "queued" else None)
    if outcome == "no_failure":
        plugin._queue_notification.assert_not_called()
    else:
        plugin._queue_notification.assert_called_once_with(4, "手动重试")


def test_retry_notification_preserves_paths_from_legacy_callback(plugin):
    if plugin.version == "v2":
        pytest.skip("V2 does not persist or retry notification history")

    plugin._flowpan_url = "https://flowpan.example/subpath"
    parent_paths = ["/影视/电视剧", "/影视/电影"]
    plugin.get_data = Mock(return_value={
        "status": "error",
        "event_count": 4,
        "attempt": 3,
        "text": "Flowpan unavailable",
        "at": int(time.time()) - 60,
        "notify_url": plugin._flowpan_url + "/api/video-library/moviepilot/notify?legacy=true",
        "storage_backend": "cookie",
        "parent_paths": parent_paths,
    })

    plugin._last_notification = plugin._load_notification_state()
    plugin.get_data.assert_called_once_with("last_notification")
    result = call_route(plugin, "retry_notification")

    assert result["success"] is True
    assert result["data"] == {"events": 4}
    plugin._queue_notification.assert_called_once_with(4, "手动重试", parent_paths=tuple(parent_paths))
