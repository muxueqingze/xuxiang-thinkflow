"""Searchable links to retired receipts. Only explicit history lookups open pages."""
from __future__ import annotations

import heapq
import json
from itertools import chain
from typing import NamedTuple


_PAGE_ROWS = 128


class ReceiptLink(NamedTuple):
    number: int
    request: int
    identifier: str
    tool: str
    status: str
    path: str
    dest: str
    truncated: bool
    own_index: bool
    channels: tuple[str, ...]

    @classmethod
    def capture(cls, record, redact):
        return cls(int(record.evidence_ref[8:]), int(record.request_ref[8:]), redact(record.id),
                   redact(record.tool), record.status, redact(record.path or ""), redact(record.dest or ""),
                   record.truncated, record.tool == "recall" and record.ref == record.request_ref + ":receipts",
                   tuple(record.output_refs))


class _Page(NamedTuple):
    first: int
    last: int
    earliest_request: int
    latest_request: int
    low_id: str
    high_id: str
    blob: str


def _id_order(value):
    # Numeric stamps stay in allocation order, opaque IDs keep their spelling.
    return len(value), value


class ReceiptIndex:
    """Immutable pages in the tool output store plus a short tail in the session."""

    def __init__(self, pages=(), tail=()):
        self.pages = pages
        self.tail = tail

    @property
    def last_number(self):
        return max(max((p.last for p in self.pages), default=0),
                   max((r.number for r in self.tail), default=0))

    def extend(self, records, outputs, redact):
        # Publish all links together before dropping any receipts. On a storage
        # error the caller still owns every original and can retry the same cut.
        pages = list(self.pages)
        pending = list(self.tail)
        for record in records:
            if not record.request_ref:
                continue  # A pre-attribution snapshot has no trustworthy owner.
            pending.append(ReceiptLink.capture(record, redact))
            if len(pending) == _PAGE_ROWS:
                pending.sort()
                blob = outputs.put_text(json.dumps(pending, ensure_ascii=False, separators=(",", ":")))
                ids = [r.identifier for r in pending]
                pages.append(_Page(pending[0].number, pending[-1].number,
                                   min(r.request for r in pending), max(r.request for r in pending),
                                   min(ids, key=_id_order), max(ids, key=_id_order), blob))
                pending.clear()
        return ReceiptIndex(tuple(pages), tuple(pending))

    @staticmethod
    def _rows(page, outputs):
        return (ReceiptLink(*item) for item in json.loads(outputs.path_for(page.blob).read_bytes()))

    def find(self, number, outputs):
        for link in self.tail:
            if link.number == number:
                return link
        for page in self.pages:
            if page.first <= number <= page.last:
                for link in self._rows(page, outputs):
                    if link.number == number:
                        return link

    def by_id(self, identifier, outputs):
        # Called only if the existing archived ID set contains this exact ID.
        key = _id_order(identifier)
        for page in self.pages:
            if not _id_order(page.low_id) <= key <= _id_order(page.high_id):
                continue
            for link in self._rows(page, outputs):
                if link.identifier == identifier:
                    yield link
        yield from (link for link in self.tail if link.identifier == identifier)

    def for_request(self, request, outputs, recent, offset):
        # A plan can unpin an early receipt much later. Merge overlapping
        # ranges in receipt order and stop reading at the caller's page limit.
        queue = [(int(r.evidence_ref[8:]), r) for r in recent]
        queue.extend((link.number, link) for link in self.tail if link.request == request)
        heapq.heapify(queue)
        pages = sorted(p for p in self.pages if p.earliest_request <= request <= p.latest_request)
        for page in chain(pages, (None,)):
            while queue and (page is None or queue[0][0] < page.first):
                _, row = heapq.heappop(queue)
                if offset:
                    offset -= 1
                else:
                    yield row
            if page is None:
                return
            # No pins, other requests or overlapping pages in a dense range.
            if (offset >= _PAGE_ROWS and page.earliest_request == page.latest_request
                    and page.last - page.first + 1 == _PAGE_ROWS):
                offset -= _PAGE_ROWS
                continue
            for link in self._rows(page, outputs):
                if link.request == request:
                    heapq.heappush(queue, (link.number, link))

    def to_dict(self):
        return {"pages": [list(p) for p in self.pages],
                "tail": [[*row[:-1], list(row.channels)] for row in self.tail]}

    @classmethod
    def from_dict(cls, data):
        return cls(tuple(_Page(*p) for p in data["pages"]),
                   tuple(ReceiptLink(*row[:-1], tuple(row[-1])) for row in data["tail"]))
