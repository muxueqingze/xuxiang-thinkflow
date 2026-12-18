# 配置与嵌入

当前源码提供共享配置解析和运行时工厂。CLI、桌面及嵌入宿主使用相同执行器、工具注册表、会话原文和压缩机制；宿主选择自己的配置来源和持久存储。工程指引可替换，工具协议由核心注入。

CLI、桌面和 `create_agent` 走同一条执行链。模型能在同一响应中连续执行多次可预测的写入，随即说明结果。遇到需要新信息的读取和检查时，框架先回传实际结果。只有操作预告或工具命令时，框架会要求继续。新增的成功操作可以推进交付。重复空答或重复相同操作会触发 `incomplete_response`。专门消费工具回执的 SDK 宿主可设 `tool_protocol.require_final_response=false`。直接构造低层 `AgentConfig` 时允许静默结束。

## 直接修改配置

如果启用了 HTTP 代理，ThinkFlow 使用 HTTPX 的代理与证书环境设置。HTTPX 0.28.1 在 `NO_PROXY` 含 `[::1]` 时可能在启动阶段报告 `InvalidURL: Invalid port`。将该主机条目写成裸 IPv6 地址，如 `NO_PROXY=localhost,::1,fd8b::1`。这里改的是排除列表中的地址，URL 中的 IPv6 地址仍保留方括号。

以下命令只操作配置，不启动模型或查询模型列表：

```bash
thinkflow config show --sources
thinkflow config get compaction.max_chars --sources
thinkflow config set compaction.max_chars 120000 --project
thinkflow config set interfaces.web.enabled false --project
thinkflow config unset compaction.max_chars --project
thinkflow config path --project
```

`set`、`unset`默认写用户配置，加`--project`写项目覆盖；`--cwd`选择项目目录，`--config`选择指定文件。默认show/get显示合并结果，加`--project`或`--global`则单独预览该文件层。set只保存这项修改，unset移除该项并恢复继承，不把有效配置全文复制进项目。保存供下一次启动使用，已有会话可以带`--resume`重启。会话中的`/model`、`/thinking`、`/sandbox`仍可直接调整当前运行。

值支持JSON布尔、数字、null、对象、数组，普通文字可直接填写。show/get显示核心实际默认值；`--sources`显示文件、环境变量、命令行或默认来源。API key等凭据字段显示为已配置，不输出原值。

CLI默认按以下顺序读取：

1. `~/.thinkflow/config.json`（或`THINKFLOW_HOME/config.json`）。
2. 项目根目录原有的`config.json`，仅当它被识别为ThinkFlow配置。
3. 项目`.thinkflow/config.json`。
4. 本次运行参数。

对象递归合并，数组整体替换，false、0和null按字段契约保留。显式`--config`使用独立文件，不再混入上述文件层；环境变量继续只补齐未配置的连接和模型字段。项目位置按`--cwd`或当前目录确定。配置中的profiles按层展开，项目的模型覆盖可以继承用户层的端点与凭据。

单次尝试不改磁盘：

```bash
thinkflow --set max_run_turns=null --set compaction.max_input_tokens=48000
thinkflow --set providers.local.model=my-model --provider-profile local
thinkflow --system-prompt my-guidance.md
```

明确的模型、端点等CLI选项覆盖选定profile；`--set`中的直接字段最后应用。项目共享设置使用不含凭据的覆盖文件，连接凭据可以继续使用用户配置或现有环境变量入口。

命名端点优先使用自己的 API key。需要多个端点共用同一把 key 时，可以显式放在顶层。想清除继承的工具名单时，在对应 profile 把 `native_tools` 或 `disabled_native_tools` 设为 `[]`。

旧配置按合并后的协议解释思考预算。每个 profile 优先使用自己的 `provider`，省略时继承顶层协议。对于 Anthropic，旧配置中正数 `thinking_budget` 配合省略的 `thinking_mode` 或旧值 `disabled` 表示手动思考。手动编辑文件关闭思考时，请同时将预算设为 0。

SDK 直接构造 `ProviderConfig` 或 `ProviderProfileConfig` 时，省略 `thinking_mode` 仅在 Anthropic 且预算为正数时启用手动思考。显式传入 `"disabled"` 会清零预算，传入 `None` 会抛出 `ValueError`。

## 桌面设置

常用连接、模型、思考、权限及工程指引继续使用表单。「更多运行配置」编辑一个JSON对象，可配置：

`compaction`、`context`、`interfaces`、`tool_protocol`、`max_read_chars`、`max_retries`、`retry_backoff_seconds`、`max_auto_continues`、`max_consecutive_failures`、`delivery_verify`、`auto_verify_runnable_artifacts`、`max_delivery_fix_attempts`、`native_tools`、`disabled_native_tools`、`prompt_cache_key`、`anthropic_prompt_cache`。

