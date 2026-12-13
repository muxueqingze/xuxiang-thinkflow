"""
ThinkFlow Session Store — 会话快照持久化

只保存 agent 运行所需的结构化状态，不保存 API key。
"""

import hashlib
import json
import os
import re
import time
import tempfile
import uuid
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Optional

from .runtime_context import cwd_session_path
from .output_store import OutputStore
from .session_delta import snapshot_changes, apply_changes, snapshot_tree


DEFAULT_SESSION_DIR = ".thinkflow"
MAX_CHANGE_LOG_BYTES = 4 * 1024 * 1024


class StaleSessionError(OSError):
    """Another writer advanced the live session after it was loaded."""


class InvalidSessionError(ValueError):
    """The snapshot or its neighboring files do not belong to this session."""


def _is_archive(snapshot):
    return (isinstance(snapshot.get('_history_saved_at'), str)
            and isinstance(snapshot.get('_history_digest'), str)
            and re.fullmatch('[0-9a-f]{40}', snapshot['_history_digest']) is not None
            and bool(snapshot.get('messages') or (snapshot.get('context') or {}).get('records')))


def _belongs_to(path, owner):
    return isinstance(owner, str) and os.path.normcase(owner) == os.path.normcase(path.name)


def append_journal(path, entry, *, validate_first=None, separators=None):
    """Append one durable JSON line, truncating a torn final write first."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        if stream.tell():
            if validate_first:
                stream.seek(0)
                validate_first(stream.readline())
            stream.seek(-1, os.SEEK_END)
            if stream.read(1) != b"\n":
                stream.seek(0)
                stream.truncate(stream.read().rfind(b"\n") + 1)
                stream.seek(0, os.SEEK_END)
        stream.write((json.dumps(entry, ensure_ascii=False, separators=separators) + "\n").encode("utf-8"))
        stream.flush()
        os.fsync(stream.fileno())


def _journal_entry(line, path, prefix):
    """Only a torn tail of our own JSONL can be discarded on the next append."""
    if not line.endswith(b'\n'):
        if line.startswith(prefix) or prefix.startswith(line):
            return None
        raise InvalidSessionError(f"无法确认日志归属：{path}")
    try:
        entry = json.loads(line)
    except ValueError as exc:
        raise InvalidSessionError(f"日志无法解析：{path}") from exc
    if not isinstance(entry, dict) or not entry:
        raise InvalidSessionError(f"无法确认日志归属：{path}")
    return entry


def original_receipts(snapshot):
    """A skipped command or a later ID conflict cannot replace the executed receipt."""
    receipts = {}
    for record in snapshot.get("context", {}).get("records", ()):
        if record.get("status") != "skipped":
            receipts.setdefault(record["id"], record)
    return receipts


def completed_intent(snapshot, event, receipt):
    """Close a torn completion only when its original arguments are still identifiable."""
    if (event.get("type") != "tool_started" or not receipt or receipt.get("tool") != event.get("tool")
            or receipt.get("status") not in ("success", "failed", "conflict")):
        return None
    # Older native snapshots kept the JSON identity only in the rolling ID window.
    fingerprint = (receipt.get("native_fingerprint")
                   or snapshot.get("command_fingerprints", {}).get(event["id"]) or receipt.get("content_hash"))
    if fingerprint and fingerprint == event.get("input_hash"):
        return {**event, "type": "tool_completed", "status": receipt["status"]}


def _verified_prefix(stream, prefix):
    """Re-read the actual bytes: the same path or inode can hold a rewritten journal."""
    digest = hashlib.sha256()
    if prefix:
        remaining = prefix['bytes']
        while remaining > 0:
            block = stream.read(min(remaining, 1024 * 1024))
            if not block:
                break
            digest.update(block)
            remaining -= len(block)
        if remaining or digest.hexdigest() != prefix['sha256']:
            stream.seek(0)
            return hashlib.sha256()
    return digest


def transcript_text(content) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    visible = []
    for block in content:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text" and isinstance(block.get("text"), str):
            visible.append(block["text"])
        elif kind == "tool_result":
            visible.append(transcript_text(block.get("content", "")))
        elif kind == "tool_use":
            visible.append(f"tool_call: {block.get('name') or 'tool'}")
    return "\n".join(part for part in visible if part)


class SessionStore:
    """基于 JSON 的轻量会话存储。"""

    def __init__(self, path: Optional[str] = None, cwd: str = "."):
        self.cwd = Path(cwd).expanduser()
        if not self.cwd.is_absolute():
            self.cwd = Path(os.getcwd()) / self.cwd
        if path:
            self.path = Path(path).expanduser()
        else:
            self.path = cwd_session_path(cwd)
        if not self.path.is_absolute():
            self.path = Path(os.getcwd()) / self.path
        self._agent = None
        self._saved_snapshot = None
        self._saved_source = None
        self._pending_load = None
        self._checkpoint_id = ''
        self._superseded_bytes = 0
        self._checked_outputs = None
        self._settled_journal = None

    def bind(self, agent):
        """Persist execution boundaries without replacing the host's event view."""
        previous = getattr(agent, "session_store", None)
        if previous is not None:
            previous.unbind()
        if self._agent is not None:
            self.unbind()
        self._agent = agent
        agent.session_store = self
        if self._saved_source is None:
            self._saved_source = self._revision() if self.path.exists() else (str(self.path), None)
        agent.bind_output_store(self.output_dir)
        agent.events.observers.append(self._on_event)

    def unbind(self):
        if self._agent is not None:
            self._agent.events.observers.remove(self._on_event)
            self._agent.session_store = None
            self._agent = None
            self._pending_load = None

    @property
    def journal_path(self) -> Path:
        return self.path.with_suffix(".execution.jsonl")

    def _execution_entry(self, line):
        event = _journal_entry(line, self.journal_path, b'{"type": "tool_')
        if event and (event.get('type') not in ('tool_started', 'tool_completed') or 'session_id' not in event):
            raise InvalidSessionError(f"无法确认执行日志归属：{self.journal_path}")
        return event

    def _journal(self, event):
        append_journal(self.journal_path, event, validate_first=self._execution_entry)

    def _on_event(self, event):
        kind = event["type"]
        if kind in ("tool_started", "tool_completed"):
            snapshot = self._agent.to_snapshot()
            entry = {**event, "session_id": snapshot["session_id"]}
            with self._write_access(snapshot):
                if kind == "tool_started":
                    self._journal(entry)
                self._save_snapshot(snapshot, history=False, incremental=True)
                if kind == "tool_completed":
                    # The receipt is committed before the journal marks the intent done.
                    self._journal(entry)
        elif kind in ("turn_started", "turn_finished", "run_finished", "plan_updated", "steering_applied"):
            final = kind == "run_finished"
            self.save(self._agent.to_snapshot(), history=final, incremental=not final)

    def _recover_intents(self, snapshot, *, settle_intents, prefix=None):
        if not self.journal_path.exists():
            return
        pending = {}
        with self.journal_path.open("rb") as stream:
            digest = _verified_prefix(stream, prefix)
            offset = safe_end = stream.tell()
            safe_digest = digest.copy()
            for line in stream:
                # The executor starts only after the complete intent is flushed.
                # A torn completion already has its receipt in the snapshot.
                event = self._execution_entry(line)
                if event is None:
                    break
                # Sessions share this append-only journal. Only a prefix with
                # no outstanding intent in *any* session can be skipped later.
                key = (event["session_id"], event.get("channel"), event.get("id"))
                if event["type"] == "tool_started":
                    pending[key] = event
                elif event["type"] == "tool_completed":
                    pending.pop(key, None)
                digest.update(line)
                offset += len(line)
                if not pending:
                    safe_end, safe_digest = offset, digest.copy()
        settled = {'bytes': safe_end, 'sha256': safe_digest.hexdigest()} if safe_end else None
        if not pending:
            return settled
        records = snapshot.setdefault("context", {}).setdefault("records", [])
        known = original_receipts(snapshot)
        executed = snapshot.setdefault("executed_ids", [])
        fingerprints = snapshot.setdefault("command_fingerprints", {})
        for event in pending.values():
            if event["session_id"] != snapshot.get("session_id"):
                continue
            identifier = event["id"]
            # A crash after snapshot replace but before journal completion already
            # has a committed receipt. Preserve that result instead of downgrading it.
            if identifier in known:
                if settle_intents and (completed := completed_intent(snapshot, event, known[identifier])):
                    self._journal(completed)
                continue
            records.append({
                "id": identifier, "tool": event["tool"], "status": "unknown",
                "request_ref": event.get("request_ref", ""),
                "path": event.get("path"), "dest": event.get("dest"), "cmd": event.get("cmd"),
                "flow": event.get("flow", "delayed"), "risk": event.get("risk", "low"),
                "need_result": event.get("need_result", False), "content_hash": event["input_hash"],
                "error": "进程在执行回执保存前退出；操作结果未知。先检查实际状态，不要自动重放。",
            })
            if identifier not in executed:
                executed.append(identifier)
            fingerprints[identifier] = event["input_hash"]
            if identifier.isdecimal():
                context = snapshot["context"]
                context["next_stamp"] = max(context.get("next_stamp", 1), int(identifier) + 1)
        return settled

    def exists(self) -> bool:
        return self.path.exists()

    @property
    def output_dir(self) -> Path:
        return self.path.with_suffix(".outputs")

    @property
    def changes_path(self) -> Path:
        return self.path.with_suffix('.changes.jsonl')

    @staticmethod
    def _source_signature(path):
        stat = path.stat()
        try:
            delta_stat = path.with_suffix('.changes.jsonl').stat()
        except FileNotFoundError:
            delta_stat = None
        signature = [stat.st_mtime_ns, stat.st_size,
                     delta_stat.st_mtime_ns if delta_stat else 0,
                     delta_stat.st_size if delta_stat else 0]
        # Atomic replacement can retain both the byte count and timestamp.
        signature.extend((stat.st_ino, delta_stat.st_ino if delta_stat else 0))
        return signature

    def _revision(self):
        return str(self.path), self._source_signature(self.path)

    @staticmethod
    def _read_index(path):
        index_path = path.with_suffix('.index')
        try:
            with index_path.open(encoding='utf-8') as stream:
                index = json.load(stream)
        except FileNotFoundError:
            return None
        except ValueError:
            index = None
        # The old index had no version or owner, but always had both fields.
        if (not isinstance(index, dict) or not isinstance(index.get('source'), list)
                or not isinstance(index.get('info'), dict) or 'digest' not in index['info']
                or not _belongs_to(path, index.get('snapshot', path.name))):
            raise InvalidSessionError(f"会话索引与其他文件冲突，请更换会话路径：{index_path}")
        return index

    def _check_neighbors(self):
        # Different extensions (job.json, job.snapshot) historically share
        # sidecar names. Never claim existing files for a new snapshot.
        if self.path.exists():
            self._read_index(self.path)
        else:
            for item in (self.path.with_suffix('.index'), self.changes_path, self.journal_path):
                if item.exists():
                    raise InvalidSessionError(f"会话配套文件已存在，请更换会话路径：{item}")

    @staticmethod
    def _read_snapshot(path):
        try:
            with path.open('r', encoding='utf-8-sig') as stream:
                snapshot = json.load(stream)
        except ValueError as exc:
            raise InvalidSessionError(f"会话文件无法解析，已保留原文件：{path}") from exc
        # A custom --session can share a directory with arbitrary project JSON.
        # Before checkpoints, agent snapshots already carried the execution ledger.
        if not isinstance(snapshot, dict) or not (
                snapshot.get('_thinkflow_checkpoint') or _is_archive(snapshot)
                or (isinstance(snapshot.get('messages'), list) and isinstance(snapshot.get('context'), dict)
                    and isinstance(snapshot.get('executed_ids'), list))):
            raise InvalidSessionError(f"该文件不是 ThinkFlow 会话，已保留原文件：{path}")
        checkpoint_id = snapshot.pop('_thinkflow_checkpoint', '')
        previous = snapshot.pop('_thinkflow_previous_checkpoint', '')
        superseded_bytes = 0
        changes = path.with_suffix('.changes.jsonl')
        if changes.exists():
            if not checkpoint_id:
                raise InvalidSessionError(f"旧会话没有检查点，无法确认增量日志归属：{changes}")
            with changes.open('rb') as stream:
                for line in stream:
                    # A killed append can leave only its final line unfinished.
                    entry = _journal_entry(line, changes, b'{"checkpoint":')
                    if entry is None:
                        break
                    # Only the declared predecessor can remain at the front
                    # after a crash. A matching filename alone is not identity.
                    if (not entry.get('checkpoint') or not isinstance(entry.get('changes'), list)
                            or not _belongs_to(path, entry.get('snapshot', path.name))
                            or entry['checkpoint'] not in (checkpoint_id, previous)):
                        raise InvalidSessionError(f"无法确认增量日志归属：{changes}")
                    if entry['checkpoint'] == checkpoint_id:
                        apply_changes(snapshot, entry['changes'])
                        previous = ''
                    else:
                        superseded_bytes += len(line)
        return snapshot, checkpoint_id, superseded_bytes

    def _append_changes(self, changes):
        entry = {'checkpoint': self._checkpoint_id, 'snapshot': self.path.name, 'changes': changes}
        append_journal(self.changes_path, entry, separators=(',', ':'))

    @staticmethod
    def _index_info(snapshot, digest):
        messages = snapshot.get('messages', []) or []
        requests = snapshot.get("conversation", {}).get("requests", [])
        preview = [{"role": "user", "content": requests[0]["text"]}] if requests else messages
        start = ''
        for message in preview:
            if not isinstance(message, dict) or message.get('role') != 'user':
                continue
            text = transcript_text(message.get('content')).replace('\n', ' ').strip()
            if text:
                start = text[:89] + '…' if len(text) > 90 else text
                break
        desktop = snapshot.get('desktop', {})
        return {'start': start, 'messages': len(messages),
                'archive': _is_archive(snapshot),
                'archive_owner': snapshot.get('_history_source'),
                'records': len((snapshot.get('context', {}) or {}).get('records', []) or []),
                'turn_count': int(snapshot.get('turn_count', 0) or 0), 'digest': digest,
                'desktop': {name: desktop[name] for name in
                            ('id', 'cwd', 'title', 'title_custom', 'pinned', 'archived', 'updated_at')
                            if name in desktop}}

    @classmethod
    def _write_index(cls, path, snapshot, digest):
        index = {'version': 2, 'snapshot': path.name, 'source': cls._source_signature(path),
                 'info': cls._index_info(snapshot, digest)}
        cls._write_json_atomic(path.with_suffix('.index'), index)

    def discover(self) -> list[Path]:
        """Return known session snapshots, newest first."""
        candidates: dict[str, Path] = {}
        if self.path.exists():
            candidates[str(self.path.resolve())] = self.path

        roots = [self.path.parent, self.path.parent / "sessions", self.cwd / ".thinkflow" / "sessions"]
        if self.path.name == "session.json" and self.path.parent.parent.name == "sessions":
            roots.append(self.path.parent.parent)
        for root in roots:
            if not root.exists() or not root.is_dir():
                continue
            for item in root.glob("*.json"):
                candidates[str(item.resolve())] = item
            for item in root.glob("*/session.json"):
                candidates[str(item.resolve())] = item
            for item in root.glob("*/history/*.json"):
                candidates[str(item.resolve())] = item
            for item in root.glob("history/*.json"):
                candidates[str(item.resolve())] = item

        metadata = {item: meta for item in candidates.values()
                    if not (meta := self.inspect(item)).get('unrelated')}
        # A history copy is written after its live checkpoint. Resuming the
        # copy would send the next turn's autosaves into the archive.
        preferred = sorted(
            metadata,
            key=lambda item: (item == self.path, item.parent.name != 'history',
                              metadata[item].get('mtime', 0)),
            reverse=True,
        )
        seen_digests: set[str] = set()
        deduped: list[Path] = []
        for item in preferred:
            digest = metadata[item].get('digest', '')
            if digest and digest in seen_digests:
                continue
            if digest:
                seen_digests.add(digest)
            deduped.append(item)
        return sorted(deduped, key=lambda item: metadata[item].get('mtime', 0), reverse=True)

    @classmethod
    def inspect(cls, path: Path) -> dict:
        try:
            source = cls._source_signature(path)
            index = cls._read_index(path)
            if index is None or index.get('version') != 2 or index['source'] != source:
                snapshot, _, _ = cls._read_snapshot(path)
                if source != cls._source_signature(path):
                    raise StaleSessionError("会话在读取时已更新，请重新载入。")
                digest = snapshot.get('_history_digest') or cls._snapshot_digest(snapshot)
                # Listing snapshots must also work on read-only media. Only a
                # save publishes the index alongside its exact revision.
                info = cls._index_info(snapshot, digest)
            else:
                info = index["info"]
        except InvalidSessionError as exc:
            return {"path": str(path), "error": str(exc), "unrelated": True}
        except Exception as exc:
            return {"path": str(path), "error": str(exc)}
        mtime = max(source[0], source[2]) / 1_000_000_000
        return {
            **info, "path": str(path),
            "mtime": mtime,
            "timestamp": datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S") if mtime else "",
        }

    def load(self, *, settle_intents: bool = True) -> dict:
        source = self._revision()
        self._read_index(self.path)
        snapshot, checkpoint, superseded = self._read_snapshot(self.path)
        # A simultaneous full checkpoint may replace the base and empty the
        # log after we read just the old base. Never publish that torn view.
        if source != self._revision():
            raise StaleSessionError("会话在读取时已更新，请重新载入。")
        # Reading progress must not grant a bound, older agent permission to
        # replace that progress. Its load_snapshot confirms adoption separately.
        pending = self._agent is not None and self._saved_source != source
        need_base = self._saved_snapshot is None or self._saved_source != source
        prefix = snapshot.pop('_thinkflow_settled_journal', None)
        if not need_base:
            prefix = self._settled_journal
        base = deepcopy(snapshot) if need_base and not pending else None
        outputs = snapshot.get("outputs")
        if outputs and outputs.get("root"):
            outputs["root"] = str((self.path.parent / outputs["root"]).resolve())
        settled = self._recover_intents(snapshot, settle_intents=settle_intents, prefix=prefix)
        # A writer can commit the receipt and close its intent while the reader
        # scans the journal. That mix has neither the receipt nor an unknown.
        if source != self._revision():
            raise StaleSessionError("会话在读取执行日志时已更新，请重新载入。")
        if pending:
            self._pending_load = (snapshot, source)
        else:
            self._settled_journal = settled
            if base is not None:
                self._saved_snapshot, self._saved_source = base, source
                self._checkpoint_id, self._superseded_bytes = checkpoint, superseded
                self._checked_outputs = None
        return snapshot

    def accept_snapshot(self, data: dict):
        """Called after the bound agent has successfully installed a newer read."""
        if self._pending_load and self._pending_load[0] is data:
            # The next write reloads the raw base under the revision lock.
            self._saved_source = self._pending_load[1]
            self._pending_load = self._saved_snapshot = None

    def adopt(self, selected: 'SessionStore'):
        """Move the bound observer to the exact revision selected by /resume."""
        self.path = selected.path
        self._saved_snapshot = deepcopy(selected._saved_snapshot)
        self._saved_source = selected._saved_source
        self._pending_load = None
        self._checked_outputs = None
        self._checkpoint_id = selected._checkpoint_id
        self._superseded_bytes = selected._superseded_bytes
        self._settled_journal = selected._settled_journal

    def fork_archive(self, snapshot: dict) -> tuple['SessionStore', dict]:
        """Prepare a separate live session for a selected history checkpoint."""
        session_id = uuid.uuid4().hex
        directory = self.path.parent
        if directory.name == 'history':
            directory = directory.parent
        if directory.parent.name == 'sessions':
            path = directory.parent / f'resumed-{session_id}' / 'session.json'
        else:
            path = directory / f'resumed-{session_id}.json'
        excluded = {'desktop', '_history_digest', '_history_saved_at', '_history_source'}
        branch = deepcopy({key: value for key, value in snapshot.items() if key not in excluded})
        branch['session_id'] = session_id
        return SessionStore(str(path), cwd=self.cwd), branch

    @contextmanager
    def _write_access(self, snapshot):
        """Serialize the revision check, rollover and commit, including tool intents."""
        if self.path in (self.path.with_suffix('.lock'), self.path.with_suffix('.index')):
            raise InvalidSessionError(f"会话路径与锁文件或索引重名，请更换路径：{self.path}")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # The live JSON itself is replaced atomically. Lock a stable sibling
        # instead. Closing the descriptor also releases the lock after a crash.
        with self.path.with_suffix('.lock').open('a+b') as lock:
            if os.name == 'nt':
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX)
            self._check_neighbors()
            source = self._revision() if self.path.exists() else None
            if (self._saved_source and self._saved_source[0] == str(self.path)
                    and self._saved_source != (source or (str(self.path), None))):
                if 'desktop' in snapshot:
                    raise StaleSessionError("会话已被其他实例更新，请重新打开此会话后继续。")
                raise StaleSessionError("会话已被其他实例更新，请用 /resume 重新载入后继续。")
            if source:
                if source != self._saved_source or self._saved_snapshot is None:
                    self._saved_snapshot, self._checkpoint_id, self._superseded_bytes = self._read_snapshot(self.path)
                    self._settled_journal = self._saved_snapshot.pop('_thinkflow_settled_journal', None)
                    self._saved_source = source
                    self._checked_outputs = None
                if ('desktop' in snapshot) != ('desktop' in self._saved_snapshot):
                    raise InvalidSessionError("桌面会话和命令行会话不能互相覆盖，请另存为独立分支。")
                if 'desktop' not in snapshot and self._saved_snapshot.get('session_id') != snapshot.get('session_id'):
                    # A killed run has no run_finished archive. Freeze its last
                    # committed state and unresolved intents before reusing this path.
                    previous = deepcopy(self._saved_snapshot)
                    self._settled_journal = self._recover_intents(
                        previous, settle_intents=False, prefix=self._settled_journal)
                    self._save_history_snapshot(previous)
            else:
                self._superseded_bytes = 0
                self._settled_journal = self._checked_outputs = None
            yield

    def save(self, snapshot: dict, *, history: bool = True, incremental: bool = False):
        with self._write_access(snapshot):
            self._save_snapshot(snapshot, history=history, incremental=incremental)

    def _save_snapshot(self, snapshot: dict, *, history: bool, incremental: bool):
        snapshot = dict(snapshot)
        if "outputs" in snapshot:
            outputs = OutputStore(root=self.output_dir)
            entries = outputs.session_entries(snapshot["outputs"], self._checked_outputs)
            snapshot["outputs"] = {"root": self.output_dir.name, "entries": entries}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self._superseded_bytes:
            # Finish an interrupted fold before appending or replacing the
            # checkpoint again. Preserve any active tail written by older builds.
            with self.changes_path.open('rb') as stream:
                stream.seek(self._superseded_bytes)
                tail = stream.read()
            self._write_bytes_atomic(self.changes_path, tail)
            self._superseded_bytes = 0
            self._saved_source = self._revision()
        # A very long run may never reach run_finished. Fold the log at the
        # next save once it has accumulated a checkpoint's worth of deltas.
        if (incremental and not history and self.path.exists()
                and (not self.changes_path.exists() or self.changes_path.stat().st_size < MAX_CHANGE_LOG_BYTES)):
            if self._checkpoint_id and self._saved_snapshot.get('session_id') == snapshot.get('session_id'):
                changes = list(snapshot_changes(self._saved_snapshot, snapshot))
                if changes:
                    self._append_changes(changes)
                    # The on-disk base is already detached. Apply precisely the
                    # committed operations instead of copying all 4096 receipts.
                    apply_changes(self._saved_snapshot, changes)
                    self._write_index(self.path, snapshot,
                                      f'journal:{self._checkpoint_id}:{self.changes_path.stat().st_size}')
                self._saved_source = self._revision()
                self._checked_outputs = self._saved_snapshot.get("outputs", {}).get("entries")
                return
        # A full checkpoint also replaces the base for future appended changes.
        checkpoint_id = uuid.uuid4().hex
        base = {**snapshot, '_thinkflow_checkpoint': checkpoint_id}
        if self._settled_journal:
            base['_thinkflow_settled_journal'] = self._settled_journal
        if self._checkpoint_id and self.changes_path.exists() and self.changes_path.stat().st_size:
            base['_thinkflow_previous_checkpoint'] = self._checkpoint_id
        self._write_json_atomic(self.path, base)
        self.changes_path.write_bytes(b'')
        self._checkpoint_id = checkpoint_id
        self._saved_snapshot = snapshot_tree(snapshot)
        self._checked_outputs = self._saved_snapshot.get("outputs", {}).get("entries")
        self._saved_source = self._revision()
        digest = self._snapshot_digest(snapshot)
        self._write_index(self.path, snapshot, digest)
        if history:
            self._save_history_snapshot(snapshot, digest=digest)

    @staticmethod
    def _snapshot_digest(snapshot: dict) -> str:
        normalized = dict(snapshot)
        normalized.pop("_history_digest", None)
        normalized.pop("_history_saved_at", None)
        normalized.pop("_history_source", None)
        normalized.pop('_thinkflow_checkpoint', None)
        normalized.pop('_thinkflow_settled_journal', None)
        payload = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha1(payload.encode("utf-8")).hexdigest()

    @staticmethod
    def _write_json_atomic(path: Path, snapshot: dict):
        content = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        SessionStore._write_bytes_atomic(path, content)

    @staticmethod
    def _write_bytes_atomic(path: Path, content: bytes):
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_name = None
        try:
            with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent,
                                             prefix=path.name + ".", suffix=".tmp", delete=False) as f:
                temp_name = f.name
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp_name, path)
        finally:
            if temp_name and os.path.exists(temp_name):
                os.unlink(temp_name)

    def _save_history_snapshot(self, snapshot: dict, keep: int = 60, *, digest=None):
        if not snapshot.get("messages") and not ((snapshot.get("context", {}) or {}).get("records")):
            return
        digest = digest or self._snapshot_digest(snapshot)
        history_dir = self.path.parent / "history"
        history_dir.mkdir(parents=True, exist_ok=True)
        items = []
        for item in history_dir.glob("????????-??????-????????.json"):
            info = self.inspect(item)
            if not info.get("archive") or not _belongs_to(self.path, info.get("archive_owner")):
                continue
            if info["digest"] == digest:
                return
            items.append(item)
        archived = dict(snapshot)
        if "outputs" in snapshot:
            archived["outputs"] = dict(snapshot["outputs"])
            archived["outputs"]["root"] = Path(os.path.relpath(self.output_dir, history_dir)).as_posix()
        archived["_history_digest"] = digest
        archived["_history_source"] = self.path.name
        archived["_history_saved_at"] = datetime.fromtimestamp(time.time()).isoformat(timespec="seconds")
        stamp = datetime.fromtimestamp(time.time()).strftime("%Y%m%d-%H%M%S")
        path = history_dir / f"{stamp}-{digest[:8]}.json"
        if path.exists() or path.with_suffix('.index').exists():
            path = history_dir / f"{stamp}-{uuid.uuid4().hex[:8]}.json"
        self._write_json_atomic(path, archived)
        self._write_index(path, archived, digest)

        items.sort(key=lambda item: item.stat().st_mtime if item.exists() else 0, reverse=True)
        for old in items[keep - 1:]:
            try:
                old.unlink()
                old.with_suffix('.index').unlink(missing_ok=True)
            except OSError:
                pass
