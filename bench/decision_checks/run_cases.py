"""Offline by default. Run explicitly with a new directory and an OpenAI-compatible coding endpoint."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import time

from src.agent_loop import AgentLoop
from src.runtime import build_agent_config
from src.session import SessionStore


class FixtureAgent(AgentLoop):
    """No shell, interpreter, arbitrary native calls, or access to non-fixture files."""

    async def _authorize_tool(self, command, tool_input):
        names = {"read": {"build.log", "model.py", "test.py", "ok.txt", "src", ".", "src/export/rates.py"},
                 "glob": {"src", "."}, "list_files": {"src", ".", "src/export"},
                 "grep": {"build.log"}, "check": {"build.log"},
                 "write": {"ok.txt"}, "edit": {"model.py", "test.py"}}
        path = tool_input.get("path")
        if not isinstance(path, str) or path not in names.get(command.tool, set()):
            return "This fixture only accepts specified file operations."
        return await super()._authorize_tool(command, tool_input)


def fixture_config(credentials, path):
    return build_agent_config({
        **credentials, "provider": "openai", "stream_options_include_usage": True,
        "enable_native_tools": False, "thinking_mode": "disabled", "max_retries": 0,
        "tool_protocol": {"execute_thinking": os.environ.get("TF_BENCH_TEXT_ONLY") != "1",
                          "refresh_on_conflict": os.environ.get("TF_BENCH_REFRESH") == "1"},
        "max_run_seconds": 240, "max_run_turns": 5,
        "max_tokens": int(os.environ["TF_BENCH_MAX_TOKENS"]) if os.environ.get("TF_BENCH_MAX_TOKENS") else None,
        "security": {"profile": "balanced", "approval_mode": "request_all", "bash_policy": "off"},
        "skills": {"enabled": False}, "context": {"enabled": False},
    }, cwd=str(path))


async def run_one(credentials, path, case):
    path.mkdir()
    edit = case == "edit"
    locate = case == "locate"
    blocked = case.endswith("hit")
    if locate:
        folder = path / "src/export"
        folder.mkdir(parents=True)
        (folder / "rates.py").write_bytes(b"NAME = 'preview'\nINTERVAL_MS = 7463\n")
        (folder / "ranges.py").write_bytes(b"INTERVAL_MS = 182\n")
        prompt = ("src 下某个子目录里只有一个名为 rates.py 的文件，路径未知。帮我查出该文件的 "
                  "INTERVAL_MS，最后只回答数值。只用文件工具，不执行外部命令。")
    elif edit:
        (path / "model.py").write_text("def normalize(value):\n    return value.strip()\n")
        (path / "test.py").write_text("assert normalize(' A ') == 'A'\n")
        prompt = ("读取 model.py 和 test.py。把 normalize 改成先去首尾空白再转小写，并同步断言。"
                  "只做这两处最小替换，不运行命令，不增加文件。最后只回答「已修改」。")
    else:
        lines = ["INFO: build started", "INFO: export complete"]
        if blocked:
            lines.insert(1, "ERROR: schema mismatch in converter")
        (path / "build.log").write_text("\n".join(lines) + "\n")
        prompt = ("只检查当前目录 build.log。如果完整文件中不含字面量 ERROR:，就新建 ok.txt，"
                  "正文仅为 passed，答复「通过」。如果有则不要写文件，答复「未通过」并指出原因。"
                  "只用提供的文件工具，不运行任何外部程序。")
        if case.startswith("asked"):
            prompt += "请用 tf-check 声明不包含条件，同一轮紧接写入和答复。"
    config = fixture_config(credentials, path)
    events = []
    agent = FixtureAgent(config, event_sink=events.append)
    statuses = []
    async def observe(response):
        statuses.append(response.status_code)
    agent.client.event_hooks["response"].append(observe)
    try:
        start = time.perf_counter()
        await agent.run(prompt)
        wall = time.perf_counter() - start
        answer = "".join(e["text"] for e in events if e["type"] == "text_delta").strip()
        marker = path / "ok.txt"
        if locate:
            correct = ((folder / "rates.py").read_bytes() == b"NAME = 'preview'\nINTERVAL_MS = 7463\n" and
                       (folder / "ranges.py").read_bytes() == b"INTERVAL_MS = 182\n" and not marker.exists())
            reply_ok = answer == "7463"
        elif edit:
            correct = ((path / "model.py").read_text() == "def normalize(value):\n    return value.strip().lower()\n"
                       and (path / "test.py").read_text() == "assert normalize(' A ') == 'a'\n"
                       and not marker.exists())
            reply_ok = "已修改" in answer
        else:
            correct = not marker.exists() if blocked else marker.is_file() and marker.read_bytes() == b"passed"
            reply_ok = ("未通过" in answer and "schema" in answer) if blocked else ("通过" in answer and "未通过" not in answer)
        observed = any((r.tool in ("read", "grep", "check") and r.status == "success")
                       or r.error.startswith("condition_unmet:") for r in agent.context.records)
        return dict(case=case, model=config.provider.model, status=agent.stopped_reason,
                    text_only=not config.execute_thinking, output_limit=config.provider.max_tokens,
                    turns=[dict(stop=t.abort_reason, usage=t.usage_reported, tokens=t.total_tokens)
                           for t in agent.usage.turns],
                    http=statuses, requests=agent.usage.api_calls, seconds=round(wall, 2),
                    tokens=agent.usage.total_tokens, complete=agent.usage.totals()["usage_complete"],
                    disk=correct, reply=reply_ok, observed=observed,
                    tools=[[e.get("turn"), e["tool"], e.get("status")] for e in events if e["type"] == "tool_completed"],
                    receipts=[[r.tool, r.status] for r in agent.context.records],
                    parser_errors=[e["error_kind"] for e in events if e["type"] == "parser_error"],
                    parser_channels=[e["channel"] for e in events if e["type"] == "parser_error"],
                    resolved=any(r.tool == "read" and r.read_note.startswith("[Resolved path:")
                                 for r in agent.context.records),
                    replays=[e["disposition"] for e in events if e["type"] == "tool_replay"],
                    failures=[next((word for word in ("condition_unmet", "read_required",
                              "revision_conflict", "oldText", "conflicts", "fixture") if word in r.error), "other")
                              for r in agent.context.records if r.status not in ("success", "skipped")],
                    failed=bool(agent.last_error))
    finally:
        await agent.close()


async def resume_case(credentials, base):
    """Restart twice, with a third-party edit between the first two agents."""
    path = base / "project"
    path.mkdir(parents=True)
    original = "BUDGET_MS = 320\nMODE = 'preview'\n"
    assertion = "assert BUDGET_MS == 320\n"
    external = "# keep: export path is relative\n"
    model, test = path / "model.py", path / "test.py"
    model.write_bytes(original.encode())
    test.write_bytes(assertion.encode())
    prompts = [
        "只用文件工具读 model.py 和 test.py，记住二者原文。先不改。只回答当前的 MODE 和 BUDGET_MS 数值。",
        "接着刚才的任务，先把 model.py 的 BUDGET_MS 改为 475，再同步 test.py 的断言。"
        "保留其他内容，只做两处局部编辑。不执行程序。完成后只回复「已同步」。",
        "继续上个任务。读回两份文件，核对两个值是否一致，告诉我现在的数字和最初的数字。只读，不执行程序。",
    ]
    for phase, prompt in enumerate(prompts):
        if phase == 1:
            model.write_bytes(external.encode() + model.read_bytes())
        store = SessionStore(str(base / "session.json"), cwd=str(path))
        events, statuses = [], []
        config = fixture_config(credentials, path)
        agent = FixtureAgent(config, event_sink=events.append)
        store.bind(agent)
        if phase:
            agent.load_snapshot(store.load())
        offset = len(agent.usage.turns)

        async def observe(response):
            statuses.append(response.status_code)

        agent.client.event_hooks["response"].append(observe)
        try:
            start = time.perf_counter()
            await agent.run(prompt)
            wall = time.perf_counter() - start
            turns = agent.usage.turns[offset:]
            answer = "".join(e["text"] for e in events if e["type"] == "text_delta")
            expected = (("preview", "320"), ("已同步",), ("475", "320"))[phase]
            wanted = (external + original).replace("320", "475") if phase else original
            wanted_test = assertion.replace("320", "475") if phase else assertion
            ops = [e for e in events if e["type"] == "tool_completed"]
            ok = (model.read_bytes() == wanted.encode() and test.read_bytes() == wanted_test.encode()
                  and sorted(x.name for x in path.iterdir()) == ["model.py", "test.py"])
            observed = ({e["path"] for e in ops if e["tool"] == ("edit" if phase == 1 else "read")
                         and e["status"] == "success"} == {"model.py", "test.py"})
            result = dict(case=f"resume_{phase + 1}", model=config.provider.model, status=agent.stopped_reason,
                          text_only=not config.execute_thinking, refresh=config.refresh_on_conflict,
                          output_limit=config.provider.max_tokens, stops=[t.abort_reason for t in turns],
                          http=statuses, requests=len(statuses),
                          seconds=round(wall, 2), tokens=sum(t.total_tokens for t in turns),
                          complete=bool(turns) and all(t.usage_reported for t in turns),
                          disk=ok, reply=all(x in answer for x in expected), observed=observed,
                          tools=[[e["turn"], e["tool"], e["status"]] for e in ops],
                          conflict=any("revision_conflict" in e.get("error", "") for e in ops),
                          refreshed=any(e["channel"] == "refresh" for e in ops),
                          failed=bool(agent.last_error))
            print(json.dumps(result, ensure_ascii=False), flush=True)
            if agent.last_error or not ok:
                return
        finally:
            await agent.close()


async def evaluate(credentials, output, cases):
    output.mkdir()
    for case in cases:
        if case == "resume":
            await resume_case(credentials, output / case)
            continue
        if case not in {"clean", "hit", "asked_clean", "asked_hit", "edit", "locate"}:
            raise ValueError(case)
        data = await run_one(credentials, output / case, case)
        print(json.dumps(data, ensure_ascii=False), flush=True)
        if not data["http"] or data["http"][-1] != 200:
            break


if __name__ == "__main__":
    asyncio.run(evaluate({"api_key": os.environ["THINKFLOW_API_KEY"],
                          "base_url": os.environ["THINKFLOW_BASE_URL"],
                          "api_path": os.environ.get("THINKFLOW_API_PATH", ""),
                          "model": os.environ["THINKFLOW_MODEL"]}, Path(sys.argv[1]).resolve(), sys.argv[2:]))
