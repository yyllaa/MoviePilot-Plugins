import hashlib
from types import SimpleNamespace
from unittest.mock import Mock

from test_upload_progress import configure_upload_client, storage


def test_resume_failure_preserves_checkpoint(storage, tmp_path):
    adapter, helper, _ = storage
    source = tmp_path / "upload.mkv"
    source.write_bytes(b"example")
    key = adapter._state_key(source, "/media/upload.mkv", 7, "A" * 40)
    adapter._save_state(key, {
        "upload_id": "upload", "session_id": "session", "part_size": 3,
        "storage_backend": "auto", "resolved_driver": "cookie",
        "parts": [{"part_number": 1, "etag": "existing", "size": 3}], "uploaded": 3,
    })
    state_file = adapter._state_file(key)
    before = state_file.read_bytes()
    adapter._client.responses["upload_resume"] = RuntimeError("temporary failure")
    assert adapter.upload(SimpleNamespace(path="/media/", fileid="123"), source) is None
    assert state_file.read_bytes() == before
    assert helper.return_value.end.call_args.kwargs["value"] is None


def test_resume_uses_saved_parts_without_reupload(storage, tmp_path):
    adapter, _, _ = storage
    source = tmp_path / "upload.mkv"
    source.write_bytes(b"example")
    key = adapter._state_key(source, "/media/upload.mkv", 7, hashlib.sha1(b"example").hexdigest().upper())
    adapter._save_state(key, {
        "upload_id": "upload", "session_id": "session", "part_size": 3,
        "storage_backend": "auto", "resolved_driver": "cookie",
        "parts": [{"part_number": 1, "etag": "existing", "size": 3}], "uploaded": 3,
    })
    adapter._client.responses.update({
        "upload_resume": {
            "upload_id": "upload", "session_id": "session", "part_size": 3,
            "parts": [{"part_number": 1, "etag": "existing", "size": 3}], "uploaded": 3,
        },
        "upload_part_url": {"url": "https://oss.example/part", "headers": {}},
        "upload_complete": {"file_id": 456, "target_cid": 123},
    })
    adapter._put_upload_part = Mock(side_effect=["etag-2", "etag-3"])
    result = adapter.upload(SimpleNamespace(path="/media/", fileid="123"), source)
    assert result.fileid == "456"
    assert adapter._put_upload_part.call_count == 2
    assert not adapter._state_file(key).exists()
