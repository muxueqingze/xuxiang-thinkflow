"""
ThinkFlow Security Policy

默认安全策略面向开源开箱即用：限制文件操作在 cwd 内，阻止常见密钥文件读取，
并拦截明显危险的 shell 命令。高级用户可以显式放开。
"""

import ast
import fnmatch
import os
import re
from dataclasses import dataclass, field, replace
from typing import Optional

from .parser import FILE_WRITES


DEFAULT_SECRET_PATTERNS = (
    ".env",
    ".env.*",
    "config.json",
    "config.local.json",
    "config.*.local.json",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "id_rsa",
    "id_ed25519",
    ".npmrc",
    ".pypirc",
    "credentials.json",
    "secrets.*",
)

SENSITIVE_ASSIGNMENT_RE = re.compile(
    r'(?i)(?P<prefix>["\']?(?:api[_-]?key|token|secret|password|access[_-]?token|refresh[_-]?token|bearer[_-]?token)["\']?\s*'
    r'(?::\s*(?:str|bytes)(?:\s*\|\s*None)?\s*=|[:=])\s*(?:[brfu]{1,2}(?=["\']))?)'
    r'(?:(?P<quote>["\'])(?:\\[^\r\n]|(?!(?P=quote))[^\\\r\n])*(?P=quote)|[^"\'\s,}]+)'
)


