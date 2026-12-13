"""Test scheduling with the real desktop service and file stores."""
import copy
import unittest
from unittest.mock import patch

from src import desktop_service
from src.context import ContextManager
from src.output_store import OutputStore
from src.usage_tracker import SessionUsage


class FakeAgent:
    """Fake scheduling only; desktop persistence, dispatch and approval stay real."""

    def __init__(self, config, event_sink, approval_handler, runner=None, steering_source=None):
        self.steering_source = steering_source
        self.config = desktop_service.build_agent_config(config, system_prompt='', cwd='.')
        self.sink = event_sink
        self.approval_handler = approval_handler
        self.runner = runner
        self.messages = []
        self.context = ContextManager()
        self.outputs = OutputStore()
        self.output_secrets = set()
        self.usage = SessionUsage(label="desktop-test")
        self.last_error = ""
        self.closed = False
        self.compactions = 0

    async def run(self, prompt, *, user_request=None, attachment_paths=()):
        self.stopped_reason = "completed"
        self.messages.append({"role": "user", "content": prompt})
        if self.runner:
            await self.runner(self, prompt)
        else:
            self.messages.append({"role": "assistant", "content": "本地回复"})
            self.sink({"type": "text_delta", "text": "本地回复"})

    def to_snapshot(self):
        return copy.deepcopy({"version": 1, "messages": self.messages,
                              "context": self.context.to_dict(), "outputs": self.outputs.to_dict(),
                              "usage": self.usage.to_dict(),
                              "executed_ids": [], "turn_count": 0})

    def load_snapshot(self, snapshot):
        self.messages = copy.deepcopy(snapshot.get("messages", []))
        self.context = ContextManager.from_dict(snapshot.get("context", {}))
        self.outputs.load(snapshot.get("outputs", {}))
        self.usage = SessionUsage.from_dict(snapshot.get("usage", {}))

    def bind_output_store(self, directory):
        self.outputs.bind(directory)

    def set_output_secrets(self, secrets):
        self.output_secrets.update(key for key in secrets if key)

    def message_stats(self):
        return {"messages": len(self.messages), "chars": sum(len(m.get("content", "")) for m in self.messages),
                "compactions": self.compactions}

    def compact(self, force=False):
        self.compactions += bool(force)

    async def close(self):
        self.outputs.close()
        self.closed = True


class DesktopFixture(unittest.IsolatedAsyncioTestCase):
    def install_agents(self, prompt):
        self.runner = None
        self.agents = []
        self.enterContext(patch.object(desktop_service, "resolve_system_prompt", return_value=prompt))
        self.agent_patch = patch.object(desktop_service, "create_agent", side_effect=self.create_agent)
        self.agent_patch.start()
        self.addCleanup(self.agent_patch.stop)

    def create_agent(self, config, system, cwd, *, event_sink, approval_handler, steering_source=None):
        agent = FakeAgent(config, event_sink, approval_handler, self.runner, steering_source)
        self.agents.append(agent)
        return agent
