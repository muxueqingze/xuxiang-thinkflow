"""Extract explicit, locally checkable requirements from the user's assignment.

Only user turns can start or finish a stage. An explicitly selected guide
can postpone a write, never grant access. Ordinary model reads are data.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
import os
import re

from . import delivery_terms as language
from .process_receipts import direct_arguments
from .reply_contract import EXAMPLE, reply_for, reply_phrases


_RESUME = re.compile(r'(?:请)?(?:(?:继续)+|接着做|接着上次)|(?:please )?(?:continue|resume)(?:, .+)?', re.I)
_CANCEL = re.compile(r"^(?:请)?(?:取消|停止)(?:之前|原来|原先|上次|原任务|交付|写入)|^(?:cancel|stop) (?:the |this |previous )", re.I)
_SUMMARY = re.compile(r'汇总|总计|统计|交接|总结|\b(?:summary|totals?|report|handoff)\b', re.I)
_OUTPUT = re.compile(r'^(?:在|向|于)(?:项目)?(?:根目录)?$')
_REPORT = re.compile(r'^(?:记录|交接|汇总|统计|保存|写入)')
_SAME = re.compile(r'同名|\bsame (?:file ?)?names?\b', re.I)
_VERIFY = re.compile(r'(?:(?:请)?(?:务必)?(?:实际)?(?:运行|执行|用|确保|保证)|'
                     r'(?:please )?(?:actually )?(?:run|use|ensure))\s*'
                     r'`([^`\n]{1,512})`\s*(?:(?:进行)?(?:验收|验证)|通过|确认通过|to verify|to validate|passes)$', re.I)
_CANCEL_VERIFY = re.compile(r'(?:请)?(?:取消|停止|不用|不要)(?:再)?(?:运行|跑)?(?:验收|测试)|'
                            r'(?:cancel|skip|stop) (?:the )?(?:tests|verification)', re.I)
_STOP_ARTIFACTS = re.compile(
    r"^(?:请)?(?:先)?(?:(?:取消|停止|暂停|停下)(?:$|运行|执行|编译|构建|安装|测试|验收)|"
    r"(?:不要|别|不用|无需|不必)(?:再)?(?:运行|执行|跑|编译|构建|安装))|"
    r"^(?:please )?(?:(?:stop|cancel|pause)\b|do this instead$|"
    r"(?:do not|don't|skip|no) (?:run|build|install|test|execut))", re.I)
_ONLY_FOLDER = re.compile(r'(?:(?:最终|最后)?(?:只|仅)(?:交付|提交|保留)|(?:only deliver|deliver only) '
                          r'(?:files )?(?:in|under))\s*`?([\w./\\-]+)`?(?:\s+下.*)?', re.I)


def _split(text, punctuation):
    """A period or comma inside a literal command or filename is part of the value."""
    start = 0
    for mark in re.finditer(r'`[^`\n]*`|' + punctuation, text):
        if not mark[0].startswith('`'):
            yield text[start:mark.start()].strip()
            start = mark.end()
    yield text[start:].strip()


def _sentences(text, *, temporal_only=False):
    fence = ''
    for line in text.removeprefix('\ufeff').splitlines():
        line = line.strip()
        if line.startswith(('```', '~~~')):
            marker = line[:3]
            fence = '' if fence == marker else fence or marker
        elif not fence and not line.startswith('>'):
            if temporal_only and not language.temporal_marker(line):
                continue
            line = re.sub(r'^(?:[-*+] |\d+\. )', '', line)
            for part in _split(line, r'[。；！!]|;(?![^;]{0,72}\b(?:before|until) then\b)|'
                                     r'(?<!\.)\.(?=\s|$)|(?<=[?？])(?=\s|[一-鿿])'):
                if part and not part.endswith(('?', '？')):
                    yield part


def _clauses(sentences):
    for sentence in sentences:
        if sentence.startswith(('关于', '对于')):
            # Preserve the topic marker. "关于修改" is a reference, not a direct order.
            sentence = sentence[:2] + ' ' + sentence[2:].replace('，', ' ', 1).lstrip()
        for part in _split(sentence, r'，(?!再(?:动手|去|对|把)|任何人|以\w{1,10}为单位|用(?:阿拉伯数字|整数)|如果|若|假如|\w{0,6}(?:才|方可))'):
            if re.match(r'^(?:如果|若|假如|例如|比如|if\b|for example\b)', part, re.I):
                break
            yield part


def _paired(clause):
    return (_SAME.search(clause) and re.search(r'每|逐|所有|\b(?:each|every|all)\b', clause, re.I)
            and not EXAMPLE.search(clause))


@dataclass
class _Progress:
    phase: str = ""
    completed: set[str] = field(default_factory=set)
    announced: set[str] = field(default_factory=set)
    stages: dict[str, int] = field(default_factory=dict)

    @classmethod
    def restore(cls, state):
        if not isinstance(state, dict):
            raise ValueError("会话中的阶段记录损坏。")
        phase, completed = state.get("phase", ""), state.get("completed", [])
        if not isinstance(phase, str) or not isinstance(completed, list) or not all(isinstance(v, str) for v in completed):
            raise ValueError("会话中的阶段记录损坏。")
        return cls(phase, set(completed))

    def snapshot(self):
        state = {}
        if self.phase:
            state["phase"] = self.phase
        if self.completed:
            state["completed"] = sorted(self.completed)
        return state

    def record(self, claims):
        stages = {}
        transition = False
        for event, explicit in claims:
            if event.startswith("after "):
                self.announced.add(event)
                stages.pop(event[6:], None)
                self.stages.pop(event[6:], None)
                if event == "after " + self.phase:
                    self.phase = ""
                    self.stages.clear()
            else:
                transition |= explicit
                stages[event] = len(stages)
                self.completed.discard("after " + event)
                self.announced.discard("after " + event)
        if stages:
            self.stages = stages
            if transition or not self.phase:
                self.phase = next(iter(stages))

    def bind(self, conditions):
        # A user can announce completion before the named guide has been read.
        if self.announced:
            self.completed.update(self.announced.intersection(conditions))
        # "The crew is in the hall, so we're in rehearsal." Prefer the
        # declared project stage, even when the guide arrived after the report.
        if self.stages:
            for condition in conditions:
                name = condition.removeprefix("after ")
                if self.stages.get(name, -1) > self.stages.get(self.phase, -1):
                    self.phase = name

    def permits(self, conditions):
        return all(condition == self.phase or condition in self.completed for condition in conditions)


def _add_rule(rules, key, phase):
    terms = rules.setdefault(key, [])
    for condition in language.conditions(phase):
        if condition not in terms:
            terms.append(condition)


def _restore_rules(sources):
    """Keep old single-condition snapshots readable; multiple conditions are conjunctive."""
    if not isinstance(sources, dict):
        raise ValueError("会话中的交付约定损坏。")
    for rules in sources.values():
        if not isinstance(rules, dict):
            raise ValueError("会话中的交付约定损坏。")
        for path, terms in rules.items():
            if isinstance(terms, str):
                rules[path] = [terms]
            elif not isinstance(terms, list) or not terms or not all(isinstance(t, str) for t in terms):
                raise ValueError("会话中的交付约定损坏。")
    return sources


@dataclass(frozen=True)
class CheckedInputs:
    command_id: str
    batch: str
    versions: dict[str, str]

    @classmethod
    def restore(cls, data, outputs):
        if (not isinstance(data, dict) or not isinstance(data.get("id"), str)
                or not isinstance(data.get("batch"), str) or not isinstance(data.get("delta"), dict)
                or not all(isinstance(p, str) and (v is None or isinstance(v, str)) for p, v in data["delta"].items())):
            raise ValueError("会话中的验收记录损坏。")
        versions = {p: v for p, v in (outputs | data["delta"]).items() if v is not None}
        return cls(data["id"], data["batch"], versions)

    def snapshot(self, outputs):
        # Reuse the checkpoint's own output map. None means the file was
        # introduced later or had no readable baseline when the command ran.
        delta = {p: v for p, v in self.versions.items() if outputs.get(p) != v}
        delta.update(dict.fromkeys(outputs.keys() - self.versions.keys()))
        return {"id": self.command_id, "batch": self.batch, "delta": delta}


class DeliveryScope:
    def __init__(self, write_key, saved=None):
        self.key = write_key
        self.root = Path(write_key('.'))
        state = deepcopy(saved) if saved is not None else {}
        if not isinstance(state, dict):
            raise ValueError("会话中的交付记录损坏。")
        self.reserved = _restore_rules(state.get('rules', {}))
        self._index = None
        self.frozen = state.get('frozen', {})
        outputs = state.get('outputs', {})
        review = state.get("review", {})
        builds = state.get("builds", {})
        runs = state.get("script_runs", {})
        tested = state.get("tested", {})
        self.generator_ran = state.get("generator_ran", False)
        self.review_from = state.get("review_from", 0)
        created = state.get("created", [])
        projects = state.get("projects", {})
        self.active_project = state.get("active_project", "")
        if (not isinstance(self.active_project, str) or not isinstance(projects, dict)
                or not isinstance(tested, dict) or not isinstance(self.generator_ran, bool)
                or type(self.review_from) is not int or self.review_from < 0
                or not isinstance(created, list) or any(not isinstance(p, str) for p in created)
                or any(not isinstance(files, dict) or not all(isinstance(k, str) and isinstance(v, str)
                                                             for k, v in files.items())
                       for files in (outputs, self.frozen, review, builds, runs))
                or any(v not in ("pending", "failed", "blocked") for v in builds.values())):
            raise ValueError("会话中的交付记录损坏。")
        self._progress = {p: _Progress.restore(v) for p, v in projects.items()}
        self._progress[""] = _Progress.restore(state)
        if self.active_project not in self._progress:
            raise ValueError("会话中的当前项目缺少阶段记录。")
        self.revisions = {self.output_path(k): v for k, v in outputs.items() if self._inside(k)}
        self.review = {p: v for k, v in review.items() if (p := self.output_path(k)) in self.revisions}
        self.tested = {key: CheckedInputs.restore(data, outputs) for key, data in tested.items()}
        # A checkpoint carries obligations, never a command or permission to run it.
        self.script_runs = {p: v for k, v in runs.items() if (p := self.output_path(k)) in self.revisions}
        self.builds = {}
        if builds:
            affected = {p for output in self.revisions for p in (output, *output.parents)}
            self.builds = {p: v for k, v in builds.items()
                           if (p := self.output_path(k)) in affected and p.is_relative_to(self.root)}
        self.created = {self.output_path(k) for k in created if k in outputs and self._inside(k)}
        self.guides = {source for source in self.reserved if self._guide(source)}
        self._guide_versions = {}
        for guide in self.guides:
            self._progress.setdefault(self._project(guide), _Progress())
        self._clear_assignment()

    def output_path(self, absolute):
        # WindowsPath already provides case-insensitive identity while retaining
        # display spelling. POSIX hosts can mount case-preserving workspaces.
        return Path(absolute) if os.name == "nt" else Path(self.key(str(absolute)))

    def _clear_assignment(self):
        self.direct = {}
        self.creations = set()
        self.commands = {}
        self.tests_requested = False
        self.reply = None
        self.output_folder = None
        self.summary_requested = False
        self.batch = None

    @property
    def phase(self):
        return self._progress[self.active_project].phase

    @property
    def report_requested(self):
        return bool(self.reply and self.reply.sections)

    def _project(self, source):
        if source in self.guides and (path := Path(source).parent) != self.root:
            return str(path)
        return ""

    def _owner(self, source, path):
        if source == "user" and len(self._progress) > 1:
            for parent in Path(path).parents:
                if str(parent) in self._progress:
                    return self._progress[str(parent)]
        return self._progress[self._project(source)]

    def _replace_rules(self, source, rules):
        if rules or source in self.guides:
            self.reserved[source] = rules
        else:
            self.reserved.pop(source, None)
        self._index = None

    @property
    def _targets(self):
        # Authoritative rules stay grouped by source for replacement. Build
        # the reverse lookup only when a destination is actually checked.
        if self._index is None:
            targets = {}
            for source, rules in self.reserved.items():
                origin = "用户交办" if source == "user" else Path(source).name
                for path, terms in rules.items():
                    targets.setdefault(path, []).append((self._owner(source, path), origin, terms))
            self._index = targets
        return self._index

    def snapshot(self, *, interrupted):
        state = self._progress[""].snapshot()
        if self.active_project:
            state["active_project"] = self.active_project
        projects = {area: stage.snapshot() for area, stage in self._progress.items() if area}
        if projects:
            state["projects"] = projects
        # Workspace context follows the host on restore. Only user-selected
        # sources and explicit instructions belong to the portable session.
        rules = {source: {k: v[0] if len(v) == 1 else v.copy() for k, v in paths.items()}
                 for source, paths in self.reserved.items() if source == 'user' or source in self.guides}
        if rules:
            state['rules'] = rules
        if interrupted and self.revisions:
            state['outputs'] = {str(k): v for k, v in self.revisions.items()}
            if self.builds:
                state["builds"] = {str(k): v for k, v in self.builds.items()}
            if self.script_runs:
                state["script_runs"] = {str(k): v for k, v in self.script_runs.items()}
            if self.created:
                state['created'] = sorted(map(str, self.created))
        if interrupted and self.frozen:
            state['frozen'] = self.frozen.copy()
        if interrupted and self.tested:
            state["tested"] = {key: check.snapshot(state.get("outputs", {})) for key, check in self.tested.items()}
        if interrupted and self.generator_ran:
            state["generator_ran"] = True
        if interrupted and self.review_from:
            state["review_from"] = self.review_from
            if self.review:
                state["review"] = {str(k): v for k, v in self.review.items()}
        return {'delivery': state} if state else {}

    def _inside(self, key):
        return self.root in Path(key).parents

    def _final_folder(self, clause, base):
        if self.batch and (match := _ONLY_FOLDER.fullmatch(clause)):
            folder = Path(self._target(base, match[1]))
            if folder in self.batch[1]:
                self.output_folder = folder

    def _guide(self, key):
        return self._inside(key) and Path(key).suffix.lower() in ('.md', '.txt', '.rst', '.adoc')

    def _target(self, base, path):
        # A guide in a subproject can name local files or an already qualified path.
        if base != self.root and not Path(path).is_relative_to(base.relative_to(self.root)):
            path = str(base / path)
        return self.key(path)

    def resumes(self, text, history, interrupted):
        if not history.requests or not any(_RESUME.fullmatch(c) for c in _clauses(_sentences(text))):
            return False
        if interrupted:
            return True
        # Use the effective assignment, including any later cancellation.
        self.restore_assignment(history)
        return bool(self.batch or (self.tests_requested and ',' not in text
                                   and _RESUME.fullmatch(text.strip().rstrip('。.!！'))))

    @staticmethod
    def question(text):
        return text.rstrip().endswith(('?', '？')) and not any(_sentences(text))

    def restore_assignment(self, history):
        """Rebuild requirements from user inputs only, never from tool calls or attached files."""
        for ref in history.assignment_refs:
            self.admit(history.original_text(ref), ref=ref, continuation=True, restoring=True)

    def for_question(self):
        question = DeliveryScope(self.key, self.snapshot(interrupted=False).get("delivery"))
        question.direct = {path: False for path, allowed in self.direct.items() if not allowed}
        return question

    def admit(self, text: str, *, continuation=False, ref=None, restoring=False):
        """Only original user turns contribute requirements. Corrections share one delivery."""
        sentences = list(_sentences(text))
        clauses, replies, reports = [], [], {}
        for sentence in sentences:
            parts = list(_clauses((sentence,)))
            if parts and (facts := language.declarations(sentence)):
                reports[len(clauses) + len(parts) - 1] = facts
            clauses.extend(parts)
            replies.extend(reply_phrases(sentence, parts))
        cancelled = any(_CANCEL.match(c) and not _CANCEL_VERIFY.match(c) for c in clauses)
        if not restoring and (not continuation or cancelled or any(
                _STOP_ARTIFACTS.match(c) or _CANCEL_VERIFY.fullmatch(c) for c in clauses)):
            self.builds.clear()
            self.script_runs.clear()
        if cancelled:
            self._replace_rules("user", {})
        if not continuation or cancelled:
            # A cancellation in recorded input predates the saved observations.
            if not restoring:
                self.revisions.clear()
                self.created.clear()
                self.frozen.clear()
                self.review.clear()
                self.review_from = 0
                self.tested.clear()
                self.generator_ran = False
            for progress in self._progress.values():
                progress.announced.clear()
                progress.stages.clear()
            self._clear_assignment()
        paired = [s for s in sentences if _paired(s)]
        if ref and paired:
            folders = {Path(self.key(path)) for clause in _clauses(paired) for paths, *_ in language.mentions(clause)
                       for path in paths if path.endswith(('/', '\\'))}
            # A correction can redirect the same inputs to another directory.
            previous = self.batch[0] if self.batch and folders & self.batch[1] else set()
            if self.output_folder not in folders:
                self.output_folder = None
            self.batch = (previous | {ref}, folders)
            self.summary_requested = bool(_SUMMARY.search(text))
        elif continuation and self.batch:
            self.batch[0].add(ref)
        self.reply = reply_for(replies, self.batch, text, self.reply)
        if not sentences and language.immediate_test_request(text):
            self.tests_requested = True
        self._apply_directives(clauses, reports)

    def _apply_directives(self, clauses, reports):
        """Resolve destinations and guide ownership before binding a reported stage."""
        events, selected, reservations = [], set(), {}
        directory = self.root
        for index, clause in enumerate(clauses):
            base = directory
            if m := _VERIFY.search(clause):
                prefix = clause[:m.start()].strip().lower()
                if not prefix or (prefix.endswith(('后', ', then', ' and')) and not EXAMPLE.search(prefix)):
                    # Compare receipts only. A quoted command grants no execution rights.
                    cmd = m[1].strip()
                    argv = direct_arguments(cmd)
                    if argv and (len(argv) > 1 or argv[0] == "pytest" or "/" in argv[0]):
                        self.commands[argv] = cmd
            elif _CANCEL_VERIFY.fullmatch(clause):
                self.commands.clear()
                self.tests_requested = False
            elif language.requests_tests(clause):
                self.tests_requested = True
            self._final_folder(clause, base)
            for paths, left, right, alternative in language.mentions(clause):
                if language.project_reference(paths, left, right):
                    target = Path(self.key(paths[0]))
                    if target.is_relative_to(self.root):
                        base = directory = target
                        self.active_project = str(target) if target != self.root else ""
                        selected.add(self.active_project)
                        if self.active_project not in self._progress:
                            self._progress[self.active_project] = _Progress()
                            self._index = None
                    continue
                phase = language.milestone(left, right)
                action = language.intent(left, right, alternative)
                for path in paths:
                    # A bare filename can refer to the explicitly selected subproject.
                    # A user-supplied path with its own directory is workspace-relative.
                    key = self.key(path) if Path(path).name != path else self._target(base, path)
                    if not self._inside(key):
                        continue
                    if action == "guide" and self._guide(key):
                        if key not in self.guides:
                            self._index = None  # Existing user rules may now belong to a subproject.
                        self.guides.add(key)
                        self.reserved.setdefault(key, {})
                        base = Path(key).parent
                        self.active_project = self._project(key)
                        selected.add(self.active_project)
                        self._progress.setdefault(self.active_project, _Progress())
                    if phase:
                        _add_rule(reservations, key, phase)
                        self.direct.pop(key, None)
                    elif action == "hold":
                        self.direct[key] = False
                    elif action in ("write", "create"):
                        self.direct[key] = True
                        if action == "create" and Path(key).suffix:
                            self.creations.add(key)
            if index in reports:
                events.append((self.active_project, reports[index]))
        # A single named project owns the whole turn, even if named after the event.
        if reservations:
            self._replace_rules("user", {**self.reserved.get("user", {}), **reservations})
        changed = set(selected)
        for area, claims in events:
            project = self.active_project if len(selected) == 1 else area
            self._progress[project].record(claims)
            changed.add(project)
        if changed or reservations:
            for path, terms in self.reserved.get("user", {}).items():
                self._owner("user", path).bind(terms)
        if changed:
            for source, rules in self.reserved.items():
                if source != "user" and (area := self._project(source)) in changed:
                    for terms in rules.values():
                        self._progress[area].bind(terms)

    def protected(self):
        return {p for p in self._targets.keys() | self.direct.keys() if self._restriction(p)}

    def observe_guide(self, source: str, text: str, *, revision="") -> int:
        # Always read with current permissions. Only the parsing of an identical
        # projection can be reused. Output folders and reports are per request.
        selected = source in self.guides
        collecting = selected and (self.batch or self.summary_requested)
        projection = revision, len(text)
        if revision and not collecting and self._guide_versions.get(source) == projection:
            return len(self.reserved.get(source, {}))
        base = Path(source).parent
        rules = {}
        for clause in _clauses(_sentences(text, temporal_only=not collecting)):
            if collecting:
                self._final_folder(clause, base)
            for paths, left, right, alternative in language.mentions(clause):
                phase = language.milestone(left, right)
                report = (not alternative and self.summary_requested and selected
                          and ((_OUTPUT.fullmatch(left) and _REPORT.match(right))
                               or (_SUMMARY.search(right) and language.intent(left, right, alternative) in ("write", "create"))))
                if not (phase or report):
                    continue
                for path in paths:
                    key = self._target(base, path)
                    if self._inside(key):
                        if phase:
                            _add_rule(rules, key, phase)
                        elif report and Path(key).suffix:
                            self.creations.add(key)
        self._replace_rules(source, rules)
        progress = self._progress[self._project(source)]
        for terms in rules.values():
            progress.bind(terms)
        self._guide_versions[source] = projection
        return len(rules)

    def conflict(self, target):
        if not isinstance(target, str) or not target or not (self.reserved or self.direct):
            return ''
        reason = self._restriction(self.key(target))
        return f"delivery_deferred: {target} {reason}" if reason else ""

    def _restriction(self, key):
        targets = self._targets
        while key and key != str(self.root):
            if key in self.direct:
                return '' if self.direct[key] else "此次应保持原样，未写入。"
            for progress, origin, terms in targets.get(key, ()):
                if not progress.permits(terms):
                    return f"依 {origin} 留到后续阶段。本次保持原样，未写入，不要重试这一项。"
            parent = os.path.dirname(key)
            if parent == key:
                break
            key = parent
        return ''
