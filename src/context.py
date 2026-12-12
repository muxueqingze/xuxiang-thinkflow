"""
ThinkFlow Context Manager — 上下文管理

管理命令记录、戳记分配、注入状态。
负责在每次 API 调用前，把未注入的命令构建为注入文本。
"""

import hashlib
from html import escape
import json
import re
import time
from dataclasses import dataclass, field
from typing import Optional

from .parser import Command
from .recall import recall_index
from .receipt_index import ReceiptIndex, ReceiptLink
from .executor import ExecutionResult


@dataclass
class CommandRecord:
    """已执行命令的完整记录"""
    id: str
    tool: str
    path: Optional[str] = None
    dest: Optional[str] = None
    cmd: Optional[str] = None
    content: Optional[str] = None       # write 的正文
    old_text: Optional[str] = None      # edit 的旧文本
    new_text: Optional[str] = None      # edit 的新文本
    need_result: bool = False
    flow: str = "delayed"
    risk: str = "low"
    content_hash: str = ""
    output_summary: str = ""
    created_at: float = 0.0
    completed_at: float = 0.0
    injected: int = 0                   # 0=未注入全局上下文, 1=已注入
    # 执行结果
    status: str = "pending"             # success / failed / pending
    error: str = ""
    bytes_written: int = 0
    stdout: str = ""
    stderr: str = ""
    exit_code: Optional[int] = None
    evidence_ref: str = ""
    truncated: bool = False
    output_chars: int = 0
    ref: Optional[str] = None
    offset: Optional[int] = None
    limit: Optional[int] = None
    query: Optional[str] = None
    output_refs: dict[str, str] = field(default_factory=dict)
    output_sizes: dict[str, int] = field(default_factory=dict)
    payload_clipped: bool = False
    read_note: str = ""
    result_content: str | None = None  # Process confirmation text, separate from stdout; None for content-only results.
    match: str | None = None
    native_fingerprint: str = ""  # Native JSON can have fields outside the text Command.
    glob: str | None = None
    request_ref: str = ""  # The instruction in force when this operation settled.

    @staticmethod
    def _clip_text(text: str, max_chars: int = 4000) -> str:
        if max_chars <= 0 or len(text) <= max_chars:
            return text
        if max_chars <= 120:
            return text[:max_chars]
        head = max_chars // 2
        tail = max_chars - head - 80
        return (
            text[:head]
            + f"\n...[THINKFLOW CLIPPED {len(text) - max_chars} CHARS]...\n"
            + text[-tail:]
        )

    def to_injection_string(self, max_content_chars: int = 4000, *, include_payload: bool = True,
                            read_spans: list | None = None, write_spans: list | None = None) -> str:
        """Build text injected into the model context."""
        lines = []

        attrs = [f'id="{self.id}"']
        if self.evidence_ref:
            attrs.append(f'evidence_ref="{self.evidence_ref}"')

        if self.path:
            field_name = "cwd" if self.tool in ("bash", "python") else "path"
            attrs.append(f'{field_name}="{self.path}"')
        if self.match == "file":
            attrs.append('match="file"')
        if self.dest:
            attrs.append(f'dest="{self.dest}"')
        if self.tool == 'read':
            if self.glob is not None:
                attrs.append(f'glob="{escape(self.glob)}"')
            for name in ('offset', 'limit'):
                value = getattr(self, name)
                if value is not None:
                    attrs.append(f'{name}="{value}"')
        if self.tool == 'python' and self.ref is not None:
            attrs.append(f'ref="{escape(self.ref)}"')
        if self.tool == 'recall':
            attrs.extend([f'ref="{self.ref}"', f'offset="{self.offset}"', f'limit="{self.limit}"'])
            if self.query is not None:
                query = self.query.replace('&', '&amp;').replace('"', '&quot;').replace('<', '&lt;').replace('>', '&gt;')
                attrs.append(f'query="{query}"')
        if self.cmd and self.tool != "python":
            safe_cmd = self.cmd.replace('"', "'")
            attrs.append(f'cmd="{safe_cmd}"')

        attrs.append(f'status="{self.status}"')
        attrs.append(f'flow="{self.flow}"')
        attrs.append(f'risk="{self.risk}"')
        if self.content_hash:
            attrs.append(f'hash="{self.content_hash}"')

        if self.tool in ("write", "append", "copy"):
            attrs.append(f'bytes="{self.bytes_written}"')
        if self.tool in ("bash", "python"):
            attrs.append(f'exit_code="{self.exit_code}"')

        attr_str = " ".join(attrs)

        if not include_payload:
            lines.append(f'<{self.tool} {attr_str} />')
        elif self.tool in ("write", "append"):
            lines.append(f'<{self.tool} {attr_str}>')
            lines.append(self._clip_text(self.content or "", max_content_chars))
            lines.append(f'</{self.tool}>')
        elif self.tool == "edit":
            lines.append(f'<edit {attr_str}>')
            if self.content is not None and self.old_text is None and self.new_text is None:
                lines.append('edits=' + self._clip_text(self.content, max_content_chars))
            else:
                old_text = self._clip_text(self.old_text or "", max_content_chars)
                new_text = self._clip_text(self.new_text or "", max_content_chars)
                lines.append(f'<old>{old_text}</old>')
                lines.append(f'<new>{new_text}</new>')
            lines.append('</edit>')
        elif self.tool in ("bash", "read", "python", "recall"):
            if self.tool == "python":
                lines.extend([f'<python {attr_str}>', self.cmd or "", '</python>'])
            else:
                lines.append(f'<{self.tool} {attr_str} />')
            if self.stdout:
                lines.append(f'  stdout: {self._clip_text(self.stdout, max_content_chars)}')
            if self.stderr:
                lines.append(f'  stderr: {self._clip_text(self.stderr, max_content_chars)}')
        elif self.tool in ("mkdir", "touch", "copy"):
            lines.append(f'<{self.tool} {attr_str} />')
        else:
            # Native tools can be checkpointed before their provider result message
            # is appended. Preserve the observation when resuming that checkpoint.
            lines.append(f'<tool name="{self.tool}" {attr_str} />')
            if self.result_content:
                lines.append(self._clip_text(self.result_content, max_content_chars))
            if self.stdout:
                lines.append(self._clip_text(self.stdout, max_content_chars))
            if self.stderr:
                lines.append(self._clip_text(self.stderr, max_content_chars))

        if (write_spans is not None and include_payload and self.status == 'success'
                and self.tool in ('write', 'append', 'edit') and not self.payload_clipped):
            # Only the closing angle, body and end tag can be replaced by " />".
            # Keep their exact locations, never a second copy of the payload.
            write_spans.append({'start': len(lines[0]) - 1, 'end': len('\n'.join(lines)),
                                'tool': self.tool, 'id': self.id, 'path': self.path})

        if self.read_note:
            lines.append(self.read_note)
        if self.output_summary and self.status == "success" and not (self.stdout or self.stderr):
            lines.append(f'  summary: {self.output_summary}')

        if self.error and self.error not in (self.stdout, self.stderr):
            lines.append(f'  ERROR: {self.error}')
        if self.truncated and self.tool in ("read", "grep", "glob", "list_files"):
            lines.append("[THINKFLOW TRUNCATED] 只保存了本次返回的片段。其余内容须继续读取或缩小查询范围。")
        elif self.truncated or self.payload_clipped:
            lines.append('[THINKFLOW TRUNCATED] 此处为部分正文。')
        for name, ref in self.output_refs.items():
            if self.truncated or self.payload_clipped or self.output_sizes[name] > 8000:
                lines.append(f'  original {name}: {ref} ({self.output_sizes[name]} characters; use recall)')

        if (read_spans is not None and (self.tool == 'read' or (self.tool == 'grep' and self.read_note))
                and self.status == 'success'
                and include_payload and not self.payload_clipped
                and (max_content_chars <= 0 or len(self.stdout) <= max_content_chars)):
            prefix = '\n  stdout: ' if self.tool == 'read' else '\n'
            start = len(lines[0]) + (len(prefix) if self.stdout else 0)
            read_spans.append({'id': self.id, 'start': start, 'end': start + len(self.stdout)})
        return "\n".join(lines)

    @classmethod
    def from_dict(cls, data: dict) -> "CommandRecord":
        if data.get('tool') == 'read' and data.get('offset') == 0 and data.get('limit') == 8000:
            data = {**data, 'offset': None, 'limit': None}
        return cls(**{**data, "output_refs": dict(data.get("output_refs", {})),
                      "output_sizes": dict(data.get("output_sizes", {}))})

    def to_dict(self) -> dict:
        # These are the only mutable fields. File payloads are immutable strings.
        return {**vars(self), "output_refs": self.output_refs.copy(), "output_sizes": self.output_sizes.copy()}


