"""Summarize direct process invocations and test results without replaying commands."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
from pathlib import Path


# Accept literal words and quoted paths. Shell expansion and control operators
# outside quotes would make an exit status ambiguous. On Windows, percent and
# delayed-exclamation expansion can also occur inside double quotes.
_LITERAL_WORD = (r'(?:"[^"%!\r\n]*"|[\w@:/.,+\\=\-]+)' if os.name == "nt" else
                 r"""(?:'[^'\r\n]*'|"[^"$`\\\r\n]*"|[\w@:/.,+=\-]+)""")
_DIRECT_INVOCATION = re.compile(rf"[ \t]*{_LITERAL_WORD}(?:[ \t]+{_LITERAL_WORD})*[ \t]*")


def direct_arguments(cmd):
    # Merging stderr leaves the program, arguments and exit status unchanged.
    # Ignore only a standalone trailing merge, never a pipe or a file redirect.
    cmd = re.sub(r"[ \t]+2>&1[ \t]*\Z", "", cmd)
    if not _DIRECT_INVOCATION.fullmatch(cmd):
        return ()
    args = shlex.split(cmd, posix=os.name != "nt")
    if os.name == "nt":
        args = [arg.removeprefix('"').removesuffix('"') for arg in args]
    return tuple(args)


SCRIPT_RUNNERS = {
    ".py": {"python", "python3", "py"},
    ".js": {"node"}, ".mjs": {"node"}, ".cjs": {"node"},
    ".ts": {"node", "tsx", "ts-node"}, ".tsx": {"tsx", "ts-node"},
    ".sh": {"sh", "bash"}, ".ps1": {"pwsh", "powershell"},
    ".cmd": {"cmd"}, ".bat": {"cmd"},
}


def _runner(executable: Path) -> str:
    name = os.path.normcase(executable.name).removesuffix(".exe")
    return "python3" if re.fullmatch(r"python3\.[0-9]+", name) else name


def _python_entry(runner, args):
    index = 1
    while index < len(args):
        arg = args[index]
        if arg in ("-X", "-W"):
            index += 2
        elif (re.fullmatch(r"-[BuIOEsSq]+", arg) or arg.startswith(("-X", "-W"))
              or runner == "py" and re.fullmatch(r"-3(?:\.\d+)?", arg)):
            index += 1
        else:
            break
    return index


def _test_command(runner, args):
    if runner in SCRIPT_RUNNERS[".py"]:
        i = _python_entry(runner, args)
        return args[i:i+2] in (("-m", "unittest"), ("-m", "pytest"))
    if runner == "node":
        return "--test" in args and all(
            a.startswith("--") and a not in ("--", "--eval", "--print")
            for a in args[1:args.index("--test")])
    if runner in ("npm", "npm.cmd", "pnpm", "yarn", "go", "cargo", "dotnet", "mvn"):
        return args[1:2] == ("test",) or args[1:3] == ("run", "test") or (
            runner == "mvn" and "test" in args[1:])
    return runner in ("pytest", "vitest", "jest")


def _script_argument(args) -> Path | None:
    if not args:
        return None
    executable = Path(args[0])
    runner = _runner(executable)
    if executable.suffix.lower() in SCRIPT_RUNNERS:
        # POSIX shells search PATH for bare names. cmd directly invokes batch files.
        if os.name == "nt" and executable.suffix.lower() not in {".bat", ".cmd"}:
            return None
        if os.name != "nt" and "/" not in args[0]:
            return None
        return executable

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
    elif runner in SCRIPT_RUNNERS[".py"]:
        index = _python_entry(runner, args)
    if index >= len(args) or args[index].startswith("-"):
        return None
    target = Path(args[index])
    if runner in SCRIPT_RUNNERS.get(target.suffix.lower(), ()):
        return target
    return None


