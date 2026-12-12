"""Read a single receipt without sending the full execution archive over IPC."""
import asyncio
import re


async def receipt_view(context, reference: str, output="", offset=0, query="") -> dict:
    if not isinstance(reference, str) or not reference:
        raise ValueError("请输入命令编号或回执。")
    if alias := re.fullmatch(r"(receipt:[1-9][0-9]*):([a-z_]+)", reference):
        reference, output = alias.groups()
    try:
        record = context.resolve_receipt(reference)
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
    selected = output or ("error" if "error" in refs else next(iter(refs), ""))
    result.update(outputs=[dict(name=name, chars=context.outputs.entries[ref]["chars"]) for name, ref in refs.items()],
                  selected=selected, page=None)
    if selected:
        result["page"] = await asyncio.to_thread(context.outputs.page, refs[selected], offset, query)
    return result
