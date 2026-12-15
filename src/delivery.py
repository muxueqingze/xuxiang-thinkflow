"""Output receipts, package builds and runnable artifact checks for a single agent run."""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from .changes import MISSING_REVISION
from .context_budget import clip_excerpt
from .delivery_scope import CheckedInputs
from .executor import ExecutionResult
from .parser import FILE_WRITES
from .process_receipts import (SCRIPT_RUNNERS, direct_arguments, evidence_key, executed_script,
                               process_role, project_test, shell_facts)
from .recall import RECALL_PAGE_CHARS
from .reply_contract import promises_edit, reported_tests, value_gap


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
    # Compare ledger paths in the executor's spelling. Resolving the root alone
    # expands Windows short names and silently drops every changed file.
    root = Path(os.path.abspath(cwd))
    physical_root = root.resolve()
    projects = set()
    affected = {parent for parent in failed if any(path.is_relative_to(parent) for path in changed_paths)}
    for path in changed_paths | affected:
        if not path.is_relative_to(root):
            continue
        directory = path if path.is_dir() else path.parent
        while directory.is_relative_to(root):
            manifest = directory / "package.json"
            if manifest.is_file() and manifest.resolve().is_relative_to(physical_root):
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


def _batch_key(state):
    return evidence_key(sorted(state.items())) if state is not None else ""


def _inspection(context, item, processes=False):
    if (item.status == "success" and item.stdout and (item.tool in ("read", "grep", "glob", "list_files")
            or (processes and item.tool in ("python", "bash")))):
        return context.output_index.get(item.output_refs.get("stdout"))


def _test_area(root, workspace):
    # A conventional test directory checks its containing project. Keep
    # actual working directories distinct for invocation identity.
    if root != workspace and root.name.casefold() in {"test", "tests", "e2e"}:
        return root.parent
    return root


def _project_matches(roots, paths, workspace, *, first=False):
    """Join canonical paths to test roots by whole components, including nested packages."""
    if not roots:
        return

    def parts(path):
        return tuple(os.path.normcase(str(path)).rstrip(os.sep).split(os.sep))

    projects = defaultdict(list)
    for root in roots:
        projects[parts(_test_area(root, workspace))].append(root)
    depths = sorted({len(key) for key in projects})
    for index, path in enumerate(paths):
        names = parts(path)
        for depth in depths:
            if depth > len(names):
                break
            if group := projects.get(names[:depth]):
                for root in group:
                    yield root, index, path
                if first:
                    del projects[names[:depth]]
                    if not projects:
                        return


@dataclass
class _CheckHistory:
    """Positions in one receipt window, shared by verification and eviction."""
    latest: dict[tuple, int] = field(default_factory=dict)
    change: tuple[int, ...] = ()
    process: int = -1
    work: set = field(default_factory=set)
    diagnostics: dict[str, str] = field(default_factory=dict)

    def pins(self, records):
        if not self.latest:
            return set()
        positions = set(self.latest.values())
        earliest = min(positions)
        if self.change and self.change[-1] > earliest:
            positions.update(self.change)
        if self.process > earliest:
            positions.add(self.process)
        return {records[i].id for i in positions}


