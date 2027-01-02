"""Flowpan selection and task receipts for the MoviePilot Agent."""

import re
from concurrent.futures import Future
from threading import Lock
from time import monotonic

from app.sdk.logging import logger

from .flowpan115 import Flowpan115Client


PROVIDER_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,95}")
LEGACY_PROVIDERS = {"re0": "RE0", "resource-dian-openapi": "癫影"}
SEARCH_TIMEOUT = 15
EPISODE_TIMEOUT = 45
CACHE_SECONDS = 45
SELECTION_SECONDS = 600
SELECTION_PATTERN = re.compile(r"[A-Z2-7]{26}")
OFFLINE_PROTOCOLS = {"bt", "ed2k", "thunder", "url", "offline", "magnet", "离线"}
DISPLAY_FIELDS = (
    "provider", "provider_name", "media_type", "tmdb_id", "media_title", "year",
    "title", "size", "pan_type", "resolution", "quality", "codec", "episodes", "episode_summary",
)
OUTCOMES = {
    "running": "pending", "completed": "succeeded", "unknown": "unknown",
    "failed": "failed", "partial": "failed", "not_submitted": "failed",
}
PRIVATE_TEXT = re.compile(r"://|magnet:\?|(?:token|password|cookie|authorization|提取码)\s*[:=：]|bearer\s", re.I)
TRANSFER_PERMISSION = "请为所选账号的外部 API 开启资源转存（resource_transfer）权限后重新搜索"
BLOCK_MESSAGES = {
    "resource_transfer_required": TRANSFER_PERMISSION,
    "points_required": "该存储的 Flowpan 外部 API 未授权积分解锁（resource_points），未向来源请求解锁或查询余额。旧版 Flowpan 需先升级",
    "points_limit_required": "需用户明确授权该选片的单次积分上限，max_points 须覆盖本次报价",
    "unlock_unverified": "请先在资源来源核对解锁和积分记录，避免重复扣费",
    "price_unknown": "无法核实所需积分，请先在资源来源确认后重新搜索",
    "target_unsupported": "该存储无法接收此资源，请在兼容的存储下重新搜索",
    "target_invalid": "请核对 Flowpan 授权账号和转存目录后重新搜索",
    "transfer_directory_missing": "请在 Flowpan 为授权账号配置转存目录后重新搜索",
    "episode_selection_unsupported": "精确补集仅支持 115 分享，请保留季集范围并选择 115 分享",
    "episode_preview_required": "该选片已进入选集流程。请仅提交预览返回的可用编号，勿改交整包",
    "episode_selection_required": "请使用选集预览返回的编号，原整包已锁定",
    "episode_unmatched": "该资源未匹配所需季集，请保留季集范围并选择其他资源",
    "provider_unavailable": "请检查资源来源是否已启用并授权，再重新搜索",
    "share_expired": "分享已失效，请选择其他资源",
}


def _public_text(value) -> bool:
    return isinstance(value, str) and bool(value) and not PRIVATE_TEXT.search(value)


