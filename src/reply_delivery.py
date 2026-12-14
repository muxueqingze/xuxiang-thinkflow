"""Hold only prose following unsettled streamed commands, never the provider stream."""
from __future__ import annotations

import re
from io import StringIO

from .context import CURSOR_LABEL, LEDGER_HEADER, OBSERVATION_HEADERS
from .feedback import OBSERVATION, RECEIPT_OPENINGS
from .prompts import STREAM_PROTOCOL_PROMPT
from .text_filter import MarkdownFenceCommandGate, SafeTextStreamFilter, visible_response


_OPENINGS = OBSERVATION_HEADERS + RECEIPT_OPENINGS

# Exact example bodies can be echoed as an entire reply. Derive them from
# the existing protocol so this filter never has its own example vocabulary.
_SAMPLES = tuple(re.findall(
    r'(?m)^<tf-(?:write|append|python)\b[^>\n]*>([^<\n]+)</tf-', STREAM_PROTOCOL_PROMPT))


class ReplyDelivery:
    def __init__(self, render, **syntax):
        self.render = render
        self._source = StringIO()
        self._syntax = syntax
        self.filter = SafeTextStreamFilter(**syntax)
        self.cut = None
        self.rejected = False
        self._pending = []
        self._opening = ""
        self._started = False
        self.echo = ""
        self.query_end = None

    @property
    def awaiting_input(self):
        return self.query_end is not None

    def visible(self, source: str) -> str:
        return visible_response(source, **self._syntax)

    @property
    def end(self):
        return self._source.tell()

    @property
    def text(self):
        return self._source.getvalue()

    def append(self, delta: str, *, literal=False) -> str:
        if literal:
            self.flush()
            self.filter.source_end += len(delta)
            self.write(delta, literal=True)
        else:
            delta = self._before_observation(delta)
        self._source.write(delta)
        return delta

    def feed(self, end=None, *, delta=""):
        # Most deltas can go straight through. Only materialize the source at
        # a tool boundary or when rendering catches up after a hold.
        start = self.filter.source_end
        end = self.end if end is None else end
        if end > start:
            self.write(self.filter.feed(delta if end - start == len(delta) else self.text[start:end]))

    def truncate(self, end):
        self._source.seek(end)
        self._source.truncate()

    def repeated_progress(self):
        """Check the final 4 Ki characters only once the stream has settled."""
        if self.end < 4096 or re.search(r'[\r\n<]', self.text):
            return False
        tail = self.text[-4096:]
        # At least 64 identical phrases. Never classify markup, lines of
        # source, or a run of padding as an assistant stuck mid-sentence.
        width = tail.find(tail[:64], 1, 128)
        if width <= 1 or tail[width:] != tail[:-width] or not any(c.isalpha() for c in tail[:width]):
            return False
        return MarkdownFenceCommandGate(**self._syntax).feed(self.text).endswith(tail)

    def flush(self):
        self.write(self.filter.flush())

    def finish(self, *, interrupted, is_example=None):
        if (not interrupted and self._opening and self._opening.strip() in _SAMPLES
                and is_example and is_example(self._opening.strip())):
            self._opening = ""
            self.echo = "example_echo"
            self.cut = 0
            return
        # Keep short ambiguous prefixes (for example "[" in a split link).
        # A cut-off harness header cannot start the next delivered answer.
        if interrupted and self._opening.lstrip().startswith((CURSOR_LABEL, "[THINKFLOW ")):
            if self.text.endswith(self._opening):
                self.truncate(self.end - len(self._opening))
            self._opening = ""
        self.write("", literal=True)

    def _before_observation(self, delta):
        """A model can copy a status and emit more commands in the very same delta."""
        for match in OBSERVATION.finditer(self._opening + delta):
            start = match.start() - len(self._opening)
            end = match.end() - len(self._opening)
            shown = self.visible(self.text + delta[:end])
            if not match[0].startswith(CURSOR_LABEL):
                if shown.lstrip() != match[0]:
                    continue
                self.echo = "ledger_echo" if match[0] == LEDGER_HEADER else "receipt_echo"
            else:
                # Only unquoted prose, never a file payload or Markdown example.
                gate = MarkdownFenceCommandGate(**self._syntax)
                if not (gate.feed(shown) + gate.flush()).endswith(match[0]):
                    continue
                self.echo = "runtime_echo"
            return delta[:max(0, start)]
        return delta

    def hold(self, offset: int, *, rejected=False):
        if self.cut is None:
            if self._opening and self._opening.strip():
                self.write("", literal=True)
            self.cut = offset
        self.rejected |= rejected

    def write(self, text: str, *, literal=False):
        if self.echo or self.rejected:
            return
        if self.awaiting_input:
            if text.strip():
                self.echo = "premature_result"
            return
        text = self._opening + text
        self._opening = ""
        if not literal:
            # Withhold only a possible split header. Ordinary prose streams now.
            if not self._started:
                head = text.lstrip()
                if (any(prefix.startswith(head) for prefix in _OPENINGS)
                        or (len(head) < 256 and head.startswith(RECEIPT_OPENINGS) and not re.search(r'[>\]\n]', head))
                        or any(sample.startswith(head.rstrip()) for sample in _SAMPLES)):
                    self._opening = text
                    return
            pos = text.rfind(CURSOR_LABEL[0])
            if pos >= 0:
                suffix = re.sub("[0-9]+", "0", text[pos:].replace("\r", ""))
                if (CURSOR_LABEL + "0\nrequest:0:").startswith(suffix):
                    if not self._started and not text[:pos].strip():
                        pos = 0
                    self._opening, text = text[pos:], text[:pos]
        if not text:
            return
        self._started = True
        if self.cut is None:
            self.render(text)
        else:
            self._pending.append(text)

    def confirm(self):
        if self.rejected:
            return
        self.cut = None
        if self._pending:
            text = "".join(self._pending)
            self._pending.clear()
            self.render(text)

    def discard(self, blocks: list[dict] | None):
        if self.cut is None:
            return
        self._pending.clear()
        self.trim(self.cut, blocks)

    def trim(self, end, blocks):
        if blocks:
            blocks[:] = self.prefix_blocks(blocks, end)
        self.truncate(end)

    def prefix_blocks(self, blocks, end=None):
        """Keep signatures verbatim in checkpoints while native tools are unsettled."""
        left = self.cut if end is None else end
        if left is None or blocks is None:
            return blocks
        retained = []
        for block in blocks:
            if block["type"] != "text":
                retained.append(block)
            elif left > 0:
                retained.append({**block, "text": block["text"][:left]})
                left -= len(block["text"])
        return retained
