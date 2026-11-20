"""Load explicitly configured local tool packages. Commands start only on invocation."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import sys

from .interfaces import CustomToolConfig


@dataclass(frozen=True)
class Plugin:
    name: str
    directory: Path
    tools: tuple[CustomToolConfig, ...]


def _tool(entry: dict, directory: Path) -> CustomToolConfig:
    if not isinstance(entry, dict):
        raise ValueError("each tool must be an object")
    name, description, command = entry.get("name"), entry.get("description"), entry.get("command")
    if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", name):
        raise ValueError(f"invalid tool name: {name!r}")
    if not isinstance(description, str) or not description.strip():
        raise ValueError(f"{name} needs a description")
    if not isinstance(command, list) or not command or not all(isinstance(arg, str) for arg in command) or not command[0]:
        raise ValueError(f"{name}.command must be a non-empty argv array")
    parameters = entry.get("parameters")
    if not isinstance(parameters, dict) or parameters.get("type") != "object":
        raise ValueError(f"{name}.parameters must be an object schema")
    argv = [str((directory / arg).resolve()) if arg.startswith("./") else arg for arg in command]
    if argv[0] == "python":
        # Desktop ships a separate interpreter; the frozen service is not a Python CLI.
        python = os.environ.get("THINKFLOW_PYTHON")
        if not python and getattr(sys, "frozen", False):
            runtime = Path(sys.executable).parent / "python"
            python = str(runtime / "python.exe")
            if len(argv) > 1 and not argv[1].startswith("-"):
                argv.insert(1, str(runtime / "thinkflow_stdin.py"))
        argv[:1] = [python or sys.executable, "-X", "utf8"]
    return CustomToolConfig(name, description, parameters, argv,
                            timeout_seconds=float(entry.get("timeout_seconds", 120)))


def load_plugins(directories: list[str], cwd: str) -> tuple[Plugin, ...]:
    plugins = []
    names = set()
    for path in directories:
        directory = (Path(cwd) / Path(path).expanduser()).resolve()
        manifest = directory / "thinkflow-plugin.json"
        try:
            data = json.loads(manifest.read_text(encoding="utf-8-sig"))
            if not isinstance(data, dict) or type(data.get("api_version")) is not int or data["api_version"] != 1:
                raise ValueError("expected api_version 1")
            name = data.get("name")
            if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", name):
                raise ValueError(f"invalid plugin name: {name!r}")
            if name in names:
                raise ValueError(f"duplicate plugin name: {name}")
            entries = data.get("tools", [])
            if not isinstance(entries, list):
                raise ValueError("tools must be an array")
            tools = tuple(_tool(entry, directory) for entry in entries)
        except (OSError, ValueError, TypeError) as exc:
            raise ValueError(f"{manifest}: {exc}") from exc
        names.add(name)
        plugins.append(Plugin(name, directory, tools))
    return tuple(plugins)
