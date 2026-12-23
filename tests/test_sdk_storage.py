import importlib.util
import sys
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

SDK = Path(__file__).resolve().parents[1] / "plugins.v3" / "flowpaneventnotify" / "flowpan115.py"


def load_sdk():
    spec = importlib.util.spec_from_file_location("flowpan115_test", SDK)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class FakeHTTPResponse:
    status = 200
    headers = {"Retry-After": ""}

    def __init__(self, payload):
        self.payload = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, limit=-1):
        return self.payload


def test_sdk_uses_external_storage_route_and_actual_driver(monkeypatch):
    sdk = load_sdk()
    seen = {}

    def urlopen(request, timeout):
        seen["url"] = request.full_url
        seen["headers"] = dict(request.headers)
        seen["body"] = json.loads(request.data.decode("utf-8"))
        return FakeHTTPResponse({
            "code": 200,
            "data": {"driver": "open", "result": {"total": 100, "available": 60}},
        })

    monkeypatch.setattr(sdk.urllib.request, "urlopen", urlopen)
    client = sdk.Flowpan115Client("https://flowpan.example", "secret", default_driver="auto")
    response = client.usage()

    assert seen["url"] == "https://flowpan.example/api/v1/storage/115/auto/usage"
    assert seen["headers"]["Authorization"] == "Bearer secret"
    assert seen["body"] == {}
    assert response.driver == "open"
    assert response.result["available"] == 60


def test_sdk_upload_methods_keep_session_envelope(monkeypatch):
    sdk = load_sdk()
    calls = []

    def urlopen(request, timeout):
        calls.append((request.full_url, json.loads(request.data.decode("utf-8"))))
        return FakeHTTPResponse({"code": 200, "data": {"driver": "cookie", "result": {"upload_id": "u"}}})

    monkeypatch.setattr(sdk.urllib.request, "urlopen", urlopen)
    client = sdk.Flowpan115Client("http://flowpan", "token", default_driver="cookie")
    response = client.upload_resume({"upload_id": "u", "parts": [{"part_number": 1}]})

    assert calls[0][0].endswith("/cookie/upload/resume")
    assert calls[0][1] == {"session": {"upload_id": "u", "parts": [{"part_number": 1}]}}
    assert response.result["upload_id"] == "u"


def test_sdk_rejects_unsupported_action_before_network(monkeypatch):
    sdk = load_sdk()
    monkeypatch.setattr(sdk.urllib.request, "urlopen", lambda *args, **kwargs: pytest.fail("network call"))
    client = sdk.Flowpan115Client("http://flowpan", "token")
    with pytest.raises(ValueError):
        client.call("bad/../action")
