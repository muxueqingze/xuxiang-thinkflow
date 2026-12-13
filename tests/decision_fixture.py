"""SDK fixture shared by execution, history and session tests."""
from pathlib import Path
import tempfile
import unittest

from src import create_agent
from tests.stream_fixtures import Stream, Wire, choice, scripted_client


CHECK = '<tf-check id="1">{"path":"build.log","not_contains":"ERROR:"}</tf-check>'
WRITE = '<tf-write id="2" path="ok.txt">passed</tf-write>'
SUCCESS = "ARTIFACT_CREATED"
FIXED = "Correction."


class DecisionFixture(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.log = self.root / "build.log"
        self.out = self.root / "ok.txt"
        self.log.write_bytes(b"INFO: done\n")
        self.events = []
        self.bodies = []

    async def setup_agent(self, *scripts, protocol="openai", on_event=None, **config):
        self.events.clear()
        self.bodies.clear()

        def sink(event):
            self.events.append(event)
            if on_event:
                on_event(event)

        streams = []
        for reply in scripts:
            if isinstance(reply, (Stream, Wire)):
                streams.append(reply)
            elif isinstance(reply, dict):
                streams.append(Stream(choice(reply, "stop"), "[DONE]"))
            else:
                streams.append(Wire(reply, protocol))

        config.setdefault("context", {"enabled": False})
        a = create_agent(dict(base_url="https://fixture.invalid", model="offline", max_tokens=4096,
                              provider=protocol, **config),
                         cwd=str(self.root), event_sink=sink,
                         client_factory=scripted_client(self.bodies, streams))
        self.addAsyncCleanup(a.close)
        return a

    def answer(self):
        return "".join(e["text"] for e in self.events if e["type"] == "text_delta")
