# ThinkFlow 0.12.0

2026-12-12　[Windows 安装版](https://github.com/muxueqingze/xuxiang-thinkflow/releases/download/v0.12.0/ThinkFlow-0.12.0-Windows-x64-Setup.exe) · [便携 ZIP](https://github.com/muxueqingze/xuxiang-thinkflow/releases/download/v0.12.0/ThinkFlow-0.12.0-Windows-x64.zip) · [SHA-256](https://github.com/muxueqingze/xuxiang-thinkflow/releases/download/v0.12.0/SHA256SUMS.txt) · [npm CLI](https://www.npmjs.com/package/xuxiang-agent/v/0.12.0)

## 长任务怎么接下去

- 想确认早期要求时，桌面「执行」里搜索用户原话，或在 CLI 使用 `/cmds requests --find 关键词`、`/cmds request:2`。模型也可以通过 `recall` 查原文、对应回执和较长输出。压缩后的摘要保留要求来源。
- 重新打开会话时，已知输入有变化会提醒模型。中断任务留下请求编号、停下的原因、近期写入和结果未知的操作。再次运行由用户或宿主发起。计划中保存的验收条件发生变化时，要补充新证据。
- 旧编号滑出最近 4096 条回执窗口后，框架仍保留用过的编号。重复调用不会再次追加或执行。要有意追加相同内容，使用新编号。归档编号本身不含原始参数或结果，模型需要时可以重新核对文件。
- 上次运行未发送的计划提示、截断续写和验收反馈不带入新指令。桌面切换工作区或会话失败时保留原会话。收尾保存失败会阻止直接切走，保留屏幕上的答复。

## 更少打断，保留扩展点

- 思考与正文共用命令账本。可预测操作成功时继续生成，独立读取可以合批。工程指引仍可选。本次没有新增运行模式。
- 文件条件、唯一匹配读取和同文件多处精确编辑共用工具注册表。多处替换依据同一版本定位，任一处不符就保留原文件。局部编辑发现已有完整版本过期时，在后续轮次按权限重读。
- SDK 可按任务声明目标文件条件、注册候选内容校验、用有序检查分别核实实际产物和最终答复。试用时见[条件执行示例](conditional-execution.md)及[配置与 SDK](configuration.md)。

## 旧会话与安装

- 升级前可以保留原会话目录的副本。快照、完整输出目录、增量和执行日志要一起保留。目录下不同文件名的历史分别轮换。来源不明确的旧历史会保留。避免使用同一目录中仅后缀不同的两个会话名。
- 有其他实例更新存档时，先重新载入。缺少完整输出、快照损坏或配套文件归属不明时会报告原因，原会话仍可用。升级前已经丢弃的原生工具编号无法从旧快照找回。对很早的副作用先核对实际状态。
- CLI 运行 `npm install -g xuxiang-agent@0.12.0`，再用 `thinkflow --version` 确认版本。需要 Node.js 18+ 和 Python 3.12+。使用 Python SDK 时可下载本版源码，在项目根目录运行 `python -m pip install .`。
- Windows 桌面可完整解压 `ThinkFlow-0.12.0-Windows-x64.zip` 后运行 ThinkFlow.exe，或运行同版 Setup.exe。安装程序使用当前用户的原安装位置。桌面构建未作商业代码签名。详见[桌面说明](desktop.md)。

## 验证入口

- [七阶段源码维护、十阶段接力与原话查找](../bench/workflows/README.md)分别记录任务、评分方式与模型数据。
- 运行 `python tests/run_all.py` 和 `npm --prefix desktop test`。桌面长会话实测使用 `node desktop/tests/electron-decision.cjs 路径/ThinkFlow.exe --long-history`，仅连接本地模拟服务。
- `python bench/persistence_20261111/long_session.py --source . --counts 16384` 使用合成历史和真实文件操作，核对回执滚动、增量及恢复。
