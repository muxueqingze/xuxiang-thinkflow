# ThinkFlow 0.13.0

2026-12-15　[Windows 安装版](https://github.com/muxueqingze/xuxiang-thinkflow/releases/download/v0.13.0/ThinkFlow-0.13.0-Windows-x64-Setup.exe) · [便携 ZIP](https://github.com/muxueqingze/xuxiang-thinkflow/releases/download/v0.13.0/ThinkFlow-0.13.0-Windows-x64.zip) · [SHA-256](https://github.com/muxueqingze/xuxiang-thinkflow/releases/download/v0.13.0/SHA256SUMS.txt) · [npm CLI](https://www.npmjs.com/package/xuxiang-agent/v/0.13.0)

## 直接交办，按实际结果验收

例如「按项目说明修好预览，做完跑一下测试，等我确认发布后再填交接单」。CLI、桌面和 SDK 共用[默认交付检查](configuration.md#默认交付检查)，日常使用无需逐阶段设置文件名单。

- 如果交办或指定的项目说明写清了哪些文件要等确认后才能修改，文件工具会在写入前核对阶段。两个子项目可以有同名文件和不同进度。询问「复核通过了吗」不会把状态改成已通过。
- 指定了测试或构建时，续想会核对命令、工作目录、退出码和对应的文件版本。测试后又改了相关文件，需要重新验证。执行被拒、命令返回失败和测试通过会分别记录。
- 要求只给一个数值或字段时，有唯一可核对的文件或输出依据，续想会先比对再答复。明确的业务规则也可以通过 SDK 的 [check_completion](configuration.md#固定任务的收尾验收) 验收，支持同步和异步函数。

## 继续长任务

中断后在原会话说「继续」。压缩或重开后，续想会接上原始交办、中途修订、文件版本和验收记录。可以先问进度。明确取消的要求不会随「继续」恢复。

- [单次运行](configuration.md#运行预算与接续)默认最多 256 轮、2 小时、64 次自动续写。连续 8 个失败轮次也会停止。已有显式配置优先。到达上限时保留停点。
- 在桌面「更多会话操作」里选「在命令行接续」，到相同工作区粘贴复制的 `/resume` 命令。新分支继承对话、计划和回执，共用磁盘文件。待执行的桌面消息仍留在原会话。
- 可以用 `/cmds requests --find 关键词` 查找最初的要求，用 `/cmds receipt:157:stdout --find 关键词` 查第 157 条回执的输出。升级时保留快照、日志和配套输出目录。

## 安装和升级

- CLI 需要 Node.js 18+ 和 Python 3.12+。运行 `npm install -g xuxiang-agent@0.13.0` 后用 `thinkflow --version` 确认版本。`xuxiang` 仍指向同一命令行入口。
- Windows x64 可运行安装程序，或完整解压 ZIP 后启动 ThinkFlow.exe。桌面自带 Python 和 Electron 44.12.2，未做商业代码签名。修复了 Windows 短路径下漏掉项目构建或脚本回执的问题。
- Python SDK 可在本版源码根目录运行 `python -m pip install .`。直接引用内部解析器、渲染或配置函数的项目，请查看[内部接口迁移说明](unreleased.md#直接导入内部模块的项目)。
- 文件权限仍由宿主管理。默认检查适用于能从交办和回执中核实的条件。对任意命令的写入范围有硬性要求时，请使用宿主提供的隔离与审批。

## 实测范围

[候选版交付对照](https://github.com/muxueqingze/xuxiang-thinkflow/blob/v0.13.0/bench/workflows/README.md#候选版交付对照)中，万行清册连续六阶段的文件和短答均通过。四个子项目的同一组 24 条交办换序复测，两种顺序都通过。额外 24 条交接措辞仍有两条延后放行，遇到这种情况可明确说明哪项验收已通过。

[85 分钟工作簿任务](https://github.com/muxueqingze/xuxiang-thinkflow/blob/v0.13.0/bench/workflows/README.md#单次默认运行-85-分钟)首轮通过 66 项自测，独立分叉检查仅通过 69/105。给出复现线索并续做后，第四段通过 105/105。复杂项目仍值得保留独立业务用例。