def executed_script(cmd: str, cwd: str | Path, *, recorded: str | None = None) -> Path | None:
    """Only direct invocations identify a script. Compound shell calls need a separate run."""
    if target := recorded or _script_argument(direct_arguments(cmd)):
        path = Path(cwd) / target
        # Windows receipts keep the workspace's original short or long name.
        return Path(os.path.abspath(path)) if os.name == "nt" else path.resolve()


_EMPTY_NODE_TESTS = re.compile(
    r'^(?:ℹ|#) tests 0\r?\n(?:ℹ|#) suites \d+\r?\n(?:ℹ|#) pass 0\r?\n(?:ℹ|#) fail 0\r?$', re.M)
_EMPTY_UNITTEST = re.compile(r'^Ran 0 tests in [\d.]+s\r?$', re.M)


def process_role(args, result=None):
    if not args:
        return "other"
    name = _runner(Path(args[0]))
    if (name in ("dir", "ls", "pwd", "cat", "type", "head", "tail", "grep", "rg", "where", "which", "echo", "printf")
            or name == "git" and args[1:2] in (("status",), ("diff",), ("log",), ("show",))):
        return "probe"
    test = _test_command(name, args)
    if not test and ((name in SCRIPT_RUNNERS[".py"] and "-c" in args[1:] and not _script_argument(args))
                     or (name == "node" and args[1:2] in (("-e",), ("--eval",)))
                     or (name in ("sh", "bash") and args[1:2] == ("-c",))):
        return "inline"
    if (args[1:] in (("-V",), ("--version",), ("-h",), ("--help",))
            or (name in ("node", "npm", "npm.cmd", "pnpm", "yarn") and args[1:] == ("-v",))
            or (test and any(a in ("-h", "--help", "--version", "--collect-only", "--co") for a in args[1:]))):
        return "probe"
    if (test and result and name in ("node", "npm", "npm.cmd", "pnpm", "yarn")
            and _EMPTY_NODE_TESTS.search(result.stdout)):
        return "empty"
    if test and name in SCRIPT_RUNNERS[".py"]:
        module = _python_entry(name, args) + 1
        if args[module:module+1] == ("unittest",):
            if result and (_EMPTY_UNITTEST.search(result.stderr) or _EMPTY_UNITTEST.search(result.stdout)):
                return "empty"
            if all(word in {"discover", "-q", "-v", "--quiet", "--verbose"} for word in args[module+1:]):
                return "discovery"
            return "unittest"
    return "test" if test else "other"


def project_test(args, role):
    """Only unfiltered suite invocations can confirm a whole-project layout change."""
    if role != "test":
        return role == "discovery"
    runner = _runner(Path(args[0]))
    if runner in SCRIPT_RUNNERS[".py"]:
        args = args[_python_entry(runner, args) + 1:]
        runner = args[0]
    if runner == "node":
        return all(a in ("--test", "--no-warnings", "--experimental-strip-types") for a in args[1:])
    rest = tuple(a for a in args[1:] if a not in ("--quiet", "--verbose") and not re.fullmatch("-[vq]+", a))
    if runner in ("pytest", "jest", "vitest"):
        return all(a == "--disable-warnings" or (runner == "vitest" and a == "run") for a in rest)
    if runner == "go":
        return rest == ("test", "./...")
    if runner == "mvn":
        return rest in (("test",), ("clean", "test"))
    if runner == "cargo":
        return rest in (("test",), ("test", "--workspace"))
    return rest in (("test",), ("run", "test"))


def evidence_key(values):
    """Stable identity for an ordered argument list or sorted version pairs."""
    return hashlib.sha256(json.dumps(values, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()


def shell_facts(item):
    """Use the same non-executable evidence before and after receipt clipping."""
    if item.shell:
        return item.shell
    if args := direct_arguments(item.cmd or ""):
        facts = {"key": evidence_key(args), "role": process_role(args, item)}
        if item.denied and (script := _script_argument(args)):
            facts["script"] = str(script)
        return facts
    return {}
