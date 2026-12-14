"""Stream decoded process output to storage while keeping a bounded tail."""
from __future__ import annotations

import codecs
import re
from collections import deque

from .output_store import OutputStore


class _ConsoleDecoder(codecs.BufferedIncrementalDecoder):
    """cmd uses its output page. An external program can write UTF-8 to the same pipe."""
    def __init__(self, page, prefer_utf8):
        super().__init__("replace")
        self.page = page
        self.probe = prefer_utf8 and page != 65001

    def _buffer_decode(self, data, errors, final):
        # Decide at the first non-ASCII text, keeping split characters buffered.
        if self.probe:
            try:
                text, used = codecs.utf_8_decode(data, "strict", final)
            except UnicodeDecodeError as exc:
                self.probe = False
                if not data[:exc.start].isascii():
                    self.page = 65001
            else:
                if not text.isascii():
                    self.page, self.probe = 65001, False
                return text, used
        return codecs.code_page_decode(self.page, data, errors, final)


class OutputCapture:
    def __init__(self, store: OutputStore, max_chars: int, secrets=()):
        self.writer = store.open_stream()
        self.max_chars = max_chars
        self.text = ""
        self._tail = deque()
        self._tail_chars = 0
        self.chars = 0
        self.ref = ""
        self.archive_error = ""
        self.complete = False
        self._pending = ""
        keys = sorted(set(filter(None, secrets)), key=len, reverse=True)
        self._hold = max((len(key) - 1 for key in keys), default=0)
        self._secrets = re.compile("|".join(re.escape(key) for key in keys)) if keys else None

    @property
    def truncated(self):
        return self.chars > self.max_chars or not self.complete

    def _archive_failed(self, error: OSError):
        detail = error.strerror or str(error)
        self.archive_error = f"{self.archive_error}；{detail}" if self.archive_error else detail

    def _append(self, text: str, *, final=False):
        self._pending += text
        stop = len(self._pending) if final else max(0, len(self._pending) - self._hold)
        if self._secrets and not final:
            for match in self._secrets.finditer(self._pending):
                if match.start() >= stop:
                    break
                if match.end() > stop:
                    stop = match.start()
                    break
        ready, self._pending = self._pending[:stop], self._pending[stop:]
        if self._secrets:
            ready = self._secrets.sub("[REDACTED]", ready)
        if ready:
            # Evict whole chunks while streaming. Slice the first retained
            # chunk only once, after EOF or cancellation.
            self._tail.append(ready)
            self._tail_chars += len(ready)
            self.chars += len(ready)
            while self._tail_chars - len(self._tail[0]) >= self.max_chars:
                self._tail_chars -= len(self._tail.popleft())
            if not self.archive_error:
                try:
                    self.writer.write(ready)
                except OSError as error:
                    # An archive failure must not stop draining the child.
                    self._archive_failed(error)
        if final:
            self.text = "".join(self._tail)[-self.max_chars:]
            self._tail.clear()

    async def read(self, pipe, *, console_page=0, prefer_utf8=False):
        decoder = (_ConsoleDecoder(console_page, prefer_utf8) if console_page
                   else codecs.getincrementaldecoder("utf-8")(errors="replace"))
        try:
            while chunk := await pipe.read(65536):
                self._append(decoder.decode(chunk, final=False))
            self.complete = True
        finally:
            self._append(decoder.decode(b"", final=True), final=True)
            try:
                if self.archive_error:
                    self.writer.discard()
                else:
                    self.ref = self.writer.finish()
            except OSError as error:
                self._archive_failed(error)
        return self.text, self.truncated
