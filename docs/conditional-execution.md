# 条件执行、唯一匹配读取与冲突重读

适用范围为 0.11.1 之后的开发源码。已发布的 0.11.1 没有这些选项。

当后续动作已经确定，只差一个本地文件条件时，模型可以把判断、操作和成功答复一次写出。框架用文件实际内容作判断。需要理解或选择时，仍应先收齐信息再作决定。

## 一次请求检查并创建标记

向续想提出下面的任务即可。普通用户不需要手写协议。

> 检查 build.log 全文。没有 ERROR: 就新建 ok.txt，内容只有 passed。有错误就告诉我第一处原因，不写文件。

模型可以在同一条回复里发出以下内容。例子假定 ok.txt 尚不存在，且当前起始戳记为 1。

```xml
<tf-check id="1">{"path":"build.log","not_contains":"ERROR:"}</tf-check>
<tf-write id="2" path="ok.txt">passed</tf-write>
检查通过，已生成标记。
```

| 实际情况 | 框架行为 |
|---|---|
| 检查成立，写入成功 | 原有 FIFO 顺序执行，结算完毕后显示成功答复，可在一次请求内完成 |
| 找到 ERROR: | 反馈首个匹配的行号和片段，跳过后续写入，丢弃该命令之后未经确认的答复 |
| 日志在检查与操作之间被修改 | 版本复核发现变化时返回冲突。条件只在当前响应有效，继续操作须用新 id 重新判断 |
| ok.txt 已经存在且缺乏完整读取基线 | 保留原文件，向模型反馈缺少的读取。check 不会产生编辑授权 |

每次检查只接受一个 path 和一个条件。可把多项检查排在所有写入前，要求它们全部成立。内建条件如下。

| 字段 | 语义 |
|---|---|
| `contains` | 包含非空字面量，区分大小写 |
| `not_contains` | 不含非空字面量，区分大小写 |
| `equals` | 完整 UTF-8 文本相等，含末尾换行，可比较空文本 |

检查走文件读取策略，使用完整文件，受 8 MiB 版本保护上限约束。不存在、无法读取、会被脱敏、含 NUL、非 UTF-8 或参数有误都会停止后续动作。模型看不到的截断尾部仍会参与检查。

**边界**　检查成功后，当前响应中的后续副作用执行前会复核检查源版本。已完成的写入会保留。若后续步骤修改了检查源本身，再次执行副作用时会触发冲突。外部进程仍可能在复核后改写文件。需要比较并替换同一份完整文件时，用现有 `tf-edit match="file"`。在命令之前已经发出的文字无法撤回。

模型仍需做语义判断、推断数值或理解代码时，使用 `read`、`grep` 等工具。成功的原生工具调用遵守对应供应商的结果回传要求。

将 `<tool_call>` 与裸 `tf-read` 等命令拼接会触发 `mixed_tool_markup` 格式反馈。框架不会猜测参数并执行。展示示例时使用行内代码或 Markdown 代码围栏。

## 只知道文件名时

```xml
<tf-read id="3" path="src" glob="**/rates.py" offset="1" limit="12" />
```

`path` 指定搜索目录。沿工作区现有搜索规则处理忽略项和可读路径。只匹配一份时，返回实际路径和所读内容。没有匹配时返回错误。发现第二份时返回两个候选并停止，不猜选文件。名称已知时仍可按原方式直接读取。只读过的局部范围仅用于同版本的精确编辑。

## 搜索后直接局部编辑

搜索只命中一行时，框架核对同一版本上是否仍是唯一结果。完整 UTF-8 文件在受保护大小内、命中内容未截断、未脱敏，回执带 `Exact edit` 后，可直接编辑本次看见的文字。示例中两步属于相邻两次生成，第二步须等到实际收到第一步结果。

```xml
<tf-grep id="4">{"path":"src","pattern":"^FRAME_DELAY = "}</tf-grep>
```

如果返回 `src/clock.py:7: FRAME_DELAY = 80` 且标明 `Exact edit`，可发出以下命令。

```xml
<tf-edit id="5" path="src/clock.py"><old>FRAME_DELAY = 80</old><new>FRAME_DELAY = 90</new></tf-edit>
```