class DeliveryChecks:
    def __init__(self, scope):
        self.scope = scope
        self.revisions = scope.revisions
        self.recent: dict[Path, str] = {}
        self.required: set[str] = set()
        self.review = scope.review
        self.check_evidence = set()
        self.recalled_versions = None
        self.unconfirmed_check = None
        self.used_diagnostic = False
        self.cohort: dict[str, str] | None = None
        self.supplied: set[str] = set()
        self.requested_fixes = {}
        self.diagnosed = set()
        self.batch = None
        self.gaps = frozenset()
        self.gap_kind = ""
        self.pending_text: list[str] = []
        self.prompted_scripts: dict[Path, str] = {}
        self.response_effects: set[str] = set()
        self.prompted_without_progress = False
        self.value_issue = None

    @property
    def commands(self):
        return self.scope.commands

    @property
    def verify_files(self):
        return bool(self.revisions or self.scope.frozen or self.required or self.batch or self.cohort)

    async def prepare(self, executor, workspace, emit, *, read):
        """Resolve user-selected guides locally at admission, without granting read coverage."""
        scope = self.scope
        if read:
            for path in sorted(scope.guides | workspace.keys()):
                try:
                    _, text, revision = await asyncio.to_thread(executor.inspect_text, path)
                except (OSError, ValueError) as exc:
                    emit("delivery_guide", source=path, status="unavailable", reason=type(exc).__name__)
                    continue
                limit = workspace.get(path)
                if limit and len(text) > limit and path not in scope.guides:
                    text = text[:limit].rpartition("\n")[0]
                count = scope.observe_guide(path, text, revision=revision)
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

    def _value_observer(self, records, answer):
        """Use the verified output bytes without another read or a new edit grant."""
        reply = self.scope.reply
        if not reply or not reply.request or len(self.revisions) != 1 or not answer:
            return
        answer = answer.strip()
        if not reply.accepts(answer, None):
            return
        path, revision = next(iter(self.revisions.items()))
        target = self.scope.key(str(path))
        edit = next((r for r in reversed(records) if r.tool in FILE_WRITES and r.status == "success"
                     and self.scope.key(r.dest if r.tool == "copy" else r.path) == target), None)
        if not edit or edit.tool not in ("edit", "write") or edit.output_revision != revision or edit.payload_clipped:
            return

        def observe(verified_path, data):
            if verified_path == target:
                self.value_issue = value_gap(reply, answer, path, edit, data)
        return observe

    async def changed_outputs(self, executor, records, *, prerequisites, answer):
        """Report missing artifacts before project checks. Digest only the completed set."""
        if not prerequisites:
            # Only newly created files outside an explicit final-only folder
            # may be transient. Never delete a file or infer ownership from its name.
            extras = {self.scope.key(str(p)): MISSING_REVISION for p in self.scope.created
                      if self.scope.output_folder and not p.is_relative_to(self.scope.output_folder)
                      and self.scope.key(str(p)) not in self.required}
            self.value_issue = None
            changes = await executor.changed_outputs({**self.revisions, **extras, **self.scope.frozen},
                                                      sorted(self.required.union(self.cohort or ())),
                                                      verified=self._value_observer(records, answer))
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

    def accept_repair(self, index, context, history):
        """A repeated repair needs fewer gaps or new work relevant to the report."""
        key = (index, self.gap_kind)
        report = ((index == "reply" and self.scope.report_requested and self.revisions)
                  or (index == "test_claim" and self.scope.tests_requested))
        if report or index == "test_claim":
            key += (self.version_key(),)
        previous = self.requested_fixes.get(key)
        if previous and not self.gaps < previous[0]:
            if not report or not self._new_diagnostic(context, history, previous[1], key in self.diagnosed):
                return False
            self.diagnosed.add(key)
        self.requested_fixes[key] = (self.gaps, context.next_receipt_ref)
        return True

    def _new_diagnostic(self, context, history, start, repeated):
        # Further investigation needs a new source and new contents, or the
        # new version of a file whose edit just conflicted. Keep earlier reads
        # across a resume, but only recent observations can advance the work.
        refs = set(history.assignment_refs)
        seen, sources, conflicts = set(), set(), set()
        for item in context.records:
            if item.request_ref not in refs:
                continue
            recent = int(item.evidence_ref[8:]) >= start
            if recent and item.tool == "edit" and item.status == "conflict":
                conflicts.add(self.scope.key(item.path))
            if output := _inspection(context, item):
                fresh = not self.revisions and not repeated
                if item.tool == "read" and (name := item.resolved_read or item.path):
                    source = self.scope.key(name)
                    fresh = (not self.revisions and (not repeated or source not in sources)
                             or item.output_revision and source in conflicts)
                    sources.add(source)
                if recent and fresh and output not in seen:
                    return True
                seen.add(output)
            if (not repeated and recent and item.tool in ("python", "bash") and not item.denied
                    and item.exit_code is not None and (item.stdout or item.stderr)):
                return True
        return False

    def version_key(self, versions=None):
        # Ledger paths were made absolute at admission. Resolving all of them
        # again on every comparison is expensive on case-preserving mounts.
        items = (self.revisions if versions is None else versions).items()
        pairs = [(os.path.normcase(str(p)), v) for p, v in items if v]
        return evidence_key(sorted(pairs)) if pairs else ""

    def possible_renames(self, cmd=None):
        if not self.scope.created or self.scope.batch or not (self.commands or self.scope.tests_requested):
            return {}
        if cmd and process_role(direct_arguments(cmd)) == "probe":
            return {}
        return {p: self.revisions[p] for p in self.scope.created if p in self.revisions
                and p.is_relative_to(self.scope.root) and self.revisions[p] != MISSING_REVISION
                and self.review.get(p) != MISSING_REVISION}

    def observe_renames(self, moves, next_receipt, *, builds, scripts):
        # Track both endpoints, without publishing a read grant or accepting
        # the original's absence before a successful project verification.
        for source, name in moves.items():
            target = self.scope.output_path(name)
            if target in self.revisions or self.scope.conflict(name):
                continue
            self._record_output(target, self.revisions[source], builds, scripts)
            self.scope.created.add(target)
            self.review[source] = MISSING_REVISION
            self.scope.review_from = next_receipt

    def note_present(self, path):
        # Even identical bytes seen again invalidate the earlier move.
        if self.review.get(path) == MISSING_REVISION:
            del self.review[path]

    def _confirm_layout(self, versions, records, history):
        """Commit a tested refactor while its copy and retirement receipts still exist."""
        if self.scope.batch:
            return
        tested = {self.scope.output_path(k): v for k, v in versions.items()}
        sources = {p for p, v in tested.items() if v == MISSING_REVISION and self.revisions.get(p) != v}
        if not sources or tested != self.revisions | dict.fromkeys(sources, MISSING_REVISION):
            return
        refs = set(history.assignment_refs)
        text = os.path.normcase("\n".join(history.original_text(ref) for ref in refs))
        protected = self.scope.direct.keys() | self.scope.frozen.keys() | self.required
        if any(self.scope.key(str(p)) in protected or os.path.normcase(p.name) in text for p in sources):
            return
        copied = {p for p in sources if self.review.get(p) != MISSING_REVISION}
        copies, retired = {}, set()
        for item in (records if copied else ()):
            if item.request_ref not in refs or item.status != "success":
                continue
            if item.tool in FILE_WRITES:
                target = Path(self.scope.key(item.dest if item.tool == "copy" else item.path))
                copies.pop(target, None)
                retired.discard(target)
                if item.tool in ("copy", "write"):
                    copies = {p: dest for p, dest in copies.items() if target != dest}
                if item.tool == "copy" and target in tested and target not in sources:
                    source = Path(self.scope.key(item.path))
                    if source in sources and item.output_revision == self.revisions[source]:
                        copies[source] = target
            elif item.tool == "bash" and item.exit_code == 0 and copies:
                args = direct_arguments(item.cmd or "")
                if args and args[0].lower() in (("del", "erase") if os.name == "nt" else ("rm", "unlink")):
                    base = Path(item.path or ".")
                    retired.update(p for name in args[1:] if (p := Path(self.scope.key(str(base / name)))) in copies)
        if copied <= retired and copied <= copies.keys():
            # The ordinary final byte check now also catches a reappearing source.
            self.revisions.update(tested)
            for p in sources:
                self.review.pop(p, None)
                self.scope.script_runs.pop(p, None)
                self.prompted_scripts.pop(p, None)

    def tested_version_gap(self):
        """A generator's bytes can pass and then be replaced by the original write."""
        if not self.commands or not self.scope.generator_ran:
            return
        current = {os.path.normcase(str(p)): v for p, v in self.revisions.items() if v}
        for argv, cmd in self.commands.items():
            checked = self.scope.tested.get(evidence_key(argv))
            if checked and {os.path.normcase(p): v for p, v in checked.versions.items() if v} != current:
                self.gap_kind = "tested"
                return f"当前交付文件与运行 {cmd} 时的版本不同，请在最终版本上验收。"

    def evidence_pages(self, records, refs, write_target, survey=(), diagnostic=None):
        """One page budget per version. Never replay actions."""
        if self.revisions == self.recalled_versions or not (self.revisions or survey or diagnostic):
            return
        supplied = set()
        for record in reversed(records):
            if record.request_ref not in refs:
                continue
            if record.tool == "recall" and record.status == "success":
                supplied.add(record.ref)
                continue
            if diagnostic is not None:
                if record is not diagnostic:
                    continue
                # A warning on one pipe must not hide a failure on the other.
                # Spend the shorter tail first, sharing a single page.
                streams = sorted((record.output_sizes[k], ref) for k, ref in record.output_refs.items()
                                 if k in ("stdout", "stderr") and record.output_sizes.get(k) and ref not in supplied)
                pages, left = [], RECALL_PAGE_CHARS
                for i, (size, ref) in enumerate(streams):
                    count = min(size, left // (len(streams) - i))
                    pages.append((ref, size - count, count))
                    left -= count
            elif record.status == "success" and ((self.revisions and write_target(record.tool))
                    or (record.tool == "read" and record.id in survey
                        and (record.output_revision or record.output_refs.get("stdout")))):
                ref = record.request_ref + ":receipts"
                pages = [] if ref in supplied else [(ref, 0, RECALL_PAGE_CHARS)]
            else:
                continue
            self.recalled_versions = self.revisions.copy()
            return pages

    @staticmethod
    def latest_plan(records, refs):
        return next((r.id for r in reversed(records) if r.tool == "update_plan"
                     and r.request_ref in refs and r.status == "success"), None)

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
        if not self.commands and not (self.scope.tests_requested and self.scope.generator_ran):
            return False
        updates = {}
        for change in changes:
            path = self.scope.output_path(self.scope.key(change["path"]))
            if change["status"] == "changed":
                updates[path] = change["current"]
            elif change["status"] != "missing" or self.review.get(path) != MISSING_REVISION:
                return False
        if not updates:
            return False
        self.review.update(updates)
        self.scope.review_from = next_receipt
        self.requested_fixes.pop(("commands", ""), None)
        return True

    def requested_check(self, argv, cwd):
        return argv in self.commands and Path(self.scope.key(cwd or ".")) == self.scope.root

    async def before_check(self, executor, arguments):
        argv = direct_arguments(arguments.get("cmd") or "")
        requested = self.requested_check(argv, arguments.get("cwd"))
        test = self.revisions and process_role(argv) in ("test", "unittest", "discovery")
        if not requested and not test:
            return
        state = None
        if requested and self.scope.batch:
            state = await asyncio.to_thread(executor.batch_versions, self.scope.batch[1])
        root = Path(self.scope.key(arguments.get("cwd") or ".")) if test else None
        outputs = self.revisions
        if root is not None and root != self.scope.root:
            area = _test_area(root, self.scope.root)
            outputs = {p: v for p, v in outputs.items() if p.is_relative_to(area)}
            if not outputs:
                return
        # A later read may arrive after the original write has aged out.
        paths = outputs if self.scope.generator_ran else self.review.keys() & outputs.keys()
        versions = {str(p): v for p, v in outputs.items() if p not in paths}
        if paths:
            captured = state if state is not None else await asyncio.to_thread(
                executor.capture_revisions, list(map(str, paths)))
            for p, revision in captured.items():
                if (path := self.scope.output_path(p)) in paths:
                    if revision != MISSING_REVISION:
                        self.note_present(path)
                    versions[str(path)] = revision
        return argv, evidence_key(argv) if requested else "", _batch_key(state), versions, root

    def checked(self, call_id, inputs, result, records, history):
        argv, key, state, versions, root = inputs
        if key:
            self.scope.tested[key] = CheckedInputs(call_id, state, versions)
        role = process_role(argv, result)
        complete = ((key and role not in ("empty", "probe"))
                    or (root == self.scope.root and project_test(argv, role)))
        if complete and self.review:
            reviewed = {p: v for p, v in self.review.items() if v != MISSING_REVISION}
            actual = {self.scope.output_path(k): r for k, r in versions.items()}
            if reviewed.items() <= actual.items():
                # Delivery evidence only. The executor's read grants remain unchanged.
                self.revisions.update(reviewed)
                for path in reviewed:
                    self.review.pop(path)
        if complete and MISSING_REVISION in versions.values():
            self._confirm_layout(versions, records, history)
        return self.version_key(versions) if root else ""

    def check_history(self, context, refs, affects_workspace):
        history = _CheckHistory()
        versions = {}
        for index, item in enumerate(context.records):
            if item.request_ref not in refs:
                continue
            if item.status == "success" and item.output_revision and item.path:
                target = item.dest if item.tool == "copy" else item.resolved_read or item.path
                key = self.scope.key(target)
                if key in versions and versions[key][0] != item.output_revision:
                    # A change seen only by reads needs both sides of the comparison.
                    history.change = (versions[key][1], index)
                versions[key] = (item.output_revision, index)
                if item.tool in FILE_WRITES:
                    history.work.add((key, item.output_revision))
            if item.tool == "bash" and item.status != "skipped":
                argv = direct_arguments(item.cmd or "")
                if not argv and item.payload_clipped:
                    argv = next((args for args, cmd in self.commands.items() if item.matches_shell(cmd)), ())
                if self.requested_check(argv, item.path):
                    if self.scope.review_from and int(item.evidence_ref.removeprefix("receipt:")) < self.scope.review_from:
                        continue
                    history.latest[argv] = index
                    tested = self.scope.tested.get(evidence_key(argv))
                    if tested and tested.command_id == item.id:
                        # A later read of the exact pre-test version is not a new edit.
                        for original, revision in tested.versions.items():
                            path = os.path.normcase(original)
                            if path in versions and versions[path][0] != revision:
                                history.change = (versions[path][1], index)
                            versions[path] = (revision, index)
                    if item.exit_code and not item.denied:
                        history.work.add(("failed", argv, item.exit_code))
                    continue
            # A project investigation can yield new evidence before the first test.
            # Compare stored output content, not command IDs or progress messages.
            if output := _inspection(context, item, self.scope.guides or self.scope.batch):
                history.diagnostics[output] = item.evidence_ref
            # A failing generator can already have changed files. Keep denials
            # until superseded, but never carry earlier success across a change.
            if affects_workspace(item.tool) and (item.status == "success" or
                                                 (item.exit_code is not None and not item.denied)):
                if item.tool in ("python", "bash"):
                    history.process = index
                else:
                    history.change = (index,)
        return history

    async def command_gaps(self, executor, context, refs, affects_workspace):
        """Only a direct run after the last observed change to the project counts."""
        history = self.check_history(context, refs, affects_workspace)
        missing = {}
        denied = False
        compare = {}
        for argv, cmd in sorted(self.commands.items()):
            position = history.latest.get(argv, -1)
            result = context.records[position] if position >= 0 else None
            if result and (result.status != "success" or result.exit_code != 0):
                missing[argv] = f"{cmd} ({result.evidence_ref}, exit_code={result.exit_code})"
                denied |= result.exit_code == 126 and result.denied is not False
            elif not result or (history.change and position < history.change[-1]):
                missing[argv] = cmd
            elif position < history.process:
                missing[argv] = cmd
                tested = self.scope.tested.get(evidence_key(argv))
                if tested and tested.command_id == result.id and tested.batch and self.scope.batch:
                    compare[argv] = tested.batch
        if compare:
            current = _batch_key(await asyncio.to_thread(executor.batch_versions, self.scope.batch[1]))
            for argv, before in compare.items():
                if current == before:
                    del missing[argv]
        key = ("commands", "")
        work, diagnostics = history.work, history.diagnostics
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

    def retained_ids(self, context, history, affects_workspace):
        """The plan owner and current verification witnesses outlive long read batches."""
        refs = set(history.assignment_refs)
        pins = set()
        if plan := self.latest_plan(context.records, refs):
            pins.add(plan)
        if self.commands:
            pins.update(self.check_history(context, refs, affects_workspace).pins(context.records))
        if self.revisions or self.scope.tests_requested:
            suites, failures = self._test_evidence(context.records, refs)
            pins.update(r.id for pair in suites.values() for r in pair if r)
            pins.update(r.id for root in suites for r in failures.get(root, ()))
        if self.scope.script_runs:
            pins.update(self.denied_scripts(context.records, refs, self.scope.script_runs, self.scope.root).values())
        return pins

    def _test_evidence(self, records, refs):
        """Keep current test results, subsequent edits and unresolved targeted failures."""
        suites, changed, runs = {}, [], {}
        seen, discovered, failures = set(), set(), defaultdict(list)
        for item in reversed(records):
            if item.request_ref not in refs or item.status == "skipped":
                continue
            if item.tool in FILE_WRITES:
                if item.status == "success":
                    changed.append(item)
                continue
            if item.tool != "bash" and item.exit_code is None:
                continue
            facts = shell_facts(item) if item.tool == "bash" else {}
            role = facts.get("role", "other")
            if role == "probe":
                continue
            root = Path(self.scope.key(item.path)) if item.path else self.scope.root
            if role in ("other", "inline"):
                if self.scope.tests_requested and not item.denied and item.exit_code is not None:
                    runs.setdefault(root, (item, len(changed)))
                continue
            if root in discovered and role in ("unittest", "discovery"):
                continue
            if role == "discovery" and item.status == "success":
                discovered.add(root)
            # A targeted rerun supersedes only that invocation. A passing
            # unittest discovery also settles older selections in its folder.
            identity = root, facts["key"]
            if identity in seen:
                continue
            seen.add(identity)
            if root in suites and item.status == "failed":
                failures[root].append(item)
            suites.setdefault(root, (item, len(changed)))
        workspace = self.scope.root
        if runs:
            # Custom checks can cover a project without a recognized runner.
            # They never displace a real suite or mask a different project's failure.
            covered = {_test_area(root, workspace) for root in suites}
            suites.update((root, pair) for root, pair in runs.items() if _test_area(root, workspace) not in covered)
        if self.revisions and suites:
            matched = {root for root, _, _ in _project_matches(suites, self.revisions, workspace, first=True)}
            suites = {root: pair for root, pair in suites.items() if root in matched}
        # Each write is normalized at most once, even with many test roots.
        pending = {root for root, (_, count) in suites.items() if count}
        paths = (Path(self.scope.key(r.dest if r.tool == "copy" else r.path)) for r in changed)
        latest = {root: index for root, index, _ in _project_matches(pending, paths, workspace, first=True)}
        for root, (item, count) in suites.items():
            index = latest.get(root, count)
            suites[root] = (item, changed[index] if index < count else None)
        return suites, failures

    def _suite_versions(self, suites):
        """Partition current versions once, preserving overlapping project roots."""
        groups = defaultdict(dict)
        if self.scope.root in suites:
            groups[self.scope.root] = self.revisions
        roots = suites.keys() - {self.scope.root}
        for root, _, path in _project_matches(roots, self.revisions, self.scope.root):
            groups[root][path] = self.revisions[path]
        return groups

    async def test_claim_gap(self, answer, records, history, executor):
        """Check the reported outcome against the run the model chose. Never launch it."""
        self.unconfirmed_check = None
        claim = reported_tests(answer)
        if claim in ("latest", "all") or (self.scope.tests_requested and claim != "unrun"):
            if gap := await self._check_claim(claim, records, history, executor):
                return gap
        if (self.scope.tests_requested and self.revisions and (not self.scope.reply or self.scope.report_requested)
                and promises_edit(answer)):
            return "答复仍在预告修改。请按原请求完成剩余工作并核对最终版本，或说明实际停点。"

    async def _check_claim(self, claim, records, history, executor):
        refs = set(history.assignment_refs)
        suites, failures = self._test_evidence(records, refs)
        if not suites:
            if self.scope.tests_requested:
                return "本次交付没有运行测试的回执。请核实或说明未运行。"
            return
        discovery = set()
        versions = self._suite_versions(suites)
        for root, (item, later) in suites.items():
            facts = shell_facts(item) if item.tool == "bash" else {}
            role = facts.get("role")
            # A full unittest discovery descends into packages. A targeted
            # module run, an unrelated sibling or a plain folder cannot do so.
            if later and discovery and not item.denied and role == "discovery":
                parent = next((p for p in root.parents if p in discovery), None)
                if parent:
                    chain = [str(p / "__init__.py") for p in (root, *root.parents)
                             if p != parent and p.is_relative_to(parent)]
                    if not await executor.changed_outputs({}, chain):
                        continue
            if later:
                return (f"最后的执行回执 {item.evidence_ref} 早于修改 {later.evidence_ref}。"
                        "请在当前版本上运行测试，或说明修改后未复验。")
            failed = item.status != "success" or item.exit_code != 0
            if (self.scope.tests_requested and (item.tool == "python" or role == "inline"
                    or (item.tool == "bash" and not facts))
                    and not (item.tool == "bash" and any(item.matches_shell(cmd) for cmd in self.commands.values()))):
                self.unconfirmed_check = item
                return (f"{item.evidence_ref} 只确认了临时脚本或复合命令的执行，无法核实项目测试。"
                        "请直接运行项目测试，或说明未运行及实际验证范围。")
            if role == "empty":
                return f"测试回执 {item.evidence_ref} 显示 0 个测试。请核对测试入口或说明未发现用例。"
            if item.exit_code is None or item.denied or (failed and claim != "failed"):
                if not item.denied and item.exit_code is not None:
                    self.unconfirmed_check = item
                return f"测试回执 {item.evidence_ref} 为 {item.status}，exit_code={item.exit_code}。请如实报告结果。"
            if item.tested_outputs and item.tested_outputs != self.version_key(versions[root]):
                return f"测试回执 {item.evidence_ref} 早于项目的最后改动。请核对最终版本或说明实际验证范围。"
            if claim != "all":
                return
            if previous := failures.get(root):
                return f"同一目录的另一项测试 {previous[0].evidence_ref} 仍有失败记录。请复验或说明通过范围。"
            if item.tested_outputs and role == "discovery":
                discovery.add(root)

    def reply_gap(self, answer):
        requirement = self.scope.reply
        count = len(self.cohort) if self.cohort is not None else None
        value = (answer or "").strip()
        if requirement.sections:
            self.gaps = requirement.missing_sections(value)
            if self.gaps:
                return "交付说明还缺" + "、".join(sorted(self.gaps)) + "。先完成剩余工作，再依据最新回执答复。"
            return
        if not requirement.accepts(value, count):
            if requirement.number_kind:
                # Removing an ambiguity advances a repair once. Never select
                # a candidate number or rewrite the model's own transcript.
                single = len(re.findall(r"[0-9]+(?:\.[0-9]+)?", value)) == 1
                self.gaps = frozenset(("format",) if single else ("format", "count"))
                return (f"只答{requirement.description}。需要单个{requirement.number_kind}，使用阿拉伯数字，"
                        "不带单位、标签或解释。只修正答复，不要重放已完成的操作。")
            return f"只回复{requirement.description}。不要附带解释，也不要重放已完成的操作。"
        if self.value_issue:
            self.gap_kind = "value"
            return self.value_issue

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

    def observe(self, name: str, arguments: dict, result: ExecutionResult, *, builds: bool, scripts: bool):
        if (self.revisions and not result.denied
                and (name == "python" or (name == "bash" and not self.requested_check(
                    direct_arguments(arguments.get("cmd") or ""), arguments.get("cwd"))))):
            self.scope.generator_ran = True
        if not result.success:
            return
        if not result.path or (name not in ("read", "check") and name not in FILE_WRITES):
            return
        path = self.scope.output_path(result.path)
        self.note_present(path)
        if not (result.revision or (builds and name in FILE_WRITES)):
            return
        if path in self.revisions and self.revisions[path] != result.revision:
            self.review.pop(path, None)
            self.requested_fixes.pop(("versions", "changed"), None)
        if name in ("read", "check"):
            # A generator may have deliberately transformed a file. A fresh
            # full read or a passing check witnesses the new version.
            if path in self.revisions:
                self.revisions[path] = result.revision
                if path in self.recent:
                    self.recent[path] = result.revision
        elif name in FILE_WRITES:
            # The write receipt itself invalidates every earlier named check.
            # Keep the receipts, not a growing diff against their old inputs.
            if result.created and result.revision and (
                    self.scope.output_folder or not self.scope.batch and (self.commands or self.scope.tests_requested)):
                self.scope.created.add(path)
            self.recent[path] = result.revision
            self._record_output(path, result.revision, builds, scripts and name != "mkdir")

    def _record_output(self, path, revision, builds, scripts):
        self.scope.tested.clear()
        if self.revisions.get(path) != revision:
            self.revisions[path] = revision
            if builds:
                self.scope.builds[path] = "pending"
        if scripts and path.suffix.lower() in SCRIPT_RUNNERS:
            if self.scope.script_runs.get(path):
                self.prompted_scripts.pop(path, None)
            self.scope.script_runs[path] = ""

    def pending_projects(self, cwd):
        """Keep the unstarted tail if steering arrives between two packages."""
        builds = self.scope.builds
        pending = {p for p, status in builds.items() if status == "pending"}
        projects = package_projects(cwd, pending, failed=builds.keys() - pending)
        for path in pending:
            del builds[path]
        builds.update(dict.fromkeys(projects, "pending"))
        return projects

    async def before_script(self, executor, arguments):
        """A direct run witnesses the script that entered the process, not a later rewrite."""
        base = Path(executor.cwd) / arguments.get("cwd", "")
        script = executed_script(arguments["cmd"], base)
        if script and (path := self.scope.output_path(script)) in self.scope.script_runs:
            versions = await asyncio.to_thread(executor.capture_revisions, [str(path)])
            if revision := versions.get(str(path)):
                return path, revision

    def pending_scripts(self, executor):
        runs = self.scope.script_runs
        current = executor.capture_revisions(map(str, runs))
        return {p: current.get(str(p), "") for p, tested in runs.items()
                if not tested or current.get(str(p)) != tested}

    def denied_scripts(self, records, refs, scripts, cwd):
        refused = {}
        for r in records:
            if r.denied and r.tool == "bash" and r.request_ref in refs:
                base = Path(cwd) / (r.path or "")
                path = executed_script(r.cmd or "", base, recorded=r.shell.get("script"))
                if path and (key := self.scope.output_path(path)) in scripts:
                    refused[key] = r.id
        return refused

    @staticmethod
    def script_feedback(scripts) -> str:
        python = "python" if os.name == "nt" else "python3"
        paths = "\n".join(f"- {path}" for path in scripts)
        return ("[THINKFLOW DELIVERY VERIFY REQUIRED — 可运行脚本等待验证]\n"
                f"{paths}\n请核对脚本当前版本。用 bash 工具逐个直接运行以上文件，例如 {python} \"脚本路径\" 或 node \"脚本路径\"。"
                "每次调用只运行一个脚本。失败后根据回执修复并重新运行。")
