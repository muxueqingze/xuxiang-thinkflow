"""Offline rolling receipt probe. Compare source trees using the same Python and temp volume.

The seed is synthetic. New tools go through AgentLoop and its bound session observer.
The final checkpoint is reopened before turn_finished can fold the delta into the base.
"""
import argparse
import asyncio
import json
import os
from pathlib import Path
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

import httpx


def milliseconds(start):
    return round((perf_counter() - start) * 1000, 3)


def offline(request):
    raise AssertionError("The persistence probe must not call a model")


async def measure(count):
    from src.agent_loop import AgentConfig, AgentLoop
    from src.context import _command_hash
    from src.executor import ExecutionResult
    from src.parser import Command
    from src.provider import ProviderConfig
    from src.session import SessionStore

    with TemporaryDirectory(prefix="thinkflow-long-") as directory, \
            patch.dict(os.environ, THINKFLOW_HOME=str(Path(directory) / "home")):
        root = Path(directory)
        path = root / "session.json"

        def open_agent(store):
            config = AgentConfig(cwd=directory, provider=ProviderConfig(model="fixture", enable_native_tools=False))
            client = httpx.AsyncClient(transport=httpx.MockTransport(offline), trust_env=False)
            with patch.object(AgentLoop, "_new_http_client", return_value=client):
                agent = AgentLoop(config, event_sink=lambda _: None)
            store.bind(agent)
            return agent

        store = SessionStore(str(path), cwd=directory)
        agent = open_agent(store)
        checkpoint_sizes, delta_sizes, snapshot_times = [], [], []
        write_json = SessionStore._write_json_atomic
        append_changes = SessionStore._append_changes
        snapshot = agent.to_snapshot

        def checkpoint(target, data):
            write_json(target, data)
            if target == path:
                checkpoint_sizes.append(target.stat().st_size)

        def delta(instance, changes):
            before = instance.changes_path.stat().st_size
            append_changes(instance, changes)
            delta_sizes.append(instance.changes_path.stat().st_size - before)

        def timed_snapshot(*args, **kwargs):
            start = perf_counter()
            result = snapshot(*args, **kwargs)
            snapshot_times.append(milliseconds(start))
            return result

        async def touch(index):
            command = Command(str(count + index + 1), "touch", path=f"real{index}.txt")
            offset = len(delta_sizes)
            start = perf_counter()
            result = await agent._execute_command(command)
            duration = milliseconds(start)
            assert result.success, result.error
            assert (root / command.path).read_bytes() == b""
            return duration, sum(delta_sizes[offset:])

        try:
            # One user request per ten receipts. Compact repeatedly, preserving request:1.
            for i in range(count):
                if i % 10 == 0:
                    request = f"User task {i} look again"
                    agent.context.current_request = agent.conversation.record_request(
                        len(agent.messages), request, request)
                    agent.messages.extend([{"role": "user", "content": request},
                                           {"role": "assistant", "content": f"Synthetic reply {i}"}])
                    if i and i % 500 == 0:
                        agent.compact(force=True)
                cmd = Command(str(i + 1), "touch", path=f"item-{i}.txt")
                agent._remember_command(cmd.id, _command_hash(cmd))
                agent.context.record(cmd, ExecutionResult(True, "touch", path=cmd.path))
                agent.context.records[-1].injected = 1
            agent.compact(force=True)
            metrics = {"seed_receipts": count, "seed_compactions": agent.compaction_count,
                       "seed_messages": len(agent.messages), "requests": len(agent.conversation.requests)}
            with (patch.object(SessionStore, "_write_json_atomic", staticmethod(checkpoint)),
                  patch.object(SessionStore, "_append_changes", delta),
                  patch.object(agent, "to_snapshot", timed_snapshot)):
                start = perf_counter()
                agent.events.emit("turn_started", request_ref=agent.conversation.current_ref)
                metrics["first_turn_start_ms"] = milliseconds(start)
                metrics["base_bytes"] = path.stat().st_size
                snapshot_times.clear()
                batch = [await touch(i) for i in range(3)]
                metrics.update(touch_ms=[time for time, _ in batch],
                               touch_median_ms=median(time for time, _ in batch),
                               touch_delta_bytes=[size for _, size in batch],
                               snapshot_calls=len(snapshot_times),
                               snapshot_ms_per_touch=round(sum(snapshot_times) / len(batch), 3))
                start = perf_counter()
                agent.events.emit("turn_finished")
                metrics["first_turn_finish_ms"] = milliseconds(start)
                start = perf_counter()
                agent.events.emit("turn_started", request_ref=None)
                agent.compact(force=False)
                agent._append_pending_injection()
                metrics["next_turn_prepare_ms"] = milliseconds(start)
                metrics["next_touch_ms"], metrics["next_touch_delta_bytes"] = await touch(3)
            metrics.update(checkpoint_bytes=sum(checkpoint_sizes), checkpoints=len(checkpoint_sizes),
                           delta_bytes=sum(delta_sizes), journal_bytes=store.journal_path.stat().st_size)
        finally:
            store.unbind()
            await agent.close()

        # Fresh objects read only the persisted checkpoint, deltas and execution journal.
        reopened = SessionStore(str(path), cwd=directory)
        restored = open_agent(reopened)
        try:
            start = perf_counter()
            restored.load_snapshot(reopened.load())
            metrics["restore_ms"] = milliseconds(start)
            last = restored.context.records[-1]
            assert (last.id, last.tool, last.path, last.status) == (str(count + 4), "touch", "real3.txt", "success")
            assert last.evidence_ref == f"receipt:{count + 4}"
            assert last.request_ref == f"request:{metrics['requests']}"
            assert (root / last.path).read_bytes() == b""
            assert restored.conversation.original_text("request:1") == "User task 0 look again"
            assert len(restored.context.records) + restored.context.archived_records == count + 4
            metrics.update(archived=restored.context.archived_records, last_receipt=last.evidence_ref,
                           disk_and_receipt_verified=True)
        finally:
            reopened.unbind()
            await restored.close()
        return metrics


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--counts", type=int, nargs="+", default=[32, 1024, 4096])
    args = parser.parse_args()
    source = args.source.resolve()
    if not (source / "src" / "session.py").is_file():
        parser.error("--source must be a ThinkFlow repository root")
    if any(n < 1 for n in args.counts):
        parser.error("--counts must be positive")
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(source))
    groups = [asyncio.run(measure(n)) for n in args.counts]
    print(json.dumps({"source": str(source), "groups": groups}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
