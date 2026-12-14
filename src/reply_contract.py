"""Explicit final-answer requirements and evidence from already verified output bytes."""
from __future__ import annotations

import csv
import io
import re
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

from .parser import decode_json


EXAMPLE = re.compile(r"不要|不用|无需|禁止|例如|如果|\b(?:not|never|don't|if|unless|sample|example)\b", re.I)
_FILE_COUNT = re.compile(r'(?:只|仅)(?:答|回复|返回|输出)文件(?:总数|数量|数)的阿拉伯数字$|'
                         r'(?:return|reply with) only the file count (?:in|as) digits$', re.I)
_VALUE = re.compile(r'^(?:(?:请|最后|最终)*[只仅](?:需)?(?:回答|回复|答|返回|输出)\s*(.{1,100}?)'
                    r'|(?:reply with|return|give|output) (?:(?:just|only) (.{1,100})|(.{1,100}) alone))$', re.I)
_NUMBER = re.compile(r'(?:(?P<integer>(?<!非)整数(?:结果|值|分数|表示|即可|输出)?|\binteger)|'
                     r'数字|数值|分值|(?:秒|分钟|小时|天|克)数|，以\w{1,10}为单位|\bcount|\bin (?:cents|milliseconds|grams))$', re.I)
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


_REPORT = re.compile(
    r'^(?:请)?(?:最后|最终|完成后|交付时)[，, ]*(?:告诉我|列出|汇报|总结|说明|说一下|给我)|'
    r'^(?:when (?:done|finished)|at the end|finally),? (?:please )?(?:report|summarize|list|tell me|describe)\b', re.I)
_CANCEL_REPORT = re.compile(r'^(?:(?:不用|无需|不要)(?:汇报|总结|说明|列出)|(?:skip|omit) (?:the )?report\b)', re.I)
_TESTS = re.compile(r'测试|验证|验收|自测|\b(?:tests?|testing|checks?|validation|verif(?:ication|ied|y))\b', re.I)
_LIMITS = re.compile(r'限制|局限|不足|未验证|风险|待办|遗留|已知问题|\b(?:risks?|limits|limitations?|caveats?|gaps?|known issues)\b', re.I)
_RESULT = re.compile(r'通过|全绿|失败|(?:已|未|没有|无法)(?:执行|运行|完成|验证|验收|测试)|'
                     r'测试(?:未|无法|没有)|\d+\s*/\s*\d+|退出码|\b(?:passed|failed|verified|checked|'
                     r'tested|ran|skipped|not run|no tests|exit code)\b', re.I)
_SECTIONS = (
    ("验证结果", _RESULT),
    ("剩余限制", re.compile(_LIMITS.pattern + r'|不支持|未覆盖|尚未|未测|只验证|仅支持|暂无问题|'
                          r'\b(?:unsupported|untested|unverified|limited to|not (?:yet )?(?:tested|covered)|none remain)\b', re.I)),
)
_INTENT = re.compile(
    r"(?:^|[，,])[\s#*>-]*(?:(?:我(?:们)?)?(?:接下来|下一步|稍后|随后|将要|准备要|打算|现在(?:先|再|去|就)?"
    r"(?=(?:同步|整理|补充?|更新|执行|运行|检查|核对|修[改正复]|验证|写|实现|添加)(?![了过已])))|我(?:们)?(?:会|将)|"
    r"(?:(?:next|now|then)[, ]+)?(?:i|we)(?:['’]ll| will| (?:am|are) going to)\b)", re.I)
_EDIT = re.compile(
    r"(?:我(?:们)?)?(?:会|将|来)?(?:先|再|继续|开始|去)?(?:把.{1,24}?)?"
    r"(?:写|补|实现|新增|添加|修[改正复]|更新|重构|创建|编写)(?!入?的|[好完了过后已])"
    r"|(?:now )?(?:write|implement|add|edit|fix|update|create|refactor)\b", re.I)
