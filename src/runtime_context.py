from __future__ import annotations

import hashlib
import os
from pathlib import Path
import stat


DEFAULT_CONTEXT_FILENAMES = ("AGENTS.md", "context.md")
# Claude 生态工作区上下文也读取；同目录多份并存时全部注入（按此顺序去重）。
WORKSPACE_CONTEXT_FILENAMES = ("AGENTS.md", "agents.md", "CLAUDE.md")


def thinkflow_home() -> Path:
    raw = os.environ.get("THINKFLOW_HOME")
    if raw:
        return Path(raw).expanduser().resolve()
    return (Path.home() / ".thinkflow").resolve()


def cwd_session_path(cwd: str) -> Path:
    resolved = Path(cwd).expanduser().resolve()
    digest = hashlib.sha1(str(resolved).encode("utf-8")).hexdigest()[:12]
    safe_name = resolved.name or "root"
    return thinkflow_home() / "sessions" / f"{safe_name}-{digest}" / "session.json"


def default_skill_roots() -> list[str]:
    return [str(thinkflow_home() / "skills")]


def workspace_ancestors(current: Path):
    """Workspace instructions and skill discovery stop at the same checkout boundary."""
    for parent in (current, *current.parents):
        yield parent
        if (parent / ".git").exists():
            break


def collect_context_files(cwd: str, extra_paths: list[str] | None = None) -> list[Path]:
    files: list[Path] = []
    seen: set[tuple[int, int]] = set()

    def add(path: Path):
        try:
            resolved = path.expanduser().resolve()
            info = resolved.stat()
        except OSError:
            return
        # WSL can see a case-insensitive Windows volume and a case-sensitive
        # Linux checkout in the same session. Deduplicate files, not spellings.
        identity = (info.st_dev, info.st_ino)
        if identity in seen or not stat.S_ISREG(info.st_mode):
            return
        seen.add(identity)
        files.append(resolved)

    home = thinkflow_home()
    for name in DEFAULT_CONTEXT_FILENAMES:
        add(home / name)

    current = Path(cwd).expanduser().resolve()
    for parent in workspace_ancestors(current):
        for name in WORKSPACE_CONTEXT_FILENAMES:
            add(parent / name)

    for raw in extra_paths or []:
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = current / path
        add(path)

    return files


def build_context_prompt(cwd: str, extra_paths: list[str] | None = None, max_chars: int = 80_000) -> str:
    if max_chars <= 0:
        return ""
    paths = collect_context_files(cwd, extra_paths=extra_paths)
    parts: list[str] = []
    remaining = max_chars
    for index, path in enumerate(paths):
        try:
            with path.open(encoding="utf-8", errors="replace") as source:
                body = source.read(remaining + 1)
        except OSError:
            continue
        chunk = f"\n\n# Context file: {path}\n{body.strip()}\n"
        clipped = len(body) > remaining or len(chunk) > remaining
        parts.append(chunk[:remaining])
        remaining -= len(chunk)
        more = len(paths) - index - 1
        if clipped or (not remaining and more):
            parts.append("\n[THINKFLOW CONTEXT TRUNCATED]\n")
            if more:
                parts.append(f"另有 {more} 份上下文未注入，下一份为 {paths[index + 1]}。\n")
            break
    if not parts:
        return ""
    return "# ThinkFlow injected context\n" + "".join(parts).strip() + "\n"