def _python_references(text):
    """Locate syntax in a complete Python source, never in comments or arbitrary prose."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return set()
    starts = [0, *(m.end() for m in re.finditer(r'\r\n?|\n', text))]

    def position(node, *, end=False):
        # AST columns count UTF-8 bytes. Regex spans count Unicode code points.
        start = starts[(node.end_lineno if end else node.lineno) - 1]
        column = node.end_col_offset if end else node.col_offset
        return start + len(text[start:start + column].encode()[:column].decode())

    nodes = list(ast.walk(tree))
    local = {n.id for n in nodes if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
    local.update(n.arg for n in nodes if isinstance(n, ast.arg))
    positions = set()
    for node in nodes:
        if isinstance(node, (ast.arg, ast.AnnAssign)):
            annotation = node.annotation
            if isinstance(annotation, ast.Name) and annotation.id in ("str", "bytes"):
                positions.add(position(annotation))
        elif isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name):
            positions.add(position(node))
        elif isinstance(node, ast.Name) and node.id in local and isinstance(node.ctx, ast.Load):
            positions.add(position(node))
        elif isinstance(node, ast.Constant) and node.value is None:
            positions.add(position(node))
        elif isinstance(node, ast.Compare) and isinstance(node.ops[0], ast.Eq):
            start = position(node.left, end=True)
            if operator := re.match(r'\s*==', text[start:position(node.comparators[0])]):
                positions.add(start + operator.end() - 1)
        elif isinstance(node, ast.Call) and node.args:
            if isinstance(node.args[0], (ast.Name, ast.Subscript)):
                positions.add(position(node))
            if (isinstance(node.func, ast.Attribute) and node.func.attr in ("execute", "executemany")
                    and len(node.args) > 1 and isinstance(node.args[0], ast.Constant)):
                sql = node.args[0]
                start = position(sql)
                for mark in re.finditer(r'\?(?=[\s"\'])', text[start:position(sql, end=True)]):
                    positions.add(start + mark.start())
    return positions

DEFAULT_DANGEROUS_COMMANDS = (
    r"\brm\s+-rf\s+[/~]?",
    r"\bRemove-Item\b.*\b-Recurse\b.*\b-Force\b",
    r"\bdel\b.*\s/(?:s|q)\b",
    r"\bformat\b\s+[A-Za-z]:",
    r"\bshutdown\b",
    r"\breboot\b",
    r"\breg\s+(?:add|delete|import)\b",
    r"\bSet-ExecutionPolicy\b",
    r"\bmkfs\.",
    r":\(\)\s*\{",
)

PROCESS_ENV_KEYS = (
    "PATH",
    "PATHEXT",
    "SystemRoot",
    "WINDIR",
    "COMSPEC",
    "HOME",
    "USERPROFILE",
    "TEMP",
    "TMP",
    "SHELL",
    "TERM",
)
DEFAULT_ENV_PASSTHROUGH = (
    *PROCESS_ENV_KEYS,
    "PYTHONUTF8",
    "PYTHONIOENCODING",
    "PYTHONDONTWRITEBYTECODE",
)


def selected_environment(names=PROCESS_ENV_KEYS) -> dict[str, str]:
    """Use the OS key lookup so Windows also finds mixed-case names like SystemRoot."""
    return {key: os.environ[key] for key in names if key in os.environ}


def normalize_security_profile(profile: str) -> str:
    if profile is not None and not isinstance(profile, str):
        raise ValueError("security.profile must be a name")
    value = (profile or "balanced").strip().lower()
    aliases = {
        "readonly": "read-only",
        "read_only": "read-only",
        "read-only": "read-only",
        "locked": "locked",
        "balanced": "balanced",
        "workspace-write": "balanced",
        "workspace_write": "balanced",
        "workspace": "balanced",
        "open": "open",
        "danger-full-access": "open",
        "danger_full_access": "open",
        "full-access": "open",
        "full_access": "open",
        "unrestricted": "open",
    }
    return aliases.get(value, value)


_PROFILE_POLICIES = {
    "read-only": ("off", "request_all"),
    "locked": ("off", "request_all"),
    "balanced": ("safe", "auto"),
    "open": ("unrestricted", "approve_all"),
}


BASH_POLICIES = tuple(dict.fromkeys(bash for bash, _ in _PROFILE_POLICIES.values()))
APPROVAL_MODES = tuple(dict.fromkeys(mode for _, mode in _PROFILE_POLICIES.values()))


def _permissions(profile: str, cwd: str) -> dict:
    name = normalize_security_profile(profile)
    if name not in _PROFILE_POLICIES:
        raise ValueError(f"unknown security.profile: {name}")
    bash, approval = _PROFILE_POLICIES[name]
    unrestricted = name == "open"
    return dict(allowed_roots=None if unrestricted else [cwd],
                allow_sensitive_paths=unrestricted, bash_policy=bash, approval_mode=approval,
                env_passthrough=["*"] if unrestricted else list(DEFAULT_ENV_PASSTHROUGH),
                read_only=name == "read-only")


def select_security_profile(settings: dict, profile: str) -> dict:
    """Remove inherited grants. The selected profile resolves its roots in the final cwd."""
    grants = _permissions(profile, ".")
    return {**{key: value for key, value in settings.items() if key not in grants},
            "profile": normalize_security_profile(profile)}


def inside_root(canonical: str, root: str) -> bool:
    root = os.path.normcase(os.path.realpath(root))
    try:
        return os.path.commonpath([canonical, root]) == root
    except ValueError:  # Different drives.
        return False


def _roots(paths, cwd):
    return [os.path.abspath(os.path.join(cwd, os.path.expanduser(path))) for path in paths]


@dataclass
class SecurityPolicy:
    """Executor security policy."""

    allowed_roots: Optional[list[str]] = None
    allow_sensitive_paths: bool = False
    secret_patterns: tuple[str, ...] = DEFAULT_SECRET_PATTERNS
    bash_policy: str = "safe"  # off / safe / unrestricted
    approval_mode: str = "auto"  # auto / approve_all / request_all
    read_only: bool = False
    dangerous_command_patterns: tuple[str, ...] = DEFAULT_DANGEROUS_COMMANDS
    bash_timeout_seconds: float = 120.0
    max_bash_output_chars: int = 80_000
    env_passthrough: list[str] = field(default_factory=lambda: list(DEFAULT_ENV_PASSTHROUGH))
    write_roots: Optional[list[str]] = None

    def __post_init__(self):
        for name in ("allowed_roots", "write_roots"):
            roots = getattr(self, name)
            if roots is not None and (not isinstance(roots, (tuple, list)) or not all(
                    isinstance(path, (str, os.PathLike)) and os.fspath(path).strip() for path in roots)):
                raise ValueError(f"security.{name} must be a list of non-empty paths or null")
        if self.approval_mode not in APPROVAL_MODES:
            raise ValueError(f"unknown security.approval_mode: {self.approval_mode}")
        if self.bash_policy not in BASH_POLICIES:
            raise ValueError(f"unknown security.bash_policy: {self.bash_policy}")

    @classmethod
    def from_config(cls, config: dict, cwd: str) -> "SecurityPolicy":
        security = config.get("security", {}) or {}
        defaults = _permissions(security.get("profile", "balanced"), cwd)
        return cls(
            allowed_roots=security.get("allowed_roots", defaults["allowed_roots"]),
            write_roots=security.get("write_roots"),
            allow_sensitive_paths=bool(security.get("allow_sensitive_paths", defaults["allow_sensitive_paths"])),
            bash_policy=security.get("bash_policy", defaults["bash_policy"]),
            approval_mode=security.get("approval_mode", defaults["approval_mode"]),
            read_only=bool(security.get("read_only", defaults["read_only"])),
            bash_timeout_seconds=float(security.get("bash_timeout_seconds", 120.0)),
            max_bash_output_chars=int(security.get("max_bash_output_chars", 80_000)),
            env_passthrough=list(security.get("env_passthrough", defaults["env_passthrough"])),
        )

    def with_profile(self, profile: str, cwd: str) -> "SecurityPolicy":
        """Replace grants as a unit, keeping process limits and custom filters."""
        return replace(self, **_permissions(profile, cwd))

    def normalized_roots(self, cwd: str) -> Optional[list[str]]:
        return None if self.allowed_roots is None else _roots(self.allowed_roots, cwd)

    def check_write_allowed(self, operation: str):
        if self.read_only and (operation in FILE_WRITES or operation == "bash"):
            raise PermissionError(f"read-only permission mode blocks side-effect operation: {operation}")

    def check_path(self, path: str, allowed_roots: Optional[list[str]], operation: str, *, cwd: str = "."):
        self.check_write_allowed(operation)
        canonical = os.path.normcase(os.path.realpath(path))
        if allowed_roots is not None and not any(inside_root(canonical, root) for root in allowed_roots):
            raise PermissionError(f"路径不在允许范围内: {path}")
        if operation in FILE_WRITES and self.write_roots is not None:
            if not any(inside_root(canonical, root) for root in _roots(self.write_roots, cwd)):
                raise PermissionError(f"写入目标不在允许范围内 (security.write_roots): {path}")

        if operation == "read" and not self.allow_sensitive_paths:
            for basename in {os.path.basename(path), os.path.basename(canonical)}:
                for pattern in self.secret_patterns:
                    if fnmatch.fnmatch(basename, pattern):
                        raise PermissionError(
                            f"拒绝读取疑似密钥文件: {basename}。如确需读取，请显式开启 allow_sensitive_paths。"
                        )

    def check_bash(self, cmd: str):
        self.check_write_allowed("bash")
        if self.bash_policy == "off":
            raise PermissionError("bash 工具已被 security.bash_policy=off 禁用")
        if self.bash_policy == "unrestricted":
            return
        if self.bash_policy != "safe":
            raise PermissionError(f"未知 bash_policy: {self.bash_policy}")

        for pattern in self.dangerous_command_patterns:
            if re.search(pattern, cmd, flags=re.IGNORECASE):
                raise PermissionError(f"拒绝执行危险命令: {cmd}")

    def command_env(self) -> dict:
        if "*" in self.env_passthrough:
            return os.environ.copy()
        return selected_environment(self.env_passthrough)

    def redact_text(self, text: str) -> str:
        """Redact obvious secret assignments before returning text to the model."""
        return SENSITIVE_ASSIGNMENT_RE.sub(r"\g<prefix>\g<quote>[REDACTED]\g<quote>", text)

    def redact_source(self, path, text: str, *, source=None, start=0) -> str:
        if not str(path).lower().endswith(".py"):
            return self.redact_text(text)
        if not SENSITIVE_ASSIGNMENT_RE.search(text):
            return text
        references = _python_references(source if source is not None else text)

        def replace(match):
            if not match["quote"] and start + match.end("prefix") in references:
                return match[0]
            return match.expand(r"\g<prefix>\g<quote>[REDACTED]\g<quote>")
        return SENSITIVE_ASSIGNMENT_RE.sub(replace, text)
