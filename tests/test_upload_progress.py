import ast
import errno
import hashlib
import json
import sys
import urllib.error
import urllib.request
from concurrent.futures import CancelledError
from io import BytesIO
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest
from requests.exceptions import Timeout


ROOT = Path(__file__).resolve().parents[1]


class TransferStopState:
    def __init__(self):
        self.paths = set()

    def stop_transfer(self, path):
        self.paths.add(Path(path).as_posix())

    def consume_transfer_stop(self, path):
        if path in self.paths:
            self.paths.remove(path)
            return True
        return False

    is_transfer_stopped = consume_transfer_stop


@pytest.fixture(params=["v2", "v3"])
def storage(request, tmp_path, monkeypatch):
    path = ROOT / f"plugins.{request.param}" / "flowpaneventnotify" / "flowpan_storage.py"
    source = ast.parse(path.read_text(encoding="utf-8"))
    source.body = [
        node for node in source.body
        if not (isinstance(node, ast.ImportFrom) and node.module.startswith("app."))
    ]
    progress_helper = Mock()
    stop_state = TransferStopState()
    scope = {
        "logger": Mock(),
        "ProgressHelper": progress_helper,
        "FileItem": SimpleNamespace,
        "StorageUsage": SimpleNamespace,
        "global_vars": stop_state,
        "runtime_stop_state": stop_state,
        "get_runtime_setting": lambda key: tmp_path,
    }
    if request.param == "v3":
        # Load the shipped SDK through the same relative import as MoviePilot.
        package = ModuleType("test_flowpan_plugin")
        package.__path__ = [str(path.parent)]
        monkeypatch.setitem(sys.modules, package.__name__, package)
        scope["__package__"] = package.__name__
        scope["__name__"] = f"{package.__name__}.flowpan_storage"
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    exec(compile(source, str(path), "exec"), scope)
    adapter = scope["FlowpanStorageAPI"]("http://flowpan", "token")
    return adapter, progress_helper, stop_state


def old_host_response():
    raw = BytesIO(b'{"code":404,"msg":"unknown action"}')
    raw.status, raw.headers = 404, {}
    return raw


def mock_gateway(monkeypatch, send, driver="cookie"):
    """Intercept the real SDK at urlopen, preserving the V2 test response fixtures."""
    def urlopen(request, timeout):
        assert request.get_method() == "POST"
        assert request.get_header("Authorization") == "Bearer token"
        assert request.full_url.startswith("http://flowpan/api/v1/storage/115/")
        if request.full_url.endswith("/capabilities"):
            return old_host_response()
        try:
            reply = send(
                request.full_url, json=json.loads(request.data), headers=dict(request.headers), timeout=timeout
            )
        except Timeout as exc:
            raise urllib.error.URLError(exc) from exc
        body = reply.json().copy()
        if body["code"] == 200:
            body["data"] = {"driver": driver, "result": body["data"]}
        raw = BytesIO(json.dumps(body).encode())
        if reply.status_code >= 400:
            reply.close()
            raise urllib.error.HTTPError(request.full_url, reply.status_code, "", {}, raw)
        raw.status = reply.status_code
        raw.headers = {}
        return raw

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)


