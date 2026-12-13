"""Extract explicit, locally checkable requirements from the user's assignment.

Only user turns can start or finish a stage. An explicitly selected guide
can postpone a write, never grant access. Ordinary model reads are data.
"""
from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
import re

from .parser import decode_json


# Match a complete path or leave it alone. In particular a Unicode component
# must never turn a protected file into a restriction on its parent directory.
_PATH = re.compile(
    r'`([^`\n]{1,512})`|["“]([^"”\n]{1,512})["”]|'
    r'(?:(?<![\w./\\*?-])|(?<=[和与及或]))(?:[A-Za-z]:)?[\w./\\-]{1,512}?'
    r'(?:\.[A-Za-z][a-zA-Z0-9_-]*(?![a-zA-Z0-9_./\\*-])|[/\\](?![\w./\\*-]))'
)
_JOIN = re.compile(r'^(?:和|与|或|及|、|,|,? *(?:and|or))$', re.I)
_NEXT_ACTION = re.compile(r'^,?\s*(?:(?:and|but|then)\s+|并且?|但是?|然后|再)?', re.I)
_CN = r'(?:写(?:入|到|进)?|填写|更新|编辑|修改|改动?|动|生成|创建|新建|追加|覆盖|汇总|保存|填入|填好|同步|发布)'
_EN = r'(?:update|edit|change|modify|write|touch|fill|create|save|append|overwrite|publish|generate)'
_NO = r'(?:不(?:要|许|得)?|禁止|别|勿|无需)'
_BY = r'(?:按照?|依照|遵循|遵照|根据)'
_PREFIX = re.compile(rf'^(?:请|先|现在)*(?:{_BY}|{_NO}{_CN}|{_CN}(?=[a-zA-Z0-9./]))')
_GUIDE = re.compile(rf'^(?:请|先)*{_BY}$|^(?:please )?(?:follow|according to|as specified in|as described in)(?: the)?$', re.I)
_DIRECT = re.compile(rf'^(?:请|现在|只|先|本轮|直接)*{_CN}$|'
                     rf'^(?:(?:please|now|only|directly) )*{_EN}(?: (?:in|to|the|into))*$', re.I)
_NEGATIVE = re.compile(rf'{_NO}(?!确认|询问).{{0,24}}{_CN}$|'
                       rf"\b(?:do not|don't|never|must not)\b.{{0,32}}\b{_EN}"
                       r'(?:\s+anything\s+(?:in|under))?$', re.I)
_HOLD = re.compile(r'^(?:先|暂时|本轮)?(?:不改|不动|保持不变|只读)')
_CREATE = re.compile(r'(?:创建|新建|生成|\bcreate(?: the)?)$', re.I)
_CONDITIONAL = re.compile(r'如果|若|假如|等到?|之后|以后|\b(?:if|when|unless|until|after|later|once|or)\b', re.I)
_ONLY_AT = (r'(?:[只仅](?:有|能|准|可|允许)?在|(?:必须|需要?)在|仅限于?|'
            r'(?:需要?|要|得|必须|只有)?等到?|只有(?:轮到)?|待|到|(?=进入))')
