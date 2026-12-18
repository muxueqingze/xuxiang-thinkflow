"""Attach harness observations to tool results without inventing a user turn."""
from __future__ import annotations
import hashlib
import json
import re

from .context import CURSOR_LABEL, OBSERVATION_HEADERS
from .parser import TOOLS, escape_attribute, parse_attributes

_RECEIPT_PREFIX = "[THINKFLOW RECEIPT "
_TAGS = (*(f'<{tool} ' for tool in TOOLS), _RECEIPT_PREFIX)
RECEIPT_OPENINGS = (*_TAGS, '<tool name="')
OBSERVATION = re.compile(
    "|".join(map(re.escape, OBSERVATION_HEADERS))
    + r'|(?:' + '|'.join(map(re.escape, _TAGS)) + r'|<tool name="[^"\n<>]+" )'
    + r'id="[^"\n<>]+" evidence_ref="receipt:[0-9]+"'
    + "|" + re.escape(CURSOR_LABEL) + r"[0-9]+\r?\nrequest:[0-9]+:"
)


def project_receipt_echo(message):
    """Earlier sessions could store model-generated receipts. Retain the original and any real calls."""
    if message.get("role") != "assistant" or message.get("tool_calls"):
        return message
    content = message.get("content")
    if isinstance(content, list):
        if any(block.get("type") == "tool_use" for block in content):
            return message  # A native call can carry a literal protocol example.
        text = "".join(block["text"] for block in content if block.get("type") == "text")
    else:
        text = content
    if not isinstance(text, str) or not OBSERVATION.match(text.lstrip()):
        return message
    kept = [block for block in content if block.get("type") != "text"] if isinstance(content, list) else ""
    return {**message, "content": kept, "_thinkflow_rejected": True}


def native_receipt(identifier, evidence, tool, status):
    return (f'{_RECEIPT_PREFIX}id="{escape_attribute(identifier)}" evidence_ref="{evidence}" '
            f'tool="{escape_attribute(tool)}" status="{status}"]\n')


def receipt_header(text: str) -> dict[str, str]:
    if not text.startswith(_RECEIPT_PREFIX):
        return {}
    end = text.find("\n")
    line = text[:end] if end >= 0 else text
    try:
        return parse_attributes(line[len(_RECEIPT_PREFIX):-1]) if line.endswith("]") else {}
    except ValueError:
        return {}  # A malformed historical header cannot certify delivery.


def _file_args(identifier, path, need_result, match):
    args = f'id="{identifier}" path="{escape_attribute(path)}"'
    if need_result:
        args += ' need_result="true"'
    if match == "file":
        args += ' match="file"'
    return args


def _file_action(record, remaining, redact):
    """Reconstruct a short file call from confirmed arguments, never a reasoning block."""
    if record.status != "success" or record.payload_clipped or record.native_fingerprint:
        return ""
    if record.tool not in ("read", "edit", "write", "append") or not record.id.isdecimal():
        return ""
    if not record.path or any(len(value or "") > remaining for value in
                              (record.path, record.old_text, record.new_text, record.content, record.glob)):
        return ""
    if any(redact(value) != value for value in (record.path, record.glob) if value):
        return ""
    args = _file_args(record.id, record.path, record.need_result, record.match)
    if record.tool == "read":
        for name in ("offset", "limit", "glob"):
            value = getattr(record, name)
            if value is not None:
                args += f' {name}="{escape_attribute(value)}"'
        return f'<tf-read {args} />'
    if record.tool == "edit":
        body = (''.join(f'<old>{item["old_text"]}</old><new>{item["new_text"]}</new>'
                        for item in json.loads(record.content)) if record.content else record.edit_body())
    else:
        body = record.content
    if not body or '</tf-' in body or '<\\/tf-' in body:
        return ""
    return f'<tf-{record.tool} {args}>{body}</tf-{record.tool}>'


def _paired_writes(messages):
    """Count a retained write body once, whether it lives in a call or its receipt."""
    paired = {}
    for item in messages:
        if item.get('role') == 'user' and isinstance(item.get('content'), str):
            for span in item.get('_thinkflow_writes', ()):
                paired[span['id']] = (item['content'], span)
    return paired


def _body_credit(record, paired):
    if record.id not in paired or record.payload_clipped:
        return 0
    source, span = paired[record.id]
    if (span['tool'], span['path'], span.get('need_result', False), span.get('match')) != (
            record.tool, record.path, record.need_result, record.match):
        return 0
    # Composite edits have a distinct JSON receipt. Only a verbatim match earns credit.
    payload = record.edit_body() if record.tool == "edit" and record.content is None else record.content
    body = f'>\n{payload}\n</{record.tool}>'
    return len(payload) if payload and source[span['start']:span['end']] == body else 0


def index_file_actions(records, write_target, redact):
    """Ordered rows survive JSON key sorting. Only the receipt ID selects a call."""
    return [f'{r.evidence_ref} {r.tool} {r.target_text(redact)}'.rstrip()
            for r in records if r.status == 'success' and (r.tool == 'read' or write_target(r.tool))]


