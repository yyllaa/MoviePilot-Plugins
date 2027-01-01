"""Flowpan selection and task receipts for the MoviePilot Agent."""

import re
from concurrent.futures import Future
from threading import Lock
from time import monotonic

from app.sdk.logging import logger

from .flowpan115 import Flowpan115Client


PROVIDERS = {"re0": "RE0", "resource-dian-openapi": "癫影"}
SEARCH_TIMEOUT = 15
CACHE_SECONDS = 45
SELECTION_PATTERN = re.compile(r"[A-Z2-7]{26}")
DISPLAY_FIELDS = (
    "provider", "provider_name", "media_type", "tmdb_id", "media_title", "year",
    "title", "size", "pan_type", "resolution", "quality", "codec", "episodes", "episode_summary",
)
OUTCOMES = {
    "running": "pending", "completed": "succeeded", "unknown": "unknown",
    "failed": "failed", "partial": "failed", "not_submitted": "failed",
}
PRIVATE_TEXT = re.compile(r"://|magnet:\?|(?:token|password|cookie|authorization|提取码)\s*[:=：]|bearer\s", re.I)


def _public_text(value) -> bool:
    return isinstance(value, str) and bool(value) and not PRIVATE_TEXT.search(value)


def _display_item(item: dict, query: dict) -> dict:
    # Expose only the short-lived Flowpan selection ID and display metadata.
    row = {key: item[key] for key in DISPLAY_FIELDS if _public_text(item.get(key))}
    row.setdefault("provider_name", PROVIDERS[item["provider"]])
    row["selection_id"] = item["selection_id"]
    for key in ("points", "list_points"):
        if type(item.get(key)) is int and item[key] >= 0:
            row[key] = item[key]
    if isinstance(item.get("is_unlocked"), bool):
        row["is_unlocked"] = item["is_unlocked"]
    if isinstance(item.get("effects"), list):
        row["effects"] = [value for value in item["effects"] if _public_text(value)]
    if query.get("season"):
        row["season"] = query["season"]
        requested = query.get("episodes")
        episodes = item.get("matched_episodes") or []
        matches = sorted({n for n in episodes if type(n) is int and n > 0 and (not requested or n in requested)})
        matched = item.get("episode_match") == "matched" and (not requested or bool(matches))
        row["episode_match"] = "matched" if matched else "unknown"
        row["matched_episodes"] = matches if matched else []
    return row


def _failure(code: str, message: str) -> dict:
    return {"success": False, "code": code, "message": message}


def _error_code(error: Exception):
    return getattr(error, "code", None) or getattr(error, "status_code", None)


def _receipt(data: dict, selection_id: str) -> dict:
    status = data.get("status")
    if status not in OUTCOMES or data.get("selection_id", selection_id) != selection_id:
        raise ValueError("Unexpected resource receipt")
    result = {"status": status, "selection_id": selection_id, "execution_outcome": OUTCOMES[status]}
    for key in ("submitted", "done", "organize_requested"):
        if isinstance(data.get(key), bool):
            result[key] = data[key]
    for key in ("code", "message", "transfer_status", "organize_status", "episode_match", "episode_summary"):
        if _public_text(data.get(key)):
            result[key] = data[key]
    if isinstance(data.get("task_ids"), list):
        result["task_ids"] = [n for n in data["task_ids"] if re.fullmatch(r"[1-9][0-9]*", str(n))]
    if re.fullmatch(r"[1-9][0-9]*", str(data.get("organize_task_id"))):
        result["organize_task_id"] = data["organize_task_id"]
    if isinstance(data.get("matched_episodes"), list):
        result["matched_episodes"] = [n for n in data["matched_episodes"] if type(n) is int and n > 0]
    for key in ("points", "success", "failed", "skipped", "submitted_count", "total", "completed"):
        if type(data.get(key)) is int:
            result["success_count" if key == "success" else key] = data[key]
    return result


