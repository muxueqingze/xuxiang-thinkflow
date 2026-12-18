"""
Deterministic context compaction for ThinkFlow.

The compactor never calls a model. It keeps the newest messages verbatim and
turns older history into a bounded, inspectable summary message.
"""

from __future__ import annotations

import json
import re
from bisect import bisect_left
from dataclasses import dataclass, replace
from typing import Any

from .context import ContextManager
from .context_budget import clip_excerpt, estimate_message_tokens
from .conversation import ConversationContext
from .feedback import project_receipt_echo
from .message_projection import ANTHROPIC_THINKING_BLOCKS, strip_feedback_spans
from .parser import TOOLS as EXECUTOR_TOOLS
from .recall import primary_output


COMPACTION_HEADER = "[THINKFLOW COMPACTED CONTEXT]"


@dataclass
class CompactionConfig:
    enabled: bool = True
    max_messages: int = 80
    max_chars: int = 200_000
    keep_recent_messages: int = 30
    max_summary_chars: int = 16_000
    max_item_chars: int = 900
    max_summary_blocks: int = 4
    max_summary_entries: int = 1000
    max_input_tokens: int = 0
    keep_recent_tokens: int = 0
    prior_attachment_chars: int = 8000

    @classmethod
    def from_config(cls, config: dict) -> "CompactionConfig":
        raw = config.get("compaction", {}) or {}
        return cls(
            enabled=bool(raw.get("enabled", True)),
            max_messages=int(raw.get("max_messages", 80)),
            max_chars=int(raw.get("max_chars", 200_000)),
            keep_recent_messages=int(raw.get("keep_recent_messages", 30)),
            max_summary_chars=int(raw.get("max_summary_chars", 16_000)),
            max_item_chars=int(raw.get("max_item_chars", 900)),
            max_summary_blocks=int(raw.get("max_summary_blocks", 4)),
            max_summary_entries=int(raw.get("max_summary_entries", 1000)),
            max_input_tokens=int(raw.get("max_input_tokens", 0)),
            keep_recent_tokens=int(raw.get("keep_recent_tokens", 0)),
            prior_attachment_chars=int(raw.get("prior_attachment_chars", 8000)),
        )


@dataclass
class CompactionStats:
    changed: bool
    before_messages: int
    after_messages: int
    before_chars: int
    after_chars: int
    compacted_messages: int = 0
    # Length of the summary block written by this compaction call; 0 when no new
    # block was produced (a merged replacement block reports its rebuilt length).
    summary_chars: int = 0


def estimate_message_chars(messages: list[dict[str, Any]]) -> int:
    """Estimate request payload size without counting provider metadata."""
    return sum(len(_stable_json(message)) for message in messages)


def authoritative_output_sizes(records) -> dict[str, int]:
    """Map full output refs that the context actually archived to their stored sizes."""
    sizes: dict[str, int] = {}
    for record in records or ():
        refs = getattr(record, "output_refs", None)
        record_sizes = getattr(record, "output_sizes", None)
        if not isinstance(refs, dict) or not isinstance(record_sizes, dict):
            continue
        for name, ref in refs.items():
            size = record_sizes.get(name)
            if (isinstance(ref, str) and ref and isinstance(size, int)
                    and not isinstance(size, bool) and size > 0):
                sizes[ref] = size
    return sizes


class ReceiptAuthority:
    """Verify receipt and channel references independently of output lengths."""

    def __init__(self, context: ContextManager):
        self.context = context
        self.refs = {record.evidence_ref for record in context.records}
        for record in context.records:
            self.refs.update(record.output_refs.values())
        self.output_sizes = authoritative_output_sizes(context.records)

    def __contains__(self, ref: str) -> bool:
        if ref in self.refs or ref in self.context.output_index:
            return True
        # Legacy receipts without request attribution can still have output aliases.
        if primary_output(self.context.output_index, ref + ':'):
            return True
        match = re.fullmatch(r'receipt:([1-9][0-9]*)', ref)
        if not match or len(match[1]) > len(str(self.context.next_receipt_ref)):
            return False
        # Open historical pages only for referenced receipts outside the live window.
        if self.context.receipt_index.find(int(match[1]), self.context.outputs):
            self.refs.add(ref)
            return True
        return False

    def output_size(self, ref: str) -> int | None:
        if ref in self.output_sizes:
            return self.output_sizes[ref]
        alias = self.context.output_index.get(ref)
        if alias:
            return self.context.outputs.entries[alias]['chars']
        return None


_Authority = ReceiptAuthority | dict[str, int]


