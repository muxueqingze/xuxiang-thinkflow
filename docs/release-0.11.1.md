# ThinkFlow 0.11.1

## 修复

- DeepSeek 网关在正文或推理中引用工具协议时，会保留示例原文。示例闭合后的合法工具调用仍能在同一轮执行。恢复会话时，工具调用按该会话已保存的回执去重。
- 切换命名端点时使用目标端点的凭据。模型名可以包含 `/` 或 `:`，工具名单可以用 `[]` 清除继承项。配置示例补充了推理强度和可选的缓存分组。
- 相对工作目录统一解析，源码版的 Python 工具沿用运行 ThinkFlow 的解释器。CLI 能原样显示工具输出中的方括号。
- 网页读取达到上限时停止并标明截断，图片输出按实际工作区路径检查，命令结束时分别处理进程退出与输出管道关闭。

感谢 @x1051445024 提供修复和回归用例。[#16](https://github.com/muxueqingze/xuxiang-thinkflow/pull/16) · [#17](https://github.com/muxueqingze/xuxiang-thinkflow/pull/17)

## 安装与升级

- CLI 运行 `npm install -g xuxiang-agent`，然后运行 `thinkflow --version`，应显示 `0.11.1`。固定版本可用 `npm install -g xuxiang-agent@0.11.1`。
- Windows x64 用户可运行[当前用户安装程序](https://github.com/muxueqingze/xuxiang-thinkflow/releases/download/v0.11.1/ThinkFlow-0.11.1-Windows-x64-Setup.exe)，或完整解压[便携 ZIP](https://github.com/muxueqingze/xuxiang-thinkflow/releases/download/v0.11.1/ThinkFlow-0.11.1-Windows-x64.zip) 后启动 ThinkFlow.exe。两种桌面包均自带运行时。[SHA-256 校验值](https://github.com/muxueqingze/xuxiang-thinkflow/releases/download/v0.11.1/SHA256SUMS.txt)
