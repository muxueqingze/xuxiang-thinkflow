"""Attach harness observations to tool results without inventing a user turn."""
from __future__ import annotations
from html import escape
import json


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
    args = f'id="{record.id}" path="{escape(record.path, quote=True)}"'
    if record.need_result:
        args += ' need_result="true"'
    if record.tool == "read":
        for name in ("offset", "limit", "glob"):
            value = getattr(record, name)
            if value is not None:
                args += f' {name}="{escape(str(value), quote=True)}"'
        return f'<tf-read {args} />'
    if record.tool == "edit":
        if record.match == "file":
            args += ' match="file"'
        pairs = json.loads(record.content) if record.content else [
            {"old_text": record.old_text, "new_text": record.new_text}]
        body = ''.join(f'<old>{pair["old_text"]}</old><new>{pair["new_text"]}</new>' for pair in pairs)
    else:
        body = record.content
    if not body or '</tf-' in body or '<\\/tf-' in body:
        return ""
    return f'<tf-{record.tool} {args}>{body}</tf-{record.tool}>'


def project_file_actions(messages, records, redact, *, include_reasoning=False):
    """The agent's final answer alone hides how it changed files. Link that turn to its receipts."""
    if not any('_thinkflow_actions' in item for item in messages):
        return messages
    by_ref = {record.evidence_ref: record for record in records}
    result = []
    for item in messages:
        if '_thinkflow_actions' in item:
            item = item.copy()
            actions = []
            visible_reasoning = (item.get("reasoning_content") or "") if include_reasoning else ""
            remaining = 4000
            for ref in item.pop('_thinkflow_actions'):
                if ref in by_ref:
                    text = _file_action(by_ref[ref], remaining, redact)
                    if text and len(text) <= remaining and text not in visible_reasoning and redact(text) == text:
                        actions.append(text)
                        remaining -= len(text)
            item['content'] = ''.join(actions) + item['content']
        result.append(item)
    return result


def project_read_results(messages: list[dict], complete_reads: dict[str, int], *,
                         include_reasoning: bool = False, counts: dict | None = None) -> list[dict]:
    """Reference exact duplicates in the request; keep persisted observations full.

    Sources come only from this retained message list. Rebuilding after compaction
    materializes a full result whenever its earlier source is no longer present.
    """
    sources: dict[str, str] = {}
    previous_assistant = None
    command_text: list[str] = []

    def project_text(content, item, identifier=None):
        spans = list(item.get('_thinkflow_reads', ()))
        if item.get('_thinkflow_writes'):
            spans.extend(item['_thinkflow_writes'])
            spans.sort(key=lambda s: s['start'])
        if identifier in complete_reads and content.startswith('[THINKFLOW RECEIPT '):
            start = content.find('\n') + 1
            if start and 'status="success"' in content[:start]:
                spans.insert(0, {'id': identifier, 'start': start,
                                 'end': start + complete_reads[identifier]})
        if not spans:
            return content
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
                command = f'<tf-{tool} id="{span["id"]}" path="{span["path"]}">{body}</tf-{tool}>'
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
            if (span['id'] in complete_reads and len(payload) == complete_reads[span['id']]
                    and source and len(reference) < len(payload)):
                chunks.append(reference)
                if counts is not None:
                    counts["read_results"] += 1
            else:
                chunks.append(payload)
                if span['id'] in complete_reads:
                    sources.setdefault(payload, f'read result {span["id"]}')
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
