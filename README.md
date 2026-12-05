# MoviePilot-Plugins

Flowpan 的 MoviePilot 插件源。

## 插件列表

- [Flowpan事件通知 V3](./plugins.v3/flowpaneventnotify)：聚合115转移完成事件并通知 Flowpan 刷新数据索引和内建媒体库，支持 Cookie/OpenAPI 链路选择。
- [Flowpan事件通知 V2](./plugins.v2/flowpaneventnotify)：保留旧版 MoviePilot 兼容实现。

## 插件源地址

```text
https://github.com/yyllaa/MoviePilot-Plugins
```

在 MoviePilot 插件市场刷新仓库后，直接更新「Flowpan事件通知」。市场按 MoviePilot 版本读取对应索引和 GitHub Release 安装包。发布时先上传同版本 ZIP，再更新市场索引。

## 配置 Flowpan 通知

1. 在 Flowpan 的媒体通知设置里绑定网盘，复制「通知令牌」。
2. 在 MoviePilot 插件里填写可访问的「Flowpan 项目地址」和「事件通知密钥」。例如项目部署在 `http://flowpan:8080`，地址就填 `http://flowpan:8080`，密钥填第一步复制的令牌。旧版已保存的完整通知地址也可以继续使用。
3. 如果使用 MoviePilot 的 115 网盘功能，开启存储桥并选择 Cookie 或 OpenAPI。存储桥默认复用项目地址，独立部署时可单独填写「Flowpan 存储桥地址」。

Flowpan 根据已绑定的网盘处理通知。MoviePilot 转移完成后提交变更，Flowpan 更新该网盘的数据索引，再同步内建媒体库。
