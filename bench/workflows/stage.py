"""One process per stage, including a real reload of the previous checkpoint."""
import asyncio
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, os.environ["BENCH_SOURCE"])
from src import SessionStore, create_agent


def json_candidate(path: Path, data: bytes):
    if path.suffix == ".json":
        try:
            json.loads(data)
        except json.JSONDecodeError as exc:
            return f"候选 JSON 第 {exc.lineno} 行第 {exc.colno} 列无法解析。请写完整字段，不要用省略号。"
        except UnicodeDecodeError:
            return "候选 JSON 无法解码，请使用 UTF-8。"


async def run():
    events = []
    stage = int(sys.argv[1])
    work = str(Path.cwd())
    store = SessionStore(os.environ["BENCH_SESSION"], cwd=work)
    config = dict(base_url=os.environ["BENCH_URL"], api_key=os.environ["BENCH_API_KEY"],
                  model=os.environ["BENCH_MODEL"], provider="openai", stream_options_include_usage=True,
                  thinking_mode="enabled", reasoning_effort="high", max_run_turns=12, max_run_seconds=240,
                  context={"enabled": False}, interfaces={"skills": {"enabled": False}},
                  compaction={"keep_recent_messages": 2, "max_item_chars": 500, "max_summary_chars": 3200},
                  security={"profile": "balanced", "approval_mode": "request_all", "bash_policy": "off"})
    agent = create_agent(config, cwd=work, event_sink=events.append, session_store=store)
    try:
        if stage > 1:
            agent.load_snapshot(store.load())
        if os.environ.get("BENCH_VALIDATE_JSON") == "1":
            agent.file_checks.register_write_validator(json_candidate)
        before = len(agent.conversation.requests)
        assert before == stage - 1
        compacted = False
        if stage == 3 and os.environ["BENCH_COMPACT"] == "1":
            compacted = agent.compact(force=True).changed
        # The host may check field names and declared deliverables. Values are graded after exit.
        fields = os.environ.get("BENCH_REPLY_KEYS")
        before_files = {name: Path(name).read_bytes() for name in os.environ["BENCH_CHANGED_FILES"].split(",") if name}
        validations = []

        def check_files():
            unchanged = [name for name, old in before_files.items()
                         if not Path(name).is_file() or Path(name).read_bytes() == old]
            if unchanged:
                validations.append(dict(valid=False, unchanged=unchanged,
                                        tools=sum(e["type"]=="tool_completed" for e in events)))
                return (f"还没有更新 {', '.join(unchanged)}。按本次要求检查并补齐这些文件，保留已完成的修改。"
                        f"最后只回复含 {fields} 这些字段的 JSON 对象。")

        def check_fields():
            try:
                reply = json.loads(agent.last_answer or "")
            except json.JSONDecodeError:
                reply = None
            valid = isinstance(reply, dict) and set(reply) == set(fields.split(","))
            validations.append(dict(valid=valid, unchanged=[], tools=sum(e["type"]=="tool_completed" for e in events)))
            if not valid:
                return f"只修正回复格式。仅回复含 {fields} 这些字段的 JSON 对象。不要重复执行文件操作。"

        checks = [check_files, check_fields] if before_files else check_fields if fields else None
        await agent.run(sys.stdin.read(), check_completion=checks)
        saved = store.load()
        assert len(saved["conversation"]["requests"]) == stage
        print(json.dumps(dict(stage=stage, answer=agent.last_answer or "", reason=agent.stopped_reason,
              session_id=saved["session_id"], prior_requests=before, compacted=compacted,
              error=bool(agent.last_error), validations=validations, tools=[[e["turn"], e["tool"], e["status"]]
                  for e in events if e["type"] == "tool_completed"],
              rejected_writes=sum(e["type"] == "tool_completed" and e["error"].startswith("write_rejected:")
                                  for e in events),
              parser_errors=[e["error_kind"] for e in events if e["type"] == "parser_error"],
              workspace_changes=sum(e["type"] == "workspace_changed" for e in events))))
    finally:
        await agent.close()


if __name__ == "__main__":
    asyncio.run(run())
