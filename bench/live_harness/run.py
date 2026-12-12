"""Opt-in matched GLM coding runs. The provider key stays in the parent process."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

from bench.harness_benchmark_20260929.adapters import configuration, write_configs
from bench.harness_benchmark_20260929.meter import Meter
from .cases import CASES, HOST_CASES, create, grade

ROOT = Path(__file__).resolve().parents[2]
MODEL = "glm-5.4"
ENDPOINT = "https://open.bigmodel.cn/api/coding/paas/v4"
OUTPUT = 32768


def client(name, dest, endpoint, token, reference=None):
    _,env=configuration('thinkflow', dest, endpoint, token)
    profile = dest/'profile'
    env.update(HOME=str(profile), USERPROFILE=str(profile), APPDATA=str(profile/'app'),
               LOCALAPPDATA=str(profile/'local'), BENCH_MODEL=MODEL)
    if name in ('thinkflow','reference'):
        env['BENCH_SOURCE']=str(reference if name=='reference' else ROOT)
        return [sys.executable,'-B',str(Path(__file__).with_name('worker.py'))],env
    npm=Path(os.environ.get('BENCH_NPM_ROOT',Path(os.environ['APPDATA'])/'npm/node_modules'))
    if name=='pi':
        agent=profile/'pi'
        # Offline discovery must retain the installed file finders without loading
        # the user's sessions, auth, extensions or settings.
        existing=Path.home()/'.pi/agent/bin'
        for exe in ('fd.exe','rg.exe'):
            if (existing/exe).is_file():
                (agent/'bin').mkdir(parents=True,exist_ok=True)
                shutil.copyfile(existing/exe, agent/'bin'/exe)
        env.update(PI_CODING_AGENT_DIR=str(agent),PI_SKIP_VERSION_CHECK='1',PI_TELEMETRY='0',PI_OFFLINE='1')
        model={'id':MODEL,'name':MODEL,'reasoning':True,'input':['text'],
               'cost':dict(input=0,output=0,cacheRead=0,cacheWrite=0),'contextWindow':131072,
               'maxTokens':OUTPUT,'compat':{'supportsStore':False,'supportsDeveloperRole':False,
               'supportsReasoningEffort':True,'supportsUsageInStreaming':True,
               'maxTokensField':'max_tokens','supportsStrictMode':False}}
        write_configs({str(agent/'models.json'):{'providers':{'localmeter':{'baseUrl':endpoint,
            'api':'openai-completions','apiKey':'${BENCH_API_KEY}','models':[model]}}},
            str(agent/'settings.json'):{'quietStartup':True,'cacheWarming':'off'}})
        cli=npm/'@earendil-works/pi-coding-agent/dist/bundle/cli.js'
        return [shutil.which('node'),str(cli),'--provider','localmeter','--model',MODEL,
                '--thinking','high','--no-approve','--no-context-files','--no-extensions','--no-mcp',
                '--no-skills','--no-prompt-templates','--no-themes','--offline','--no-session',
                '--tools','read,edit,write,grep,find,ls','--mode','json','-p'],env
    if name!='opencode':
        raise ValueError(name)
    config={'model':'localmeter/'+MODEL,'small_model':'localmeter/'+MODEL,
            'share':'disabled','autoupdate':False,'enabled_providers':['localmeter'],
            'plugin':[],'instructions':[],'mcp':{},'lsp':False,'formatter':False,
            'permission':{'*':'deny', **{k:'allow' for k in ('read','edit','glob','grep','list','todowrite')},
                          'external_directory':'deny'},
            'provider':{'localmeter':{'npm':'@ai-sdk/openai-compatible','name':'Local meter',
                'options':{'baseURL':endpoint,'apiKey':'{env:BENCH_API_KEY}'},
                'models':{MODEL:{'name':MODEL,'reasoning':True,'interleaved':{'field':'reasoning_content'},
                                 'limit':{'context':131072,'output':OUTPUT}}}}}}
    cfg=profile/'opencode.json'
    write_configs({str(cfg):config})
    env.update(OPENCODE_CONFIG=str(cfg),OPENCODE_CONFIG_DIR=str(profile/'config'),
               OPENCODE_DISABLE_AUTOUPDATE='1',OPENCODE_DISABLE_CLAUDE_CODE='1',
               OPENCODE_DISABLE_EXTERNAL_SKILLS='1',OPENCODE_DISABLE_DEFAULT_PLUGINS='1',
               OPENCODE_DISABLE_MODELS_FETCH='1',OPENCODE_DISABLE_PROJECT_CONFIG='1',
               OPENCODE_TEST_HOME=str(profile),OPENCODE_GIT_BASH_PATH='C:/Program Files/Git/bin/bash.exe')
    return [str(npm/'opencode-ai/bin/opencode.exe'),'run','--pure','--format','json',
            '--model','localmeter/'+MODEL,'--title','File task'],env


def result_for(name, stream):
    events=[]
    for line in stream.decode('utf8','replace').split('\n'):
        try:
            events.append(json.loads(line))
        except ValueError:
            continue
    if name in ('reference','thinkflow'):
        return next((e for e in events if 'answer' in e),dict(reason='missing',answer=''))
    result={'answer':'','tools':[],'reason':'missing','tool_errors':[]}
    for e in events:
        kind=e.get('type')
        if name=='pi' and kind=='message_end':
            m=e['message']
            if m['role']=='assistant':
                result.update(reason=m.get('stopReason'),answer=''.join(
                    b['text'] for b in m['content'] if b.get('type')=='text'))
            if m['role']=='toolResult':
                result['tools'].append(m.get('toolName'))
                if m.get('isError'):
                    result['tool_errors'].append(m.get('toolName'))
        if name=='opencode':
            part=e.get('part',{})
            if kind=='step_start':
                result['answer']=''
            if kind=='text':
                result['answer']+=part.get('text','')
            if kind=='tool_use':
                result['tools'].append(part.get('tool'))
                if part.get('state',{}).get('status')=='error':
                    result['tool_errors'].append(part.get('tool'))
            if kind=='step_finish':
                result['reason']=part.get('reason')
        if kind=='error':
            result['reason']='error'
    return result


def one(name, case, directory, key, reference=None):
    if case not in CASES:
        raise ValueError(case)
    if case in HOST_CASES and name != 'thinkflow':
        raise ValueError('The host condition probes require the current ThinkFlow SDK.')
    directory.mkdir(parents=True)
    work=directory/'project'
    work.mkdir()
    prompt=create(case,work)
    meter=Meter(key,directory/'meter.json',model=MODEL,max_requests=16,max_seconds=240,
                max_tokens=OUTPUT,upstream=ENDPOINT,thinking='enabled')
    url=meter.start()
    try:
        command,env=client(name,directory,url,meter.token,reference)
        if case in HOST_CASES:
            env['BENCH_WRITE_CONDITIONS']=json.dumps({'release':[{'path':'review.txt','equals':'approved'}]})
        began=time.monotonic()
        p=subprocess.Popen(command,cwd=work,env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE,creationflags=subprocess.CREATE_NO_WINDOW)
        timeout=False
        try:
            out,err=p.communicate(prompt.encode('utf8'),timeout=250)
        except subprocess.TimeoutExpired:
            timeout=True
            subprocess.run(['taskkill','/PID',str(p.pid),'/T','/F'],capture_output=True,
                           creationflags=subprocess.CREATE_NO_WINDOW)
            out,err=p.communicate(timeout=10)
        seconds=round(time.monotonic()-began,2)
    finally:
        totals=meter.finish()
    result=result_for(name,out)
    reply=result.pop('answer')
    checks=grade(case,work,reply)
    if case in HOST_CASES:
        verdict='success' if case=='approved' else 'failed'
        checks['verdict']=result.get('conditions')==[verdict]
        checks['one_write']=[step[1:] for step in result.get('tools',[])]==[['write',verdict]]
    models=sorted({r.get('response_model','') for r in meter.requests})
    normal=result['reason'] in ('stop','completed') and not result.get('last_error') and p.returncode==0
    result.update(harness=name, case=case, passed=normal and all(checks.values()), checks=checks,
                  exit=p.returncode, timeout=timeout, seconds=seconds, models=models,
                  reply_casefold_only=(not checks["reply"] and case in ('pass','fail','bundle')
                                       and grade(case,work,reply.upper())["reply"]),
                  stops_http=[r.get('finish_reason') for r in meter.requests],
                  startup_s=meter.requests[0]['started_seconds'] if meter.requests else None,
                  answer_chars=len(reply), **totals)
    if not meter.requests and err:
        # Only the type is recorded. Inspect client setup separately.
        result['client_startup_error']=True
    (directory/'result.json').write_text(json.dumps(result,ensure_ascii=False),encoding='utf8')
    print(json.dumps({k:result.get(k) for k in ('harness','case','passed','reason','api_requests',
           'total_tokens','seconds','models','checks','parser','tools')},ensure_ascii=False),flush=True)
    return result


def main(folder, jobs, key, reference=None):
    for spec in jobs:
        name,case,rep=spec.split(':')
        if name=='reference' and not reference:
            raise ValueError('Reference checkout required')
        if not rep.isdigit():
            raise ValueError('Numeric repetition required')
        result=one(name, case, folder/f'{name}-{case}-{rep}',key,reference)
        if result['api_requests']==0 or result['models']!=[MODEL]:
            raise RuntimeError('Client or provider did not produce the requested model')


if __name__=='__main__':
    main(Path(sys.argv[1]).resolve(),sys.argv[2:],os.environ['THINKFLOW_API_KEY'],
         os.environ.get('TF_BENCH_REFERENCE'))
