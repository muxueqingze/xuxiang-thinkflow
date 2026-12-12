"""Only actual delivery of an exact grep hit authorizes the returned characters."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from src.agent_loop import AgentConfig, AgentLoop
from src.provider import ProviderConfig
from test_anthropic_roundtrip import EventStream, block_events, finish
from test_native_write_fallback import native, response


class SearchFeedback(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='tf-search-feedback-'))).resolve()
        self.path = self.root / 'values.txt'
        self.path.write_bytes('隐藏\r\n唯一一行 117  \r\n旁行\r\n'.encode())

    async def test_unique_result_on_each_wire_is_delivered_before_grant(self):
        args = {'path': '.', 'pattern': '唯一一行'}
        tag = '<tf-grep id="1">' + json.dumps(args, ensure_ascii=False) + '</tf-grep>'
        blocks = block_events(0, {'type':'tool_use','id':'q','name':'grep','input':{}},
                              [{'type':'input_json_delta','partial_json':json.dumps(args)}])
        done = block_events(0, {'type':'text','text':'Done.'})
        for wire, replies in [
            ('text', [response(tag), response('Done.')]),
            ('openai', [response(tools=[native('q', 'grep', **args)]), response('Done.')]),
            ('anthropic', [httpx.Response(200,stream=EventStream(blocks+finish('tool_use'))),
                           httpx.Response(200,stream=EventStream(done+finish()))]),
        ]:
            with self.subTest(wire=wire):
                requests=[]
                def receive(request):
                    requests.append(json.loads(request.content))
                    if len(requests)==2:
                        self.assertTrue(a.executor.has_pending_reads)
                        snapshot=a.executor.snapshot_read_baselines()
                        self.assertFalse(snapshot['full'])
                        self.assertTrue(all(not x['ranges'] for x in snapshot['partial'].values()))
                    return replies[len(requests)-1]

                self.path.write_bytes('隐藏\r\n唯一一行 117  \r\n旁行\r\n'.encode())
                config=ProviderConfig(base_url='https://fixture.invalid', model='fixture', max_tokens=1024,
                            format='anthropic' if wire=='anthropic' else 'openai',enable_native_tools=wire!='text')
                client=httpx.AsyncClient(base_url=config.base_url,transport=httpx.MockTransport(receive))
                with patch.object(AgentLoop, '_new_http_client', return_value=client):
                    a=AgentLoop(AgentConfig(cwd=str(self.root),provider=config),event_sink=lambda _:None)
                self.addAsyncCleanup(a.close)
                await a.run('Find a value.')
                self.assertEqual(len(requests),2)
                delivery=json.dumps(requests[-1]['messages'],ensure_ascii=False)
                self.assertIn('唯一一行 117',delivery)
                self.assertIn('Exact edit',delivery)
                self.assertNotIn('隐藏',delivery)
                self.assertNotIn('_thinkflow_reads',delivery)
                self.assertFalse(a.executor.has_pending_reads)
                for attempt in ('117  ','旁行'):
                    denied=await a.tool_registry.execute('edit',{'path':self.path.name,'old_text':attempt,'new_text':'X'})
                    self.assertFalse(denied.success)
                granted=await a.tool_registry.execute('edit',{'path':self.path.name,'old_text':'117','new_text':'129'})
                self.assertTrue(granted.success,granted.error)
                self.assertEqual(self.path.read_bytes(),'隐藏\r\n唯一一行 129  \r\n旁行\r\n'.encode())

    async def test_search_and_same_response_blind_edit_do_not_cross_the_boundary(self):
        first = '<tf-grep id="1">{"path":".","pattern":"唯一一行"}</tf-grep>'
        edit = '<tf-edit id="2" path="values.txt"><old>117</old><new>129</new></tf-edit>'
        script=[response(first+edit), response(edit.replace('"2"', '"3"')+'Done.')]
        requests=[]
        def receive(request):
            requests.append(json.loads(request.content))
            if len(requests)==2:
                self.assertIn(b'117',self.path.read_bytes())
                self.assertTrue(a.executor.has_pending_reads)
            return script.pop(0)
        client=httpx.AsyncClient(base_url='https://fixture.invalid', transport=httpx.MockTransport(receive))
        with patch.object(AgentLoop, '_new_http_client', return_value=client):
            a=AgentLoop(AgentConfig(cwd=str(self.root),provider=ProviderConfig(model='fixture')),event_sink=lambda _:None)
        self.addAsyncCleanup(a.close)
        await a.run('Find and change.')
        self.assertEqual([r.status for r in a.context.records],['success','conflict','success'])
        self.assertEqual(len(requests),2)
        self.assertIn(b'129',self.path.read_bytes())