class ContextManager:
    """上下文管理器"""

    def __init__(self, start_stamp: int = 1, *, output_store=None, redact_output=None):
        self.outputs = output_store
        self.redact_output = redact_output or (lambda text: text)
        self.output_index: dict[str, str] = {}
        self.has_archived_output = False
        self.records: list[CommandRecord] = []
        self.current_request = ""
        self._originals: dict[str, CommandRecord] = {}
        self.skipped_ids: set[str] = set()
        self._auto_replays: set[str] = set()
        self.next_stamp: int = start_stamp
        self.next_receipt_ref: int = 1
        self.archived_records = 0
        self.archived_ids: dict[str, int] = {}
        self.receipt_index = ReceiptIndex()
        self.legacy_stamp = 0
        self._last_failure: Optional[CommandRecord] = None
        self._last_need_result: Optional[CommandRecord] = None
        self._pending_auto_result: Optional[CommandRecord] = None

    @property
    def start_stamp(self) -> int:
        """当前起始戳记（告诉模型从这开始递增）。"""
        return self.next_stamp

    def record(self, command: Command, result: ExecutionResult, flow: str = "delayed", risk: str = "low",
               *, native_fingerprint: str = ""):
        """记录一条已执行的命令。"""
        for name in ("stdout", "stderr", "content", "error"):
            setattr(result, name, self.redact_output(getattr(result, name)))
        evidence_ref = f"receipt:{self.next_receipt_ref}"
        process_output = bool(result.stdout or result.stderr or result.exit_code is not None
                              or command.tool in ('bash', 'python'))
        preview = result.stdout if process_output else result.content
        if self.outputs is not None and command.tool != "recall":
            refs = dict(result.output_refs)
            parts = [("stdout", preview), ("stderr", result.stderr), ("error", result.error)]
            if process_output and result.content:
                parts.append(('result_content', result.content))
            for name, text in parts:
                if text and name not in refs and not result.archive_error:
                    refs[name] = self.outputs.put_text(text)
            result.output_refs = {}
            for name, raw_ref in refs.items():
                ref = f"{evidence_ref}:{name}"
                self.output_index[ref] = raw_ref
                result.output_refs[name] = ref
                result.output_sizes[name] = self.outputs.entries[raw_ref]["chars"]
            self.has_archived_output |= bool(refs) and (result.truncated or any(
                size > 8000 for size in result.output_sizes.values()))
        rec = CommandRecord(
            id=command.id,
            tool=command.tool,
            evidence_ref=evidence_ref,
            request_ref=self.current_request,
            path=result.path if command.tool == "check" and result.path else command.cwd or command.path,
            dest=command.dest,
            cmd=command.cmd,
            content=(_edit_payload(command.edits) if command.tool == "edit" else command.content),
            old_text=command.old_text,
            new_text=command.new_text,
            match=command.match,
            need_result=command.need_result,
            flow=flow,
            risk=risk,
            content_hash=_command_hash(command),
            native_fingerprint=native_fingerprint,
            glob=command.glob,
            output_summary=_result_summary(command, result),
            created_at=time.time(),
            completed_at=time.time(),
            injected=0,
            status=result.status_str,
            error=result.error,
            bytes_written=result.bytes_written,
            stdout=preview,
            result_content=result.content if process_output else None,
            stderr=result.stderr,
            exit_code=result.exit_code,
            truncated=result.truncated,
            output_chars=result.output_sizes.get("stdout", len(preview)),
            ref=command.ref,
            offset=0 if command.tool == 'recall' and command.offset is None else command.offset,
            limit=8000 if command.tool == 'recall' and command.limit is None else command.limit,
            query=command.query,
            read_note=result.read_note,
            output_refs=dict(result.output_refs),
            output_sizes=dict(result.output_sizes),
        )
        self.records.append(rec)
        if rec.status == 'skipped':
            self.skipped_ids.add(rec.id)
        else:
            self._originals.setdefault(rec.id, rec)
        self.next_receipt_ref += 1

        # 更新戳记
        try:
            id_int = int(command.id)
            if id_int >= self.next_stamp:
                self.next_stamp = id_int + 1
        except ValueError:
            pass

        # 记录失败和 need_result
        if not result.success:
            self._last_failure = rec
        if command.need_result:
            self._last_need_result = rec
        elif result.success and flow == "blocking":
            self._pending_auto_result = rec

    def recall(self, ref: str, offset=0, limit=8000, query=None) -> str:
        if re.fullmatch(r'request:[1-9][0-9]*:receipts', ref):
            records = self.receipt_history(ref.removesuffix(':receipts'))

            def lines():
                for record in records:
                    if record.tool == "recall" and record.ref == ref:
                        continue  # Paging this index must not grow the index itself.
                    paths = [p for p in (record.path, record.dest) if p]
                    fields = [record.evidence_ref, record.tool, record.status, *paths, *record.output_refs.values()]
                    if query and not any(query in field for field in (*fields, record.id)):
                        continue
                    targets = " → ".join(json.dumps(p, ensure_ascii=False) for p in paths)
                    identifier = json.dumps("#" + record.id, ensure_ascii=False)
                    yield " ".join([*fields[:3], identifier, targets, *record.output_refs.values()]).rstrip()

            return "[Retained, attributed receipts only]\n" + recall_index(ref, lines(), offset, limit, query)
        if ref not in self.output_index:
            raise ValueError(f"Unknown output reference: {ref}")
        return self.outputs.recall(self.output_index[ref], offset, limit, display_ref=ref, query=query)

    def receipts_for_request(self, reference: str) -> list[CommandRecord]:
        """Retained evidence only. Old checkpoints without provenance stay unattributed."""
        if not re.fullmatch(r"request:[1-9][0-9]*", reference):
            raise ValueError("请输入 request:编号。")
        return [record for record in self.records if record.request_ref == reference]

    def _historical_record(self, link: ReceiptLink) -> CommandRecord:
        """Display-only summary. Never add this to the execution or evidence ledger."""
        receipt = f"receipt:{link.number}"
        request = f"request:{link.request}"
        refs = {name: f"{receipt}:{name}" for name in link.channels}
        sizes = {key: self.outputs.entries[self.output_index[alias]]["chars"] for key, alias in refs.items()}
        return CommandRecord(id=link.identifier, tool=link.tool, status=link.status,
                             evidence_ref=receipt, request_ref=request, path=link.path or None,
                             dest=link.dest or None, ref=request + ":receipts" if link.own_index else None,
                             truncated=link.truncated, output_refs=refs, output_sizes=sizes,
                             injected=1, payload_clipped=True, output_summary="历史操作摘要")

    def receipt_history(self, reference: str, *, offset=0):
        """Capture both sides of the window before a desktop lookup yields to disk I/O."""
        recent = self.receipts_for_request(reference)
        rows = self.receipt_index.for_request(int(reference[8:]), self.outputs, recent, offset)
        return (self._historical_record(row) if isinstance(row, ReceiptLink) else row for row in rows)

    def resolve_receipt(self, reference: str) -> CommandRecord:
        """User-facing lookup. A command id can have several distinct outcomes."""
        if re.fullmatch(r"receipt:[1-9][0-9]*", reference):
            for record in self.records:
                if record.evidence_ref == reference:
                    return record
            if link := self.receipt_index.find(int(reference[8:]), self.outputs):
                return self._historical_record(link)
        else:
            command_id = reference.removeprefix("#")
            matches = [r for r in self.records if r.id == command_id]
            if self.archived_id(command_id, native=True):
                matches.extend(self._historical_record(link)
                               for link in self.receipt_index.by_id(command_id, self.outputs))
                matches.sort(key=lambda record: int(record.evidence_ref[8:]))
            if len(matches) == 1:
                return matches[0]
            if matches:
                choices = "、".join(f"{r.evidence_ref} ({r.status})" for r in matches)
                raise ValueError(f"编号 #{command_id} 对应多条记录，请指定回执 {choices}")
        raise ValueError(f"没有工具记录 {reference}。已整理的输出可用完整引用查询。")

    def original_receipt(self, command_id: str) -> CommandRecord | None:
        return self._originals.get(command_id)

    @staticmethod
    def _archive_slot(identifier: str) -> tuple[str, int]:
        # One JSON-safe word per 32 consecutive stamps. Even numeric provider
        # IDs can arrive out of order, so do not infer membership from a maximum.
        if re.fullmatch(r"0|[1-9][0-9]{0,31}", identifier):
            block, bit = divmod(int(identifier), 32)
            return str(block), 1 << bit
        return "@" + identifier, 1

    def archived_id(self, identifier: str, *, native: bool) -> bool:
        """An evicted receipt is not permission to run the command again."""
        if not self.archived_records:
            return False
        if self.legacy_stamp and not native and re.fullmatch(r"[0-9]{1,32}", identifier):
            if int(identifier) < self.legacy_stamp:
                return True
        key, mask = self._archive_slot(identifier)
        return bool(self.archived_ids.get(key, 0) & mask)

    def evidence_ref_for(self, command_id: str) -> Optional[str]:
        original = self.original_receipt(command_id)
        return original.evidence_ref if original else None

    def _index_receipts(self):
        self._originals.clear()
        self.skipped_ids.clear()
        for record in self.records:
            if record.status == "skipped":
                self.skipped_ids.add(record.id)
            else:
                self._originals.setdefault(record.id, record)

    @property
    def last_failure(self) -> Optional[CommandRecord]:
        return self._last_failure

    @property
    def last_need_result(self) -> Optional[CommandRecord]:
        return self._last_need_result

    @property
    def pending_auto_result(self) -> Optional[CommandRecord]:
        return self._pending_auto_result

    @property
    def pending_auto_results(self) -> list[CommandRecord]:
        return [record for record in self.records
                if record.evidence_ref in self._auto_replays or (
                    not record.injected and record.status == "success"
                    and record.flow == "blocking" and not record.need_result)]

    def repeat_auto_result(self, record: CommandRecord):
        self._auto_replays.add(record.evidence_ref)

    def clear_flags(self):
        """清除一次性标记（每轮 API 调用后调用）。"""
        self._last_failure = None
        self._last_need_result = None
        self._pending_auto_result = None
        self._auto_replays.clear()

    def mark_injected(self, record_id: str):
        """把指定命令标记为已注入，避免打断消息和下一轮普通日志重复注入。"""
        for rec in self.records:
            if rec.id == record_id:
                rec.injected = 1
                return

    def build_injection(self, *, retained_text: str = "", read_spans: list | None = None,
                        write_spans: list | None = None) -> Optional[str]:
        """
        构建注入文本。把所有 injected=0 的命令构建为注入块。
        注入后标记为 injected=1。
        """
        pending = [r for r in self.records if r.injected == 0]
        if not pending:
            return None

        lines = []
        lines.append("[THINKFLOW COMMAND LEDGER — 上一轮可审计工具记录]")
        position = len(lines[0]) + 1

        for rec in pending:
            # Direct callers can supply their final text. The agent retains full
            # bodies and projects duplicates only after choosing the history.
            payloads = ([rec.content] if rec.tool == "edit" and rec.content is not None
                        else [rec.old_text, rec.new_text] if rec.tool == "edit"
                        else [rec.content] if rec.tool in ("write", "append") else [])
            duplicate = (rec.status == "success" and bool(payloads)
                         and any(payloads) and all(not p or p in retained_text for p in payloads))
            reads, writes = [], []
            fragment = rec.to_injection_string(max_content_chars=0, include_payload=not duplicate,
                                               read_spans=reads, write_spans=writes)
            for target, spans in ((read_spans, reads), (write_spans, writes)):
                if target is not None:
                    target.extend({**span, 'start': span['start'] + position, 'end': span['end'] + position}
                                  for span in spans)
            lines.append(fragment)
            lines.append("")  # 空行分隔
            position += len(fragment) + 2
            rec.injected = 1

        lines.append("[END COMMAND LEDGER]")

        return "\n".join(lines)

    def build_failure_message(self) -> Optional[str]:
        """构建失败打断消息。"""
        if not self._last_failure:
            return None
        rec = self._last_failure
        return (
            f"[THINKFLOW ERROR — 命令执行失败，思考被打断]\n"
            f"以下命令执行失败：\n\n"
            f'{rec.to_injection_string(max_content_chars=0)}\n\n'
            f"请根据错误信息调整你的后续操作。"
        )

    def build_need_result_message(self, *, read_spans: list | None = None) -> Optional[str]:
        """构建 need_result 打断消息。"""
        if not self._last_need_result:
            return None
        rec = self._last_need_result
        lines = [
            f"[THINKFLOW RESULT — 你请求了命令执行结果，思考被打断]",
            f"以下命令的执行结果：\n",
        ]
        spans = []
        fragment = rec.to_injection_string(max_content_chars=0, read_spans=spans)
        position = len('\n'.join(lines)) + 1
        if read_spans is not None:
            read_spans.extend({**span, 'start': span['start'] + position, 'end': span['end'] + position}
                              for span in spans)
        lines.append(fragment)
        return "\n".join(lines)

    def build_auto_result_message(self, *, read_spans: list | None = None) -> Optional[str]:
        """Return the complete information batch at the model feedback boundary."""
        pending = self.pending_auto_results
        if not pending:
            return None
        lines = [
            "[THINKFLOW RESULTS — 本批工具结果]",
            "根据以下结果继续。若要求修改文件，先完成实际操作，再给出答复。",
            "",
        ]
        position = len('\n'.join(lines)) + 1
        for record in pending:
            spans = []
            fragment = record.to_injection_string(max_content_chars=0, read_spans=spans)
            if read_spans is not None:
                read_spans.extend({**span, 'start': span['start'] + position, 'end': span['end'] + position}
                                  for span in spans)
            lines.append(fragment)
            position += len(fragment) + 1
        return "\n".join(lines)

    def build_system_prompt_suffix(self) -> str:
        """构建系统提示词的后缀（告知模型起始戳记）。"""
        return f"\n\n当前 ThinkFlow 起始戳记：{self.next_stamp}"

    def reset(self):
        """重置（新会话）。"""
        self.current_request = ""
        self.records.clear()
        self._originals.clear()
        self.skipped_ids.clear()
        self._auto_replays.clear()
        self.output_index.clear()
        self.has_archived_output = False
        self.next_stamp = 1
        self.next_receipt_ref = 1
        self.archived_records = 0
        self.archived_ids.clear()
        self.receipt_index = ReceiptIndex()
        self.legacy_stamp = 0
        self._last_failure = None
        self._last_need_result = None
        self._pending_auto_result = None

    def compact_history(self, *, keep_records: int = 4096, payload_budget: int = 2_000_000, protected_ids=()):
        """Bound retained receipts after feedback; never discard pending results.

        Hashes and summaries survive payload clipping. Desktop also keeps its
        separate intent journal; this is not a full file-version archive.
        """
        cutoff = max(0, len(self.records) - keep_records)
        if cutoff:
            retained, retired = [], []
            for record in self.records[:cutoff]:
                if not record.injected or record.id in protected_ids:
                    retained.append(record)
                else:
                    retired.append(record)
            if retired and self.outputs is not None:
                self.receipt_index = self.receipt_index.extend(retired, self.outputs, self.redact_output)
            for record in retired:
                key, mask = self._archive_slot(record.id)
                self.archived_ids[key] = self.archived_ids.get(key, 0) | mask
            if retired:
                self.archived_records += len(retired)
                self.records = retained + self.records[cutoff:]
                self._index_receipts()
        for record in reversed(self.records):
            for name in ("stdout", "stderr", "error", "result_content", "content", "old_text", "new_text"):
                value = getattr(record, name) or ""
                if not value:
                    continue
                if not record.injected:
                    payload_budget = max(0, payload_budget - len(value))
                    continue
                limit = min(8000, payload_budget)
                if len(value) > limit:
                    # After an archive failure the process preview may be the
                    # last bytes alone. It can never become the original later.
                    preview_only = (record.truncated and name in ("stdout", "stderr")
                                    and (record.result_content is not None or record.tool in ("bash", "python")))
                    if (self.outputs is not None and record.tool != "recall" and not preview_only
                            and name not in record.output_refs):
                        ref = f"{record.evidence_ref}:{name}"
                        original = self.redact_output(value)
                        self.output_index[ref] = self.outputs.put_text(original)
                        record.output_refs[name] = ref
                        record.output_sizes[name] = len(original)
                    self.has_archived_output |= name in record.output_refs
                    record.payload_clipped = True
                    if limit > 120:
                        value = CommandRecord._clip_text(value, limit)
                    elif name in record.output_refs:
                        value = "[THINKFLOW ARCHIVED PAYLOAD — inspect the current file or original output]"
                    else:
                        value = "[THINKFLOW CLIPPED — no original stored]"
                    setattr(record, name, value)
                payload_budget = max(0, payload_budget - min(len(value), limit))

    def to_dict(self) -> dict:
        """序列化为会话快照。"""
        return {
            "output_index": dict(self.output_index),
            "has_archived_output": self.has_archived_output,
            "records": [r.to_dict() for r in self.records],
            "next_stamp": self.next_stamp,
            "next_receipt_ref": self.next_receipt_ref,
            "archived_records": self.archived_records,
            "archived_ids": self.archived_ids.copy(),
            **({"receipt_index": self.receipt_index.to_dict()}
               if self.receipt_index.pages or self.receipt_index.tail else {}),
            **({"legacy_stamp": self.legacy_stamp} if self.legacy_stamp else {}),
            "last_failure_id": self._last_failure.id if self._last_failure else None,
            "last_need_result_id": self._last_need_result.id if self._last_need_result else None,
            "pending_auto_result_id": self._pending_auto_result.id if self._pending_auto_result else None,
        }

    @classmethod
    def from_dict(cls, data: dict, *, output_store=None, redact_output=None) -> "ContextManager":
        """从会话快照恢复。"""
        ctx = cls(start_stamp=data.get("next_stamp", 1), output_store=output_store, redact_output=redact_output)
        ctx.output_index = dict(data.get("output_index", {}))
        ctx.has_archived_output = bool(data.get("has_archived_output", False))
        ctx.archived_records = int(data.get("archived_records", 0))
        ctx.archived_ids = dict(data.get("archived_ids", {}))
        if "receipt_index" in data:
            ctx.receipt_index = ReceiptIndex.from_dict(data["receipt_index"])
        # Older checkpoints have only the protocol's next text stamp. They
        # contain no information about discarded opaque provider IDs.
        ctx.legacy_stamp = (ctx.next_stamp if ctx.archived_records and "archived_ids" not in data
                            else data.get("legacy_stamp", 0))
        ctx.records = [
            CommandRecord.from_dict(item)
            for item in data.get("records", [])
        ]
        counter = data.get("next_receipt_ref", 1)
        if type(counter) is not int or counter < 1:
            raise ValueError("Invalid receipt reference counter in context snapshot")
        counter = max(counter, ctx.receipt_index.last_number + 1)
        ctx._index_receipts()
        used_refs = set()
        for record in ctx.records:
            if record.evidence_ref == "":
                continue
            reference = record.evidence_ref
            if not isinstance(reference, str) or not re.fullmatch(r"receipt:[1-9][0-9]*", reference):
                raise ValueError("Invalid receipt reference in context snapshot")
            if reference in used_refs:
                raise ValueError("Duplicate receipt reference in context snapshot")
            used_refs.add(reference)
            counter = max(counter, int(reference.split(":", 1)[1]) + 1)
        # Old snapshots have no aliases. Assign once, above every retained or
        # previously allocated number; subsequent snapshots preserve the mapping.
        for record in ctx.records:
            if record.evidence_ref == "":
                record.evidence_ref = f"receipt:{counter}"
                counter += 1
        ctx.next_receipt_ref = counter
        by_id = {r.id: r for r in ctx.records}
        ctx._last_failure = by_id.get(data.get("last_failure_id"))
        ctx._last_need_result = by_id.get(data.get("last_need_result_id"))
        ctx._pending_auto_result = by_id.get(data.get("pending_auto_result_id"))
        return ctx


