"""Optional package builds and runnable artifact checks for a single agent run."""

from __future__ import annotations

import json
import os
import re
import shlex
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from .changes import content_revision, read_optional_bytes
from .context_budget import clip_excerpt
from .executor import ExecutionResult
from .parser import FILE_WRITES


_SCRIPT_RUNNERS = {
    ".py": {"python", "python3", "py"},
    ".js": {"node"}, ".mjs": {"node"}, ".cjs": {"node"},
    ".ts": {"node", "tsx", "ts-node"}, ".tsx": {"tsx", "ts-node"},
    ".sh": {"sh", "bash"}, ".ps1": {"pwsh", "powershell"},
    ".cmd": {"cmd"}, ".bat": {"cmd"},
}

# Accept literal words and quoted paths. Shell expansion and control operators
# outside quotes would make an exit status ambiguous. On Windows, percent and
# delayed-exclamation expansion can also occur inside double quotes.
_LITERAL_WORD = (r'(?:"[^"%!\r\n]*"|[\w@:/.,+\\=\-]+)' if os.name == "nt" else
                 r"""(?:'[^'\r\n]*'|"[^"$`\\\r\n]*"|[\w@:/.,+=\-]+)""")
_DIRECT_INVOCATION = re.compile(rf"[ \t]*{_LITERAL_WORD}(?:[ \t]+{_LITERAL_WORD})*[ \t]*")


def executed_script(cmd: str, cwd: str) -> Path | None:
    """Recognize a successful direct invocation. Compound shell commands need a separate run."""
    if not _DIRECT_INVOCATION.fullmatch(cmd):
        return None
    args = shlex.split(cmd, posix=os.name != "nt")
    if os.name == "nt":
        args = [arg.removeprefix('"').removesuffix('"') for arg in args]
    executable = Path(args[0])
    runner = os.path.normcase(executable.name).removesuffix(".exe")
    if re.fullmatch(r"python3\.[0-9]+", runner):
        runner = "python3"
    if executable.suffix.lower() in _SCRIPT_RUNNERS:
        # POSIX shells search PATH for bare names. cmd directly invokes batch files.
        if os.name == "nt" and executable.suffix.lower() not in {".bat", ".cmd"}:
            return None
        if os.name != "nt" and "/" not in args[0]:
            return None
        return (Path(cwd) / executable).resolve()

    index = 1
    if runner in {"powershell", "pwsh"}:
        while index < len(args) and args[index].lower() in {"-noprofile", "-noninteractive", "-nologo"}:
            index += 1
        if index == len(args) or args[index].lower() != "-file":
            return None
        index += 1
    elif runner == "cmd":
        if index == len(args) or args[index].lower() != "/c":
            return None
        index += 1
    elif runner in _SCRIPT_RUNNERS[".py"]:
        while index < len(args) and (args[index] in {"-B", "-u", "-I", "-O"}
                                     or runner == "py" and re.fullmatch(r"-3(?:\.\d+)?", args[index])):
            index += 1
    if index >= len(args) or args[index].startswith("-"):
        return None
    target = Path(args[index])
    if runner in _SCRIPT_RUNNERS.get(target.suffix.lower(), ()):
        return (Path(cwd) / target).resolve()
    return None


def _declares_build(project: Path) -> bool:
    try:
        package = json.loads((project / "package.json").read_text(encoding="utf-8-sig"))
    except (ValueError, OSError):
        # Invalid manifests must still reach npm for a real diagnostic and repair.
        return True
    scripts = package.get("scripts", {}) if isinstance(package, dict) else None
    return not isinstance(scripts, dict) or "build" in scripts


def package_projects(cwd: str, changed_paths: set[Path], *, failed=()) -> list[Path]:
    """Build changed packages before failed ancestors that depend on their output."""
    root = Path(cwd).resolve()
    projects = set()
    affected = {parent for parent in failed if any(path.is_relative_to(parent) for path in changed_paths)}
    for path in changed_paths | affected:
        if not path.is_relative_to(root):
            continue
        directory = path if path.is_dir() else path.parent
        while directory.is_relative_to(root):
            manifest = directory / "package.json"
            if manifest.is_file() and manifest.resolve().is_relative_to(root):
                projects.add(directory)
                break
            if directory == root:
                break
            directory = directory.parent
    return sorted(filter(_declares_build, projects), key=lambda path: (-len(path.parts), path))


