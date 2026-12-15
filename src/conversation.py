"""Original user requests and the compacted view of a conversation.

Run input and admitted steering record requests. Provider ``user`` messages may also
be tool results or harness observations and are not a source of user intent.
"""
from __future__ import annotations

import io
import json
import re
from dataclasses import dataclass, field

from .recall import RECALL_PAGE_CHARS, recall_index, recall_text
from .session_delta import snapshot_tree


@dataclass
class ConversationContext:
    requests: list[dict] = field(default_factory=list)
    request_positions: dict[int, str] = field(default_factory=dict)
    summary_entries: list[str] = field(default_factory=list)
    summary_owner: str = ""
    summary: str = ""
    summary_blocks: list[str] = field(default_factory=list)
    compacted_messages: int = 0
    active_refs: list[str] = field(default_factory=list)
    pending_feedback_from: int | None = None

    def hold_feedback(self, position: int) -> None:
        """Keep the first unsent batch through any intervening steering or retries."""
        if self.pending_feedback_from is None or position < self.pending_feedback_from:
            self.pending_feedback_from = position

    def record_request(self, position: int, text: str, execution_input: str, *,
                       continuation: bool = False, attachment_paths=()) -> str:
        ref = f"request:{len(self.requests) + 1}"
        if continuation:
            if not self.active_refs:
                self.active_refs.append(self.current_ref)
            self.active_refs.append(ref)
        else:
            self.active_refs = []
        entry = {"ref": ref, "text": text}
        if execution_input != text:
            entry["execution_input"] = execution_input
            if attachment_paths:
                entry["attachment_paths"] = list(attachment_paths)
        self.requests.append(entry)
        self.request_positions[position] = ref
        return ref

    def finish_attachments(self):
        for ref in self.assignment_refs:
            entry = self.requests[int(ref.split(':')[1]) - 1]
            if entry.get('attachment_paths'):
                entry['attachments_delivered'] = True

    def project_attachments(self, messages: list[dict], threshold: int) -> list[dict]:
        """Reference large frozen files after their task has delivered."""
        if not threshold:
            return messages
        result = messages.copy()
        active = self.assignment_refs
        for index, ref in self.request_positions.items():
            entry = self.requests[int(ref.split(':')[1]) - 1]
            if ref in active or not entry.get('attachments_delivered'):
                continue
            execution, original = entry['execution_input'], entry['text']
            message = messages[index]
            if (len(execution) - len(original) <= threshold or not execution.startswith(original)
                    or not message['content'].startswith(execution)):
                continue
            paths = ', '.join(entry['attachment_paths'])
            view = f"{original}\n[Frozen files: {paths}. Full input: {ref}:input.]"
            updated = {**message, 'content': view + message['content'][len(execution):]}
            shift = len(view) - len(execution)
            for key in ('_thinkflow_reads', '_thinkflow_writes'):
                if key in message:
                    updated[key] = [{**s, 'start': s['start'] + shift, 'end': s['end'] + shift}
                                    for s in message[key]]
            result[index] = updated
        return result

    @property
    def current_ref(self) -> str:
        return self.requests[-1]["ref"] if self.requests else ""

    @property
    def current_input(self) -> str:
        entry = self.requests[-1]
        return entry.get("execution_input", entry["text"])

    @property
    def assignment_refs(self) -> list[str]:
        """The current assignment includes all its continuations, in order."""
        return self.active_refs or ([self.current_ref] if self.requests else [])

    @property
    def active_inputs(self) -> dict[str, str]:
        entries = (self.requests[int(ref.split(':')[1]) - 1] for ref in self.assignment_refs)
        return {entry['ref']: entry.get('execution_input', entry['text']) for entry in entries}

    def original_text(self, ref: str) -> str:
        match = re.fullmatch(r"request:([1-9][0-9]*)(:input)?", ref) if isinstance(ref, str) else None
        if not match:
            raise ValueError("ref must be request:<number> or request:<number>:input")
        number = int(match[1])
        if number > len(self.requests):
            raise ValueError(f"Unknown request reference: {ref}")
        entry = self.requests[number - 1]
        if match[2]:
            if "execution_input" not in entry:
                raise ValueError(f"No separate execution input for {ref}")
            return entry["execution_input"]
        return entry["text"]

    def request_hits(self, query=None, *, include_current=False):
        """One tagged excerpt per user instruction, newest first. Attachments stay separate."""
        last = len(self.requests) if include_current else len(self.requests) - 1
        for index in range(last - 1, -1, -1):
            entry = self.requests[index]
            text = entry["text"]
            match = text.find(query) if query else 0
            if match < 0:
                continue
            start = max(0, match - 96)
            end = start + 320
            excerpt = ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")
            yield dict(ref=entry['ref'], offset=start, excerpt=excerpt, expanded="execution_input" in entry)

    def request_index(self, query=None, *, include_current=False):
        for hit in self.request_hits(query, include_current=include_current):
            attachment = f' input={hit["ref"]}:input' if hit["expanded"] else ""
            yield f'{hit["ref"]} offset={hit["offset"]}{attachment} {json.dumps(hit["excerpt"], ensure_ascii=False)}'

    def recall(self, ref: str, offset: int = 0, limit: int = RECALL_PAGE_CHARS, query=None) -> str:
        if ref == "requests":
            return recall_index(ref, self.request_index(query), offset, limit, query)
        text = self.original_text(ref)
        kind = "execution input" if ref.endswith(":input") else "request"
        with io.StringIO(text, newline="") as source:
            return recall_text(source, len(text), ref, kind, offset, limit, query)

    def to_dict(self) -> dict:
        return {
            "requests": snapshot_tree(self.requests),
            "request_positions": {str(key): value for key, value in self.request_positions.items()},
            "summary_entries": list(self.summary_entries),
            **({"summary_owner": self.summary_owner} if self.summary_owner else {}),
            "summary": self.summary,
            "summary_blocks": list(self.summary_blocks),
            "compacted_messages": self.compacted_messages,
            **({"active_refs": list(self.active_refs)} if self.active_refs else {}),
            **({"pending_feedback_from": self.pending_feedback_from}
               if self.pending_feedback_from is not None else {}),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "ConversationContext":
        blocks = [str(block) for block in data.get("summary_blocks", []) or []]
        summary = str(data.get("summary", "") or "")
        if not blocks and summary:
            blocks = [summary]
        if not summary and blocks:
            summary = blocks[0]
        return cls(
            requests=snapshot_tree(data.get("requests", [])),
            request_positions={int(key): value for key, value in data.get("request_positions", {}).items()},
            summary_entries=list(data.get("summary_entries", [])),
            summary_owner=data.get("summary_owner", ""),
            summary=summary,
            summary_blocks=blocks,
            compacted_messages=data.get("compacted_messages", 0),
            active_refs=list(data.get('active_refs', [])),
            pending_feedback_from=data.get('pending_feedback_from'),
        )
