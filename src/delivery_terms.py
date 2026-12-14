"""Literal destinations and temporal predicates shared by user requests and project guides.

Only the caller decides whether a source may announce progress or grant a write.
This module classifies text without observing or changing workspace state.
"""
import re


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
_EN = r'(?:update|edit|change|modify|alter|revise|adjust|write|touch|fill|create|save|append|overwrite|publish|generate)'
_NO = r'(?:不(?:要|许|得|准)?|禁止|别|勿|无需)'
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
_CONDITIONAL = re.compile(r'如果|若|假如|等到?|之后|以后|\b(?:if|when|unless|until|after|later|once|during|while|or)\b', re.I)

# Examine both sides of a destination as one clause. The action may come
# before the condition, after it, or be split by the path ("开放 … 的修订").
_ONLY_AT = (r'(?:[只仅](?:有|能|准|可|许|允许)?(?:在|趁着?)|(?:必?须|需要?|要)(?:放在|在|拿到)|仅限[于在]?|'
            r'[只仅]有?当(?:\w{0,12}?处[在于])?|[只仅](?:开放给|对)(?=.{1,60}正在.{1,6}时间)|'
            r'(?:需要?|要|得|必?须|只有)?(?:等[待到]?|待)|只有(?:轮到)?|^到|(?=进入))')
_CHANGE = rf'(?:{_CN}|编写|改写|变更|更改|变动|修订|补充|微?调(?:整)?|碰|修|操作)'
_MUTATION = re.compile(_CHANGE)
_TIME = (rf'{_ONLY_AT}(?:处在|处于)?(.{{1,60}}?)(?:之|以)?'
         r'(时|后|阶段内?|内|期间|当中|中|(?:过程|进程)?里|的(?:这段)?时间段?|现场|通过|结束|完成|完毕|过关|(?=，?再))')
_LINK = r'(?:再|才|方|统一|可以|允许|准许|可|能|准|开放|进行|执行|去|做|动手|对|把)'
_WHEN = re.compile(rf'请?{_TIME}{_LINK}{{0,4}}{_CHANGE}')
_GATE = re.compile(rf'{_TIME}(?=$|，|{_LINK}|{_CHANGE})')
_LATER = re.compile(rf'^(.{{1,60}}?)(?:之|以)?后，?(?=再|才|方){_LINK}{{1,5}}(?:任何)?{_CHANGE}')
_BEFORE = re.compile(rf'^(?:没完成(.{{1,60}}?)|(?:在)?(.{{1,60}}?)(?:还)?(?:没|未)?(?:过关|完成|通过|结束|正式敲定))'
                     rf'之?前，?(?:任何人|谁都)?{_NO}{_CHANGE}')

# Require a mutation and a time relation. A frequency ("once per day") or
# a content restriction ("limited to spelling") alone has neither effect.
_RELATION = r'after|during|at|when|while|inside|until|once|within the time'
_EVENT = re.compile(rf'^([^,;—]*?)\b({_RELATION})\s+([^,;—]{{1,80}})', re.I)
# Skip the path scanner on ordinary project prose. The markers include
# leading relations, negative deadlines and "edits to" restrictions.
temporal_marker = re.compile(rf'{_ONLY_AT}|[前后]|了，|\b(?:{_RELATION}|to|wait|before)\b', re.I).search
_LEADING = re.compile(rf'^(?:only )?(after|during|when|once) ([^,]{{1,80}}),\s*'
                      rf'(?:and not earlier,\s*)?(?:you (?:may|can) )?{_EN}(?: the)?$', re.I)
_WAIT = re.compile(r'\b(?:wait (?:for|until)|require[s]? that) (.{1,80}?) before (?:making (?:any )?'
                   r'(?:edits|changes|updates) to|editing|modifying|updating|changing)$', re.I)
_PASSIVE = re.compile(r'\b(?:written|filled|updated|edited|editing|editable|altered|changed|modified|published|created|'
                      rf'saved|revised|edits|changes|modifications|frozen|locked|(?:permitted|allowed) to {_EN})\b')
