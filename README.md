# MoviePilot-Plugins

Flowpan 的 MoviePilot 插件源。

## 插件列表

- [Flowpan 存储 V3](./plugins.v3/flowpaneventnotify) 支持 115、移动云盘和接入 Flowpan 外部存储 API 的插件网盘。多个账号可以同时挂载到 MoviePilot，分别配置权限。
- [Flowpan事件通知 V2](./plugins.v2/flowpaneventnotify)：已停止维护，保留历史版本供旧版 MoviePilot 使用。

## 插件源地址

```text
https://github.com/yyllaa/MoviePilot-Plugins
```

在 MoviePilot V3 的插件市场刷新仓库后，更新「Flowpan 存储」。原「Flowpan 115 存储」沿用同一插件 ID 和配置。市场读取 V3 索引和 GitHub Release 安装包。发布时先上传同版本 ZIP，再更新市场索引。

## 在 MoviePilot 中添加账号

1. 在 Flowpan 启用对应网盘账号的外部存储 API，选择需要开放的文件操作并保存。复制该账号的调用地址和 Token。
2. 在 MoviePilot 启用插件。已有的 115 主号可以沿用项目地址、外部 Token 和自动、Cookie 或 OpenAPI 链路。
3. 其他账号在下方填写一行「MP 存储名称」「调用地址」「外部 API Token」。每个账号使用独立名称。只接移动或插件网盘时，可留空上方的 115 主号 Token。
4. 保存后重新打开表单即可继续添加账号。插件详情页可以对各账号单独测试连接和清理目录缓存。清空一行全部字段并保存可解除该行绑定。

调用地址可以填写完整地址，如 `http://flowpan:8080/api/v1/storage/139/<账号ID>/`。如果已填写项目地址，也可使用以下相对路径。

| 存储 | 调用地址 |
| --- | --- |
| 115 主号 | `/api/v1/storage/115/auto/`、`/api/v1/storage/115/cookie/` 或 `/api/v1/storage/115/open/` |
| 移动云盘 | `/api/v1/storage/139/<账号ID>/` |
| 插件网盘 | `/api/v1/storage/plugins/<提供方ID>/<账号ID>/` |

## 启用 MP 智能助手的分段操作

将 Flowpan 升级到支持选集预览和整理工具的版本。在 MP 的「Flowpan 存储」中启用「为 MP 智能助手提供 Flowpan 资源和整理工具」（默认开启）。插件通过 `get_agent_tools()` 向 MP 管理员提供各阶段工具，可单独查询，也可以连续执行。单账号自动选用，多账号可设置「资源和整理工具默认存储」，或在对话中指定 MP 存储名称。

**可选的 MP 原生技能**会引导助手在诊断、选集、执行和结果核对之间衔接。将本仓库的 `skills/flowpan-media` 整个目录复制到 MP 配置目录的 `agent/skills/` 下，确认文件位于 `<CONFIG_PATH>/agent/skills/flowpan-media/SKILL.md`。下一轮对话 MP 会扫描该目录，可让助手加载 `flowpan-media`。仅安装存储插件时也能直接调用上述工具。[查看技能文件](./skills/flowpan-media/SKILL.md)

升级至 3.6.0 后，在 Flowpan 对应网盘账号的外部 API 中按需勾选新增权限并保存，旧 Token 也可沿用。手动安装过技能的用户可同步更新上面的技能文件至第 2 版。

| 操作 | 所需权限 |
| --- | --- |
| 列出资源来源、搜索候选 | 资源搜索 `resources` |
| 预览 115 选集、提交转存、查询转存进度 | 资源转存 `resource_transfer` |
| 允许本次转存新增积分支出 | 积分解锁 `resource_points`，另需用户授权本次额度 |
| 列出失败记录和原因 | 整理失败诊断 `organize_read` |
| 重试失败记录、查询进度 | 重试失败整理 `organize_retry` |
| 清理失败记录，保留网盘文件 | 删除失败记录 `organize_delete` |
| 查询已完成的整理记录 | `organize_history` |
| 清除旧记录并重新整理同一文件、查询进度 | `organize_reorganize` |
| 仅清理已完成记录，保留网盘文件 | `organize_delete_completed` |

## 搜索、选集和转存

例如对 MP 智能助手说「用 115 搜这部剧，只看第一季第 3、5 集能不能补，先别转存」。确认候选后可以接着说「就补这两集，完成后告诉我结果」。

在 Flowpan 启用所需的资源插件。「资源来源」默认填 `all`，搜索时自动使用 Flowpan 已启用的来源。填写单个资源插件 ID 可限定搜索范围。已有的 `re0` 和 `resource-dian-openapi` 配置继续生效。普通搜索直接返回来源列表 `sources`。按名称选来源时可用 `flowpan_resource_search(list_providers=true)` 只列出来源，再将对应的 `id` 填入 `provider` 搜索。若旧版 Flowpan 不支持自动发现，默认搜索会兼容查询 RE0 和癫影。指定来源时始终只查该来源。

