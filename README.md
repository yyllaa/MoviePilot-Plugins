# MoviePilot-Plugins

Flowpan 的 MoviePilot 插件源。

## 插件列表

- [Flowpan事件通知 V3](./plugins.v3/flowpaneventnotify)：聚合115转移完成事件并通知 Flowpan 刷新数据索引和内建媒体库，支持 Cookie/OpenAPI 链路选择。
- [Flowpan事件通知 V2](./plugins.v2/flowpaneventnotify)：保留旧版 MoviePilot 兼容实现。

## 插件源地址

```text
https://github.com/yyllaa/MoviePilot-Plugins
```

## 配置 Flowpan 通知

1. 在 Flowpan 的媒体通知设置里绑定网盘，复制该网盘的 MoviePilot 通知地址和事件通知密钥。
2. 在 MoviePilot 插件里填写「Flowpan 媒体库通知地址」和「事件通知密钥」。从旧版升级时，请在新的通知地址字段填入完整地址，保留其中的 `source_id` 参数。
3. 如果使用 MoviePilot 的 Flowpan 网盘功能，同时配置「Flowpan 存储桥地址」及对应的存储桥设置。