@pytest.mark.parametrize(
    ("outcome", "percent"),
    [("invalid_directory", 8), ("missing_upload_id", 10), ("timeout", 10), ("would_block", 10),
     ("upload", 99), ("reuse", 9)],
)
def test_upload_releases_progress_on_every_exit(storage, tmp_path, outcome, percent):
    adapter, helper, _ = storage
    local_path = tmp_path / "上传测试.mkv"
    local_path.write_bytes(b"example")
    adapter._part_size = 3
    target_dir = SimpleNamespace(path="/media/", fileid="123")
    if outcome == "invalid_directory":
        adapter._target_cid = Mock(return_value=None)

    file_info = {"file_id": "456", "target_cid": 123}
    start = {"session_id": "session-id"}
    if outcome != "missing_upload_id":
        start["upload_id"] = "upload-id"
    responses = {
        "upload/init": {**start, **file_info, "reused": True} if outcome == "reuse"
        else {"session_id": "session-id"},
        "upload/start": start,
        "upload/part-url": {"url": "http://oss"},
        "upload/complete": file_info,
    }
    if hasattr(adapter, "_client"):
        adapter._client.capabilities = Mock(return_value={"batch": False, "actions": []})

        def sdk_call(action, payload, **kwargs):
            return SimpleNamespace(driver="cookie", result=responses[action].copy())

        send = adapter._client.call = Mock(side_effect=sdk_call)
    else:
        send = adapter._api = Mock(side_effect=lambda endpoint, *args, **kwargs: responses[endpoint.split("/115/")[-1]].copy())
    adapter._put_upload_part = Mock(return_value="etag")
    if outcome == "timeout":
        adapter._put_upload_part.side_effect = Timeout("fixture upload timed out")
    if outcome == "would_block":
        adapter._put_upload_part.side_effect = BlockingIOError(
            errno.EAGAIN, "write could not complete without blocking"
        )

    result = adapter.upload(target_dir, local_path)

    key = hashlib.md5(local_path.as_posix().encode("utf-8")).hexdigest()
    helper.assert_called_once_with(key)
    progress = helper.return_value
    progress.start.assert_called_once_with()
    assert progress.update.call_args.kwargs["value"] == percent
    success = outcome in {"upload", "reuse"}
    progress.end.assert_called_once_with(value=100 if success else None)
    if success:
        assert result.fileid == "456"
        assert result.path == "/media/上传测试.mkv"
    else:
        assert result is None
    if outcome == "would_block":
        message = adapter.upload.__globals__["logger"].error.call_args.args[0]
        assert "type=BlockingIOError errno=11" in message
        assert "source=" in message
    if outcome == "upload":
        signed_parts = [
            call.args[1] for call in send.call_args_list
            if call.args[0].endswith("upload/part-url")
        ]
        assert [payload["part_number"] for payload in signed_parts] == [1, 2, 3]
        assert all("parts" not in payload["session"] for payload in signed_parts)
        complete = send.call_args.args[1]
        assert "parts" not in complete["session"]
        assert [part["size"] for part in complete["parts"]] == [3, 3, 1]