_EDITS = re.compile(r'\b(?:changes|edits|updates|adjustments|modifications) to$', re.I)
_UNTIL = re.compile(r"\b(?:nobody|no one|hold|wait|not|no|never|leave|keep|don't)\b", re.I)
_LIMITED = re.compile(r'^(?:(?:are )?(?:strictly )?(?:limited|restricted)(?: strictly)?|strictly|only|exclusively)'
                      r' to (.{1,60}?)(?:;[^;]{0,72}\b(?:before|until) then\b|$)', re.I)
_TIME_NOUN = re.compile(r'\b(?:period|phase|stage|window|week|sprint|block|session|interval|cycle|weekend|shift|'
                        r'run|trial|review|check|testing|rehearsal|[\w-]+ [\w -]+ing)\b$', re.I)
_LOCATION = re.compile(r'\b(?:paragraph|line|column|section|folder|directory|file|repository|page|table|function)s?\b', re.I)
_EXCLUSIVE = frozenset(('only', 'solely', 'strictly', 'exclusively', 'except'))
_PERMISSION = re.compile(rf'^(?:you (?:may|can)|feel free to) (?:only )?{_EN}$', re.I)

# Use the same predicate for a gate and evidence. Keep the milestone itself
# exact. In particular "quality" does not imply "quality check".
_NOW = re.compile(r'\b(?:right now|at the moment|as we speak|currently|now|actively|officially|formally|completely|fully|just)\b')
# A report about a statement is not the statement. Qualify the whole sentence
# before looking for a subject in one of its subordinate clauses.
_INDIRECT = re.compile(
    r"例如|比如|示例|举例|例子|是否|能否|可能|据说|假设|预计|将会|明天|希望|声称|说过|据传|猜测|据报道|"
    r"好像|似乎|貌似|听说|打算|据称|不确定|假定|计划(?:明天|今天|进入|开始|本周)|准备进入|转述|只要|未确认|"
    r"\b(?:whether|suppose|example|a sample|sample only|might|maybe|heard|thought|says?|said|"
    r"possibly|perhaps|hypothetically|assume|reportedly|doubt|apparently|think|hope|claims?|told|hearsay|rumou?rs?)\b", re.I)
_NEGATED = re.compile(r"还没|尚未|并未|没有|还未|未能|不是说|\b(?:not|never|nobody|no one)\b|n['’]t\b")
_IF = re.compile(r"假如|如果|^若|\b(?:if|unless)\b", re.I)
_WORK = re.compile(r"正在|开始.+|^(?:start|begin) \w+ing \w+", re.I)
_STAGE_MARK = re.compile(r"阶段|环节|期间|窗口|处于|处在|\b(?:phase|stage|window)\b", re.I)
_ONGOING = re.compile(r'^(?:[^否未不没?？“”"]{0,16}?(?:正(?:好)?处[于在]|正在(?:进行|开展|做)?|(?:目前|现在|当前|眼下)(?:正好|就)?在)'
                       r"|(?:meaning )?(?:we['’]re|which puts us|(?:[\w-]+ ){1,3}(?:are|is)) "
                       r'(?:(?:right|squarely|live|out) )?(?:in|inside|undergoing) (?:the middle of )?)(.{1,60})$')
_ENTER = re.compile(r'^(?:(?:[^否未不没?？“”"说等]{0,14}?(?:已经|现已|已|正式|刚刚?|正在|现在|目前|当前)(?:进场)?'
                    r'(?:进入|开始|切[入进]|进)|进入|开始)'
                    r"|(?:(?:let's|please) )?(?:begin|start|enter) |we (?:have )?(?:entered|moved into|kicked off) )(.{1,60})$")
_PAST = r'(?:现在|目前|当前)?(?:刚才|刚刚|刚)?(?:也?(?:已经|现已|已))?'
# "Review is in session" describes review. Prefer a subject followed by
# an explicit state over extracting the object of “正在” or “in”.
_ACTIVE = re.compile(rf'(.{{1,60}}?)(?:{_PAST}(?:开启|启动|开始)(?:并且?|且))?'
                     r'(?:现在|目前|当前|此刻)?(?:正(?:在)?(?:现场)?(?:进行中?|开展|执行|实施|推进|召开|开着)|实际开展)$')
