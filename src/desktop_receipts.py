"""Read a single receipt without sending the full execution archive over IPC."""
import asyncio
import io
from itertools import islice
import re
from .recall import output_page, primary_output


_REQUEST_PAGE = 12
_RELATED_PAGE = 48


async def receipt_view(context, reference: str, output="", offset=0, query="", *,
                       conversation=None, related_offset=0) -> dict:
    if not isinstance(reference, str) or not reference:
        raise ValueError("请输入命令编号或回执。")
    if reference == "requests":
        if type(offset) is not int or offset < 0 or not isinstance(query,str) or len(query) > 2048:
            raise ValueError("交办记录的查询参数无效。")
        hits = conversation.request_hits(query, include_current=True)
        window = list(islice(hits, offset, offset + _REQUEST_PAGE + 1))
        more = len(window) > _REQUEST_PAGE
        return dict(hits=window[:_REQUEST_PAGE], more=more,
                    prev=max(0, offset - _REQUEST_PAGE) if offset else None,
                    next=offset + _REQUEST_PAGE if more else None)
    if re.fullmatch(r"request:[1-9][0-9]*", reference):
        if type(related_offset) is not int or related_offset < 0:
            raise ValueError("关联操作的起点须为非负整数。")
        text = conversation.original_text(reference)
        with io.StringIO(text, newline="") as source:
            page = output_page(source, len(text), offset, query)
        window = islice(context.receipt_history(reference, offset=related_offset), _RELATED_PAGE + 1)
        rows = await asyncio.to_thread(list, window) if context.receipt_index.pages else list(window)
        related = [dict(ref=r.evidence_ref, tool=r.tool, status=r.status,
                        path=(r.dest or r.path or "")[-72:]) for r in rows[:_RELATED_PAGE]]
        return dict(reference=reference, tool="request", summary="",
                    outputs=[], selected="", page=page, related=related,
                    related_prev=max(0, related_offset - _RELATED_PAGE) if related_offset else None,
                    related_next=related_offset + _RELATED_PAGE if len(rows) > _RELATED_PAGE else None)
    if alias := re.fullmatch(r"(receipt:[1-9][0-9]*):([a-z_]+)", reference):
        reference, output = alias.groups()
    try:
        record = (await asyncio.to_thread(context.resolve_receipt, reference)
                  if context.receipt_index.pages else context.resolve_receipt(reference))
    except ValueError:
        # Older receipts may have been compacted out, but their indexed outputs survive.
        if not re.fullmatch(r"receipt:[1-9][0-9]*", reference):
            raise
        refs = {key.removeprefix(reference + ":"): ref for key, ref in context.output_index.items()
                if key.startswith(reference + ":")}
        if not refs:
            raise
        result = dict(reference=reference, summary="该条记录已整理，保留了下列存档。")
    else:
        refs = {name: context.output_index[alias] for name, alias in record.output_refs.items()}
        result = dict(reference=record.evidence_ref, id=record.id, tool=record.tool, path=record.path,
                      request_ref=record.request_ref,
                      status=record.status, summary=record.output_summary[:4000], truncated=record.truncated,
                      read_note=record.read_note, error=record.error[:4000] if "error" not in refs else "")
    if output and output not in refs:
        raise ValueError("该回执没有指定的输出。")
    selected = output or primary_output(refs) or next(iter(refs), "")
    result.update(outputs=[dict(name=name, chars=context.outputs.entries[ref]["chars"]) for name, ref in refs.items()],
                  selected=selected, page=None)
    if selected:
        result["page"] = await asyncio.to_thread(context.outputs.page, refs[selected], offset, query)
    return result
