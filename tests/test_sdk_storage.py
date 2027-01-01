"""Exercise the V3 adapter through the bundled SDK down to its HTTP boundary."""

import json
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, call
from urllib.parse import quote

import pytest

from test_upload_progress import mock_gateway, old_host_response, storage
from test_upload_recovery_v3 import checkpoint, response


pytestmark = pytest.mark.parametrize("storage", ["v3"], indirect=True)


def test_continuous_uploads_share_one_batch_and_keep_the_receipt(storage, monkeypatch, tmp_path):
    adapter, _, _ = storage
    calls = []

    def gateway(request, timeout):
        driver, action = request.full_url.split("/115/")[1].split("/", 1)
        body = json.loads(request.data)
        calls.append(action)
        if action == "capabilities":
            result = {"actions": ["upload/init"], "batch": True, "driver": "cookie"}
        elif action == "batch/start":
            result = {"batch_id": body["batch_id"], "status": "active"}
        elif action == "upload/init":
            assert driver == "cookie"
            assert request.get_header("X-flowpan-batch-id") == adapter.last_batch_id
            result = {"file_id": len(calls), "reused": True}
        else:
            assert action in ("batch/finish", "batch/status")
            assert body["batch_id"] == adapter.last_batch_id
            if action == "batch/finish":
                assert body["total"] == 2 and body["failed"] == 0
            result = {"batch_id": body["batch_id"], "status": "waiting"}
        raw = BytesIO(json.dumps({"code": 200, "data": {"driver": "cookie", "result": result}}).encode())
        raw.status, raw.headers = 200, {"X-Flowpan-Upload-Heartbeat": "1"}
        return raw

    monkeypatch.setattr(urllib.request, "urlopen", gateway)
    for name in ("a.mp4", "b.mp4"):
        source = tmp_path / name
        source.write_bytes(b"media")
        assert adapter.upload(SimpleNamespace(fileid="13", path="/test/"), source), (
            calls, adapter.upload.__globals__["logger"].error.call_args)
    assert adapter._upload_timer is None
    adapter._client.finish_batch()
    assert adapter.batch_status()["status"] == "waiting"
    adapter.close()
    reopened = type(adapter)("http://flowpan", "token")
    assert reopened.last_batch_id == adapter.last_batch_id
    reopened.close()
    assert calls == ["capabilities", "batch/start", "upload/init", "upload/init", "batch/finish", "batch/status"]


def test_auto_probe_exposes_the_selected_driver(storage, monkeypatch):
    adapter, _, _ = storage
    usage = {"total": 100, "available": 60, "user_name": "测试"}
    send = Mock(return_value=response(usage))
    mock_gateway(monkeypatch, send, driver="open")
    assert adapter.probe_connection() == {**usage, "backend": "auto", "driver": "open"}
    assert send.call_args.args == ("http://flowpan/api/v1/storage/115/auto/usage",)
    assert send.call_args.kwargs["json"] == {}
    assert adapter.storage_usage().available == 60


def test_directory_array_item_page_and_cache(storage, monkeypatch):
    adapter, _, _ = storage
    root = {"file_id": 0, "type": "dir", "path": "/"}
    folder = {"file_id": 4, "name": "媒体", "type": "dir", "path": "/媒体"}
    file = {"file_id": 9007199254740993, "name": "剧.mkv", "type": "file",
            "parent_id": 4, "size": 7, "path": "/媒体/剧.mkv", "pickcode": "pick"}
    page = {"offset": 1, "limit": 10, "total": 22, "items": [file]}
    send = Mock(side_effect=[
        response(root), response([folder]), response(page), response(file),
        response({"cid": 5, "path": "/新建"}), response({}),
    ])
    mock_gateway(monkeypatch, send)
    root_item = adapter.get_item(Path("/"))
    assert root_item.fileid == "0" and root_item.name == "/"
    assert adapter.list(root_item)[0].path == "/媒体/"
    assert adapter.list(root_item)[0].fileid == "4"
    assert send.call_count == 2
    result = adapter.search("剧", cid=4, offset=1, limit=10)
    assert result["total"] == 22
    assert result["items"][0].fileid == str(file["file_id"])
    assert result["items"][0].parent_fileid == "4"
    assert adapter.detail(result["items"][0]).pickcode == "pick"
    assert adapter.create_folder(root_item, "新建").fileid == "5"
    assert adapter.get_folder(Path("/新建")).fileid == "5"
    assert adapter.rename(result["items"][0], "新剧.mkv")
    assert send.call_args.kwargs["json"] == {"file_id": file["file_id"], "name": "新剧.mkv"}
    assert adapter.list_cache_stats()["entry_count"] == 0
    assert [call.args[0].split("/auto/")[1] for call in send.call_args_list] == [
        "item", "dir/list", "search", "item", "dir/ensure", "rename"
    ]


