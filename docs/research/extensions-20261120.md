# 从 Pi 的近期维护看 ThinkFlow 的扩展边界

审查基线为 ThinkFlow `5751f87`（0.10.3）。检查覆盖 CLI 的实际请求、Desktop 的设置持久化及 Python SDK 的工具注册。模型响应使用本地 SSE 夹具，外部工具运行真实子进程。

## 已复现的工程问题

| 场景 | 基线行为 | 本轮处理 |
|---|---|---|
| 当前模型只允许 `read` | 一次请求会求值不在名单上的工具描述 6 次，OpenAI 与 Anthropic 相同 | 先按名称和可用性筛选，再构造实际发送的 schema。相同观察为 0 次 |
| 联网、技能发现关闭，生图没有配置 | `load_tools` 仍宣告这些工具，接受加载后调用报“未启用” | 模型目录只列可用的实现；SDK 替换同名实现可正常开放 |
| SDK 的 `ToolSpec(pass_call_id=True)` | 注册函数的默认参数把声明覆盖为 False，处理器收不到调用 ID | 单一声明生效，旧调用方仍可显式覆盖 |
| 长会话切换 Anthropic 兼容端点、模型或配置档 | 请求下一端点时连同前一来源的签名思考块与加密块一起重放，压缩时还会把块内容写成摘要文字 | 结构化历史只向同一来源重放原块。新生成的摘要跳过这两种块，保留正文与工具信息 |
| 配置 `tool_protocol.require_final_response=false` | 两个宿主运行时均生效，CLI 查询同一键却报错退出 | 有效配置显示与实际运行一致 |
| 跨宿主交付第三方工具 | 命令、工具说明和技能目录需要分别接进宿主，默认文本通道缺少第三方入口 | 一个显式启用的目录注册工具和技能。普通 Python 与 Windows 包内解释器使用相同的脚本目录语义 |

只启用一个插件时，文本模式的首包仍为 0 个原生工具；模型调用一次未知结果的命令，第二包收到真实输出。采用原生按需加载时，首包 8 个 schema，加载后为 9 个，第三包收到输出。两种协议在 CLI 和 Desktop 共八组均通过。数字对应此夹具；复杂任务的实际模型 token 消耗需另行计量。[插件作者指南](../plugins.md)

默认零插件的固定文本任务与 0.10.3 在同一工作目录做了逐字节对照。OpenAI 和 Anthropic 两种模式各两次请求，首轮与后续请求体均一致。Windows 冻结后端实测了插件脚本导入同目录模块、中文输入输出和参数，Electron 设置保存的两个插件目录在重启后成功加载。

历史兼容通过合成签名块和实际请求构造验证。同来源保留原签名及块顺序，缺少来源的旧快照保留可见正文与成对的工具调用／结果。旧版已压成纯文本的摘要没有块边界，保留原文。此次未调用真实 Anthropic 网关。

## Pi 最近六次正式发布

日期使用 GitHub 发布日（UTC）。Pi 仓库同时维护模型 SDK、agent loop、TUI 和 coding agent，单个组件的改动不等于给 CLI 新增一项默认功能。

| 版本 | 与 harness 有关的实际变更 |
|---|---|
| [1.5.2 · 11-10](https://github.com/earendil-works/pi/releases/tag/v1.5.2) | 会话原目录已移动时可继续、分支或取消。修正导入失败留下重复会话；CLI 与扩展切换会话走同一选择。 |
| [1.5.1 · 11-09](https://github.com/earendil-works/pi/releases/tag/v1.5.1) | `read` 按需流式取行、`grep` 直接使用 ripgrep 上下文；修正 RPC 退出时清理。模型 SDK 的 Anthropic 消息线程与 CLI 的闲置缓存保温是两个不同机制。 |
| [1.5.0 · 11-02](https://github.com/earendil-works/pi/releases/tag/v1.5.0) | 模型 SDK 增量解析工具参数；TUI 缓存 Markdown 与工具行渲染。schema 验证切换也改变了部分扩展的运行时语义。 |
| [1.4.0 · 10-21](https://github.com/earendil-works/pi/releases/tag/v1.4.0) | 调整压缩摘要的输出预算；Code Mode 为 worker 排队并在真正退出后释放名额。 |
| [1.3.0 · 10-15](https://github.com/earendil-works/pi/releases/tag/v1.3.0) | 恢复会话时恢复活跃工具；模型 SDK 区分同模型续传和切换模型的历史推理块。 |
| [1.2.0 · 10-12](https://github.com/earendil-works/pi/releases/tag/v1.2.0) | 用户输入和扩展触发的模型轮次共用启动钩子；设置、模型、主题等有可供编辑器使用的 schema。 |

Pi 的工具、命令、UI 和会话事件有正式的扩展接口。OpenCode 2 则显式区分 server、TUI 与 GUI 插件。两者的接口数量建立在各自已有的宿主生命周期上。对 ThinkFlow，当前最有价值的共用边界是工具的声明、调用、授权、取消和回执。新增一种宿主钩子之前，应能指出一个实际扩展需要它，以及它在恢复、失败和取消时的行为。[Pi 扩展 API](https://github.com/earendil-works/pi/blob/b4afdddf44e059c67ccf5097e5317d913521b470/packages/coding-agent/src/core/extensions/types.ts) · [OpenCode 插件](https://opencode.ai/docs/build/plugins) · [OpenCode v1/v2 迁移](https://opencode.ai/docs/build/plugins/migrate-v1/)

## 后续优先级

1. **让按需激活的工具追加到队尾。** 本地逐一激活 12 个可选原生工具。初始集合有 8 项，启用 `grep`、`glob` 或 `list_files` 时两种协议都只保住前 2 项的位置。快照恢复与激活后的顺序一致。下一步比较连续两次激活、写入回退和恢复时的序列，验证追加顺序能否保住已有定义，再对同一任务测供应商缓存用量、API 次数和产物质量。
2. **用外部项目维护一个真实插件。** 作者应能独立发布和升级目录包，在两个宿主中安装、查看、禁用和恢复。用这条路径决定是否需要包分发命令或配置补全。插件 API 版本独立于 ThinkFlow 发行版本。
3. **用真实需求决定下一种扩展接口。** 若两个宿主都需要同一类生命周期回调，先固定触发时机、可观察数据和取消语义，再开放该回调。现阶段命令型插件无需常驻服务、常驻模型提示或后台刷新。
