"""Kill only a disposable fixture worker, before or after its completion is durable."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src import SessionStore, create_agent
from tests.stream_fixtures import Wire, scripted_client


def agent_for(root, store, responses, sent):
    config = dict(base_url="https://fixture.invalid", model="offline", context={"enabled": False}, max_run_turns=4)
    return create_agent(config, cwd=str(root), event_sink=lambda _: None, session_store=store,
                        client_factory=scripted_client(sent, (Wire([text]) for text in responses)))


async def worker(root, boundary):
    store = SessionStore(str(root/"session.json"),cwd=str(root))
    agent = agent_for(root, store, ['<tf-append id="1" path="ledger.txt">A</tf-append>Done.'], [])

    def exit_at_boundary(event):
        if event["type"] == "tool_completed" and event["success"]:
            os._exit(71)

    # Both windows are after the real write. Only one is after the durable observer.
    if boundary == 'committed':
        agent.events.observers.append(exit_at_boundary)
    else:
        agent.events.observers.insert(0, exit_at_boundary)
    await agent.run("Append A to the log.")


class CrashHandoffTests(unittest.IsolatedAsyncioTestCase):
    async def test_interrupt_before_and_after_receipt(self):
        for boundary in ("committed","uncertain"):
            with self.subTest(boundary=boundary), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                result = await asyncio.to_thread(subprocess.run,
                    [sys.executable,"-B",str(Path(__file__).resolve()),"--fixture",str(root),boundary],
                    env={**os.environ,"THINKFLOW_HOME":str(root/"home")}, timeout=30,capture_output=True)
                self.assertEqual(result.returncode,71,result.stderr)
                self.assertEqual((root/"ledger.txt").read_bytes(),b"A")
                store = SessionStore(str(root/"session.json"),cwd=str(root))
                snapshot = store.load()
                sent = []
                b = agent_for(root, store, ['<tf-read id="2" path="ledger.txt"/>',
                                            '<tf-append id="3" path="ledger.txt">B</tf-append>OK.'], sent)
                try:
                    b.load_snapshot(snapshot)
                    b.compact(force=True)
                    info = b.unfinished_request()
                    key = 'recent_writes' if boundary=='committed' else 'unknown'
                    self.assertEqual(info[key], ["receipt:1"])
                    self.assertEqual(info["reason"], "interrupted")
                    self.assertEqual(b.conversation.original_text("request:1"),"Append A to the log.")
                    await b.run("Check the log. If it has A, append only B.")
                    wire = json.dumps(sent[0],ensure_ascii=False)
                    self.assertIn("[PREVIOUS TASK]",wire)
                    self.assertIn(key,wire)
                    self.assertEqual(len(sent),2)
                    self.assertEqual((root/"ledger.txt").read_bytes(),b"AB")
                    self.assertEqual(b.last_answer,"OK.")
                    self.assertNotIn("unfinished",store.load())
                    self.assertEqual([r.id for r in b.context.records],["1","2","3"])
                finally:
                    await b.close()


if __name__ == "__main__" and sys.argv[1:2] == ["--fixture"]:
    asyncio.run(worker(Path(sys.argv[2]),sys.argv[3]))
