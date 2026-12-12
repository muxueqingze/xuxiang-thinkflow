"""Changes between persisted session snapshots; strings and lists keep their prefix."""


def snapshot_tree(value):
    """Match JSON's independent containers even if two SDK fields share a list or dict."""
    if isinstance(value, dict):
        return {k: snapshot_tree(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [snapshot_tree(v) for v in value]
    return value


def _window_changes(before, after, path, identity):
    """Slide past old IDs and receipts using the existing delete and tail operations.

    Indices in the journal are positions in the list *after* preceding deletes.
    Pinned evidence can leave several separate gaps in an otherwise ordered window.
    """
    old = new = 0
    while old < len(before) and new < len(after):
        previous, current = before[old], after[new]
        if previous != current:
            if identity and current.get(identity):
                match = next((i for i in range(old, len(before))
                              if before[i].get(identity) == current[identity]), None)
                if match is None:
                    break
            else:
                try:
                    match = before.index(current, old + 1)
                except ValueError:
                    break
            for _ in range(match - old):
                yield [[*path, new], "delete"]
            old = match
            if before[old] != current:
                yield from snapshot_changes(before[old], current, (*path, new))
        old += 1
        new += 1
    if old < len(before) or new < len(after):
        yield [list(path), "tail", new, after[new:]]


def snapshot_changes(before, after, path=()):
    if isinstance(before, dict) and isinstance(after, dict):
        for key in before.keys() - after.keys():
            yield [list((*path, key)), 'delete']
        for key, value in after.items():
            if key not in before:
                yield [list((*path, key)), 'set', value]
            elif before[key] != value:
                # Let container equality skip unchanged output maps and
                # retained history in C, before allocating paths or generators.
                yield from snapshot_changes(before[key], value, (*path, key))
    elif isinstance(before, list) and isinstance(after, list):
        if path in (("context", "records"), ("executed_ids",), ("desktop", "transcript")):
            identity = {("context", "records"): "evidence_ref", ("desktop", "transcript"): "id"}.get(path)
            yield from _window_changes(before, after, path, identity)
            return
        common = 0
        while common < min(len(before), len(after)) and before[common] == after[common]:
            common += 1
        if common != len(before) or common != len(after):
            yield [list(path), 'tail', common, after[common:]]
    elif before != after:
        if isinstance(before, str) and isinstance(after, str) and before and after.startswith(before):
            yield [list(path), 'append', after[len(before):]]
        else:
            yield [list(path), 'set', after]


def apply_changes(snapshot, changes):
    for path, operation, *values in changes:
        parent = snapshot
        for key in path[:-1]:
            parent = parent[key]
        key = path[-1]
        if operation == 'delete':
            del parent[key]
        elif operation == 'tail':
            parent[key][values[0]:] = snapshot_tree(values[1])
        elif operation == 'append':
            parent[key] += values[0]
        elif operation == 'set':
            parent[key] = snapshot_tree(values[0])
        else:
            raise ValueError(f'Unknown session change: {operation}')