@pytest.mark.parametrize("backend", ["auto", "cookie", "open"])
def test_file_operations_only_check_conflicts_in_cookie_mode(storage, monkeypatch, backend):
    adapter = type(storage[0])("http://flowpan", "token", storage_backend=backend)
    items = [SimpleNamespace(fileid=str(n)) for n in (12, 14, 12)]
    send = Mock(return_value=response({"state": True}))
    mock_gateway(monkeypatch, send, driver="cookie" if backend == "cookie" else "open")
    assert adapter.move_many(items, Path("/"))
    assert adapter.copy_many(items, Path("/"))
    assert adapter.delete_many(items)
    actions = [call.args[0].split(f"/{backend}/")[1] for call in send.call_args_list]
    assert actions == (["move/check-conflict"] if backend == "cookie" else []) + ["move", "copy", "delete"]
    assert send.call_args_list[-2].kwargs["json"] == {"ids": [12, 14], "parent_id": 0}
    assert send.call_args.kwargs["json"] == {"ids": [12, 14]}


def test_ensure_directory_refreshes_parent_only_on_a_write(storage, monkeypatch):
    adapter, _, _ = storage
    root = SimpleNamespace(path="/", type="dir", fileid="0")
    new = {"file_id": 5, "path": "/new", "type": "dir"}
    send = Mock(side_effect=[response([]), response({"cid": 5}), response([new])])
    mock_gateway(monkeypatch, send)
    assert adapter.list(root) == []
    assert adapter.get_folder(Path("/new")).fileid == "5"
    assert adapter.list(root)[0].fileid == "5"
    assert adapter.create_folder(root, "new").fileid == "5"
    assert adapter.list(root)[0].fileid == "5"
    assert send.call_count == 3


def test_directory_reads_share_work_until_a_write(storage, monkeypatch):
    adapter, _, _ = storage
    folder = SimpleNamespace(fileid="4", path="/media/", type="dir")
    old = {"file_id": 7, "path": "/media/old.mp4"}
    new = {"file_id": 7, "path": "/media/new.mp4"}
    started, joined, release = Event(), Event(), Event()

    def gateway(url, **kwargs):
        if url.endswith("/rename"):
            return response({})
        if started.is_set():
            return response([new])
        started.set()
        assert release.wait(10)
        return response([old])

    send = Mock(side_effect=gateway)
    mock_gateway(monkeypatch, send)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(adapter.list, folder)
        try:
            assert started.wait(5)
            pending = adapter._list_pending[adapter._list_cache_key(folder)]
            wait = pending.result

            def join_read():
                joined.set()
                return wait(timeout=10)

            monkeypatch.setattr(pending, "result", join_read)
            second = pool.submit(adapter.list, folder)
            assert joined.wait(5)
            assert adapter.rename(SimpleNamespace(fileid="7"), "new.mp4")
            assert adapter.list(folder)[0].path == new["path"]
        finally:
            release.set()
        assert first.result()[0].path == second.result()[0].path == old["path"]
        assert first.result() is not second.result()
    assert adapter.list(folder)[0].path == new["path"]
    assert [call.args[0].split("/auto/")[1] for call in send.call_args_list] == [
        "dir/list", "rename", "dir/list",
    ]


def test_write_is_not_replayed_and_auth_error_flushes_cache(storage, monkeypatch):
    adapter, _, _ = storage
    item = SimpleNamespace(fileid="123", path="/media/")
    send = Mock(side_effect=[
        response([], code=200), response({}, code=503, status=503),
        response({}, code=403, status=403, message="权限不足"),
    ])
    mock_gateway(monkeypatch, send)
    adapter.list(item)
    assert adapter.list_cache_stats()["entry_count"] == 1
    assert not adapter.delete(item)
    assert send.call_count == 2
    with pytest.raises(RuntimeError, match="权限不足"):
        adapter.probe_connection()
    assert adapter.list_cache_stats()["entry_count"] == 0


