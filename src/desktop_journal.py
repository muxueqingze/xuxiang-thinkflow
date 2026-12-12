"""Read desktop operations without writing to the source session."""
import json
from pathlib import Path


def pending_intents(journal_path: Path) -> dict:
    pending = {}
    if not journal_path.exists():
        return {}
    with journal_path.open("rb") as stream:
        for line in stream:
            if not line.endswith(b"\n"):
                break
            try:
                event = json.loads(line)
                if not isinstance(event, dict):
                    raise ValueError("执行日志条目不是对象")
            except ValueError:
                pending["journal"] = {"tool": "unknown", "path": "执行日志尾部损坏，须核对工作区"}
                continue
            key = f"{event.get('channel', 'stream')}:{event.get('id', '')}"
            if event.get("type") == "tool_started":
                pending[key] = event
            elif event.get("type") == "tool_completed":
                if event.get("status") in ("cancelled", "unknown"):
                    pending[key] = {**pending.get(key, {}), **event}
                else:
                    pending.pop(key, None)
            elif event.get("type") == "recovery_acknowledged":
                pending.clear()
    return pending
