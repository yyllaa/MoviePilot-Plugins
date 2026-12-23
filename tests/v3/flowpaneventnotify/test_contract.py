import ast
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urlsplit

from pydantic import BaseModel
import pytest


ROOT = Path(__file__).resolve().parents[3]
PLUGIN = ROOT / "plugins.v3" / "flowpaneventnotify"


@pytest.mark.parametrize(("generation", "version"), [("v2", "1.1.39"), ("v3", "3.1.0")])
def test_market_index_and_source_are_aligned(generation, version):
    package = json.loads((ROOT / f"package.{generation}.json").read_text(encoding="utf-8"))["FlowpanEventNotify"]
    source = (ROOT / f"plugins.{generation}" / "flowpaneventnotify" / "__init__.py").read_text(encoding="utf-8")

    assert package["version"] == version
    assert f'plugin_version = "{version}"' in source
    assert f"v{version}" in package["history"]
    assert package["release"] is True
    if generation == "v3":
        assert package["system_version"] == ">=3.0.0"


def test_v3_source_does_not_add_legacy_imports():
    legacy_prefixes = ("from app.core.", "from app.helper.", "from app.utils.", "from app.log ", "from app.plugins ")
    for path in PLUGIN.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert not any(line.startswith(legacy_prefixes) for line in text.splitlines()), path


def test_v3_runtime_capabilities_are_real():
    source = (PLUGIN / "__init__.py").read_text(encoding="utf-8-sig")
    if 'plugin_version = "3.1.0"' in source:
        assert "external_api_token" in source
        assert "Flowpan 115 SDK" in source
        assert "retry_notification" not in source
        assert "flowpan_sync" not in source
        return
    assert '"cmd": "/flowpan_sync"' in source
    assert '"id": "flowpan_sync"' in source
    assert "def action_flowpan_sync" in source
    assert "@eventmanager.register(EventType.PluginAction)" in source
    assert "def retry_notification" in source
    assert "def clear_cache" in source
    assert "def _build_config_summary" in source
    assert "save_data(\"last_notification\"" in source


def test_storage_auth_and_context_failures_invalidate_cache():
    source = ast.parse((PLUGIN / "flowpan_storage.py").read_text(encoding="utf-8"))
    plugin = next(node for node in source.body if isinstance(node, ast.ClassDef))
    method = next(node for node in plugin.body if isinstance(node, ast.FunctionDef)
                  and node.name == "_should_clear_cache")
    scope = {}
    exec(compile("from __future__ import annotations\n" + ast.unparse(method), "storage", "exec"), scope)
    helper = scope["_should_clear_cache"]
    helper = getattr(helper, "__func__", helper)

    assert helper(200, 40140117, "刷新过于频繁")
    assert helper(200, 40140137, "refresh_token 已失效")
    assert helper(0, 0, "context canceled")
    assert not helper(500, 0, "server temporarily unavailable")


def test_expired_upload_states_only_remove_old_current_backend_entries(tmp_path, monkeypatch):
    source = ast.parse((PLUGIN / "flowpan_storage.py").read_text(encoding="utf-8"))
    plugin = next(node for node in source.body if isinstance(node, ast.ClassDef))
    names = {"cleanup_expired_upload_states"}
    methods = [node for node in plugin.body if isinstance(node, ast.FunctionDef) and node.name in names]
    scope = {"Path": Path, "time": __import__("time"), "logger": Mock()}
    module = ast.Module(body=methods, type_ignores=[])
    exec(compile("from __future__ import annotations\n" + ast.unparse(module), "storage", "exec"), scope)

    now = 1_000_000
    monkeypatch.setattr(scope["time"], "time", lambda: now)
    old_file = tmp_path / "old.json"
    new_file = tmp_path / "new.json"
    other_file = tmp_path / "other.json"
    for path in (old_file, new_file, other_file):
        path.write_text("{}", encoding="utf-8")

    class Probe:
        cleanup_expired_upload_states = scope["cleanup_expired_upload_states"]
        _upload_state_ttl = 100
        _storage_backend = "cookie"

        def _upload_state_entries(self):
            return [
                {"backend": "cookie", "updated_at": now - 101, "file": str(old_file)},
                {"backend": "cookie", "updated_at": now - 99, "file": str(new_file)},
                {"backend": "open", "updated_at": now - 101, "file": str(other_file)},
            ]

    assert Probe().cleanup_expired_upload_states() == 1
    assert not old_file.exists()
    assert new_file.exists()
    assert other_file.exists()


