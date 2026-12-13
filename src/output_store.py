"""Content-addressed storage for complete, model-visible tool output."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
from pathlib import Path

from .recall import RECALL_PAGE_CHARS, output_page, recall_text


def _filename(ref: str) -> str:
    if not isinstance(ref, str) or not re.fullmatch(r"output:[0-9a-f]{64}", ref):
        raise ValueError("ref must be output:<64 lowercase hex characters>")
    return ref[7:] + ".txt"


class _OutputWriter:
    def __init__(self, store: "OutputStore"):
        self._store = store
        self._file = None
        self._path = None
        self._hash = hashlib.sha256()
        self._chars = 0
        self._bytes = 0

    def write(self, text: str):
        if not text:
            return
        payload = text.encode("utf-8")
        if self._file is None:
            self._file = tempfile.NamedTemporaryFile(
                mode="wb", dir=self._store._ensure_root(),
                prefix="output-", suffix=".part", delete=False,
            )
            self._path = Path(self._file.name)
        self._file.write(payload)
        self._hash.update(payload)
        self._chars += len(text)
        self._bytes += len(payload)

    def finish(self) -> str:
        if self._file is None:
            return ""
        ref = "output:" + self._hash.hexdigest()
        try:
            self._file.flush()
            os.fsync(self._file.fileno())
            self._file.close()
            destination = self._store.root / _filename(ref)
            if not destination.exists():
                os.replace(self._path, destination)
            self._store.entries[ref] = {"chars": self._chars, "bytes": self._bytes}
            return ref
        finally:
            self.discard()

    def discard(self):
        """Close an unfinished spool without registering a partial output."""
        if self._file is not None:
            try:
                self._file.close()
            finally:
                self._path.unlink(missing_ok=True)


class OutputStore:
    def __init__(self, root: Path | str | None = None):
        self._root = Path(root).expanduser().resolve() if root is not None else None
        self._temporary = None
        self.entries: dict[str, dict[str, int]] = {}

    @property
    def root(self) -> Path | None:
        return self._root

    def _ensure_root(self) -> Path:
        if self._root is None:
            self._temporary = tempfile.TemporaryDirectory(prefix="thinkflow-output-")
            self._root = Path(self._temporary.name).resolve()
        else:
            self._root.mkdir(parents=True, exist_ok=True)
        return self._root

    def open_stream(self) -> _OutputWriter:
        return _OutputWriter(self)

    def put_text(self, text: str) -> str:
        if not text:
            return ""
        payload = text.encode("utf-8")
        ref = "output:" + hashlib.sha256(payload).hexdigest()
        if self._root is not None and (self._root / _filename(ref)).exists():
            self.entries[ref] = {"chars": len(text), "bytes": len(payload)}
            return ref
        writer = self.open_stream()
        try:
            writer.write(text)
        except OSError:
            writer.discard()
            raise
        return writer.finish()

    def path_for(self, ref: str) -> Path:
        filename = _filename(ref)
        if ref not in self.entries:
            raise ValueError(f"Unknown output reference: {ref}")
        return self._root / filename

    def recall(self, ref: str, offset: int = 0, limit: int = RECALL_PAGE_CHARS, *, display_ref=None, query=None) -> str:
        path = self.path_for(ref)
        total = self.entries[ref]["chars"]
        with path.open("r", encoding="utf-8", newline="") as source:
            return recall_text(source, total, display_ref or ref, "output", offset, limit, query)

    def page(self, ref: str, offset: int, query: str) -> dict:
        with self.path_for(ref).open("r", encoding="utf-8", newline="") as source:
            return output_page(source, self.entries[ref]["chars"], offset, query)

    def to_dict(self) -> dict:
        return {
            "root": str(self._root) if self._root is not None else "",
            "entries": {ref: dict(metadata) for ref, metadata in self.entries.items()},
        }

    @staticmethod
    def _copy_files(source: Path, destination: Path, entries: dict):
        if not entries or source == destination:
            return
        for ref in entries:
            filename = _filename(ref)
            original = source / filename
            target = destination / filename
            if target.exists():
                continue
            destination.mkdir(parents=True, exist_ok=True)
            temporary = None
            try:
                with original.open("rb") as incoming, tempfile.NamedTemporaryFile(
                    mode="wb", dir=destination, prefix="output-", suffix=".part", delete=False,
                ) as outgoing:
                    temporary = Path(outgoing.name)
                    shutil.copyfileobj(incoming, outgoing)
                    outgoing.flush()
                    os.fsync(outgoing.fileno())
                os.replace(temporary, target)
            finally:
                if temporary is not None and temporary.exists():
                    temporary.unlink()

    @staticmethod
    def _validated_entries(data, previous=None):
        entries = {}
        for ref, metadata in data.get("entries", {}).items():
            checked = previous.get(ref) if previous is not None else None
            if checked is None:
                _filename(ref)
            for key in ("chars", "bytes"):
                if type(metadata[key]) is not int or metadata[key] < 0:
                    raise ValueError(f"Invalid output {key}: {ref}")
            entries[ref] = checked if checked == metadata else {"chars": metadata["chars"], "bytes": metadata["bytes"]}
        return entries

    def session_entries(self, data: dict, previous: dict | None):
        """Only a local incremental save can reuse names checked on the previous write."""
        if self._root is not None and data.get("root") == str(self._root):
            return self._validated_entries(data, previous)
        self.load(data)
        return self.entries

    def load(self, data: dict, *, root: Path | str | None = None, verify=False):
        destination = Path(root).expanduser().resolve() if root is not None else self._root
        entries = self._validated_entries(data)
        if entries:
            source = Path(data["root"])
            if not source.is_absolute():
                raise ValueError("Output source root must be absolute")
            source = source.resolve()
            if verify and source == destination:
                # Loading in place does not open the originals. A session file
                # may have been moved without its companion output directory.
                with os.scandir(source) as files:
                    present = {entry.name for entry in files if entry.is_file()}
                for ref in entries:
                    if _filename(ref) not in present:
                        raise FileNotFoundError(f"缺少会话输出文件：{source / _filename(ref)}")
            self._copy_files(source, destination or self._ensure_root(), entries)
        if root is not None and destination != self._root:
            self.clear()
            self._root = destination
        self.entries = entries

    def bind(self, root: Path | str):
        destination = Path(root).expanduser().resolve()
        if self._root == destination:
            return
        if self.entries:
            self._copy_files(self._root, destination, self.entries)
        if self._temporary is not None:
            self._temporary.cleanup()
            self._temporary = None
        self._root = destination

    def clear(self):
        self.entries.clear()
        if self._temporary is not None:
            self._temporary.cleanup()
            self._temporary = None
            self._root = None

    def close(self):
        if self._temporary is not None:
            self.clear()
