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

## 上传和定向索引

MoviePilot 通过 SDK 直接读写文件。支持批次的 Flowpan 会把同一账号连续写入的目录变化合并处理，上传结束并经过空闲期后统一触发定向索引。插件详情页的「批次回执」显示最近一次提交、失败数量、索引和媒体库进度。旧版 115 宿主沿用上传活动上报。

115 上传使用原有断点目录。移动云盘断点保存在 MoviePilot 配置目录的 `plugins/flowpan-storage/checkpoints` 下。插件网盘的搜索、上传、复制和移动取决于网盘实现及账号授权，读取目录时按需翻页。

MoviePilot 智能助手可用 `flowpan_storage_usage(action="list")` 查询已连接的存储。多个账号时，通过 `storage` 指定 MP 存储名称。用 `action="capabilities"` 查询该账号开放的操作。批次状态可用 `flowpan_storage_usage(action="batch_status", storage="移动", batch_id="…")` 查询，省略批次编号时读取该连接的最近一批，重启后仍可查看。
