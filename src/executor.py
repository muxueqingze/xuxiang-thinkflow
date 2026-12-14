"""
ThinkFlow Executor — 命令执行器

接收 Command 对象，执行实际操作（write/mkdir/bash/edit）。
返回 ExecutionResult。
"""

import asyncio
import codecs
from contextvars import copy_context
import fnmatch
import io
import os
import re
import stat
import sys
import threading
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Callable, Iterator, Optional

from .parser import FILE_WRITES, Command
from .security import SecurityPolicy, inside_root
from .output_capture import OutputCapture
from .output_store import OutputStore
from .process_owner import spawn_owned, stop_owned
from .file_observations import PendingRead, ReadObservation, read_file_range, visible_ranges
from .file_checks import CheckConflict, FileChecks
from .workspace_search import iter_entries
from .changes import (
    ChangeStore, MAX_GUARDED_FILE_BYTES, MISSING_REVISION, ReplacementSyncError, atomic_write_bytes, content_revision,
    case_preserving_mount, disk_spelling, read_optional_bytes, reject_symbolic_path,
)

# Bound work at a new user input, independently of the size of the workspace.
RECENT_FILE_LIMIT = 8
MAX_DIRECTORY_ENTRIES = 4096


def python_command(*args: str) -> list[str]:
    """Use the same interpreter and UTF-8 argument order for plugins and tf-python."""
    executable = os.environ.get("THINKFLOW_PYTHON")
    if not executable and getattr(sys, "frozen", False):
        runtime = os.path.join(os.path.dirname(sys.executable), "python")
        executable = os.path.join(runtime, "python.exe")
        # The bundled interpreter needs a shim for stdin and script import paths.
        if args and (args == ("-",) or not args[0].startswith("-")):
            shim = os.path.join(runtime, "thinkflow_stdin.py")
            args = (shim,) if args == ("-",) else (shim, *args)
    return [executable or sys.executable, "-X", "utf8", *args]


@dataclass
class ExecutionResult:
    """命令执行结果"""
    success: bool
    tool: str = ""
    path: str = ""
    bytes_written: int = 0
    stdout: str = ""
    stderr: str = ""
    exit_code: Optional[int] = None
    error: str = ""
    content: str = ""
    truncated: bool = False
    timed_out: bool = False
    status: str = ""
    revision: str = ""
    change_id: str = ""
    output_refs: dict[str, str] = field(default_factory=dict)
    output_sizes: dict[str, int] = field(default_factory=dict)
    read_note: str = ""
    stale_edit: bool = False
    archive_error: str = ""
    created: bool = False
    denied: bool = False
    tested_outputs: str = ""  # Local version fingerprint, separate from write/read coverage.

    @classmethod
    def refusal(cls, tool, error, path=""):
        """The process did not start. A real child can also return 126."""
        return cls(False, tool=tool, path=path, error=error, denied=True,
                   exit_code=126 if tool in ("python", "bash") else None)

    @property
    def status_str(self) -> str:
        if self.status:
            return self.status
        return "success" if self.success else "failed"


class FileRevisionConflict(ValueError):
    """The requested mutation has no valid model-observed baseline."""


class StaleFullRead(FileRevisionConflict):
    """An observed file still exists, but its bytes have changed."""


@dataclass(frozen=True)
class _FileChange:
    before: bytes | None
    after: bytes
    source: str | None
    observed: ReadObservation | None
    spans: list | tuple


def _apply_edits(content: str, command: Command, observed: ReadObservation | None):
    """Resolve every replacement on the original version before touching disk."""
    edits = command.edits
    if edits is None:
        edits = [{"old_text": command.old_text, "new_text": command.new_text}]
    elif (not isinstance(edits, list) or not edits or command.old_text is not None
          or command.new_text is not None or command.match is not None):
        raise ValueError("edits 需要非空替换列表，不能同时使用 old_text、new_text 或 match。")
    spans = []
    for index, pair in enumerate(edits, 1):
        if (not isinstance(pair, dict) or pair.keys() != {"old_text", "new_text"}
                or not all(isinstance(value, str) for value in pair.values())):
            raise ValueError(f"第 {index} 处需要字符串 old_text 和 new_text。")
        old = pair["old_text"]
        if not old:
            raise ValueError(f"第 {index} 处 old_text 不能为空。请给出替换位置的原文。")
        start = content.find(old)
        if start < 0:
            if old.endswith("\n") and not content.endswith(("\n", "\r")):
                tail = old[:-1].removesuffix("\r")
                if (tail and content.endswith(tail) and content.find(tail) == len(content) - len(tail)
                        and (observed is None or observed.covers(len(content) - len(tail), len(content)))):
                    raise ValueError(f"第 {index} 处 old_text 多了一个换行。文件末尾没有换行，其余尾部原文匹配。")
            raise ValueError(f"第 {index} 处未找到 old_text。请对照原文核对空白、换行与转义。")
        if content.find(old, start + 1) >= 0:
            raise ValueError(f"第 {index} 处 old_text 匹配不唯一。请加入相邻原文，重叠匹配也计入。")
        end = start + len(old)
        if observed is not None and not observed.covers(start, end):
            line = content.count("\n", 0, start) + 1
            limit = content.count("\n", start, end - 1) + 1
            raise FileRevisionConflict(f"read_required: edit {index} extends beyond the observed range; "
                                       f"read offset={line} limit={limit}, or narrow the edit to visible lines")
        spans.append((start, end, pair["new_text"], index))
    spans.sort(key=lambda span: span[0])
    parts, cursor = [], 0
    for start, end, new, index in spans:
        if start < cursor:
            raise ValueError(f"第 {index} 处与另一处替换重叠。请合并为一处。")
        parts.extend((content[cursor:start], new))
        cursor = end
    parts.append(content[cursor:])
    return "".join(parts).encode("utf-8"), spans


async def await_settled(work, *, stop: threading.Event | None = None):
    """Keep ownership through repeated cancellation. Return the result and cancellation flag."""
    cancelled = False
    while not work.done():
        try:
            await asyncio.shield(work)
        except asyncio.CancelledError:
            cancelled = True
            if stop is not None:
                stop.set()
    return work.result(), cancelled


class ExecutionCancelled(asyncio.CancelledError):
    def __init__(self, result: ExecutionResult):
        super().__init__(result.error)
        self.result = result