def test_notification_triggers_are_serialized_and_pending_events_are_drained():
    if not (PLUGIN / "__init__.py").read_text(encoding="utf-8-sig").find('plugin_version = "3.1.0"') < 0:
        pytest.skip("V3 已移除事件通知")
    source = ast.parse((PLUGIN / "__init__.py").read_text(encoding="utf-8-sig"))
    plugin = next(node for node in source.body if isinstance(node, ast.ClassDef))
    names = {
        "_queue_notification",
        "_start_notification_worker",
        "_run_notification",
        "_merge_parent_paths",
    }
    methods = [node for node in plugin.body if isinstance(node, ast.FunctionDef) and node.name in names]
    scope = {"Thread": threading.Thread, "logger": Mock(), "NOTIFICATION_MAX_PARENT_PATHS": 32}
    module = ast.Module(body=methods, type_ignores=[])
    exec(compile("from __future__ import annotations\n" + ast.unparse(module), "plugin", "exec"), scope)

    class Probe:
        _queue_notification = scope["_queue_notification"]
        _run_notification = scope["_run_notification"]
        _merge_parent_paths = scope["_merge_parent_paths"]

        def __init__(self):
            self._enabled = True
            self._flowpan_url = "http://flowpan"
            self._token = "token"
            self._lock = threading.Lock()
            self._notification_inflight = False
            self._pending_notification_count = 0
            self._pending_notification_paths = ()
            self._notification_generation = 0
            self.started = []

        def _start_notification_worker(self, event_count, generation, parent_paths):
            self.started.append((event_count, generation, parent_paths))

        def _notify_flowpan(self, event_count, parent_paths):
            self.sent = getattr(self, "sent", []) + [(event_count, parent_paths)]

    probe = Probe()
    first = (2, 0, ("/库/甲",))
    assert probe._queue_notification(2, "自动", first[2])
    assert probe._queue_notification(1, "自动", ("/库/乙",))
    assert probe._queue_notification(2, "自动", ("/库/乙", "/库/丙"))
    assert probe.started == [first]

    probe._run_notification(*first)
    second = (3, 0, ("/库/乙", "/库/丙"))
    assert probe.started == [first, second]
    assert probe._queue_notification(1, "自动", ("/库/丁",))
    assert probe._queue_notification(1, "手动")
    assert probe._queue_notification(1, "自动", ("/库/戊",))

    probe._run_notification(*second)
    third = (3, 0, None)
    assert probe.started == [first, second, third]
    probe._run_notification(*third)
    assert probe.sent == [(2, first[2]), (3, second[2]), (3, None)]
    assert probe._pending_notification_count == 0
    assert probe._pending_notification_paths == ()


