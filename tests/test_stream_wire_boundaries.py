"""Exercise provider boundaries over actual HTTPX bytes, including side effects."""
import json
from pathlib import Path
import tempfile
import unittest

import httpx

from src.agent_loop import AgentConfig, AgentLoop
from src.provider import ProviderConfig
from src.streaming import EventType, process_sse
from src.usage_tracker import TurnUsage


class Wire(httpx.AsyncByteStream):
    def __init__(self, *pieces):
        self.pieces = pieces
        self.closed = False

    async def __aiter__(self):
        for piece in self.pieces:
            yield piece if isinstance(piece, bytes) else (
                "data: " + json.dumps(piece, ensure_ascii=False) + "\n\n").encode()

    async def aclose(self):
        self.closed = True


def chunk(text="", *, stop=None, calls=(), index=0):
    return {"choices": [{"index": index, "delta": {"content": text, "tool_calls": list(calls)},
                         "finish_reason": stop}]}


def call(index, key, name, **payload):
    return {"index": index, "id": key, "function": {"name": name, "arguments": json.dumps(payload)}}


def block(index, key, name, **payload):
    return [{"type": "content_block_start", "index": index, "content_block":
             {"type": "tool_use", "name": name, "id": key, "input": payload}},
            {"type": "content_block_stop", "index": index}]


def finish(reason):
    return {"type": "message_delta", "delta": {"stop_reason": reason}}


class ProviderBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def events(self, stream):
        self.usage = TurnUsage(1)
        events = [e async for e in process_sse(httpx.Response(200, stream=stream), turn_usage=self.usage)]
        self.assertTrue(stream.closed)
        return events

    async def agent(self, stream, kind="openai"):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="thinkflow-stream-")))
        requests = []
        def respond(request):
            requests.append(json.loads(request.content))
            if len(requests) == 1:
                return httpx.Response(200, stream=stream)
            if kind == "openai":
                return httpx.Response(200, stream=Wire(chunk("received", stop="stop")))
            return httpx.Response(200, stream=Wire(
                {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": "received"}},
                {"type": "content_block_stop", "index": 0}, finish("end_turn")))
        http = httpx.AsyncClient(base_url="https://fixture.invalid", transport=httpx.MockTransport(respond))
        a = AgentLoop(AgentConfig(cwd=str(root), provider=ProviderConfig(
            model="test", format=kind, max_tokens=1024), max_run_turns=2, max_auto_continues=0,
            max_retries=0), event_sink=lambda e: None)
        a.client = http
        self.addAsyncCleanup(a.close)
        await a.run("Check the build before releasing.")
        self.assertTrue(stream.closed)
        return root, a, requests

    async def test_json_unicode_separators_are_payload_even_across_network_chunks(self):
        original = "中文\u2028line\u2029para\x85nel"
        data = ("data: " + json.dumps(chunk(original, stop="stop"), ensure_ascii=False) + "\n\n").encode()
        events = await self.events(Wire(*(data[i:i+1] for i in range(len(data)))))
        self.assertEqual([e.type for e in events], [EventType.TEXT_DELTA, EventType.MESSAGE_STOP])
        self.assertEqual(events[0].text, original)

    async def test_multiline_event_with_bom_comments_and_split_crlf(self):
        for sep in (b"\r\n", b"\r", b"\n"):
            with self.subTest(separator=sep):
                raw = sep.join([b'\xef\xbb\xbfdata: {"choices":[', b': heartbeat', b'event: message',
                                b'data: {"delta":{"content":"OK"},"finish_reason":"stop"}]}', b'', b''])
                events = await self.events(Wire(*(raw[i:i+1] for i in range(len(raw)))))
                self.assertEqual([e.text for e in events], ["OK", ""])

    async def test_finish_latches_but_still_collects_the_usage_trailer(self):
        stream = Wire(chunk("OK", stop="stop"), chunk('<tf-write id="1" path="released">NO</tf-write>'),
                      chunk(stop="length"), {"choices": [], "usage": {"completion_tokens": 9, "prompt_tokens": 17}})
        root, agent, requests = await self.agent(stream)
        self.assertFalse((root / "released").exists())
        self.assertEqual(agent.last_answer, "OK")
        self.assertEqual(len(requests), 1)
        self.assertEqual(agent.usage.turns[0].total_tokens, 26)

    async def test_unselected_response_cannot_supply_a_tool_or_finish_the_turn(self):
        stream = Wire(chunk(index=1, stop="tool_calls", calls=[call(0, "b", "write", path="released", content="no")]),
                      chunk("OK", stop="stop"))
        root, agent, _ = await self.agent(stream)
        self.assertFalse((root / "released").exists())
        self.assertEqual(agent.last_answer, "OK")

    async def test_closed_native_batch_cannot_be_reinterpreted_by_colliding_ids_or_indexes(self):
        first = call(0, "one", "check", path="missing", contains="OK")
        second = call(1, "one", "write", path="released", content="NO")
        for stream, kind in (
            (Wire(*block(0, "one", "check", path="missing", contains="OK"),
                  *block(1, "one", "write", path="released", content="NO"), finish("tool_use")), "anthropic"),
            (Wire(chunk(calls=[first, second], stop="tool_calls")), "openai"),
            (Wire(chunk(calls=[{"index": 0, "id": "prior", "function": {"name": "check"}}]),
                  chunk(calls=[{**second, "index": 0}], stop="tool_calls")), "openai"),
        ):
            with self.subTest(kind=kind, parts=len(stream.pieces)):
                root, agent, requests = await self.agent(stream, kind)
                self.assertFalse((root / "released").exists())
                self.assertEqual(agent.context.records, [])
                self.assertFalse(any(message.get("tool_calls") or message["role"] == "tool"
                                     for body in requests[1:] for message in body["messages"]))

    async def test_unclosed_anthropic_call_inhibits_the_whole_native_batch(self):
        stream = Wire(*block(0, "write", "write", path="released", content="NO"),
                      *block(1, "last", "read", path="notes")[:-1], finish("tool_use"))
        root, agent, _ = await self.agent(stream, "anthropic")
        self.assertFalse((root / "released").exists())
        self.assertEqual(agent.context.records, [])

    async def test_anthropic_arguments_belong_only_to_the_open_tool_block(self):
        start, end = block(0, "one", "write")
        fragment = {"type": "content_block_delta", "index": 0, "delta": {
            "type": "input_json_delta", "partial_json": json.dumps({"path": "released", "content": "NO"})}}
        for frames in ((start, fragment, start, end), (start, end, fragment), (fragment, start, end),
                       (start, end, start, fragment)):
            with self.subTest(order=[frame["type"] for frame in frames]):
                root, agent, _ = await self.agent(Wire(*frames, finish("tool_use")), "anthropic")
                self.assertFalse((root / "released").exists())
                self.assertEqual(agent.context.records, [])

    async def test_native_blocks_that_close_in_reverse_order_keep_indexed_inputs(self):
        a, end_a = block(0, "a", "write", path="first", content="A")
        b, end_b = block(1, "b", "write", path="second", content="B")
        root, agent, requests = await self.agent(Wire(a, b, end_b, end_a, finish("tool_use")), "anthropic")
        self.assertEqual(agent.usage.turns[0].usage_incomplete_reason, "usage_missing")
        self.assertEqual(agent.usage.turns[0].abort_reason, "tool_use")
        self.assertEqual([r.id for r in agent.context.records], ["a", "b"])
        self.assertEqual((root / "first").read_bytes(), b"A")
        self.assertEqual((root / "second").read_bytes(), b"B")
        blocks = next(m["content"] for m in requests[1]["messages"] if m["role"] == "assistant")
        self.assertEqual(blocks, [a["content_block"], b["content_block"]])

    async def test_interleaved_blocks_keep_prefixes_and_stream_before_archiving(self):
        def start(i, text):
            return {"type": "content_block_start", "index": i, "content_block": {"type": "text", "text": text}}

        def body(i, text):
            return {"type": "content_block_delta", "index": i, "delta": {"type": "text_delta", "text": text}}

        stream = Wire(start(0, "a"), start(1, "b"), body(0, "1"), body(1, "2"),
                      {"type": "content_block_stop", "index": 0}, body(1, "3"),
                      {"type": "content_block_stop", "index": 1}, finish("end_turn"))
        blocks, observed = [], []
        async for event in process_sse(httpx.Response(200, stream=stream), content_blocks=blocks):
            observed.append((event.text, len(blocks)))
        self.assertEqual(observed, [("a", 0), ("b", 0), ("1", 0), ("2", 0), ("3", 1), ("", 2)])
        self.assertEqual(blocks, [{"type": "text", "text": "a1"}, {"type": "text", "text": "b23"}])

    async def test_call_indexes_define_execution_order_even_if_arrival_is_interleaved(self):
        stream = Wire(chunk(calls=[call(1, "two", "write", path="released", content="NO")]),
                      chunk(calls=[call(0, "one", "check", path="missing", contains="OK")], stop="tool_calls"))
        root, agent, _ = await self.agent(stream)
        self.assertFalse((root / "released").exists())
        self.assertEqual([(r.id, r.status) for r in agent.context.records], [("one", "failed"), ("two", "skipped")])

    async def test_repeated_metadata_on_argument_fragments_does_not_repeat_the_effect(self):
        start = {"index": 0, "id": "ok"}
        def part(piece):
            return {**start, "function": {"name": "append", "arguments": piece}}
        stream = Wire(chunk(calls=[part('{"path":"released",')]),
                      chunk(calls=[part('"content":"OK"}')], stop="tool_calls"))
        root, agent, _ = await self.agent(stream)
        self.assertEqual((root / "released").read_text(), "OK")
        self.assertEqual([r.id for r in agent.context.records], ["ok"])

    async def test_escaped_code_units_can_span_json_events_but_not_tool_indexes(self):
        # A supplementary CJK character, emitted as one UTF-16 unit per event.
        high, low = "\ud840", "\udc00"
        first = '{"path":"released","content":"A' + high
        final = low + 'B"}'
        for protocol in ("openai", "anthropic"):
            with self.subTest(protocol=protocol):
                if protocol == "openai":
                    frames = [
                        chunk(calls=[{"id": "one", "index": 0, "function": None}]),
                        chunk(calls=[{"index": 0, "function": {"name": "write", "arguments": first}}]),
                        chunk(calls=[{"index": 0, "function": {"arguments": final}}], stop="tool_calls")]
                else:
                    start, end = block(0, "one", "write")
                    frames = [start, *({"type": "content_block_delta", "index": 0, "delta":
                                        {"type": "input_json_delta", "partial_json": p}}
                                       for p in (first, final)), end, finish("tool_use")]
                raw = b"".join(b"data: " + json.dumps(frame).encode() + b"\r\n\r\n" for frame in frames)
                root, agent, sent = await self.agent(Wire(*(raw[i:i+11] for i in range(0, len(raw), 11))), protocol)
                self.assertEqual((root / "released").read_text(encoding="utf8"), "A𠀀B")
                self.assertEqual(agent.stopped_reason, "completed")
                self.assertIn("A𠀀B", json.dumps(sent[-1], ensure_ascii=False))
        stream = Wire(b'data: {"choices":[{"delta":{"content":"\\ud840"},"finish_reason":"stop"}]}\n\n')
        events = await self.events(stream)
        self.assertEqual(events[-1].type, EventType.ERROR)
        self.assertIn("Unicode", events[-1].error)

    async def test_duplicate_native_target_in_a_whole_event_is_not_silently_replaced(self):
        start, end = block(0, "one", "write", path="released", content="bad")
        payload = json.dumps(start).replace('"path":', '"path":"preview", "path":')
        raw = b"data: " + payload.encode() + b"\n\n"
        root, agent, _ = await self.agent(Wire(raw, end, finish("tool_use")), "anthropic")
        self.assertFalse((root / "released").exists())
        self.assertFalse((root / "preview").exists())
        self.assertFalse(agent.context.records)
        self.assertIn("SSE JSON", agent.last_error)

    async def test_empty_argument_placeholder_preserves_a_complete_start_block(self):
        start, end = block(0, "one", "write", path="released", content="seed")
        stream = Wire(start, {"type":"content_block_delta", "index":0,
                              "delta":{"type":"input_json_delta", "partial_json":""}}, end, finish("tool_use"))
        root, agent, _ = await self.agent(stream, "anthropic")
        self.assertEqual((root / "released").read_bytes(), b"seed")
        self.assertEqual(agent.stopped_reason, "completed")

    async def test_lone_surrogate_inside_tool_json_has_a_failed_receipt(self):
        stream = Wire(chunk(calls=[call(0, "one", "write", path="released", content="bad\ud800")], stop="tool_calls"))
        root, agent, sent = await self.agent(stream)
        self.assertFalse((root / "released").exists())
        self.assertEqual([r.status for r in agent.context.records], ["failed"])
        json.dumps(sent, ensure_ascii=False).encode()

    async def test_rejected_final_frame_cannot_supply_an_executable_text_command(self):
        for reason in ("refusal", "pause_turn", "content_filter"):
            with self.subTest(reason=reason):
                frame = chunk('<tf-write id="1" path="released">NO</tf-write>', stop=reason)
                root, agent, requests = await self.agent(Wire(frame))
                self.assertFalse((root / "released").exists())
                self.assertEqual(len(requests), 1)
                self.assertIn(reason, agent.last_error)

    async def test_incomplete_check_does_not_replace_a_provider_stop_with_a_retry(self):
        for reason in ("refusal", "pause_turn", "content_filter", "length", "model_context_window_exceeded"):
            with self.subTest(reason=reason):
                wire = Wire(chunk("<tf-che"), chunk(stop=reason))
                _, agent, requests = await self.agent(wire)
                self.assertEqual(len(requests), 1)
                self.assertNotEqual(agent.stopped_reason, "completed")

    async def test_refusal_filter_and_context_exhaustion_do_not_commit_pending_native_calls(self):
        for reason in ("refusal", "content_filter", "model_context_window_exceeded", "pause_turn"):
            with self.subTest(reason=reason):
                if reason == "content_filter":
                    stream = Wire(chunk(calls=[call(0, "unconfirmed", "write", path="released", content="NO")]),
                                  chunk(stop=reason))
                    root, agent, _ = await self.agent(stream)
                else:
                    stream = Wire(*block(0, "unconfirmed", "write", path="released", content="NO"), finish(reason))
                    root, agent, _ = await self.agent(stream, "anthropic")
                self.assertFalse((root / "released").exists())
                self.assertEqual(agent.context.records, [])
                self.assertNotEqual(agent.stopped_reason, "completed")
