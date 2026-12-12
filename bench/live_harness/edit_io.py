"""Opt-in file edit comparison. Run from a checkout with a fresh results directory."""
import asyncio
import json
from pathlib import Path
import sys
import time

from src import Command, Executor
from src.changes import ChangeStore


def fixture(size):
    pairs = [{"old_text": f"gain_{i}=12", "new_text": f"gain_{i}=24"} for i in range(8)]
    def content(field):
        return b"".join((pair[field] + "\n").encode().ljust(size // len(pairs) - 1, b" ") + b"\n"
                        for pair in pairs)
    return content("old_text"), content("new_text"), pairs


async def measure(path, size, batch):
    before, expected, pairs = fixture(size)
    path.mkdir(parents=True)
    target = path / "mix.ini"
    target.write_bytes(before)
    receipts = ChangeStore(path / "receipts", path)
    executor = Executor(cwd=str(path), change_store=receipts)
    commands = ([Command("1", "edit", path=target.name, edits=pairs)] if batch else
                [Command(str(i), "edit", path=target.name, **pair) for i, pair in enumerate(pairs, 1)])
    try:
        baseline = await executor.read(target.name)
        assert baseline.success and not baseline.truncated
        started = time.perf_counter_ns()
        for command in commands:
            result = await executor.execute(command)
            if not result.success:
                raise RuntimeError(result.error)
        elapsed = (time.perf_counter_ns() - started) / 1e6
        changes = receipts.list_changes()
        assert target.read_bytes() == expected
        assert len(changes) == len(commands) and all(c["can_revert"] for c in changes)
        return dict(file_bytes=size, grouped=batch, replacements=len(pairs), receipts=len(changes),
                    receipt_bytes=sum(p.stat().st_size for p in receipts.root.glob("*.json")),
                    ms=round(elapsed, 3))
    finally:
        executor.close()


async def main(root):
    root.mkdir(parents=True)
    with (root / "measurements.jsonl").open("x", encoding="utf8") as out:
        for size in (8 * 1024, 192 * 1024):
            for pair in range(6):
                for batch in ((False, True) if pair % 2 == 0 else (True, False)):
                    row = await measure(root / f"{size}-{pair}-{int(batch)}", size, batch)
                    print(json.dumps(dict(pair=pair, **row)), file=out, flush=True)


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1]).resolve()))
