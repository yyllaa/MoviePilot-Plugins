import json
import time
from threading import Lock, Thread, Timer
from pathlib import Path
from time import monotonic, sleep
from typing import Any, Dict, List, Optional, Set, Tuple, Type
from urllib.parse import urlsplit

from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger
from app.sdk.services import StorageHelper
from app.sdk.plugin import _PluginBase
from app.schemas import FileItem, StorageOperSelectionEventData, StorageUsage
from app.schemas.types import ChainEventType, EventType
from app.sdk.network import RequestUtils

from .agent_tools import (
    FlowpanStorageCheckTool,
    FlowpanStorageFolderTool,
    FlowpanStorageItemTool,
    FlowpanStorageListTool,
    FlowpanStorageManageTool,
    FlowpanStorageRecycleTool,
    FlowpanStorageSearchTool,
    FlowpanStorageUsageTool,
    FlowpanStorageVideoHistoryTool,
)
from .flowpan_storage import FlowpanStorageAPI


DEFAULT_TARGET_STORAGES = "u115,115网盘Plus"
DEFAULT_QUIET_SECONDS = 180
DEFAULT_MAX_WAIT_SECONDS = 1800
DEFAULT_STORAGE_NAME = "Flowpan-115"
DEFAULT_STORAGE_BACKEND = "cookie"
DEFAULT_STORAGE_CACHE_TTL_SECONDS = 300
DEFAULT_UPLOAD_STATE_TTL_SECONDS = 7 * 86400
NOTIFICATION_STATE_TTL_SECONDS = 30 * 86400
UPLOAD_NOTIFY_DEDUPE_SECONDS = 300
NOTIFICATION_MAX_PARENT_PATHS = 32
NOTIFICATION_MAX_BODY_BYTES = 8192


