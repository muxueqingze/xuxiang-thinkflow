# 待发布改动

当前发布版本为 [0.10.3](release-0.10.3.md)。

- 开发版新增显式启用的[本地插件包](plugins.md)。同一包可提供工具与技能，供 CLI、Desktop 和 SDK 使用。默认不启用插件。
- 原生工具按实际可用性生成目录和 schema。SDK 工具的调用 ID 设置与配置查询中的 `require_final_response` 均与运行时一致。
- 长会话中的 Anthropic 签名思考块和加密块只向原端点、模型和配置档回放。新生成的压缩摘要跳过这两种块。旧快照保留可见正文与工具配对，旧版已生成的纯文本摘要保留原文。
- 网关上的 `DeepSeek-V4.1-Flash` 及带命名空间的同系列模型可正确识别；CLI 和 Desktop 使用同一档位语义。官方端点使用 `thinking`，第三方 OpenAI 兼容端点使用 `reasoning_effort`。感谢 @x1051445024。[#14](https://github.com/muxueqingze/xuxiang-thinkflow/pull/14)
- 英文 DSML `calls` 封包支持控制标签里的空格和制表符。参数的起止分隔符使用相同的空白写法，参数值保留原文。重复封包后附带的说明也会保留。已有配置的 `enabled + none` 按关闭思考处理。[#15](https://github.com/muxueqingze/xuxiang-thinkflow/pull/15)

- DeepSeek V4.1 的 OpenAI 兼容网关若将完整的标准 DSML 调用批次放进正文，ThinkFlow 可按本轮声明的原生工具执行并回传结果。纯文本协议下，模型仅在思考中列出调用再声称完成时，会要求按既有协议继续。感谢 @x1051445024 的现场样例与复现。[#13](https://github.com/muxueqingze/xuxiang-thinkflow/pull/13)