def compact_messages(
    messages: list[dict[str, Any]],
    config: CompactionConfig,
    *,
    force: bool = False,
    history: ConversationContext | None = None,
    request_size: tuple[int, list[int]] | None = None,
    authoritative_outputs: _Authority | None = None,
) -> tuple[list[dict[str, Any]], CompactionStats]:
    """Compact messages if limits are exceeded.

    Returns a new message list and stats. The newest messages stay verbatim.
    Older messages become summary user messages so both OpenAI-compatible and
    Anthropic-compatible APIs can consume them.
    """
    before_messages = len(messages)
    chars = [len(_stable_json(message)) for message in messages]
    before_chars = sum(chars)
    stats = CompactionStats(
        changed=False,
        before_messages=before_messages,
        after_messages=before_messages,
        before_chars=before_chars,
        after_chars=before_chars,
    )

    if not messages or (not config.enabled and not force):
        return list(messages), stats

    history = history if history is not None else ConversationContext()
    # A truncated generation can exhaust the entire next request by itself.
    # Keep the preceding work (especially the last read) instead of pinning a
    # detached thinking block and evicting everything the model can act on.
    if (0 < config.max_chars < chars[-1]
            or (request_size is not None and 0 < config.max_input_tokens < request_size[1][-1])):
        tail = messages[-1]
        body = tail.get('content')
        thinking_only = (not body and tail.get('reasoning_content')) or (
            isinstance(body, list) and body and all(b.get('type') in ANTHROPIC_THINKING_BLOCKS for b in body))
        if (tail.get('role') == 'assistant' and thinking_only and not tail.get('tool_calls')
                and not tail.get('_thinkflow_actions') and history.pending_feedback_from is None):
            messages = messages[:-1]
            before_messages -= 1
            before_chars -= chars.pop()
            stats = replace(stats, changed=True, after_messages=before_messages,
                            after_chars=before_chars, compacted_messages=1)
            if request_size is not None:
                total, costs = request_size
                request_size = (total - costs[-1], costs[:-1])

    over_messages = config.max_messages > 0 and before_messages > config.max_messages
    over_chars = config.max_chars > 0 and before_chars > config.max_chars
    over_tokens = request_size is not None and 0 < config.max_input_tokens < request_size[0]
    if not messages or (not force and not (over_messages or over_chars or over_tokens)):
        return list(messages), stats

    active_inputs = history.active_inputs
    active_positions = {position: ref for position, ref in history.request_positions.items()
                        if ref in active_inputs}
    # A user correction may follow a just-finished batch before its first send.
    # Keep the whole unsent suffix, including native calls paired with results.
    # An explicit /compact can still discard an unacknowledged observation.
    pending = history.pending_feedback_from
    protected_start = before_messages - 1 if force or pending is None else pending
    last_batch = _adjust_split_for_tool_messages(messages, protected_start)
    # The newest native call/results and all active user inputs are indivisible.
    # Reserve space for both before choosing the rolling history window.
    pinned_inputs = {i: {"role": "user", "content": active_inputs[ref]}
                     for i, ref in active_positions.items() if i < last_batch}
    existing_blocks = list(history.summary_blocks)
    if not existing_blocks and history.summary:
        existing_blocks = [history.summary]
    block_texts = {text for text in existing_blocks if text}
    summary_positions = [index for index, message in enumerate(messages)
                         if message.get("role") == "user" and isinstance(message.get("content"), str)
                         and message.get("content") in block_texts]
    # Both measurements must reserve the same eventual summary. The local
    # transcript can be much larger than the projected provider messages.
    cap = config.max_summary_chars
    if over_chars:
        cap = min(cap, max(200, config.max_chars // 4))
    if over_tokens:
        cap = min(cap, max(200, config.max_input_tokens))
    if cap != config.max_summary_chars:
        config = replace(config, max_summary_chars=cap)
    pressure = []
    summary_char_sizes = {index: chars[index] for index in summary_positions}
    char_split = token_split = None
    if over_chars:
        protected = {i: len(_stable_json(m)) for i, m in pinned_inputs.items()}
        protected.update(summary_char_sizes)
        char_split = _pressure_split(chars, before_chars, config.max_chars,
            protected, cap + 32, last_batch, False)
        pressure.append(char_split)
    if over_tokens:
        input_tokens, message_tokens = request_size
        protected = {i: estimate_message_tokens(m) for i, m in pinned_inputs.items()}
        protected.update({index: estimate_message_tokens(messages[index]) for index in summary_positions})
        token_split = _pressure_split(message_tokens, input_tokens, config.max_input_tokens,
            protected, cap // 2, last_batch, False)
        pressure.append(token_split)
    # Existing summary blocks are pinned to keep the cached prefix stable. Under
    # size pressure, when the remaining evictable messages cannot free room,
    # rebuild the blocks as one bounded summary instead of stalling over limit.
    pressure_merge = bool(existing_blocks and summary_positions) and (
        (over_chars and char_split == 0) or (over_tokens and token_split == 0))
    count_protected = {index: 1 for index in summary_positions}
    count_protected.update(dict.fromkeys(pinned_inputs, 1))
    count_split = (_pressure_split([1] * before_messages, before_messages, config.max_messages,
                   count_protected, 1, last_batch, False) if over_messages else 0)
    if over_messages and not over_chars and not over_tokens and config.keep_recent_messages > 0:
        keep_split = max(1, before_messages - max(1, config.keep_recent_messages))
        if count_split > keep_split:
            pinned_before = {pos for pos, ref in active_positions.items() if pos < keep_split}
            has_new_entry = False
            for pos, message in enumerate(messages[:keep_split]):
                if pos in summary_positions:
                    continue
                if pos in pinned_before:
                    ref = active_positions[pos]
                    active_text = active_inputs[ref]
                    content = message.get("content", "")
                    if isinstance(content, str) and content[len(active_text):].strip():
                        has_new_entry = True
                        break
                    continue
                has_new_entry = True
                break
            prefix_count = (len([pos for pos in summary_positions if pos < keep_split])
                            + len(pinned_before) + (1 if has_new_entry else 0))
            if prefix_count + (before_messages - keep_split) <= config.max_messages:
                count_split = keep_split
    size_split = max(pressure, default=0)
    boundary = max(count_split, size_split)
    if not force and not boundary and not pressure_merge:
        return list(messages), stats

    must_shrink = over_chars and not (force or over_tokens or over_messages)
    if must_shrink:
        trimmed = _retire_traces(messages, chars, history, last_batch, config.max_chars, stats)
        if trimmed:
            return trimmed

    summary_floor = summary_positions[-1] + 1 if summary_positions else 0
    minimum = max(size_split, summary_floor)
    if count_split and not size_split:
        first_real = next((i + 1 for i in range(last_batch)
                           if i not in summary_positions and i not in pinned_inputs), 0)
        minimum = max(minimum, first_real)
    split_at = _recent_boundary(messages, config, force, max(boundary, summary_floor),
                                last_batch, minimum)
    if not split_at:
        return list(messages), stats
    return _summarize(messages, split_at, config, history, stats, sum(chars[split_at:]), must_shrink,
                      authoritative_outputs, pressure_merge=pressure_merge)


def _remap_positions(history, kept):
    """Map messages and the pending boundary through an ordered list of retained indices."""
    positions = history.request_positions
    history.request_positions = {n: positions[i] for n, i in enumerate(kept) if i in positions}
    if history.pending_feedback_from is not None:
        history.pending_feedback_from = bisect_left(kept, history.pending_feedback_from)


def _retire_traces(messages, chars, history, boundary, limit, stats):
    """Reclaim older, unpaired reasoning before evicting any visible evidence."""
    pending = history.pending_feedback_from
    # Protect current thinking before unsent feedback. A concluded text reply
    # can keep its prose even if its trace alone would crowd out every read.
    if pending and not messages[pending - 1].get("content") and chars[pending - 1] <= limit:
        boundary = min(boundary, pending - 1)
    if pending is None and boundary == len(messages) - 1 and chars[-1] > limit:
        boundary += 1
    result = list(messages)
    remaining, retired = stats.after_chars, 0
    for i in range(boundary):
        message = messages[i]
        if (message.get("role") != "assistant" or not message.get("reasoning_content")
                or message.get("tool_calls") or message.get("_thinkflow_actions")
                or "_thinkflow_runtime" in message or isinstance(message.get("content"), list)):
            continue
        remaining -= chars[i]
        retired += 1
        if message.get("content"):
            result[i] = {**message, "reasoning_content": ""}
            remaining += len(_stable_json(result[i]))
        else:
            result[i] = None
        if remaining <= limit:
            break
    if remaining > limit:
        return
    kept = [i for i, item in enumerate(result) if item is not None]
    _remap_positions(history, kept)
    return [result[i] for i in kept], replace(
        stats, changed=True, after_chars=remaining, after_messages=len(kept),
        compacted_messages=stats.compacted_messages + retired)


def _recent_boundary(messages, config, force, pressure_split, last_batch, minimum):
    """Keep a contiguous suffix starting at a complete provider batch."""
    if config.keep_recent_tokens > 0:
        split_at = _split_for_recent_tokens(messages, config.keep_recent_tokens)
    else:
        split_at = max(0, len(messages) - max(1, config.keep_recent_messages))
        if force and len(messages) > 1:
            split_at = max(1, split_at)
    split_at = min(max(split_at, pressure_split), last_batch)
    before = _adjust_split_for_tool_messages(messages, split_at)
    if before >= minimum:
        return before
    while split_at < last_batch and _is_tool_result(messages[split_at]):
        split_at += 1
    return split_at


def _summarize(messages, split_at, config, history, stats, recent_chars, must_shrink,
               authoritative_outputs=None, *, pressure_merge=False):
    """Fold the selected prefix and move instruction and pending feedback positions together."""
    older = messages[:split_at]
    active_inputs = history.active_inputs
    active_positions = {position: ref for position, ref in history.request_positions.items()
                        if ref in active_inputs}
    pinned = {position: ref for position, ref in sorted(active_positions.items()) if position < split_at}
    existing_blocks = list(history.summary_blocks)
    if not existing_blocks and history.summary:
        existing_blocks = [history.summary]
    block_texts = {text for text in existing_blocks if text}
    pending = history.pending_feedback_from
    entries = _observation_entries(history)
    owner = history.summary_owner
    count = history.compacted_messages
    visible = set(active_inputs) | {ref for position, ref in history.request_positions.items()
                                    if position >= split_at}
    expanded_requests = {entry["ref"] for entry in history.requests[:-1] if "execution_input" in entry}
    retained_prefix = []
    pinned_messages = []
    pinned_old_positions = []
    pinned_positions_new = {}
    new_entries = []
    for position, message in enumerate(older):
        if (message.get("role") == "user" and isinstance(message.get("content"), str)
                and message.get("content") in block_texts):
            retained_prefix.append(message)
            continue
        if position in history.request_positions:
            # Instructions have a separate, lossless source. Only the appended
            # observation belongs in the rolling excerpts, never a frozen file.
            ref = history.request_positions[position]
            owner = ref
            request = history.requests[int(ref.partition(':')[2]) - 1]
            instruction = request.get('execution_input', request['text'])
            content = message.get("content", "")
            suffix = content[len(instruction):].strip() if isinstance(content, str) else ""
            if position in pinned:
                active_text = active_inputs[ref]
                retained_prefix.append({"role": "user", "content": active_text})
                pinned_positions_new[len(retained_prefix) - 1] = ref
                pinned_messages.append({"role": "user", "content": active_text})
                pinned_old_positions.append(position)
            if not suffix:
                if position not in pinned:
                    count += 1
                continue
            message = {"role": "observation", "content": suffix}
        elif position in pinned:
            ref = pinned[position]
            active_text = active_inputs[ref]
            content = message.get("content", "")
            suffix = content[len(active_text):].strip() if isinstance(content, str) else ""
            retained_prefix.append({"role": "user", "content": active_text})
            pinned_positions_new[len(retained_prefix) - 1] = ref
            pinned_messages.append({"role": "user", "content": active_text})
            pinned_old_positions.append(position)
            if not suffix:
                continue
            message = {"role": "observation", "content": suffix}
        count += 1
        entry = _message_to_summary_line(count, message, config.max_item_chars, owner,
                                         authoritative_outputs)
        entries.append(entry)
        new_entries.append(entry)
        # Independent entries let even a small summary keep the newest whole links.
        if links := message.get('_thinkflow_actions'):
            if config.max_item_chars > 0:
                links = _budgeted_rows(links, config.max_item_chars + 1)
            for row in links:
                link_entry = f"{owner} {row}".lstrip()
                entries.append(link_entry)
                new_entries.append(link_entry)

    if config.max_summary_entries > 0:
        entries = _compact_summary_entries(entries, config.max_summary_entries,
                                           config.max_item_chars, authoritative_outputs)
    # Unbounded summary blocks eventually crowd out every other message and
    # prevent compaction from advancing. At the block cap, rebuild one block
    # from the (bounded) entry list. This rewrites the cached prefix once per
    # ~max_summary_blocks compactions instead of resetting the cache on every
    # compaction (the earlier block-append design preserved the prefix but let
    # blocks grow without bound).
    merge_blocks = ((config.max_summary_blocks > 0
                     and len(existing_blocks) >= config.max_summary_blocks)
                    or (pressure_merge and len(existing_blocks) > 0))
    new_summary = ""
    new_block = None
    if merge_blocks:
        new_summary, _kept = _build_summary(entries, config, count=count, history=history,
                                            has_expanded_requests=bool(expanded_requests), visible=visible,
                                            authoritative_outputs=authoritative_outputs)
        new_block = {"role": "user", "content": new_summary}
        # Pinned messages stay in their relative order after the merged block.
        prefix = [new_block] + pinned_messages
        pinned_positions_new = {index + 1: active_positions[position]
                                for index, position in enumerate(pinned_old_positions)}
    else:
        if new_entries or not existing_blocks:
            new_summary, _kept = _build_summary(new_entries, config, count=count, history=history,
                                                has_expanded_requests=bool(expanded_requests), visible=visible,
                                                authoritative_outputs=authoritative_outputs)
            new_block = {"role": "user", "content": new_summary}
        if existing_blocks:
            prefix = list(retained_prefix)
            if new_block is not None:
                prefix.append(new_block)
        else:
            prefix = ([new_block] if new_block is not None else []) + list(retained_prefix)
            if new_block is not None:
                pinned_positions_new = {index + 1: ref for index, ref in pinned_positions_new.items()}
    compacted = prefix + messages[split_at:]
    after_chars = estimate_message_chars(prefix) + recent_chars
    if compacted == messages or (must_shrink and after_chars >= stats.after_chars):
        return list(messages), stats
    history.summary_entries = entries
    history.summary_owner = owner
    if merge_blocks:
        history.summary_blocks = [new_summary]
        history.summary = new_summary
    else:
        if new_block is not None:
            existing_blocks.append(new_summary)
        history.summary_blocks = existing_blocks
        history.summary = existing_blocks[0] if existing_blocks else ""
    history.compacted_messages = count
    positions = {position - split_at + len(prefix): ref
                 for position, ref in history.request_positions.items() if position >= split_at}
    positions.update(pinned_positions_new)
    history.request_positions = positions
    if pending is not None:
        history.pending_feedback_from = len(prefix) + max(0, pending - split_at)

    return compacted, replace(stats, changed=True, after_messages=len(compacted), after_chars=after_chars,
                              compacted_messages=stats.compacted_messages + len(older),
                              summary_chars=len(new_summary))


def _split_for_recent_tokens(messages: list[dict[str, Any]], budget: int) -> int:
    """Find the longest suffix within budget, always keeping the last message."""
    last = len(messages) - 1
    remaining = budget - estimate_message_tokens(messages[last])
    for position in range(last - 1, -1, -1):
        remaining -= estimate_message_tokens(messages[position])
        if remaining < 0:
            return position + 1
    return 0


def _pressure_split(sizes: list[int], total: int, limit: int, pinned_sizes: dict[int, int],
                    summary_size: int, last_batch: int, has_summary: bool) -> int:
    """Free a quarter of the budget while protecting irreducible request data."""
    evictable = [max(0, size - pinned_sizes.get(i, 0)) for i, size in enumerate(sizes[:last_batch])]
    if has_summary and evictable:
        # Rewriting the existing summary only frees its *growth* allowance.
        evictable[0] = 0
        summary_size = max(0, summary_size - sizes[0])
    removable = sum(evictable)
    fixed = max(0, total - removable)
    # When an attachment or final tool batch consumes the entire budget, leave
    # a small rolling window so every subsequent short turn can still append.
    if removable <= max(limit - fixed, limit // 4):
        return 0
    room = max((3 * limit + 3) // 4 - fixed, limit // 8) - summary_size
    for i in range(last_batch - 1, -1, -1):
        room -= evictable[i]
        if room < 0:
            return i + 1
    return 0


def _is_tool_result(message: dict) -> bool:
    content = message.get("content")
    return (message.get("role") == "tool" or
            (message.get("role") == "user" and isinstance(content, list)
             and any(block.get("type") == "tool_result" for block in content)))


def _adjust_split_for_tool_messages(messages: list[dict[str, Any]], split_at: int) -> int:
    """Avoid keeping orphan tool results without their assistant tool call."""
    while 0 < split_at < len(messages) and _is_tool_result(messages[split_at]):
        split_at -= 1
    return split_at


def _observation_entries(history):
    # Earlier releases also excerpted expanded inputs (including attachments)
    # as ordinary messages. Recover only their original user text below.
    return [line for line in history.summary_entries if not re.match(r'^request:[0-9]+ \| ', line)]


def restore_summary(messages, history, config):
    """Remove legacy frozen excerpts before even the first post-restore request."""
    blocks = list(history.summary_blocks)
    if not blocks and history.summary:
        blocks = [history.summary]
    if not messages or not history.requests or not blocks:
        return
    entries = _observation_entries(history)
    if len(entries) == len(history.summary_entries):
        return
    visible = set(history.request_positions.values())
    summary, _kept = _build_summary(
        entries, config, count=history.compacted_messages, history=history,
        visible=visible)
    history.summary = summary
    history.summary_blocks = [summary]
    if len(blocks) == 1:
        for index, message in enumerate(messages):
            if message.get("content") == blocks[0]:
                messages[index] = {**message, "content": summary}
                break
    else:
        # Legacy frozen excerpts predate summary blocks; rebuild from the bounded entries.
        inserted = False
        kept = []
        for index, message in enumerate(messages):
            if message.get("content") in blocks:
                if inserted:
                    continue
                messages[index] = {**message, "content": summary}
                inserted = True
            kept.append(index)
        messages[:] = [messages[i] for i in kept]
        _remap_positions(history, kept)


def _request_lines(history, visible, budget, max_item_chars):
    """Rebuild the opening instruction and recent revisions from their originals."""
    rows = []
    first = latest = history.requests[0]
    # The opening brief shares space with later corrections. Keep chronological
    # order on the wire even though the most recent correction gets first choice.
    cap = min(max_item_chars or budget, max(48, budget // 3))

    def line(request, limit=cap):
        ref = request['ref']
        attachment = f" ({ref}:input)" if 'execution_input' in request else ''
        return f"{ref}{attachment} | " + clip_excerpt(request['text'], limit, label="")

    opening = line(first) if first['ref'] not in visible else ""
    if len(opening) + 1 > budget:
        opening = ""
    for request in reversed(history.requests):
        if request is first or request['ref'] in visible:
            continue
        row = line(request)
        if len(row) + 1 > budget:
            break
        if rows and len(row) + len(opening) + 2 > budget:
            break
        if not rows:
            latest = request
        rows.append(row)
        budget -= len(row) + 1
    if opening and len(opening) + 1 <= budget:
        rows.append(opening)
        budget -= len(opening) + 1
    # A short follow-up can depend on the middle of the preceding checklist.
    # Use spare instruction space only after reserving all selected excerpts.
    if rows and cap < len(latest['text']) <= cap + budget:
        rows[0] = line(latest, 0)
    return list(reversed(rows))


def _budgeted_row_indices(entries: list[str], budget: int, *, owner="", item_chars=0) -> list[int]:
    """Keep the latest fitting row, recent distinct writes, then other rows by recency."""
    if len(entries) + sum(map(len, entries)) <= budget:
        return list(range(len(entries)))
    prefix = f"{owner} " if owner else ""
    room = budget // 2
    if item_chars:
        room = min(room, item_chars + len(prefix) + 1)  # One item, owner and newline.
    order = range(len(entries) - 1, -1, -1)
    selected, targets = set(), set()
    for i in order:
        row = entries[i]
        size = len(row) + 1
        if size > budget:
            continue
        # index_file_actions labels only successful reads and declared writes.
        fields = row[len(prefix):].split(" ", 2) if row.startswith(prefix + "receipt:") else ()
        target = fields[2] if len(fields) == 3 and fields[1] != "read" else ""
        if not selected or (target and target not in targets and size <= room):
            selected.add(i)
            budget -= size
            if target:
                targets.add(target)
                room -= size
    for i in order:
        if i not in selected and len(entries[i]) < budget:
            selected.add(i)
            budget -= len(entries[i]) + 1
    return sorted(selected)


def _budgeted_rows(entries: list[str], budget: int, *, owner="", item_chars=0) -> list[str]:
    """Keep the latest fitting row, recent distinct writes, then other rows by recency."""
    return [entries[i] for i in _budgeted_row_indices(entries, budget, owner=owner, item_chars=item_chars)]


def _build_summary(entries: list[str], config: CompactionConfig, *, count: int,
                   history: ConversationContext, has_expanded_requests: bool = False,
                   visible: set[str] | None = None,
                   authoritative_outputs: _Authority | None = None) -> tuple[str, list[str]]:
    recall_hint = "Use recall(ref) for request:N:input and receipt:*:stdout output references."
    lines = [COMPACTION_HEADER, f"Compacted messages: {count}"]
    if history.requests:
        lines.append(f"Original user requests: request:1 through {history.current_ref}. {recall_hint}")
    else:
        lines.append(recall_hint)
    input_hint = ("For a request with attachments, use recall(request:N:input) for its frozen input."
                  if has_expanded_requests else "")
    end_line = "[END COMPACTED CONTEXT]"
    limit = max(0, config.max_summary_chars)
    active = set(history.active_inputs)
    if visible is None:
        visible = active
    # Rebuild request excerpts from their lossless originals when they fit. The
    # header is reserved first and never tail-clipped.
    header_without_requests = "\n".join(lines)
    reserve = len(header_without_requests) + 1 + len(end_line)
    if input_hint:
        reserve += 1 + len(input_hint)
    available = max(0, limit - reserve)
    if history.requests and available > 0:
        request_budget = available // 2 if entries else available
        request_rows = _request_lines(history, visible, request_budget, config.max_item_chars)
        if request_rows:
            lines.extend(request_rows)
    header_text = "\n".join(lines)
    base_len = len(header_text) + 1 + len(end_line)
    include_input_hint = bool(input_hint) and base_len + 1 + len(input_hint) <= limit
    if include_input_hint:
        base_len += 1 + len(input_hint)
    remaining = max(0, limit - base_len)

    entry_costs = [len(entry) + 1 for entry in entries]
    total_entry_cost = sum(entry_costs)
    if total_entry_cost <= remaining:
        kept = list(range(len(entries)))
        omitted: list[int] = []
        used = total_entry_cost
    else:
        # Reserve a bounded allowance for the omission index when there is
        # comfortable room, then select priority rows from newest to oldest.
        index_reserve = min(200, max(0, remaining - 500))
        budget = remaining - index_reserve
        kept = _budgeted_row_indices(entries, budget, owner=history.current_ref,
                                     item_chars=config.max_item_chars)
        kept_set = set(kept)
        omitted = [index for index in range(len(entries)) if index not in kept_set]
        used = sum(entry_costs[index] for index in kept)
    leftover = remaining - used
    index_lines = _omission_index_lines(entries, omitted, leftover, authoritative_outputs)
    parts = [header_text]
    parts.extend(entries[index] for index in kept)
    parts.extend(index_lines)
    if include_input_hint:
        parts.append(input_hint)
    parts.append(end_line)
    # Keep every entry in history so budget pressure never silently discards it;
    # omitted entries remain referenced by number and receipt in the index above.
    return "\n".join(parts), list(entries)


def _message_to_summary_line(index: int, message: dict[str, Any], max_chars: int, owner="",
                             authoritative_outputs=None) -> str:
    role = message.get("role", "unknown")
    parts = [f"{index}. " + (f"{owner} " if owner else "") + f"role={role}"]
    if refs := message.get('_thinkflow_actions'):
        parts.append(f"file actions={len(refs)} last={refs[-1].partition(' ')[0]}")

    if message.get("tool_calls"):
        calls = []
        for call in message.get("tool_calls", []) or []:
            fn = call.get("function", {}) if isinstance(call, dict) else {}
            calls.append(f"{fn.get('name', '')}:{call.get('id', '')}")
        parts.append(f"tool_calls={', '.join(calls)}")

    if message.get("tool_call_id"):
        parts.append(f"tool_call_id={message.get('tool_call_id')}")

    if project_receipt_echo(message).get('_thinkflow_rejected'):
        return " | ".join([*parts, "delivery=unconfirmed"])
    content = message.get("content")
    if role == "assistant" and isinstance(content, list):
        # A flattened provider block could replay to a different endpoint as
        # ordinary summary text, outside the wire projection's source check.
        content = [block for block in content if block.get("type") not in ANTHROPIC_THINKING_BLOCKS] or None
    elif isinstance(content, list):
        content = [strip_feedback_spans(block) for block in content]
    if content not in (None, ""):
        parts.append(f"content={_content_excerpt(content, max_chars)}")
        if role != "assistant":
            tags, outputs = _ledger_metadata(content, authoritative_outputs)
            if tags:
                parts.append("ledger=" + " ".join(tags))
            for ref, size in outputs:
                parts.append(f"full output: {ref} ({size} chars; use recall before concluding)")

    return " | ".join(parts)


def _compact_summary_entries(entries: list[str], limit: int, max_item_chars: int,
                             authoritative_outputs: _Authority | None = None) -> list[str]:
    """Fold the oldest 200 entries and index only verified references."""
    entries = list(entries)
    authority = authoritative_outputs or {}
    entry_pattern = re.compile(r"^(\d+)(?:-(\d+))?\.\s+(?:request:[0-9]+(?::[a-z_]+)?\s+)?role=")
    while len(entries) > limit:
        batch = entries[:200]
        refs = dict.fromkeys(ref for entry in batch for ref in _entry_receipt_refs(entry, authority))
        first = entry_pattern.match(batch[0])
        last = entry_pattern.match(batch[-1])
        start = first.group(1) if first else "?"
        end = (last.group(2) or last.group(1)) if last else "?"
        body = _clip(" ".join(batch), max_item_chars)
        merged = (f"{start}-{end}. role=merged ({len(batch)} entries) | content={body}"
                  f" | refs={', '.join(refs) if refs else 'none'}")
        entries = [merged] + entries[200:]
    return entries


def _authoritative_receipt_ref(candidate: str, authority: _Authority) -> bool:
    if isinstance(authority, ReceiptAuthority):
        return candidate in authority
    # Standalone callers can supply only archived output aliases.
    return candidate in authority or any(key.startswith(candidate + ":") for key in authority)


def _entry_receipt_refs(entry: str, authority: _Authority) -> list[str]:
    candidates = re.findall(r"receipt:[1-9][0-9]*(?::[A-Za-z0-9_]+)?", entry)
    return [ref for ref in dict.fromkeys(candidates) if _authoritative_receipt_ref(ref, authority)]


def _entry_omission_ref(entry: str, authoritative_outputs: _Authority | None = None) -> str:
    number = re.search(r"(?:^|\|\s*)(\d+(?:-\d+)?)\.\s+(?:[^|]*?\s)?role=", entry)
    number_text = number.group(1) if number else ""
    refs = _entry_receipt_refs(entry, authoritative_outputs or {})
    if number_text and refs:
        return f"#{number_text} ({', '.join(refs)})"
    if number_text:
        return f"#{number_text}"
    if refs:
        return ", ".join(refs)
    return ""


def _omission_index_lines(entries: list[str], omitted: list[int], budget: int,
                          authoritative_outputs: _Authority | None = None) -> list[str]:
    if not omitted or budget <= 0:
        return []
    prefix = "Omitted older compacted entries (index; references remain recallable): "
    candidates = omitted[-20:]
    refs = [_entry_omission_ref(entries[index], authoritative_outputs) for index in candidates]
    refs = [ref for ref in refs if ref]
    if not refs:
        return []

    def lines_for(count: int) -> list[str]:
        selected = refs[len(refs) - count:] if count else []
        hidden = len(omitted) - count
        result = [prefix + "; ".join(selected)] if selected else []
        if hidden > 0:
            result.append(f"+{hidden} more omitted entries (references remain recallable)")
        return result

    for count in range(len(refs), 0, -1):
        lines = lines_for(count)
        if sum(len(line) + 1 for line in lines) <= budget:
            return lines
    more_line = f"+{len(omitted)} more omitted entries (references remain recallable)"
    return [more_line] if len(more_line) + 1 <= budget else []


_TAG_START_RE = re.compile(r"(?m)^<([A-Za-z_][A-Za-z0-9_-]*)(?=[\s/>])")
_ATTR_RE = re.compile(r'([A-Za-z_][A-Za-z0-9_-]*)="([^"]*)"')
_LEDGER_TOOL_NAMES = {name.lower() for name in EXECUTOR_TOOLS}
# recall does not persist output_store entries; mutation tools never produce stdout.
_NO_STDOUT_TOOLS = {"write", "append", "edit", "copy", "mkdir", "touch", "recall"}
_STDOUT_TOOLS = _LEDGER_TOOL_NAMES - _NO_STDOUT_TOOLS
_ORIGINAL_STDOUT_RE = re.compile(
    r"(?m)^  original stdout: receipt:([1-9][0-9]*):stdout\s*\((\d+)\s+characters?")
_STDOUT_MARKER_RE = re.compile(r"(?m)^  stdout: ")
_STDOUT_END_PATTERNS = (
    re.compile(r"\n\n(?=(?:<[A-Za-z_][A-Za-z0-9_-]*(?=[\s/>])|\[END COMMAND LEDGER\]|\[THINKFLOW ))"),
    re.compile(r"\n(?=(?:  (?:stderr|original [A-Za-z_]+|ERROR|summary):|\[THINKFLOW "
               r"|\[END COMMAND LEDGER\]|<[A-Za-z_][A-Za-z0-9_-]*(?=[\s/>])))"),
)


def _raw_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                for key in ("content", "text"):
                    value = block.get(key)
                    if isinstance(value, str):
                        parts.append(value)
                    elif isinstance(value, list):
                        parts.append(_raw_content_text(value))
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(parts)
    return _content_to_text(content)


def _parse_ledger_tags(raw: str) -> list[tuple[int, int, str, dict[str, str], str]]:
    """Return line-start tool tags with quote-aware attribute parsing."""
    parsed = []
    for match in _TAG_START_RE.finditer(raw):
        tag_name = match.group(1).lower()
        index = match.end()
        in_quote = False
        while index < len(raw):
            character = raw[index]
            if character == '"':
                in_quote = not in_quote
            elif character == ">" and not in_quote:
                break
            elif character == "\n" and not in_quote:
                index = len(raw)
                break
            index += 1
        if index >= len(raw) or raw[index] != ">":
            continue
        raw_tag = raw[match.start():index + 1]
        attr_text = raw[match.end():index].rstrip("/")
        attrs = dict(_ATTR_RE.findall(attr_text))
        if "evidence_ref" not in attrs:
            continue
        if tag_name == "tool":
            tool = attrs.get("name", "").lower()
            if tool not in _LEDGER_TOOL_NAMES:
                continue
        else:
            if tag_name not in _LEDGER_TOOL_NAMES:
                continue
            tool = tag_name
        parsed.append((match.start(), index + 1, tool, attrs, " ".join(raw_tag.split())))
    return parsed


def _extract_stdout_body(markdown_fragment: str) -> str | None:
    marker = _STDOUT_MARKER_RE.search(markdown_fragment)
    if marker is None:
        return None
    rest = markdown_fragment[marker.end():]
    end = len(rest)
    for pattern in _STDOUT_END_PATTERNS:
        match = pattern.search(rest)
        if match is not None:
            end = min(end, match.start())
    return rest[:end]


def _ledger_metadata(content: Any, authoritative_outputs: _Authority | None = None) -> tuple[list[str], list[tuple[str, int]]]:
    """Extract ledger tag headers and archived full-output references from an observation."""
    raw = _raw_content_text(content)
    tags: list[str] = []
    outputs: list[tuple[str, int]] = []
    seen_refs: set[str] = set()
    authority = authoritative_outputs or {}
    parsed = _parse_ledger_tags(raw)
    for _start, _end, tool, attrs, tag in parsed:
        evidence = attrs["evidence_ref"]
        verified = (re.fullmatch(r"receipt:[1-9][0-9]*", evidence)
                    and _authoritative_receipt_ref(evidence, authority))
        if not verified:
            tag = re.sub(r' evidence_ref="[^"]*"', '', tag)
        if tag not in tags:
            tags.append(tag)
        if not verified or tool not in _STDOUT_TOOLS:
            continue
        # The observation only locates a receipt; only the context record that
        # actually archived the output proves the full-output reference exists.
        ref = f"{evidence}:stdout"
        size = authority.output_size(ref) if isinstance(authority, ReceiptAuthority) else authority.get(ref)
        if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
            continue
        if ref in seen_refs:
            continue
        seen_refs.add(ref)
        outputs.append((ref, size))
    return tags, outputs


def _content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return " ".join(content.split())
    return " ".join(_stable_json(content).split())


def _clip(text: str, max_chars: int) -> str:
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    if max_chars <= 40:
        return text[:max_chars]
    head = max_chars // 2
    tail = max_chars - head - 20
    return f"{text[:head]} ...[clipped]... {text[-tail:]}"


def _content_excerpt(content: Any, max_chars: int) -> str:
    # Whitespace can be the entire difference between two file revisions.
    if isinstance(content, str):
        return clip_excerpt(content, max_chars, label="")
    if isinstance(content, list) and len(content) > 1 and max_chars > 2 * len(content):
        # A native batch can have a short failure between two large results.
        # Allocate short blocks first, then share what remains in original order.
        blocks = [_stable_json(block) for block in content]
        room = max_chars - len(blocks) - 1  # JSON array brackets and commas
        for i, index in enumerate(sorted(range(len(blocks)), key=lambda j: len(blocks[j]))):
            share = room // (len(blocks) - i)
            block = content[index]
            if len(blocks[index]) > share:
                # At small shares a clipped JSON prefix can hide every ID.
                if block.get('type') == 'tool_result' and isinstance(block.get('content'), str):
                    kind = 'error' if block.get('is_error') else 'result'
                    blocks[index] = f"{kind} {block['tool_use_id']}: {block['content']}"
                elif block.get('type') == 'tool_use':
                    blocks[index] = f"{block['name']}:{block['id']} {_stable_json(block['input'])}"
                blocks[index] = clip_excerpt(blocks[index], share, label="")
            room -= len(blocks[index])
        return '[' + ','.join(blocks) + ']'
    return clip_excerpt(_stable_json(content), max_chars, label="")


def _stable_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
