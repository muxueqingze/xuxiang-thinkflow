"""Project the two persisted provider wire formats into the current request."""
from __future__ import annotations

import json

from .feedback import project_receipt_echo, receipt_header

ANTHROPIC_THINKING_SOURCE = '_thinkflow_anthropic_thinking_source'
ANTHROPIC_THINKING_BLOCKS = ('thinking', 'redacted_thinking')
OPENAI_REASONING_SOURCE = '_thinkflow_openai_reasoning_source'
_LOCAL_KEYS = ('_thinkflow_reads', '_thinkflow_writes', '_thinkflow_actions', '_thinkflow_runtime', '_thinkflow_rejected',
               ANTHROPIC_THINKING_SOURCE, OPENAI_REASONING_SOURCE)


def project_reasoning(messages: list[dict], current_source: str | None) -> list[dict]:
    """Filter before deduplication so hidden reasoning can never stand in for a tool result."""
    projected = []
    for message in messages:
        message = project_receipt_echo(message)
        if 'reasoning_content' in message or OPENAI_REASONING_SOURCE in message:
            message = message.copy()
            origin = message.pop(OPENAI_REASONING_SOURCE, None)
            if not current_source or origin != current_source:
                message.pop('reasoning_content', None)
        projected.append(message)
    return projected


def strip_feedback_spans(item: dict) -> dict:
    """Internal locations never belong in provider input or summary excerpts."""
    if any(key in item for key in _LOCAL_KEYS):
        return {key: value for key, value in item.items() if key not in _LOCAL_KEYS}
    return item


def project_messages(messages: list[dict], target_format: str, *, anthropic_source: str | None = None,
                     delivered_reads: set[str] | None = None) -> list[dict]:
    """Project history without editing it. Replay opaque Anthropic blocks only to their source."""
    projected: list[dict] = []
    for original in messages:
        if delivered_reads is not None:
            blocks = original.get('content')
            observations = ([block for block in blocks if block.get('type') == 'tool_result']
                            if isinstance(blocks, list) else [original])
            for result in observations:
                delivered_reads.update(span['id'] for span in result.get('_thinkflow_reads', ()))
                native_id = result.get('tool_use_id') or result.get('tool_call_id')
                text = result.get('content')
                if native_id and isinstance(text, str):
                    header = receipt_header(text)
                    if header.get('status') == 'success' and header.get('tool') in ('read', 'grep'):
                        delivered_reads.add(native_id)
        message = strip_feedback_spans(original)
        content = message.get('content')
        # Preserve source positions through per-message budgeting. Only the
        # final wire view can drop an empty reasoning-only or file-action turn.
        if (message.get('role') == 'assistant' and not content and not message.get('tool_calls')
                and not (target_format == 'openai' and message.get('reasoning_content'))):
            continue
        if isinstance(content, list):
            content = [strip_feedback_spans(block) for block in content]
            message = {**message, 'content': content}
        if target_format == 'anthropic':
            if (message.get('role') == 'assistant' and isinstance(content, list)
                    and (anthropic_source is None or original.get(ANTHROPIC_THINKING_SOURCE) != anthropic_source)):
                visible = [block for block in content if block.get('type') not in ANTHROPIC_THINKING_BLOCKS]
                if len(visible) != len(content):
                    if not visible:
                        continue
                    content = visible
                    message = {**message, 'content': content}
            if message.get('role') == 'tool':
                block = {'type': 'tool_result', 'tool_use_id': message['tool_call_id'],
                         'content': content}
                # Native ThinkFlow results carry their actual status in the first
                # receipt line; retain the entire error body as well as its flag.
                if header := receipt_header(content):
                    block['is_error'] = header.get('status') != 'success'
                if projected and projected[-1].get('role') == 'user' and isinstance(projected[-1].get('content'), list) and all(
                        item.get('type') == 'tool_result' for item in projected[-1]['content']):
                    projected[-1] = {**projected[-1], 'content': [*projected[-1]['content'], block]}
                else:
                    projected.append({'role': 'user', 'content': [block]})
                continue
            if message.get('tool_calls'):
                blocks = [{'type': 'text', 'text': content}] if isinstance(content, str) and content else []
                if isinstance(content, list):
                    blocks.extend(content)
                blocks.extend({'type': 'tool_use', 'id': call['id'],
                               'name': call['function']['name'],
                               'input': json.loads(call['function']['arguments'])}
                              for call in message['tool_calls'])
                message = {'role': 'assistant', 'content': blocks}
            elif 'reasoning_content' in message:
                message = {key: value for key, value in message.items() if key != 'reasoning_content'}
                if not content:
                    continue
            projected.append(message)
            continue

        if not isinstance(content, list) or not any(
                block.get('type') in ('tool_use', 'tool_result', 'thinking', 'redacted_thinking')
                for block in content):
            projected.append(message)
            continue
        text_blocks = [block for block in content if block.get('type') == 'text']
        if message['role'] == 'assistant':
            calls = [{'id': block['id'], 'type': 'function', 'function': {
                'name': block['name'], 'arguments': json.dumps(block['input'], ensure_ascii=False)}}
                for block in content if block.get('type') == 'tool_use']
            if text_blocks or calls:
                converted = {'role': 'assistant', 'content': text_blocks or None}
                if calls:
                    converted['tool_calls'] = calls
                projected.append(converted)
        else:
            projected.extend({'role': 'tool', 'tool_call_id': block['tool_use_id'],
                              'content': block['content']}
                             for block in content if block.get('type') == 'tool_result')
            if text_blocks:
                projected.append({'role': message['role'], 'content': text_blocks})
    return projected
