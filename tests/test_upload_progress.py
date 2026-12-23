import ast
import hashlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import pytest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins.v3" / "flowpaneventnotify" / "flowpan_storage.py"


class TransferStopState:
    def __init__(self):
        self.paths = set()

    def stop_transfer(self, path):
        self.paths.add(Path(path).as_posix())

    def consume_transfer_stop(self, path):
        path = Path(path).as_posix()
        if path in self.paths:
            self.paths.remove(path)
            return True
        return False


class FakeResponse:
    def __init__(self, result, driver="cookie"):
        self.result = result
        self.driver = driver
        self.data = {"driver": driver, "result": result}


class FakeClient:
    def __init__(self, *args, default_driver="auto", **kwargs):
        self.base_url = args[0] if args else "http://flowpan"
        self.token = args[1] if len(args) > 1 else "token"
        self.user_agent = "test-agent"
        self.default_driver = default_driver
        self.driver = "cookie" if default_driver == "auto" else default_driver
        self.responses = {}
        self.calls = []

    def _method(self, name, *args, **kwargs):
        self.calls.append((name, args, kwargs))
        value = self.responses.get(name, {})
        if isinstance(value, list):
            value = value.pop(0)
        if isinstance(value, BaseException):
            raise value
        return FakeResponse(dict(value) if isinstance(value, dict) else value, self.driver)

    def __getattr__(self, name):
        if name.startswith("upload_") or name in {
            "ensure_dir", "item", "list_dir", "search", "delete", "rename",
            "move", "copy", "move_check_conflict", "usage", "download_url",
        }:
            return lambda *args, **kwargs: self._method(name, *args, **kwargs)
        raise AttributeError(name)


@pytest.fixture
def storage(tmp_path):
    source = ast.parse(PLUGIN.read_text(encoding="utf-8"))
    source.body = [
        node for node in source.body
        if not (isinstance(node, ast.ImportFrom) and (node.level > 0 or (node.module or "").startswith("app.")))
    ]
    helper = Mock()
    stop_state = TransferStopState()
    scope = {
        "logger": Mock(),
        "ProgressHelper": helper,
        "FileItem": SimpleNamespace,
        "StorageUsage": SimpleNamespace,
        "runtime_stop_state": stop_state,
        "get_runtime_setting": lambda name: str(tmp_path),
        "Flowpan115Client": FakeClient,
        "Flowpan115Error": RuntimeError,
        "RetryPolicy": lambda **kwargs: kwargs,
        "StorageResponse": FakeResponse,
    }
    exec(compile(source, str(PLUGIN), "exec"), scope)
    adapter = scope["FlowpanStorageAPI"]("http://flowpan", "token", storage_backend="auto")
    adapter._state_dir = tmp_path / "upload-state"
    adapter._part_size = 3
    adapter._target_cid = Mock(return_value=123)
    return adapter, helper, stop_state


def configure_upload_client(adapter):
    adapter._client.responses.update({
        "upload_init": {"session_id": "session", "upload_id": "upload"},
        "upload_start": {"session_id": "session", "upload_id": "upload", "part_size": 3},
        "upload_list_parts": {"session_id": "session", "upload_id": "upload", "part_size": 3, "parts": []},
        "upload_part_url": {"url": "https://oss.example/part", "headers": {}},
        "upload_complete": {"file_id": 456, "target_cid": 123},
    })
    adapter._put_upload_part = Mock(side_effect=["etag-1", "etag-2", "etag-3"])


def test_upload_uses_sdk_and_releases_progress(storage, tmp_path):
    adapter, helper, _ = storage
    configure_upload_client(adapter)
    source = tmp_path / "upload.mkv"
    source.write_bytes(b"example")
    result = adapter.upload(SimpleNamespace(path="/media/", fileid="123"), source)
    assert result.fileid == "456"
    assert result.path == "/media/upload.mkv"
    helper.return_value.start.assert_called_once_with()
    helper.return_value.end.assert_called_once_with(value=100)
    assert [call[0] for call in adapter._client.calls] == [
        "upload_init", "upload_list_parts", "upload_part_url", "upload_part_url",
        "upload_part_url", "upload_complete",
    ]


def test_upload_checkpoint_is_bound_to_connection(storage, tmp_path):
    adapter, _, _ = storage
    source = tmp_path / "upload.mkv"
    source.write_bytes(b"example")
    key = adapter._state_key(source, "/media/upload.mkv", 7, hashlib.sha1(b"example").hexdigest())
    adapter._save_state(key, {"upload_id": "cookie-session", "storage_backend": "auto"})
    other = adapter.__class__("http://flowpan", "other-token", storage_backend="auto")
    other._state_dir = tmp_path / "other-state"
    assert other._load_state(key) is None


def test_cancel_ends_progress(storage, tmp_path):
    adapter, helper, stop_state = storage
    configure_upload_client(adapter)
    source = tmp_path / "upload.mkv"
    source.write_bytes(b"example")
    stop_state.stop_transfer(source)
    assert adapter.upload(SimpleNamespace(path="/media/", fileid="123"), source) is None
    helper.return_value.end.assert_called_once_with(value=None)
    assert adapter._last_upload_error["category"] == "上传取消"


def test_download_uses_signed_url_without_flowpan_token(storage, tmp_path, monkeypatch):
    adapter, _, _ = storage
    adapter._client.responses["download_url"] = {
        "url": "https://cdn.example/file?sig=opaque",
        "pickcode": "pick",
    }
    item = SimpleNamespace(
        path="/media/video.mkv", name="video.mkv", type="file", pickcode="pick", size=7,
    )

    class Stream:
        headers = {"Content-Length": "7"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def raise_for_status(self):
            return None

        def iter_content(self, chunk_size):
            return [b"exa", b"mple"]

    seen = {}

    def get(url, **kwargs):
        seen.update(kwargs)
        assert url.startswith("https://cdn.example/")
        return Stream()

    monkeypatch.setattr(adapter.upload.__globals__["requests"], "get", get)
    result = adapter.download(item, tmp_path)
    assert result.read_bytes() == b"example"
    assert "Authorization" not in seen["headers"]
    assert (tmp_path / "video.mkv").exists()
    assert adapter.download(item, tmp_path) is None