# A complete predicate may be followed by circumstances. Do not consume a
# different object ("review passed one test") as completion of the review.
_TAIL = (r'(?: (?:unanimously|successfully|cleanly))?'
         r'(?: (?:this (?:morning|afternoon|evening)|(?:a few|\w+) (?:minutes?|hours?|days?) ago))?'
         r'(?: on time| (?:with|at|while|well (?:within|inside)|across the|(?:across|on|for) (?:all|every)) [^,;]{1,72})?')
_STARTED = re.compile(rf'(.{{1,60}}?)(?:{_PAST}(?:正式)?(?:开始|开启|启动|打开|(?<=[刚已])开)了?(?:\w{{1,4}}(?:分钟|小时)了?)?| '
                      rf'(?:has (?:begun|started|opened|kicked off)|is (?:under ?way|in progress|in session|ongoing|running|taking place|active|happening|open(?: and live)?|live)|'
                      rf'began|opened|started|kicked off|went live){_TAIL}| (?:begins|starts))$')
_FINISHED = r'(?:complete|completed|concluded|passed|approved|finished|done|given|signed off|cleared|granted|wrapped(?: up)?|confirmed|finalized|came through|come back approved)'
_DONE = re.compile(rf'(.{{1,60}}?)(?:{_PAST}(?:顺利|全部|全票|圆满|完全|彻底|正式)?'
                   r'(?:确认(?!完成)|签字|收尾|敲定)?(?:合格|批复)?(?:完成|完毕|做完|通过|结束|过关|办妥|合格|获批|(?:获得)?批准|批下来|拿到合格结论)(?:并?通过)?了?| '
                   rf'(?:(?:is|are|has|have|was|be) )?(?:been |confirmed )?(?:successfully )?{_FINISHED}'
                   rf'(?: and (?:has |been )?{_FINISHED})?(?: (?:on )?all [\w -]{{0,36}}checks)?{_TAIL})$')
_COMPLETED = re.compile(r'^(?:we|[\w-]+s) (?:have )?(?:(?:passed|finished|completed|approved|cleared|wrapped) '
                        rf'(.{{1,60}}?){_TAIL}|(?:official )?(.{{1,60}}) in hand)$')
_FUTURE = re.compile(rf'(.{{1,60}}?) (?:passes|finishes|concludes|ends|completes|clears|wraps up|to finish)(?: and (?:passes|clears))?{_TAIL}$')
_SUFFIX = re.compile(r'^(?:the |a |our |这(?:一)?[批版份项本套]\w{0,4}的|(?:全部|各大)\w{1,6}的|今年的|'
                     r'[一二两三四五六七八九十\d]+[条批份]\w{1,3}的|\w{0,4}这一轮)|'
                     r'(?: phase| stage| period|阶段|环节|时段|当中|流程|这个节点|阶段吧|吧|(?<=期)[里中]|(?<=窗口)[里中]| (?:on|at) the [\w-]+)$')
_CHECK = re.compile(r'(?<=核验|复核|校对|联调|签审)检查$|(?<=review) check$|(?<=proofreading) check$')


# Match the action and its object. Project names and test subjects are
# open-ended. A description of a command, a future date or a different actor
# is not a request to run it now.
_TESTS = r'(?:单测|(?:单元|回归|集成|自动化)?测试(?:套件|用例)?)'
_RUN = r'(?:运行|执行|跑|启动|触发)(?:一[下遍次轮趟]|下|通|完)?'
_TEST_ACTION = re.compile(
    rf'(?:{_RUN}(?P<topic>[\w./+ -]{{0,28}}?){_TESTS}|'
    rf'(?P<leading>[把将][\w./+ -]{{0,28}}?)?(?P<subject>{_TESTS})(?:都|全部?|现在|赶紧|立即|启动|直接|请){{0,3}}{_RUN})'
    r'(?=$|看|确认|核对|验证|兜底|后|再|并|[吧哈])|'
    r"\b(?:run|execute|start|kick off|fire off)\s+(?P<label>(?:[\w.’'/-]+ ){0,7}?)(?:tests|test (?:suite|cases?))"
    r'(?=$|,| (?:for|to|and|then|now|so|once|after|afterwards?|right|real|locally|first)\b)', re.I)
