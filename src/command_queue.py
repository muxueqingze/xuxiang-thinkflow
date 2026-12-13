"""One failure policy for native batches and streamed commands, in model order."""

import asyncio
from collections import deque

from .executor import ExecutionResult
from .parser import Command
from .tool_registry import TOOL_FLOW_CONFIRM


class CommandBatch:
    """Independent reads can finish together up to the first dependent operation."""

    def __init__(self):
        self.failed = False
        self.stop = asyncio.Event()

    def skips(self, independent: bool) -> bool:
        return self.stop.is_set() or (self.failed and not independent)

    def finish(self, result: ExecutionResult, independent: bool):
        if not result.success:
            self.failed = True
            if not independent or result.status == "unknown":
                self.stop.set()


class CommandExecutionQueue:
    """One FIFO per response. A result boundary waits for the same worker."""

    def __init__(self, execute, context, tool_registry, *, check_cancellation, on_start, on_done):
        self._execute = execute
        self._context = context
        self._tools = tool_registry
        self._on_start = on_start
        self._on_done = on_done
        self._pending: deque[Command] = deque()
        self._worker: asyncio.Task | None = None
        self.batch = CommandBatch()
        self._check_cancellation = check_cancellation

    @property
    def confirmed(self) -> bool:
        return (self._worker is None or self._worker.done()) and not self.batch.failed and not self.batch.stop.is_set()

    async def dispatch(self, commands: list[Command]) -> int:
        """Queue the full delta. Return the length of its executable prefix."""
        if not commands:
            return 0
        for count, command in enumerate(commands, 1):
            if command.need_result or self._tools.flow(command.tool) == TOOL_FLOW_CONFIRM:
                command.need_result = True
                break
        self._pending.extend(commands)
        if self._worker is None or self._worker.done():
            if self._worker is not None:
                self._worker.result()
            self._worker = asyncio.create_task(self._run())
        if command.need_result:
            await self.drain()
        return count

    async def _run(self):
        feedback = False
        try:
            while self._pending:
                self._check_cancellation()
                command = self._pending.popleft()
                if feedback:
                    self.skip(command, "Skipped because an earlier command requires feedback before continuing; "
                                       "no side effect was executed.")
                    continue
                feedback = command.need_result
                independent = self._tools.information_only(command.tool)
                if self.batch.skips(independent):
                    result = self.skip(command, "Skipped because an earlier queued command failed; "
                                                "no side effect was executed.")
                else:
                    self._on_start(command)
                    try:
                        result = await self._execute(command)
                    finally:
                        self._on_done(command)
                self.batch.finish(result, independent)
        except BaseException:
            # Wake a stream waiting for its next byte. drain() propagates the exception.
            self.batch.stop.set()
            raise

    async def drain(self):
        if self._worker is not None:
            await self._worker

    async def abort(self):
        """Record the active command's settlement before omitting later work."""
        waiting, self._pending = self._pending, deque()
        if self._worker is not None:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
        for command in waiting:
            self.skip(command, "Cancelled before execution; no side effect was executed.")

    def skip(self, command: Command, reason: str) -> ExecutionResult:
        result = ExecutionResult(False, command.tool, path=command.path or "", error=reason, status="skipped")
        self._context.record(command, result, flow=self._tools.flow(command.tool),
                             risk=self._tools.risk(command.tool))
        return result