@pytest.mark.parametrize("version", ["v2", "v3"])
def test_notification_sends_complete_deduplicated_parent_paths(version):
    if version == "v3":
        pytest.skip("V3 已移除事件通知")
    source = ast.parse(
        (ROOT / f"plugins.{version}" / "flowpaneventnotify" / "__init__.py")
        .read_text(encoding="utf-8-sig")
    )
    plugin = next(node for node in source.body if isinstance(node, ast.ClassDef))
    names = {
        "on_transfer_complete", "_flush_batch", "_notify_flowpan", "_notify_url", "_notification_receipt",
        "_event_target_storage", "_event_target_path", "_event_target_item", "_item_value",
        "_event_transfer_info", "_parent_path", "_event_parent_paths", "_merge_parent_paths",
        "_notify_after_storage_upload", "_upload_notify_key", "_prune_upload_notify_cache",
    }
    methods = [node for node in plugin.body if isinstance(node, ast.FunctionDef) and node.name in names]
    for method in methods:
        if method.name == "on_transfer_complete":
            method.decorator_list = []
    plugin.bases = []
    plugin.body = methods
    constants = [
        node for node in source.body if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id in {
            "NOTIFICATION_MAX_PARENT_PATHS", "NOTIFICATION_MAX_BODY_BYTES", "UPLOAD_NOTIFY_DEDUPE_SECONDS",
        } for target in node.targets)
    ]
    response = Mock(status_code=202)
    response.json.return_value = {"code": 202, "data": {"accepted": True}}
    request_utils = Mock()
    request_utils.return_value.post_res.return_value = response

    class TestWorker:
        def __init__(self, target, args=()):
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)

    scope = {
        "Thread": TestWorker, "Timer": Mock(), "logger": Mock(),
        "RequestUtils": request_utils, "monotonic": Mock(return_value=1000.0), "json": json,
        "sleep": Mock(),
        "urlsplit": urlsplit,
    }
    module = ast.Module(body=[*constants, plugin], type_ignores=[])
    exec(compile("from __future__ import annotations\n" + ast.unparse(module), "plugin", "exec"), scope)
    probe = scope["FlowpanEventNotify"]()
    probe._enabled = True
    probe._flowpan_url = "http://flowpan:8080/flowpan"
    probe._token = "token"
    probe._storage_name = "fixture"
    probe._target_storages = {"fixture"}
    probe._event_count = 0
    probe._event_parent_dirs = ()
    probe._quiet_seconds = 30
    probe._max_wait_seconds = 60
    probe._timer = None
    probe._lock = threading.Lock()
    probe._upload_notify_cache = {}
    probe._was_storage_upload_notified = Mock(return_value=False)
    probe._remember_notification = Mock()
    probe._queue_notification = lambda count, _, paths=None: probe._notify_flowpan(count, paths)
    posts = request_utils.return_value.post_res

    def event(path, **transfer):
        return SimpleNamespace(event_data={"transferinfo": {
            "target_item": {"storage": "fixture", "type": "file", "path": path},
            "transfer_type": "copy",
            **transfer,
        }})

    first = event("/影视/甲/影片.mkv", file_list_new=["/影视/甲/影片.ass", "/影视/乙/另一部.mkv"])
    probe.on_transfer_complete(first)
    probe.on_transfer_complete(event("/影视/甲/另一部.mkv"))
    probe._flush_batch()
    assert posts.call_args.kwargs["url"] == "http://flowpan:8080/flowpan/api/video-library/moviepilot/notify"
    assert request_utils.call_args.kwargs["headers"]["Authorization"] == "Bearer token"
    assert posts.call_args.kwargs["json"] == {
        "source": "moviepilot", "events": 2, "parent_paths": ["/影视/甲", "/影视/乙"],
    }

    # One incomplete event invalidates the complete batch, including later events.
    probe.on_transfer_complete(first)
    probe.on_transfer_complete(event("/影视/../其他/无效.mkv"))
    probe.on_transfer_complete(first)
    probe._flush_batch()
    assert posts.call_args.kwargs["json"] == {"source": "moviepilot", "events": 3}

    probe.on_transfer_complete(first)
    scope["monotonic"].return_value = 1061.0
    probe.on_transfer_complete(event("/影视/丙/影片.mkv"))
    assert posts.call_args.kwargs["json"] == {
        "source": "moviepilot", "events": 2, "parent_paths": ["/影视/甲", "/影视/乙", "/影视/丙"],
    }

    probe._notify_after_storage_upload(SimpleNamespace(storage="fixture", path="/影片/上传.mkv"))
    assert posts.call_args.kwargs["json"] == {
        "source": "moviepilot", "events": 1, "parent_paths": ["/影片"],
    }
    # A just-notified upload only suppresses an event fully covered by that upload.
    probe._was_storage_upload_notified.return_value = True
    posts.reset_mock()
    probe.on_transfer_complete(event("/影片/上传.mkv"))
    probe._flush_batch()
    posts.assert_not_called()
    probe.on_transfer_complete(event("/影片/上传.mkv", file_list_new=["/别处/另一部.mkv"]))
    probe._flush_batch()
    assert posts.call_args.kwargs["json"]["parent_paths"] == ["/影片", "/别处"]

    probe._target_storages.add("another_drive")
    assert probe._event_parent_paths(first, "fixture") is None
    probe._target_storages.remove("another_drive")
    assert probe._event_parent_paths(event("/影片/上传.mkv", file_count=2), "fixture") is None
    assert probe._event_parent_paths(event("/影片/上传.mkv", transfer_type="move", fileitem={
        "storage": "fixture", "path": "/源/另一部.mkv",
    }), "fixture") is None
    assert probe._event_parent_paths(event("/影片/上传.mkv", transfer_type="move", fileitem={
        "storage": "local",
    }), "fixture") == ("/影片",)
    assert probe._event_parent_paths(event("/根目录的文件.mkv"), "fixture") is None
    assert probe._event_parent_paths(event("/影片/文件.mkv", transfer_type=None), "fixture") is None
    assert probe._event_parent_paths(event("/影片/上传.mkv", file_list_new=[
        f"/目录{number}/影片.mkv" for number in range(33)
    ]), "fixture") is None
    probe._notify_flowpan(2, ("/" + "甲" * 1000, "/" + "乙" * 1000))
    assert posts.call_args.kwargs["json"] == {"source": "moviepilot", "events": 2}

    # Flowpan reports an unbound account as an HTTP 200 business error.
    posts.reset_mock()
    probe._remember_notification.reset_mock()
    response.status_code = 200
    response.json.return_value = {"code": 400, "data": {}, "msg": "请先绑定网盘"}
    probe._notify_flowpan(1, ("/影片",))
    posts.assert_called_once()
    scope["logger"].error.assert_called_with("【Flowpan事件通知】本批 %d 个事件通知失败：%s", 1, "请先绑定网盘")
    if version == "v3":
        probe._remember_notification.assert_called_once_with("error", 1, 1, "请先绑定网盘", ("/影片",))

    # A proxy's HTML response lacks the receipt and cannot confirm delivery.
    posts.reset_mock()
    response.json.side_effect = ValueError("invalid JSON")
    probe._notify_flowpan(1)
    posts.assert_called_once()
    scope["logger"].error.assert_called_with(
        "【Flowpan事件通知】本批 %d 个事件通知失败：%s", 1, "Flowpan 响应未确认受理（HTTP 200）"
    )

    posts.reset_mock()
    response.json.side_effect = None
    response.json.return_value = {"code": 200, "data": {"accepted": True}}
    unavailable = Mock(status_code=503)
    unavailable.json.return_value = {"code": 503, "msg": "服务正在关闭"}
    posts.side_effect = [unavailable, response]
    probe._notify_flowpan(1)
    assert posts.call_count == 2
    scope["sleep"].assert_called_once_with(5)
    unavailable.close.assert_called_once()
    scope["logger"].info.assert_called_with("【Flowpan事件通知】已通知 Flowpan，本批共 %d 个完成事件", 1)