_GREEN = re.compile(r'(?:测试|验收)[，, ]*(?:已|全部|全都|均|都|成功|顺利){0,3}(?:通过|全绿)|'
                    r'\btests? (?:have |all )?pass(?:ed)?\b', re.I)
_QUALIFIED = re.compile(r'旧版|之前|此前|上次|未复验|未重跑|未重新|没有重|'
                        r'\b(?:earlier|previously|before|prior|not rerun)\b', re.I)
_MIXED = re.compile(r'(?:[1-9]\d*\s*(?:个|项|例)?\s*|测试)(?:失败|未通过)|'
                   r'\b(?:[1-9]\d*\s+(?:tests? )?|tests? )(?:failed|failing|did not pass)\b', re.I)


_ALL_TESTS = re.compile(r'(?:^|[，,:：;；])[ \t*#>-]*(?:(?:全部|所有的?)(?:单元)?(?:测试|验收)|'
                        r'(?:\d+\s*[项个]?\s*)?(?:单元)?(?:测试|验收)(?:已)?(?:全都|全部|都|均|全绿)|'
                        r'all (?:the )?(?:unit )?tests?\b)', re.I)
_NO_FAILURES = re.compile(r'(?:^|[，,：:；;])\s*(?:(?:没有|未发现|0\s*[个项]?)(?:任何)?(?:单元)?测试失败|'
                          r'(?:no|0) (?:unit )?tests? failed)\s*$', re.I)
_FAILURE = re.compile(r'(?:测试|验收|断言|用例|命令|运行|执行)(?:仍然?|出现|时)?(?:失败|未通过|报错)|'
                      r'退出码\s*[=:：]?\s*[1-9]|(?:^|[。；，,.;\n])\s*(?:失败|未通过|报错|failed\b)|'
                      r'\b(?:[1-9]\d* errors?|exit[_ ]code[ :=]*[1-9]\d*)\b', re.I)


_NOT_RUN = re.compile(
    r'(?:没(?:有)?|未|无法|不能)(?:实际|重新)?(?:执行|运行|跑|找到|发现|可用的)?(?:单元|项目|完整)?测试(?!失败)|'
    r'测试(?:未|无法|没有)(?:执行|运行|跑)|未复验|未重跑|\b(?:not rerun|no (?:current |passing )?(?:unit )?tests?(?! fail)|only help|'
    r'(?:new|current|latest|updated|final) (?:version|build|changes?) (?:is|are|remains?) (?:still )?untested|'
    r'tests? (?:were |could |have )?not (?:been |be )?(?:run|executed)|'
    r"(?:did not|didn't|could not|couldn't|unable to) (?:test|run (?:the )?tests?))\b", re.I)


_RERUN = re.compile(r'(?:之?后再?|再)(?:重跑|重新运行|复测|复验)(?:一遍|一下)?(?:整套|全套|全部|所有)?(?:项目|回归|单元)?(?:测试|用例)?$')
_SOURCE_STEP = re.compile(r'^(?:我(?:们)?)?先(?:取|读|看|查看|读取|获取|核对|定位|查找)\w{0,12}?(?:原文|源码|源文件|实现|上下文|位置)$')


def promises_edit(answer):
    """Only an explicit commitment at the end of a progress update."""
    parts = re.split(r'[。！？；\n]|[.!?;](?=\s|$)', answer.rstrip(" \t\r\n。.!！"))
    tail = parts[-1].strip()
    # Short action sequences may omit the subject. Require the edit as well
    # as its next action, so an isolated failure or suggestion can stand.
    if _EDIT.match(tail) and _RERUN.search(tail) and not EXAMPLE.search(tail):
        return True
    if len(parts) > 1 and _SOURCE_STEP.fullmatch(tail):
        if pending := re.match(r'^(?:还|接下来)?(?:要|需要|待)(\w{1,12}?)的是', parts[-2].strip()):
            return bool(_EDIT.fullmatch(pending[1]))
    intent = _INTENT.search(tail)
    if not intent or EXAMPLE.search(tail) or re.search(r"需要|等待|等你|待你|再说|\b(?:after|when|once|later)\b", tail, re.I):
        return False
    if intent.start() and not _RESULT.search(tail[:intent.start()]):
        return False
    return bool(_EDIT.match(tail[intent.end():].lstrip()))