def _blocked_reason(item: dict, row: dict, query: dict, target: str, data: dict) -> str:
    if data.get("transfer_authorized") is False:
        return "resource_transfer_required"
    reason = item.get("blocked_reason")
    if isinstance(reason, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", reason):
        return reason
    # Older Flowpan versions return only the effective quote and protocol.
    if not row.get("is_unlocked") and "points" not in row:
        return "price_unknown"
    if row["requires_points"] and (data.get("points_authorized") is not True or item.get("can_submit") is not True):
        return "points_required"
    pan = row.get("pan_type", "")
    if query.get("episodes") and (target != "115" or pan != "115"):
        return "episode_selection_unsupported"
    if query.get("season") and item.get("episode_match") == "mismatch":
        return "episode_unmatched"
    if item.get("target_match") is False:
        return "target_unsupported"
    if item.get("target_match") is not True and pan and pan != target and pan not in OFFLINE_PROTOCOLS:
        return "target_unsupported"
    if item.get("can_submit") is False:
        return "not_submittable"
    return ""


def _blocked_receipt(row: dict, code: str) -> dict:
    result = {"status": "not_submitted", "selection_id": row["selection_id"], "submitted": False,
              "done": True, "execution_outcome": "failed", "code": code,
              "message": BLOCK_MESSAGES.get(code, "该选片无法提交，请核对原因后重新搜索")}
    if code in ("points_required", "points_limit_required"):
        result["points"] = row.get("points", row.get("list_points"))
    return result


def _display_item(item: dict, query: dict, sources: dict) -> dict:
    # Expose only the short-lived Flowpan selection ID and display metadata.
    row = {key: item[key] for key in DISPLAY_FIELDS if _public_text(item.get(key))}
    provider = item["provider"]
    row.setdefault("provider_name", sources.get(provider, {}).get("name") or LEGACY_PROVIDERS.get(provider, provider))
    row["selection_id"] = item["selection_id"]
    for key in ("points", "list_points"):
        if type(item.get(key)) is int and item[key] >= 0:
            row[key] = item[key]
    if isinstance(item.get("is_unlocked"), bool):
        row["is_unlocked"] = item["is_unlocked"]
    if isinstance(item.get("target_match"), bool):
        row["target_match"] = item["target_match"]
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


def _episode_view(data: dict, payload: dict, original: dict) -> dict:
    """Only a scoped selection can be handed back to the transfer tool."""
    status = data.get("status")
    if status not in ("ready", "not_submitted", "failed") or data.get("submitted") or data.get("unlock_requested"):
        raise ValueError("Unexpected episode preview")
    result = {"status": status, "success": status == "ready", "can_submit": False,
              "submitted": False, "unlock_requested": False,
              "season": payload["season"], "verified": data.get("verified") is True}
    if data.get("episode_match") in ("matched", "unknown"):
        result["episode_match"] = data["episode_match"]
    for key in ("code", "message", "episode_summary"):
        if _public_text(data.get(key)):
            result[key] = data[key]
    for key in ("episodes", "owned_episodes", "unmatched_episodes"):
        values = data.get(key, [])
        if not isinstance(values, list) or len(values) > 1000 or any(type(n) is not int or not 1 <= n <= 9999 for n in values):
            raise ValueError("Invalid preview episodes")
        result[key] = sorted(set(values))
    if status != "ready":
        return result
    selected = set(result["episodes"])
    selection = data.get("selection_id")
    if (not isinstance(selection, str) or not SELECTION_PATTERN.fullmatch(selection)
            or data.get("can_submit") is not True or data.get("season") != payload["season"]
            or data.get("episode_match") == "mismatch"
            or not selected or not selected.issubset(payload.get("episodes", selected))
            or selected.intersection(result["owned_episodes"]) or selected.intersection(result["unmatched_episodes"])
            or data.get("pan_type") != "115" or data.get("provider") != original["provider"]
            or (original.get("tmdb_id") and str(data.get("tmdb_id")) != original["tmdb_id"])):
        raise ValueError("Preview does not match the selection")
    points = data.get("points")
    if type(points) is not int or points < 0:
        raise ValueError("Missing preview price")
    if points and data.get("points_authorized") is not True:
        return _failure("points_required", BLOCK_MESSAGES["points_required"])
    result.update(selection_id=selection, provider=original["provider"], pan_type="115",
                  points=points, requires_points=points > 0, points_authorized=data.get("points_authorized") is True,
                  can_submit=True)
    for key in ("tmdb_id", "title"):
        if _public_text(data.get(key)):
            result[key] = data[key]
    if isinstance(data.get("is_unlocked"), bool):
        result["is_unlocked"] = data["is_unlocked"]
    return result


def _error_code(error: Exception):
    http_status = getattr(error, "status_code", None)
    if http_status and http_status >= 400:
        return http_status
    return getattr(error, "code", None) or http_status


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
    code = result.get("code")
    if code in BLOCK_MESSAGES and ("message" not in result or code == "points_required"):
        result["message"] = BLOCK_MESSAGES[code]
    return result


def agent_client(client):
    # Isolate 115 upload heartbeat state and avoid resuming the uploader's batch watchers.
    if isinstance(client, Flowpan115Client):
        return Flowpan115Client(client.base_url, client.token, default_driver=client.default_driver,
                                retry_policy=client.retry_policy)
    return client


class ResourceClient:
    def __init__(self, client, provider: str):
        self._client = agent_client(client)
        self.target_provider = "115" if isinstance(client, Flowpan115Client) else client.default_driver
        self._provider = provider
        self._lock = Lock()
        self._cache = {}
        self._selections = {}
        self._receipts = {}
        self._submitting = set()

    def search(self, keyword="", media_type="", tmdb_id=None, year=None, provider="all",
               season=None, episodes=None, page=1, page_size=10, refresh=False, list_providers=False) -> dict:
        if provider == "all":
            provider = self._provider
        elif self._provider != "all" and provider != self._provider:
            return {**_failure("provider_disabled", "所选来源未在资源工具中启用"), "providers": [self._provider]}
        if not PROVIDER_ID.fullmatch(provider):
            return _failure("invalid_provider", "请用 list_providers=true 查询可用来源 ID")
        payload = {} if provider == "all" else {"providers": [provider]}
        keyword = keyword.strip()
        if list_providers:
            if keyword or media_type or tmdb_id or year or season or episodes:
                return _failure("invalid_query", "列出来源时请省略片名、类型、编号、年份和季集条件")
            payload["list_providers"] = True
            return self._fetch(("list_providers", provider), payload, refresh)
        if episodes and not season:
            return _failure("season_required", "补集需提供季号和该季的缺集编号")
        if season and media_type == "movie":
            return _failure("invalid_media_type", "电影查询无法指定季集")
        if season:
            media_type = "tv"
        if not keyword and not tmdb_id:
            return _failure("missing_title", "请提供片名或 TMDB 编号")
        if tmdb_id and not media_type:
            return _failure("missing_media_type", "按 TMDB 编号查询时请指定 movie 或 tv")
        if "://" in keyword or "\n" in keyword or "\r" in keyword:
            return _failure("invalid_keyword", "请使用单行片名查询")
        if provider == "all":
            payload["all_providers"] = True
        payload.update(keyword=keyword, media_type=media_type)
        if episodes and self.target_provider != "115":
            return _failure("unsupported_storage", "精确补集需要 115 分享，请选用 115 存储")
        if tmdb_id:
            payload["tmdb_id"] = str(tmdb_id)
        if year:
            payload["year"] = str(year)
        if season:
            payload["season"] = season
        if episodes:
            payload["episodes"] = sorted(set(episodes))

        key = (keyword.casefold(), media_type, tmdb_id, year, provider,
               season, tuple(payload.get("episodes", ())))
        result = self._fetch(key, payload, refresh)
        if not result["success"]:
            return result
        # Keep long episode lists within MP's 64 KiB Agent tool result budget.
        if episodes:
            page_size = min(page_size, 55000 // (1500 + len(payload["episodes"]) * 6))
        start = (page - 1) * page_size
        rows = result["items"]
        # Keep page boundaries stable as selections are submitted or rejected.
        with self._lock:
            self._expire_selections()
            available = sum(row["can_submit"] and row["selection_id"] not in self._receipts
                            and row["selection_id"] not in self._submitting for row in rows)
            items = []
            for row in rows[start:start + page_size]:
                key = row["selection_id"]
                if key in self._receipts:
                    _, receipt = self._receipts[key]
                    row = dict(row, can_submit=False, blocked_reason=receipt.get("code") or receipt["status"])
                elif key in self._submitting:
                    row = dict(row, can_submit=False, blocked_reason="running")
                items.append(row)
        return {**result, "page": page, "page_size": page_size, "total": len(rows), "items": items,
                "submittable_total": available, "has_more": start + len(items) < len(rows),
                "requested_episodes": payload.get("episodes", [])}

    def _fetch(self, key, payload, refresh: bool) -> dict:
        # Page changes and concurrent Agent calls reuse the same bounded response.
        with self._lock:
            now = monotonic()
            expires, pending = self._cache.get(key, (0, None))
            owner = pending is None or now >= expires or (refresh and pending.done())
            if owner:
                pending = Future()
                if key not in self._cache and len(self._cache) >= 32:
                    self._cache.pop(next(iter(self._cache)))
                self._cache[key] = (now + CACHE_SECONDS, pending)
        if not owner:
            return pending.result(timeout=SEARCH_TIMEOUT)

        try:
            try:
                data = self._client.call("resources/search", payload, timeout=SEARCH_TIMEOUT).result
            except Exception as error:
                # Only the all-sources query can fall back to the old explicit pair.
                if not payload.get("all_providers") or _error_code(error) != 400:
                    raise
                payload = dict(payload, providers=list(LEGACY_PROVIDERS))
                del payload["all_providers"]
                data = self._client.call("resources/search", payload, timeout=SEARCH_TIMEOUT).result
            result = self._search_result(data, payload)
        except Exception as error:
            if _error_code(error) == 401:
                result = _failure("unauthorized", "请核对所选存储的外部 API 地址和 Token")
            elif _error_code(error) == 403:
                result = _failure("permission_denied", "请给所选账号的外部 API 开启资源搜索（resources）权限")
            elif _error_code(error) == 400 and payload.get("list_providers"):
                result = _failure("discovery_unavailable", "请更新 Flowpan 以查询来源列表，或直接指定已知的来源 ID 搜索")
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
        requested = payload.get("providers", [])
        sources = {}
        for source in data.get("sources") or []:
            provider = source.get("id") if isinstance(source, dict) else None
            if not isinstance(provider, str) or not PROVIDER_ID.fullmatch(provider):
                continue
            if requested and provider not in requested:
                continue
            name = source.get("name")
            kinds = source.get("kinds")
            sources[provider] = {"id": provider, "name": name if _public_text(name) else provider,
                                 "kinds": [k for k in kinds if _public_text(k)] if isinstance(kinds, list) else []}
        failed = [p for p in data.get("unavailable_providers") or []
                  if isinstance(p, str) and PROVIDER_ID.fullmatch(p) and (not requested or p in requested)]
        target = data.get("target_provider")
        if not isinstance(target, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,96}", target):
            target = self.target_provider
        authorized = data.get("transfer_authorized")
        rows = {}
        listing = payload.get("list_providers")
        candidates = [] if listing else data.get("items") or []
        for item in candidates:
            provider = item.get("provider") if isinstance(item, dict) else None
            if not isinstance(provider, str) or not PROVIDER_ID.fullmatch(provider):
                continue
            if requested and provider not in requested:
                continue
            if "sources" in data and provider not in sources:
                continue
            selection_id = item.get("selection_id")
            if not isinstance(selection_id, str) or not SELECTION_PATTERN.fullmatch(selection_id):
                continue
            if selection_id in rows or not _public_text(item.get("title")):
                continue
            row = _display_item(item, payload, sources)
            row["requires_points"] = row.get("points", 0) > 0 and not row.get("is_unlocked", False)
            reason = _blocked_reason(item, row, payload, target, data)
            row["can_submit"] = not reason
            if reason:
                row["blocked_reason"] = reason
            rows[selection_id] = row
        items = list(rows.values())
        items.sort(key=lambda row: (not row["can_submit"], row["requires_points"], row.get("episode_match") != "matched"))
        if not items and candidates:
            return _failure("invalid_results", "资源查询缺少可用选片编号，请核对 Flowpan 服务版本和对应存储")
        if listing and "sources" not in data:
            return _failure("discovery_unavailable", "请更新 Flowpan 以查询来源列表")
        providers = requested or list(sources)
        if not items and (failed or "sources" in data) and not set(providers).difference(failed):
            return {**_failure("providers_unavailable", "所选来源均不可用，请检查资源插件是否启用及授权"),
                    "partial": True, "sources": list(sources.values()), "unavailable_providers": failed, "items": [], "total": 0}
        result = {"success": True, "providers": providers, "sources": list(sources.values()),
                  "target_provider": target, "items": items,
                  "points_authorized": data.get("points_authorized") is True,
                  "partial": bool(data.get("partial") or failed), "unavailable_providers": failed}
        if isinstance(authorized, bool):
            result["transfer_authorized"] = authorized
        if authorized is False:
            result["message"] = TRANSFER_PERMISSION
        elif "points_authorized" not in data and any(row["requires_points"] for row in items):
            result["message"] = "当前 Flowpan 未返回积分授权，仅提交免费或已解锁项。付费请先更新主程序"
        elif any(row.get("blocked_reason") == "points_required" for row in items):
            result["message"] = BLOCK_MESSAGES["points_required"]
        if payload.get("season") and not payload.get("episodes"):
            result["episode_notice"] = "仅按季搜索，直接提交会转存整包。精确补集请先用 flowpan_resource_episodes 预览"
        # A fresh search can reflect newly granted permissions or a fixed target.
        # Only actual submission receipts survive that change for the same ID.
        with self._lock:
            self._expire_selections()
            for row in items:
                key = row["selection_id"]
                self._remember(self._selections, key, row)
                previous = self._receipts.get(key)
                if previous and previous[1].get("code") in ("points_required", "points_limit_required"):
                    del self._receipts[key]
        return result

    def _expire_selections(self):
        now = monotonic()
        for cache in (self._selections, self._receipts):
            while cache:
                oldest = next(iter(cache))
                if cache[oldest][0] > now:
                    break
                del cache[oldest]

    @staticmethod
    def _remember(cache, key, result):
        cache.pop(key, None)
        if len(cache) >= 2048:
            del cache[next(iter(cache))]
        cache[key] = (monotonic() + SELECTION_SECONDS, result)

    def episodes(self, selection_id: str, season: int, episodes=None) -> dict:
        if self.target_provider != "115":
            return _failure("episode_selection_unsupported", BLOCK_MESSAGES["episode_selection_unsupported"])
        payload = {"selection_id": selection_id, "season": season}
        if episodes is not None:
            payload["episodes"] = sorted(set(episodes))
        with self._lock:
            self._expire_selections()
            _, original = self._selections.get(selection_id, (0, None))
            if not original:
                return _failure("selection_expired", "请在原存储重新搜索，再按原季集范围筛选")
            if selection_id in self._receipts or selection_id in self._submitting:
                return _failure("selection_in_use", "该选片已有提交记录，请用原编号查询进度")
            if original.get("pan_type") != "115":
                return _failure("episode_selection_unsupported", BLOCK_MESSAGES["episode_selection_unsupported"])
            # Never fall back to the original pack if the preview is unavailable.
            original.update(can_submit=False, blocked_reason="episode_preview_required")
        try:
            data = self._client.call("resources/episodes", payload, timeout=EPISODE_TIMEOUT).result
            preview = _episode_view(data, payload, original)
        except Exception as error:
            code = _error_code(error)
            if code == 401:
                return _failure("unauthorized", "请核对所选存储的外部 API 地址和 Token")
            if code == 403:
                return _failure("permission_denied", TRANSFER_PERMISSION)
            if code in (400, 404, 410):
                return _failure("preview_unavailable", "请检查 Flowpan 版本、选片有效期和季集范围，勿改交整包")
            logger.warning("【Flowpan存储】选集预览失败 %s", type(error).__name__)
            return _failure("preview_failed", "未取得有效选集范围，勿改交整包")
        if preview.get("can_submit"):
            with self._lock:
                key = preview["selection_id"]
                if key == selection_id:
                    original.pop("blocked_reason", None)
                    original["can_submit"] = True
                self._remember(self._selections, key, dict(preview))
        return preview

    def transfer(self, action: str, selection_id: str, max_points: int = 0) -> dict:
        if action not in ("submit", "status") or not SELECTION_PATTERN.fullmatch(selection_id):
            return _failure("invalid_selection", "请使用本次 Flowpan 搜索返回的选片编号")
        payload = {"selection_id": selection_id}
        with self._lock:
            self._expire_selections()
            if selection_id in self._submitting:
                return {"status": "running", "selection_id": selection_id, "done": False,
                        "execution_outcome": "pending", "message": "该选片正在提交，请稍后用原编号查询进度"}
            previous = self._receipts.get(selection_id)
            if previous and (action == "submit" or previous[1].get("done")):
                return previous[1]
            if action == "submit":
                _, row = self._selections.get(selection_id, (0, None))
                if row and not row["can_submit"]:
                    return _blocked_receipt(row, row["blocked_reason"])
                if max_points and not row:
                    return _failure("selection_expired", "请在原存储重新搜索，核对该选片的积分报价和权限")
                if row and row["requires_points"]:
                    if type(max_points) is not int or max_points < row["points"]:
                        return _blocked_receipt(row, "points_limit_required")
                    payload["max_points"] = max_points
                self._submitting.add(selection_id)
        result = self._transfer_request(action, payload)
        with self._lock:
            if action == "submit":
                self._submitting.discard(selection_id)
            elif previous is not self._receipts.get(selection_id):
                # A later submit or poll may finish before this status read.
                current = self._receipts.get(selection_id)
                if current and (current[1].get("done") or not result.get("done") or result.get("code") == "not_submitted"):
                    return current[1]
            status = result.get("status")
            if status == "not_submitted" and result.get("code") in (None, "not_submitted"):
                if previous and previous[1].get("status") == "unknown":
                    self._receipts.pop(selection_id, None)
            elif status and (action == "submit" or status != "unknown" or not previous):
                self._remember(self._receipts, selection_id, result)
        return result

    def _transfer_request(self, action: str, payload: dict) -> dict:
        selection_id = payload["selection_id"]
        try:
            data = self._client.call(f"resources/{action}", payload, timeout=SEARCH_TIMEOUT).result
            return _receipt(data, selection_id)
        except Exception as error:
            code = _error_code(error)
            if code == 401:
                return _failure("unauthorized", "请核对原存储的外部 API 地址和 Token")
            if code == 403:
                return _failure("permission_denied", "请为原存储账号的外部 API 开启资源转存（resource_transfer）权限")
            if code == 400 and "max_points" in payload:
                return _failure("invalid_points_request", "请核对积分上限和 Flowpan 服务版本，勿自动重试")
            if code == 404:
                return {**_failure("selection_expired", "选片编号已失效或存储不符，请核对原存储及已有任务"),
                        "status": "unknown", "selection_id": selection_id, "execution_outcome": "unknown"}
            if code == 410:
                return {"status": "unknown", "code": "receipt_expired", "selection_id": selection_id, "execution_outcome": "unknown",
                        "message": "回执已过期，请核对 Flowpan 任务中心，避免重复转存"}
            logger.warning("【Flowpan存储】资源任务回执获取失败 %s", type(error).__name__)
            return {"status": "unknown", "selection_id": selection_id, "done": False,
                    "execution_outcome": "unknown", "message": "请用原存储和选片编号查询状态，避免重复提交"}