def test_upload_checkpoint_is_bound_to_connection_and_backend(storage, tmp_path, monkeypatch):
    adapter, _, _ = storage
    source, target, state = checkpoint(adapter, tmp_path)
    saved = json.loads(state.read_bytes())
    saved.update(storage_backend="auto", resolved_driver="open", local_path=str(source))
    state.write_text(json.dumps(saved), encoding="utf-8")
    assert adapter.upload_state_stats()["entry_count"] == 1
    for base_url, token, backend in [
        ("http://elsewhere", "token", "auto"),
        ("http://flowpan", "other-token", "auto"),
        ("http://flowpan", "token", "cookie"),
    ]:
        other = type(adapter)(base_url, token, storage_backend=backend)
        assert other.upload_state_stats()["entry_count"] == 0
        assert other.clear_upload_states() == 0
    send = Mock(return_value=response({"completed": True, "file_id": 123}))
    mock_gateway(monkeypatch, send, driver="open")
    assert adapter.upload(target, source).fileid == "123"
    assert send.call_args.args[0].endswith("/open/upload/resume")
    assert send.call_args.kwargs["json"] == {
        "session": {"session_id": "session", "upload_id": "upload", "part_size": 3, "uploaded": 3}
    }
    assert not state.exists()


def test_sdk_rejects_invalid_action_before_network(storage, monkeypatch):
    send = Mock()
    mock_gateway(monkeypatch, send)
    with pytest.raises(ValueError):
        storage[0]._client.call("bad/../action")
    send.assert_not_called()


def test_upload_path_follows_cached_and_new_directories_only_on_gateway(storage, tmp_path, monkeypatch):
    adapter, _, _ = storage
    source = tmp_path / "source.mkv"
    source.write_bytes(b"data")
    first = "/电影/喜剧 A+100%"
    second = "/电影/下一部"
    adapter._set_folder_cache(first, SimpleNamespace(fileid="123"))
    requests = []

    def gateway(request, timeout):
        if request.full_url.endswith("/capabilities"):
            return old_host_response()
        action = request.full_url.split("/auto/")[1]
        payload = json.loads(request.data)
        requests.append((action, request.get_header("X-flowpan-upload-path"), payload.get("target_cid")))
        assert "X-flowpan-upload-path" not in request.headers  # No forwarding on redirects.
        result = {
            "dir/ensure": {"cid": 456, "path": second},
            "upload/init": {"session_id": "sid"} if payload.get("target_cid") == 123 else {"reused": True, "file_id": 12},
            "upload/start": {"session_id": "sid", "upload_id": "uid"},
            "upload/part-url": {
                "url": "https://oss.invalid",
                "headers": {"Signed": "only", "X-FLOWPAN-Upload-Path": quote(first, safe="/")},
            },
            "upload/complete": {"file_id": 11},
        }[action]
        raw = BytesIO(json.dumps({"code": 200, "data": {"driver": "auto", "result": result}}).encode())
        raw.status = 200
        raw.headers = {}
        return raw

    put = Mock(return_value=Mock(status_code=200, headers={"ETag": "etag"}))
    monkeypatch.setattr(urllib.request, "urlopen", gateway)
    monkeypatch.setattr("requests.put", put)
    assert adapter.upload(SimpleNamespace(path=first + "/./"), source, "renamed.mkv").fileid == "11"
    assert adapter.upload(SimpleNamespace(path=second), source).fileid == "12"
    hint = quote(first, safe="/")
    assert requests == [
        ("upload/init", hint, 123),
        ("upload/start", hint, None),
        ("upload/part-url", None, None),
        ("upload/complete", hint, None),
        ("dir/ensure", None, None),
        ("upload/init", quote(second, safe="/"), 456),
    ]
    put.assert_called_once_with("https://oss.invalid", data=b"data", headers={"Signed": "only"}, timeout=300)
    assert hint not in str(adapter.upload.__globals__["logger"].mock_calls)