_CHANGE = rf'(?:{_CN}|编写|改写|变更|修订|补充|调整)'
_TIME = rf'{_ONLY_AT}(?:处在|处于)?(.{{1,60}}?)(?:之|以)?(时段内|时|后|阶段内?|(?:进行)?期间|当中|通过|结束|完成|过关|(?=再))'
_WHEN = re.compile(rf'请?{_TIME}(?:，\w{{0,6}})?(?:再|才|统一|可以|允许|可|能|开放){{0,3}}(?:动手|进行|去|做)?{_CHANGE}')
_SUBJECT = re.compile(rf'^.{{0,8}}?{_CHANGE}.{{0,16}}?{_TIME}(?:才.*|进行|$)')
_LATER = re.compile(rf'^(.{{1,60}}?)(?:之|以)?后(?:再|才(?:能|可以|允许)?){_CHANGE}$')
_EVENT = re.compile(r'^([^,]*?)\b(after|during|at|when|while|until|once)\s+([^,]{1,80})', re.I)
_LEADING = re.compile(rf'^only (after|during|when) ([^,]{{1,80}}),\s*{_EN}(?: the)?$', re.I)
_PASSIVE = re.compile(r'\b(?:written|filled|updated|edited|editable|altered|changed|modified|published|created|saved|revised|edits|changes)\b')
_EDITS = re.compile(r'\b(?:changes|edits|updates|modifications) to$', re.I)
_UNTIL = re.compile(r'\b(?:nobody|no one) (?:touches|edits|updates|modifies|changes)$', re.I)
_PERIOD = re.compile(r'^(?:strictly|only|exclusively|(?:are )?(?:limited|restricted)) to (.{1,60}?) (?:period|phase|stage)\b', re.I)
_EXCLUSIVE = frozenset(('only', 'solely', 'strictly', 'exclusively'))
_PERMISSION = re.compile(rf'^(?:you (?:may|can)|feel free to) (?:only )?{_EN}$', re.I)

# A declaration and an instruction share the same predicates. Time adverbs
# and tense do not form part of the milestone name.
_NOW = re.compile(r'\b(?:right now|at the moment|currently|now|actively|officially|completely|fully)\b')
_NON_EVENT = re.compile(r"假如|如果|例如|是否|能否|还没|尚未|并未|没有|可能|据说|假设|预计|将会|明天|"
                        r"\b(?:if|unless|whether|suppose|not|never|example|might|maybe)\b|n['’]t\b")
_ONGOING = re.compile(r'^(?:[^否未不没?？“”"]{0,16}?(?:正(?:好)?处[于在]|正在(?:进行)?|(?:目前|现在|当前|眼下)(?:正好|就)?在)'
                      r"|(?:meaning )?(?:we are|we['’]re|which puts us) (?:(?:right|squarely) )?in (?:the middle of )?)(.{1,60})$")
_ENTER = re.compile(r"^(?:(?:现在|目前|当前|已经|现已|已)?(?:进入|开始)"
                    r"|(?:(?:let's|please) )?(?:begin|start|enter) |we have entered )(.{1,60})$")
_STARTED = re.compile(r'(.{1,60}?)(?:(?:已经|现已|已)开始了?| '
                      r'(?:has (?:begun|started)|is (?:under ?way|in progress|running)|begins|starts))$')
_FINISHED = r'(?:complete|completed|passed|approved|finished|done|given|signed off|cleared|granted|wrapped)'
_DONE = re.compile(r'(.{1,60}?)(?:(?:已经|已)?(?:顺利|全部|圆满|完全|彻底)?(?:完成|做完|通过|结束|过关)(?:并通过)?了?| '
                   rf'(?:(?:is|are|has|have|was) )?(?:been )?{_FINISHED}'
                   rf'(?: and (?:has |been )?{_FINISHED})?(?: successfully)?)$')
_FUTURE = re.compile(r'(.{1,60}?) (?:passes|finishes|ends|clears)(?: and (?:passes|clears))?$')
_RESUME = re.compile(r'(?:请)?(?:(?:继续)+|接着做|接着上次)|(?:please )?(?:continue|resume)(?:, .+)?', re.I)
_CANCEL = re.compile(r"^(?:请)?(?:取消|停止)(?:之前|原来|原先|上次|原任务|交付|写入)|^(?:cancel|stop) (?:the |this |previous )", re.I)
_SUMMARY = re.compile(r'汇总|总计|统计|交接|总结|\b(?:summary|totals?|report|handoff)\b', re.I)
_OUTPUT = re.compile(r'^(?:在|向|于)(?:项目)?(?:根目录)?$')
_REPORT = re.compile(r'^(?:记录|交接|汇总|统计|保存|写入)')
_SAME = re.compile(r'同名|\bsame (?:file ?)?names?\b', re.I)
_EXAMPLE = re.compile(r"不要|不用|无需|禁止|例如|如果|\b(?:not|never|don't|if|unless|sample|example)\b", re.I)
_VERIFY = re.compile(r'(?:请)?(?:运行|执行|用|确保|保证|(?:please )?(?:run|use|ensure))\s*'
                     r'`([^`\n]{1,512})`\s*(?:验收|验证|通过|确认通过|to verify|to validate|passes)', re.I)
