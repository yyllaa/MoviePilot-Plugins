"""Preview the exact episodes in a Flowpan resource selection before submission."""

from typing import Annotated, Optional, Type

from pydantic import BaseModel, Field, field_validator

from app.agent.tools.base import MoviePilotTool

from .agent_tools import FlowpanResourceSelectionInput, _resource_action, _tool_tags


class FlowpanResourceEpisodesInput(FlowpanResourceSelectionInput):
    season: int = Field(ge=1, le=999, strict=True, description="要筛选的正季季号，每次只选一季")
    episodes: Optional[list[Annotated[int, Field(ge=1, le=9999, strict=True)]]] = Field(
        default=None, min_length=1, max_length=1000,
        description="用户指定或 MP 查库确认缺少的集号。省略时仅按 Flowpan 已核实的缺集筛选",
    )

    @field_validator("episodes")
    @classmethod
    def reject_explicit_null(cls, value):
        if value is None:
            raise ValueError("请省略 episodes 或提供明确集号")
        return value


class FlowpanResourceEpisodesTool(MoviePilotTool):
    name: str = "flowpan_resource_episodes"
    tags: list[str] = _tool_tags("Read", "Resource", "Media", "Admin")
    require_admin: bool = True
    args_schema: Type[BaseModel] = FlowpanResourceEpisodesInput
    description: str = (
        "只预览 115 分享的选集范围，不解锁、不扣积分、不转存。用 flowpan_resource_search 的原 storage 和 selection_id。"
        "整季或合集只补指定集时，按正季分别传 season 和 episodes；省略 episodes 时按 Flowpan 媒体库确认的缺集筛选。"
        "owned_episodes 已有，unmatched_episodes 未匹配。verified=false 表示范围已限定，实际分享待提交时逐集核验。"
        "仅 status=ready 且 can_submit=true 可用返回的 selection_id 交给 flowpan_resource_submit，积分另按用户授权。"
        "只要求查看就停在预览。无法选集时保留条件换来源，勿回退整包。"
    )

    def get_tool_message(self, **kwargs) -> str:
        return "核对 Flowpan 选集范围"

    async def run(self, **kwargs) -> str:
        return await _resource_action("episodes", kwargs)