def _edit_payload(edits) -> str | None:
    """One unambiguous ledger body uses the existing payload budget and recall store."""
    return None if edits is None else json.dumps(edits, ensure_ascii=False, separators=(",", ":"))


def _command_hash(command: Command) -> str:
    parts = [
        command.tool or "",
        command.path or "",
        command.dest or "",
        command.cmd or "",
        command.content or "",
        command.old_text or "",
        command.new_text or "",
    ]
    if command.cwd is not None:
        parts.extend(["cwd", command.cwd])
    if command.tool == 'recall':
        parts.extend([command.ref or '', str(command.offset if command.offset is not None else 0),
                      str(command.limit if command.limit is not None else 8000)])
        if command.query is not None:
            parts.append(command.query)
    elif command.tool == 'read':
        if command.glob is not None:
            parts.append("glob=" + command.glob)
        if command.offset is not None or command.limit is not None:
            parts.extend([str(command.offset), str(command.limit)])
    elif command.tool == 'edit' and command.match == 'file':
        parts.append('match=file')
    elif command.tool == 'edit' and command.edits is not None:
        parts.append('edits=' + json.dumps(command.edits, sort_keys=True))
    elif command.tool == 'python' and command.ref is not None:
        parts.append(command.ref)
    # Preserve existing snapshot hashes for ordinary commands. A literal NUL
    # in an argument must not be mistaken for a boundary between arguments.
    if any("\0" in part for part in parts):
        payload = b"\xff" + json.dumps(parts, ensure_ascii=True).encode("ascii")
    else:
        payload = "\0".join(parts).encode("utf-8", errors="surrogatepass")
    return hashlib.sha256(payload).hexdigest()[:16]


def _result_summary(command: Command, result: ExecutionResult) -> str:
    if not result.success:
        return _clip_inline(result.error or "failed")
    if command.tool in ("write", "append"):
        return f"{command.tool} {result.bytes_written} bytes to {command.path}"
    if command.tool == "edit":
        return f"edit applied to {command.path}; {result.bytes_written} bytes after edit"
    if command.tool == "copy":
        return f"copied {command.path} -> {command.dest}; {result.bytes_written} bytes"
    if command.tool in ("mkdir", "touch"):
        return f"{command.tool} {command.path}"
    if command.tool in ("bash", "python"):
        return f"{command.tool} exit_code={result.exit_code} stdout={_clip_inline(result.stdout, 120)} stderr={_clip_inline(result.stderr, 120)}"
    return f"{command.tool} ok"


def _clip_inline(text: str, max_chars: int = 180) -> str:
    text = " ".join((text or "").split())
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 15] + " ...[clipped]"