@pytest.mark.parametrize(
    ("stop_at", "expected_endpoints", "saved_parts", "success"),
    [
        ("before_upload", [], None, False),
        ("hash", [], None, False),
        ("before_init", [], None, False),
        ("start", ["init", "start"], 0, False),
        ("part-url", ["init", "start", "part-url"], 0, False),
        ("first_put", ["init", "start", "part-url"], 1, False),
        ("last_put", ["init", "start", "part-url", "part-url", "part-url"], 3, False),
        ("complete", ["init", "start", "part-url", "part-url", "part-url", "complete"], None, True),
        ("reuse", ["init"], None, True),
        ("before_resume", [], 0, False),
        ("resume", ["resume"], 0, False),
        ("list-parts", ["resume", "list-parts"], 1, False),
    ],
)
def test_upload_stop_boundaries(
    storage, tmp_path, monkeypatch, stop_at, expected_endpoints, saved_parts, success
):
    adapter, helper, stop_state = storage
    local_path = tmp_path / "upload.mkv"
    local_path.write_bytes(b"example")
    adapter._part_size = 3
    target = SimpleNamespace(path="/media/", fileid="123")
    initial_session = {"session_id": "session-id", "upload_id": "upload-id", "part_size": 3}
    if stop_at in {"before_resume", "resume", "list-parts"}:
        sha1 = hashlib.sha1(b"example").hexdigest().upper()
        key = adapter._state_key(local_path, "/media/upload.mkv", 7, sha1)
        adapter._save_state(key, initial_session)

    def update_progress(*, value, text):
        if stop_at == "hash" and value == 1:
            stop_state.stop_transfer(local_path)
        if stop_at in {"before_init", "before_resume"} and value == 9:
            stop_state.stop_transfer(local_path)

    helper.return_value.update.side_effect = update_progress
    if stop_at == "before_upload":
        stop_state.stop_transfer(local_path)

    endpoints = []

    def post(url, **kwargs):
        endpoint = url.rsplit("/", 1)[-1]
        endpoints.append(endpoint)
        result = initial_session.copy()
        if endpoint == "init":
            result = {"session_id": "session-id"}
            if stop_at == "reuse":
                result.update(reused=True, file_id="456", target_cid=123)
        elif endpoint == "part-url":
            result = {"url": "http://oss"}
        elif endpoint == "list-parts":
            result["parts"] = [{"part_number": 1, "etag": "etag-1", "size": 3}]
        elif endpoint == "complete":
            result = {"file_id": "456", "target_cid": 123}
        if endpoint == stop_at or (endpoint == "init" and stop_at == "reuse"):
            stop_state.stop_transfer(local_path)
        return Mock(status_code=200, text="", json=Mock(return_value={"code": 200, "data": result}))

    uploaded_sizes = []

    def put(url, **kwargs):
        uploaded_sizes.append(len(kwargs["data"]))
        if (stop_at == "first_put" and len(uploaded_sizes) == 1) or (
            stop_at == "last_put" and len(uploaded_sizes) == 3
        ):
            stop_state.stop_transfer(local_path)
        return Mock(status_code=200, headers={"ETag": f"etag-{len(uploaded_sizes)}"})

    requests_module = adapter._api.__globals__["requests"]
    if hasattr(adapter, "_client"):
        mock_gateway(monkeypatch, post)
    else:
        monkeypatch.setattr(requests_module, "post", post)
    monkeypatch.setattr(requests_module, "put", put)

    result = adapter.upload(target, local_path)

    assert endpoints == expected_endpoints
    helper.return_value.end.assert_called_once_with(value=100 if success else None)
    states = list(adapter._state_dir.glob("*.json"))
    if saved_parts is None:
        assert states == []
    else:
        assert len(states) == 1
        state = json.loads(states[0].read_text(encoding="utf-8"))
        assert state["upload_id"] == "upload-id"
        assert len(state.get("parts", [])) == saved_parts
        if saved_parts:
            assert [part["etag"] for part in state["parts"]] == [
                f"etag-{number}" for number in range(1, saved_parts + 1)
            ]
    if success:
        assert result.fileid == "456"
        assert local_path.as_posix() not in stop_state.paths
    else:
        assert result is None
        assert adapter._last_upload_error["category"] == "上传取消"


@pytest.mark.parametrize("request_type", ["api", "part"])
@pytest.mark.parametrize("failure", ["timeout", "retry_status"])
def test_upload_stop_prevents_retry(storage, monkeypatch, request_type, failure):
    adapter, _, stop_state = storage
    local_path = Path("upload.mkv")
    scope = adapter._api.__globals__
    monkeypatch.setitem(scope, "FLOWPAN_API_RETRY_DELAYS", (0.0, 0.0))
    monkeypatch.setitem(scope, "FLOWPAN_PART_RETRY_DELAYS", (0.0, 0.0))

    def check_cancelled():
        if stop_state.consume_transfer_stop(local_path.as_posix()):
            raise CancelledError("cancelled")

    response = Mock(
        status_code=503, text="unavailable",
        json=Mock(return_value={"code": 503, "msg": "unavailable"}),
    )

    def request(*args, **kwargs):
        stop_state.stop_transfer(local_path)
        if failure == "timeout":
            raise Timeout("request timed out")
        return response

    method = "post" if request_type == "api" else "put"
    send = Mock(side_effect=request)
    if request_type == "api" and hasattr(adapter, "_client"):
        mock_gateway(monkeypatch, send)
    else:
        monkeypatch.setattr(scope["requests"], method, send)

    with pytest.raises(CancelledError):
        if request_type == "api":
            resume = adapter._client.upload_resume if hasattr(adapter, "_client") else "/upload/resume"
            adapter._api(resume, {}, retryable=True, cancel_check=check_cancelled)
        else:
            adapter._put_upload_part({"url": "http://oss"}, b"part", 1, cancel_check=check_cancelled)

    send.assert_called_once()
    if failure == "retry_status":
        response.close.assert_called_once_with()


