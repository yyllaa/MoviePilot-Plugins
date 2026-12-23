"""Contract checks for the SDK-backed V3 Flowpan storage plugin."""

import ast
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins.v3" / "flowpaneventnotify"


def test_v3_package_uses_external_api_token_and_no_notification_entrypoints():
    package = json.loads((ROOT / "package.v3.json").read_text(encoding="utf-8"))["FlowpanEventNotify"]
    source = (PLUGIN / "__init__.py").read_text(encoding="utf-8-sig")

    assert package["version"] == "3.1.0"
    assert package["name"] == "Flowpan 115 存储"
    assert "external_api_token" in source
    assert "Flowpan115Client" in (PLUGIN / "flowpan115.py").read_text(encoding="utf-8")
    assert "retry_notification" not in source
    assert "flowpan_sync" not in source
    assert "_notify_flowpan" not in source
    assert "FlowpanStorageRecycleTool" not in source
    assert "FlowpanStorageVideoHistoryTool" not in source


def test_v3_agent_tools_are_the_sdk_supported_set():
    source = ast.parse((PLUGIN / "agent_tools.py").read_text(encoding="utf-8"))
    exported = next(node for node in source.body if isinstance(node, ast.Assign)
                    and any(isinstance(target, ast.Name) and target.id == "__all__"
                            for target in node.targets))
    names = {elt.value for elt in exported.value.elts if isinstance(elt, ast.Constant)}
    assert names == {
        "FlowpanStorageUsageTool", "FlowpanStorageListTool", "FlowpanStorageItemTool",
        "FlowpanStorageCheckTool", "FlowpanStorageSearchTool", "FlowpanStorageFolderTool",
        "FlowpanStorageManageTool",
    }


def test_v3_form_requests_external_token_and_auto_driver():
    source = (PLUGIN / "__init__.py").read_text(encoding="utf-8-sig")
    assert 'field("external_api_token"' in source
    assert 'DEFAULT_STORAGE_BACKEND = "auto"' in source
    assert '"external_api_token": ""' in source
