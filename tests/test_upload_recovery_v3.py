import hashlib
import json
import re
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from requests.exceptions import Timeout

from test_upload_progress import mock_gateway, storage


pytestmark = pytest.mark.parametrize("storage", ["v3"], indirect=True)

FIRST_PART = {"part_number": 1, "etag": "existing", "size": 3}
SESSION = {"session_id": "session", "upload_id": "upload", "part_size": 3}
FILE_INFO = {"file_id": "456", "target_cid": 123}


def checkpoint(adapter, tmp_path):
    source = tmp_path / "upload.mkv"
    content = b"example"
    source.write_bytes(content)
    target = SimpleNamespace(path="/media/", fileid="123")
    sha1 = hashlib.sha1(content).hexdigest().upper()
    key = adapter._state_key(source, "/media/upload.mkv", len(content), sha1)
    adapter._part_size = 3
    adapter._save_state(key, {**SESSION, "parts": [FIRST_PART], "uploaded": 3})
    return source, target, adapter._state_file(key)


def response(result, *, status=200, code=200, message=""):
    return Mock(status_code=status, text="", json=Mock(return_value={
        "code": code, "msg": message, "data": result,
    }))


@pytest.mark.parametrize(
    ("failure", "calls"),
    [
        (Timeout("connection timed out"), 3),
        (response({"error_code": "upstream_unavailable", "retryable": True}, code=400), 3),
        (response({"error_code": "unauthorized", "retryable": False}, status=401, code=401), 1),
        (response({}, code=400, message="context could not be validated"), 1),
        (response({}), 1),
        (response({"error_code": "upstream_unavailable", "retryable": False}, code=400,
                  message="restart_required: upstream rejected"), 1),
    ],
)
def test_resume_failure_preserves_checkpoint(storage, tmp_path, monkeypatch, failure, calls):
    adapter, helper, _ = storage
    source, target, state_file = checkpoint(adapter, tmp_path)
    saved_state = state_file.read_bytes()
    scope = adapter._api.__globals__
    monkeypatch.setitem(scope, "FLOWPAN_API_RETRY_DELAYS", (0.0, 0.0, 0.0))
    send = Mock(side_effect=[failure] * calls)
    mock_gateway(monkeypatch, send)

    assert adapter.upload(target, source) is None
    assert state_file.read_bytes() == saved_state
    assert [call.args[0].rsplit("/", 1)[-1] for call in send.call_args_list] == ["resume"] * calls
    assert adapter._last_upload_error["stage"] == "upload/resume"
    helper.return_value.end.assert_called_once_with(value=None)


@pytest.mark.parametrize(
    ("failure_data", "message"),
    [
        ({"error_code": "restart_required", "retryable": False}, "Restart upload"),
        ({}, "upload bridge session expired or unknown; restart upload init"),
    ],
)
def test_expired_resume_restarts_with_same_task_id(storage, tmp_path, monkeypatch, failure_data, message):
    adapter, helper, _ = storage
    source, target, state_file = checkpoint(adapter, tmp_path)
    replies = [response(failure_data, code=400, message=message), response({**FILE_INFO, "reused": True})]
    send = Mock(side_effect=replies)
    mock_gateway(monkeypatch, send)

    assert adapter.upload(target, source).fileid == "456"
    assert not state_file.exists()
    assert [call.args[0].rsplit("/", 1)[-1] for call in send.call_args_list] == ["resume", "init"]
    # The external API does not use the old task header. MP still correlates local logs.
    logger = adapter.upload.__globals__["logger"]
    task_ids = {
        match.group(1) for call in logger.method_calls
        if (match := re.search(r"task=([a-f0-9]{32})", str(call)))
    }
    assert len(task_ids) == 1 and re.fullmatch(r"[a-f0-9]{32}", task_ids.pop())
    helper.return_value.end.assert_called_once_with(value=100)


@pytest.mark.parametrize(("parts", "fallback"), [([FIRST_PART], False), ([], False), (None, True)])
def test_resume_uses_authoritative_parts(storage, tmp_path, monkeypatch, parts, fallback):
    adapter, _, _ = storage
    source, target, state_file = checkpoint(adapter, tmp_path)
    adapter._part_size = 4
    resume = SESSION.copy()
    if not fallback:
        resume.update(parts=parts, uploaded=sum(part["size"] for part in parts))
    replies = {
        "resume": response(resume),
        "list-parts": response({
            "session_id": SESSION["session_id"],
            "upload_id": SESSION["upload_id"],
            "parts": [FIRST_PART],
            "uploaded": 3,
        }),
        "part-url": response({"url": "https://oss.example.test/part"}),
        "complete": response(FILE_INFO),
    }
    send = Mock(side_effect=lambda url, **kwargs: replies[url.rsplit("/", 1)[-1]])
    put = Mock(return_value=Mock(status_code=200, headers={"ETag": "etag"}))
    requests = adapter._api.__globals__["requests"]
    mock_gateway(monkeypatch, send)
    monkeypatch.setattr(requests, "put", put)

    assert adapter.upload(target, source).fileid == "456"
    assert not state_file.exists()
    expected = ["resume", "list-parts"] if fallback else ["resume"]
    expected_parts = [2, 3] if parts or fallback else [1, 2, 3]
    expected += ["part-url"] * len(expected_parts) + ["complete"]
    assert [call.args[0].rsplit("/", 1)[-1] for call in send.call_args_list] == expected
    assert [call.kwargs["json"]["part_number"] for call in send.call_args_list
            if call.args[0].endswith("/part-url")] == expected_parts
    expected_chunks = [b"mpl", b"e"] if parts or fallback else [b"exa", b"mpl", b"e"]
    assert [call.kwargs["data"] for call in put.call_args_list] == expected_chunks
    assert all("X-Flowpan-Upload-ID" not in call.kwargs["headers"] for call in put.call_args_list)


def test_lost_complete_reply_reconciles_from_resume_receipt(storage, tmp_path, monkeypatch):
    adapter, helper, _ = storage
    source, target, state_file = checkpoint(adapter, tmp_path)
    existing_parts = [FIRST_PART, {"part_number": 2, "etag": "part2", "size": 3},
                      {"part_number": 3, "etag": "part3", "size": 1}]
    replies = [
        response({**SESSION, "parts": existing_parts, "uploaded": 7}),
        Timeout("reply lost after commit"),
        response({**FILE_INFO, "completed": True}),
    ]
    send = Mock(side_effect=replies)
    put = Mock()
    requests = adapter._api.__globals__["requests"]
    mock_gateway(monkeypatch, send)
    monkeypatch.setattr(requests, "put", put)

    assert adapter.upload(target, source) is None
    assert json.loads(state_file.read_bytes())["parts"] == existing_parts
    assert adapter._last_upload_error["stage"] == "upload/complete"
    assert adapter.upload(target, source).fileid == "456"
    assert not state_file.exists()
    assert [call.args[0].rsplit("/", 1)[-1] for call in send.call_args_list] == ["resume", "complete", "resume"]
    put.assert_not_called()
    assert [call.kwargs["value"] for call in helper.return_value.end.call_args_list] == [None, 100]
