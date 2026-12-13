"""Output receipts, package builds and runnable artifact checks for a single agent run."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import os
import re
import shlex
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from .changes import MISSING_REVISION, content_revision, read_optional_bytes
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


def executed_script(cmd: str, cwd: str) -> Path | None:
    """Recognize a successful direct invocation. Compound shell commands need a separate run."""
    if not (args := direct_arguments(cmd)):
        return None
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


def _addressed_cell(data, delimiter, reply, key, replacement):
    """Only a literal field and one user-identified first-column key can witness a value."""
    label = reply.description.casefold()
    if re.search(r'旧|原来|原始|最初|上次|之前|前的|\b(?:old|previous|original|prior|before)\b', label):
        return
    mentioned = set(re.findall(r'[a-zA-Z0-9]+(?:[-_.][a-zA-Z0-9]+)*', reply.request))
    if key not in mentioned:
        return
    try:
        text = data.decode("utf-8-sig")
        position = text.find(replacement)
        if (position <= 0 or text[position - 1] != "\n"
                or text.find(replacement, position + 1) != -1):
            return  # The key may be a foreign key in a different row.
        edited_line = text.count("\n", 0, position) + 1
        rows = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
        header = next(rows, [])
        columns = [i for i, name in enumerate(header) if name and
                   (label.removeprefix("the ").removeprefix("current ") == name.casefold()
                    or label.endswith("的" + name.casefold()))]
        if len(columns) != 1:
            return
        value = None
        for row in rows:
            if not row or row[0] not in mentioned:
                continue
            if row[0] != key or rows.line_num != edited_line or value is not None or len(row) != len(header):
                return
            value = row[columns[0]].strip()
        return value or None
    except (UnicodeDecodeError, csv.Error):
        return  # An ambiguous table supplies no extra evidence.


@dataclass(frozen=True)
class _CheckedInputs:
    command_id: str
    batch: dict[str, str] | None
    versions: dict[str, str]


class DeliveryChecks:
    def __init__(self, scope):
        self.scope = scope
        self.revisions = scope.revisions
        self.recent: dict[Path, str] = {}
        self.required: set[str] = set()
        self.commands: dict[tuple, str] = {}
        self.review: dict[Path, str] = {}
        self.review_from = 0
        self.tested = {}
        self.check_evidence = set()
        self.used_diagnostic = False
        self.generator_ran = False
        self.cohort: dict[str, str] | None = None
        self.supplied: set[str] = set()
        self.requested_fixes = {}
        self.batch = None
        self.gaps = frozenset()
        self.gap_kind = ""
        self.pending_text: list[str] = []
        self.changed_paths: set[Path] = set()
        self.failures: dict[Path, VerificationResult] = {}
        self.scripts: dict[Path, str] = {}
        self.verified_scripts: dict[Path, str] = {}
        self.prompted_scripts: dict[Path, str] = {}
        self.response_effects: set[str] = set()
        self.prompted_without_progress = False
        self.cell = None

    @property
    def verify_files(self):
        return bool(self.revisions or self.scope.frozen or self.required or self.batch or self.cohort)

    async def prepare(self, executor, workspace, emit, *, read):
        """Resolve user-selected guides locally at admission, without granting read coverage."""
        scope = self.scope
        # This only compares receipts. Never execute a string extracted from a request.
        self.commands = {argv: cmd for cmd in scope.commands if (argv := direct_arguments(cmd))
                         and (len(argv) > 1 or argv[0] == "pytest" or "/" in argv[0])}
        if read:
            for path in sorted(scope.guides | workspace.keys()):
                try:
                    _, text, _ = await asyncio.to_thread(executor.inspect_text, path)
                except (OSError, ValueError) as exc:
                    emit("delivery_guide", source=path, status="unavailable", reason=type(exc).__name__)
                    continue
                limit = workspace.get(path)
                if limit and len(text) > limit and path not in scope.guides:
                    text = text[:limit].rpartition("\n")[0]
                count = scope.observe_guide(path, text)
                emit("delivery_guide", source=path, status="checked", reservations=count)
        if not executor.security.read_only:
            scope.frozen = {p: v for p, v in scope.frozen.items() if scope.conflict(p)}
            self.required = {p for p in scope.creations if not scope.conflict(p) and executor.permitted_target(p)}
            self.batch = scope.batch

    async def include_batch(self, executor, records):
        """Use an explicit output folder or infer direction from receipts, never word order."""
        refs, declared = self.batch
        inputs = defaultdict(set)
        outputs = set()
        for record in records:
            if record.request_ref not in refs or record.status != 'success':
                continue
            if not record.path or (record.glob and not record.resolved_read):
                continue
            if record.tool in ('read', 'copy'):
                source = Path(executor.write_key(record.resolved_read or record.path))
                inputs[source.name].add(source.parent)
            if record.tool in FILE_WRITES and record.output_revision:
                path = record.dest if record.tool == 'copy' else record.path
                outputs.add(Path(executor.write_key(path)))
        pairs = defaultdict(set)
        for dest in outputs:
            for source in inputs[dest.name] - {dest.parent}:
                if len(declared) < 2 or {source, dest.parent} <= declared:
                    pairs[source, dest.parent].add(dest.name)
        if len(declared) == 2 and self.scope.output_folder:
            destination = self.scope.output_folder
            source, = declared - {destination}
            pairs = {(source, destination): {name for name, parents in inputs.items() if source in parents}}
        elif not pairs and len(declared) == 2:
            # A destination template alone cannot establish direction.
            for name, parents in inputs.items():
                for root in parents & declared:
                    other, = declared - {root}
                    if executor.permitted_target(str(other)) and not other.exists():
                        pairs[root, other].add(name)
        if len(pairs) != 1:
            return
        (source, destination), examples = next(iter(pairs.items()))
        if len(examples) < 2 and not {source, destination} <= declared:
            return
        suffixes = {Path(name).suffix for name in examples}
        targets = await executor.paired_targets(source, destination, suffixes)
        if not suffixes and len({Path(name).suffix for name in targets}) > 1:
            return  # No file evidence to disambiguate a mixed input directory.
        self.cohort = {p: origin for p, origin in targets.items() if not self.scope.conflict(p)}
        self.batch = None

    def _table_observer(self, records):
        """Use the bytes already checked for delivery, without another read or a new edit grant."""
        reply = self.scope.reply
        if not reply or not reply.request or len(self.revisions) != 1:
            return
        path, revision = next(iter(self.revisions.items()))
        delimiter = {".csv": ",", ".tsv": "\t"}.get(path.suffix.lower())
        if not delimiter:
            return
        target = self.scope.key(str(path))
        edit = next((r for r in reversed(records) if r.tool in FILE_WRITES and r.status == "success"
                     and self.scope.key(r.dest if r.tool == "copy" else r.path) == target), None)
        if (not edit or edit.tool != "edit" or edit.output_revision != revision
                or edit.payload_clipped or not edit.old_text or not edit.new_text
                or re.search(r'[\r\n]', edit.old_text + edit.new_text)):
            return
        key, sep, _ = edit.old_text.partition(delimiter)
        if not sep or not edit.new_text.startswith(key + sep):
            return

        def observe(verified_path, data):
            if verified_path == target:
                self.cell = _addressed_cell(data, delimiter, reply, key, edit.new_text)
        return observe

    async def changed_outputs(self, executor, records, *, prerequisites):
        """Report missing artifacts before project checks. Digest only the completed set."""
        if not prerequisites:
            # Only newly created files outside an explicit final-only folder
            # may be transient. Never delete a file or infer ownership from its name.
            extras = {self.scope.key(str(p)): MISSING_REVISION for p in self.scope.created
                      if self.scope.output_folder and not p.is_relative_to(self.scope.output_folder)
                      and self.scope.key(str(p)) not in self.required}
            self.cell = None
            changes = await executor.changed_outputs({**self.revisions, **extras, **self.scope.frozen},
                                                      sorted(self.required.union(self.cohort or ())),
                                                      verified=self._table_observer(records))
            for change in changes:
                if change["status"] == "changed" and executor.write_key(change["path"]) in extras:
                    change["status"] = "extra"
            return changes
        if self.batch:
            await self.include_batch(executor, records)
        if self.cohort:
            changes = await executor.changed_outputs(self.scope.frozen, sorted(self.cohort))
            if changes:
                self.gap_kind = "batch"
                # Normalized Windows comparison keys lose the spelling of a
                # missing filename. Preserve its source spelling in feedback.
                for change in changes:
                    if change["status"] == "missing" and (original := self.cohort.get(executor.write_key(change["path"]))):
                        change["path"] = Path(change["path"]).with_name(Path(original).name).as_posix()
                return changes
        return await executor.changed_outputs({}, sorted(self.required))

    def accept_repair(self, index, next_receipt):
        """A repeated repair needs fewer gaps. Record where the last correction started."""
        key = (index, self.gap_kind)
        if key in self.requested_fixes and not self.gaps < self.requested_fixes[key][0]:
            return False
        self.requested_fixes[key] = (self.gaps, next_receipt)
        return True

    def next_inputs(self, context, *, advancing, budget):
        """After a text-only stall, supply a page of actual inputs. Advance only on delivered outputs."""
        if self.gap_kind != "batch" or self.supplied & self.gaps:
            return
        if advancing:
            if not self.supplied:
                return  # Normally the model chooses its own input group.
        elif self.requested_fixes.get(("files", "batch")) != (self.gaps, context.next_receipt_ref):
            return

        seen = {Path(self.scope.key(r.resolved_read or r.path)) for r in context.records
                if r.request_ref in self.scope.batch[0] and r.tool == "read" and r.path and r.status == "success"}
        # A script can produce a batch without issuing individual write commands.
        # Only an explicitly named output folder can substitute disk evidence.
        delivered = self.revisions.keys()
        if self.scope.output_folder:
            delivered = {Path(p) for p in self.cohort} - {Path(self.scope.key(p)) for p in self.gaps}
        for gap in sorted(self.gaps)[:8]:
            dest = Path(self.scope.key(gap))
            origin = Path(self.cohort[str(dest)])
            if origin in seen:
                continue
            if (not origin.is_relative_to(self.scope.root)
                    or not any(p.parent == origin.parent and dest.with_name(p.name) in delivered for p in seen)):
                return
            try:
                budget -= origin.stat(follow_symlinks=False).st_size
            except OSError:
                return  # A disappearing input is no longer a safe candidate.
            if budget < 0:
                return
            yield gap, origin.relative_to(self.scope.root).as_posix()

    def announce_changes(self, changes, next_receipt):
        """Offer revalidation only for announced, previously written files."""
        if not self.commands or any(c["status"] != "changed" for c in changes):
            return False
        self.review = {Path(self.scope.key(c["path"])): c["current"] for c in changes}
        self.review_from = next_receipt
        self.requested_fixes.pop(("commands", ""), None)
        return True

    def requested_check(self, argv, cwd):
        return argv in self.commands and Path(self.scope.key(cwd or ".")) == self.scope.root

    async def before_check(self, executor, arguments):
        argv = direct_arguments(arguments.get("cmd") or "")
        if self.requested_check(argv, arguments.get("cwd")):
            state = await asyncio.to_thread(executor.batch_versions, self.scope.batch[1]) if self.scope.batch else None
            # Only the exact versions announced to the model may be accepted on recheck.
            paths = self.revisions if self.generator_ran else self.review
            versions = {}
            if paths:
                captured = state if state is not None else await asyncio.to_thread(
                    executor.capture_revisions, list(map(str, paths)))
                versions = {self.scope.key(p): v for p, v in captured.items() if Path(p) in paths}
            return argv, state, versions

    def checked(self, call_id, inputs):
        argv, state, versions = inputs
        self.tested[argv] = _CheckedInputs(call_id, state, versions)
        if self.review and all(versions.get(str(p)) == v for p, v in self.review.items()):
            # Delivery evidence only. The executor's read grants remain unchanged.
            self.revisions.update(self.review)
            self.review.clear()

    async def command_gaps(self, executor, context, refs, affects_workspace):
        """Only a direct run after the last observed change to the project counts."""
        observed = {}
        versions = {}
        work = set()
        diagnostics = {}
        changed_at = process_at = -1
        for index, item in enumerate(context.records):
            if item.request_ref not in refs:
                continue
            if item.status == "success" and item.output_revision and item.path:
                target = item.dest if item.tool == "copy" else item.resolved_read or item.path
                key = self.scope.key(target)
                if key in versions and versions[key] != item.output_revision:
                    changed_at = index
                versions[key] = item.output_revision
                if item.tool in FILE_WRITES:
                    work.add((key, item.output_revision))
            if item.tool == "bash" and item.status != "skipped":
                argv = direct_arguments(item.cmd or "")
                if not argv and item.payload_clipped:
                    argv = next((args for args, cmd in self.commands.items() if item.matches_shell(cmd)), ())
                if self.requested_check(argv, item.path):
                    if self.review_from and int(item.evidence_ref.removeprefix("receipt:")) < self.review_from:
                        continue
                    observed[argv] = (index, item)
                    tested = self.tested.get(argv)
                    if tested and tested.command_id == item.id:
                        # A later read of the exact pre-test version is not a new edit.
                        for path, revision in tested.versions.items():
                            if versions.get(path, revision) != revision:
                                changed_at = index
                            versions[path] = revision
                    if item.exit_code and not item.denied:
                        work.add(("failed", argv, item.exit_code))
                    continue
            # A project investigation can yield new evidence before the first test.
            # Compare stored output content, not command IDs or progress messages.
            if (item.status == "success" and item.stdout and (item.tool in ("read", "grep", "glob", "list_files")
                    or (item.tool in ("python", "bash") and (self.scope.guides or self.scope.batch)))):
                if output := context.output_index.get(item.output_refs.get("stdout")):
                    diagnostics[output] = item.evidence_ref
            # A failing generator can already have changed files. Keep denials
            # until superseded, but never carry earlier success across a change.
            if affects_workspace(item.tool) and (item.status == "success" or
                                                 (item.exit_code is not None and not item.denied)):
                if item.tool in ("python", "bash"):
                    process_at = index
                else:
                    changed_at = index
        missing = {}
        denied = False
        compare = {}
        for argv, cmd in sorted(self.commands.items()):
            position, result = observed.get(argv, (-1, None))
            if result and (result.status != "success" or result.exit_code != 0):
                missing[argv] = f"{cmd} ({result.evidence_ref}, exit_code={result.exit_code})"
                denied |= result.exit_code == 126 and result.denied is not False
            elif not result or position < changed_at:
                missing[argv] = cmd
            elif position < process_at:
                missing[argv] = cmd
                tested = self.tested.get(argv)
                if tested and tested.command_id == result.id and tested.batch is not None:
                    compare[argv] = tested.batch
        if compare:
            current = await asyncio.to_thread(executor.batch_versions, self.scope.batch[1])
            for argv, before in compare.items():
                if current == before:
                    del missing[argv]
        key = ("commands", "")
        gaps = list(missing.values())
        self.gaps = frozenset(missing)
        if work - self.check_evidence or (key in self.requested_fixes and self.gaps < self.requested_fixes[key][0]):
            self.used_diagnostic = False
            self.requested_fixes.pop(key, None)
            self.check_evidence.update(diagnostics)
        elif key in self.requested_fixes and not self.used_diagnostic and missing and not denied:
            # A discovery may precede the first stall. Point to its actual receipt
            # once, until a new file version or test failure advances the work.
            ref = next((diagnostics[k] for k in reversed(diagnostics) if k not in self.check_evidence), None)
            if ref:
                self.used_diagnostic = True
                self.requested_fixes.pop(key)
                gaps.append(f"已有调查结果 {ref}，仍缺实际操作或验收，请从这里继续")
        self.check_evidence.update(work)
        return gaps, denied

    def reply_gap(self, answer):
        requirement = self.scope.reply
        count = len(self.cohort) if self.cohort is not None else None
        value = (answer or "").strip()
        if not requirement.accepts(value, count):
            if requirement.number_kind:
                # Removing an ambiguity advances a repair once. Never select
                # a candidate number or rewrite the model's own transcript.
                single = len(re.findall(r"[0-9]+(?:\.[0-9]+)?", value)) == 1
                self.gaps = frozenset(("format",) if single else ("format", "count"))
                return (f"只答{requirement.description}。需要单个{requirement.number_kind}，使用阿拉伯数字，"
                        "不带单位、标签或解释。只修正答复，不要重放已完成的操作。")
            return f"只回复{requirement.description}。不要附带解释，也不要重放已完成的操作。"
        # A unit-bearing cell cannot be the exact answer to a digits-only request.
        if self.cell is not None and requirement.accepts(self.cell, count) and self.cell != value:
            return f"答复与已核对表格中指定编号的字段不符。只回复{requirement.description}，不要重复修改文件。"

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
        if (self.commands and self.revisions and not result.denied
                and (name == "python" or (name == "bash" and not self.requested_check(
                    direct_arguments(arguments.get("cmd") or ""), arguments.get("cwd"))))):
            self.generator_ran = True
        if not result.success:
            return
        if result.revision and result.path:
            path = Path(result.path)
            if path in self.revisions and self.revisions[path] != result.revision:
                self.review.pop(path, None)
                self.requested_fixes.pop(("versions", "changed"), None)
        if name in ("read", "check") and self.revisions and result.revision:
            # A generator may have deliberately transformed a file. A fresh
            # full read or a passing check witnesses the new version.
            path = Path(result.path)
            if path in self.revisions:
                self.revisions[path] = result.revision
                if path in self.recent:
                    self.recent[path] = result.revision
        elif name in FILE_WRITES and (result.revision or builds):
            path = Path(result.path)  # The executor returns the absolute destination, including for copy.
            if result.created and self.scope.output_folder and not path.is_relative_to(self.scope.output_folder):
                self.scope.created.add(path)
            self.recent[path] = result.revision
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
                # A generator can invalidate an earlier run. The replacement
                # version must be the one tested and delivered.
                self.revisions[path] = self.verified_scripts[path] = self.scripts.pop(path)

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
