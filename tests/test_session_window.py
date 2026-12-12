"""Compatibility and scaling of the normal incremental checkpoint format."""
from copy import deepcopy
import json
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from src.session import SessionStore
from src.session_delta import apply_changes, snapshot_changes


class SessionWindowTests(unittest.TestCase):
    def test_rolling_receipts_preserve_plan_holes_and_injection_status(self):
        rows = [dict(id=str(i), evidence_ref=f'receipt:{i}', injected=0, stdout='z'*3000) for i in range(1,301)]
        before = dict(context=dict(records=rows),executed_ids=[row['id'] for row in rows])
        kept = [*rows[:1], rows[4], *rows[8:]]
        after = dict(context=dict(records=deepcopy(kept)),executed_ids=before['executed_ids'][5:]+["new"])
        after['context']['records'][1]['injected'] = 1
        after['context']['records'][-1]['injected'] = 1
        changes = list(snapshot_changes(before, after))
        self.assertLess(len(json.dumps(changes)), 1500)
        self.assertLessEqual({c[1] for c in changes}, {'set','delete','append','tail'})
        recovered = deepcopy(before)
        apply_changes(recovered, json.loads(json.dumps(changes)))
        self.assertEqual(recovered, after)

    def test_applied_window_does_not_mutate_other_store_or_published_snapshot(self):
        with tempfile.TemporaryDirectory() as d:
            target = str(Path(d)/'live.json')
            selected = SessionStore(target)
            initial = dict(session_id='stable',context=dict(records=[dict(id="1", evidence_ref="receipt:1",status="success")]),
                           executed_ids=["1","2"])
            selected.save(initial,history=False)
            published = selected.load()
            store = SessionStore(str(Path(d)/'else.json'))
            store.adopt(selected)
            data = deepcopy(initial)
            for i in range(3,28):
                data['executed_ids'] = data['executed_ids'][1:]+[str(i)]
                data['context']['records'].append(dict(id=str(i), evidence_ref=f"receipt:{i}",status="success"))
                store.save(data,history=False,incremental=True)
            expected = deepcopy(data)
            data['context']['records'][-1]['status'] = 'external'
            self.assertEqual(selected._saved_snapshot, initial)
            self.assertEqual(published, initial)
            self.assertEqual(store._saved_snapshot,expected)
            self.assertEqual(SessionStore(target).load(),expected)
            with store.changes_path.open("ab") as stream:
                stream.write(b'{"checkpoint":"partial')
            self.assertEqual(SessionStore(target).load(),expected)

    def test_sdk_aliases_in_checkpoint_and_increment_do_not_corrupt_later_journal(self):
        for appended in (True, False):
            with self.subTest(appended=appended), tempfile.TemporaryDirectory() as folder:
                store = SessionStore(str(Path(folder) / 'active.json'))
                shared = {}
                records = [dict(id=str(i),evidence_ref=f"receipt:{i}",output_refs=shared) for i in (1,2)]
                value = dict(session_id="s", context=dict(records=[] if appended else records))
                store.save(value, history=False)
                if appended:
                    value['context']['records'] = records
                    store.save(value, history=False, incremental=True)
                value = json.loads(json.dumps(value))
                value["context"]["records"][0]["output_refs"]["stdout"] = "receipt:1:stdout"
                store.save(value, history=False, incremental=True)
                value["turn_count"] = 2
                store.save(value, history=False, incremental=True)
                self.assertEqual(SessionStore(str(store.path)).load(), value)

    def test_growth_appends_only_new_transcript_and_rotates_at_the_next_save(self):
        with tempfile.TemporaryDirectory() as folder:
            store = SessionStore(str(Path(folder) / 'active.json'))
            text = dict(id='stable',role='assistant',content='intro')
            value = dict(session_id='s', desktop=dict(transcript=[text]),
                         messages=[dict(role='user', content='[THINKFLOW COMPACTED CONTEXT]')],
                         conversation=dict(requests=[dict(text="Build the new menu")]))
            store.save(value,history=False)
            self.assertEqual(store.inspect(store.path)['start'], "Build the new menu")
            for _ in range(64):
                text['content'] += 'x'*2048
                store.save(value,history=False,incremental=True)
            self.assertLess(store.changes_path.stat().st_size, 150000)
            self.assertEqual(SessionStore(str(store.path)).load(),value)
            with patch('src.session.MAX_CHANGE_LOG_BYTES', 100000):
                value['turn_count'] = 3
                store.save(value,history=False,incremental=True)
            self.assertEqual(store.changes_path.stat().st_size, 0)
            self.assertEqual(SessionStore(str(store.path)).load(),value)