def test_upload_path_is_optional_and_bounded_after_encoding(storage, monkeypatch):
    adapter, _, _ = storage
    hints = []

    def gateway(request, timeout):
        hints.append(request.get_header("X-flowpan-upload-path"))
        raw = BytesIO(b'{"code":200,"data":{"driver":"open","result":{}}}')
        raw.status = 200
        raw.headers = {}
        return raw

    monkeypatch.setattr(urllib.request, "urlopen", gateway)
    limit = "/" + "片" * 455
    for path in ("", "/", "/\ud800", limit, limit + "a"):
        adapter._client.upload_init({"target_cid": 123}, upload_path=path)
    adapter._client.call("usage", upload_path="/media")
    assert hints == [None, None, None, quote(limit, safe="/"), None, None]


def test_upload_heartbeat_uses_sdk_capability_and_covers_long_direct_upload(storage, tmp_path, monkeypatch):
    adapter, _, _ = storage
    source, target, _ = checkpoint(adapter, tmp_path)
    timer = Mock()
    scope = adapter.upload.__globals__
    monkeypatch.setitem(scope, "Timer", timer)
    now = 1000
    monkeypatch.setitem(scope, "time", SimpleNamespace(monotonic=lambda: now, time=scope["time"].time))
    calls = []
    heartbeats = []

    def gateway(request, timeout):
        action = request.full_url.split("/115/")[1]
        if action.endswith("/capabilities"):
            return old_host_response()
        calls.append(action)
        hint = None if action.endswith("/part-url") else "/media"
        assert request.get_header("X-flowpan-upload-path") == hint
        if action.endswith("/upload/heartbeat"):
            heartbeats.append((timeout, json.loads(request.data), request.get_header("Authorization")))
        data = {
            "auto/upload/resume": {"session_id": "session", "upload_id": "upload", "part_size": 3,
                                   "parts": [{"part_number": 1, "etag": "saved", "size": 3}], "uploaded": 3},
            "open/upload/part-url": {"url": "http://oss.invalid"},
            "open/upload/heartbeat": {},
            "open/upload/complete": {"file_id": 456},
        }
        raw = BytesIO(json.dumps({"code": 200, "data": {"driver": "open", "result": data[action]}}).encode())
        raw.status = 200
        raw.headers = {"X-Flowpan-Upload-Heartbeat": "1"}
        return raw

    def put(*args, **kwargs):
        nonlocal now
        now += 60
        timer.call_args.args[1]()
        if args[2] == 3:
            now += 90
            timer.call_args.args[1]()
        return "etag"

    monkeypatch.setattr(urllib.request, "urlopen", gateway)
    adapter._put_upload_part = put
    assert adapter.upload(target, source).fileid == "456"
    now += 180
    timer.call_args.args[1]()
    assert calls == ["auto/upload/resume", "open/upload/part-url", "open/upload/part-url",
                     "open/upload/heartbeat", "open/upload/complete"]
    assert heartbeats == [(5, {"target_cid": 123}, "Bearer token")]
    assert adapter._upload_timer is None


def test_upload_heartbeat_merges_parallel_hashes_and_stops_with_plugin(storage, monkeypatch):
    adapter, _, _ = storage
    timer = Mock()
    scope = adapter.upload.__globals__
    monkeypatch.setitem(scope, "Timer", timer)
    now = 1000
    monkeypatch.setitem(scope, "time", SimpleNamespace(monotonic=lambda: now))
    adapter._client.upload_heartbeat = send = Mock(side_effect=TimeoutError())
    adapter._track_upload("old-host", 123, "auto")
    adapter._client.supports_upload_heartbeat = True
    adapter._track_upload("root", 0, "auto")
    timer.assert_not_called()
    adapter._track_upload("one", 123, "auto", upload_path="/电影/甲")
    adapter._track_upload("two", 123, "auto")
    adapter._track_upload("three", 456, "open", upload_path="/电影/乙")
    now += 90
    timer.call_args.args[1]()
    assert send.call_args_list == [
        call(123, driver="auto", upload_path="/电影/甲"),
        call(456, driver="open", upload_path="/电影/乙"),
    ]
    adapter._finish_upload("one", 123)
    adapter._finish_upload("three", 456)
    now += 90
    timer.call_args.args[1]()
    assert send.call_count == 3
    send.assert_called_with(123, driver="auto", upload_path="/电影/甲")
    adapter.stop_upload_heartbeats()
    timer.return_value.cancel.assert_called_once()
    now += 90
    timer.call_args.args[1]()
    assert send.call_count == 3