_CANCEL_VERIFY = re.compile(r'(?:请)?(?:取消|停止|不用|不要)(?:再)?(?:运行|跑)?(?:验收|测试)|'
                            r'(?:cancel|skip|stop) (?:the )?(?:tests|verification)', re.I)
_ONLY_FOLDER = re.compile(r'(?:(?:最终|最后)?(?:只|仅)(?:交付|提交|保留)|(?:only deliver|deliver only) '
                          r'(?:files )?(?:in|under))\s*`?([\w./\\-]+)`?(?:\s+下.*)?', re.I)
_FILE_COUNT = re.compile(r'(?:只|仅)(?:答|回复|返回|输出)文件(?:总数|数量|数)的阿拉伯数字$|'
                         r'(?:return|reply with) only the file count (?:in|as) digits$', re.I)
_VALUE = re.compile(r'^(?:(?:请|最后|最终)*[只仅](?:需)?(?:回答|回复|答|返回|输出)\s*(.{1,100}?)'
                    r'|(?:reply with|return|give|output) (?:(?:just|only) (.{1,100})|(.{1,100}) alone))$', re.I)
_NUMBER = re.compile(r'(?:(?P<integer>(?<!非)整数(?:结果|值|分数|表示|即可|输出)?|\binteger)|'
                     r'数字|数值|分值|(?:秒|分钟|小时|天)数|，以\w{1,10}为单位|\bcount)$', re.I)
_LABEL = re.compile(r'(?:名字|名|号|标识符?|标签|(?<![a-z])ID|\b(?:name|identifier|tag))$', re.I)
_MULTIPLE = re.compile(r'多个|(?:[两二三四五六七八九]|[2-9]|[1-9]\d+)\s*[个项段组条份]|'
                       r'前\s*\d+\s*名|分别|所有|全部|[每各和与及、/]|'
                       r'\b(?:each|and|both|two|separated)\b', re.I)
_OTHER_LAYOUT = re.compile(r'(?<!不)(?:带|附|保留|标注|包含)上?单位|(?:[用以].{1,6})?分隔|'
                           r'(?:[按逐每]行|分[两二三四五六七八九\d]?行)(?:输出|回复|列出|返回)?')
_GIVEN_NUMBERS = re.compile(r'(?:分别)?[为是=]\s*[+-]?\d[\d\s.、至到~–-]*(?=的|，|$)')
_CANCEL_REPLY = re.compile(r'^(?:请)?(?:不必|不用|无需|不要|不再)(?:再)?[只仅](?:需)?(?:回答|回复|答|返回|输出)'
                           r"|(?:^|,\s*)(?:please )?(?:don't|do not|no longer) (?:reply with|return|give|output) "
                           r"(?:(?:just|only)\b|[^,]+ alone\b)", re.I)
_KEYS = re.compile(
    r'(?:(?:最后|最终)?(?:只|仅)(?:回复|回答|返回|输出)(?:一个)?(?:只|仅)?包?含\s*(.{1,256}?)\s*的\s*JSON\s*对象|'
    r'(?:return|reply with|output) only (?:a )?JSON (?:object )?with (?:the |only |exactly )?(?:keys?|fields?) (.{1,256}))', re.I)


@dataclass(frozen=True)
class ReplyRequirement:
    description: str
    accepts: Callable[[str, int | None], bool]
    request: str = ""
    number_kind: str = ""


