"""Hold only prose following unsettled streamed commands, never the provider stream."""
from __future__ import annotations


class ReplyDelivery:
    def __init__(self, render):
        self.render = render
        self.cut = None
        self._pending = []

    def hold(self, offset: int):
        if self.cut is None:
            self.cut = offset

    def write(self, text: str):
        if not text:
            return
        if self.cut is None:
            self.render(text)
        else:
            self._pending.append(text)

    def confirm(self):
        self.cut = None
        if self._pending:
            text = "".join(self._pending)
            self._pending.clear()
            self.render(text)

    def discard(self, text: str, blocks: list[dict] | None) -> str:
        if self.cut is None:
            return text
        self._pending.clear()
        if blocks:
            blocks[:] = self.prefix_blocks(blocks)
        return text[:self.cut]

    def prefix_blocks(self, blocks):
        """Keep signatures verbatim in checkpoints while native tools are unsettled."""
        if self.cut is None or blocks is None:
            return blocks
        left = self.cut
        retained = []
        for block in blocks:
            if block["type"] != "text":
                retained.append(block)
            elif left > 0:
                retained.append({**block, "text": block["text"][:left]})
                left -= len(block["text"])
        return retained