1. 用 `flowpan_storage_usage(action="list")` 核对目标网盘 `target_provider`，用对应的 MP 存储名称 `name` 填写 `storage`。在 Flowpan 为该账号配置转存目录。
2. 用 `flowpan_resource_search` 按片名、年份或 TMDB 编号和类型搜索，取得候选的 `selection_id`。仅搜索到某一季仍可能包含整包。
3. 精确补集仅支持 115 分享。用 `flowpan_resource_episodes` 传原存储、选片编号和正季季号 `season`，每次预览一季，跳过第 0 季特别篇。传入 `episodes=[3,5]` 可按指定集或 MP 已核实的缺集筛选。省略 `episodes` 时按 Flowpan 媒体库已核实的缺集筛选。预览阶段只查范围，提交时才按需解锁并核对分享文件。
4. 预览结果中，`episodes` 是选中集号，`owned_episodes` 是已有集号，`unmatched_episodes` 是未匹配集号。`verified=false` 表示实际文件仍待核验。用户只要求查看时，到此结束。用户要求补集时，只有 `status=ready` 且 `can_submit=true` 才能用**预览返回的编号**提交。预览失败或无可补集时停止，避免误转整包。
5. 用 `flowpan_resource_submit` 提交原存储和单个选片编号。整片转存可直接选用搜索结果中 `can_submit=true` 的免费或已解锁项。编号有效期 10 分钟。不可提交的候选会标明 `blocked_reason`。
6. 用 `flowpan_resource_status` 按原存储和提交的编号核对转存与整理进度。进行中或状态未知时继续查原任务。分享失效时换选其他资源，目标无效时核对账号和目录后重新搜索。

默认积分上限 `max_points=0`。只有 `requires_points=true` 的候选需要新增积分。`points` 是本次报价，`list_points` 是标价。付费需在 Flowpan 为对应账号的外部 API 开启积分解锁（`resource_points`）权限，重新搜索确认 `points_authorized=true`，并由用户明确授权该选片的单次积分上限。用户已明确同意当前单条选片的报价时，直接以该报价作为上限。仅在提交该选片时传入 `max_points`。Flowpan 在解锁前核对报价，来源实际扣费以来源回执为准。癫影 OpenAPI 1.3.15 起支持核价时跳过搜索缓存。

收到 `points_required` 时请核对该账号的积分权限。调整授权或转存目录后，用 `refresh=true` 立即重新搜索一次。旧版 Flowpan 仅支持免费或已解锁项，需升级主程序才能授权付费。`points_limit_required` 表示缺少本次授权额度或额度低于报价。收到 `unlock_unverified` 时先到资源来源核对解锁和实际扣费记录，避免重复扣费。

## 查询和处理整理记录

批量处理时先收齐指定范围内各页的记录编号，按原存储传入字符串列表 `record_ids`，每批最多 30 条。不同账号可并行处理，同一账号按批次排队。

### 失败、待识别和异常中断

可先问「查一下移动盘最近整理失败的文件和原因」，再根据结果说「把刚才识别错的那条按正确片名重新整理」或「清掉刚才这几条失败记录，保留文件」。

1. `flowpan_organize_failures` 按存储分页查看记录。根据文件名、状态和原因确定范围。
2. 重试时，将 `can_retry=true` 的记录编号交给 `flowpan_organize_retry`。仅单条 `recognition_actionable=true` 的记录可用 `recognition_name` 指定核实过的片名和季集号。
3. 重试返回 `submitted` 表示已提交，用 `flowpan_organize_status` 按原存储和 `task_id` 查询至 `done=true`，逐项核对结果。`outcome=moved` 表示已整理落位，包含在原目录改名。回执中断时先查原任务，避免重复提交。
4. 需要清理记录时，直接将 `can_delete=true` 的记录编号交给 `flowpan_organize_delete`，逐项核对 `deleted`。此操作仅清除整理记录，网盘文件会保留。

### 已完成的整理记录

用 `flowpan_organize_completed` 按原存储查询已移动或已跳过的记录。已知片名时先传 `query`（最多 120 字）缩小范围，翻页时沿用同一存储和片名，再结合原名、整理后的文件名和季集号定位文件。

- 「删掉这条记录再重新整理」需要保留原记录编号。对 `can_reorganize=true` 的记录直接调用一次 `flowpan_organize_reorganize`，由 Flowpan 一并处理清记录和重新整理。用 `flowpan_organize_status` 查询同一存储下的 `task_id`，逐项核对 `record_deleted`（旧记录是否已清除）及 `outcome`（文件处理结果）。
- 「只清掉已完成记录」对 `can_delete=true` 的记录使用 `flowpan_organize_delete_completed`，核对 `deleted`。网盘文件保留原位。

## 上传和定向索引

MoviePilot 通过 SDK 直接读写文件。支持批次的 Flowpan 会把同一账号连续写入的目录变化合并处理，上传结束并经过空闲期后统一触发定向索引。插件详情页的「批次回执」显示最近一次提交、失败数量、索引和媒体库进度。旧版 115 宿主沿用上传活动上报。

115 上传使用原有断点目录。移动云盘断点保存在 MoviePilot 配置目录的 `plugins/flowpan-storage/checkpoints` 下。插件网盘的搜索、上传、复制和移动取决于网盘实现及账号授权，读取目录时按需翻页。

MoviePilot 智能助手可用 `flowpan_storage_usage(action="list")` 查询已连接的存储。多个账号时，通过 `storage` 指定 MP 存储名称。用 `action="capabilities"` 查询该账号开放的操作。批次状态可用 `flowpan_storage_usage(action="batch_status", storage="移动", batch_id="…")` 查询，省略批次编号时读取该连接的最近一批，重启后仍可查看。