def reported_tests(answer):
    # A different sentence may discuss an older build or an untested platform.
    scope = ""
    for part in re.split(r'[。！？\n]|[.!?](?=\s|$)', answer or ""):
        if _NO_FAILURES.search(part):
            return "all"
        if _GREEN.search(part) and not (_QUALIFIED.search(part) or _MIXED.search(part)):
            if _ALL_TESTS.search(part):
                return "all"
            scope = "latest"
    if scope:
        return scope
    if _NOT_RUN.search(answer):
        return "unrun"
    return "failed" if _MIXED.search(answer) or _FAILURE.search(answer) else ""


def reply_phrases(sentence, parts):
    # A requested report or a calculation may span several clauses.
    if (_REPORT.match(sentence) or (len(parts) > 1 and _VALUE.fullmatch(sentence)
                                    and _NUMBER.search(sentence) and _GIVEN_NUMBERS.search(sentence))):
        return (sentence,)
    return parts


def reply_for(phrases, paired, text, previous):
    for phrase in phrases:
        if requirement := _reply_requirement(phrase, paired, text):
            previous = requirement
        elif (_CANCEL_REPLY.search(phrase) or (previous and previous.request and _OTHER_LAYOUT.fullmatch(phrase))
              or (previous and previous.sections and _CANCEL_REPORT.search(phrase))):
            previous = None
    return previous


@dataclass(frozen=True)
class ReplyRequirement:
    description: str
    accepts: Callable[[str, int | None], bool]
    request: str = ""
    number_kind: str = ""
    sections: tuple = ()

    def missing_sections(self, answer):
        # Keep a result before a progress note. A promise names the work still
        # to do, and a dangling final heading supplies no result of its own.
        facts = []
        for part in re.split(r'[。！？；\n]|[.!?;](?=\s|$)', answer):
            if intent := _INTENT.search(part):
                part = part[:intent.start()]
            if part.strip(" \t*#>-"):
                facts.append(part)
        if facts and facts[-1].rstrip(" \t*").endswith((":", "：")):
            facts.pop()
        report = "\n".join(facts)
        return frozenset(name for name, pattern in self.sections if not pattern.search(report))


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
    if EXAMPLE.search(clause):
        return
    if _REPORT.match(clause) and _TESTS.search(clause) and _LIMITS.search(clause):
        return ReplyRequirement("验证结果及剩余限制", lambda text, _: bool(text), sections=_SECTIONS)
    if paired and _FILE_COUNT.search(clause):
        return ReplyRequirement("已交付的同名文件数，使用阿拉伯数字",
                                lambda text, n: text.isascii() and text.isdecimal() and (n is None or text == str(n)))
    if m := _VALUE.fullmatch(clause):
        label = m[1] or m[2] or m[3]
        # A list of supplied numbers does not request a list of answers.
        subject = re.sub(r'[\w./-]+\.json\b', '', label, flags=re.I)
        if _MULTIPLE.search(_GIVEN_NUMBERS.sub("", subject)) or _OTHER_LAYOUT.search(subject) or 'json' in subject.casefold():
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


def _named_field(label, name):
    key = name.casefold()
    return label.removeprefix("the ").removeprefix("current ") == key or label.endswith("的" + key)


def _addressed_cell(data, delimiter, reply, key, replacement):
    """Only a literal field and one user-identified first-column key can witness a value."""
    label = reply.description.casefold()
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
                   _named_field(label, name)]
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


