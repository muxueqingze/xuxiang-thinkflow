"""Opt-in local persistence workload. Synthetic receipts, real disk, no network calls."""
from __future__ import annotations

import asyncio
from collections import defaultdict
import json
from pathlib import Path
import statistics
import sys
import time
from unittest.mock import patch

from src import Command, ExecutionResult, SessionStore
from src.context import ContextManager
from src.conversation import ConversationContext
from src.desktop_receipts import receipt_view
from src.output_store import OutputStore


def timed(fn):
    started = time.perf_counter()
    result = fn()
    return result, round((time.perf_counter() - started) * 1000, 3)


async def measure(root: Path):
    root.mkdir(parents=True)
    store = SessionStore(str(root / "base.json"), cwd=str(root))
    outputs = OutputStore(store.output_dir)
    ctx = ContextManager(output_store=outputs)
    history = ConversationContext()
    expected = defaultdict(list)

    def fill(stop, first_request, per_request=0):
        start = ctx.next_receipt_ref
        for number in range(start, stop+1):
            owner = first_request + ((number-start)//per_request if per_request else 0)
            if owner > len(history.requests):
                note = f"按导出单保留原字段 {owner}"
                history.record_request(owner, note, note)
            ctx.current_request = f"request:{owner}"
            expected[owner].append(number)
            path = f"results/片段-{number:06d}.txt"
            if number % 128 == 5:
                ctx.record(Command(str(number), "read", path=path),
                           ExecutionResult(True, "read", content=f"ACK {number}\r\n"))
            else:
                ctx.record(Command(str(number), "touch", path=path), ExecutionResult(True, "touch"))
            ctx.records[-1].injected = 1

    def snapshot():
        return dict(session_id="segmented", conversation=history.to_dict(),
                    outputs=outputs.to_dict(), context=ctx.to_dict())

    fill(4225, 1, 32)
    first = ctx.recall("request:1:receipts", limit=200000)
    ctx.compact_history(protected_ids={"2", "120", "510"})
    assert ctx.recall("request:1:receipts", limit=200000) == first
    assert "ACK 5" in ctx.recall("receipt:5:stdout")

    # Request 134 is much longer than the window. Old plan evidence
    # deliberately leaves the window out of order during and after it.
    pins = {"2", "120", "510", "10011", "30220", "67400"}
    releases = {53248: "120", 81920: "10011", 114688: "2"}
    for stop in range(8192, 135169, 4096):
        if stop <= 73728:
            fill(stop, 134)
        else:
            fill(stop, len(history.requests)+1, 32)
        if stop in releases:
            pins.remove(releases[stop])
        ctx.compact_history(protected_ids=pins)
    _, save = timed(lambda: store.save(snapshot(), history=False))
    baseline = store.path.stat().st_size
    fill(135179, len(history.requests))
    ctx.compact_history(protected_ids=pins)
    _, update = timed(lambda: store.save(snapshot(), history=False, incremental=True))
    delta = store.changes_path.stat().st_size

    def reopen():
        saved = SessionStore(str(store.path), cwd=str(root)).load()
        restored = OutputStore(store.output_dir)
        restored.load(saved["outputs"], verify=True)
        return ContextManager.from_dict(saved["context"], output_store=restored)

    restored, load = timed(reopen)
    assert len(restored.records) + restored.archived_records == 135179
    assert restored.next_receipt_ref == 135180
    index = restored.receipt_index
    print(json.dumps(dict(active=len(restored.records), archived=restored.archived_records,
                          requests=len(expected), pages=len(index.pages), tail=len(index.tail),
                          index_bytes=len(json.dumps(index.to_dict(), separators=(",", ":")).encode()),
                          page_bytes=sum(restored.outputs.entries[p.blob]["bytes"] for p in index.pages),
                          checkpoint_bytes=baseline, delta_bytes=delta, save_ms=save, update_ms=update, load_ms=load)))
    for owner in (1, 4, 16, 133, 134, 135, 234, len(expected)-100, len(expected)):
        refs = [r.evidence_ref for r in restored.receipt_history(f"request:{owner}")]
        assert refs == [f"receipt:{i}" for i in expected[owner]]

    sample = expected[134]
    for offset in (0, 48, 456, 4096, 19600, 32768, len(sample)-49, len(sample)-17):
        times = []
        for _ in range(3):
            with patch.object(restored.outputs, "path_for", wraps=restored.outputs.path_for) as reads:
                start = time.perf_counter()
                view = await receipt_view(restored, "request:134", conversation=history, related_offset=offset)
                times.append((time.perf_counter()-start)*1000)
            assert [r["ref"] for r in view["related"]] == [f"receipt:{i}" for i in sample[offset:offset+48]]
        print(json.dumps(dict(offset=offset, median_ms=round(statistics.median(times), 3), pages=reads.call_count)))

    for key in ("receipt:5", "#5", "receipt:19909", "receipt:70528", "#70528", "receipt:135179"):
        with patch.object(restored.outputs, "path_for", wraps=restored.outputs.path_for) as reads:
            record, elapsed = timed(lambda: restored.resolve_receipt(key))
        assert record.id == key.removeprefix("#").removeprefix("receipt:")
        print(json.dumps(dict(key=key, ms=elapsed, pages=reads.call_count)))


if __name__ == "__main__":
    asyncio.run(measure(Path(sys.argv[1]).resolve()))