例如：

```json
{
  "compaction": {"max_input_tokens": 48000, "keep_recent_tokens": 12000},
  "interfaces": {"web": {"enabled": false}},
  "max_read_chars": 100000
}
```

删除字段恢复核心默认，填`{}`恢复全部额外参数。错误保留输入原文和原设置；空闲时保存应用到当前会话，保留上下文、回执与输出引用。运行中设置入口保持禁用。

运行轮数和运行秒数可留空，保存为 `null` 表示不设该项限制；秒数可用小数，例如 `0.25`。切换 OpenAI/Anthropic 时，已有工具调用与结果在发送时转换为目标协议，保存的历史保持原样。

桌面用户设置保存在应用自己的settings.json，凭据继续使用safeStorage；它不自动读取CLI的全局或项目配置文件。两种入口共用核心参数及装配，但各自选择持久配置来源。

## 提示缓存

提示缓存选项默认关闭，可按供应商或网关支持的字段启用。

CLI 可在命名配置中为不同端点设置缓存。单端点可直接在配置顶层设置。桌面端在「更多运行配置」里编辑，切换端点时沿用这组设置。

```json
{
  "active_provider": "chat",
  "providers": {
    "chat": {"provider": "openai", "prompt_cache_key": "review-v1"},
    "claude": {"provider": "anthropic", "max_tokens": 4096, "anthropic_prompt_cache": true}
  }
}
```

