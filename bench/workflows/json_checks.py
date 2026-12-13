"""Independent JSON oracle for file and reply comparisons."""
import json


def _unique(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON key")
    return fields


def matches_json(data: str | bytes, expected: dict) -> bool:
    try:
        value = json.loads(data, object_pairs_hook=_unique)
    except ValueError:
        return False
    # Formatting and object-key order may differ. Scalar types and array order must not.
    return json.dumps(value, sort_keys=True) == json.dumps(expected, sort_keys=True)