@dataclass
class VerificationResult:
    project_dir: Path
    steps: list[tuple[str, ExecutionResult]] = field(default_factory=list)

    @property
    def success(self) -> bool:
        return self.steps[-1][1].success

    def to_feedback(self, max_chars: int = 12000) -> str:
        lines = [
            "[THINKFLOW DELIVERY CHECK FAILED]",
            "Pre-delivery verification found errors. Fix the files, then finish only after verification can pass.",
            f"project_dir: {self.project_dir}",
        ]
        for command, result in self.steps:
            lines.extend(("", f"$ {command}", f"exit_code: {result.exit_code}"))
            if result.error and result.error != result.stderr:
                lines.append(result.error)
            if result.stdout:
                lines.extend(("--- stdout ---", result.stdout))
            if result.stderr:
                lines.extend(("--- stderr ---", result.stderr))
        return clip_excerpt("\n".join(lines), max_chars, label="THINKFLOW DELIVERY FEEDBACK")


async def verify_delivery(project_dir: Path, run: Callable[[str, Path], Awaitable[ExecutionResult | None]]
                          ) -> VerificationResult | None:
    """Return None if the host superseded this verification between commands."""
    result = VerificationResult(project_dir)
    commands = ["npm run build"]
    if not (project_dir / "node_modules").is_dir():
        commands.insert(0, "npm install")
    for command in commands:
        step = await run(command, project_dir)
        if step is None:
            return None
        result.steps.append((command, step))
        if not step.success:
            break
    return result


class DeliveryChecks:
    def __init__(self):
        self.revisions: dict[Path, str] = {}
        self.changed_paths: set[Path] = set()
        self.failures: dict[Path, VerificationResult] = {}
        self.scripts: dict[Path, str] = {}
        self.verified_scripts: dict[Path, str] = {}
        self.prompted_scripts: dict[Path, str] = {}
        self.response_effects: set[str] = set()
        self.prompted_without_progress = False

    @property
    def awaiting_response(self) -> bool:
        return self.prompted_without_progress or bool(self.response_effects)

    def request_response(self, effects: set[str], *, empty: bool) -> bool:
        """Accept each new effect once. Only a genuinely empty reply gets a fresh prompt."""
        if effects - self.response_effects:
            self.response_effects.update(effects)
            self.prompted_without_progress = False
        elif self.prompted_without_progress or (self.response_effects and not empty):
            return False
        else:
            self.prompted_without_progress = True
        return True

    def observe(self, name: str, arguments: dict, result: ExecutionResult, *, cwd: str, builds: bool, scripts: bool):
        if not result.success:
            return
        if name in FILE_WRITES:
            path = Path(result.path).resolve()  # Executor returns the actual destination, including for copy.
            if self.revisions.get(path) != result.revision:
                self.revisions[path] = result.revision
                if builds:
                    self.changed_paths.add(path)
            if scripts and name != "mkdir" and path.suffix.lower() in _SCRIPT_RUNNERS:
                self.verified_scripts.pop(path, None)
                if path not in self.scripts:
                    self.prompted_scripts.pop(path, None)
                self.scripts[path] = result.revision
        elif scripts and self.scripts and name == "bash" and result.exit_code == 0:
            base = Path(cwd) / arguments["cwd"] if "cwd" in arguments else cwd
            path = executed_script(arguments["cmd"], base)
            if path in self.scripts:
                self.verified_scripts[path] = self.scripts.pop(path)

    def changed_scripts(self) -> dict[Path, str]:
        """Another generator or package build may have changed an already tested file."""
        changed = {}
        for path, verified in self.verified_scripts.items():
            current = content_revision(read_optional_bytes(path))
            if current != verified:
                changed[path] = current
        return changed

    def script_feedback(self) -> str:
        python = "python" if os.name == "nt" else "python3"
        paths = "\n".join(f"- {path}" for path in self.scripts)
        return ("[THINKFLOW DELIVERY VERIFY REQUIRED — 可运行脚本等待验证]\n"
                f"{paths}\n请核对脚本当前版本。用 bash 工具逐个直接运行以上文件，例如 {python} \"脚本路径\" 或 node \"脚本路径\"。"
                "每次调用只运行一个脚本。失败后根据回执修复并重新运行。")
