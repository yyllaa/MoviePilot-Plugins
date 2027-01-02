"""Exercise staged episode selection through the registered V3 tools and SDK."""

import json

from test_sdk_plugin_v3 import _invoke, _resource, _resource_tool, _sdk_reply, moviepilot


def _ready(**changes):
    preview = dict(
        status="ready", selection_id="B" * 26, can_submit=True, verified=False, season=1,
        submitted=False, unlock_requested=False, episode_match="matched",
        episodes=[3, 5], owned_episodes=[1], unmatched_episodes=[7], points=0, points_authorized=False,
        provider="re0", pan_type="115", title="示例 第一季", tmdb_id="42", share_url="https://private.invalid",
    )
    return _sdk_reply(**{**preview, **changes})


def test_scoped_preview_submit_and_status(moviepilot):
    host = moviepilot
    host.plugin.init_plugin(host.config)
    search, preview, submit, status = (_resource_tool(host, name) for name in ("search", "episodes", "submit", "status"))
    assert preview.require_admin and "admin" in preview.tags and "write" not in preview.tags
    host.send.side_effect = [
        _sdk_reply(items=[_resource()]), _ready(),
        _sdk_reply(status="running", done=False), _sdk_reply(status="completed", done=True, matched_episodes=[3, 5]),
    ]
    item = _invoke(search, keyword="示例")["items"][0]
    original = {"storage": "媒体", "selection_id": item["selection_id"]}
    result = _invoke(preview, **original, season=1, episodes=[7, 5, 1, 3, 5])
    assert result["can_submit"] and result["status"] == "ready" and not result["verified"]
    assert not result["submitted"] and not result["unlock_requested"] and result["episode_match"] == "matched"
    assert result["episodes"] == [3, 5] and result["owned_episodes"] == [1] and result["unmatched_episodes"] == [7]
    assert "private" not in str(result)
    request = host.send.call_args.args[0]
    assert request.full_url.endswith("/115/auto/resources/episodes")
    assert json.loads(request.data) == {"selection_id": original["selection_id"], "season": 1, "episodes": [1, 3, 5, 7]}
    assert _invoke(submit, **original)["code"] == "episode_preview_required"
    assert _invoke(search, keyword="示例")["submittable_total"] == 0
    assert host.send.call_count == 2
    child = {"storage": "媒体", "selection_id": result["selection_id"]}
    assert _invoke(submit, **child)["status"] == "running"
    assert json.loads(host.send.call_args.args[0].data) == {"selection_id": "B" * 26}
    assert _invoke(status, **child)["matched_episodes"] == [3, 5]


def test_automatic_missing_preview_preserves_points_and_scope(moviepilot):
    host = moviepilot
    host.plugin.init_plugin(host.config)
    search, preview, submit = (_resource_tool(host, name) for name in ("search", "episodes", "submit"))
    paid = dict(_resource(), points=2, is_unlocked=False, can_submit=True)
    host.send.side_effect = [
        _sdk_reply(items=[paid], points_authorized=True),
        _ready(selection_id=paid["selection_id"], points=2, points_authorized=True, episode_match="unknown",
               owned_episodes=[], unmatched_episodes=[]),
        _sdk_reply(status="running", done=False),
    ]
    _invoke(search, keyword="示例", season=1, episodes=[3, 5])
    original = {"storage": "媒体", "selection_id": paid["selection_id"]}
    result = _invoke(preview, **original, season=1)
    assert not result["verified"] and result["requires_points"] and result["points"] == 2
    assert result["episode_match"] == "unknown" and not result["owned_episodes"]
    assert json.loads(host.send.call_args.args[0].data) == {"selection_id": original["selection_id"], "season": 1}
    assert _invoke(submit, **original)["code"] == "points_limit_required"
    assert host.send.call_count == 2
    assert _invoke(submit, **original, max_points=2)["status"] == "running"
    assert json.loads(host.send.call_args.args[0].data)["max_points"] == 2


def test_no_whole_pack_fallback_on_empty_or_invalid_preview(moviepilot):
    host = moviepilot
    host.plugin.init_plugin(dict(host.config, storage_1_name="移动", storage_1_token="fixture-other-key",
                                 storage_1_url="/api/v1/storage/139/mobile/"))
    search, preview, submit = (_resource_tool(host, name) for name in ("search", "episodes", "submit"))
    original = {"storage": "媒体", "selection_id": "A" * 26}
    for episodes in (None, [], [True], [0], [3.5], [10000]):
        assert _invoke(preview, **original, season=1, episodes=episodes)["code"] == "invalid_input"
    assert _invoke(preview, **original, season=0)["code"] == "invalid_input"
    assert _invoke(preview, **original, season=1)["code"] == "selection_expired"
    assert _invoke(preview, storage="移动", selection_id=original["selection_id"], season=1)["code"] == "episode_selection_unsupported"
    host.send.assert_not_called()
    host.send.side_effect = [
        _sdk_reply(items=[_resource()]), _ready(episodes=[3, 9]), TimeoutError("private"),
        _sdk_reply(status="not_submitted", code="already_owned", message="已入库", owned_episodes=[3]),
    ]
    _invoke(search, storage="媒体", keyword="示例")
    for expected in ("preview_failed", "preview_failed", "already_owned"):
        result = _invoke(preview, **original, season=1, episodes=[3])
        assert not result["success"] and result["code"] == expected and "selection_id" not in result
        assert _invoke(submit, **original)["code"] == "episode_preview_required"
    assert host.send.call_count == 4
    assert "private" not in str(host.logger.method_calls)