# The typed literal, an actual edit and the unit in the request must agree.
# This can disprove an unconverted answer, never choose a field for the user.
_OLD = re.compile(r'旧|原来|原始|最初|上次|之前|前的|\b(?:old|previous|original|prior|before)\b', re.I)
_DERIVED = re.compile(r'计算|规则|合计|平均|差值|总额|折扣|优惠|样例|\b(?:compute|calculate|sum|average|difference|example)\b', re.I)
_AMOUNT = r'(?<![0-9.+-])(\d{1,15}(?:\.\d{1,3})?)\s*'
_UNITS = (
    (r'分值|以分为单位', _AMOUNT + '元', 'fen', 100),
    (r'\bin cents\b', r'\$\s*' + _AMOUNT + r'(?![\d.]\d)', 'cents', 100),
    (r'以毫秒为单位|\bin milliseconds\b', _AMOUNT + r'(?:秒|seconds?\b)', 'ms', 1000),
    (r'克数|以克为单位|\bin grams\b', _AMOUNT + r'(?:公斤|千克|kg\b|kilograms?\b)', 'grams', 1000),
)
_ASSIGNMENT = re.compile(r'^[ \t]*(?:[\w$]+[ \t]+){0,6}([\w$]+)[ \t]*=[ \t]*(\d+)[ \t]*;?[ \t]*\r?$', re.M)


def _scaled_edit(reply, answer, edit, data, fields):
    if not reply.number_kind or _DERIVED.search(reply.request) or len(answer) > 20:
        return False
    for unit, source, suffix, scale in _UNITS:
        if not re.search(unit, reply.description, re.I):
            continue
        amount = Decimal(answer)
        if not amount or not any(Decimal(m[1]) == amount for m in re.finditer(source, reply.request, re.I)):
            return False
        changed = amount * scale
        if changed != int(changed):
            return False
        literal = str(int(changed))
        if fields is None:
            try:
                fields = dict(_ASSIGNMENT.findall(data.decode("utf-8-sig")))
            except UnicodeDecodeError:
                return False
        suffixes = ('_' + suffix, '_' + suffix.upper(), suffix.title())
        if not any(k.endswith(suffixes) and str(v) == literal for k, v in fields.items()):
            return False
        # Another valid field can be nested, annotated or followed by a comment.
        # Any occurrence of the same number makes this inference ambiguous.
        raw = format(amount.normalize(), "f").encode("ascii")
        if re.search(rb'(?<![\d.])' + re.escape(raw) + rb'(?:\.0+)?(?![\d.])', data):
            return False
        if edit.tool == "write":
            return True
        parts = [edit.new_text] if edit.new_text is not None else [p["new_text"] for p in decode_json(edit.content)]
        return any(re.search(rf'(?<![\d.]){literal}(?![\d.])', part) for part in parts)
    return False


def value_gap(reply, answer, path, edit, data):
    """Use only a single final, verified output. Questions about prior versions are excluded."""
    label = reply.description.casefold()
    if _OLD.search(label):
        return
    suffix = path.suffix.lower()
    value = fields = None
    if delimiter := {".csv": ",", ".tsv": "\t"}.get(suffix):
        if (edit.tool != "edit" or not edit.old_text or not edit.new_text
                or re.search(r'[\r\n]', edit.old_text + edit.new_text)):
            return
        key, sep, _ = edit.old_text.partition(delimiter)
        if sep and edit.new_text.startswith(key + sep):
            value = _addressed_cell(data, delimiter, reply, key, edit.new_text)
    elif suffix == ".json":
        try:
            fields = decode_json(data)
        except (ValueError, RecursionError):
            return
        if not isinstance(fields, dict):
            return
        matches = [v for name, v in fields.items() if _named_field(label, name)]
        if len(matches) == 1 and type(matches[0]) in (str, int) and path.name.casefold() in reply.request.casefold():
            value = str(matches[0])
    if value and reply.accepts(value, None) and value != answer:
        kind = "JSON" if fields is not None else "表格"
        return f"答复与已核对{kind}中的指定字段不符。只回复{reply.description}，不要重复修改文件。"
    if _scaled_edit(reply, answer, edit, data, fields):
        return f"答复沿用了换算前的量，交付文件中已有换算后的值。请核对单位，只答{reply.description}，不要重复修改文件。"
