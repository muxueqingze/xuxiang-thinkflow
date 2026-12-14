# 续想 ThinkFlow

Language: [中文](README.md) | [English](README.en.md)

[![CI](https://github.com/muxueqingze/xuxiang-thinkflow/actions/workflows/ci.yml/badge.svg)](https://github.com/muxueqingze/xuxiang-thinkflow/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Version](https://img.shields.io/badge/version-0.12.0-blue.svg)](https://github.com/muxueqingze/xuxiang-thinkflow/releases)

> 可预测式工具调用不需要打断模型的推理与思考。

**开发中的 0.13.0-rc.3**　照常交办即可。项目说明里已写明「交接时再填」的文件，续想会在写入前核对阶段。同一会话里可以交替推进多个子项目，各自保留进度。中断后说「继续」，续想会接上原任务和中途修订，核对当前文件与验收回执。见[默认交付检查](docs/configuration.md#默认交付检查)、[万行清册实测](bench/workflows/README.md#万行清册和分阶段写入)和[候选版变化](docs/unreleased.md)。

**0.12.0**　旧会话升级、长任务恢复和文件条件的用法见[版本说明](docs/release-0.12.0.md)。

**长任务**　忘了第几次改过要求时，直接在桌面「执行」中搜原话，或在命令行输入 `/cmds requests --find 关键词`，再用 `/cmds request:2` 查对应操作。压缩后仍可检索早期要求。中断后保留已写入和待核对的回执，宿主可读取[任务停点](docs/configuration.md#恢复中断任务)。[十阶段接力实测](bench/workflows/README.md#十阶段接力与旧要求检索)

**文件操作**　唯一搜索命中可直接局部编辑。同一文件的多处替换能一次提交，任何一处不匹配就保持原文。已有全文版本过期时，续想按权限重读。SDK 宿主可把文件条件绑定到本次任务的写入目标，并用 `agent.last_answer` 验收答复。[用法和扩展](docs/conditional-execution.md)

**安装 0.12.0** [Windows 桌面安装版](https://github.com/muxueqingze/xuxiang-thinkflow/releases/download/v0.12.0/ThinkFlow-0.12.0-Windows-x64-Setup.exe) · [便携 ZIP](https://github.com/muxueqingze/xuxiang-thinkflow/releases/download/v0.12.0/ThinkFlow-0.12.0-Windows-x64.zip) · CLI `npm install -g xuxiang-agent`。桌面自带运行时，npm 只安装 CLI。[SHA-256 校验值](https://github.com/muxueqingze/xuxiang-thinkflow/releases/download/v0.12.0/SHA256SUMS.txt)

日常开发与发布使用 `main`。[待发布改动](docs/unreleased.md) · [参与贡献](https://github.com/muxueqingze/xuxiang-thinkflow/blob/v0.11.0/CONTRIBUTING.md) · [仓库管理](docs/repository-management.md) · [私密漏洞报告](https://github.com/muxueqingze/xuxiang-thinkflow/security/advisories/new)

从 0.11.0 起，CLI、SDK 和 Desktop 可显式启用同一个本地插件包。默认零插件。[编写并启用第一个插件](docs/plugins.md)

续想 ThinkFlow 是一个实验性流式工具调用 agent harness。它验证一个核心判断：并不是所有工具调用都应该成为模型回合边界。

0.10.0 将可预测计划更新接入同一流式链，搜索遵循项目忽略规则；支持运行中补充要求，以及复用现有计划的可选阶段上下文。正常无补充路径的请求正文和次数保持一致。[本轮改动与验证](docs/release-0.10.0.md)

2026-11-10源码恢复流式主执行路线，新增tf-python和独立信息调用整批反馈。Go DS Flash三题各两次，双方均完整交付：ThinkFlow 34请求/178,804token，Pi 48请求/至少459,820token；总token至少减少61.11%，请求减少29.17%。最新实测见[结果报告](docs/efficiency-results-20261110.md)，原因与选型见[方向评估](docs/efficiency-direction-20261109.md)，按任务定位见[代码地图](docs/代码地图.md)。

对于 `read`、`grep`、`web`、`bash` 这类会带来新信息或高风险副作用的工具，续想仍然使用阻塞、确认、反馈路径。对于 `write`、`append`、`mkdir`、`touch`、`copy`、`edit` 这类可预测副作用工具，续想允许模型在连续 streaming 中写出结构化 `tf-*` 命令，由本地状态机、FIFO 队列、执行器和 ledger 接管执行。成功执行只是回执，不必打断模型正在进行的推理。

2026-11-19 的 `main` 源码对照中，ThinkFlow 和 Pi 1.0.1 在两个三阶段维护任务上均通过全部 49 项分阶段验收。使用同一 DS Flash，ThinkFlow 用了 23 次请求、199,166 token，Pi 用了 42 次、493,422 token。两题分别少用 49.3% 和 70.1% 总 token。[逐阶段结果、成本与失败样本](https://github.com/muxueqingze/xuxiang-thinkflow/blob/v0.11.0/docs/research/long-workflows-20261119.md)

## 核心路线

传统 agent 的典型工具链路是：

```text
模型推理
-> 输出 tool_call
-> harness 打断模型
-> 执行工具
-> 带着结果重新调用模型
```

续想把可预测副作用工具改成：

```text
model stream
-> tf-* command parser
-> single-worker FIFO queue
-> executor + security policy
-> command ledger
-> success: keep streaming
-> failure / need_result: interrupt and feed back
```

信息型工具的结果是新的推理输入；可预测副作用工具的成功结果通常只是执行确认。已知需要读几个独立文件时，把read集中在同一次生成里，全部结果一次反馈；修改方案确定后，连续写入并在同次生成末尾执行所需检查。

默认走tf-*文本协议；`--native-tools`或桌面设置可开启原生兼容与扩展工具，`--no-native-tools`可覆盖已有配置。`tf-python`直接通过stdin执行多行代码，适合数据处理和集中检查。首次结果、实际错误和必要reasoning保留；最小信息量体现在选取相关内容、精确去重和避免重复检查。

当前源码的长程上下文将原始用户要求与压缩视图分开保存：当前输入完整保留，旧要求可通过`recall`按范围回取，连续压缩沿用结构化条目，不反复截短上一次摘要。压缩本身不增加模型调用；普通会话也不增加recall提示。两种DS Flash压缩恢复场景的新版产物均通过9项独立复核，旧版分别通过4项、5项；本轮确认的是要求保真收益，详见[实现与真实对照](docs/long-context-20261110.md)。已随0.9系列发布。

工具输出也按会话保存原文：长日志预览保留尾部，取消/超时仍可回取已收到的内容；`recall`支持字面关键词定位，恢复与分支保留独立引用。一次性输出恢复探针由8请求触限改善为3请求正常交付，详见[输出留存与真实验证](docs/output-recall-20261111.md)。普通短结果保持原样，已随0.9系列发布。

`read`现在支持行范围；读取目标函数或配置段后，可直接用`edit`精确修改已读部分，连续编辑会维护版本和观察位置。独立文件继续合批读取，整文件覆盖仍要求完整基线。实现、质量验证与反馈大小见[范围读取与连续编辑](docs/read-ranges-20261111.md)，已随0.9系列发布。

当前源码也开放共享配置与嵌入入口：CLI支持用户/项目分层、字段来源、按项修改和单次`--set`；桌面分类设置及「高级配置」可调整上下文、工具和执行参数；`create_agent`、`load_configuration`等公开入口可直接作为基础设施使用。输入触发预算与近期token预算均可选，按实际待发请求估算，整理不增加模型调用。[配置与SDK用法](docs/configuration.md)

2026-11-11根据Pro源码审查进一步统一运行链：文本及两种原生协议共享精确read去重，切换协议时转换发送视图；独立读取失败保留同批其他结果。CLI/SDK新增工具执行中持久化，扩展命令保存完整输出，冻结附件可按`request:N:input`回取；用量显示真实HTTP尝试与缺失情况。固定轨迹单次请求少传5,710个JSON字符，请求数不变。[本轮实现与验证](https://github.com/muxueqingze/xuxiang-thinkflow/blob/v0.11.0/docs/reviews/pro-implementation-20261111.md)

当前源码重做了桌面与终端交互：桌面输入区直接切换模型、权限与思考强度，提供上下文浮层、全屏设置与搜索、工具与技能目录、Git 行内差异、多文件标签和持续运行的 PowerShell 终端。左右面板可拖拽，浅色/深色与减少动画统一设置。CLI 与全屏 TUI 共用原文队列、停止和退出收尾逻辑。参考源码与实物对照见 [ZCode 记录](https://github.com/muxueqingze/xuxiang-thinkflow/blob/v0.11.0/docs/research/zcode-interaction-20261111.md)，实际用法见 [桌面指南](docs/desktop.md)，历史节点见 [交互接力](https://github.com/muxueqingze/xuxiang-thinkflow/blob/v0.11.0/docs/archive/handoffs/interaction-handoff.md)。这些交互随0.10.0桌面和CLI分发。

## v0.8：完整任务工作流

这一版把输入接收、文件变更和失败恢复连成完整工作流：

- **后端持久队列**：稳定提交ID、内容指纹、精确回执查询；丢ACK不重复执行，停止/失败/重启后暂停。
- **文件工作台**：目录搜索、文本预览、带版本的文件引用、逐次diff和检查当前版本后的回退。
- **受保护的写入**：SHA256读取基线，拒绝覆盖外部新改动；确定冲突可重新读取，副作用未知则停止当前模型循环等待核对。
- **任务与证据**：持久计划、验收条件、成功工具回执引用；完成标记仍须核验语义。
- **真实DeepSeek Flash适配**：连接诊断、模型列表、思考开关，以及跨原生工具轮保留必要的reasoning字段。

真实Flash测试已覆盖连续写入、读改写与验证、外部冲突恢复；三次独立文件写入均在同一次模型流结束前完成。详细流程见[桌面指南](docs/desktop.md)，历史状态及证据见[v0.8接力](https://github.com/muxueqingze/xuxiang-thinkflow/blob/v0.11.0/docs/archive/handoffs/v0.8-handoff.md)。

## v0.7 基础：会话工作台

以连续对话为中心，参考 Codex 的会话导航和快捷操作：搜索、置顶、重命名、归档、最近工作区、重启恢复、独立草稿、可折叠账本与命令面板。Enter 发送，Shift+Enter 换行；运行中的补充消息进入待发队列，成功后继续，停止/失败/重启后暂停。具体使用与边界见 [桌面指南](docs/desktop.md)，历史进展与验证见 [v0.7 接力](https://github.com/muxueqingze/xuxiang-thinkflow/blob/v0.11.0/docs/archive/handoffs/v0.7-handoff.md)。

v0.7 已通过源码与 Windows 独立包的本地 SSE 流程、11组交互和两种窗口尺寸的压力验证。独立专家发现的长授权/队列布局问题已修复并复核，见 [本轮验收](https://github.com/muxueqingze/xuxiang-thinkflow/blob/v0.11.0/docs/reviews/v0.7-ux.md)。当时尚未验证真实端点体验。

## v0.6 基础：桌面与可靠执行

新增 **Windows 桌面端**：选择工作区、模型设置、会话恢复/分支、流式消息、执行账本、用量、单次授权、停止与导出。独立文件夹包含运行时，无需用户安装Python/Node；使用方式见 [桌面指南](docs/desktop.md)。

内核继续与CLI共用：信息型工具强制反馈、后台失败及时中断、取消清理、native工具分片正确合并、完整命令恢复、有限运行。桌面执行前后记录意图和回执，异常退出不自动重放未知副作用。

2026-09-29：两轮独立专家对抗及原失败项复核完成，功能/视觉定向验收通过；独立Windows包已实测。未验证真实商业端点、长时负载和多平台。报告见 [第1轮](https://github.com/muxueqingze/xuxiang-thinkflow/blob/v0.11.0/docs/reviews/round-1.md)、[第2轮及最终复核](https://github.com/muxueqingze/xuxiang-thinkflow/blob/v0.11.0/docs/reviews/round-2.md)。

[架构](DESIGN.md) · [harness能力地图与扩展建议](docs/harness-roadmap.md) · [v0.6 接力与验证状态](https://github.com/muxueqingze/xuxiang-thinkflow/blob/v0.11.0/docs/archive/handoffs/v0.6-handoff.md)

## 安装

桌面用户下载上方 Windows 安装版，双击安装后从开始菜单打开“续想 ThinkFlow”。安装目录可选，无需管理员权限或预装 Node.js/Python。便携版完整解压后运行 `ThinkFlow.exe`。

用 npm 安装命令行版本并查看帮助。

```bash
npm install -g xuxiang-agent
thinkflow --help
xuxiang --help
```

固定安装 0.12.0 可用 `npm install -g xuxiang-agent@0.12.0`。默认安装使用 `latest` 通道。

CLI 要求：

- Node.js 18+
- Python 3.12+
- 一个 OpenAI-compatible 或 Anthropic-compatible 模型端点
- 本地 `config.json` 或 `THINKFLOW_*` 环境变量

如果本机有多个 Python 版本：

```bash
set THINKFLOW_PYTHON=C:\Path\To\Python312\python.exe
npm install -g xuxiang-agent
```

开发安装：

```bash
git clone https://github.com/muxueqingze/xuxiang-thinkflow.git
cd xuxiang-thinkflow
python -m pip install -e .
thinkflow --help
```

## 快速开始

生成不含密钥的配置模板：

```bash
thinkflow --version
thinkflow --init-config
thinkflow --doctor --config config.json
```

按项修改当前源码的配置，不需要调用模型：

```bash
thinkflow config get compaction.max_chars --sources
thinkflow config set compaction.max_chars 120000 --project
thinkflow config unset compaction.max_chars --project
thinkflow --set max_run_turns=null
```

OpenAI-compatible 示例：

```bash
python -m src.cli ^
  --provider openai ^
  --base-url https://your-openai-compatible-host ^
  --model your-model ^
  --api-key YOUR_KEY ^
  --verbose
```

环境变量示例：

```bash
set THINKFLOW_PROVIDER=openai
set THINKFLOW_BASE_URL=https://your-openai-compatible-host
set THINKFLOW_MODEL=your-model
set THINKFLOW_API_KEY=...
thinkflow --prompt "创建 hello.py"
```

## 系统提示词

工具协议由框架核心自动注入。工程方法提供推荐默认，用户可替换或关闭，工作区规则独立保留。推荐保持默认配置；自定义只改变工程指引与回答风格。

```bash
thinkflow --system-prompt my-guidance.md
thinkflow --no-system-prompt
thinkflow --print-system-prompt
```

配置中用`system_prompt`设置自定义正文；关闭推荐指引可设`use_builtin_system_prompt=false`并留空`system_prompt`。桌面「工程指引」提供推荐／自定义／关闭。协议和工程建议的权威正文分开存于`src/prompts.py`。61.11%的实测数据固定对应源码40dfa30；提示词分层保留该历史记录。

默认保留精简工程指引。按缺口读取、单一权威实现、契约内实现、有效断言与实际产物验证另有[可选指引示例](docs/prompts/engineering-guidance.md)，可用`--system-prompt docs/prompts/engineering-guidance.md`取用；本轮试验未证明扩展指引有稳定收益。[工程改进记录](docs/engineering-quality-20261110.md)记录已修框架缺陷、全部试跑结果和长会话原文回取方向。

## Provider 与模型发现

续想不绑定任何模型供应商。可以在 `config.json` 里配置多个命名 provider，让 agent 根据 URL/key 动态读取该 provider 的模型列表，并按偏好自动选择：

```json
{
  "active_provider": "my-provider",
  "providers": {
    "my-provider": {
      "provider": "openai",
      "base_url": "https://your-openai-compatible-host",
      "api_path": "",
      "api_key": "",
      "model": "auto",
      "model_preference": [
        "glm-5.2",
        "kimi",
        "deepseek"
      ],
      "model_discovery": {
        "enabled": true,
        "path": "/v1/models",
        "timeout_seconds": 20
      }
    }
  }
}
```

查看模型：

```bash
thinkflow --config config.json --list-models
```

`thinkflow` 打开默认交互，`thinkflow --tui` 打开全屏界面。Enter 发送，Ctrl+J 或 Alt+Enter 换行。默认入口的 `/model`、`/thinking`、`/resume` 提供行内选择器，`/models` 查看目录。[CLI 交互指南](docs/cli-interaction.md)

## 常用命令

```bash
thinkflow --version
thinkflow --init-config
thinkflow --doctor --config config.json
thinkflow --config config.json --prompt "创建 hello.py"
thinkflow --config config.json --resume
thinkflow --config config.json --sandbox balanced
```

交互命令包括：

- `/model`：切换模型或 provider
- `/models`：查看模型目录
- `/thinking`：切换思考强度
- `/resume`：选择历史会话并回放上下文
- `/new`：开始新会话
- `/ctx`：查看上下文占用
- `/usage` / `/savings`：查看用量与节省估算
- `/tools`：查看工具分流与风险
- `/security` / `/sandbox`：查看或切换安全模式
- `/compact`：手动压缩旧上下文
- `/btw`、`/steer`：补充当前任务，在当前响应和工具批次结束后进入下一次请求
- `/queue`：查看、编辑、移除和继续发送待发消息
- `/cmds` 查看回执，`/cmds receipt:3` 打开详情，`/cmds receipt:3:stderr --find build failed` 查找原文
- `/cancel` 或 `Esc`：停止当前任务并暂停后续队列，保留草稿

## 技术路线

如果想深入理解续想的技术路线和设计思路，请阅读以下两篇论文：

1. **《可预测式工具调用不需要打断模型的推理与思考》** — 核心理论判断，阐述为什么可预测副作用工具的成功反馈不应成为模型推理的强制中断点。
   [阅读全文](docs/predictable-tool-calls.md)

2. **《实验性续想 agent 及其技术路线已经开源》** — 实现层面的设计文档，从 tf-* 协议、parser 状态机、FIFO 队列到执行器和 ledger 的完整链路说明。
   [阅读全文](docs/xuxiang-streaming-agent.md)

## 其他文档

- [命令协议](PROTOCOL.md)
- [架构设计](DESIGN.md)
- [开源发布清单](OPEN_SOURCE_RELEASE.md)
- [引用元数据](CITATION.cff)
- [安全策略](SECURITY.md)

## Benchmark

当前流式与批次版本见[2026-11-10对照](docs/efficiency-results-20261110.md)；此前[11-09原生版本](docs/efficiency-results-20261109.md)和下面的六题报告保留为历史结果，各组独立比较。

2026-09-29的[无额外输出/上下文预算生产配置实测](https://github.com/muxueqingze/xuxiang-thinkflow/blob/v0.11.0/bench/harness_benchmark_20260929/reports-production/README.md)：ThinkFlow（91e4911）、Pi 0.87.1、OpenCode 1.18.33，官方DeepSeek Flash high，同六题各两次。三个harness的有效样本均12/12正常交付，总token分别3,845,627、1,397,532、1,732,556，平均105.38、54.62、59.90秒。**该旧版在六题中没有整体效率优势。**

原36次有1次ThinkFlow被观察器日志编码故障中断，已保留原始记录并在同冻结条件下单独补测一次。含事故实际37次尝试、397请求、7,022,746 token，不是36次首次全部正常交付。输出预算字段逐请求确认缺失，17次输出超过旧8K、length截断0次；自动上下文压缩及实验总时限/请求数/续写预算关闭。有效样本的实际测试成功与公共测试证据均已复核，成功执行不保证覆盖质量。

ThinkFlow保留25次与stream重叠的文件操作，但协议恢复、测试修订和验收后的多余探测使总输入显著增加；[独立案例拆解](https://github.com/muxueqingze/xuxiang-thinkflow/blob/v0.11.0/docs/reviews/production-cost-cases.md)列出具体证据。不能靠8K额度压指标，也不能把完整历史或全部额外测试都称作浪费。

2026-10-02本地源码补齐解析失败的非正文诊断：固定错误类别、通道、阶段和确证的缓冲区相对位置；监视器过滤正文与秘密，原执行/恢复流程保持。19项parser、82项core、208项unittest及13项桌面Node测试通过，见[生产接力](https://github.com/muxueqingze/xuxiang-thinkflow/blob/v0.11.0/docs/archive/handoffs/benchmark-production-handoff.md#非正文解析诊断--2026-10-02仅本地)。本次未调用模型或重跑基准，旧便携包未更新。

[上一轮8K复测](https://github.com/muxueqingze/xuxiang-thinkflow/blob/v0.11.0/bench/harness_benchmark_20260929/reports-rerun/README.md)、[原轮](https://github.com/muxueqingze/xuxiang-thinkflow/blob/v0.11.0/bench/harness_benchmark_20260929/reports/summary.md)及[历史与源码核对](docs/benchmark-history-diagnosis.md)保留。这组六题不等于原GitHub前端/长篇小说任务，不能混算排名或据此否定旧案例。旧0.8便携包尚未包含后续源码修补。

历史 benchmark 材料保留，不能与新套题直接混算：

- `bench/reproducible_agent_efficiency/`：早期可重复效率实验。
- `bench/agent_comparison_20260704/`：Claude Code 与续想在同 prompt 下的对照实验，包含 `glm-5.2` 与 `deepseek-v4-flash` 两轮结果。

历史报告：

- `bench/agent_comparison_20260704/reports_normal_app/summary.md`
- `bench/agent_comparison_20260704/reports_normal_app/technical_report.md`
- `bench/agent_comparison_20260704/reports_deepseek_v4_flash/summary.md`
- `bench/agent_comparison_20260704/reports_deepseek_v4_flash/technical_report.md`

完整模型日志、`node_modules`、本地 session 与构建产物不进入仓库和 npm 包；新基准发布脱敏评分、原始usage计量和非执行格式的代码产物，便于离线复核。

## 当前能力

- canonical `tf-*` 协议，默认不执行旧式裸 `<write>` 标签。
- thinking/text 双 parser，支持模型把命令写在不同流通道中。
- FIFO 单 worker 工具队列，避免并发写入互相覆盖。
- 命令 ledger、session 快照、`/resume` 历史恢复。
- OpenAI-compatible 与 Anthropic-compatible 适配。
- 原生工具注册层：read、grep、glob、bash、write、append、edit、web、skills 等。
- **内置 `thinkflow` skill 随包分发**：完整 harness 使用指南（协议、分流、ledger、工作方法）以 skill 形式按需拉取，核心默认注入执行协议，工程指引可由用户替换或关闭；用户同名 skill 可覆盖内置。
- 自动上下文压缩，避免长会话无限增长。
- 模型目录发现与 provider profile。
- Windows 友好的 CLI、测试与 CI。

## 安全默认值

续想默认按保守策略运行：

- 文件工具默认只能访问当前 `cwd` 内路径。
- read 默认拒绝 `.env`、私钥、npm/PyPI 凭证等常见密钥文件。
- bash 默认使用 `safe` 策略，并设置超时和输出截断；命令过滤不等于操作系统沙箱。桌面平衡模式会逐次询问高风险调用。
- bash 子进程默认不继承 API key。

需要更高权限时必须显式打开：

```bash
thinkflow --allow-outside-cwd --allow-sensitive-paths --bash-policy unrestricted
thinkflow --sandbox open
thinkflow --trust-workspace
```

## 验证

```bash
python tests/run_all.py
python -m compileall -q src tests bench run.py
python run.py --help
python run.py --doctor --config config.example.json
npm pack --dry-run --json
```

## 署名与联系

本项目目前以网络署名“沐雪清泽”发布。续想 ThinkFlow 是实验性 agent harness 与技术路线验证项目，不是商业服务承诺，也不代表任何公司或机构立场。

复现实验、报告一般问题或提建议，请到 [GitHub Issues](https://github.com/muxueqingze/xuxiang-thinkflow/issues)。报告安全漏洞请用[私密报告入口](https://github.com/muxueqingze/xuxiang-thinkflow/security/advisories/new)。引用项目见[引用信息](CITATION.cff)，工程合作可通过[作者主页](https://github.com/muxueqingze)联系。
