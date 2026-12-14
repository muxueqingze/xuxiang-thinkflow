"""Small, inspectable task plan with explicit execution evidence references."""
from __future__ import annotations

import copy
import re


PLAN_SCHEMA = {
    'type': 'object',
    'properties': {
        'explanation': {'type': 'string', 'maxLength': 2000, 'description': '当前计划或变更原因'},
        'steps': {'type': 'array', 'maxItems': 20, 'items': {
            'type': 'object', 'properties': {
                'id': {'type': 'string', 'pattern': '^[A-Za-z0-9_-]{1,64}$'},
                'title': {'type': 'string', 'minLength': 1, 'maxLength': 200},
                'acceptance': {'type': 'string', 'minLength': 1, 'maxLength': 1000, 'description': '可判定的验收条件'},
                'status': {'type': 'string', 'enum': ['pending', 'in_progress', 'completed', 'blocked']},
                'evidence': {'type': 'array', 'maxItems': 20,
                             'items': {'type': 'string', 'minLength': 1, 'maxLength': 128},
                             'description': '成功回执的短引用receipt:N或完整id；completed至少一个，保存时转换为完整id'}},
            'required': ['id', 'title', 'acceptance', 'status', 'evidence'], 'additionalProperties': False}},
        'context': {
            'type': 'object',
            'description': '换阶段或关键决定变化时更新必要工作上下文，省略沿用，提供对象整体替换，{}清空。文件用于导航，已读版本可在新要求时核对变化。',
            'properties': {
                'summary': {'type': 'string', 'maxLength': 2000},
                'decisions': {'type': 'array', 'maxItems': 10,
                              'items': {'type': 'string', 'maxLength': 500}},
                'files': {'type': 'array', 'maxItems': 10, 'items': {
                    'type': 'object', 'properties': {
                        'path': {'type': 'string', 'minLength': 1, 'maxLength': 1000},
                        'note': {'type': 'string', 'maxLength': 500}},
                    'required': ['path', 'note'], 'additionalProperties': False}},
            }, 'additionalProperties': False,
        },
    }, 'required': ['explanation', 'steps'], 'additionalProperties': False,
}


_FIELDS = PLAN_SCHEMA['properties']
_STEP = _FIELDS['steps']['items']['properties']
_CONTEXT = _FIELDS['context']['properties']
_FILE = _CONTEXT['files']['items']['properties']
_REF_LIMIT = _STEP['evidence']['items']['maxLength']


def _text(value, name, schema):
    limit = schema['maxLength']
    if not isinstance(value, str) or (schema.get('minLength') and not value.strip()) or len(value) > limit:
        kind = '非空文本' if schema.get('minLength') else '文本'
        raise ValueError(f'{name}须为{kind}，最多{limit}字符。')


def _items(value, name, schema):
    if not isinstance(value, list):
        raise ValueError(f'{name}须为数组，空数组写 []。')
    if len(value) > schema['maxItems']:
        raise ValueError(f"{name}最多{schema['maxItems']}项。")
    return value


def validate_plan(value, *, records=None, previous=None):
    if (not isinstance(value, dict) or not {'explanation', 'steps'} <= set(value)
            or set(value) - _FIELDS.keys()):
        raise ValueError('计划必须包含explanation与steps。')
    _text(value['explanation'], '计划说明', _FIELDS['explanation'])
    value = copy.deepcopy(value)
    if 'context' not in value and previous is not None and 'context' in previous:
        value['context'] = copy.deepcopy(previous['context'])
    if 'context' in value:
        _validate_context(value['context'])
    steps = _items(value['steps'], 'steps', _FIELDS['steps'])
    seen, active = set(), 0
    for step in steps:
        if not isinstance(step, dict) or step.keys() != _STEP.keys():
            raise ValueError('每个步骤须仅含 ' + '、'.join(_STEP) + '，未完成时 evidence 可用 []。')
        if not isinstance(step['id'], str) or not re.fullmatch(_STEP['id']['pattern'], step['id']) or step['id'] in seen:
            raise ValueError('每项步骤须有唯一id。')
        seen.add(step['id'])
        for field in ('title', 'acceptance'):
            _text(step[field], '步骤' + field, _STEP[field])
        if step['status'] not in _STEP['status']['enum']:
            raise ValueError('计划步骤状态无效。')
        active += step['status'] == 'in_progress'
        evidence = _items(step['evidence'], 'evidence', _STEP['evidence'])
        if any(not isinstance(e, str) or not 1 <= len(e) <= _REF_LIMIT for e in evidence):
            raise ValueError(f'evidence 每项须为不超过{_REF_LIMIT}字符的非空回执引用。')
        if step['status'] == 'completed' and not evidence:
            raise ValueError('完成项必须引用成功工具回执，不能只凭口头宣称完成。')
    if active > 1:
        raise ValueError('一次最多一个正在执行的步骤。')
    if records is not None and any(step['evidence'] for step in steps):
        _normalize_evidence(steps, records, previous)
    return value