_IMPERATIVE = re.compile(
    r'(?:^|并且?|然后|接着|期间|完事|[改修做弄][完好][了后]?就?|(?:完成|修复|修改|更新)[以之]?后|别忘了?)'
    r'(?:再|先|请|帮我|麻烦|现在|实际|直接|立即|立[刻马]|顺[手便]|记得|一定要|务必){0,4}$|'
    r'(?:^|, | (?:and|so) )(?:then )?(?:please )?(?:make sure you )?(?:actually )?$', re.I)
_DESCRIBED = re.compile(
    r'如何|怎么|推荐|建议|下周|告诉我|转达|说|我会|我自己|同事会|他们会|晚点|稍后|先别|不要|不用|禁止|'
    r"\b(?:how to|do not|don't|never|unless|skip|describe|explain|(?:i|we|they) (?:will|can|should)|after i)\b|"
    r"\b(?:i|we|they)['’]ll\b", re.I)
_OTHER_ACTION = re.compile(r'并|之后|以前|期间|编写|查看|阅读|生成|补充|准备|添加|实现|需要|'
                           r'\b(?:and|or|for|from|to|without|using|with|before|after|if|in|by|skip)\b', re.I)
_IMMEDIATE_REQUEST = re.compile(
    r'(?:(?:can|could|would) you (?:please )?((?:run|execute) [^?\n]{1,96}? now)(?: to [^?\n]+)?|'
    r'(?:能不能|能否|可不可以)(现在[^？?\n]{1,96}?))[?？]', re.I)


def immediate_test_request(text):
    # An explicit request for action now may use a polite question. Do not
    # route it through directive parsing for file permissions or milestones.
    match = _IMMEDIATE_REQUEST.fullmatch(text.strip())
    return bool(match and not _IF.search(text) and requests_tests(match[1] or match[2]))


def requests_tests(clause):
    """Recognize execution requests without choosing or authorizing a command."""
    if not (match := _TEST_ACTION.search(clause)):
        return False
    lead = clause[:match.start()]
    if _INDIRECT.search(lead) or _DESCRIBED.search(lead) or _IF.search(lead):
        return False
    if match['subject'] and not match['leading']:
        return not lead or lead.endswith('的')
    target = match['topic'] or match['label'] or match['leading'] or ''
    return bool(_IMPERATIVE.search(lead) and not _OTHER_ACTION.search(target))


def mentions(clause):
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


_PROJECT = re.compile(r'^(?:请)?(?:切回|回到|切换到|继续处理|转到)$|'
                      r'^(?:please )?(?:back to|return to|switch (?:back )?to|continue in|work in)$', re.I)


def project_reference(paths, left, right):
    """An explicit directory switch is not a comparison or an incidental mention."""
    if len(paths) != 1 or not paths[0].endswith(("/", "\\")):
        return False
    return ((_PROJECT.fullmatch(left) and right.lower() in ("", "项目", "project"))
            or (right == ")" and re.fullmatch(r"[\w-]+ project \(", left, re.I)))


def intent(left, right, alternative):
    """Classify an unconditional file instruction. Only a user's own request can grant it."""
    if _GUIDE.fullmatch(left):
        return "guide"
    if _NEGATIVE.search(left) or _HOLD.match(right):
        return "hold"
    if not alternative and _DIRECT.fullmatch(left) and not _CONDITIONAL.search(right):
        return "create" if _CREATE.search(left) and not right.startswith(("之前", "前")) else "write"
    return ""


def _stage(text, *, after=False):
    name = _CHECK.sub('', _SUFFIX.sub('', text.strip().casefold().removesuffix("了")))
    return ('after ' if after else '') + name if name else ''


def _predicate(part, relation=''):
    head = ' '.join(_NOW.sub('', part.casefold()).split()).removeprefix("so ")
    if active := _ACTIVE.fullmatch(head):
        return _stage(active[1])
    if relation in ('通过', '结束', '完成', '完毕', '过关'):
        head += relation
    if m := _DONE.fullmatch(head) or (relation and _FUTURE.fullmatch(head)):
        return _stage(m[1], after=True)
    if m := _COMPLETED.fullmatch(head):
        return _stage(m[1] or m[2], after=True)
    if m := _STARTED.fullmatch(head) or _ONGOING.fullmatch(head) or _ENTER.fullmatch(head):
        name = m[1].partition(" and ")[0].partition(" with ")[0]
        if m.re is _ONGOING:
            name = name.removesuffix("当中").removesuffix("中")
        if not _PATH.search(name) and not re.match(r'^\w+ing (?:the|a|an|our|this|that) ', name):
            return _stage(name)
    if relation and relation != 'once':
        if relation in ('时', '期间', '中', '里', '当中'):
            part = re.sub(r'(?:(?:进行|开展)(?:的?过程)?|的过程|(?<=窗口)开放)$', '', part)
        return _stage(part, after=relation in ('after', 'until', '后', '通过', '结束', '完成', '过关'))
    return ''


