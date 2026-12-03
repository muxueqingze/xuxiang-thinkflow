# ThinkFlow 0.11.0

## 本地插件

CLI、Desktop 和 Python SDK 可以从同一个目录加载工具和技能。插件作者提供 `thinkflow-plugin.json`，用户通过 `interfaces.plugins` 或桌面「设置 → 工具 → 配置本地插件」启用。默认插件列表为空。工具首次调用时才启动进程，沿用现有的权限设置和执行回执。[插件指南与可运行示例](https://github.com/muxueqingze/xuxiang-thinkflow/blob/v0.11.0/docs/plugins.md)

## 会话和模型

- 长会话切换 Anthropic 兼容端点、模型或配置档时，签名思考块与加密块只回传到原来源。新生成的摘要保留可见正文与工具信息。旧版已经生成的纯文本摘要保留原文。
- DeepSeek V4.1 兼容网关在正文里返回完整英文 DSML 调用批次时，ThinkFlow 可以用本轮已声明的原生工具执行。真实原生调用优先，工具参数、Markdown 示例和后续说明保留原文。模型只在思考里列出调用就声称完成时，框架会继续未完成的任务。
- 网关模型名支持大小写和命名空间。CLI 和 Desktop 使用一致的思考档位，官方端点与第三方网关各自使用适用的请求字段。感谢 @x1051445024 提供长程现场样例、修复及回归用例。[#13](https://github.com/muxueqingze/xuxiang-thinkflow/pull/13) · [#14](https://github.com/muxueqingze/xuxiang-thinkflow/pull/14) · [#15](https://github.com/muxueqingze/xuxiang-thinkflow/pull/15)
- 原生工具目录按实际可用性生成。SDK 工具的 `pass_call_id` 声明和 CLI 配置查询中的 `require_final_response` 均与运行时一致。

## 安装与升级

- CLI 使用 `npm install -g xuxiang-agent@latest` 安装或升级，再用 `thinkflow --version` 确认版本。固定安装本版可用 `npm install -g xuxiang-agent@0.11.0`。
- Windows x64 用户可运行[当前用户安装程序](https://github.com/muxueqingze/xuxiang-thinkflow/releases/download/v0.11.0/ThinkFlow-0.11.0-Windows-x64-Setup.exe)，或完整解压[便携 ZIP](https://github.com/muxueqingze/xuxiang-thinkflow/releases/download/v0.11.0/ThinkFlow-0.11.0-Windows-x64.zip) 后启动 ThinkFlow.exe。两种桌面包均自带运行时。[SHA-256 校验值](https://github.com/muxueqingze/xuxiang-thinkflow/releases/download/v0.11.0/SHA256SUMS.txt)
