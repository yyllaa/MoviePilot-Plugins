# MoviePilot-Plugins

Flowpan 的 MoviePilot 插件源。

## 插件列表

- [Flowpan 115 存储 V3](./plugins.v3/flowpaneventnotify)：通过 Flowpan 外部 115 API SDK 接入网盘，支持浏览、搜索、整理、分片上传、断点续传和智能助手。
- [Flowpan事件通知 V2](./plugins.v2/flowpaneventnotify)：已停止维护，保留历史版本供旧版 MoviePilot 使用。

## 插件源地址

```text
https://github.com/yyllaa/MoviePilot-Plugins
```

在 MoviePilot V3 的插件市场刷新仓库后，直接更新「Flowpan 115 存储」。市场读取 V3 索引和 GitHub Release 安装包。发布时先上传同版本 ZIP，再更新市场索引。

## 配置 Flowpan 115 SDK

1. 在 Flowpan 的 115 账号设置中启用外部 API，生成当前账号的独立 Token，并保存。
2. 在 MoviePilot 插件中填写 Flowpan 项目地址，例如 `http://flowpan:8080`，再填写这个账号对应的外部 API Token。
3. 选择 `自动`、`Cookie` 或 `OpenAPI` 链路，保存插件后在存储管理中测试连接。

插件直接通过 Flowpan 外部 115 API SDK 读取和写入文件，不再依赖事件通知、同步命令或通知密钥。