class Executor:
    """命令执行器"""

    def __init__(
        self,
        cwd: str = ".",
        allowed_paths: Optional[list[str]] = None,
        max_read_chars: int = 200_000,
        security: Optional[SecurityPolicy] = None,
        change_store: Optional[ChangeStore] = None,
        require_read_revision: bool = True,
        output_store: Optional[OutputStore] = None,
        request_text: Callable[[str], str] | None = None,
    ):
        """
        Args:
            cwd: 工作目录
            allowed_paths: 兼容旧参数；传入时覆盖 security.allowed_roots
            max_read_chars: read 工具单次返回的最大字符数，避免意外把巨型文件塞回上下文。
            security: 安全策略，默认限制在 cwd 内并拦截常见密钥读取。
        """
        self.cwd = os.path.abspath(os.path.expanduser(cwd))
        self._case_root = case_preserving_mount(self.cwd)
        self.request_text = request_text
        self.security = security or SecurityPolicy(allowed_roots=[self.cwd])
        if allowed_paths is not None:
            self.security.allowed_roots = allowed_paths
        self.allowed_paths = self.security.normalized_roots(self.cwd)
        self.max_read_chars = max_read_chars
        self._path_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._io_lock = threading.RLock()
        self.file_checks = FileChecks()
        self._read_revisions: dict[str, str] = {}
        self._read_observations: dict[str, ReadObservation] = {}
        self._recent_files: dict[str, None] = {}
        self._pending_reads: dict[str, PendingRead] = {}
        # Explicit legacy opt-out for trusted direct callers only. Agent defaults
        # stay strict; no read/list/grep fallback silently authorizes overwriting.
        self.require_read_revision = require_read_revision
        self.outputs = output_store if output_store is not None else OutputStore()
        self.output_secrets: set[str] = set()
        self.change_store = None
        self.set_change_store(change_store)

    def redact_output(self, text: str) -> str:
        for key in sorted(self.output_secrets, key=len, reverse=True):
            text = text.replace(key, "[REDACTED]")
        return text

    def close(self):
        self.outputs.close()

    def set_change_store(self, store: Optional[ChangeStore]) -> None:
        if store is not None and os.path.normcase(str(store.cwd)) != os.path.normcase(self.cwd):
            raise ValueError("change_store_workspace_mismatch")
        self.change_store = store

    def grant_read_revision(self, path: str, revision: str) -> None:
        """Grant exactly the UTF-8 attachment version delivered to the model.

        Caller must only use this after admitting that immutable full content.
        We never read the current file and silently replace the supplied hash.
        """
        resolved = self._resolve_path(path, "read")
        reject_symbolic_path(resolved)
        if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{64}", revision):
            raise ValueError("invalid_read_revision: expected SHA256")
        with self._io_lock:
            self._grant_full_read(self._revision_key(resolved), revision)

    @property
    def has_pending_reads(self) -> bool:
        with self._io_lock:
            return bool(self._pending_reads)

    def _discard_pending_reads(self, key: str) -> None:
        for identifier in [i for i, item in self._pending_reads.items() if item.path == key]:
            del self._pending_reads[identifier]

    def _grant_full_read(self, key: str, revision: str) -> None:
        self._remember_file(key)
        self._discard_pending_reads(key)
        self._read_revisions[key] = revision
        self._read_observations.pop(key, None)

    def clear_read_baselines(self) -> None:
        with self._io_lock:
            self._read_revisions.clear()
            self._read_observations.clear()
            self._pending_reads.clear()
            self._recent_files.clear()

    def snapshot_read_baselines(self) -> dict:
        """Keep pending reads separate from acknowledged character ranges."""
        with self._io_lock:
            return {
                'workspace': self._revision_key(self.cwd),
                'full': dict(self._read_revisions),
                'recent': list(self._recent_files),
                'partial': {path: {'revision': obs.revision, 'ranges': [list(pair) for pair in obs.ranges]}
                            for path, obs in self._read_observations.items()},
                'pending': {identifier: item._asdict() for identifier, item in self._pending_reads.items()},
            }

    def restore_read_baselines(self, saved: dict) -> None:
        with self._io_lock:
            self.clear_read_baselines()
            if saved.get('workspace') == self._revision_key(self.cwd):
                self._read_revisions.update(saved['full'])
                self._read_observations.update({
                    path: ReadObservation(item['revision'], [tuple(pair) for pair in item['ranges']])
                    for path, item in saved['partial'].items()
                })
                recent = saved.get("recent")
                if recent is None:
                    recent = [*self._read_revisions, *(key for key, value in self._read_observations.items()
                                                       if value.ranges)]
                for key in recent[-RECENT_FILE_LIMIT:]:
                    self._remember_file(key)
                self._pending_reads.update({
                    identifier: PendingRead(**item) for identifier, item in saved.get('pending', {}).items()
                })

    def _revision_key(self, path: str) -> str:
        path = os.path.normcase(os.path.abspath(path))
        if self._case_root and path.startswith(self._case_root + os.sep):
            return self._case_root + path[len(self._case_root):].lower()
        return path

    def _remember_file(self, key: str) -> None:
        self._recent_files.pop(key, None)
        self._recent_files[key] = None
        if len(self._recent_files) > RECENT_FILE_LIMIT:
            self._recent_files.pop(next(iter(self._recent_files)))

    async def changed_inputs(self, pending_ids=(), *, plan_paths=()) -> list[dict[str, str]]:
        """Compare known versions and pending results on this request, without granting edits."""
        known = {}
        with self._io_lock:
            for identifier in reversed(self._pending_reads):
                if identifier in pending_ids:
                    item = self._pending_reads[identifier]
                    known.setdefault(item.path, item.revision)
                if len(known) == RECENT_FILE_LIMIT:
                    break
            # A plan can name up to ten files. Only check versions already seen
            # in this workspace, sharing the existing byte budget with recent work.
            available = RECENT_FILE_LIMIT - len(known)
            recent = [p for p in reversed(self._recent_files) if p not in known][:available]
            planned = [self._revision_key(self._normalize_path(p)) for p in plan_paths]
            for path in recent + planned:
                if path in known:
                    continue
                if path in self._read_revisions:
                    known[path] = self._read_revisions[path]
                else:
                    observed = self._read_observations.get(path)
                    if observed and observed.ranges:
                        known[path] = observed.revision
        if not known:
            return []
        return await self._file_io(self._compare_inputs, known)

    async def paired_targets(self, source, destination, suffixes):
        """Enumerate just the observed source folder with normal ignore and read rules."""
        stopped = threading.Event()

        def collect():
            root = self._resolve_path(str(source), "read")
            reject_symbolic_path(root)
            return {self.write_key(str(destination / entry.relative)): entry.path
                    for entry in self._search_entries(root, False, stopped)
                    if not entry.is_dir and (os.path.normcase(os.path.splitext(entry.relative)[1]) in suffixes
                                             if suffixes else not entry.relative.startswith("."))
                    and self._search_readable(entry.path) and not os.path.islink(entry.path)
                    and self.permitted_target(str(destination / entry.relative))}

        return await self._file_io(collect, stop=stopped)

    def batch_versions(self, folders):
        """Prove that a small flat batch is unchanged without inferring what a script does."""
        root = self._revision_key(self.cwd)
        if len(folders) != 2 or any(os.path.dirname(folder) != root for folder in folders):
            return None
        directories = set(map(str, folders))
        remaining = MAX_GUARDED_FILE_BYTES
        versions = {}
        try:
            for folder in (root, *directories):
                reject_symbolic_path(self._resolve_path(folder, "read"))
                with os.scandir(folder) as entries:
                    for item in entries:
                        if item.name.startswith(".") or len(versions) >= MAX_DIRECTORY_ENTRIES:
                            return None
                        if item.is_dir(follow_symlinks=False) and self._revision_key(item.path) in directories:
                            continue
                        if not item.is_file(follow_symlinks=False) or item.stat().st_size > remaining:
                            return None
                        data = read_optional_bytes(self._resolve_path(item.path, "read"))
                        if data is None or len(data) > remaining:
                            return None
                        remaining -= len(data)
                        versions[item.path] = content_revision(data)
        except (OSError, ValueError):
            return None  # Incomplete inventories cannot establish equality.
        return versions

    @staticmethod
    def _file_identity(path):
        try:
            info = os.stat(path, follow_symlinks=False)
        except OSError:
            return None  # An inaccessible entry cannot prove a move.
        if stat.S_ISREG(info.st_mode) and info.st_ino and info.st_nlink == 1:
            return info.st_dev, info.st_ino

    def sibling_names(self, created):
        """Record names and new outputs' file IDs, never sibling contents."""
        if len(created) > MAX_DIRECTORY_ENTRIES:
            return {}
        tracked = {self._revision_key(str(p)): (p, revision) for p, revision in created.items()}
        inventory = {}
        remaining = MAX_DIRECTORY_ENTRIES
        for parent in {p.parent for p in created}:
            try:
                reject_symbolic_path(self._resolve_path(str(parent), "read"))
                names, files = set(), {}
                with os.scandir(parent) as entries:
                    for entry in entries:
                        if not remaining:
                            return inventory
                        remaining -= 1
                        key = self._revision_key(entry.path)
                        names.add(key)
                        if key in tracked and (identity := self._file_identity(entry.path)):
                            files[identity] = tracked[key]
                if files:
                    inventory[parent] = names, files
            except (OSError, ValueError):
                continue  # An incomplete listing cannot prove a new name.
        return inventory

    def renamed_outputs(self, before):
        """Only accept a new sibling with the same identity and original bytes."""
        moves = {}
        remaining = MAX_DIRECTORY_ENTRIES
        for parent, (names, files) in before.items():
            try:
                reject_symbolic_path(self._resolve_path(str(parent), "read"))
                missing = {key: pair for key, pair in files.items() if not os.path.lexists(pair[0])}
                if not missing:
                    continue
                with os.scandir(parent) as entries:
                    for entry in entries:
                        if not remaining:
                            return moves
                        remaining -= 1
                        if entry.name.startswith(".") or self._revision_key(entry.path) in names:
                            continue
                        if pair := missing.pop(self._file_identity(entry.path), None):
                            source, revision = pair
                            if (self.confirm_revision(str(source), MISSING_REVISION)
                                    and self.confirm_revision(entry.path, revision)):
                                moves[source] = entry.path
                        if not missing:
                            break
            except (OSError, ValueError):
                continue  # Missing or inaccessible siblings stay unconfirmed.
        return moves

    def capture_revisions(self, targets):
        """Observe only named regular files that an opaque operation could change."""
        observed = {}
        for target in targets:
            try:
                path = self._resolve_path(target, "read")
                observed[path] = content_revision(read_optional_bytes(path))
            except (OSError, ValueError):
                continue  # No readable file baseline. Never traverse a directory or grant access.
        return observed

    async def changed_outputs(self, revisions, required=(), *, verified=None) -> list[dict[str, str]]:
        """Check only files written in this task. Do not update the model's read coverage."""
        known = {self._revision_key(path): "" for path in required}
        known.update((self._revision_key(path), revision) for path, revision in revisions.items() if revision)
        return await self._file_io(self._compare_inputs, known, True, verified) if known else []

    def _compare_inputs(self, known: dict[str, str], outputs=False, verified=None) -> list[dict[str, str]]:
        remaining = MAX_GUARDED_FILE_BYTES
        changes = []
        for path, revision in known.items():
            try:
                relative = os.path.relpath(path, self.cwd)
            except ValueError:
                continue  # Different drive.
            if relative == os.pardir or relative.startswith(os.pardir + os.sep):
                continue
            try:
                resolved = self._resolve_path(path, "read")
            except (PermissionError, ValueError):
                if outputs:
                    changes.append({"path": relative.replace(os.sep, "/"), "status": "unverified", "baseline": revision})
                continue
            try:
                if not outputs or not revision:
                    reject_symbolic_path(resolved)
                if not revision:
                    if stat.S_ISREG(os.stat(resolved, follow_symlinks=False).st_mode):
                        continue
                    status = "missing"
                elif not outputs and os.stat(resolved).st_size > remaining:
                    status = "unverified"
                else:
                    data = read_optional_bytes(resolved)
                    if data is None:
                        if revision == MISSING_REVISION:
                            continue
                        status = "missing"
                    else:
                        if not outputs:
                            remaining -= len(data)
                        current = content_revision(data)
                        if current == revision:
                            if verified:
                                verified(path, data)
                            continue
                        status = "changed"
            except FileNotFoundError:
                if revision == MISSING_REVISION:
                    continue
                status = "missing"
            except (OSError, ValueError):
                status = "unverified"
            relative = os.path.relpath(disk_spelling(resolved, root=self._case_root), self.cwd)
            changes.append({"path": relative.replace(os.sep, "/"), "status": status, "baseline": revision})
            if outputs and status == "changed":
                changes[-1]["current"] = current
        return changes

    async def execute(self, command: Command, *, bash_cwd: str | None = None) -> ExecutionResult:
        """执行命令，返回结果。"""
        try:
            if command.tool in FILE_WRITES:
                return await self._file_command(command)
            if command.tool == "read":
                if command.path is None:
                    return ExecutionResult(False, "read", error="缺少 path")
                return await self.read(command.path, command.offset, command.limit, glob=command.glob)
            if command.tool == "bash":
                return await self._bash(command, cwd=bash_cwd)
            if command.tool == "python":
                return await self.python(command.cmd, ref=command.ref, cwd=command.cwd)
            return ExecutionResult(False, command.tool, error=f"未知工具类型: {command.tool}")
        except Exception as exc:
            return ExecutionResult(False, command.tool, path=command.path or "", error=f"执行异常: {exc}")

    def _normalize_path(self, path: str) -> str:
        """展开用户路径，并把相对路径固定到 agent cwd 下。"""
        expanded = os.path.expanduser(path)
        if not os.path.isabs(expanded):
            expanded = os.path.join(self.cwd, expanded)
        return os.path.abspath(expanded)

    def _resolve_path(self, path: str, operation: str) -> str:
        resolved = self._normalize_path(path)
        self.security.check_path(resolved, self.allowed_paths, operation, cwd=self.cwd)
        if self.change_store is not None:
            canonical = os.path.normcase(os.path.realpath(resolved))
            if inside_root(canonical, self.change_store.root):
                raise PermissionError("change_store_path: private receipts are not model inputs or tool targets")
        return resolved

    @staticmethod
    async def _file_io(function, *args, stop: threading.Event | None = None):
        """Settle file I/O before unwinding, signalling cooperative searches first."""
        work = asyncio.get_running_loop().run_in_executor(None, copy_context().run, function, *args)
        result, cancelled = await await_settled(work, stop=stop)
        if cancelled:
            if stop is None and isinstance(result, ExecutionResult):
                raise ExecutionCancelled(result)
            raise asyncio.CancelledError
        return result

    def resolve_write_target(self, target: str) -> str:
        path = self._resolve_path(target, "write")
        reject_symbolic_path(path)
        return path

    def permitted_target(self, target):
        try:
            self.resolve_write_target(target)
            return True
        except (OSError, ValueError):
            return False

    def confirm_revision(self, target, revision):
        """A historical success is reusable only under the current grants."""
        try:
            self.resolve_write_target(target)
            return content_revision(read_optional_bytes(self._resolve_path(target, 'read'))) == revision
        except (OSError, ValueError):
            return False

    def write_key(self, target: str) -> str:
        """Match SDK rules using the same workspace and case rules as writes."""
        if not isinstance(target, str) or not target:
            raise ValueError("write_conditions 的目标须为非空文件路径。")
        return self._revision_key(self._normalize_path(target))

    def prepare_write_conditions(self, conditions: dict | None) -> dict[str, list[dict]]:
        """Validate and freeze the host's rules before recording a user request."""
        if conditions is None:
            return {}
        if not isinstance(conditions, dict):
            raise ValueError("write_conditions 需要目标路径到条件列表的映射。")
        prepared = {}
        for target, checks in conditions.items():
            key = self.write_key(target)
            if not isinstance(checks, list) or not checks:
                raise ValueError("write_conditions 每个目标需要非空条件列表。")
            for check in checks:
                if not isinstance(check, dict) or not isinstance(check.get('path'), str) or not check['path']:
                    raise ValueError("write_conditions 每项需要非空 path。")
                self.file_checks.condition(check)
                prepared.setdefault(key, []).append(dict(check))
        return prepared

    def inspect_text(self, path: str) -> tuple[str, str, str]:
        """Read for a local check only. Do not refresh the model's read baseline."""
        resolved = self._resolve_path(path, "read")
        raw = read_optional_bytes(resolved)
        if raw is None:
            raise FileNotFoundError(f"{path} 不存在。")
        text = raw.decode("utf-8")
        if ("\x00" in text or self.redact_output(text) != text or
                (not self.security.allow_sensitive_paths and self.security.redact_source(resolved, text) != text)):
            raise ValueError("check 需要未经脱敏的 UTF-8 文本。")
        return resolved, text, content_revision(raw)

    async def check_file(self, arguments: dict) -> ExecutionResult:
        """Compare a complete version without granting any read/edit coverage."""
        path = arguments.get("path")
        if not isinstance(path, str) or not path:
            return ExecutionResult(False, "check", error="check 需要指定单个文件 path。")

        def evaluate():
            try:
                resolved, text, revision = self.inspect_text(path)
                reason = self.file_checks.evaluate(resolved, arguments, text, revision)
                name = next(k for k in arguments if k != "path")
                return ExecutionResult(not reason, "check", path=resolved, revision=revision, error=reason,
                                       content=f"{path} {name} OK sha256={revision}" if not reason else "")
            except (OSError, ValueError, TypeError) as exc:
                return ExecutionResult(False, "check", path=path, error=str(exc),
                                       status="conflict" if isinstance(exc, CheckConflict) else "failed")
        return await self._file_io(evaluate)

    async def read(self, path: str, offset: int | None = None, limit: int | None = None,
                   *, glob: str | None = None, defer_until_feedback: str | None = None) -> ExecutionResult:
        """Read an explicit path or the single eligible file matching a directory glob."""
        try:
            for name, value in (("offset", offset), ("limit", limit)):
                if value is not None and (type(value) is not int or value < 1):
                    raise ValueError(f"{name} must be a positive integer (lines, starting at 1)")
            if glob is not None:
                path, relative = await self._unique_read_target(path, glob)
            resolved = self._resolve_path(path, "read")
            ranged = offset is not None or limit is not None
            if ranged:
                reject_symbolic_path(resolved)
                if not os.path.isfile(resolved):
                    raise FileNotFoundError("file not found or not a regular file")
                view = await self._file_io(read_file_range, resolved, offset or 1, limit, self.max_read_chars)
                raw_content = view.content
                observed_revision = view.revision
                start = view.start
                full = view.start == 0 and view.end == view.total_chars
                truncated = view.truncated
                read_note = view.read_note
            else:
                data, complete = await self._file_io(self._read_preview, resolved, self.max_read_chars)
                raw_content = codecs.getincrementaldecoder("utf-8")().decode(data, final=complete)
                observed_revision = content_revision(data) if complete else ""
                start = 0
                full = complete
                truncated = not complete
                read_note = ""
            if glob is not None:
                read_note = f"[Resolved path: {relative}] {read_note}".rstrip()
            content = raw_content
            if not self.security.allow_sensitive_paths:
                content = self.security.redact_source(resolved, content) if full else self.security.redact_text(content)
                if ranged and not full and content != raw_content and resolved.lower().endswith(".py"):
                    # Parse only a bounded, identical source. The result and
                    # any edit coverage still contain only the requested lines.
                    data, complete = await self._file_io(self._read_preview, resolved, self.max_read_chars)
                    if complete and content_revision(data) == observed_revision:
                        content = self.security.redact_source(resolved, raw_content, source=data.decode(), start=start)
            masked = content
            content = self.redact_output(content)
            unredacted = content == raw_content and "\x00" not in content
            if self.max_read_chars > 0 and len(content) > self.max_read_chars:
                content = content[:self.max_read_chars]
                truncated = True
                full = False
            revision = ""
            if observed_revision and unredacted:
                self._observe_read(resolved, observed_revision, start, start + len(content), full,
                                   defer_until_feedback=defer_until_feedback)
                if full:
                    revision = observed_revision
            else:
                # A full write still needs a complete unmasked view. Distinct
                # visible lines may support local edits after feedback delivery.
                comparable = observed_revision and content == masked and "\x00" not in raw_content
                spans = visible_ranges(raw_content, content, start) if comparable and not truncated else []
                with self._io_lock:
                    key = self._revision_key(resolved)
                    prior = self._read_observations.get(key)
                    known = prior.revision if prior else self._read_revisions.get(key)
                    if spans:
                        self._observe_read(resolved, observed_revision, *spans[0], False, extra=spans[1:],
                                           defer_until_feedback=defer_until_feedback)
                    elif not comparable or known != observed_revision:
                        # Reading a masked line cannot confer a full baseline
                        # or invalidate identical bytes we already wrote.
                        self._read_revisions.pop(key, None)
                        self._discard_pending_reads(key)
                        self._read_observations.pop(key, None)
                        self._recent_files.pop(key, None)
            return ExecutionResult(
                success=True,
                tool="read",
                path=resolved,
                content=content,
                bytes_written=len(content.encode("utf-8")),
                truncated=truncated,
                revision=revision,
                read_note=read_note,
            )
        except Exception as e:
            return ExecutionResult(
                success=False,
                tool="read",
                path=path,
                error=f"读取失败: {e}",
            )

    def _observe_read(self, path: str, revision: str, start: int, end: int, full: bool,
                      *, defer_until_feedback: str | None = None, extra=()) -> None:
        with self._io_lock:
            key = self._revision_key(path)
            if self._read_revisions.get(key) == revision:
                self._remember_file(key)
                return
            if full and defer_until_feedback is None:
                self._grant_full_read(key, revision)
                return
            self._read_revisions.pop(key, None)
            observed = self._read_observations.get(key)
            if observed is None or observed.revision != revision:
                if observed is not None:
                    self._discard_pending_reads(key)
                observed = self._read_observations[key] = ReadObservation(revision)
            if defer_until_feedback is None:
                observed.include(start, end, extra)
                self._remember_file(key)
            else:
                self._pending_reads[defer_until_feedback] = PendingRead(key, revision, start, end, full, tuple(extra))

    def deliver_read_feedback(self, read_ids: set[str]) -> None:
        """Grant only results carried by the accepted, post-compaction request."""
        with self._io_lock:
            pending, self._pending_reads = self._pending_reads, {}
            for identifier, (key, revision, start, end, full, extra) in pending.items():
                observed = self._read_observations.get(key)
                # A later read or a successful mutation may have superseded this view.
                if identifier in read_ids and observed is not None and observed.revision == revision:
                    self._observe_read(key, revision, start, end, full, extra=extra)

    @staticmethod
    def _read_preview(path: str, max_chars: int) -> tuple[bytes, bool]:
        reject_symbolic_path(path)
        if not os.path.isfile(path):
            raise FileNotFoundError("file not found or not a regular file")
        # UTF-8 needs at most four bytes per character. Read one byte beyond the
        # bounded window to distinguish EOF without hashing or loading the tail.
        limit = min(MAX_GUARDED_FILE_BYTES, max_chars * 4 + 4) if max_chars > 0 else MAX_GUARDED_FILE_BYTES
        with open(path, "rb") as stream:
            data = stream.read(limit + 1)
        return data[:limit], len(data) <= limit

    async def _unique_read_target(self, path: str, pattern: str) -> tuple[str, str]:
        if not isinstance(path, str) or not path.strip():
            raise ValueError("使用 glob 时，path 必须指定搜索根目录。")
        if not isinstance(pattern, str) or not pattern.strip():
            raise ValueError("glob 必须是非空字符串。")
        stopped = threading.Event()

        def collect():
            root = self._resolve_path(path, "read")
            reject_symbolic_path(root)
            if not os.path.isdir(root):
                raise NotADirectoryError(f"搜索根目录不存在或不是目录：{path}")
            matches = []
            for entry, relative in self._glob_entries(root, pattern, stopped):
                if entry.is_dir or os.path.islink(entry.path) or not self._search_readable(entry.path):
                    continue
                if os.access(entry.path, os.R_OK):
                    matches.append((entry.path, relative))
                    if len(matches) == 2:
                        break
            return matches

        matches = await self._file_io(collect, stop=stopped)
        if not matches:
            raise ValueError(f"在 {path} 中未找到匹配 {pattern} 的可读文件。")
        if len(matches) > 1:
            raise ValueError(f"匹配到多个可读文件，包括 {matches[0][1]} 和 {matches[1][1]}。"
                             "请缩小 glob 范围或直接指定文件路径。")
        return matches[0]

    async def _search(
        self,
        tool: str,
        path: str,
        limit: int,
        collect: Callable[[str, threading.Event], Iterator[str]],
    ) -> ExecutionResult:
        stopped = threading.Event()

        def run():
            try:
                if limit < 0:
                    raise ValueError("结果数量上限不能为负数")
                root = self._resolve_path(path or ".", "read")
                lines = []
                for line in collect(root, stopped):
                    if len(lines) == limit:
                        return ExecutionResult(True, tool, root, content="\n".join(lines), truncated=True)
                    lines.append(line)
                return ExecutionResult(True, tool, root, content="\n".join(lines))
            except re.error as e:
                return ExecutionResult(False, tool, path, error=f"正则错误: {e}")
            except (OSError, ValueError) as e:
                return ExecutionResult(False, tool, path, error=f"搜索失败: {e}")

        return await self._file_io(run, stop=stopped)

    def _search_readable(self, path: str) -> bool:
        try:
            self._resolve_path(path, "read")
        except PermissionError:
            return False
        return True

    def _search_entries(self, root: str, recursive: bool, stopped: threading.Event):
        return iter_entries(root, self.cwd, recursive, stopped, self._search_readable)

    def _search_prefix(self, root: str) -> str:
        relative = os.path.relpath(root, self.cwd).replace(os.sep, "/")
        return "" if relative == "." else relative + "/"

    async def list_files(
        self,
        path: str = ".",
        recursive: bool = False,
        max_entries: int = 200,
    ) -> ExecutionResult:
        """List files under a directory."""

        def collect(root, stopped):
            prefix = self._search_prefix(root)
            for entry in self._search_entries(root, recursive, stopped):
                yield prefix + entry.relative + ("/" if entry.is_dir else "")

        return await self._search("list_files", path, max_entries, collect)

    def _glob_entries(self, root: str, pattern: str, stopped: threading.Event):
        prefix = self._search_prefix(root)
        # A leading **/ can match zero directories at the search root.
        patterns = (pattern, pattern[3:]) if pattern.startswith("**/") else (pattern,)
        for entry in self._search_entries(root, True, stopped):
            relative = prefix + entry.relative
            if any(fnmatch.fnmatch(entry.relative, p) or fnmatch.fnmatch(relative, p) for p in patterns):
                yield entry, relative

    async def glob(self, pattern: str, path: str = ".", max_results: int = 200) -> ExecutionResult:
        """Find paths by glob pattern under path."""

        def collect(root, stopped):
            for entry, relative in self._glob_entries(root, pattern, stopped):
                yield relative + ("/" if entry.is_dir else "")

        return await self._search("glob", path, max_results, collect)

    def _grep_observation(self, path: str, regex: re.Pattern[str], number: int, line: str, stopped: threading.Event):
        """Verify one search hit against a bounded, byte-exact version of its source."""
        try:
            self._resolve_path(path, "read")
            data = read_optional_bytes(path)
            if data is None or b"\x00" in data:
                return None
            text = data.decode("utf-8")
        except (OSError, ValueError):
            # Unreadable, linked, oversized or non-UTF-8 files remain search results only.
            return None
        # Match universal-newline grep output, but count offsets in the original text.
        start = 0
        matched_at = None
        with io.StringIO(text, newline="") as source:
            for index, original in enumerate(source, start=1):
                if stopped.is_set():
                    return None
                normalized = original.replace("\r\n", "\n").replace("\r", "\n")
                if regex.search(normalized):
                    if index != number or normalized != line:
                        return None
                    matched_at = start
                start += len(original)
        if matched_at is None:
            return None
        return path, content_revision(data), matched_at, matched_at + len(line.rstrip())

    async def grep(
        self,
        pattern: str,
        path: str = ".",
        file_glob: str = "*",
        case_sensitive: bool = False,
        max_results: int = 100,
        *,
        defer_until_feedback: str | None = None,
    ) -> ExecutionResult:
        """A single complete, unredacted result can establish a local edit range."""
        file_glob = file_glob or "*"
        hits = 0
        candidate = None

        def collect(root, stopped):
            nonlocal hits, candidate
            flags = 0 if case_sensitive else re.IGNORECASE
            regex = re.compile(pattern, flags)
            mode = os.stat(root).st_mode
            if stat.S_ISREG(mode):
                relative = os.path.relpath(root, self.cwd).replace(os.sep, "/")
                paths = ((root, relative),)
            elif stat.S_ISDIR(mode):
                prefix = self._search_prefix(root)
                paths = (
                    (entry.path, prefix + entry.relative)
                    for entry in self._search_entries(root, True, stopped)
                    if not entry.is_dir and fnmatch.fnmatch(entry.relative, file_glob)
                    and self._search_readable(entry.path)
                )
            else:
                raise ValueError(f"不是普通文件或目录: {root}")

            for file_path, relative in paths:
                hit = None
                with open(file_path, encoding="utf-8", errors="replace") as source:
                    for line_no, line in enumerate(source, start=1):
                        if stopped.is_set():
                            return
                        if regex.search(line):
                            hits += 1
                            visible = safe_line = line.rstrip()
                            if not self.security.allow_sensitive_paths:
                                safe_line = self.security.redact_text(safe_line)
                            row = f"{relative}:{line_no}: {safe_line}"
                            if (hits == 1 and visible and visible == safe_line
                                    and (self.max_read_chars <= 0 or len(visible) <= self.max_read_chars)
                                    and self.redact_output(row) == row):
                                hit = line_no, line
                            yield row
                # Bind the version before moving on to other files. A later hit voids it.
                if hit and hits == 1:
                    candidate = self._grep_observation(file_path, regex, *hit, stopped)

        result = await self._search("grep", path, max_results, collect)
        if result.success and not result.truncated and hits == 1 and candidate:
            target, revision, start, end = candidate
            self._observe_read(target, revision, start, end, full=False,
                               defer_until_feedback=defer_until_feedback)
            result.read_note = "[Exact edit: visible text only]"
        return result

    def _check_revision(self, path: str, before: bytes | None, *, exact_edit: bool = False) -> ReadObservation | None:
        if not self.require_read_revision:
            return
        key = self._revision_key(path)
        known = self._read_revisions.get(key)
        if known is not None:
            if known != content_revision(before):
                error = StaleFullRead if before is not None and exact_edit else FileRevisionConflict
                raise error("revision_conflict: file changed since the model's full read; read again")
            return
        observed = self._read_observations.get(key)
        if observed is not None:
            if observed.revision != content_revision(before):
                raise FileRevisionConflict("revision_conflict: file changed since the model's range read; read again")
            if exact_edit and observed.ranges:
                return observed
        if before is not None:
            requirement = "the target range" if exact_edit else "the complete file"
            raise FileRevisionConflict(f"read_required: read {requirement} without redaction before modification")

    def _inherit_copy_baseline(self, source: str, target_key: str, revision: str) -> None:
        """Copying transfers only knowledge of the actual bytes copied."""
        source_key = self._revision_key(source)
        if revision in (self._read_revisions.get(source_key), self._read_revisions.get(target_key)):
            self._grant_full_read(target_key, revision)
            return
        observed = self._read_observations.get(source_key)
        ranges = observed.ranges.copy() if observed and observed.revision == revision else []
        self._discard_pending_reads(target_key)
        self._read_revisions.pop(target_key, None)
        self._read_observations[target_key] = ReadObservation(revision, ranges)
        if ranges:
            self._remember_file(target_key)

    async def _file_command(self, command: Command) -> ExecutionResult:
        if command.path is None:
            return ExecutionResult(False, tool=command.tool, error="缺少 path")
        if command.tool in {"write", "append"}:
            if command.content is None or not command.content.strip():
                return ExecutionResult(False, tool=command.tool, path=command.path,
                                       error="内容为空；创建空文件请使用 touch")
        if command.tool == "copy" and command.dest is None:
            return ExecutionResult(False, tool="copy", error="缺少 dest")
        if command.tool == "edit":
            if command.edits is not None and command.match is not None:
                return ExecutionResult(False, tool="edit", error="edits 不能同时使用 match。")
            if command.edits is None and (not isinstance(command.old_text, str) or not isinstance(command.new_text, str)):
                return ExecutionResult(False, tool="edit", error="old_text / new_text 必须是字符串")
            if command.match not in (None, "file"):
                return ExecutionResult(False, tool="edit", error='edit 的 match 仅支持 "file"')
        target = command.dest if command.tool == "copy" else command.path
        path = self.resolve_write_target(target)
        async with self._path_locks[self._revision_key(path)]:
            return await self._file_io(self._mutate_file, command, path)

    def _prepare_file(self, command: Command, path: str) -> _FileChange:
        """Compute exact bytes and their read evidence before committing any intent."""
        source, spans = None, ()
        whole_file = command.tool == "edit" and command.match == "file"
        if whole_file:
            self._resolve_path(path, "read")
        before = read_optional_bytes(path)
        observed = None if whole_file else self._check_revision(path, before, exact_edit=command.tool == "edit")
        if whole_file:
            old = command.old_text
            if ("\x00" in old or self.redact_output(old) != old
                    or (not self.security.allow_sensitive_paths and self.security.redact_source(path, old) != old)):
                raise FileRevisionConflict("read_required: full-file match requires unredacted text")
            if before != old.encode("utf-8"):
                condition = "file is missing" if before is None else "complete file differs from old_text"
                raise FileRevisionConflict(f"revision_conflict: {condition}. No replacement was made. Follow the requested non-match branch.")
            after = command.new_text.encode("utf-8")
        elif command.tool == "write":
            after = command.content.encode("utf-8")
        elif command.tool == "append":
            after = (before or b"") + command.content.encode("utf-8")
        elif command.tool == "touch":
            after = before if before is not None else b""
        elif command.tool == "copy":
            source = self._resolve_path(command.path, "read")
            after = read_optional_bytes(source)
            if after is None:
                raise FileNotFoundError("源文件不存在")
        elif command.tool == "edit":
            if before is None:
                raise FileNotFoundError("文件不存在")
            after, spans = _apply_edits(before.decode("utf-8"), command, observed)
        else:
            raise ValueError("unsupported file mutation")
        if len(after) > MAX_GUARDED_FILE_BYTES:
            raise ValueError("file_too_large: guarded file operations are limited to 8 MiB")
        if command.tool != "touch" or before is None:
            self.file_checks.validate_write(path, after, edited=before if command.tool == "edit" else None)
        return _FileChange(before, after, source, observed, spans)

    def _mutate_file(self, command: Command, path: str) -> ExecutionResult:
        # Store's lock also excludes a simultaneous UI revert. These locks do
        # not claim to coordinate independent processes or external editors.
        with self._io_lock, (self.change_store.lock if self.change_store else self._io_lock):
            receipt = ""
            applied = False
            try:
                path = disk_spelling(self.resolve_write_target(path), root=self._case_root)
                if command.tool == "mkdir":
                    if os.path.isdir(path):
                        return ExecutionResult(True, tool="mkdir", path=path)
                    if os.path.lexists(path):
                        raise ValueError("not_directory: target already exists")
                    before = after = None
                else:
                    change = self._prepare_file(command, path)
                    before, after = change.before, change.after
                if self.file_checks.active:
                    self.file_checks.verify()
                if self.change_store:
                    receipt = self.change_store.begin(
                        path, command.tool, before, after, command_id=command.id,
                        kind="directory" if command.tool == "mkdir" else "file",
                    )
                # No workspace mkdir or write is allowed before intent commits.
                self.resolve_write_target(path)
                if command.tool == "mkdir":
                    if receipt:
                        self.file_checks.verify()
                    os.makedirs(path, exist_ok=True)
                else:
                    if receipt and read_optional_bytes(path) != before:
                        raise FileRevisionConflict("revision_conflict: file changed before write")
                    parent = os.path.dirname(path)
                    if before is None and not os.path.isdir(parent):
                        if receipt:
                            self.file_checks.verify()
                        os.makedirs(parent, exist_ok=True)

                    def verify_write():
                        # Staging and flushing may take longer than the edit itself.
                        # Compare the actual inputs again immediately before replacement.
                        self.file_checks.verify()
                        if change.source and change.source != path and read_optional_bytes(change.source) != after:
                            raise FileRevisionConflict("revision_conflict: copy source changed before replacement")
                        if read_optional_bytes(path) != before:
                            raise FileRevisionConflict("revision_conflict: file changed before replacement")

                    if command.tool == "touch" and before is not None:
                        verify_write()
                        os.utime(path, None)
                    else:
                        try:
                            atomic_write_bytes(path, after, before_replace=verify_write, case_root=self._case_root)
                        except ReplacementSyncError:
                            applied = True
                            raise
                    applied = True
                # The store verifies the bytes against the durable intent before
                # completing it. Direct calls instead compare their candidate here.
                confirmed = self.change_store.complete(receipt) if receipt else None
                revision = ""
                if after is not None:
                    if not confirmed and read_optional_bytes(path) != after:
                        raise FileRevisionConflict("revision_conflict: file changed during write")
                    revision = confirmed["expected_revision"] if confirmed else content_revision(after)
                    key = self._revision_key(path)
                    if change.observed is not None:
                        self._discard_pending_reads(key)
                        self._remember_file(key)
                        # Reverse offsets keep all yet-to-be-updated spans in
                        # the coordinates of the observed original.
                        for start, end, new, _ in reversed(change.spans):
                            change.observed.after_edit(start, end, len(new), revision)
                    elif change.source:
                        self._inherit_copy_baseline(change.source, key, revision)
                    else:
                        self._grant_full_read(key, revision)
                size = len(after or b"") - (len(before or b"") if command.tool == "append" else 0)
                return ExecutionResult(True, tool=command.tool, path=path, bytes_written=size,
                                       revision=revision, change_id=receipt, created=before is None and after is not None)
            except Exception as error:
                # CLI/SDK can have a committed change without a private receipt.
                # A durable intent without final confirmation also stays unknown.
                if applied:
                    self._discard_pending_reads(self._revision_key(path))
                if applied or receipt:
                    status = "unknown"
                else:
                    status = "conflict" if isinstance(error, (FileRevisionConflict, CheckConflict)) else "failed"
                return ExecutionResult(False, tool=command.tool, path=path,
                                       error=str(error), status=status, change_id=receipt,
                                       stale_edit=isinstance(error, StaleFullRead))

    async def _bash(self, command: Command, *, cwd: str | None = None) -> ExecutionResult:
        cmd = command.cmd
        if not cmd or cmd.isspace():
            return ExecutionResult(False, "bash", error="缺少 cmd")
        try:
            self.security.check_bash(cmd)
        except PermissionError as e:
            return ExecutionResult.refusal("bash", str(e))

        return await self._run_process(cmd, shell=True, tool="bash", cwd=command.cwd if cwd is None else cwd)

    async def python(self, code: str, *, ref: str | None = None, cwd: str | None = None) -> ExecutionResult:
        """Run a Python code block directly, without shell quoting or a script file."""
        if not code or code.isspace():
            return ExecutionResult(False, "python", error="缺少 Python 源码")
        try:
            self.security.check_bash(code)
        except PermissionError as error:
            return ExecutionResult.refusal("python", str(error))
        if ref is None:
            return await self._run_process(python_command("-"), shell=False, tool="python", stdin=code, cwd=cwd)
        if self.request_text is None:
            return ExecutionResult(False, tool="python", error="A request reference needs a conversation.")
        try:
            data = self.request_text(ref)
        except ValueError as error:
            return ExecutionResult(False, tool="python", error=str(error))
        # A byte length separates source from data on the same pipe. Neither
        # payload uses a temporary file or the operating system's argv budget.
        bootstrap = (
            "import sys\n"
            "source = sys.stdin.buffer.read(int(sys.stdin.buffer.readline()))\n"
            "sys.stdin.reconfigure(encoding='utf-8', newline='')\n"
            "if '' not in sys.path: sys.path.insert(0, '')\n"
            "sys.argv[0] = '-'\n"
            "__file__ = '<stdin>'\n"
            "exec(compile(source, __file__, 'exec'))"
        )
        framed = f"{len(code.encode('utf-8'))}\n{code}{data}"
        return await self._run_process(python_command("-c", bootstrap), shell=False, tool="python",
                                       stdin=framed, cwd=cwd)

    async def run_command(self, command: list[str], *, tool: str, stdin: str,
                          timeout: float, env: dict[str, str]) -> ExecutionResult:
        """Execute a configured command with the same capture and ownership as bash."""
        return await self._run_process(command, shell=False, tool=tool, stdin=stdin,
                                       timeout=timeout, env=env)

    async def _run_process(self, command, *, shell: bool, tool: str, stdin: Optional[str] = None,
                           timeout: Optional[float] = None, env: Optional[dict[str, str]] = None,
                           cwd: str | None = None) -> ExecutionResult:
        if cwd is not None:
            try:
                if not isinstance(cwd, str) or not cwd:
                    raise ValueError("cwd 须为工作目录路径。")
                cwd = self._resolve_path(cwd, "bash")
                reject_symbolic_path(cwd)
                if not os.path.isdir(cwd):
                    raise NotADirectoryError(f"工作目录不存在或不是目录：{cwd}")
            except (OSError, ValueError) as exc:
                return ExecutionResult.refusal(tool, str(exc))
        options = {"stdout": asyncio.subprocess.PIPE, "stderr": asyncio.subprocess.PIPE,
                   "stdin": asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
                   "cwd": self.cwd if cwd is None else cwd, "env": self.security.command_env() if env is None else env}
        if tool == "python":
            # Match the UTF-8 code channel and result decoder, regardless of shell locale.
            options["env"].update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
        # cmd writes dir listings and its own diagnostics in the console
        # output page. Keep UTF-8 for external stdout and valid UTF-8 stderr.
        console_page = 0
        listing = False
        if os.name == "nt" and shell:
            import ctypes
            kernel = ctypes.windll.kernel32
            console_page = kernel.GetConsoleOutputCP() or kernel.GetOEMCP()
            listing = bool(re.fullmatch(r"[ \t]*dir(?:[ \t/][^&|<>\r\n]*?)?(?:[ \t]+2>&1)?[ \t]*", command, re.I))
        proc = await spawn_owned(command, shell=shell, **options)

        # A non-positive legacy limit must not silently restore unbounded capture.
        max_chars = min(1_000_000, self.security.max_bash_output_chars if self.security.max_bash_output_chars > 0 else 80000)
        captures = {name: OutputCapture(self.outputs, max_chars, self.output_secrets)
                    for name in ("stdout", "stderr")}
        readers = [asyncio.create_task(captures["stdout"].read(proc.stdout, console_page=console_page if listing else 0)),
                   asyncio.create_task(captures["stderr"].read(proc.stderr, console_page=console_page, prefer_utf8=not listing))]
        waiter = asyncio.create_task(proc.wait())

        async def exchange():
            if stdin is not None:
                try:
                    proc.stdin.write(stdin.encode("utf-8"))
                    await proc.stdin.drain()
                except (BrokenPipeError, ConnectionResetError):
                    pass  # Commands may finish without reading all their input.
                finally:
                    proc.stdin.close()
            stdout, stderr, _ = await asyncio.gather(*readers, waiter)
            return stdout, stderr

        transfer = asyncio.create_task(exchange())
        timed_out = False
        cancelled = interrupted = False

        async def finish_process():
            # A completed root can still own descendants and their pipes.
            await self._stop_process_tree(proc)
            return await self._settle_output_capture(proc, transfer, readers, waiter)

        try:
            await asyncio.wait_for(asyncio.shield(transfer), timeout=(
                self.security.bash_timeout_seconds if timeout is None else timeout))
        except asyncio.TimeoutError:
            timed_out = True
        except asyncio.CancelledError:
            cancelled = True
            interrupted = not transfer.done()
        finally:
            # Cancellation during normal exit or timeout cleanup must not
            # discard the settled exit code, captured output or its references.
            cleanup = asyncio.create_task(finish_process())
            settled, cancelled_during_cleanup = await await_settled(cleanup)
            cancelled |= cancelled_during_cleanup
            cleanup_incomplete = settled is None

        status = ""
        error = "命令超时" if timed_out else captures["stderr"].text if proc.returncode != 0 else ""
        if cleanup_incomplete:
            status = "unknown"
            error = ("命令超时；" if timed_out else "") + "后台输出管道未关闭，已停止读取。请核对仍在后台的进程。"
        elif interrupted:
            status = "cancelled"
            error = "Execution cancelled; captured output is available for inspection."
        result = self._captured_result(captures, tool=tool, exit_code=proc.returncode, error=error,
                                       timed_out=timed_out, status=status)
        failures = [f"{name}：{capture.archive_error}，{'仅保留预览' if capture.truncated else '输出完整'}"
                    for name, capture in captures.items() if capture.archive_error]
        if failures:
            detail = self.redact_output("；".join(failures))
            result.archive_error = result.read_note = (
                f"输出归档失败（{detail}）。请勿因归档失败重复执行命令。")
        if cancelled:
            raise ExecutionCancelled(result) from None
        return result

    @staticmethod
    def _captured_result(captures, *, tool, exit_code, error="", timed_out=False, status=""):
        outputs = dict(captures)
        if error and error == captures["stderr"].text:
            # The process error is stderr. Both addresses refer to the same
            # complete stream, never to a second archive of its bounded tail.
            outputs["error"] = captures["stderr"]
        return ExecutionResult(
            success=exit_code == 0 and not timed_out and not status,
            tool=tool, stdout=captures["stdout"].text, stderr=captures["stderr"].text,
            exit_code=exit_code, error=error, timed_out=timed_out, status=status,
            truncated=any(capture.truncated for capture in captures.values()),
            output_refs={name: c.ref for name, c in outputs.items() if c.ref},
            output_sizes={name: c.chars for name, c in outputs.items() if c.ref or c.archive_error},
        )

    @staticmethod
    async def _settle_output_capture(proc, transfer, readers, waiter, timeout=1.0):
        """Bound cleanup even when an exited shell left inherited pipes open."""
        try:
            return await asyncio.wait_for(asyncio.shield(transfer), timeout=timeout)
        except asyncio.TimeoutError:
            # StreamReader has no public close API. These are this process's
            # local pipe transports; closing them does not kill unrelated PIDs.
            transport = getattr(proc, "_transport", None)
            if transport:
                for descriptor in (1, 2):
                    try:
                        pipe = transport.get_pipe_transport(descriptor)
                        if pipe:
                            pipe.close()
                    except (AttributeError, OSError):
                        pass
        except Exception:
            pass
        for task in (transfer, *readers, waiter):
            if not task.done():
                task.cancel()
        await asyncio.gather(transfer, *readers, waiter, return_exceptions=True)
        return None

    @staticmethod
    async def _stop_process_tree(proc):
        """Only terminate the process tree created by this executor."""
        await stop_owned(proc)
