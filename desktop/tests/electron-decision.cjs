/* Explicit development or portable smoke test. All requests stay on a local SSE fixture. */
const { _electron: electron } = require('playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');

async function main() {
  const target = process.argv[2];
  const root = path.resolve(__dirname, '../temp');
  fs.mkdirSync(root, { recursive: true });
  const work = fs.mkdtempSync(path.join(root, 'decision-'));
  const cwd = path.join(work, 'workspace'), profile = path.join(work, 'profile');
  fs.mkdirSync(cwd);
  fs.writeFileSync(path.join(cwd, 'build.log'), 'complete');
  const requests = [], errors = [];
  const check = id => '<tf-check id="' + id + '">{"path":"build.log","not_contains":"ERROR"}</tf-check>';
  const bodies = [
    check(1) + '<tf-write id="2" path="ready">OK</tf-write>检查已通过。',
    check(3) + '<tf-write id="4" path="oops">wrong</tf-write>错误的成功断言',
    '检查未通过。',
    '先读取新日志。<tf-read id="5" path="build.log"/>',
    '已经读取。',
    '<tf-edit id="6" path="build.log"><old>ERROR</old><new>INFO</new></tf-edit>错误的成功断言',
    '<tf-edit id="7" path="build.log"><old>ERROR</old><new>INFO</new></tf-edit>已保留外部修改。'
  ];
  const server = http.createServer((request, response) => {
    let body = '';
    request.on('data', chunk => { body += chunk; });
    request.on('end', () => {
      requests.push(JSON.parse(body));
      response.writeHead(200, { 'content-type':'text/event-stream' });
      const delta = {reasoning_content:requests.length===1 ? check(1) : '',content:bodies[requests.length-1] || 'stop'};
      response.end('data: '+JSON.stringify({choices:[{delta, finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');
    });
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const env = { ...process.env, THINKFLOW_TEST_USER_DATA:profile };
  delete env.ELECTRON_RUN_AS_NODE;
  let app;
  try {
    app = await electron.launch(target ? { executablePath:path.resolve(target), args:['--user-data-dir='+profile], env }
                                      : { args:[path.resolve(__dirname,'..')], env });
    const info = await app.evaluate(({ app })=>({profile:app.getPath('userData'), name:app.getName(), packaged:app.isPackaged}));
    assert.equal(path.resolve(info.profile),profile);
    const page = await app.firstWindow();
    page.on('pageerror', e=>errors.push(e.message));
    await page.waitForFunction(()=>document.querySelector('#connection-label').textContent==='本地后端已连接');
    await app.evaluate(({dialog},folder)=>{ dialog.showOpenDialog=async()=>({canceled:false,filePaths:[folder]}); },cwd);
    await page.locator('#setup-workspace').click();
    await page.waitForFunction(()=>document.querySelector('#workspace-name').textContent==='workspace');
    await page.locator('#setup-model').click();
    await page.locator('[name=model]').fill('offline-harness');
    await page.locator('[name=base_url]').fill('http://127.0.0.1:'+server.address().port);
    await page.locator('#settings-nav-tools').click();
    const selector = page.locator('[name=enable_native_tools]');
    assert.equal(await page.getByText('流式命令来源',{exact:true}).count(),0);
    assert.equal(await page.locator('[data-runtime-path="tool_protocol.execute_thinking"],[data-runtime-path="tool_protocol.refresh_on_conflict"]').count(),0);
    assert.equal(await selector.isChecked(),false);
    await app.evaluate(({BrowserWindow})=>BrowserWindow.getAllWindows()[0].setSize(1000,700));
    await page.screenshot({path:path.join(work,'settings.png')});
    const box = await selector.boundingBox();
    assert.ok(box.width>0 && box.x>=0 && box.x+box.width<=1000 && box.y>0 && box.y+box.height<=700);
    await page.locator('#save-settings').click();
    await page.waitForFunction(()=>!document.querySelector('#settings-dialog').open);
    await page.evaluate(()=>{
      window.observedReplies = [];
      new MutationObserver(records=>{
        for (const change of records) {
          window.observedReplies.push(change.oldValue,change.target.textContent);
          for (const node of change.addedNodes) window.observedReplies.push(node.textContent);
        }
      }).observe(document.querySelector('#message-list'),{subtree:true,childList:true,characterData:true,characterDataOldValue:true});
    });
    const run = async (prompt, n) => {
      await page.locator('#prompt').fill(prompt);
      await page.locator('#send').click();
      const deadline = Date.now() + 15000;
      do {
        const s = await page.evaluate(()=>window.thinkflow.request('get_state'));
        assert.equal(s.last_error, '');
        if (s.messages.length >= n && s.status === 'idle') return;
        if (Date.now() >= deadline) assert.fail(JSON.stringify({status:s.status,messages:s.messages,ledger:s.ledger}));
        await new Promise(resolve=>setTimeout(resolve,100));
      } while (true);
    };
    await run('检查清单并生成标记',2);
    assert.equal(fs.readFileSync(path.join(cwd,'ready'),'utf8'),'OK');
    assert.equal(requests.length,1);
    fs.writeFileSync(path.join(cwd,'build.log'),'ERROR in fixture');
    await run('把这份新日志也核对一下',4);
    const state=await page.evaluate(()=>window.thinkflow.request('get_state'));
    assert.equal(requests.length,3);
    assert.deepEqual(requests.slice(0,1).map(r=>r.tools||[]),[[]]);
    assert.equal(fs.existsSync(path.join(cwd,'oops')),false);
    assert.equal(JSON.stringify(state.messages).includes('错误的成功断言'),false);
    assert.equal(JSON.stringify(requests[2].messages).includes('错误的成功断言'),false);
    assert.deepEqual(state.ledger.map(x=>x.status),['success','success','failed','skipped']);
    await page.getByText('成功 2 · 失败 1 · 已跳过 1',{exact:true}).waitFor({timeout:5000});
    await page.screenshot({path:path.join(work,'reply.png')});
    await run('读取这份新日志',6);
    const progress = page.locator('.message-progress');
    await progress.waitFor({state:'visible',timeout:5000});
    assert.equal(await progress.evaluate(el=>el.open),false);
    assert.equal(await progress.locator('..').locator(':scope > .message-body').innerText(),'已经读取。');
    await progress.locator('summary').click();
    assert.match(await progress.innerText(),/先读取新日志。/);
    // Capture the actual IPC payload without replacing the user's clipboard.
    await app.evaluate(({clipboard})=>{
      const capture = text => { globalThis.copiedReply = text; };
      clipboard.writeText = capture;
      if (clipboard.writeText !== capture) throw new Error('Unable to isolate clipboard');
    });
    await progress.locator('..').locator('.message-copy').click();
    await page.getByText('已复制消息',{exact:true}).waitFor({timeout:5000});
    assert.equal(await app.evaluate(()=>globalThis.copiedReply),'已经读取。');
    await progress.locator('summary').click();
    await page.screenshot({path:path.join(work,'progress.png')});
    fs.writeFileSync(path.join(cwd,'build.log'),'external line\nERROR in fixture');
    await run('保持其他内容不变，把 ERROR 改为 INFO',8);
    assert.equal(requests.length,7);
    assert.match(JSON.stringify(requests[6].messages),/external line/);
    assert.equal(fs.readFileSync(path.join(cwd,'build.log'),'utf8'),'external line\nINFO in fixture');
    assert.equal(await page.evaluate(()=>window.observedReplies.join('').includes('错误的成功断言')),false);
    const last = await page.evaluate(()=>window.thinkflow.request('get_state'));
    assert.equal(last.messages[5].content,'已经读取。');
    assert.equal(last.messages[5].progress,'先读取新日志。');
    assert.deepEqual(last.ledger.slice(-4).map(x=>x.status),['success','conflict','success','success']);
    assert.deepEqual(errors,[]);
    await page.screenshot({path:path.join(work,'conflict.png')});
    console.log(JSON.stringify({info,work,settings:box,requests:requests.length,statuses:last.ledger.map(x=>x.status)}));
  } finally {
    if (app) await app.close();
    server.closeAllConnections();
    server.close();
  }
}
main().catch(err=>{console.error(err);process.exitCode=1;});