只有实际返回的部分允许局部替换。路径、行号、省略掉的尾部空白、其他行都不算已读。旧文本仍须唯一。缺少标记时先读取所需范围。互不重叠的多处修改可以[在一次 edit 内全部替换](../PROTOCOL.md#47-edit)，每处都要在同一原文版本中已读且唯一。

## 一套执行规则

思考中的命令从新行开头写出，可以连续发送。正文仍可直接发出完整指令。思考行内的试写标签会触发格式反馈，示例用反引号。两处共用编号，相同编号与输入引用原始回执。两次有意追加需要两个新编号。执行计数不重复计算被复用的命令。检查命令须在依赖的动作之前完整发出。

早期试用版的 `tool_protocol.execute_thinking` 与 `tool_protocol.refresh_on_conflict` 已移除。升级前可从个人试用配置删去这两项。框架统一按上述规则处理两个通道。

重读只适用于已有全文基线、文件仍存在且局部 edit 因版本变化失败的情况。下一轮获准继续时，框架按本次配置发起一次有独立回执的低风险 `read`，事件通道为 `refresh`。授权、脱敏、读取长度和实际反馈范围与普通读取相同。达到运行上限、收到新任务指令、仅有范围基线、检查不成立或整文件精确比较失败都不会自动重读。框架不重试修改。模型收到新内容后自己决定下一步。若插件返回 `unknown`，执行会暂停，先核对文件。

## 只给当前实例增加规则

在 SDK 创建 agent 后、首次运行前注册一个同步纯函数。两个参数依次为文件完整文本和模型提交的字符串，函数必须返回布尔值。注册名称必须唯一，使用小写英文开头，后续可含小写字母、数字或下划线。

```python
agent.file_checks.register("starts", "首行以给定文本开头", str.startswith)
```

```xml
<tf-check id="4">{"path":"report.csv","starts":"name,rate"}</tf-check>
```

工具说明和参数随实例生成。宿主负责安装可信规则，模型只能选择已注册项。现有自定义工具取名 `check` 时需改名。固定任务的最终验收仍用 [check_completion](configuration.md#固定任务的收尾验收)。持久化宿主载入旧快照后，应在同一工作区绑定原会话并重新注册项目规则。

## 宿主在写入之前做决定

在固定工作流里，宿主可以在调用 `run` 时指定目标文件或目录的写入条件。即使模型直接写入，框架也会先在本机检查。例如，只有审核通过且日志中没有错误才向 release 目录写入。

```python
rules = {"release": [
    {"path": "review.txt", "equals": "approved"},
    {"path": "build.log", "not_contains": "ERROR:"},
]}

def check_reply():
    if (agent.last_answer or "").strip() not in {"DONE", "BLOCKED"}:
        return "只根据已有回执回复 DONE 或 BLOCKED，无需重复写入。"

await agent.run("新建 release/badge，内容只有 ready，无换行。"
                "写入通过时只回复 DONE，条件未满足只回复 BLOCKED。",
                write_conditions=rules, check_completion=check_reply)
```

- 条件使用与 `tf-check` 相同的字段和实例规则。目标按工作区路径匹配，对子目录同样生效，多个匹配条件须全部成立。相对路径、绝对路径和等价路径按现有文件版本规则归一。声明 `release` 不会影响 `release-old`。复制检查目标路径。
- 条件在每次匹配的已授权调用前求值。内建文件处理器还会在写入临界区复核条件源版本。命中失败时，正常工具回执给出原因，依赖的后续操作按原有顺序停止。先前已完成的操作保留。外部进程仍可能在复核后更改文件。
- 宿主可从 `write_condition_checked` 事件取得命令 id、目标 path、来源 source、status 和 revision。这些核对不占用新的命令编号，不授予编辑基线，不额外请求模型。失败时模型可根据回执继续。源文件须符合工作区读取策略。
- 内建 write、append、edit、mkdir、touch、copy 以及声明 `ToolSpec(write_target="output")` 的模型工具适用。output 是该工具 schema 中的路径字段。扩展处理器应使用声明的目标，并负责自身提交过程。此约定不拦截 shell、Python、未声明路径的插件、宿主直接调用处理器或其他进程写盘。限制这些能力请沿用现有权限设置。
- 条件表在本次任务开始时复制，随补充指令继续有效，结束、取消或异常后释放。下一次 run 或从快照恢复后由宿主重新传入。历史成功回执不用于新的受约束写入，再次尝试需要新编号。
- `agent.last_answer` 是本次最后一轮可见答复的原文，包含同轮的说明，长度续写保留原空白。此前的工具轮次和未确认文字不计入。收尾回调可读取待验收文字。验收未通过或切换会话后为 None。流式事件仍实时发送，宿主要交付通过验收的内容时，在 run 完成后读取该值。上述回调只验证答复格式，实际成功与否应核对工具回执和文件。

## 复现

在仓库根目录下执行以下离线测试。Windows 桌面测试使用本机回环模拟服务与独立配置目录，参数可选填解压后的 ThinkFlow.exe 路径。

```shell
python -m unittest discover -s tests -p test_decision_checks.py
python -m unittest discover -s tests -p test_unique_file_read.py
python -m unittest discover -s tests -p test_conflict_refresh.py
python -m unittest discover -s tests -p test_write_conditions.py
python -m unittest discover -s tests -p test_batch_edit.py
python -m unittest discover -s tests -p test_last_answer.py
node desktop/tests/electron-decision.cjs
```

真实请求只在显式运行 [实验入口](../bench/decision_checks/run_cases.py) 时发生。通过环境提供 `THINKFLOW_API_KEY`、`THINKFLOW_BASE_URL`、`THINKFLOW_MODEL`，可选 `THINKFLOW_API_PATH`，使用 OpenAI 兼容协议。每次指定一个尚不存在的目录。测试仅使用生成的文件，关闭外部命令、原生工具和工作区指引。

```shell
python -m bench.decision_checks.run_cases temp/my-trial locate clean hit edit resume
```

`resume` 分三次创建 agent，在第一次关闭后插入外部注释，再从快照恢复并修改实现与断言，最后恢复读回。输出按阶段列出 HTTP 请求、文件校验、答复条件与工具状态。只有 `complete=true` 时才可将 token 作为完整用量。对照时保留失败和恢复记录，耗时单独看。

实验默认每阶段最多 5 轮、240 秒，不显式设定输出 token 上限。复现开发期间的 4096 输出限制请设置 `TF_BENCH_MAX_TOKENS=4096`。此前的短任务与初次恢复实验使用 140 秒上限。