class ResourceClient:
    def __init__(self, client, provider: str):
        # Isolate 115 upload heartbeat state and avoid resuming the uploader's batch watchers.
        if isinstance(client, Flowpan115Client):
            client = Flowpan115Client(client.base_url, client.token, default_driver=client.default_driver,
                                      retry_policy=client.retry_policy)
        self._client = client
        self._providers = list(PROVIDERS) if provider == "all" else [provider]
        self._lock = Lock()
        self._cache = {}

    def search(self, keyword="", media_type="", tmdb_id=None, year=None, provider="all",
               season=None, episodes=None, page=1, page_size=10) -> dict:
        if provider != "all" and provider not in self._providers:
            return {**_failure("provider_disabled", "所选来源未在资源工具中启用"), "providers": self._providers}
        if episodes and not season:
            return _failure("season_required", "补集需提供季号和该季的缺集编号")
        if season and media_type == "movie":
            return _failure("invalid_media_type", "电影查询无法指定季集")
        if season:
            media_type = "tv"
        keyword = keyword.strip()
        if not keyword and not tmdb_id:
            return _failure("missing_title", "请提供片名或 TMDB 编号")
        if tmdb_id and not media_type:
            return _failure("missing_media_type", "按 TMDB 编号查询时请指定 movie 或 tv")
        if "://" in keyword or "\n" in keyword or "\r" in keyword:
            return _failure("invalid_keyword", "请使用单行片名查询")
        payload = {"keyword": keyword, "media_type": media_type,
                   "providers": self._providers if provider == "all" else [provider]}
        if episodes and not isinstance(self._client, Flowpan115Client):
            return _failure("unsupported_storage", "精确补集需要 115 分享，请选用 115 存储")
        if tmdb_id:
            payload["tmdb_id"] = str(tmdb_id)
        if year:
            payload["year"] = str(year)
        if season:
            payload["season"] = season
        if episodes:
            payload["episodes"] = sorted(set(episodes))

        key = (keyword.casefold(), media_type, tmdb_id, year, tuple(payload["providers"]),
               season, tuple(payload.get("episodes", ())))
        result = self._fetch(key, payload)
        if not result["success"]:
            return result
        # Keep long episode lists within MP's 64 KiB Agent tool result budget.
        if episodes:
            page_size = min(page_size, 55000 // (1500 + len(payload["episodes"]) * 6))
        start = (page - 1) * page_size
        items = result["items"][start:start + page_size]
        total = len(result["items"])
        return {**result, "page": page, "page_size": page_size, "total": total, "items": items,
                "has_more": start + len(items) < total, "requested_episodes": payload.get("episodes", [])}

    def _fetch(self, key, payload) -> dict:
        # Page changes and concurrent Agent calls reuse the same bounded response.
        with self._lock:
            now = monotonic()
            expires, pending = self._cache.get(key, (0, None))
            owner = pending is None or now >= expires
            if owner:
                pending = Future()
                if key not in self._cache and len(self._cache) >= 32:
                    self._cache.pop(next(iter(self._cache)))
                self._cache[key] = (now + CACHE_SECONDS, pending)
        if not owner:
            return pending.result(timeout=SEARCH_TIMEOUT)

        try:
            data = self._client.call("resources/search", payload, timeout=SEARCH_TIMEOUT).result
            result = self._search_result(data, payload)
        except Exception as error:
            if _error_code(error) == 403:
                result = _failure("permission_denied", "请给所选账号的外部 API 开启资源搜索（resources）权限")
            elif _error_code(error) == 400:
                result = _failure("invalid_query", "请检查片名、TMDB 编号及季集范围")
            elif _error_code(error) == 404:
                result = _failure("search_unavailable", "所选 Flowpan 服务未提供资源查询接口，请核对项目版本")
            else:
                logger.warning("【Flowpan存储】资源搜索请求失败 %s", type(error).__name__)
                result = _failure("search_failed", "Flowpan 查询失败，请检查服务连接和账号授权")
        if not result["success"]:
            with self._lock:
                if self._cache.get(key, (0, None))[1] is pending:
                    del self._cache[key]
        pending.set_result(result)
        return result

    def _search_result(self, data: dict, payload: dict) -> dict:
        requested = payload["providers"]
        failed = [p for p in requested if p in (data.get("unavailable_providers") or [])]
        rows = {}
        for item in data.get("items") or []:
            if not isinstance(item, dict) or item.get("provider") not in requested:
                continue
            selection_id = item.get("selection_id")
            if not isinstance(selection_id, str) or not SELECTION_PATTERN.fullmatch(selection_id):
                continue
            if selection_id in rows or not _public_text(item.get("title")):
                continue
            rows[selection_id] = _display_item(item, payload)
        items = list(rows.values())
        if payload.get("season"):
            items.sort(key=lambda row: row["episode_match"] != "matched")
        if not items and data.get("items"):
            return _failure("invalid_results", "资源查询缺少可用选片编号，请核对 Flowpan 服务版本和对应存储")
        if not items and len(failed) == len(requested):
            return {**_failure("providers_unavailable", "所选来源均不可用，请检查资源插件是否启用及授权"),
                    "partial": True, "unavailable_providers": failed, "items": [], "total": 0}
        target_provider = data.get("target_provider")
        if not isinstance(target_provider, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,96}", target_provider):
            target_provider = "115" if isinstance(self._client, Flowpan115Client) else self._client.default_driver
        return {"success": True, "providers": requested, "target_provider": target_provider, "items": items,
                "partial": bool(data.get("partial") or failed), "unavailable_providers": failed}

    def transfer(self, action: str, selection_id: str) -> dict:
        if action not in ("submit", "status") or not SELECTION_PATTERN.fullmatch(selection_id):
            return _failure("invalid_selection", "请使用本次 Flowpan 搜索返回的选片编号")
        try:
            data = self._client.call(f"resources/{action}", {"selection_id": selection_id}, timeout=SEARCH_TIMEOUT).result
            return _receipt(data, selection_id)
        except Exception as error:
            code = _error_code(error)
            if code == 403:
                return _failure("permission_denied", "请检查所选账号的外部 API 资源转存（resource_transfer）权限")
            if code == 404:
                return _failure("selection_expired", "选片编号已失效或存储不符，请核对原存储及已有任务")
            if code == 410:
                return {"status": "unknown", "code": "receipt_expired", "execution_outcome": "unknown",
                        "message": "回执已过期，请核对 Flowpan 任务中心，避免重复转存"}
            logger.warning("【Flowpan存储】资源任务回执获取失败 %s", type(error).__name__)
            return {"status": "unknown", "selection_id": selection_id, "done": False,
                    "execution_outcome": "unknown", "message": "请用原存储和选片编号查询状态，避免重复提交"}