def restore_file_actions(messages, records, write_target, redact):
    """Earlier snapshots retained bare IDs. Fill only labels backed by retained receipts."""
    old = [m for m in messages if any(' ' not in ref for ref in m.get('_thinkflow_actions', ()))]
    if old:
        refs = {ref for item in old for ref in item['_thinkflow_actions']}
        rows = index_file_actions((r for r in records if r.evidence_ref in refs), write_target, redact)
        labels = {row.partition(' ')[0]: row for row in rows}
        for item in old:
            item['_thinkflow_actions'] = [labels.get(ref, ref) for ref in item['_thinkflow_actions']]


def project_file_actions(messages, records, redact, *, include_reasoning=False):
    """The agent's final answer alone hides how it changed files. Link that turn to its receipts."""
    if not any('_thinkflow_actions' in item for item in messages):
        return messages
    by_ref = {record.evidence_ref: record for record in records}
    paired = _paired_writes(messages)
    result = []
    for item in messages:
        if '_thinkflow_actions' in item:
            item = item.copy()
            refs = item.pop('_thinkflow_actions')
            if item.get('tool_calls') or not isinstance(item.get('content'), str):
                # Native calls and signed blocks already carry their wire representation.
                result.append(item)
                continue
            actions = []
            visible_reasoning = (item.get("reasoning_content") or "") if include_reasoning else ""
            remaining = 4000
            for row in refs:
                ref = row.partition(' ')[0]
                if ref not in by_ref:
                    continue
                record = by_ref[ref]
                budget = remaining + _body_credit(record, paired)
                text = _file_action(record, budget, redact)
                if text and len(text) <= budget and text not in visible_reasoning and redact(text) == text:
                    actions.append(text)
                    remaining = budget - len(text)
            item['content'] = ''.join(actions) + item['content']
        result.append(item)
    return result


def _present_read_ids(messages: list[dict]) -> set[str]:
    present: set[str] = set()

    def success_receipt_start(text: str) -> bool:
        header = text.partition('\n')[0]
        return header.startswith('[THINKFLOW RECEIPT ') and 'status="success"' in header

    def collect(message: dict):
        for span in message.get('_thinkflow_reads', ()):
            present.add(span.get('id'))
        content = message.get('content')
        if isinstance(content, str):
            identifier = message.get('tool_call_id') if message.get('role') == 'tool' else None
            if identifier and success_receipt_start(content):
                present.add(identifier)
        elif isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                for span in block.get('_thinkflow_reads', ()):
                    present.add(span.get('id'))
                if (block.get('type') == 'tool_result' and not block.get('is_error')
                        and block.get('tool_use_id') and isinstance(block.get('content'), str)
                        and success_receipt_start(block['content'])):
                    present.add(block['tool_use_id'])

    for message in messages:
        collect(message)
    return present


