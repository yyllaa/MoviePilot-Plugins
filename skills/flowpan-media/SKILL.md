---
name: flowpan-media
version: 2
description: >-
  通过 MoviePilot 的 Flowpan 存储插件检查网盘权限，查明并重试整理失败、重新整理已完成的文件或清理记录，
  从网盘资源中按季筛选 115 分享、只补缺集，或排查上传完成后索引和媒体库未更新的问题。
compatibility: MoviePilot V3 管理员，Flowpan 存储插件 3.6.0 及以上，配套 Flowpan 外部 API。
allowed-tools: >-
  flowpan_storage_usage flowpan_organize_failures flowpan_organize_retry flowpan_organize_status
  flowpan_organize_delete flowpan_organize_completed flowpan_organize_reorganize flowpan_organize_delete_completed
  flowpan_resource_search flowpan_resource_episodes flowpan_resource_submit
  flowpan_resource_status moviepilot_api
allowed-api-operations: media.search media.detail media.seasons library.exists
---

# Flowpan 媒体操作

按用户意图从对应阶段开始。只查原因或预览时，给出结果即止。范围和操作已明确就执行，复用已核实的账号、编号和本次授权。只在目标有歧义或缺少必要授权时询问。

账号待定时用 `flowpan_storage_usage(action="list")` 按 `target_provider` 选择网盘，后续 `storage` 始终填该账号的 `name`。用 `action="capabilities"` 核对文件权限和批次支持，`action="usage"` 查容量。权限不足时指出具体账号和所缺权限。

## 查询和处理 Flowpan 整理记录

1. 失败、待识别或中断时用 `flowpan_organize_failures` 查 `error_category`、`reason`。已移动或跳过时用 `flowpan_organize_completed`，已知片名先传 `query` 缩小范围。结合原名、`new_name`、`parent_name`、`group_name` 和 TMDB 编号核对作品。必要时用 `moviepilot_api` 的 `media.search`、`media.detail`、`media.seasons` 校验片名和季集。
2. 翻页时沿用 `storage` 和 `query`，收齐指定范围内的 Flowpan 记录编号，按原存储传字符串列表 `record_ids`，每批最多 30 条。不同账号可并行，同一账号排队。勿混用 MP 自身的整理历史编号。
3. **重试失败**时对 `can_retry=true` 调用 `flowpan_organize_retry`。仅单条 `recognition_actionable=true` 且身份已核实时，传 `recognition_name` 纠正片名和季集。
4. **已完成文件要删记录再重做**时，直接用 `flowpan_organize_reorganize` 一次处理 `can_reorganize=true` 的原记录。保留编号，禁止先调用单独删除工具。无法重整时说明原因，保留记录。
5. **仅清记录**时对 `can_delete=true` 的失败记录用 `flowpan_organize_delete`，已完成记录用 `flowpan_organize_delete_completed`，核对 `deleted`，保留网盘文件。
6. 重试或重整提交后用原存储和 `task_id` 调用 `flowpan_organize_status`。进行中稍后复查原批次，直到 `done=true`。逐项核对 `outcome`，`moved` 表示已整理落位，包含原目录改名。重整另看 `record_deleted` 是否已清旧记录，勿将清记录当作入库成功。

## 从分享中只补指定集或缺集

1. 用 `flowpan_resource_search` 查作品。指定来源时按 `sources` 中的 ID 填 `provider`。优先免费或已解锁的可用候选。精确补集限 115 分享和 115 目标账号。
2. 用 `flowpan_resource_episodes` 传原存储、`selection_id` 和正季 `season`，每次预览一季。例如只补第一季第 3、5 集，传 `season=1`、`episodes=[3,5]`。按 Flowpan 已核实缺集筛选时省略 `episodes`。按 MP 库补集时用 `library.exists` 和分集资料核实已播、已有集，证据不足时停止推算。
3. 排除 `owned_episodes` 和 `unmatched_episodes`。仅在 `status=ready`、`can_submit=true` 且选中集符合要求时提交**预览返回的编号**。`verified=false` 表示实际文件待提交时核验。预览失败、范围不符或没有可补集时，禁止改交整包。
4. 用 `flowpan_resource_submit` 提交，默认 `max_points=0`。需要积分时须有 `points_authorized=true` 和用户对当前候选的明确额度，沿用已同意的报价。扣费未核实时停止重复提交。
5. 用 `flowpan_resource_status` 查原编号，核对实际匹配集、转存和整理结果。分享失效时排除该候选。转存成功但整理失败时，接续查询整理原因，避免重复转存。

## 上传后媒体库未更新

用 `flowpan_storage_usage(action="batch_status")` 查询原存储的 `batch_id`，省略编号仅查最近一批。核对 `data` 中的 `submitted`、`failed`、`index_status`、`library_status` 和 `message`。连续写入期间允许批次合并，稍后复查同一批次。说明卡在哪一步和具体原因，避免重复上传。