def conditions(claim):
    """Expand explicit conjunctions identically in requirements and completion reports."""
    if not claim.startswith('after '):
        return (claim,)
    name = claim[6:]
    if name.startswith('both ') and ' and ' in name:
        parts = name[5:].split(' and ')
    elif '、' in name or name.endswith(('都', '均')):
        parts = re.split(r'、|和|与|以及', name.rstrip('都均'))
    else:
        return (claim,)
    return tuple(_predicate(s, 'after') for s in parts) if all(parts) else (claim,)


def declarations(sentence):
    """A named stage and unrelated activity can occur in the same sentence."""
    if _INDIRECT.search(sentence):
        return ()
    # Coordinators can attach several observations to a single update.
    parts = []
    for fragment in re.split(r"[,，—:：]", sentence):
        if fragment.strip().casefold().startswith('both '):
            parts.append(fragment)
        else:
            parts.extend(re.split(r"\band\s+(?!(?:has |been )?(?:passed|cleared|completed)\b)", fragment, flags=re.I))
    claims = []
    for part in parts:
        if _IF.search(part.strip()):
            break
        if _NEGATED.search(part.casefold()):
            continue
        part = re.sub(r'^(?:[\w-]+ ){1,3}(?:just )?(?:confirmed|verified) (?:that )?', '', part.strip(), flags=re.I)
        part = re.sub(r'\s+as of\s+', ' ', part, flags=re.I)
        if claim := _predicate(part):
            # Unqualified activity can match a named stage, but an unrelated
            # "started checking figures" does not end a known review stage.
            transition = not _WORK.search(part) or bool(_STAGE_MARK.search(part))
            claims.extend((value, transition) for value in conditions(claim))
    return claims


def milestone(left, right):
    clause = left + right
    if _MUTATION.search(clause):
        if m := _BEFORE.fullmatch(left) or _BEFORE.fullmatch(right):
            return _stage(m[1] or m[2], after=True)
        if m := _GATE.search(clause):
            if _MUTATION.search(clause, 0, m.start()) or _MUTATION.search(clause, m.end()):
                return _predicate(m[1], m[2] or '时')
        if m := _LATER.match(clause):
            return _predicate(m[1])
    if m := _LEADING.fullmatch(left):
        return _predicate(m[2], m[1].lower())
    if m := _WAIT.search(left):
        return _predicate(m[1], 'until')
    # A coordinating clause can introduce a reservation. It must not turn
    # into an unconditional override in intent().
    left = re.sub(r'^(?:so|then|therefore)\s+', '', re.split(r'[:,]', left)[-1].strip(), flags=re.I)
    edits = _EDITS.search(left)
    right = right.partition("—")[0].strip()
    if edits and (m := _LIMITED.fullmatch(right)) and (';' in right or _TIME_NOUN.search(m[1])):
        return _stage(m[1])
    if m := _EVENT.match(right):
        verb, when = m[1].casefold(), m[2].lower()
        if when == 'inside' and _LOCATION.search(m[3]):
            return ''
        words = set((left.casefold() + ' ' + verb).split())
        if when == 'until' and _UNTIL.search(left + " " + verb) and (
                _PASSIVE.search(left.casefold() + ' ' + verb) or edits or _NEGATIVE.search(left)
                or re.search(rf'\b{_EN}(?:s|es)?$', left, re.I) or {'alone', 'untouched', 'unchanged', 'intact'} & words):
            return _predicate(m[3], when)
        action = _PASSIVE.search(verb) or edits or _DIRECT.fullmatch(left) or _PERMISSION.fullmatch(left)
        if action and (_EXCLUSIVE & words or (when in ('after', 'once') and {'may', 'can', 'allowed', 'editable', 'permitted'} & words)):
            return _predicate(m[3], when)
    return ''
