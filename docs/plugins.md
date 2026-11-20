# 本地插件

插件是一个可复制的目录。CLI、SDK 和 Desktop 都从同一份 `thinkflow-plugin.json` 注册工具。默认插件列表为空。启用时读取清单，第一次实际调用才启动命令进程。

## 一个能用的插件

在工作区创建 `tools/locale-check/`，放入以下两个文件。`thinkflow-plugin.json` 声明一个工具，用于对比两份扁平 JSON 语言包的键。

```json
{
  "api_version": 1,
  "name": "locale-check",
  "tools": [{
    "name": "locale_diff",
    "description": "对照两份 JSON 语言包，返回译文缺少和多出的键。",
    "parameters": {
      "type": "object",
      "properties": {
        "source": {"type": "string"},
        "translation": {"type": "string"}
      },
      "required": ["source", "translation"]
    },
    "command": ["python", "./compare.py"]
  }]
}
```

`compare.py` 从标准输入读取一次调用的参数。相对文件名从当前工作区解析。

```python
import json
import sys
from pathlib import Path

args = json.load(sys.stdin)
source = json.loads(Path(args["source"]).read_text(encoding="utf-8"))
translation = json.loads(Path(args["translation"]).read_text(encoding="utf-8"))
print(json.dumps({
    "missing": sorted(source.keys() - translation.keys()),
    "extra": sorted(translation.keys() - source.keys()),
}, ensure_ascii=False))
```

将下面的配置合入工作区的 `.thinkflow/config.json`。Desktop 的 **设置 → 工具 → 配置本地插件** 会把目录列表保存到桌面用户设置。若要在多个工作区使用同一份插件，填插件的绝对路径。SDK 可把同一配置传给 `create_agent(config, cwd=...)`。

```json
{"interfaces": {"plugins": ["./tools/locale-check"]}}
```

在 CLI 重新启动后用 `/interfaces` 查看已加载的包。发送“用 locale_diff 对比 en.json 与 zh.json”。默认文本协议的调用形状如下。

```xml
<tf-locale_diff id="1">{"source":"en.json","translation":"zh.json"}</tf-locale_diff>
```

插件命令沿用外部工具的授权模式和成功／失败回执。需要本次输出才能作出下一步判断时，模型收到回执后继续。开启原生工具的宿主也可经 `load_tools` 按需开放，或把名称列入 `native_tools`。对插件工具，显式允许／禁用名单同时作用于原生和文本调用。

## 接口约定

- `interfaces.plugins` 是启用目录的有序列表。相对路径从工作区解析，跨项目复用可填绝对路径。移除条目并重新启动 CLI 或保存桌面设置即可停用。会话恢复时使用当下启用的插件。
- v1 要求 `api_version: 1` 和唯一的包名。工具名在会话内唯一，由小写字母开头，可含小写字母、数字与下划线。与已有工具重名时会指出发生冲突的清单。
- `command` 是参数数组。以 `./` 开头的参数从插件目录解析，工具进程的工作目录仍是用户工作区。Python 插件使用 `["python", "./入口.py", ...]` 即可导入同目录的模块。Windows Desktop 自带 Python，依赖额外库时可用 `THINKFLOW_PYTHON` 指向已装依赖的解释器。其他命令使用宿主可找到的程序。
- 每次调用输入一个 UTF-8 JSON 对象；标准输出提供结果，退出码和标准错误进入实际回执。可选 `timeout_seconds` 默认 120 秒，取消与输出截取沿用现有执行器。插件代码运行于本机，启用的目录应来自您信任的作者。
- 包可附带 `skills/<名称>/SKILL.md`，也可仅分发技能。启用技能发现时走现有的索引、命名优先级与按需读取机制，技能正文不会自动加入系统提示。

需要进程内异步处理器、动态描述或调用 ID 的 Python 宿主，可以继续使用 SDK 的 `ToolSpec` 和 `ToolRegistry`。[SDK 工具示例](configuration.md)