def _normalize_evidence(steps, records, previous):
    """Resolve references only after shape checks and only for plans that cite a receipt."""
    old = {step['id']: step for step in (previous or {}).get('steps', [])}
    aliases, identifiers = {}, {}
    for record in records:
        if reference := getattr(record, 'evidence_ref', ''):
            aliases.setdefault(reference, []).append(record)
        identifiers.setdefault(record.id, []).append(record)

    def usable_alias(record):
        ref = getattr(record, 'evidence_ref', '')
        return (record.status == 'success' and 1 <= len(record.id) <= _REF_LIMIT
                and len(aliases.get(ref, ())) == 1
                and all(candidate is record for candidate in identifiers.get(ref, ())))

    def invalid_evidence(references):
        # A bare number still means a command id. Show a possible receipt
        # explicitly, alongside distinct operations even after a long read batch.
        recent = {}
        by_tool = {}
        for record in reversed(records):
            if record.tool != 'update_plan' and usable_alias(record):
                recent[record.evidence_ref] = record
                by_tool.setdefault(record.tool, record.evidence_ref)
        matches = (f"receipt:{ref}" for ref in references if ref.isdecimal())
        ranked = dict.fromkeys((*matches, *by_tool.values(), *recent))
        choices = []
        for reference in ranked:
            if reference not in recent:
                continue
            record = recent[reference]
            path = ' '.join((getattr(record, 'dest', None) or getattr(record, 'path', None) or '').split())
            path = path if len(path) <= 60 else '…' + path[-59:]
            identity = f" (id={record.id})" if record.id.isdecimal() else ""
            choices.append(f'{reference}/{record.tool}' + (f'/{path}' if path else '') + identity)
            if len(choices) == 6:
                break
        invalid = ', '.join(dict.fromkeys(references))
        available = ', '.join(choices) or '无'
        return ValueError('无效或有歧义的工具回执引用：' + invalid + '。最近成功回执：' + available)

    for step in steps:
        prior = old.get(step['id'])
        normalized, invalid = [], []
        completed = step['status'] == 'completed'
        unchanged = prior == step and completed
        for reference in step['evidence']:
            candidates = aliases.get(reference)
            if candidates:
                # A failed alias must not borrow success from another receipt of the same id.
                record = candidates[0]
                if not usable_alias(record):
                    invalid.append(reference)
                normalized.append(record.id)
            else:
                if reference.startswith('receipt:') and reference not in identifiers and not unchanged:
                    invalid.append(reference)
                normalized.append(reference)
            if completed and any(r.tool == 'update_plan' and r.status == 'success'
                                 for r in candidates or identifiers.get(reference, ())):
                raise ValueError(f'{reference} 只保存了计划，不能用 update_plan 自证完成。请引用实际执行或核验的成功回执。')
        if invalid:
            raise invalid_evidence(invalid)
        step['evidence'] = normalized
        if not completed or prior == step:
            continue
        if (prior and prior['status'] == 'completed'
                and prior['acceptance'].strip() != step['acceptance'].strip()
                and set(normalized) <= set(prior['evidence'])):
            raise ValueError(f"步骤 {step['id']} 的验收条件已变更，请补充新条件下的成功回执，或先将步骤改为进行中。")
        invalid = [ref for ref in normalized if not any(r.status == 'success' for r in identifiers.get(ref, ()))]
        if invalid:
            raise invalid_evidence(invalid)


def _validate_context(context):
    if not isinstance(context, dict) or context.keys() - _CONTEXT.keys():
        raise ValueError('context仅接受summary、decisions、files。')
    if 'summary' in context:
        _text(context['summary'], 'context.summary', _CONTEXT['summary'])
    for field in ('decisions', 'files'):
        if field not in context:
            continue
        spec = _CONTEXT[field]
        for item in _items(context[field], 'context.' + field, spec):
            if field == 'decisions':
                _text(item, 'context.decisions', spec['items'])
            else:
                if not isinstance(item, dict) or item.keys() != _FILE.keys():
                    raise ValueError('context.files每项须包含path与note。')
                for name, rule in _FILE.items():
                    _text(item[name], 'context.files.' + name, rule)