@pytest.mark.parametrize("version", ["v2", "v3"])
def test_bridge_address_is_shared_with_notifications(version):
    if version == "v3":
        pytest.skip("V3 已移除事件通知")
    text = (ROOT / f"plugins.{version}" / "flowpaneventnotify" / "__init__.py").read_text(encoding="utf-8-sig")
    source = ast.parse(text)
    plugin = next(node for node in source.body if isinstance(node, ast.ClassDef))
    methods = [node for node in plugin.body if isinstance(node, ast.FunctionDef)
               and node.name in {"_notify_url", "_project_url"}]
    scope = {"urlsplit": urlsplit}
    module = ast.Module(body=methods, type_ignores=[])
    exec(compile("from __future__ import annotations\n" + ast.unparse(module), "plugin", "exec"), scope)

    notify_url = scope["_notify_url"]
    endpoint = "/api/video-library/moviepilot/notify"
    project_url = scope["_project_url"]
    base = "https://flowpan.example/flowpan"
    legacy = base + endpoint + "?source_id=source-1"
    assert project_url(" http://flowpan:8080/ ") == "http://flowpan:8080"
    assert project_url(base + "/") == base
    assert project_url(legacy) == base
    assert notify_url(project_url(legacy)) == base + endpoint
    assert '"model": "notify_url"' not in text
    assert text.count('"model": "flowpan_url"') == 1
    assert "flowpan_url=self._flowpan_url" in text


def test_v3_storage_management_contract():
    # Execute the shipped methods without starting MoviePilot or contacting 115.
    source = ast.parse((PLUGIN / "__init__.py").read_text(encoding="utf-8-sig"))
    plugin = next(node for node in source.body if isinstance(node, ast.ClassDef))
    methods = [node for node in plugin.body if isinstance(node, ast.FunctionDef)
               and node.name in {"get_module", "storage_manage"}]

    class StorageUsage(BaseModel):
        total: float = 0
        available: float = 0

    scope = {"StorageUsage": StorageUsage, "logger": Mock()}
    module = ast.Module(body=methods, type_ignores=[])
    exec(compile("from __future__ import annotations\n" + ast.unparse(module),
                 str(PLUGIN / "__init__.py"), "exec"), scope)
    bridge = Mock()
    bridge.support_transtype.return_value = {"copy": "Copy", "move": "Move"}
    bridge.probe_connection.return_value = {"total": "1000", "available": "400", "backend": "cookie"}
    instance = Mock(_storage_name="Flowpan-115", _storage_api=bridge)
    instance.storage_manage = scope["storage_manage"].__get__(instance)
    handler = scope["get_module"](instance)["storage_manage"]

    assert handler("local", "usage") is None
    bridge.probe_connection.assert_not_called()
    assert handler("Flowpan-115", "support_transtype") == {
        "success": True, "data": {"transtype": {"copy": "Copy", "move": "Move"}}}
    assert handler("Flowpan-115", "usage") == {
        "success": True, "data": {"total": 1000.0, "available": 400.0}}
    bridge.probe_connection.side_effect = RuntimeError("connection failed")
    assert handler("Flowpan-115", "usage")["success"] is False
    for action in ("save_config", "reset_config", "generate_qrcode", "unknown"):
        assert handler("Flowpan-115", action)["success"] is False
    instance._storage_api = None
    assert handler("Flowpan-115", "usage")["success"] is False
    assert scope["get_module"](instance) == {}
