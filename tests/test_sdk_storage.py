"""Exercise the V3 adapter through the bundled SDK down to its HTTP boundary."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from test_upload_progress import mock_gateway, storage
from test_upload_recovery_v3 import checkpoint, response


pytestmark = pytest.mark.parametrize("storage", ["v3"], indirect=True)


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