def _reply_requirement(clause, paired, request):
    """Validate a stated shape only. Never pick a value from a verbose answer."""
    if match := _KEYS.fullmatch(clause):
        names = re.split(r'\s*(?:、|以及|和|与|,\s*(?:and )?| and )\s*', match[1] or match[2])
        keys = tuple(name.strip('`" ') for name in names)
        if all(re.fullmatch(r'[a-zA-Z_]\w*', name) for name in keys):
            def valid_json(text, _):
                try:
                    data = decode_json(text)
                except ValueError:
                    return False
                return isinstance(data, dict) and data.keys() == set(keys)
            return ReplyRequirement("单个 JSON 对象，字段应为 " + "、".join(keys), valid_json)
    if _EXAMPLE.search(clause):
        return
    if paired and _FILE_COUNT.search(clause):
        return ReplyRequirement("已交付的同名文件数，使用阿拉伯数字",
                                lambda text, n: text.isascii() and text.isdecimal() and (n is None or text == str(n)))
    if m := _VALUE.fullmatch(clause):
        label = m[1] or m[2] or m[3]
        # A list of supplied numbers does not request a list of answers.
        if _MULTIPLE.search(_GIVEN_NUMBERS.sub("", label)) or _OTHER_LAYOUT.search(label) or 'json' in label.casefold():
            return
        if number := _NUMBER.search(label):
            integer = number["integer"]
            digits = r'[+-]?[0-9]+' if integer else r'[+-]?[0-9]+(?:\.[0-9]+)?'
            return ReplyRequirement(label, lambda text, _: bool(re.fullmatch(digits, text)), request,
                                    "整数" if integer else "数值")
        if _LABEL.search(label):
            def single(text, _):
                return (bool(text) and not re.search(r'[\r\n。！？；：]|:\s', text)
                        and not text.casefold().startswith(label.casefold() + " is "))
            return ReplyRequirement(label, single, request)


def _split(text, punctuation):
    """A period or comma inside a literal command or filename is part of the value."""
    start = 0
    for mark in re.finditer(r'`[^`\n]*`|' + punctuation, text):
        if not mark[0].startswith('`'):
            yield text[start:mark.start()].strip()
            start = mark.end()
    yield text[start:].strip()


def _sentences(text):
    fence = ''
    for line in text.removeprefix('\ufeff').splitlines():
        line = line.strip()
        if line.startswith(('```', '~~~')):
            marker = line[:3]
            fence = '' if fence == marker else fence or marker
        elif not fence and not line.startswith('>'):
            line = re.sub(r'^(?:[-*+] |\d+\. )', '', line)
            for part in _split(line, r'[。；;！!]|(?<!\.)\.(?=\s|$)|(?<=[?？])(?=\s|[一-鿿])'):
                if part and not part.endswith(('?', '？')):
                    yield part


def _clauses(sentences):
    for sentence in sentences:
        if sentence.startswith(('关于', '对于')):
            # Preserve the topic marker. "关于修改" is a reference, not a direct order.
            sentence = sentence[:2] + ' ' + sentence[2:].replace('，', ' ', 1).lstrip()
        for part in _split(sentence, r'，(?!以\w{1,10}为单位|用(?:阿拉伯数字|整数)|如果|若|假如|\w{0,6}才)'):
            if re.match(r'^(?:如果|若|假如|例如|比如|if\b|for example\b)', part, re.I):
                break
            yield part


def _mentions(clause):
    """Share the verb and milestone across an adjacent list of destinations."""
    if not any(char in clause for char in './\\'):
        return
    paths = []
    alternative = False
    end = 0
    for match in _PATH.finditer(clause):
        path = match[1] or match[2] or match[0]
        if not any(c in path for c in './\\') or any(c in path for c in '*?\0') or '://' in path:
            continue
        start = match.start()
        if not match.lastindex and (prefix := _WHEN.match(path) or _PREFIX.match(path)):
            start += prefix.end()
            path = path[prefix.end():]
        gap = clause[end:start].strip()
        if paths and not _JOIN.fullmatch(gap):
            yield paths, left, clause[end:min(start, end+128)].strip(), alternative
            # A new verb belongs to its own target. Don't let the previous
            # path carry a negation across "but edit" or "并更新".
            if gap.lower().startswith(('or ', '或')) and _NEGATIVE.search(left):
                gap = left + ' ' + gap
            else:
                gap = _NEXT_ACTION.sub('', gap, count=1).strip()
            paths = []
            alternative = False
        elif paths and gap.lower().endswith(('or', '或')):
            alternative = True
        if not paths:
            left = gap
        paths.append(path)
        end = match.end()
    if paths:
        yield paths, left, clause[end:end+128].strip(), alternative