- **OpenAI 兼容接口**用 `prompt_cache_key` 帮助路由共用提示前缀的请求。填一个稳定的分组名即可。省略、设为 `null` 或留空都会移除该路由提示。[OpenAI 提示缓存](https://developers.openai.com/api/docs/guides/prompt-caching)
- **Anthropic Messages** 将 `anthropic_prompt_cache` 设为 `true` 后，请求顶层会带上 `"cache_control": {"type": "ephemeral"}`。服务端在最后一个可缓存块设置断点，默认有效期为 5 分钟。[Anthropic 自动缓存](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)

临时关闭可用 `--set prompt_cache_key=null` 或 `--set anthropic_prompt_cache=false`。通过 `/model` 切换命名配置时，本次运行的覆盖继续生效。用 `/status` 查看供应商实际报告的缓存命中量和统计范围。

## 默认交付检查

在工作区直接说「按 README.md 调整预览，正式发布时再更新清单」。如果说明中有 `public/manifest.json 只在正式发布时更新`，预览时仍能改源码、测试和内部清单。文件工具尝试提前改公开清单时，框架保留前面的成功操作，返回 `delivery_deferred`。之后说「现在进入正式发布阶段」，或直接明确要求更新该文件，即可接续。全程沿用当前权限。

“进入复核”与“复核通过”对应不同时间。正在复核时，只在复核阶段更新的记录可写，复核后才填写的正式文件继续保留。用户确认通过后，这项结果可以带到下一阶段。重新开始同一项复核会撤销上次通过状态。提问、模型总结和项目示例都不能替用户确认通过。

**同一会话可以交替推进多个项目。** 例如 `a/guide.md` 和 `b/guide.md` 都写了「price.txt 只有在采购复核和结算复核都通过后才允许修改」。交办「按 a/guide.md 处理。采购复核已通过。」只更新 A 的一项条件。转去 B 完成两项复核，A 仍需要结算复核。此时说「回到 a/ 项目。结算复核通过了。」即可。在这次交办里单独提到的文件名相对该目录解析，带目录的文件路径仍从工作区起算。工作区内的普通文件不因被模型读过就能宣布进度。

| 交办和证据 | 框架做什么 |
|---|---|
| 用户明确要求保留文件或延后写入 | 对照具体文件或目录及阶段。启用项目上下文时，工作目录下的 `AGENTS.md`、`agents.md`、`CLAUDE.md` 也能提供延期规则。明确指定的说明文件按所在目录解析相对路径。普通读取、示例代码和模型总结不能授予写权限 |
| 明确要求创建文件，或给每份输入生成同名输出 | 按可读范围、忽略规则和写权限核对同名文件。根据成功的读写、复制或明确的唯一交付目录判断方向。仅有两处目录、指定了交付目录且源文件类型一致时，即便没有写入回执，也能发现整批缺失 |
| 交办写了「运行 `node --test dispatch.test.cjs` 验收」 | 比对工作目录、独立命令参数、实际改动和退出码。末尾独立的 `2>&1` 仅合并输出流，可复用同一程序与参数的实际回执。管道、文件重定向和组合命令不算等价。缺少成功回执时指出缺项。压缩后可用原命令指纹复核。框架不会直接执行从文字里摘出的命令，正常工具调用仍走权限和审批 |
| 明确只答单个整数、姓名、编号、同名文件数量，或返回含指定字段的 JSON 对象 | 按交办核对数值格式、单行标签、已交付文件数或顶层字段。拒绝重复键。发现格式不符时会暂扣答复，优先让模型只修正答复。计算问题中列举的已知数值与要求返回的结果分开判断。如果模型从多个数值收敛到一个但仍附带单位，可再修一次格式。框架不替模型选数字或换算单位 |
| 工具写过文件，或宿主执行了验收 | 交付前核对写入版本。若脚本或他人替换了文件，框架会提示差异。完整重读、通过文件检查或对已通知的版本重新执行指定验收后才按新版本交付。验收不会授予覆盖写入权限 |
| 只说「做完跑一下测试」 | 模型按项目选择测试入口，框架核对实际启动目录、文件版本和运行结果。`test/`、`tests/` 和 `e2e/` 也覆盖所属项目。同一项目没有已识别的测试入口时，可用直接运行的自定义脚本。列目录、查看帮助、只收集用例、其他项目的运行和早期样本检查都不能证明本次测试通过。标准报告显示零个用例时，仍需核对入口或说明没有发现用例 |
| 交办同时要求汇报验证和剩余限制 | 先核对明确点名的验收，再检查答复有没有漏掉其中一项。可以如实报告失败。计划、将来要做的事和空标题不能代替结果。对常见测试命令，按本次所改项目核对通过声明、运行结果和版本。一个子项目通过不能抵消另一个子项目的失败 |

测试命令经管道转给另一个程序、或包进临时 Python 脚本时，外层成功可能掩盖测试失败。普通测试交办需要能直接确认项目测试的回执，或如实说明未运行的部分。用户明确点名的验收命令按指定参数单独核对。测试失败时可以报告具体结果，只有进度预告或笼统的完成声明仍需补做。框架不会根据测试目录或文件名认定验收成功。

只修改一个 UTF-8 CSV 或 TSV 且明确只答一个字段时，交付检查可以复用版本核对时已有的文件内容。它要求替换从一行开头开始且保留首列键，该键在交办中出现，表头能与所问字段唯一对应。若行键重复、替换跨行、询问旧值、目标不唯一，或单元格与要求的答复格式不相容，只保留格式检查。比如表内是「20 分钟」而交办只要整数，框架不会同时要求整格照抄。明确指定带单位、分隔或分行时，不强制套用单个数字的格式。核对不会向模型泄露未读取的字段值，也不授予整表覆盖权限。

如果交办点名了一个 JSON 文件和精确的顶层字段，框架可以对照其中的字符串或整数。若交办明确给出带单位的量、只答换算结果，单个已核对文件也明确写出了相应单位的值，框架能识别直接照抄原量的错误。例如要求把 99 元改成免邮门槛、只答分值，已写入 `FREE_AT_FEN = 9900` 却回答 `99`，会要求重新核对。原量也出现在结果文件、所问是旧值或需额外业务计算时，不据此判断对错。

批量任务出现同一批缺项、连续预告且没有新回执时，框架可通过已开放的内建 `read` 补读一页未见的输入，最多 8 份、合计 8,000 字节。先前要有对应的读取和落盘证据。上一页对应的输出全部落盘后才能推进下一页。明确要求最终只交付一个目录时，框架还会报告文件工具留在目录外的新文件，不自动删除。

**长任务中断后在原会话说「继续」。** 写入、验收和后续变动沿用原来的回执。普通测试交办在模型结束回复后，单独说「继续」也会沿用测试要求。文件版本未变时已有回执可用，继续修改后要重新核对。另交新任务时按新要求处理。超过最近 4,096 条操作时，会为当前计划、验收及可能推翻旧结论的操作保留必要记录，包括拒绝、生成器运行、重读发现文件版本不同等情况。

上下文压缩后，若答复反复缺少项目测试依据，框架可通过已开放的内建 `recall` 找回对应输出末页或修改索引。同一版本只补一次，标准输出和标准错误共用 8,000 个字符的额度。版本冲突后读到了新的目标内容，可以据此继续一次修复。回查不会重复执行原命令，也不改变读写权限。

如果上下文已压缩，计划在第一次写入前只剩进度预告，框架会检查已完成的调查有没有引用本次交办的真实读取结果。符合条件时可以找回一次原交办的操作索引。分页读取也能提供索引依据，原来的可编辑范围保持不变。索引回查不会执行旧命令。反复更换编号或重复相同预告不会持续获得新的续写机会。

测试之后再执行脚本可能使验收失效，即使脚本最后以非零状态退出。对工作区只含两个指定的一级目录和普通文件的小批次，可比对验收前与交付时的文件名和内容指纹。内容相同的只读统计可以保留原验收。遇到其他目录、隐藏项、超出权限、超过 4,096 份文件或 8 MiB 等不能完整比对的情况，仍要求最新验收。

重构时，成功复制、明确移除旧路径和通过项目验收的完整回执可以确认新布局。还有一种常见情况是脚本直接改名。交办要求运行测试或点名验收命令时，框架在内置 Python 或命令行操作前后核对本次新建文件的同目录改名。原名消失，新名先前不存在，文件标识和内容摘要都一致，才进入待验收清单。每次只看相关目录，前后各最多检查 4,096 个直接条目，不递归搜索项目。

只有本次未点名的中间产物适用。批量同名交付、要求保留的文件、覆盖已有文件和跨目录移动均不按这条规则放行。还须通过根目录的项目测试或用户指定的验收，其他文件版本要与清单一致。最终再查新文件内容和旧路径是否重新出现。脚本改写的正文出现差异时，先报告变化，可由重新读取或在告知后的确切版本上重新验收确认。框架不会代为移除文件或授予覆盖权限。

这些检查只处理能从明确交办和本地记录确定的事项。阶段名称按原文核对，同义词、泛指和依赖团队常识的隐含条件可能无法识别。金额单位和计算结果等业务要求仍由项目测试或宿主的 `check_completion` 验证。对用户点名的验收命令，新的文件版本和实际失败回执都可以推进修复。如果要求跑测试，首次修改前的新调查可以支持一次补做。继续调查要读到另一份文件的新内容，或在版本冲突后读到新版。同一份文件换路径、翻页或重开原任务不会持续增加补做机会。直接请助手现在运行测试的礼貌问句可以要求提供依据，询问方法和转述不会授权执行。明确引用项目说明或同名批次时，诊断进程的结果也可作为依据。反复改变输出不能延长同一次修复。缺项与证据均无进展时停止并保留 `incomplete_response`。脚本和外部进程能自行改动其他文件。对点名保留且可读取的普通文件，框架检查执行前后的变化，发现异常会停止并指出文件，不自动回滚。

## 限定本阶段的写入目标

日常任务沿用[默认交付检查](#默认交付检查)。需要额外限制文件工具权限时，CLI 和 SDK 可设 `security.write_roots`。以下配置允许读取工作区资料，只允许文件工具修改清册和指定交付目录，同时关闭命令执行。

```json
{
  "security": {
    "bash_policy": "off",
    "write_roots": ["catalog.tsv", "deliverables"]
  }
}
```

- 路径相对于本次工作目录解析。目标必须同时满足 `allowed_roots`、`write_roots` 和当前的只读限制。省略或设为 `null` 表示没有额外的目标限制，空列表禁止文件工具写入。切换权限配置会保留这项限制。
- `bash_policy: "off"` 会隐藏内建的 bash 与 Python 调用示例及原生声明。若已要求验证脚本而对应命令未开放，运行会标明验证失败。非空的 `write_roots` 仍逐次核对目标。列表为空时，不再向模型提供声明写入目标的工具。
- `write`、`edit`、`append`、`touch`、`mkdir` 检查目标，`copy` 检查目的地，来源按读取规则处理。新建目标时可按需创建父目录。写入前的版本和候选内容检查照常运行。
- 扩展通过 `ToolSpec.write_target` 声明路径参数。框架在把该调用交给处理器前检查此参数。任意进程、脚本和扩展内部的其他文件访问不受这张路径表控制。纯文件工作流请关闭命令执行并只启用所需的可信扩展。
- 同一个 `--session` 用 `--resume` 接续时，新进程按当前权限执行。会话历史不授予新的写入权限。[馆藏清册实验](../bench/workflows/README.md#万行清册和分阶段写入)分别记录了普通 CLI 和手动缩小权限的结果。

## 运行预算与接续

默认每次运行最多 256 轮或 7,200 秒，自动续写上限为 64 次。连续 8 个失败轮次会停止。到达任一上限即保留停点，提前完成就立即返回。一次逻辑轮可能包含多次 HTTP 尝试。已有的显式设置优先，包括表示不限的 `null`。如需单独调整某次大型迁移的预算，可在现有命令上加 `--set max_run_turns=1000 --set max_run_seconds=14400`。

到达预算会保留停点。SDK 重新加载会话后，由宿主重新提供本次条件与验收函数。用已经保存的工作结果决定从哪里继续，先核对结果不确定的操作。具体字段见[恢复中断任务](#恢复中断任务)。 长任务的初始交办宜只写稳定目标。把会变化的“当前第几项”留给最新工具反馈或 `update_plan.context`，否则压缩后仍会保留起始交办里的旧值。

## 上下文预算

| 参数 | 默认 | 作用 |
|---|---:|---|
| `compaction.enabled` | true | 自动压缩开关 |
| `compaction.max_messages` | 80 | 历史消息数触发条件，0关闭此条件 |
| `compaction.max_chars` | 200000 | 历史字符触发条件，0关闭此条件 |
| `compaction.max_input_tokens` | 0 | 按实际待发输入估算的额外触发阈值，0关闭 |
| `compaction.keep_recent_messages` | 30 | 按消息数保留近期历史 |
| `compaction.keep_recent_tokens` | 0 | 大于0时改为按估算token保留连续近期历史 |
| `compaction.prior_attachment_chars` | 8000 | 已交付任务的显式冻结附件超出此字符数时，下个任务以文件名和原文引用代替重复发送。0 关闭；当前任务与运行中补充保留全文。 |
| `compaction.max_summary_chars` | 16000 | 摘录摘要的字符预算 |
| `compaction.max_item_chars` | 900 | 摘要中单条记录的摘录预算。最近一条旧交办可使用要求区的余量 |

输入估算在待反馈工具结果加入、请求投影完成之后进行，包括实际messages、system和tools，使用紧凑JSON的UTF-8字节数÷4向上取整。触发后只做一次本地整理并重新构建请求，不增加摘要API。供应商reported usage独立保存，不用旧轮用量冒充当前请求大小。`/status`显示最近待发请求估算；这是近似计数。

自动整理为后续消息留出约四分之一预算。当前任务的完整输入、已接纳的补充要求和末条原生工具批次优先保留。单项内容已经超限时，仍给后续短消息留出滚动空间，避免逐轮重写摘要。模型窗口、摘要预算和任务所需近期内容应一起选择。仅由思考内容组成的最新消息，如果单独超过字符或输入阈值，且没有关联工具调用、待送达反馈或文件操作引用，会让位给先前的操作与读取结果。

只有历史字符数超限时，框架先看早期纯文字答复中的推理字段占了多少空间。若去掉部分旧推理就能保留全部可见正文和工具反馈，则先保留这些原文。原生工具批次、文件操作关联和带签名的内容块不拆开处理。仍然装不下时，继续使用历史摘要。

压缩时先为初始交办和最近几次修订预留摘录。若还有空间保留最近一条已移出窗口的交办全文，就用原话替换它的摘录。较早的已选修订仍然保留，附件只显示引用，整体摘要不扩容。原话超过可用空间时用 `recall` 和 `request:N` 查阅。

批量读写的摘要按执行顺序列出回执与脱敏后的目标。空间不足时先保留最新能放下的完整条目，再为当前交办中不同目标的近期写入留出一条摘录左右的空间，最后按时间由近到远填满剩余位置。频繁编辑同一目标不会重复占用优先位置。可用 `request:N:receipts` 回查完整操作索引。写入记录只说明当时执行成功，文件现状和验收结果需分别核对。

运行状态发生变化时，当前戳记、环境与计划随该次请求固定在历史中的原位置，恢复会话沿用已发前缀。首次压缩前后使用相同的回取协议和默认工具列表。缓存读取量看供应商返回的 usage；真实命中率也受模型、服务端缓存策略和请求间隔影响。

如需核对已经执行过的长 Python 或 shell 命令，输入 `/cmds receipt:3` 查看可用通道。命令原文被归档后，可用 `/cmds receipt:3:cmd` 查看。仅凭 `receipt:3` 回取时仍优先返回错误或输出。归档失败会在回执里注明，不应因此重复操作。

## 嵌入核心

安装包中的公开入口为`thinkflow`；仓库内开发也可从`src`导入。配置预览通过`build_agent_config`构造实际dataclass，不建立HTTP客户端，也不加载工作区提示词。`create_agent`接受已解析的配置和显式回调；不导入CLI。

```python
import asyncio
from thinkflow import create_agent, load_configuration, SessionStore, ToolSpec

async def main():
    cwd = "."
    config, sources = load_configuration(cwd).resolve()
    # 此示例使用已配置的明确模型ID；模型发现由宿主按需调用model_registry。
    config.update(enable_native_tools=True,
                  native_tools=["read", "write", "edit", "python", "project_info"])
    store = SessionStore(cwd=cwd)
    agent = create_agent(config, cwd=cwd, session_store=store)

    async def project_info(_arguments):
        return "当前项目使用Python标准库。"

    agent.tool_registry.register(ToolSpec(
        name="project_info", description="获取项目技术信息",
        parameters={"type": "object", "properties": {}}
    ), project_info)
    try:
        if store.exists():
            agent.load_snapshot(store.load())
        await agent.run("查看项目并继续当前任务。")
    finally:
        await agent.close()

asyncio.run(main())
```

只用内存配置时直接传dict给create_agent；宿主需要事件时传`event_sink`，需要授权交互时传`approval_handler`。自定义工具通过现有ToolRegistry注册，声明flow及risk，沿用现有信息合批和回执链。无需新建一套插件执行器。

要把工具和技能交给其他 CLI 或桌面用户复用，可将包目录列在 `interfaces.plugins`。[插件清单和完整示例](plugins.md)

`ToolSpec.available` 可传无参数函数，返回当前实例能否使用这项能力。例如 `available=lambda: project.is_open`。工具目录和发给模型的声明都会检查它。等待批准时若处理函数被替换或工具已停用，原批准会失效。覆盖内置工具时，注册自己的参数结构和处理函数，审批、实际执行和会话记录各自持有独立的参数副本。

工作区有多个子项目时，给 shell 或 Python 工具传 `cwd` 即可。例如 `<tf-bash id="9" cwd="packages/web" cmd="npm test" />`。这个目录只对当前调用有效，保存在审批信息、回执和调用指纹里。原生调用使用相同的参数名。

`steering_source` 是无参数异步函数，返回待补充输入列表。每项含 `prompt`（实际执行输入）与可选 `user_request`（用户原话，省略时与 prompt 一致）。宿主拥有队列。框架在响应与工具批次结算后、构建步骤之间以及等待异步验收返回后检查补充。采纳后原文进入历史，随后发出 `steering_applied` 事件。空列表不增加模型请求。取消、错误或预算停止前未取出的输入仍由宿主处理。若最后一轮后有新的停止要求，下一条自动构建命令会让位于这条要求，已采纳的输入会写入停点。

绑定 `session_store` 后，执行意图、已完成工具回执和运行终态会自动保存，原 `event_sink` 继续接收事件；载入已有快照仍由宿主显式调用。也可用 `store.bind(agent)` 为已有 agent 绑定或切换持久存储。执行日志位于快照旁的 `.execution.jsonl`，输出位于 `.outputs`。

0.9.0 在工具边界追加 `.changes.jsonl`，轮次和显式保存写完整 JSON 检查点；`store.load()` 自动合并已提交变化，再恢复未结算意图。`.index` 保存会话列表所需的小型元信息。移动活跃会话时应保留同名快照、变化日志、执行日志与输出目录；`store.save(snapshot)` 继续直接写完整快照。旧 JSON 首次保存时建立新检查点，索引可从快照重建。

工具 handler 可返回字符串、`ToolResult` 或 `ExecutionResult`。结构化结果中的失败、stdout/stderr、完整输出引用会保留到实际反馈；覆盖已有工具后 direct、tf、native 使用同一 handler，运行中新增工具会进入 `load_tools` 目录。需要实际调用 ID 的 handler 可注册 `pass_call_id=True`，接收 `handler(arguments, call_id=...)`。

### 同一响应中的判断和执行

通过 `agent.file_checks.register("starts", "首行前缀", str.startswith)` 给当前实例增加条件。CLI、SDK 和桌面共用流式执行规则。局部编辑的全文版本冲突在下一次获准继续时按权限重读。[完整示例与使用边界](conditional-execution.md)

要保证模型直接发出写入时也核对条件，可在一次 `agent.run` 上传入 `write_conditions={"release": [{"path": "review.txt", "equals": "approved"}]}`。自定义工具用 `ToolSpec(write_target="output", ...)` 声明目标参数，框架按有副作用的工具调度。[目录匹配、条件时效与扩展边界](conditional-execution.md#宿主在写入之前做决定)

CLI 和 SDK 持久存储在写入时校验快照版本。若原文件已由其他实例更新，CLI 用 `/resume` 重新载入，SDK 重新读取并装载快照后再继续。保留会话旁的 `.lock` 文件。

自定义 `--session` 路径时，在同一目录选不同的主文件名。`job.json` 与 `job.snapshot` 共享同名配套路径，程序会报告冲突。移动会话时请一起保留 `.outputs`、`.changes.jsonl`、`.execution.jsonl`、`.index` 和 history 目录。每个源会话保留最近 60 份可确认归属的历史，旧版未记载来源的归档继续保留。

切换到其他会话前先等当前运行结束。载入损坏的消息或计划、读入文件基线出错、缺少已记录的输出文件时，当前实例沿用原会话。写入条件和收尾回调在新运行中由宿主重新提供。

### 恢复中断任务

在同一工作区打开原会话，直接说「继续」。框架按原始交办和插话恢复要求，再核对未完成任务留下的文件版本。再次中断后仍可继续。新问题不会继承上一轮的一次性禁写或答复格式。延至特定阶段的约定保留在会话里。宿主的权限、回调和写入条件由当前调用决定。

在原工作区重新绑定 SessionStore 后，先加载快照。宿主可以只读查看停点。下面的调用不会自动执行旧操作。

```python
agent.load_snapshot(store.load())
pending = agent.unfinished_request()
if pending:
    print(pending["reason"], pending["request_ref"])
    print(pending["recent_writes"], pending["unknown"])
    records = agent.context.receipts_for_request(pending["request_ref"])
```

正常完成时返回 `None`。运行中留下的快照使用 `interrupted`，其他停点保留原结束原因。有中途补充时，`first_request_ref` 和 `request_ref` 分别指向这次运行的最初和最后一条交办。`recent_writes`、`unknown` 各取该范围内最近 6 项活跃回执。若宿主验收失败，`missing` 可保留最近的检查说明，最多 1,000 字符。模型不会自动收到未发送的检查说明。新任务须重新给出需要的检查和项目规则。插话后仍显示旧计划，由新指令决定是否继续。

在当前会话通过 `agent.conversation.recall("requests", query="关键词")` 查看较早要求。默认排除最新输入，方便模型跳过问题自身。宿主要包含最新一条时，用 `agent.conversation.request_hits("关键词", include_current=True)` 迭代结果。

只知道 `receipt:15` 时，可直接 `agent.context.recall("receipt:15")`。默认按错误、标准输出、标准错误、执行说明的顺序取首个可用通道，返回头中标出具体引用。没有归档输出时显示操作索引，命令正文需要显式指定通道。

用 `agent.context.recall("request:2:receipts")` 找到输出引用，再用 `agent.context.recall("receipt:15:stderr", query="缺少文件")` 定位原文。SDK 的 `receipt_history("request:2")` 按回执号迭代近期操作和已索引摘要，`offset` 按条数跳过。这里只查历史，归档摘要不能作为新的写入依据。`receipts_for_request` 仍仅返回活跃账本中的记录。旧版本已丢弃的关联无法恢复。移动会话时一并带走 `.outputs` 目录，内含原文和已封存的索引页。

### 写入前检查完整候选文件

下面给单个 SDK 实例装一条项目规则。模型若尝试把 `...kits2...` 当作字段写进 JSON，文件工具返回具体错误，原文件保持不变。校验器只看即将写入的完整字节，可以用项目自己的解析器或类型检查替换示例。

```python
import json

def validate_candidate(path, data):
    if path.suffix == ".json":
        try:
            json.loads(data)
        except json.JSONDecodeError as exc:
            return f"第 {exc.lineno} 行，第 {exc.colno} 列无法解析，请保留完整字段。"

agent.file_checks.register_write_validator(validate_candidate)
```

- 宿主在运行前注册可信的只读同步函数。入参是绝对路径 `Path` 和完整 `bytes`。按注册顺序运行，返回 `None` 放行，返回非空说明则拒绝。函数在文件工作线程持锁期间执行，应保持快速，不做写入、网络请求或模型调用。说明会进入工具反馈。
- 内置 write、append、copy 目标、edit、touch 新建文件共用这一入口。已有文件的 touch、目录操作、手工回退、shell、Python 与自定义工具自己写盘不经过此处。自定义工具需要自行调用 `agent.file_checks.validate_write(path, data)`，拒绝时抛出 `ValueError`。项目规则不进入快照，创建新实例时重新注册。
- 只校验一次操作的结果。分多次追加不完整文档会被此例拒绝，宜一次写入或使用多处 edit。语法通过仍需核对业务结果。

### 固定任务的收尾验收

`agent.last_answer` 直接提供最后一轮已确认的可见答复，保留长度续写。收尾检查可读取它来核对格式。运行未通过验收、加载快照、重置会话或开始下一任务时清空。它不写入快照。

SDK 宿主知道具体交付条件时，可以给本次 `run` 传入一个快速、只读的本地检查。返回 `None` 表示通过，返回非空字符串说明还缺什么。例如下面的任务要求精确的文件内容。

```python
from pathlib import Path

target = Path(agent.config.cwd) / "release.txt"

def check_release():
    if not target.is_file() or target.read_bytes() != b"ready\n":
        return 'release.txt 应含一行 ready，使用 LF 换行。'

await agent.run("生成只含一行 ready 的 release.txt，使用 LF 换行。",
                check_completion=check_release)
```

检查发生在工具与回执处理完、原本准备结束时。若交办明确要求运行测试，先核对已运行的结果或未执行的说明，再调用宿主检查，避免开工预告消耗业务反馈机会。回调结束后仍会核对交付文件版本。检查本身不调用模型。单个检查最多提示一次，补做后仍未通过则返回 `incomplete_response`。当前请求采用的计划明确标为 `blocked`、需要用户输入时，运行返回 `awaiting_input`。运行中采纳新的用户指令会解除原任务的检查，下一次 `run` 可以指定新的条件。

有独立交付条件时可传 `check_completion=[check_files, check_reply]`。按列表顺序在第一处不满足时提示模型。每个位置最多反馈一次，仍受总轮数、时间和自动继续预算限制。每次修正后都从头检查，避免答复改好了却把已验收的文件改坏。建议先验收文件内容，最后验收答复。

检查也可以返回可等待对象。下面把已有的只读文件检查放到工作线程，保留事件循环处理取消和用户补充的能力。

```python
import asyncio

async def check_file():
    return await asyncio.to_thread(check_release)

def check_reply():
    if agent.last_answer != "READY":
        return "请只回复 READY。"

await agent.run("生成 release.txt，内容为 ready 和一个 LF。完成后只回复 READY。",
                check_completion=[check_file, check_reply])
```

`max_run_seconds` 覆盖模型轮次、工具、等待补充和验收。同步检查会阻塞事件循环，返回后才会核对剩余时间。取消等待不会强制停止已在线程中运行的代码。需要停止编译进程时，让宿主在取消时负责终止并回收进程。宿主自己抛出的 `TimeoutError` 会原样传出。`run_finished.turns` 记录本次运行已返回的轮数，会话的 `turn_count` 同时计入开始后被取消的轮次。

默认交付检查无需开关。`delivery_verify` 额外允许构建本次涉及且声明了 `build` 脚本的 npm 包，若包下没有 `node_modules`，会先运行 `npm install`。先检查依赖包，子包变更后复核受影响的父包。构建经过注册的 shell 工具，沿用审批、取消、工作目录和回执机制。失败的包需要修复并通过复验。`auto_verify_runnable_artifacts` 跟踪已写入脚本的运行回执，例如用 bash 调用 `python report.py`。交付前再次核对脚本版本，若其他构建步骤重写了脚本，就要运行新版本。两项默认关闭。

任务需要证据时可用 `agent.context.receipts_for_request(agent.conversation.current_ref)` 查看最近一次用户输入下仍保留的回执。插话合批时按最后一条输入归类，历史档案中缺失来源的记录保持未关联。可用 `event_sink` 收集完整工具事件。文件是否真正符合要求由宿主检查内容，不能只判断有写入或答复字段齐全。[跨模型示例](../bench/workflows/stage.py)

普通 CLI 或桌面会话中，多步骤任务可以要求模型用现有任务计划记录要做的检查，完成项引用真实工具回执。没有计划、工具调用或宿主验收条件时，一句普通正文仍可能被模型当作最终答复。

本次交办采用了计划时，两次提醒之间的工具操作共同决定有没有进展。多批读取和原生调用不会被最后一条进度说明覆盖。同一读取仅换编号或通道不算新进展，读到的文件内容改变后可以继续。分别执行的追加各计一次。仅更新计划说明不会增加执行进度。插话后由新交办决定是否继续计划。

计划还在执行时，先等当前响应和命令队列结束，再判断待交付的进度文字。若单行说明的末尾至少连续 4,096 个字符由同一短语精确重复形成，又没有关闭当前步骤，按已有的进度与预算规则处理。这样可以保留已完成的操作，避免把重复预告拼进后续答复。正常的文件正文、代码示例和随后更新计划的答复仍按原顺序处理。

## 本轮依据与验证

2026-11-11固定核对Pi提交`682c7b93`：借鉴[设置分层](https://github.com/earendil-works/pi/blob/682c7b93ce3e0a52b579c2b65b4c06bb392e7180/packages/coding-agent/src/core/settings-manager.ts#L65)与[显式SDK装配](https://github.com/earendil-works/pi/blob/682c7b93ce3e0a52b579c2b65b4c06bb392e7180/packages/coding-agent/src/core/sdk.ts#L48)。Pi的资源集合及扩展热重载另有生命周期规则，本轮复用ThinkFlow现有工具入口。

完整本地parser/core及291项unittest通过，桌面15项测试通过；实际Electron验证编辑、错误保留、保存、重启及恢复默认。独立验收复核配置层级、运行中/空闲配置切换、实际请求预算和完整工具批次，并修复预算压缩后的账本起点偏移。[独立报告](reviews/configuration-20261111.md)。另从独立临时wheel实际导入公开SDK、注册并执行自定义工具、运行包内配置CLI，均通过；wheel与构建副本当轮清理，[包验证记录](evidence/configuration-package-20261111.json)。本轮未调用付费模型，不更新历史Pi对照比例；完整长任务策略对照沿[接力](archive/handoffs/efficiency-handoff.md)继续。

随后按 Pro 报告接通持久化、工具真实分发、跨协议投影和准确请求计量，验证见[本轮记录](reviews/pro-implementation-20261111.md)。
