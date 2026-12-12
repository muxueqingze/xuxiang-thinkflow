# 三阶段接力实验

每个项目连续启动三个独立进程，保留本地会话，继承上一阶段的真实磁盘状态。第一阶段出错仍继续评分。所有任务使用合成文件，模型仅使用文件操作。JSON 任务按字段和类型评分，数组保持顺序。评分器在模型进程退出后独立核对文件集合、字段、原始备注和最终答复。第一阶段要求的字段之外多一个字段也判答复失败。

## 重跑

仅手工运行。需在宿主中设置 GLM_API_KEY 或 DEEPSEEK_API_KEY。驱动通过本机临时计量端口转发请求，子进程只取得本机令牌。比较脚本复用 [Pi 客户端配置](../live_harness/run.py)，需要本机 Windows、Node.js 和对应 npm 包。命令在仓库根目录运行，每次使用不同的空输出目录。

```text
python -m bench.workflows.compare temp/paired
python -m bench.workflows.compare temp/fresh transfer
python -m bench.workflows.run temp/session1 handoff deepseek
python -m bench.workflows.run temp/session2 holdout glm,deepseek,glm
python -m bench.workflows.run temp/session3 validate glm,deepseek,glm
```

- `compare` 的任务是 handoff、holdout 和 transfer。两方同用 GLM-5.4，保持正常历史，不强制压缩，均无额外宿主验收。Pi 用原生文件工具和独立会话 ID，ThinkFlow 走 SDK 的流式工具协议。分别核对 Pi 会话中的用户消息数和 ThinkFlow 快照的请求数。进程耗时包含启动，不能代替模型延迟。每阶段最多 12 次调用、240 秒的计量窗口。
- `run` 用 ThinkFlow，第三阶段在接收新要求前显式压缩一次。可选 `TF_BENCH_SOURCE` 指定另一份含 src 的检出目录。跨模型题顺序为 GLM-5.4、DeepSeek V4 Pro、GLM-5.4。端点配置见 [run.py](run.py)。
- [handoff](handoff.py) 在第二次输入之前把预览帧数从 17 改到 23，保留长度与修改时间。要求先算总格数，再写两倍值。错误地相信旧输入会写出 136，正确结果为 184。
- [holdout](holdout.py) 要维护摄影课的申请、库存与看板。第二阶段有人工改动。首轮已作为独立题使用，后续用于定位漏写和答复偏差。
- [transfer](transfer.py) 要同步绘图器默认快捷键、个人覆盖和帮助页。独立出题后首次运行即可暴露接力问题，后续用于回归。
- `contract`、`delivery` 和 `validate` 复用摄影课题，分别加入字段检查、指定文件发生变化、写入前用 Python json.loads 检查候选内容。它们只属于此实验。分项检查不读取标准答案，不能证明文件值符合业务要求。评分仍由同一份 grade 做。应与无检查对照分开报告。

每个阶段 `result.json` 保存检查项和用量，`meter.json` 用于核实 HTTP 状态、实际响应模型和每次用量。原始会话和本地配置仅供本机排查。汇总时只取白名单统计字段。文件任务不能覆盖命令行调试、联网、真实仓库检索或人工审批。