def project_read_results(messages: list[dict],
                         complete_reads: dict[str, int | tuple[int, str]], *,
                         include_reasoning: bool = False, counts: dict | None = None) -> list[dict]:
    """Reference exact duplicates in the request; keep persisted observations full.

    Sources come only from this retained message list. Rebuilding after compaction
    materializes a full result whenever its earlier source is no longer present,
    and explicitly annotates that materialization instead of silently rewriting it.
    """
    sources: dict[str, str] = {}
    previous_assistant = None
    command_text: list[str] = []
    present_reads = _present_read_ids(messages)
    normalized_reads: dict[str, tuple[int, str | None]] = {}
    for identifier, value in complete_reads.items():
        if isinstance(value, tuple):
            length, digest = value
        else:
            length, digest = value, None
        normalized_reads[identifier] = (length, digest)
    complete_reads = normalized_reads
    missing_reads = sorted(identifier for identifier in complete_reads if identifier not in present_reads)
    missing_by_length: dict[int, list[str]] = {}
    missing_by_hash: dict[str, list[str]] = {}
    for identifier in missing_reads:
        length, digest = complete_reads[identifier]
        if digest is None:
            missing_by_length.setdefault(length, []).append(identifier)
        else:
            missing_by_hash.setdefault(digest, []).append(identifier)
    note_emitted = False

    def project_text(content, item, identifier=None):
        nonlocal note_emitted
        spans = list(item.get('_thinkflow_reads', ()))
        if item.get('_thinkflow_writes'):
            spans.extend(item['_thinkflow_writes'])
        if identifier in complete_reads and receipt_header(content).get('status') == 'success':
            start = content.find('\n') + 1
            if start:
                spans.insert(0, {'id': identifier, 'start': start,
                                 'end': start + complete_reads[identifier][0]})
        if '[THINKFLOW NOTE]' in content:
            note_emitted = True
        if not spans:
            return content
        spans.sort(key=lambda s: s['start'])
        chunks = []
        cursor = 0
        for span in spans:
            start, end = span['start'], span['end']
            chunks.append(content[cursor:start])
            payload = content[start:end]
            cursor = end
            if 'tool' in span:
                # Only omit an exact, identifiable command that is still present.
                # Different tag spelling or a vanished source keeps the full body.
                tool = span['tool']
                body = payload.removeprefix('>\n').removesuffix(f'\n</{tool}>')
                args = _file_args(span['id'], span['path'], span.get('need_result'), span.get('match'))
                command = f'<tf-{tool} {args}>{body}</tf-{tool}>'
                # The matching call normally belongs to the most recent turn.
                omit = any(command in text for text in reversed(command_text))
                if omit and counts is not None:
                    counts["write_results"] += 1
                chunks.append(' />' if omit else payload)
                continue
            source = sources.get(payload)
            if not source and payload == previous_assistant:
                source = 'the preceding assistant message in full'
            reference = (f'[Read succeeded. Exact same complete content as {source}; '
                         'use that retained content.]')
            if (span['id'] in complete_reads and len(payload) == complete_reads[span['id']][0]
                    and source and len(reference) < len(payload)):
                chunks.append(reference)
                if counts is not None:
                    counts["read_results"] += 1
            else:
                chunks.append(payload)
                if span['id'] in complete_reads:
                    sources.setdefault(payload, f'read result {span["id"]}')
                matching_missing = []
                if payload:
                    digest = hashlib.sha1(payload.encode("utf-8")).hexdigest()
                    matching_missing = missing_by_hash.get(digest, [])
                    if not matching_missing:
                        matching_missing = missing_by_length.get(len(payload), [])
                if (matching_missing and payload and source is None and not note_emitted):
                    chunks.append(
                        "\n[THINKFLOW NOTE] Earlier read result source(s) "
                        + ", ".join(matching_missing)
                        + " were compacted away; the full content is retained here."
                    )
                    note_emitted = True
        chunks.append(content[cursor:])
        return ''.join(chunks)

    projected = []
    for message in messages:
        if include_reasoning and message.get('reasoning_content'):
            command_text.append(message['reasoning_content'])
        for call in message.get('tool_calls', []):
            function = call.get('function', {})
            if function.get('name') == 'write':
                arguments = json.loads(function['arguments'])
                content = arguments.get('content')
                if isinstance(content, str):
                    sources.setdefault(content, f'write call {call["id"]}, content argument')
        content = message.get('content')
        if isinstance(content, str):
            if message.get('role') == 'assistant':
                command_text.append(content)
            text = project_text(content, message,
                                message.get('tool_call_id') if message.get('role') == 'tool' else None)
            if text != content:
                message = {**message, 'content': text}
        elif isinstance(content, list):
            blocks = []
            for block in content:
                if block.get('type') == 'tool_use' and block.get('name') == 'write':
                    payload = block['input'].get('content')
                    if isinstance(payload, str):
                        sources.setdefault(payload, f'write call {block["id"]}, content argument')
                elif block.get('type') == 'tool_result' and isinstance(block.get('content'), str):
                    text = project_text(block['content'], block,
                                        None if block.get('is_error') else block['tool_use_id'])
                    if text != block['content']:
                        block = {**block, 'content': text}
                elif block.get('type') == 'text' and message.get('role') == 'assistant':
                    command_text.append(block['text'])
                blocks.append(block)
            if any(before is not after for before, after in zip(content, blocks)):
                message = {**message, 'content': blocks}
        previous_assistant = (content if message.get('role') == 'assistant'
                              and isinstance(content, str) and not message.get('tool_calls') else None)
        projected.append(message)
    return projected


def with_observation(messages: list[dict], text: str, *, read_spans=(), write_spans=()) -> list[dict]:
    """Return a copy; persisted provider messages remain unchanged."""
    if not text:
        return list(messages)

    def attach(target, prefix=''):
        updated = {**target, 'content': prefix + text}
        for key, spans in (('_thinkflow_reads', read_spans), ('_thinkflow_writes', write_spans)):
            if spans:
                updated[key] = [*target.get(key, ()),
                    *({**span, 'start': span['start'] + len(prefix), 'end': span['end'] + len(prefix)}
                      for span in spans)]
        return updated

    if messages:
        last = messages[-1]
        content = last.get("content")
        if last.get("role") in ("tool", "user") and isinstance(content, str):
            return [*messages[:-1], attach(last, content + '\n\n')]
        if last.get("role") == "user" and isinstance(content, list):
            # Anthropic tool results have a user role, but are observations,
            # not a new instruction. Preserve IDs and error status verbatim.
            for index in range(len(content) - 1, -1, -1):
                block = content[index]
                if block.get("type") == "tool_result" and isinstance(block.get("content"), str):
                    blocks = list(content)
                    blocks[index] = attach(block, block['content'] + '\n\n')
                    return [*messages[:-1], {**last, "content": blocks}]
    return [*messages, attach({'role': 'user'})]
