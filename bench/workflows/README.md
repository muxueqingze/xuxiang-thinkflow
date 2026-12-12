# 跨进程接力实验

每个阶段启动独立进程，保留本地会话，继承上一阶段的真实磁盘状态。第一阶段出错仍继续评分。所有任务使用合成文件，模型仅使用文件操作与本地会话检索。JSON 任务按字段和类型评分，数组保持顺序。评分器在模型进程退出后独立核对文件集合、字段、原始备注和最终答复。要求的字段之外多一个字段也判答复失败。

## 十阶段接力与旧要求检索

2026-12-12 在 Windows 上实测，使用同一 GLM-5.4。所有阶段分别评分文件、答复与是否正常结束。以下结果来自开发期间冻结的运行时。后续修正提交流程中未发送验收信息的隔离、桌面原文回查和快照编码，分别用本地回归复核。

| 项目 | 运行方式 | 合格 | 请求 | 总 token |
|---|---|---:|---:|---:|
| 声音节目 | Pi 1.9.0 常规接力 | 10/10 | 44 | 240,988 |
| 声音节目 | ThinkFlow 常规接力 | 10/10 | 22 | 100,276 |
| 声音节目 | bc2e195 强制压缩 | 10/10 | 28 | 77,135 |
| 声音节目 | 新版强制压缩 | 10/10 | 24 | 65,211 |
| 历史检索 | bc2e195 | 0/2 | 15 | 124,901 |
| 历史检索 | 新版 | 2/2 | 4 | 13,685 |

- [声音节目](season.py)每次交办都重启进程，含人工改卡、素材更新、播放次序调整及初稿约定。前九阶段分别对照本阶段开工前文件，第十阶段核对全部定稿卡、只读资料和最终答复。常规组不手动压缩。强压组从第三阶段开始，每次入场前尝试压缩，保留最近 2 条消息，摘要上限 1600 字符，消息数上限 10。实际压缩次数还包括自动触发，以 compactions 为准。
- [历史检索](archive.py)先在本机生成 264 条合成历史，逐批压缩 22 次并写入快照。历史中的确认语为固定文本。随后由两个独立的真实模型进程处理不同的关键词，辨别初稿、修改、撤回和相邻项目。第一题旧版达到轮次上限，第二题返回了答复但文件与答复均不符合要求。这里没有模拟 264 次模型调用。
- 这些任务使用实际模型及文件工具，不能外推为所有代码仓库的性能。正常接力与强制压缩分别比较。各运行的缓存、启动耗时和模型输出存在差异。
- [持久化探针](../persistence_20261111/long_session.py)单独测量 32、1024、4096 条种子回执。只统计实际会话文件和日志的逻辑写入字节，不含索引或设备层写入。真实进程退出窗口另见 [test_crash_handoff](../../tests/test_crash_handoff.py)。

## 重跑

仅手工运行。需在宿主中设置 GLM_API_KEY 或 DEEPSEEK_API_KEY。驱动通过本机临时计量端口转发请求，子进程只取得本机令牌。比较脚本复用 [Pi 客户端配置](../live_harness/run.py)，需要本机 Windows、Node.js 和对应 npm 包。命令在仓库根目录运行，每次使用不同的空输出目录。

```text
python -m bench.workflows.compare temp/paired
python -m bench.workflows.compare temp/season-pair season
python -m bench.workflows.run temp/season-pressure season glm
python -m bench.workflows.run temp/archive-lookup archive glm
python bench/persistence_20261111/long_session.py --source . --counts 32 1024 4096
python -m bench.workflows.compare temp/fresh transfer
python -m bench.workflows.run temp/session1 handoff deepseek
python -m bench.workflows.run temp/session2 holdout glm,deepseek,glm
python -m bench.workflows.run temp/session3 validate glm,deepseek,glm
```

- `compare` 默认运行 handoff、holdout 和 transfer，可显式指定 season。两方同用 GLM-5.4，保持正常历史，不强制压缩，均无额外宿主验收。Pi 用原生文件工具和独立会话 ID，ThinkFlow 走 SDK 的流式工具协议。分别核对 Pi 会话中的用户消息数和 ThinkFlow 快照的请求数。进程耗时包含启动，不能代替模型延迟。每阶段最多 12 次调用、240 秒的计量窗口。
- `run` 用 ThinkFlow，第三阶段在接收新要求前显式压缩一次。可选 `TF_BENCH_SOURCE` 指定另一份含 src 的检出目录。跨模型题顺序为 GLM-5.4、DeepSeek V4 Pro、GLM-5.4。端点配置见 [run.py](run.py)。
- [handoff](handoff.py) 在第二次输入之前把预览帧数从 17 改到 23，保留长度与修改时间。要求先算总格数，再写两倍值。错误地相信旧输入会写出 136，正确结果为 184。
- [holdout](holdout.py) 要维护摄影课的申请、库存与看板。第二阶段有人工改动。首轮已作为独立题使用，后续用于定位漏写和答复偏差。
- [transfer](transfer.py) 要同步绘图器默认快捷键、个人覆盖和帮助页。独立出题后首次运行即可暴露接力问题，后续用于回归。
- `contract`、`delivery` 和 `validate` 复用摄影课题，分别加入字段检查、指定文件发生变化、写入前用 Python json.loads 检查候选内容。它们只属于此实验。分项检查不读取标准答案，不能证明文件值符合业务要求。评分仍由同一份 grade 做。应与无检查对照分开报告。

每个阶段 `result.json` 保存检查项和用量，`meter.json` 用于核实 HTTP 状态、实际响应模型和每次用量。原始会话和本地配置仅供本机排查。汇总时只取白名单统计字段。文件任务不能覆盖命令行调试、联网、真实仓库检索或人工审批。
