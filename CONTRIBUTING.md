# 参与 ThinkFlow

[English](CONTRIBUTING.en.md)

ThinkFlow 的 `main` 维护一套精简、可扩展的通用框架。可预测的操作连续执行，独立查询合批反馈，模型只接收当前任务所需的信息。

## 贡献范围

**额外功能请独立维护，不要向 `main` 提 PR。** 专用工具、单个服务的集成、个人交互偏好和项目工作流都属于扩展，即使默认关闭也一样。

- **扩展功能**　先看[现有配置](docs/configuration.md#直接修改配置)。工具和技能可以打包成[本地插件](docs/plugins.md)。[SDK 宿主](docs/configuration.md#嵌入核心)可用 `ToolRegistry.register` 注册工具。定制客户端请在自己的项目或 fork 中维护。
- **改进框架**　欢迎直接提 PR 修复现有行为、消除重复实现、改进通用执行效率，或补充文档、回归测试和可复现的任务样本。
- **缺少扩展接口**　先在[框架改进 Issue](https://github.com/muxueqingze/xuxiang-thinkflow/issues/new?template=feature_request.yml)说明去掉具体业务后仍存在的接口限制。若确需改动核心，PR 只包含最小通用接口、说明和测试，具体功能留在扩展里。

例如，检查语言包缺失键的 [`locale_diff`](docs/plugins.md#一个能用的插件) 是独立插件。如果插件执行失败却收到成功回执，可以单独提 PR 修复框架的回执逻辑。

## 其他反馈

| 你想做什么 | 入口与需要的信息 |
|---|---|
| 报告问题 | [问题反馈](https://github.com/muxueqingze/xuxiang-thinkflow/issues/new?template=bug_report.yml)：版本、运行环境、实际与预期结果，能复现的步骤 |
| 询问安装、配置或用法 | 先看[使用说明](README.md)与[配置指南](docs/configuration.md)，仍有疑问可发[使用提问](https://github.com/muxueqingze/xuxiang-thinkflow/issues/new?template=question.yml) |
| 报告可利用漏洞或密钥泄露 | 使用[私密漏洞报告](https://github.com/muxueqingze/xuxiang-thinkflow/security/advisories/new)，范围见[安全策略](SECURITY.md) |

中文或英文均可。提交前搜一下现有[问题与PR](https://github.com/muxueqingze/xuxiang-thinkflow/issues)，相关补充留在同一讨论里。公开日志只放与问题有关的片段，去掉密钥和个人会话内容。没有合适表单时也可以直接创建空白Issue。

## 从哪里开始改

[代码地图](docs/代码地图.md)按任务指向实现；[项目约定](AGENTS.md)说明工作方式。只读本次涉及的模块与资料。

| 贡献方向 | 实现与说明入口 |
|---|---|
| 工具调用、现有模型协议兼容性、执行效率 | [AgentLoop](src/agent_loop.py)、[工具注册表](src/tool_registry.py)、[协议](PROTOCOL.md) |
| 上下文、压缩、会话与恢复 | [ConversationContext](src/conversation.py)、[SessionStore](src/session.py)、[配置与SDK](docs/configuration.md) |
| CLI与桌面交互 | [CLI指南](docs/cli-interaction.md)、[桌面开发](desktop/README.md)；共享视觉入口是[styles.css](desktop/renderer/styles.css) |
| 任务质量与效率对照 | [现有评测入口](bench/efficiency_20261011/README.md)；先核对产物，再比较完整任务的请求与用量 |

已明确范围、欢迎协助的问题会标记为 [help wanted](https://github.com/muxueqingze/xuxiang-thinkflow/labels/help%20wanted)。[good first issue](https://github.com/muxueqingze/xuxiang-thinkflow/labels/good%20first%20issue)用于入口、范围和预期结果都已写清的小任务。

## 开发与验证

从自己的fork或本仓库获取代码后，在仓库根目录使用Python 3.12+安装：

```bash
python -m pip install -e .
python run.py --help
```

可以使用已有的项目虚拟环境。只运行帮助、配置命令和本地回归不需要模型key；实际模型任务按[配置指南](docs/configuration.md)设置。

桌面源码开发需要Node.js **22.12+**，启动、隔离开发数据与现有交互脚本统一见[桌面开发入口](desktop/README.md)。桌面安装包的构建依赖见[开发与构建](docs/desktop.md#开发与构建)，普通贡献无需先打安装包。

按修改的行为选择验证，PR记录实际命令和结果：

| 修改范围 | 验证入口 |
|---|---|
| Python局部行为 | 选择对应测试，例如 `python -m unittest discover -s tests -p test_workspace_search.py` |
| 核心执行、协议或会话链路 | 复现原问题并覆盖直接影响；集中回归入口为 `python tests/run_all.py` |
| 桌面接口 | `npm --prefix desktop test` |
| 可见交互 | 使用[已有Electron脚本](desktop/README.md)，并附对应操作路径、截图或短录屏 |
| 文档或表单 | 核对链接、命令、字段和实际行为 |

现有CI在Windows上使用Python 3.12和Node 22，执行Python回归与桌面接口测试。首次外部贡献的CI可能显示等待批准，由维护者处理。付费模型评测单独运行，普通PR不要求提供key或重跑全部基准。效率结论注明模型、版本、任务、验证结果与完整用量，保留失败尝试的成本。

实验使用项目`temp/`中的专属目录，结束后清理本轮进程和不再复用的输出；可复现脚本与必要证据归入对应测试或文档位置。

## 提交与审查

维护者直接在 `main` 开发和发布。符合[贡献范围](#贡献范围)的改动可从自己的 fork 向 `main` 提 PR，无需申请写入权限。

1. 一个 PR 解决一个框架问题。复用现有执行、回执和持久化链，避免重复封装、专用开关和并行实现。
2. 涉及工具协议、默认行为、SDK 或会话格式的大改动，建议先在 Issue 里讨论影响。
3. 用自己的 Git 身份提交。按 [PR 模板](.github/pull_request_template.md)说明行为变化、原因和实测结果。
4. 维护者结合 CI、代码和产物审查。补充改动请更新原 PR。版本、发布说明和分发由维护者统一处理。

提交人应能解释实现及其影响，验证写实际结果。默认指引仍可被用户替换，框架协议和执行事实由原有代码链维护。

## 来源与署名

贡献按项目的[MIT许可证](LICENSE)分发，保留贡献者署名。引用第三方代码、素材或新增依赖时，说明来源并保留相应许可证与署名。当前不要求额外CLA或DCO签署流程，也不回改已有提交的作者。

PR 和 Git 提交保留完整贡献历史，共同实现可用 `Co-authored-by` 署名。[待发布记录](docs/unreleased.md)只写用户或 SDK 使用者需要知道的变化，同一功能可合并说明，并注明贡献者和相关 PR。发布时把摘要移入该版本的 Release，附完整变更链接。复现、设计和测试样本按实际贡献致谢。