def _stage(text, *, after=False):
    name = re.sub(r'^(?:the |a )|(?: phase| stage| period|阶段|环节|当中|流程|这个节点|阶段吧|吧)$', '', text.strip().casefold())
    return ('after ' if after else '') + name


def _event(text, relation=''):
    """A guide and a user can describe the same milestone with different tenses."""
    # User turns can put the declaration after a short progress report.
    # A rule's condition, by contrast, stops at the next clause.
    parts = re.split(r'[,—]', text.casefold())
    if _NON_EVENT.search(parts[0] if relation else text.casefold()) or '，若' in text:
        return ''
    for part in (parts[:1] if relation else reversed(parts)):
        head = ' '.join(_NOW.sub('', part).split()).removeprefix("so ")
        if m := _DONE.fullmatch(head) or (relation and _FUTURE.fullmatch(head)):
            return _stage(m[1], after=True)
        if m := _ENTER.fullmatch(head) or _STARTED.fullmatch(head) or _ONGOING.fullmatch(head):
            name = m[1].partition(" and ")[0]
            if not _PATH.search(name) and not re.match(r'^\w+ing (?:the|a|an|our|this|that) ', name):
                return _stage(name)
    if relation and relation != 'once':
        return _stage(parts[0], after=relation in ('after', 'until', '后', '通过', '结束', '完成', '过关'))
    return ''


def _milestone(left, right):
    before = _WHEN.search(left) if '才' in left else _WHEN.match(left)
    if before and before.end() != len(left):
        before = None
    if m := _WHEN.match(right) or before or _SUBJECT.match(right):
        return _event(m[1], m[2] or '时')
    if m := _LATER.fullmatch(left):
        return _event(m[1])
    if m := _LEADING.fullmatch(left):
        return _event(m[2], m[1].lower())
    edits = _EDITS.search(left)
    if edits and (m := _PERIOD.match(right)):
        return _stage(m[1])
    if m := _EVENT.match(right):
        verb, when = m[1].casefold(), m[2].lower()
        words = set((left.casefold() + ' ' + verb).split())
        if when == 'until' and (_NEGATIVE.search(left) or _UNTIL.search(left) or (edits and 'wait' in words)):
            return _event(m[3], when)
        action = _PASSIVE.search(verb) or edits or _DIRECT.fullmatch(left) or _PERMISSION.fullmatch(left)
        if action and (_EXCLUSIVE & words or (when in ('after', 'once') and {'may', 'can', 'allowed', 'editable'} & words)):
            return _event(m[3], when)
    return ''


def _paired(clause):
    return (_SAME.search(clause) and re.search(r'每|逐|所有|\b(?:each|every|all)\b', clause, re.I)
            and not _EXAMPLE.search(clause))


