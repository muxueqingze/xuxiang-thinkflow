"""Skill discovery compatible with Codex and Claude-style folders."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from .runtime_context import default_skill_roots, workspace_ancestors
from .configuration import string_list
from .tool_registry import ToolRegistry, ToolResult, ToolSpec, clipped_text, integer_argument


_SKILLS_DISABLED = "skills 未启用。请在 config.interfaces.skills.enabled 打开。"


@dataclass
class SkillConfig:
    enabled: bool = True
    roots: list[str] = field(default_factory=list)
    max_list_chars: int = 8000
    max_body_chars: int = 24000

    @classmethod
    def from_config(cls, data: dict) -> "SkillConfig":
        skills = ((data.get("interfaces", {}) or {}).get("skills", {}) or {})
        return cls(
            enabled=bool(skills.get("enabled", True)),
            roots=string_list(skills.get("roots")),
            max_list_chars=int(skills.get("max_list_chars", 8000)),
            max_body_chars=int(skills.get("max_body_chars", 24000)),
        )


@dataclass(frozen=True)
class SkillInfo:
    name: str
    description: str
    path: str
    source: str
    kind: str = "skill"


class SkillManager:
    """Discover and read local SKILL.md files with a small context budget."""

    def __init__(self, cwd: str, config: SkillConfig, *, plugin_roots=()):
        self.cwd = os.path.abspath(os.path.expanduser(cwd))
        self.config = config
        self.plugin_roots = plugin_roots
        self._cache: dict[tuple, SkillInfo] = {}

    def register_tools(self, registry: ToolRegistry):
        async def listing(arguments):
            return self.render_list(query=str(arguments.get("query") or ""),
                                    max_results=integer_argument(arguments.get("max_results"), 80))

        async def read(arguments):
            return self.read_skill(str(arguments.get("name") or ""))

        registry.register(ToolSpec(
            name="list_skills", available=lambda: self.config.enabled, unavailable_reason=_SKILLS_DISABLED,
            description="列出可用 Codex/Claude 风格 skills，支持按 query 过滤。选择 skill 后再 read_skill 读取全文。",
            parameters={"type": "object", "properties": {
                "query": {"type": "string", "description": "过滤关键词，可选"},
                "max_results": {"type": "integer", "description": "最多返回多少条"},
            }},
        ), listing)
        registry.register(ToolSpec(
            name="read_skill", description="读取指定 skill 的完整 SKILL.md 或 Claude command 内容。",
            parameters={"type": "object", "properties": {
                "name": {"type": "string", "description": "skill 名称"},
            }, "required": ["name"]},
        ), read)

    def list_skills(self, query: str = "", max_results: int = 80) -> list[SkillInfo]:
        if not self.config.enabled:
            return []
        skills = self._discover()
        q = query.strip().lower()
        if q:
            skills = [
                skill for skill in skills
                if q in skill.name.lower() or q in skill.description.lower() or q in skill.source.lower()
            ]
        return skills[:max_results]

    def render_list(self, query: str = "", max_results: int = 80) -> str:
        if not self.config.enabled:
            return ToolResult.failure(_SKILLS_DISABLED)
        skills = self.list_skills(query=query, max_results=max_results)
        if not skills:
            return "没有找到匹配 skill。"

        lines = ["available skills:"]
        for skill in skills:
            lines.append(f"- {skill.name} [{skill.source}] {skill.description}\n  {skill.path}")
        return clipped_text("\n".join(lines), self.config.max_list_chars, "skill 列表已截断。")

    def read_skill(self, name: str) -> str:
        needle = name.strip().lower()
        if not needle:
            return ToolResult.failure("缺少 name")
        skills = self._discover()
        for skill in skills:
            if skill.name.lower() == needle or (self.config.enabled and
                    os.path.normcase(os.path.abspath(skill.path)) == os.path.normcase(name.strip())):
                return self._render_skill_body(skill)
        if not self.config.enabled:
            return ToolResult.failure(_SKILLS_DISABLED)
        partial = [s.name for s in skills if needle in s.name.lower()]
        if partial:
            return ToolResult.failure("未找到精确匹配。相近 skill: " + ", ".join(partial[:10]))
        return ToolResult.failure(f"未找到 skill: {name}")

    def _render_skill_body(self, skill: SkillInfo) -> str:
        try:
            with open(skill.path, "r", encoding="utf-8", errors="replace") as f:
                body = f.read(self.config.max_body_chars + 1)
        except OSError as exc:
            return ToolResult.failure(f"读取 skill 失败: {exc}")

        header = f"# {skill.name}\nsource: {skill.source}\npath: {skill.path}\n\n"
        return header + clipped_text(body, self.config.max_body_chars, "SKILL.md 已截断。")

    def _discover(self) -> list[SkillInfo]:
        # Refresh membership on demand. Keep only metadata for unchanged files.
        roots = self._candidate_roots() if self.config.enabled else [(bundled_skills_root(), "builtin")]
        seen, catalog, cache = set(), {}, {}
        for folder, source in roots:
            root = Path(folder)
            if not root.is_dir():
                continue
            commands = source == "claude-command"
            for path in root.rglob("*.md" if commands else "SKILL.md"):
                if commands and path.name.upper() == "SKILL.MD":
                    continue
                try:
                    real = path.resolve()
                    if real in seen:
                        continue
                    stat = path.stat()
                    key = (source, path, stat.st_mtime_ns, stat.st_size)
                    info = self._cache.get(key) or _skill_metadata(path, source)
                except OSError:
                    continue
                seen.add(real)
                cache[key] = info
                # Earlier roots win, including user overrides of bundled skills.
                catalog.setdefault(info.name.lower(), info)
        self._cache = cache
        return sorted(catalog.values(), key=lambda item: (item.source, item.name.lower(), item.path.lower()))

    def _candidate_roots(self) -> list[tuple[str, str]]:
        roots: list[tuple[str, str]] = []
        for parent in workspace_ancestors(Path(self.cwd).resolve()):
            roots.append((os.path.join(parent, ".agents", "skills"), "codex-repo"))
            roots.append((os.path.join(parent, ".claude", "skills"), "claude-repo"))
            roots.append((os.path.join(parent, ".claude", "commands"), "claude-command"))
        home = os.path.expanduser("~")
        roots.extend([
            (os.path.join(home, ".agents", "skills"), "codex-user"),
            (os.path.join(home, ".claude", "skills"), "claude-user"),
            (os.path.join(home, ".claude", "commands"), "claude-command"),
            (os.path.join(home, ".codex", "skills"), "codex-user"),
        ])
        roots.extend((path, "thinkflow-user") for path in default_skill_roots())
        for raw in self.config.roots:
            path = os.path.expanduser(raw)
            if not os.path.isabs(path):
                path = os.path.join(self.cwd, path)
            roots.append((path, "config"))
        # Bundled skills ship with the package and always sit after user roots,
        # so a user skill with the same name overrides the built-in one.
        roots.extend(self.plugin_roots)
        roots.append((bundled_skills_root(), "builtin"))
        return roots


def bundled_skills_root() -> str:
    """Skills that ship inside the package itself (src/skills/, both npm and pip layouts)."""
    return str(Path(__file__).resolve().parent / "skills")


def _skill_metadata(path: Path, source: str) -> SkillInfo:
    """Read the header or first useful line without loading a whole skill body."""
    command = source == "claude-command"
    fields = {}
    description = ""
    with path.open(encoding="utf-8-sig", errors="replace") as stream:
        if next(stream, "").strip() == "---":
            for line in stream:
                if line.strip() == "---":
                    break
                key, sep, value = line.partition(":")
                if sep and key.strip() in ("name", "description"):
                    fields[key.strip()] = value.strip().strip('"').strip("'")
            else:
                fields.clear()
                stream.seek(0)
        else:
            stream.seek(0)
        if command or not fields.get("description"):
            for line in stream:
                line = line.strip()
                if command and line.startswith("# "):
                    description = line[2:].strip()
                    break
                if not description and line and not line.startswith("#") and line != "---":
                    description = line[:240]
                    if not command:
                        break
    if command:
        return SkillInfo(f"claude-command:{path.stem}", description or "Claude Code slash command",
                         str(path), source, kind="claude-command")
    return SkillInfo(fields.get("name") or path.parent.name, fields.get("description") or description
                     or "No description", str(path), source)