class FlowpanEventNotify(_PluginBase):
    """
    聚合 MoviePilot 的 115 转移完成事件并通知 Flowpan 执行事件增量同步。
    启用 Flowpan 原生存储桥后，上传成功时也会主动通知，避免秒传场景只依赖 MP 后续事件。
    """

    plugin_name = "Flowpan事件通知"
    plugin_desc = "聚合115转移完成事件并通知Flowpan刷新数据索引，支持Cookie/OpenAPI链路选择"
    plugin_icon = (
        "https://raw.githubusercontent.com/jxxghp/MoviePilot-Frontend/"
        "refs/heads/v2/src/assets/images/misc/u115.png"
    )
    plugin_version = "3.0.12"
    plugin_author = "yyllaa"
    author_url = "https://github.com/yyllaa"
    plugin_config_prefix = "flowpaneventnotify_"
    plugin_order = 99
    auth_level = 1

    def __init__(self) -> None:
        """
        初始化批量通知状态
        """
        super().__init__()
        self._enabled = False
        self._flowpan_url = ""
        self._token = ""
        self._quiet_seconds = DEFAULT_QUIET_SECONDS
        self._max_wait_seconds = DEFAULT_MAX_WAIT_SECONDS
        self._target_storages: Set[str] = set()
        self._storage_bridge_enabled = False
        self._storage_name = DEFAULT_STORAGE_NAME
        self._storage_backend = DEFAULT_STORAGE_BACKEND
        self._storage_part_size_mb = 10
        self._storage_cache_ttl_seconds = DEFAULT_STORAGE_CACHE_TTL_SECONDS
        self._upload_state_ttl_seconds = DEFAULT_UPLOAD_STATE_TTL_SECONDS
        self._storage_api: Optional[FlowpanStorageAPI] = None
        self._lock = Lock()
        self._timer: Optional[Timer] = None
        self._batch_started_at = 0.0
        self._event_count = 0
        self._event_parent_dirs: Optional[Tuple[str, ...]] = ()
        self._notification_inflight = False
        self._pending_notification_count = 0
        self._pending_notification_paths: Optional[Tuple[str, ...]] = ()
        self._notification_generation = 0
        self._upload_notify_cache: Dict[str, float] = {}
        self._last_connection_test: Optional[Dict[str, Any]] = None
        self._last_notification: Dict[str, Any] = {}

    def init_plugin(self, config: Optional[Dict[str, Any]] = None) -> None:
        """
        读取配置并重置批量通知计时器

        :param config (dict): 插件配置
        """
        self.stop_service()
        defaults = self.get_form()[1]
        merged = {**defaults, **(config or {})}
        quiet_seconds = self._bounded_int(
            merged.get("quiet_seconds"), DEFAULT_QUIET_SECONDS, 30, 3600
        )
        max_wait_seconds = self._bounded_int(
            merged.get("max_wait_seconds"), DEFAULT_MAX_WAIT_SECONDS, 60, 21600
        )
        if max_wait_seconds < quiet_seconds:
            max_wait_seconds = quiet_seconds
        target_storages = self._parse_target_storages(
            merged.get("target_storages", DEFAULT_TARGET_STORAGES)
        )
        storage_name = str(merged.get("storage_name") or DEFAULT_STORAGE_NAME).strip()
        storage_backend = self._normalize_storage_backend(
            merged.get("storage_backend", DEFAULT_STORAGE_BACKEND)
        )
        storage_part_size_mb = self._bounded_int(
            merged.get("storage_part_size_mb"), 10, 5, 128
        )
        storage_cache_ttl_seconds = self._bounded_int(
            merged.get("storage_cache_ttl_seconds"),
            DEFAULT_STORAGE_CACHE_TTL_SECONDS,
            0,
            86400,
        )
        upload_state_ttl_seconds = self._bounded_int(
            merged.get("upload_state_ttl_seconds"),
            DEFAULT_UPLOAD_STATE_TTL_SECONDS,
            0,
            30 * 86400,
        )
        self._enabled = bool(merged.get("enabled"))
        legacy_notify_url = str(merged.pop("notify_url", "") or "").strip()
        bridge_url = str(merged.get("flowpan_url") or "").strip()
        self._flowpan_url = self._project_url(bridge_url) or self._project_url(legacy_notify_url)
        self._token = str(merged.get("token") or "").strip()
        self._quiet_seconds = quiet_seconds
        self._max_wait_seconds = max_wait_seconds
        self._target_storages = target_storages
        self._storage_bridge_enabled = bool(merged.get("storage_bridge_enabled"))
        self._storage_name = storage_name or DEFAULT_STORAGE_NAME
        self._storage_backend = storage_backend
        self._storage_part_size_mb = storage_part_size_mb
        self._storage_cache_ttl_seconds = storage_cache_ttl_seconds
        self._upload_state_ttl_seconds = upload_state_ttl_seconds
        self._storage_api = None
        with self._lock:
            self._last_connection_test = None
            self._last_notification = self._load_notification_state()
        if self._storage_bridge_enabled and self._storage_name:
            target_storages.add(self._storage_name.casefold())
        elif self._storage_name:
            target_storages.discard(self._storage_name.casefold())
        if self._storage_bridge_enabled:
            try:
                storage_helper = StorageHelper()
                storages = storage_helper.get_storagies()
                storage_conf = self._mp_storage_conf()
                if any(item.type == self._storage_name for item in storages):
                    storage_helper.set_storage(self._storage_name, storage_conf)
                else:
                    storage_helper.add_storage(
                        storage=self._storage_name, name=self._storage_name, conf=storage_conf
                    )
                self._storage_api = FlowpanStorageAPI(
                    flowpan_url=self._flowpan_url,
                    token=self._token,
                    disk_name=self._storage_name,
                    storage_backend=self._storage_backend,
                    part_size_mb=self._storage_part_size_mb,
                    list_cache_ttl=self._storage_cache_ttl_seconds,
                    upload_state_ttl_seconds=self._upload_state_ttl_seconds,
                )
                removed_states = self._storage_api.cleanup_expired_upload_states()
                if removed_states:
                    logger.info("【Flowpan事件通知】自动清理过期上传断点 %d 条", removed_states)
                if not self._flowpan_url or not self._token:
                    logger.warning("【Flowpan事件通知】Flowpan 存储已注册；实际上传前请配置 Flowpan 地址和密钥")
            except Exception as error:
                logger.error(f"【Flowpan事件通知】注册 Flowpan 存储失败: {error}")
        normalized = {
            **merged,
            "flowpan_url": self._flowpan_url,
            "quiet_seconds": quiet_seconds,
            "max_wait_seconds": max_wait_seconds,
            "target_storages": ",".join(sorted(target_storages)),
            "storage_name": self._storage_name,
            "storage_backend": self._storage_backend,
            "storage_part_size_mb": storage_part_size_mb,
            "storage_cache_ttl_seconds": storage_cache_ttl_seconds,
            "upload_state_ttl_seconds": upload_state_ttl_seconds,
        }
        if config and normalized != config:
            self.update_config(normalized)
        if self._enabled and (not self._flowpan_url or not self._token):
            logger.warning("【Flowpan事件通知】请先配置 Flowpan 存储桥地址和事件通知密钥")

    def get_state(self) -> bool:
        """
        返回插件是否已启用

        :return bool: True 表示插件已启用
        """
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """
        返回手动触发 Flowpan 增量通知的命令。

        :return List: 插件命令列表
        """
        return [
            {
                "cmd": "/flowpan_sync",
                "event": EventType.PluginAction,
                "desc": "提交 Flowpan 增量通知（立即返回，实际同步由 Flowpan 执行）",
                "category": "Flowpan",
                "data": {"action": "flowpan_sync"},
            }
        ]

    def get_actions(self) -> List[Dict[str, Any]]:
        """注册可放入工作流的手动增量通知动作。"""
        return [
            {
                "id": "flowpan_sync",
                "name": "通知 Flowpan 增量同步",
                "func": self.action_flowpan_sync,
                "kwargs": {},
            }
        ]

    def get_api(self) -> List[Dict[str, Any]]:
        """
        返回插件 API 列表

        :return List: 插件 API 列表
        """
        return [
            {
                "path": "/test_connection",
                "endpoint": self.test_connection,
                "auth": "bear",
                "methods": ["POST"],
                "summary": "连接测试",
                "description": "测试 Flowpan 115 存储桥连通性、鉴权与目录缓存状态",
            },
            {
                "path": "/clear_upload_states",
                "endpoint": self.clear_upload_states,
                "auth": "bear",
                "methods": ["POST"],
                "summary": "清理上传断点",
                "description": "清理当前 Flowpan 链路的上传断点状态",
            },
            {
                "path": "/retry_notification",
                "endpoint": self.retry_notification,
                "auth": "bear",
                "methods": ["POST"],
                "summary": "重试增量通知",
                "description": "重试最近一次失败的 Flowpan 增量通知",
            },
            {
                "path": "/clear_cache",
                "endpoint": self.clear_cache,
                "auth": "bear",
                "methods": ["POST"],
                "summary": "清理目录缓存",
                "description": "清理当前 Cookie/OpenAPI 链路的目录缓存",
            },
        ]

    def get_service(self) -> List[Dict[str, Any]]:
        """
        返回插件服务列表，本插件无定时服务

        :return List: 空服务列表
        """
        return []

    def get_page(self) -> List[Dict[str, Any]]:
        """
        返回插件页面列表

        :return List: 插件页面列表
        """
        cache = self._build_cache_summary()
        config_state = self._build_config_summary()
        with self._lock:
            connection_test = dict(self._last_connection_test) if self._last_connection_test else None
        notification = self._build_notification_summary()
        upload_state = self._build_upload_state_summary()
        upload_entries = upload_state.get("entries") or []
        backend_text = "OpenAPI" if self._storage_backend == "open" else "Cookie"
        cache_color = "success" if cache.get("enabled_text") == "启用" else "warning"
        metric_chips = [
            ("mdi-source-branch", "链路", backend_text, "primary"),
            ("mdi-folder-clock-outline", "当前链路缓存", cache["enabled_text"], cache_color),
            ("mdi-timer-outline", "TTL", f"{cache['ttl_seconds']} 秒", "secondary"),
            ("mdi-format-list-numbered", "缓存条数", str(cache["entry_count"]), "secondary"),
            ("mdi-bell-outline", "通知", notification["status_text"], notification["tone"]),
        ]
        cache_time_items = [
            ("最近缓存", cache["latest_text"]),
            ("最早缓存", cache["oldest_text"]),
            ("缓存策略", cache["time_summary"]),
        ]
        return [
            {
                "component": "VCard",
                "props": {"variant": "outlined", "class": "mb-3"},
                "content": [
                    {
                        "component": "VCardText",
                        "props": {"class": "pa-4 pa-sm-5"},
                        "content": [
                            {
                                "component": "VRow",
                                "props": {"align": "center", "class": "mb-2"},
                                "content": [
                                    {
                                        "component": "VCol",
                                        "props": {"cols": 12, "sm": 7},
                                        "content": [
                                            {
                                                "component": "div",
                                                "props": {"class": "text-subtitle-1 font-weight-bold"},
                                                "text": "连接测试",
                                            },
                                            {
                                                "component": "div",
                                                "props": {"class": "text-body-2 text-medium-emphasis mt-1"},
                                                "text": "检查 115 存储桥和索引通知绑定。",
                                            },
                                        ],
                                    },
                                    {
                                        "component": "VCol",
                                        "props": {"cols": 12, "sm": 5},
                                        "content": [
                                            {
                                                "component": "VRow",
                                                "props": {"dense": True},
                                                "content": [
                                                    {
                                                        "component": "VCol",
                                                        "props": {"cols": 6},
                                                        "content": [
                                                            {
                                                                "component": "VBtn",
                                                                "props": {
                                                                    "color": "primary",
                                                                    "variant": "elevated",
                                                                    "prepend-icon": "mdi-lan-connect",
                                                                    "block": True,
                                                                    "size": "large",
                                                                },
                                                                "text": "连接测试",
                                                                "events": {
                                                                    "click": {
                                                                        "api": "plugin/FlowpanEventNotify/test_connection",
                                                                        "method": "post",
                                                                    }
                                                                },
                                                            }
                                                        ],
                                                    },
                                                    {
                                                        "component": "VCol",
                                                        "props": {"cols": 6},
                                                        "content": [
                                                            {
                                                                "component": "VBtn",
                                                                "props": {
                                                                    "color": "warning",
                                                                    "variant": "tonal",
                                                                    "prepend-icon": "mdi-broom",
                                                                    "block": True,
                                                                    "size": "large",
                                                                },
                                                                "text": "清理缓存",
                                                                "events": {
                                                                    "click": {
                                                                        "api": "plugin/FlowpanEventNotify/clear_cache",
                                                                        "method": "post",
                                                                    }
                                                                },
                                                            }
                                                        ],
                                                    },
                                                ],
                                            }
                                        ],
                                    },
                                ],
                            },
                            {
                                "component": "VRow",
                                "props": {"dense": True, "class": "mb-3"},
                                "content": [
                                    {
                                        "component": "VCol",
                                        "props": {"cols": 12},
                                        "content": [
                                            {
                                                "component": "VAlert",
                                                "props": {
                                                    "type": cache["tone"],
                                                    "variant": "tonal",
                                                    "density": "compact",
                                                    "class": "h-100",
                                                },
                                                "text": cache["summary"],
                                            }
                                        ],
                                    },
                                ],
                            },
                            *(
                                [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": check["tone"],
                                            "variant": "tonal",
                                            "density": "compact",
                                            "class": "mb-3",
                                        },
                                        "text": check["message"],
                                    }
                                    for check in connection_test["checks"]
                                ]
                                if connection_test
                                else []
                            ),
                            {
                                "component": "VAlert",
                                "props": {
                                    "type": notification["tone"],
                                    "variant": "tonal",
                                    "density": "compact",
                                    "class": "mb-3",
                                },
                                "text": notification["summary"],
                            },
                            {
                                "component": "VAlert",
                                "props": {
                                    "type": config_state["tone"],
                                    "variant": "tonal",
                                    "density": "compact",
                                    "class": "mb-3",
                                },
                                "text": config_state["summary"],
                            },
                            *(
                                [
                                    {
                                        "component": "VBtn",
                                        "props": {
                                            "color": "warning",
                                            "variant": "tonal",
                                            "prepend-icon": "mdi-replay",
                                            "size": "small",
                                        },
                                        "text": "重试最近失败通知",
                                        "events": {
                                            "click": {
                                                "api": "plugin/FlowpanEventNotify/retry_notification",
                                                "method": "post",
                                            }
                                        },
                                    }
                                ]
                                if notification["can_retry"]
                                else []
                            ),
                            {
                                "component": "div",
                                "props": {"class": "d-flex flex-wrap ga-2 mb-4"},
                                "content": [
                                    {
                                        "component": "VChip",
                                        "props": {
                                            "color": color,
                                            "variant": "tonal",
                                            "size": "small",
                                            "prepend-icon": icon,
                                        },
                                        "text": f"{label}: {value}",
                                    }
                                    for icon, label, value, color in metric_chips
                                ],
                            },
                            {
                                "component": "div",
                                "props": {"class": "rounded border pa-3"},
                                "content": [
                                    {
                                        "component": "div",
                                        "props": {"class": "text-subtitle-2 mb-2"},
                                        "text": "缓存目录时间",
                                    },
                                    {
                                        "component": "VRow",
                                        "props": {"dense": True},
                                        "content": [
                                            {
                                                "component": "VCol",
                                                "props": {"cols": 12, "sm": 4},
                                                "content": [
                                                    {
                                                        "component": "div",
                                                        "props": {"class": "text-caption text-medium-emphasis"},
                                                        "text": label,
                                                    },
                                                    {
                                                        "component": "div",
                                                        "props": {"class": "text-body-2 font-weight-medium"},
                                                        "text": value,
                                                    },
                                                ],
                                            }
                                            for label, value in cache_time_items
                                        ],
                                    },
                                ],
                            },
                            {
                                "component": "VDivider",
                                "props": {"class": "my-4"},
                            },
                            {
                                "component": "VRow",
                                "props": {"align": "center", "class": "mb-2"},
                                "content": [
                                    {
                                        "component": "VCol",
                                        "props": {"cols": 12, "sm": 7},
                                        "content": [
                                            {
                                                "component": "div",
                                                "props": {"class": "text-subtitle-2 font-weight-bold"},
                                                "text": "上传断点",
                                            },
                                            {
                                                "component": "div",
                                                "props": {"class": "text-body-2 text-medium-emphasis mt-1"},
                                                "text": upload_state["summary"],
                                            },
                                        ],
                                    },
                                    {
                                        "component": "VCol",
                                        "props": {"cols": 12, "sm": 5},
                                        "content": [
                                            {
                                                "component": "VBtn",
                                                "props": {
                                                    "color": "warning",
                                                    "variant": "tonal",
                                                    "prepend-icon": "mdi-broom",
                                                    "block": True,
                                                    "disabled": upload_state["entry_count"] <= 0,
                                                },
                                                "text": "清理当前链路断点",
                                                "events": {
                                                    "click": {
                                                        "api": "plugin/FlowpanEventNotify/clear_upload_states",
                                                        "method": "post",
                                                    }
                                                },
                                            }
                                        ],
                                    },
                                ],
                            },
                            {
                                "component": "div",
                                "props": {"class": "d-flex flex-wrap ga-2 mb-3"},
                                "content": [
                                    {
                                        "component": "VChip",
                                        "props": {
                                            "color": upload_state["tone"],
                                            "variant": "tonal",
                                            "size": "small",
                                            "prepend-icon": "mdi-cloud-upload-outline",
                                        },
                                        "text": f"断点数: {upload_state['entry_count']}",
                                    },
                                    {
                                        "component": "VChip",
                                        "props": {
                                            "color": "secondary",
                                            "variant": "tonal",
                                            "size": "small",
                                            "prepend-icon": "mdi-progress-upload",
                                        },
                                        "text": f"已传: {upload_state['uploaded_text']} / {upload_state['size_text']}",
                                    },
                                    {
                                        "component": "VChip",
                                        "props": {
                                            "color": "secondary",
                                            "variant": "tonal",
                                            "size": "small",
                                            "prepend-icon": "mdi-folder-cog-outline",
                                        },
                                        "text": f"全部状态: {upload_state['all_entry_count']}",
                                    },
                                ],
                            },
                            *(
                                [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "error",
                                            "variant": "tonal",
                                            "density": "compact",
                                            "class": "mb-3",
                                        },
                                        "text": (
                                            f"最近上传错误：{upload_state['last_error']['category']} - "
                                            f"{upload_state['last_error']['message']}"
                                        ),
                                    }
                                ]
                                if upload_state.get("last_error")
                                else []
                            ),
                            *[
                                {
                                    "component": "div",
                                    "props": {"class": "rounded border pa-3 mb-2"},
                                    "content": [
                                        {
                                            "component": "div",
                                            "props": {"class": "text-body-2 font-weight-medium text-truncate mb-2"},
                                            "text": entry["name"] or entry["target_path"] or entry["local_path"],
                                        },
                                        {
                                            "component": "div",
                                            "props": {"class": "text-caption text-medium-emphasis text-truncate mb-2"},
                                            "text": entry["target_path"] or entry["local_path"],
                                        },
                                        {
                                            "component": "div",
                                            "props": {"class": "d-flex flex-wrap ga-2"},
                                            "content": [
                                                {
                                                    "component": "VChip",
                                                    "props": {"size": "x-small", "variant": "tonal"},
                                                    "text": f"{entry['percent']}%",
                                                },
                                                {
                                                    "component": "VChip",
                                                    "props": {"size": "x-small", "variant": "tonal"},
                                                    "text": f"{entry['part_count']} 分片",
                                                },
                                                {
                                                    "component": "VChip",
                                                    "props": {"size": "x-small", "variant": "tonal"},
                                                    "text": f"更新 {entry['updated_text']}",
                                                },
                                            ],
                                        },
                                    ],
                                }
                                for entry in upload_entries[:5]
                            ],
                        ],
                    }
                ],
            }
        ]

    def get_module(self) -> Dict[str, Any]:
        """
        让 MoviePilot 文件管理器可以调用 Flowpan 115 存储桥接。
        """
        if not self._storage_api:
            return {}
        return {
            "storage_manage": self.storage_manage,
            "list_files": self.list_files,
            "search_files": self.search_files,
            "any_files": self.any_files,
            "download_file": self.download_file,
            "upload_file": self.upload_file,
            "delete_file": self.delete_file,
            "delete_files": self.delete_files,
            "rename_file": self.rename_file,
            "copy_file": self.copy_file,
            "move_file": self.move_file,
            "copy_files": self.copy_files,
            "move_files": self.move_files,
            "get_file_item": self.get_file_item,
            "get_parent_item": self.get_parent_item,
            "get_item_strict": self.get_item_strict,
            "storage_usage": self.storage_usage,
            "support_transtype": self.support_transtype,
            "create_folder": self.create_folder,
            "get_folder": self.get_folder,
            "exists": self.exists,
            "get_item": self.get_item,
        }

    def get_agent_tools(self) -> List[Type]:
        """
        让 MoviePilot 智能体可以直接调用 Flowpan 存储桥接能力。
        """
        if not self._storage_api:
            return []
        return [
            FlowpanStorageUsageTool,
            FlowpanStorageListTool,
            FlowpanStorageItemTool,
            FlowpanStorageCheckTool,
            FlowpanStorageSearchTool,
            FlowpanStorageFolderTool,
            FlowpanStorageManageTool,
            FlowpanStorageRecycleTool,
            FlowpanStorageVideoHistoryTool,
        ]

    def get_form(self) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """
        返回插件配置表单和默认配置

        :return Tuple: 配置表单和默认配置
        """
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "enabled",
                                            "label": "启用插件",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "flowpan_url",
                                            "label": "Flowpan 存储桥地址",
                                            "placeholder": "http://flowpan:8080",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "token",
                                            "label": "事件通知密钥",
                                            "type": "password",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "quiet_seconds",
                                            "label": "静默等待（秒）",
                                            "type": "number",
                                            "min": 30,
                                            "hint": "最后一个完成事件后等待，默认 180 秒",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "max_wait_seconds",
                                            "label": "最长合并（秒）",
                                            "type": "number",
                                            "min": 60,
                                            "hint": "持续上传时最多等待，默认 1800 秒",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VSelect",
                                        "props": {
                                            "model": "storage_backend",
                                            "label": "Flowpan 链路",
                                            "items": [
                                                {"title": "Cookie", "value": "cookie"},
                                                {"title": "OpenAPI", "value": "open"},
                                            ],
                                            "hint": "OpenAPI 需要 Flowpan 已登录并启用 Open",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "target_storages",
                                            "label": "目标存储",
                                            "hint": "多个存储用逗号分隔",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "storage_bridge_enabled",
                                            "label": "启用 Flowpan 115 存储",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "storage_name",
                                            "label": "MP 存储名称",
                                            "hint": "创建后在 MoviePilot 存储选择里使用",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "storage_part_size_mb",
                                            "label": "上传分片 MB",
                                            "type": "number",
                                            "min": 5,
                                            "max": 128,
                                            "hint": "默认 10MB，文件直接 PUT 到 115 OSS",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "storage_cache_ttl_seconds",
                                            "label": "目录缓存 TTL（秒）",
                                            "type": "number",
                                            "min": 0,
                                            "max": 86400,
                                            "hint": "0 表示关闭目录缓存，默认 300 秒",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "upload_state_ttl_seconds",
                                            "label": "上传断点保留（秒）",
                                            "type": "number",
                                            "min": 0,
                                            "max": 2592000,
                                            "hint": "0 表示不自动清理，默认 7 天",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VAlert",
                        "props": {
                            "type": "info",
                            "variant": "tonal",
                            "text": (
                                "插件只聚合转移完成事件。静默期内有新事件会重新计时，"
                                "达到最长合并时间后强制通知一次；Flowpan 定时增量仍作为兜底。"
                            ),
                        },
                    },
                ],
            }
        ], {
            "enabled": False,
            "flowpan_url": "",
            "token": "",
            "quiet_seconds": DEFAULT_QUIET_SECONDS,
            "max_wait_seconds": DEFAULT_MAX_WAIT_SECONDS,
            "target_storages": DEFAULT_TARGET_STORAGES,
            "storage_bridge_enabled": False,
            "storage_name": DEFAULT_STORAGE_NAME,
            "storage_backend": DEFAULT_STORAGE_BACKEND,
            "storage_part_size_mb": 10,
            "storage_cache_ttl_seconds": DEFAULT_STORAGE_CACHE_TTL_SECONDS,
            "upload_state_ttl_seconds": DEFAULT_UPLOAD_STATE_TTL_SECONDS,
        }

    def test_connection(self) -> Dict[str, Any]:
        storage, details = self._test_storage_connection()
        notification = self._test_notification_connection()
        checks = [storage, notification]
        states = {check["status"] for check in checks}
        success = "ok" in states and "error" not in states
        title = "连接测试结果"
        if "error" in states:
            title = "连接测试失败"
        elif success and "unsupported" not in states:
            title = "连接测试成功"
        message = title + "。 " + "。 ".join(check["message"] for check in checks)
        tested_at = time.strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            self._last_connection_test = {"checks": checks}
        return {
            "success": success,
            "message": message,
            "data": {"tested_at": tested_at, "storage": storage, "notification": notification, **details},
        }

    def _test_storage_connection(self) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        if not self._storage_bridge_enabled:
            return {"status": "disabled", "tone": "info", "message": "115 存储桥未启用"}, {}
        if not self._storage_api:
            return {"status": "error", "tone": "error", "message": "存储桥未初始化，请检查地址和密钥"}, {}
        try:
            started_at = monotonic()
            usage = self._storage_api.probe_connection()
            latency_ms = max(1, round((monotonic() - started_at) * 1000))
            cache = self._storage_api.list_cache_stats()
            total = self._format_size_text(usage.get("total"))
            available = self._format_size_text(usage.get("available"))
            cache_state = "启用" if cache.get("enabled") else "关闭"
            cache_count = int(cache.get("entry_count") or 0)
            cache_ttl = int(cache.get("ttl_seconds") or 0)
            logger.info(
                "【Flowpan事件通知】连接测试成功，延时=%d ms，缓存条数=%d，TTL=%d 秒",
                latency_ms,
                cache_count,
                cache_ttl,
            )
            account = " ".join(str(usage.get("user_name") or usage.get("user_id") or "").split())[:120]
            account_label = f"，账号 {account}" if account else ""
            backend = "OpenAPI" if self._storage_backend == "open" else "Cookie"
            check = {
                "status": "ok",
                "tone": "success",
                "account": account,
                "message": (
                    f"115 存储桥已连接（{backend}{account_label}），延时 {latency_ms} ms，容量 {total}，可用 {available}，"
                    f"目录缓存{cache_state}，TTL {cache_ttl} 秒，当前 {cache_count} 条"
                ),
            }
            return check, {"backend": self._storage_backend, "latency_ms": latency_ms, "usage": usage, "cache": cache}
        except Exception as error:
            logger.error(f"【Flowpan事件通知】连接测试失败: {error}", exc_info=True)
            return {"status": "error", "tone": "error", "message": f"115 存储桥连接失败（{error}）"}, {}

    def _test_notification_connection(self) -> Dict[str, Any]:
        if not self._enabled:
            return {"status": "disabled", "tone": "info", "message": "索引通知未启用"}
        failure = {"status": "error", "tone": "error"}
        if not self._flowpan_url or not self._token:
            return {**failure, "message": "索引通知需要填写 Flowpan 地址和事件通知密钥"}
        response = None
        try:
            response = RequestUtils(headers={"Authorization": f"Bearer {self._token}"}, timeout=10).get_res(
                url=self._notify_url(self._flowpan_url),
                allow_redirects=False,
            )
            if response is None:
                return {**failure, "message": "索引通知连接失败，Flowpan 未响应"}
            status = response.status_code
            try:
                body = response.json()
            except ValueError:
                body = None
            if not isinstance(body, dict):
                body = {}
            if status == 405 or (status == 404 and "code" not in body):
                return {
                    "status": "unsupported", "tone": "warning",
                    "message": "当前地址未提供索引通知校验，请检查 Flowpan 地址或升级 Flowpan",
                }
            if status == 401:
                return {**failure, "message": "索引通知令牌无效，请核对 Flowpan 中的通知令牌"}
            if status == 200 and body.get("code") == 400:
                return {**failure, "message": "请在 Flowpan 的媒体通知设置中绑定已加入数据索引的网盘"}
            data = body.get("data")
            if status == 200 and body.get("code") == 200 and isinstance(data, dict) and data.get("configured") is True:
                source_name = " ".join(str(data.get("source_name") or "").split())[:120]
                return {
                    "status": "ok", "tone": "success", "source_name": source_name,
                    "provider": data.get("provider", ""),
                    "message": f"索引通知已绑定网盘 {source_name}" if source_name else "索引通知网盘已绑定",
                }
            reason = body.get("msg") if status == 200 or status in (400, 401, 403, 404) else ""
            if not isinstance(reason, str) or not reason.strip():
                reason = f"Flowpan 响应无效（HTTP {status}）"
            return {**failure, "message": f"索引通知校验失败（{reason}）"}
        except Exception as error:
            logger.warning("【Flowpan事件通知】索引通知连接测试异常: %s", type(error).__name__)
            return {**failure, "message": "索引通知连接失败，请检查 Flowpan 地址"}
        finally:
            if response is not None:
                response.close()

    def clear_upload_states(self) -> Dict[str, Any]:
        """
        清理当前链路上传断点。
        """
        if not self._storage_api:
            return {
                "success": False,
                "message": "存储桥未初始化，无法清理上传断点",
                "data": None,
            }
        try:
            removed = self._storage_api.clear_upload_states(current_backend_only=True)
            return {
                "success": True,
                "message": f"已清理当前链路上传断点 {removed} 条",
                "data": {"removed": removed, "backend": self._storage_backend},
            }
        except Exception as error:
            logger.error(f"【Flowpan事件通知】清理上传断点失败: {error}", exc_info=True)
            return {
                "success": False,
                "message": f"清理上传断点失败: {error}",
                "data": None,
            }

    def retry_notification(self) -> Dict[str, Any]:
        """重新提交最近一次失败的增量通知。"""
        with self._lock:
            last = dict(self._last_notification)
        event_count = int(last.get("event_count") or 0)
        if last.get("status") != "error" or event_count <= 0:
            return {"success": False, "message": "当前没有可重试的失败通知", "data": None}
        parent_paths = last.get("parent_paths")
        options = {"parent_paths": tuple(parent_paths)} if parent_paths else {}
        if self._queue_notification(event_count, "手动重试", **options):
            return {
                "success": True,
                "message": f"已提交通知重试，事件数={event_count}",
                "data": {"events": event_count},
            }
        return {"success": False, "message": "通知重试失败：插件未启用或地址/密钥未配置", "data": None}

    def clear_cache(self) -> Dict[str, Any]:
        """清理当前存储链路的目录缓存。"""
        if not self._storage_api:
            return {"success": False, "message": "存储桥未初始化，无法清理目录缓存", "data": None}
        try:
            self._storage_api.clear_list_cache()
            logger.info("【Flowpan事件通知】已手动清理目录缓存，链路=%s", self._storage_backend)
            return {
                "success": True,
                "message": f"已清理 {self._storage_backend} 链路目录缓存",
                "data": {"backend": self._storage_backend},
            }
        except Exception as error:
            logger.error(f"【Flowpan事件通知】清理目录缓存失败: {error}", exc_info=True)
            return {"success": False, "message": f"清理目录缓存失败: {error}", "data": None}

    @eventmanager.register(ChainEventType.StorageOperSelection)
    def storage_oper_selection(self, event: Event) -> None:
        """
        MP 选择 Flowpan 存储时，把操作对象切到桥接适配器。
        """
        if not self._storage_bridge_enabled or not self._storage_api:
            return
        event_data: StorageOperSelectionEventData = event.event_data
        if event_data.storage == self._storage_name:
            event_data.storage_oper = self._storage_api  # noqa

    @eventmanager.register(EventType.PluginAction)
    def plugin_action(self, event: Event) -> None:
        """处理命令转发的插件动作。"""
        data = event.event_data if event else None
        action = data.get("action") if isinstance(data, dict) else getattr(data, "action", None)
        plugin_id = data.get("plugin_id") if isinstance(data, dict) else getattr(data, "plugin_id", None)
        if action != "flowpan_sync" or (plugin_id and plugin_id != self.__class__.__name__):
            return
        self._trigger_flowpan_sync()

    def action_flowpan_sync(self, context: Any, **_: Any) -> Tuple[bool, Any]:
        """工作流动作：提交一次立即增量通知，不阻塞工作流等待同步结束。"""
        return self._trigger_flowpan_sync(), context

    def _trigger_flowpan_sync(self) -> bool:
        """取消待发送批次并立即提交通知；Flowpan 负责实际增量同步。"""
        if not self._enabled or not self._flowpan_url or not self._token:
            logger.warning("【Flowpan事件通知】手动增量通知失败：插件未启用或地址/密钥未配置")
            return False
        with self._lock:
            event_count = max(1, self._event_count)
            self._event_count = 0
            self._event_parent_dirs = ()
            self._batch_started_at = 0.0
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
        logger.info("【Flowpan事件通知】手动触发增量通知，事件数=%d", event_count)
        return self._queue_notification(event_count, "手动")

    def list_files(self, fileitem: FileItem, recursion: bool = False):
        if not self._storage_item(fileitem):
            return None
        if recursion:
            return self._storage_api.iter_files(fileitem)
        return self._storage_api.list(fileitem)

    def search_files(self, storage: str, keyword: str, path: str = "/", offset: int = 0, limit: int = 100):
        if storage != self._storage_name or not self._storage_api:
            return None
        try:
            scope = self._storage_api.get_item(Path(path or "/"))
            cid = int(scope.fileid) if scope and getattr(scope, "fileid", None) not in (None, "") else 0
        except Exception:
            cid = 0
        return self._storage_api.search(keyword=keyword, cid=cid, offset=offset, limit=limit)

    def any_files(self, fileitem: FileItem, extensions: list = None):
        if not self._storage_item(fileitem):
            return None
        return self._storage_api.any_files(fileitem, extensions)

    def create_folder(self, fileitem: FileItem, name: str):
        if not self._storage_item(fileitem):
            return None
        return self._storage_api.create_folder(fileitem, name)

    def get_folder(self, storage: str, path: Path):
        if storage != self._storage_name or not self._storage_api:
            return None
        return self._storage_api.get_folder(path)

    def upload_file(self, fileitem: FileItem, path: Path, new_name: Optional[str] = None):
        if not self._storage_item(fileitem):
            return None
        uploaded_item = self._storage_api.upload(fileitem, path, new_name)
        if uploaded_item:
            self._notify_after_storage_upload(uploaded_item)
        return uploaded_item

    def download_file(self, fileitem: FileItem, path: Path = None):
        if not self._storage_item(fileitem):
            return None
        return self._storage_api.download(fileitem, path)

    def delete_file(self, fileitem: FileItem):
        if not self._storage_item(fileitem):
            return None
        return self._storage_api.delete(fileitem)

    def delete_files(self, fileitems: List[FileItem]):
        if not fileitems:
            return None
        valid_items = [item for item in fileitems if self._storage_item(item)]
        if not valid_items:
            return None
        return self._storage_api.delete_many(valid_items)

    def rename_file(self, fileitem: FileItem, name: str):
        if not self._storage_item(fileitem):
            return None
        return self._storage_api.rename(fileitem, name)

    def copy_file(self, fileitem: FileItem, path: Path, new_name: Optional[str] = None):
        if not self._storage_item(fileitem):
            return None
        return self._storage_api.copy(fileitem, path, new_name)

    def move_file(self, fileitem: FileItem, path: Path, new_name: Optional[str] = None):
        if not self._storage_item(fileitem):
            return None
        return self._storage_api.move(fileitem, path, new_name)

    def copy_files(self, fileitems: List[FileItem], path: Path):
        if not fileitems:
            return None
        valid_items = [item for item in fileitems if self._storage_item(item)]
        if not valid_items:
            return None
        return self._storage_api.copy_many(valid_items, path)

    def move_files(self, fileitems: List[FileItem], path: Path):
        if not fileitems:
            return None
        valid_items = [item for item in fileitems if self._storage_item(item)]
        if not valid_items:
            return None
        return self._storage_api.move_many(valid_items, path)

    def get_file_item(self, storage: str, path: Path):
        if storage != self._storage_name or not self._storage_api:
            return None
        return self._storage_api.get_item(path)

    def get_item(self, storage: str, path: Path):
        return self.get_file_item(storage, path)

    def get_item_strict(self, storage: str, path: Path):
        if storage != self._storage_name or not self._storage_api:
            return None
        return self._storage_api.get_item_strict(path)

    def get_parent_item(self, fileitem: FileItem):
        if not self._storage_item(fileitem):
            return None
        parent = Path(str(fileitem.path).rstrip("/")).parent
        return self._storage_api.get_item(parent)

    def exists(self, fileitem: FileItem):
        if not self._storage_item(fileitem):
            return None
        return self._storage_api.exists(fileitem)

    def storage_manage(self, storage: str, action: str, **params) -> Optional[Dict[str, Any]]:
        """接入 V3 统一存储管理契约；其他存储留给宿主处理。"""
        if storage != self._storage_name:
            return None
        if not self._storage_api:
            return {"success": False, "message": "Flowpan 存储桥未启用或初始化失败"}
        if action == "support_transtype":
            return {"success": True, "data": {"transtype": self._storage_api.support_transtype()}}
        if action == "usage":
            try:
                # 直接查询以保留错误，避免旧容量接口将连接失败转换成零容量。
                data = self._storage_api.probe_connection()
                usage = StorageUsage(
                    total=float(data.get("total") or 0),
                    available=float(data.get("available") or 0),
                )
                return {"success": True, "data": usage.model_dump()}
            except Exception as error:
                logger.warning(f"【Flowpan存储】V3 容量查询失败: {error}")
                return {"success": False, "message": "Flowpan 容量查询失败，请检查连接配置及插件日志"}
        return {
            "success": False,
            "message": "此操作请在 Flowpan事件通知插件中配置；115 登录请在 Flowpan 中完成",
        }

    def storage_usage(self, storage: str = ""):
        if storage and storage != self._storage_name:
            return None
        if not self._storage_api:
            return None
        return self._storage_api.storage_usage()

    def support_transtype(self, storage: str = ""):
        if storage and storage != self._storage_name:
            return None
        if not self._storage_api:
            return None
        return self._storage_api.support_transtype()

    def recycle_preview(self, days: int = 0, account: str = ""):
        if not self._storage_api:
            return None
        return self._storage_api.recycle_preview(days=days, account=account)

    def recycle_clean(self, days: int = 0, confirm: str = "", password: str = "", account: str = ""):
        if not self._storage_api:
            return None
        return self._storage_api.recycle_clean(
            days=days,
            confirm=confirm,
            password=password,
            account=account,
        )

    def recycle_revert(self, ids: List[str], account: str = ""):
        if not self._storage_api:
            return None
        return self._storage_api.recycle_revert(ids=ids, account=account)

    def video_history(self, pickcode: str):
        if not self._storage_api:
            return None
        return self._storage_api.video_history(pickcode)

    def video_save_history(
        self,
        pickcode: str,
        time_value: int = 0,
        watch_end: int = 0,
        definition: int = 0,
        category: int = 0,
        share_id: str = "",
    ):
        if not self._storage_api:
            return None
        return self._storage_api.video_save_history(
            pickcode=pickcode,
            time_value=time_value,
            watch_end=watch_end,
            definition=definition,
            category=category,
            share_id=share_id,
        )

    def _build_cache_summary(self) -> Dict[str, Any]:
        if not self._storage_api:
            return {
                "tone": "warning",
                "summary": "目录缓存不可用：存储桥未初始化",
                "enabled_text": "关闭",
                "ttl_seconds": self._storage_cache_ttl_seconds,
                "entry_count": 0,
                "latest_text": "无",
                "oldest_text": "无",
                "time_summary": f"设置 TTL：{self._storage_cache_ttl_seconds} 秒",
            }
        stats = self._storage_api.list_cache_stats()
        ttl_seconds = int(stats.get("ttl_seconds") or self._storage_cache_ttl_seconds)
        entry_count = int(stats.get("entry_count") or 0)
        latest_cached_at = int(stats.get("latest_cached_at") or 0)
        oldest_cached_at = int(stats.get("oldest_cached_at") or 0)
        enabled = bool(stats.get("enabled"))
        return {
            "tone": "success" if enabled else "warning",
            "summary": (
                f"当前链路目录缓存{'已启用' if enabled else '已关闭'}，"
                f"TTL {ttl_seconds} 秒，当前 {entry_count} 条"
            ),
            "enabled_text": "启用" if enabled else "关闭",
            "ttl_seconds": ttl_seconds,
            "entry_count": entry_count,
            "latest_text": self._format_ts(latest_cached_at),
            "oldest_text": self._format_ts(oldest_cached_at),
            "time_summary": f"设置 TTL：{ttl_seconds} 秒",
        }

    def _build_config_summary(self) -> Dict[str, str]:
        missing = []
        if not self._enabled:
            missing.append("插件未启用")
        if not self._flowpan_url:
            missing.append("Flowpan 存储桥地址未配置")
        if not self._token:
            missing.append("事件密钥未配置")
        if self._storage_bridge_enabled and not self._storage_api:
            missing.append("存储桥未初始化")
        if missing:
            return {
                "tone": "warning",
                "summary": "配置诊断：" + "；".join(missing),
            }
        bridge = "已注册" if self._storage_bridge_enabled else "未启用"
        backend = "OpenAPI" if self._storage_backend == "open" else "Cookie"
        return {
            "tone": "success",
            "summary": (
                f"配置诊断：通知可用；Flowpan 地址已配置；事件密钥已配置；"
                f"存储桥 {bridge}；当前链路 {backend}"
            ),
        }

    def _build_upload_state_summary(self) -> Dict[str, Any]:
        if not self._storage_api:
            return {
                "tone": "warning",
                "summary": "存储桥未初始化，无法读取上传断点。",
                "entry_count": 0,
                "all_entry_count": 0,
                "uploaded_text": "0 B",
                "size_text": "0 B",
                "last_error": {},
                "entries": [],
            }
        stats = self._storage_api.upload_state_stats()
        entry_count = int(stats.get("entry_count") or 0)
        all_entry_count = int(stats.get("all_entry_count") or 0)
        uploaded = int(stats.get("uploaded") or 0)
        size = int(stats.get("size") or 0)
        last_error = dict(stats.get("last_error") or {})
        if last_error:
            last_error["at_text"] = self._format_ts(int(last_error.get("at") or 0))
        entries: List[Dict[str, Any]] = []
        for item in stats.get("entries") or []:
            updated_at = int(item.get("updated_at") or 0)
            entries.append(
                {
                    "name": item.get("name") or "",
                    "target_path": item.get("target_path") or "",
                    "local_path": item.get("local_path") or "",
                    "percent": item.get("percent") or 0,
                    "part_count": int(item.get("part_count") or 0),
                    "updated_text": self._format_ts(updated_at),
                }
            )
        return {
            "tone": "warning" if entry_count else "success",
            "summary": (
                f"当前 {self._storage_backend} 链路保留 {entry_count} 条断点，"
                f"已记录 {self._format_size_text(uploaded)} / {self._format_size_text(size)}。"
            ),
            "entry_count": entry_count,
            "all_entry_count": all_entry_count,
            "uploaded_text": self._format_size_text(uploaded),
            "size_text": self._format_size_text(size),
            "last_error": last_error,
            "entries": entries,
        }

    def _build_notification_summary(self) -> Dict[str, Any]:
        with self._lock:
            last = dict(self._last_notification)
            inflight = self._notification_inflight
            pending = self._pending_notification_count
            batched = self._event_count
        if inflight:
            status_text = "发送中"
            tone = "info"
        elif pending:
            status_text = "排队中"
            tone = "warning"
        elif last.get("status") == "error":
            status_text = "失败"
            tone = "error"
        elif last.get("status") == "success":
            status_text = "正常"
            tone = "success"
        else:
            status_text = "待命"
            tone = "info"
        details = []
        if batched:
            details.append(f"静默批次 {batched} 个事件")
        if pending:
            details.append(f"待发送 {pending} 个事件")
        if last.get("text"):
            details.append(str(last["text"]))
        summary = "；".join(details) or "尚未发送过增量通知"
        return {
            "tone": tone,
            "status_text": status_text,
            "summary": f"通知状态：{status_text}；{summary}",
            "can_retry": last.get("status") == "error" and int(last.get("event_count") or 0) > 0,
        }

    @staticmethod
    def _format_ts(timestamp: int) -> str:
        if not timestamp:
            return "无"
        try:
            return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(timestamp))
        except Exception:
            return str(timestamp)

    @staticmethod
    def _format_size_text(raw: Any) -> str:
        try:
            size = float(raw or 0)
        except (TypeError, ValueError):
            return "0 B"
        units = ["B", "KB", "MB", "GB", "TB", "PB"]
        index = 0
        while size >= 1024 and index < len(units) - 1:
            size /= 1024.0
            index += 1
        if index == 0:
            return f"{int(size)} {units[index]}"
        return f"{size:.2f} {units[index]}"

    def _storage_item(self, fileitem: FileItem) -> bool:
        return bool(
            self._storage_api
            and fileitem is not None
            and getattr(fileitem, "storage", None) == self._storage_name
        )

    @eventmanager.register(
        [
            EventType.TransferComplete,
            EventType.AudioTransferComplete,
            EventType.SubtitleTransferComplete,
        ]
    )
    def on_transfer_complete(self, event: Event) -> None:
        """
        接收 115 转移完成事件并加入待通知批次

        :param event (Event): MoviePilot 事件
        """
        if not self._enabled or not self._flowpan_url or not self._token:
            return
        target_storage = self._event_target_storage(event)
        if target_storage.casefold() not in self._target_storages:
            return
        target_path = self._event_target_path(event)
        parent_paths = self._event_parent_paths(event, target_storage)
        upload_parent = self._parent_path(target_path)
        upload_covers_event = (
            self._target_storages != {target_storage.casefold()}
            or not upload_parent
            or parent_paths == (upload_parent,)
        )
        if upload_covers_event and self._was_storage_upload_notified(target_storage, target_path):
            logger.info(
                "【Flowpan事件通知】跳过重复完成事件，原生存储上传已通知: %s",
                target_path or target_storage,
            )
            return
        now = monotonic()
        flush_count = 0
        with self._lock:
            if self._event_count == 0:
                self._batch_started_at = now
            self._event_count += 1
            self._event_parent_dirs = self._merge_parent_paths(self._event_parent_dirs, parent_paths)
            deadline = min(
                now + self._quiet_seconds,
                self._batch_started_at + self._max_wait_seconds,
            )
            if deadline <= now:
                if self._timer is not None:
                    self._timer.cancel()
                    self._timer = None
                flush_count, flush_paths = self._event_count, self._event_parent_dirs
                self._event_count = 0
                self._event_parent_dirs = ()
                self._batch_started_at = 0.0
            else:
                if self._timer is not None:
                    self._timer.cancel()
                self._timer = Timer(deadline - now, self._flush_batch)
                self._timer.daemon = True
                self._timer.start()
            event_count = flush_count or self._event_count
        if flush_count:
            logger.info(
                "【Flowpan事件通知】达到最长合并时间，发送 %d 个完成事件",
                flush_count,
            )
            self._queue_notification(flush_count, "最长合并时间", flush_paths)
            return
        logger.info(
            "【Flowpan事件通知】已聚合 %d 个完成事件，等待后续事件",
            event_count,
        )

    def stop_service(self) -> None:
        """
        停止插件并取消尚未发送的批量通知
        """
        self._enabled = False
        with self._lock:
            self._notification_generation += 1
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._batch_started_at = 0.0
            self._event_count = 0
            self._event_parent_dirs = ()
            self._pending_notification_count = 0
            self._pending_notification_paths = ()

    def _flush_batch(self) -> None:
        with self._lock:
            self._timer = None
            event_count, parent_paths = self._event_count, self._event_parent_dirs
            self._event_count = 0
            self._event_parent_dirs = ()
            self._batch_started_at = 0.0
        if event_count <= 0 or not self._enabled:
            return
        self._queue_notification(event_count, "静默窗口", parent_paths)

    def _queue_notification(
        self, event_count: int, source: str, parent_paths: Optional[Tuple[str, ...]] = None
    ) -> bool:
        """串行提交通知，避免手动、自动和存储上传通知并发请求。"""
        if event_count <= 0 or not self._enabled or not self._flowpan_url or not self._token:
            return False
        with self._lock:
            if self._notification_inflight:
                self._pending_notification_count += event_count
                self._pending_notification_paths = self._merge_parent_paths(
                    self._pending_notification_paths, parent_paths
                )
                logger.info(
                    "【Flowpan事件通知】通知已排队 来源=%s 事件数=%d 待发送=%d",
                    source,
                    event_count,
                    self._pending_notification_count,
                )
                return True
            self._notification_inflight = True
            generation = self._notification_generation
        logger.info(
            "【Flowpan事件通知】通知已受理 来源=%s 事件数=%d",
            source,
            event_count,
        )
        self._start_notification_worker(event_count, generation, parent_paths)
        return True

    def _start_notification_worker(
        self, event_count: int, generation: int, parent_paths: Optional[Tuple[str, ...]]
    ) -> None:
        worker = Thread(
            target=self._run_notification,
            args=(event_count, generation, parent_paths),
        )
        worker.daemon = True
        worker.start()

    def _run_notification(
        self, event_count: int, generation: int, parent_paths: Optional[Tuple[str, ...]]
    ) -> None:
        try:
            self._notify_flowpan(event_count, parent_paths)
        finally:
            next_count = 0
            with self._lock:
                self._notification_inflight = False
                if (
                    generation == self._notification_generation
                    and self._enabled
                    and self._flowpan_url
                    and self._token
                ):
                    next_count = self._pending_notification_count
                    self._pending_notification_count = 0
                    next_paths = self._pending_notification_paths
                    self._pending_notification_paths = ()
                    if next_count:
                        self._notification_inflight = True
                        next_generation = self._notification_generation
                else:
                    self._pending_notification_count = 0
                    self._pending_notification_paths = ()
            if next_count:
                logger.info(
                    "【Flowpan事件通知】继续发送排队通知，事件数=%d",
                    next_count,
                )
                self._start_notification_worker(next_count, next_generation, next_paths)

    def _notify_flowpan(
        self, event_count: int, parent_paths: Optional[Tuple[str, ...]] = None
    ) -> None:
        notify_url = self._notify_url(self._flowpan_url)
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
        }
        payload = {"source": "moviepilot", "events": event_count}
        if parent_paths:
            payload["parent_paths"] = list(parent_paths)
            # requests JSON-encodes non-ASCII characters by default.
            if len(json.dumps(payload)) > NOTIFICATION_MAX_BODY_BYTES:
                del payload["parent_paths"]
                parent_paths = None
        last_error = ""
        for attempt, delay in enumerate((0, 5, 15), start=1):
            if delay:
                sleep(delay)
            response = None
            try:
                response = RequestUtils(headers=headers, timeout=10).post_res(
                    url=notify_url,
                    json=payload,
                )
                accepted, last_error, retry = self._notification_receipt(response)
                if accepted:
                    self._remember_notification(
                        "success",
                        event_count,
                        attempt,
                        f"已发送，第 {attempt} 次成功",
                    )
                    logger.info(
                        "【Flowpan事件通知】已通知 Flowpan，本批共 %d 个完成事件",
                        event_count,
                    )
                    return
                logger.warning(
                    "【Flowpan事件通知】第 %d 次通知失败：%s",
                    attempt,
                    last_error,
                )
                if not retry:
                    break
            except Exception as error:
                last_error = str(error)
                logger.warning(
                    "【Flowpan事件通知】第 %d 次通知异常: %s",
                    attempt,
                    error,
                )
            finally:
                if response is not None:
                    response.close()
        logger.error(
            "【Flowpan事件通知】本批 %d 个事件通知失败：%s",
            event_count,
            last_error,
        )

        self._remember_notification(
            "error",
            event_count,
            attempt,
            last_error or "未知错误",
            parent_paths,
        )

    @staticmethod
    def _notification_receipt(response: Any) -> Tuple[bool, str, bool]:
        if response is None:
            return False, "Flowpan 未响应", True
        status = response.status_code
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            body = {}
        code, data = body.get("code"), body.get("data")
        success_status = status in (200, 202)
        if success_status and code in (200, 202) and isinstance(data, dict) and data.get("accepted") is True:
            return True, "", False
        message = body.get("msg")
        if not isinstance(message, str) or not message.strip():
            message = f"Flowpan 响应未确认受理（HTTP {status}）"
        retry = status >= 500 or status in (408, 429) or (success_status and isinstance(code, int) and code >= 500)
        return False, message, retry

    def _remember_notification(
        self,
        status: str,
        event_count: int,
        attempt: int,
        text: str,
        parent_paths: Optional[Tuple[str, ...]] = None,
    ) -> None:
        state = {
            "status": status,
            "event_count": int(event_count),
            "attempt": int(attempt),
            "text": text,
            "at": int(time.time()),
            "notify_url": self._flowpan_url,
            "storage_backend": self._storage_backend,
        }
        if parent_paths:
            state["parent_paths"] = list(parent_paths)
        with self._lock:
            self._last_notification = state
        try:
            self.save_data("last_notification", state)
        except Exception as error:
            logger.warning("【Flowpan事件通知】保存通知状态失败: %s", error)

    def _load_notification_state(self) -> Dict[str, Any]:
        try:
            state = self.get_data("last_notification")
        except Exception as error:
            logger.warning("【Flowpan事件通知】读取通知状态失败: %s", error)
            return {}
        if not isinstance(state, dict):
            return {}
        try:
            if self._project_url(str(state.get("notify_url") or "")) != self._flowpan_url:
                return {}
            if state.get("storage_backend") != self._storage_backend:
                return {}
            if int(time.time()) - int(state.get("at") or 0) > NOTIFICATION_STATE_TTL_SECONDS:
                return {}
        except (TypeError, ValueError):
            return {}
        return {
            "status": str(state.get("status") or ""),
            "event_count": int(state.get("event_count") or 0),
            "attempt": int(state.get("attempt") or 0),
            "text": str(state.get("text") or ""),
            "at": int(state.get("at") or 0),
            "parent_paths": state.get("parent_paths") if isinstance(state.get("parent_paths"), list) else None,
        }

    def _notify_after_storage_upload(self, uploaded_item: FileItem) -> None:
        if not self._enabled or not self._flowpan_url or not self._token:
            return
        storage = str(getattr(uploaded_item, "storage", "") or self._storage_name).strip()
        path = str(getattr(uploaded_item, "path", "") or "").strip()
        key = self._upload_notify_key(storage, path)
        now = monotonic()
        with self._lock:
            self._prune_upload_notify_cache(now)
            if key and now - self._upload_notify_cache.get(key, 0) < UPLOAD_NOTIFY_DEDUPE_SECONDS:
                return
            if key:
                self._upload_notify_cache[key] = now
        parent = self._parent_path(getattr(uploaded_item, "path", None))
        parent_paths = (parent,) if parent and self._target_storages == {storage.casefold()} else None
        logger.info("【Flowpan事件通知】原生存储上传完成，立即通知 Flowpan 增量: %s", path or storage)
        self._queue_notification(1, "原生存储上传", parent_paths)

    def _was_storage_upload_notified(self, storage: str, path: str) -> bool:
        key = self._upload_notify_key(storage, path)
        if not key:
            return False
        now = monotonic()
        with self._lock:
            self._prune_upload_notify_cache(now)
            return now - self._upload_notify_cache.get(key, 0) < UPLOAD_NOTIFY_DEDUPE_SECONDS

    def _prune_upload_notify_cache(self, now: float) -> None:
        expired = [
            key
            for key, notified_at in self._upload_notify_cache.items()
            if now - notified_at >= UPLOAD_NOTIFY_DEDUPE_SECONDS
        ]
        for key in expired:
            self._upload_notify_cache.pop(key, None)

    @staticmethod
    def _upload_notify_key(storage: str, path: str) -> str:
        storage = str(storage or "").strip().casefold()
        path = str(path or "").strip()
        if not storage and not path:
            return ""
        return storage + "\x00" + path

    @staticmethod
    def _project_url(raw_url: str) -> str:
        """把旧通知回调和桥接地址规范化为项目根地址。"""
        try:
            parsed = urlsplit(raw_url.strip())
        except ValueError:
            return ""
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            return ""
        path = parsed.path.rstrip("/").removesuffix("/api/video-library/moviepilot/notify")
        return parsed._replace(path=path.rstrip("/"), query="", fragment="").geturl()

    @staticmethod
    def _notify_url(project_url: str) -> str:
        """从桥接地址生成事件回调。"""
        return project_url + "/api/video-library/moviepilot/notify"

    @staticmethod
    def _event_target_storage(event: Event) -> str:
        target_item = FlowpanEventNotify._event_target_item(event)
        return str(FlowpanEventNotify._item_value(target_item, "storage") or "").strip()

    @staticmethod
    def _event_target_path(event: Event) -> str:
        target_item = FlowpanEventNotify._event_target_item(event)
        return str(FlowpanEventNotify._item_value(target_item, "path") or "").strip()

    @staticmethod
    def _parent_path(value: Any) -> Optional[str]:
        if not isinstance(value, str) or not value.startswith("/") or any(
            char in value for char in ("\\", "\x00", "\r", "\n")
        ):
            return None
        parts = value.removesuffix("/")[1:].split("/")
        if len(parts) < 2 or any(part in {"", ".", ".."} for part in parts):
            return None
        parent = "/" + "/".join(parts[:-1])
        return parent if len(parent.encode("utf-8")) <= 4096 else None

    @staticmethod
    def _merge_parent_paths(
        current: Optional[Tuple[str, ...]], added: Optional[Tuple[str, ...]]
    ) -> Optional[Tuple[str, ...]]:
        if current is None or added is None:
            return None
        paths = tuple(dict.fromkeys((*current, *added)))
        return paths if len(paths) <= NOTIFICATION_MAX_PARENT_PATHS else None

    def _event_parent_paths(
        self, event: Event, target_storage: str
    ) -> Optional[Tuple[str, ...]]:
        # A Flowpan notification URL binds one storage source.
        if self._target_storages != {target_storage.casefold()} or target_storage.casefold() == "local":
            return None
        transfer = self._event_transfer_info(event)
        target = self._event_target_item(event)
        target_kind = self._item_value(target, "type")
        if target_kind not in {"file", "dir"}:
            return None
        target_path = self._item_value(target, "path")
        output_paths = self._item_value(transfer, "file_list_new")
        file_count = self._item_value(transfer, "file_count") or 0
        if output_paths is None:
            output_paths = []
        if not isinstance(output_paths, (list, tuple)) or not isinstance(file_count, int):
            return None
        if file_count > max(len(output_paths), 1):
            return None
        # The directory item covers an entire directory transfer. The list of
        # outputs can also include files written elsewhere in the same event.
        paths = ()
        for output in (target_path, *output_paths):
            parent = self._parent_path(output)
            paths = self._merge_parent_paths(paths, (parent,) if parent else None)
            if paths is None:
                return None
        mode = self._item_value(transfer, "transfer_type")
        if mode not in ("copy", "link", "softlink"):
            source = self._item_value(transfer, "fileitem")
            # A completion can aggregate several moves but only describes the
            # last source item. Source-side changes are irrelevant for local input.
            if self._item_value(source, "storage") != "local":
                return None
        return paths

    @staticmethod
    def _event_transfer_info(event: Event) -> Any:
        data = event.event_data if event else None
        return FlowpanEventNotify._item_value(data, "transferinfo")

    @staticmethod
    def _event_target_item(event: Event) -> Any:
        transfer_info = FlowpanEventNotify._event_transfer_info(event)
        if isinstance(transfer_info, dict):
            return transfer_info.get("target_item") or transfer_info.get("target_diritem")
        return getattr(transfer_info, "target_item", None) or getattr(transfer_info, "target_diritem", None)

    @staticmethod
    def _item_value(item: Any, key: str) -> Any:
        if isinstance(item, dict):
            return item.get(key)
        return getattr(item, key, None)

    @staticmethod
    def _parse_target_storages(raw: Any) -> Set[str]:
        values = str(raw or "").replace("，", ",").split(",")
        return {value.strip().casefold() for value in values if value.strip()}

    def _mp_storage_conf(self) -> Dict[str, Any]:
        """
        MoviePilot 存储卡片用 config 是否为空判断是否已配置。
        这里不重复保存密钥，只写入非敏感桥接元数据。
        """
        return {
            "enabled": True,
            "driver": "flowpan_115_bridge",
            "display_name": self._storage_name,
            "flowpan_url": self._flowpan_url,
            "storage_backend": self._storage_backend,
            "part_size_mb": self._storage_part_size_mb,
            "plugin_version": self.plugin_version,
        }

    @staticmethod
    def _normalize_storage_backend(value: Any) -> str:
        value = str(value or DEFAULT_STORAGE_BACKEND).strip().lower()
        return "open" if value == "open" else "cookie"

    @staticmethod
    def _bounded_int(raw: Any, default: int, minimum: int, maximum: int) -> int:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            value = default
        return max(minimum, min(maximum, value))