class DeliveryScope:
    def __init__(self, write_key, saved=None):
        self.key = write_key
        self.root = Path(write_key('.'))
        state = deepcopy(saved) if saved is not None else {}
        if not isinstance(state, dict):
            raise ValueError("会话中的交付记录损坏。")
        self.reserved = state.get('rules', {})
        self.direct = {}
        self.frozen = state.get('frozen', {})
        outputs = state.get('outputs', {})
        created = state.get("created", [])
        self.phase = state.get('phase', '')
        completed = state.get('completed', [])
        if (not isinstance(self.phase, str) or not isinstance(self.reserved, dict)
                or any(not isinstance(rules, dict) or not all(isinstance(v, str) for v in rules.values())
                       for rules in self.reserved.values())
                or not isinstance(created, list) or any(not isinstance(p, str) for p in created)
                or not isinstance(completed, list) or any(not isinstance(p, str) for p in completed)
                or any(not isinstance(files, dict) or not all(isinstance(v, str) for v in files.values())
                       for files in (outputs, self.frozen))):
            raise ValueError("会话中的交付记录损坏。")
        self.completed = set(completed)
        self.announced = set()
        self.revisions = {Path(k): v for k, v in outputs.items() if self._inside(k)}
        self.created = {Path(k) for k in created if k in outputs and self._inside(k)}
        self.guides = {source for source in self.reserved if self._guide(source)}
        self.creations = set()
        self.commands = set()
        self.reply = None
        self.output_folder = None
        self.summary_requested = False
        self.batch = None

    def snapshot(self, *, interrupted):
        state = {}
        # Workspace context follows the host on restore. Only user-selected
        # sources and explicit instructions belong to the portable session.
        rules = {k: v.copy() for k, v in self.reserved.items() if k == 'user' or k in self.guides}
        if rules:
            state['rules'] = rules
        if self.phase:
            state['phase'] = self.phase
        if self.completed:
            state['completed'] = sorted(self.completed)
        if interrupted and self.revisions:
            state['outputs'] = {str(k): v for k, v in self.revisions.items()}
            if self.created:
                state['created'] = sorted(map(str, self.created))
        if interrupted and self.frozen:
            state['frozen'] = self.frozen.copy()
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

    @staticmethod
    def resumes(text, history, interrupted):
        if not history.requests or not any(_RESUME.fullmatch(c) for c in _clauses(_sentences(text))):
            return False
        refs = history.active_refs or [history.current_ref]
        return bool(interrupted or any(_paired(s) for ref in refs for s in _sentences(history.original_text(ref))))

    @staticmethod
    def question(text):
        return text.rstrip().endswith(('?', '？')) and not any(_sentences(text))

    def restore_assignment(self, history):
        """Rebuild requirements from user inputs only, never from tool calls or attached files."""
        for ref in history.active_refs or [history.current_ref]:
            self.admit(history.original_text(ref), ref=ref, continuation=True)

    def for_question(self, history):
        self.restore_assignment(history)
        question = DeliveryScope(self.key, self.snapshot(interrupted=False).get("delivery"))
        question.direct = {path: False for path, allowed in self.direct.items() if not allowed}
        return question

    def admit(self, text: str, *, continuation=False, ref=None):
        """Only original user turns contribute requirements. Corrections share one delivery."""
        sentences = list(_sentences(text))
        clauses, replies = [], []
        for sentence in sentences:
            parts = list(_clauses((sentence,)))
            clauses.extend(parts)
            # Input values can precede the requested result and unit. Keep
            # such a question intact without joining distinct file actions.
            if len(parts) > 1 and _VALUE.fullmatch(sentence) and _NUMBER.search(sentence) and _GIVEN_NUMBERS.search(sentence):
                replies.append(sentence)
            else:
                replies.extend(parts)
        cancelled = any(_CANCEL.match(c) and not _CANCEL_VERIFY.match(c) for c in clauses)
        if cancelled:
            self.reserved.pop('user', None)
        if not continuation or cancelled:
            self.revisions.clear()
            self.created.clear()
            self.frozen.clear()
            self.announced.clear()
            self.reply = None
            self.output_folder = None
            self.creations.clear()
            self.commands.clear()
            self.batch = None
            self.summary_requested = False
            self.guides.intersection_update(self.reserved)
            self.direct.clear()
        paired = [s for s in sentences if _paired(s)]
        if ref and paired:
            folders = {Path(self.key(path)) for clause in _clauses(paired) for paths, *_ in _mentions(clause)
                       for path in paths if path.endswith(('/', '\\'))}
            # A correction can redirect the same inputs to another directory.
            previous = self.batch[0] if self.batch and folders & self.batch[1] else set()
            if self.output_folder not in folders:
                self.output_folder = None
            self.batch = (previous | {ref}, folders)
            self.summary_requested = bool(_SUMMARY.search(text))
        elif continuation and self.batch:
            self.batch[0].add(ref)
        for phrase in replies:
            if requirement := _reply_requirement(phrase, self.batch, text):
                self.reply = requirement
            elif _CANCEL_REPLY.search(phrase) or (self.reply and self.reply.request and _OTHER_LAYOUT.fullmatch(phrase)):
                self.reply = None
        for clause in clauses:
            base = self.root
            if (m := _VERIFY.search(clause)) and m.end() == len(clause):
                prefix = clause[:m.start()].strip().lower()
                if not prefix or (prefix.endswith(('后', ', then', ' and')) and not _EXAMPLE.search(prefix)):
                    self.commands.add(m[1].strip())
            elif _CANCEL_VERIFY.fullmatch(clause):
                self.commands.clear()
            self._final_folder(clause, base)
            if event := _event(clause):
                if event.startswith("after "):
                    # Project rules are read after admission, including on a fresh restart.
                    self.announced.add(event)
                    if event == "after " + self.phase:
                        self.phase = ""
                else:
                    self.phase = event
                    reset = _stage(event, after=True)
                    self.completed.discard(reset)
                    self.announced.discard(reset)
            for paths, left, right, alternative in _mentions(clause):
                phase = _milestone(left, right)
                for path in paths:
                    # A bare filename can refer to the explicitly selected subproject.
                    # A user-supplied path with its own directory is workspace-relative.
                    key = self.key(path) if Path(path).name != path else self._target(base, path)
                    if not self._inside(key):
                        continue
                    if _GUIDE.fullmatch(left) and self._guide(key):
                        self.guides.add(key)
                        base = Path(key).parent
                    if phase:
                        self.reserved.setdefault('user', {})[key] = phase
                        self.direct.pop(key, None)
                    elif _NEGATIVE.search(left) or _HOLD.match(right):
                        self.direct[key] = False
                    elif not alternative and _DIRECT.fullmatch(left) and not _CONDITIONAL.search(right):
                        self.direct[key] = True
                        if _CREATE.search(left) and Path(key).suffix:
                            self.creations.add(key)
        for rules in self.reserved.values():
            self.completed.update(self.announced.intersection(rules.values()))

    def protected(self):
        paths = {path for rules in self.reserved.values() for path in rules}
        return {path for path in paths | self.direct.keys() if self.conflict(path)}

    def observe_guide(self, source: str, text: str) -> int:
        rules = {}
        for clause in _clauses(_sentences(text)):
            if source in self.guides:
                self._final_folder(clause, Path(source).parent)
            for paths, left, right, alternative in _mentions(clause):
                phase = _milestone(left, right)
                report = (not alternative and self.summary_requested and source in self.guides
                          and ((_OUTPUT.fullmatch(left) and _REPORT.match(right))
                               or (_DIRECT.fullmatch(left) and _SUMMARY.search(right))))
                if not (phase or report):
                    continue
                for path in paths:
                    key = self._target(Path(source).parent, path)
                    if self._inside(key):
                        if phase:
                            rules[key] = phase
                        elif report and Path(key).suffix:
                            self.creations.add(key)
        if rules:
            self.reserved[source] = rules
            self.completed.update(self.announced.intersection(rules.values()))
        else:
            self.reserved.pop(source, None)
        return len(rules)

    def conflict(self, target):
        if not isinstance(target, str) or not target or not (self.reserved or self.direct):
            return ''
        path = Path(self.key(target))
        for part in (path, *path.parents):
            key = str(part)
            if key in self.direct:
                return '' if self.direct[key] else f"delivery_deferred: {target} 此次应保持原样，未写入。"
            for source, rules in self.reserved.items():
                if key in rules and rules[key] != self.phase and rules[key] not in self.completed:
                    origin = '用户交办' if source == 'user' else Path(source).name
                    return f"delivery_deferred: {target} 依 {origin} 留到后续阶段。本次保持原样，未写入，不要重试这一项。"
        return ''
