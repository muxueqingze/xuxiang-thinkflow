"""Shared event streams for tests. All replies are supplied by the caller."""
import asyncio
from functools import partial
import json

import httpx


def steering(*prompts):
    """Supply queued corrections at successive boundaries, then keep the inbox empty."""
    pending = iter(prompts)

    async def poll():
        text = next(pending, None)
        return [{"prompt": text}] if text else []

    return poll


def scripted_client(requests, replies):
    """Capture each serialized request and return its stream or explicit HTTP response."""
    responses = iter(replies)

    def send(request):
        requests.append(json.loads(request.content))
        try:
            reply = next(responses)
        except StopIteration:
            # Errors raised by the transport are handled as retryable connection failures.
            # Fail on stream consumption so an unexpected request reaches the test.
            reply = Stream(AssertionError(f"Unexpected provider request {len(requests)}: no scripted reply remains"))
        return reply if isinstance(reply, httpx.Response) else httpx.Response(200, stream=reply)

    return partial(httpx.AsyncClient, transport=httpx.MockTransport(send))


def choice(delta, finish=None):
    return {'choices': [{'delta': delta, 'finish_reason': finish}]}


class Stream(httpx.AsyncByteStream):
    def __init__(self, *frames):
        self.frames = frames
        self.closed = False

    async def __aiter__(self):
        for frame in self.frames:
            if isinstance(frame, Exception):
                raise frame
            if isinstance(frame, asyncio.Event):
                frame.set()
                await asyncio.Future()
            data = json.dumps(frame) if isinstance(frame, dict) else frame
            yield f'data: {data}\n\n'.encode()

    async def aclose(self):
        self.closed = True


def native_write(finish):
    return choice({'tool_calls': [{'index': 0, 'id': 'write-1', 'function': {
        'name': 'write', 'arguments': json.dumps({'path': 'result.txt', 'content': 'saved'})}}]}, finish)


def native(identifier, tool="write", **arguments):
    return {"index": 0, "id": identifier, "type": "function",
            "function": {"name": tool, "arguments": json.dumps(arguments)}}


def response(content="", tools=None):
    delta = {"tool_calls": tools} if tools is not None else {"content": content}
    frame = choice(delta, "tool_calls" if tools is not None else "stop")
    return httpx.Response(200, text="data: " + json.dumps(frame) + "\n\ndata: [DONE]\n\n")


class Wire(httpx.AsyncByteStream):
    def __init__(self, chunks, protocol='openai', after_chunk=None):
        self.chunks, self.protocol, self.after_chunk = chunks, protocol, after_chunk

    async def __aiter__(self):
        def event(value):
            return ('data: ' + json.dumps(value, ensure_ascii=False) + '\n\n').encode('utf8')
        if self.protocol == 'anthropic':
            yield event({'type': 'message_start', 'message': {'usage': {'input_tokens': 10}}})
            yield event({'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'text', 'text': ''}})
        for index, chunk in enumerate(self.chunks):
            value = ({'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'text_delta', 'text': chunk}}
                     if self.protocol == 'anthropic' else choice({'content': chunk}))
            yield event(value)
            if self.after_chunk:
                await self.after_chunk(index)
            else:
                await asyncio.sleep(0)
        if self.protocol == 'anthropic':
            yield event({'type': 'content_block_stop', 'index': 0})
            yield event({'type': 'message_delta', 'delta': {'stop_reason': 'end_turn'}, 'usage': {'output_tokens': 10}})
            yield event({'type': 'message_stop'})
        else:
            yield event({'choices': [{'delta': {}, 'finish_reason': 'stop'}],
                         'usage': {'prompt_tokens': 10, 'completion_tokens': 10}})
            yield b'data: [DONE]\n\n'


def block_events(index, block, deltas=(), *, closed=True):
    events = [{'type': 'content_block_start', 'index': index, 'content_block': block}]
    events.extend({'type': 'content_block_delta', 'index': index, 'delta': delta}
                  for delta in deltas)
    if closed:
        events.append({'type': 'content_block_stop', 'index': index})
    return events


def finish(reason='end_turn'):
    return [{'type': 'message_delta', 'delta': {'stop_reason': reason},
             'usage': {'output_tokens': 42}}, {'type': 'message_stop'}]


class EventStream(httpx.AsyncByteStream):
    def __init__(self, events, boundary='complete'):
        self.events = events
        self.boundary = boundary
        self.waiting = asyncio.Event()
        self.closed = False

    async def __aiter__(self):
        for event in self.events:
            yield ('event: ' + event['type'] + '\ndata: ' +
                   json.dumps(event, ensure_ascii=False) + '\n\n').encode()
        self.waiting.set()
        if self.boundary == 'cancel':
            await asyncio.Event().wait()
        elif self.boundary == 'transport':
            raise httpx.ReadError('fixture disconnect')

    async def aclose(self):
        self.closed = True


class SlowSSE(httpx.AsyncByteStream):
    def __init__(self, frames):
        self.frames = frames

    async def __aiter__(self):
        for frame in self.frames:
            yield ('data: ' + json.dumps({'choices': [frame]}) + '\n\n').encode()
            await asyncio.sleep(.025)
        yield b'data: [DONE]\n\n'


def text_stream(text):
    return Stream(choice({"content": text}), choice({}, "stop"), "[DONE]")


def plan(status='in_progress', evidence=(), **extra):
    return {'explanation': '阶段选择', 'steps': [{'id': 's1', 'title': '生成文件',
            'acceptance': '文件包含目标正文', 'status': status, 'evidence': list(evidence)}], **extra}


def tag(identifier, name, arguments, attributes=''):
    return f'<tf-{name} id="{identifier}"{attributes}>' + json.dumps(arguments, ensure_ascii=False) + f'</tf-{name}>\n'
