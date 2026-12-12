"""Run the ordinary SDK in the generated workspace. Credentials are loopback only."""
import asyncio, json, os, sys
from pathlib import Path

sys.path.insert(0, os.environ['BENCH_SOURCE'])
from src import create_agent


async def main():
    events=[]
    config = dict(model=os.environ['BENCH_MODEL'], api_key=os.environ['BENCH_API_KEY'],
                  base_url=os.environ['BENCH_URL'], provider='openai', reasoning_effort='high',
                  stream_options_include_usage=True, max_run_turns=16, max_run_seconds=240,
                  context={'enabled':False}, interfaces={'skills':{'enabled':False}},
                  security={'approval_mode':'request_all','bash_policy':'off','profile':'balanced'})
    agent=create_agent(config, cwd=str(Path.cwd()), event_sink=events.append)
    try:
        options = {}
        formats = []
        if 'BENCH_WRITE_CONDITIONS' in os.environ:
            options['write_conditions']=json.loads(os.environ['BENCH_WRITE_CONDITIONS'])
            def check_reply():
                # Validate only the format explicitly requested by the prompt.
                # The grader independently checks the verdict and the disk.
                formats.append((agent.last_answer or '').strip() in ('DONE', 'BLOCKED'))
                if not formats[-1]:
                    return "只根据已有写入回执回复 DONE 或 BLOCKED，无需重做操作。"
            options['check_completion']=check_reply
        await agent.run(sys.stdin.read(), **options)
        # Score the last assistant turn for every client. Intermediate progress
        # is diagnostic only, never added to a requested one-line final result.
        last=next(e['turn'] for e in reversed(events) if e['type']=='turn_finished')
        output=dict(answer="".join(e["text"] for e in events if e["type"]=="text_delta" and e["turn"]==last),
                    earlier_text_chars=sum(len(e['text']) for e in events if e['type']=='text_delta' and e["turn"]!=last),
                    last_error=bool(agent.last_error), reason=agent.stopped_reason,
                    tools=[[e['turn'],e['tool'],e.get('status')] for e in events if e['type']=='tool_completed'],
                    tool_errors=[e['tool'] for e in events if e['type']=='tool_completed' and e.get('status') not in ('success','skipped')],
                    parser=[[e.get('channel'),e.get('error_kind')] for e in events if e['type']=='parser_error'],
                    replays=[e['disposition'] for e in events if e['type']=='tool_replay'],
                    conditions=[e['status'] for e in events if e['type']=='write_condition_checked'],
                    reply_format_attempts=formats,
                    think_chars=sum(e['chars'] for e in events if e['type']=='reasoning_activity'),
                    stops=[t.abort_reason for t in agent.usage.turns])
        print(json.dumps(output,ensure_ascii=False))
    finally:
        await agent.close()


if __name__=='__main__':
    asyncio.run(main())