def test_upload_part_retries_would_block_with_complete_bytes(storage, monkeypatch):
    adapter, _, _ = storage
    scope = adapter._put_upload_part.__globals__
    monkeypatch.setitem(scope, "FLOWPAN_PART_RETRY_DELAYS", (0.0, 0.0, 0.0))
    response = Mock(status_code=200, headers={"ETag": "etag"})
    send = Mock(side_effect=[
        BlockingIOError(errno.EAGAIN, "write could not complete without blocking"),
        OSError(errno.EWOULDBLOCK, "temporarily unavailable"),
        response,
    ])
    monkeypatch.setattr(scope["requests"], "put", send)
    chunk = b"complete part content"
    signed = {"url": "http://oss/part", "headers": {"Content-Length": str(len(chunk))}}

    assert adapter._put_upload_part(signed, chunk, 1) == "etag"

    assert send.call_count == 3
    assert all(call.args == (signed["url"],) for call in send.call_args_list)
    assert all(call.kwargs["data"] is chunk for call in send.call_args_list)
    assert all(call.kwargs["headers"] == signed["headers"] for call in send.call_args_list)
    response.close.assert_called_once_with()


@pytest.mark.parametrize("error_number", [errno.EAGAIN, errno.EACCES, errno.ENOSPC])
def test_upload_part_bounds_os_error_retries(storage, monkeypatch, error_number):
    adapter, _, _ = storage
    scope = adapter._put_upload_part.__globals__
    monkeypatch.setitem(scope, "FLOWPAN_PART_RETRY_DELAYS", (0.0, 0.0, 0.0))
    error = OSError(error_number, "fixture write error")
    send = Mock(side_effect=error)
    monkeypatch.setattr(scope["requests"], "put", send)

    with pytest.raises(OSError) as raised:
        adapter._put_upload_part({"url": "http://oss/part"}, b"part", 1)

    assert raised.value is error
    assert send.call_count == (3 if error_number == errno.EAGAIN else 1)


def test_upload_part_would_block_checks_stop_before_retry(storage, monkeypatch):
    adapter, _, _ = storage
    scope = adapter._put_upload_part.__globals__
    monkeypatch.setitem(scope, "FLOWPAN_PART_RETRY_DELAYS", (0.0, 0.0, 0.0))
    send = Mock(side_effect=BlockingIOError(errno.EAGAIN, "temporarily unavailable"))
    monkeypatch.setattr(scope["requests"], "put", send)
    check_cancelled = Mock(side_effect=[None, CancelledError("cancelled")])

    with pytest.raises(CancelledError):
        adapter._put_upload_part(
            {"url": "http://oss/part"}, b"part", 1, cancel_check=check_cancelled
        )

    send.assert_called_once()
    assert check_cancelled.call_count == 2


@pytest.mark.parametrize("storage", ["v3"], indirect=True)
def test_download_uses_signed_url_without_flowpan_token(storage, tmp_path, monkeypatch):
    adapter, _, _ = storage
    data = {
        "url": "https://cdn.example/file?sig=opaque",
        "pickcode": "pick",
    }
    reply = Mock(status_code=200, json=Mock(return_value={"code": 200, "data": data}))
    mock_gateway(monkeypatch, Mock(return_value=reply))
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
