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
    if os.environ["BENCH_PRESSURE"] == "1":
        config["compaction"].update(max_summary_chars=1600, max_item_chars=260, max_messages=10)
    agent = create_agent(config, cwd=work, event_sink=events.append, session_store=store)
    try:
        seeded = int(os.environ["BENCH_SEED_COUNT"])
        if stage == 0:
            # Synthetic setup only. No model, tool, or grader participates here.
            inputs = json.loads(sys.stdin.read())
            for index, text in enumerate(inputs, 1):
                agent.conversation.record_request(len(agent.messages), text, text)
                agent.messages.extend([{"role":"user", "content":text}, {"role":"assistant", "content":"已记录。"}])
                if index % 12 == 0:
                    agent.compact(force=True)
            if os.environ.get("BENCH_RECEIPTS") == "1":
                sys.path.insert(1, str(Path(__file__).resolve().parents[2]))
                from bench.workflows.receipts import seed_operations
                seed_operations(agent)
            store.save(agent.to_snapshot(), history=False)
            print(json.dumps(dict(session_id=agent.session_id, count=len(agent.conversation.requests),
                                  compactions=agent.compaction_count)))
            return
        if stage > 1 or seeded:
            agent.load_snapshot(store.load())
        if os.environ.get("BENCH_VALIDATE_JSON") == "1":
            agent.file_checks.register_write_validator(json_candidate)
        if filename := os.environ.get("BENCH_WRITE_TARGET"):
            target = Path(work) / filename

            def accept_path(path: Path, _data: bytes):
                if path != target:
                    return f"本阶段仅修改 {filename}。其他文件请保留原样，已完成的操作无需重做。"

            agent.file_checks.register_write_validator(accept_path)
        before = len(agent.conversation.requests)
        assert before == seeded + stage - 1
        compacted = False
        if os.environ["BENCH_COMPACT"] == "1":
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
        if os.environ.get("BENCH_REEL_PUBLIC") == "1":
            # The driver and the SDK under test can live in different checkouts.
            sys.path.insert(1, str(Path(__file__).resolve().parents[2]))
            from bench.workflows.reel import public_check, check_answer

            async def check_examples():
                diagnostic = await asyncio.to_thread(public_check, Path(work), stage)
                validations.append(dict(check="examples", valid=diagnostic is None,
                                        tools=sum(e["type"] == "tool_completed" for e in events)))
                return diagnostic

            async def check_calculation():
                diagnostic = await asyncio.to_thread(check_answer, Path(work), stage, agent.last_answer or "")
                validations.append(dict(check="answer", valid=diagnostic is None,
                                        tools=sum(e["type"] == "tool_completed" for e in events)))
                return diagnostic

            checks = [check_examples, check_calculation]
        await agent.run(sys.stdin.read(), check_completion=checks)
        saved = store.load()
        assert len(saved["conversation"]["requests"]) == seeded + stage
        extra = {}
        if os.environ.get("BENCH_RECEIPTS") == "1":
            extra["used_refs"] = [r.ref for r in agent.context.receipts_for_request(agent.conversation.current_ref)
                                  if r.tool == "recall" and r.status == "success"]
        print(json.dumps(dict(stage=stage, answer=agent.last_answer or "", reason=agent.stopped_reason,
              session_id=saved["session_id"], prior_requests=before, compacted=compacted,
              compactions=agent.compaction_count, history_chars=agent.message_stats()["chars"],
              error=bool(agent.last_error), validations=validations, tools=[[e["turn"], e["tool"], e["status"]]
                  for e in events if e["type"] == "tool_completed"],
              rejected_writes=sum(e["type"] == "tool_completed" and e["error"].startswith("write_rejected:")
                                  for e in events),
              parser_errors=[e["error_kind"] for e in events if e["type"] == "parser_error"],
              workspace_changes=sum(e["type"] == "workspace_changed" for e in events), **extra)))
    finally:
        await agent.close()


if __name__ == "__main__":
    asyncio.run(run())
