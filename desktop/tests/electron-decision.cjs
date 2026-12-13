/* Explicit development or portable smoke test. All requests stay on a local SSE fixture. */
const { _electron: electron } = require('playwright');
const { waitForState } = require('./wait-state.cjs');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');

async function main() {
  const target = process.argv.slice(2).find(arg => arg !== '--long-history');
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
    '<tf-edit id="7" path="build.log"><old>ERROR</old><new>INFO</new></tf-edit>已保留外部修改。',
    '<tf-edit id="8" path="build.log"><old>external line</old><new>INFO in fixture</new>' +
      '<old>INFO in fixture</old><new>external line</new></tf-edit>两行已互换。',
    '<tf-edit id="9" path="build.log"><old>external line</old><new>partial</new>' +
      '<old>absent line</old><new>missing</new></tf-edit>错误的成功断言',
    '其中一处没有匹配，保留原文件。',
    '<tf-read id="10" path="trace.txt" />', '已读。'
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
  const env = { ...process.env, THINKFLOW_TEST_USER_DATA:profile, USERPROFILE:profile, HOME:profile };
  delete env.ELECTRON_RUN_AS_NODE;
  let app;
  try {
    const launch = () => electron.launch(target ? { executablePath:path.resolve(target), args:['--user-data-dir='+profile], env }
                                              : { args:[path.resolve(__dirname,'..')], env });
    app = await launch();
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
      await waitForState(page, s => {
        assert.equal(s.last_error, '');
        return s.transcript_window.total >= n && s.status === 'idle';
      });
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
    const changes = () => page.evaluate(async ()=>(await window.thinkflow.request('workspace_changes')).changes);
    const before = await changes();
    await run('互换这两行，一次修改。',10);
    assert.equal(requests.length,8);
    assert.equal(fs.readFileSync(path.join(cwd,'build.log'),'utf8'),'INFO in fixture\nexternal line');
    const added = (await changes()).filter(x=>!before.some(y=>y.id===x.id));
    assert.equal(added.length,1);
    assert.equal(added[0].can_revert,true);
    await run('再试两处修改，任一处不匹配就都不改。',12);
    assert.equal(requests.length,10);
    assert.equal((await changes()).length,before.length+1);
    assert.equal(fs.readFileSync(path.join(cwd,'build.log'),'utf8'),'INFO in fixture\nexternal line');
    assert.equal(await page.evaluate(()=>window.observedReplies.join('').includes('错误的成功断言')),false);
    const after = await page.evaluate(()=>window.thinkflow.request('get_state'));
    assert.deepEqual(after.ledger.slice(-2).map(r=>r.status),['success','failed']);
    await app.evaluate(({BrowserWindow})=>BrowserWindow.getAllWindows()[0].setSize(1230,810));
    await page.locator('#open-files').click();
    await page.locator('#files-list [data-path="build.log"]').click();
    const expectPreview = text => page.waitForFunction(
      value => document.querySelector('#preview-file-content').textContent === value, text);
    await expectPreview('INFO in fixture\nexternal line');
    await page.locator('#open-changes').click();
    await page.locator('#source-agent').click();
    await page.locator('[data-change-id="'+added[0].id+'"]').click();
    await page.locator('#change-preview').waitFor({state:'visible',timeout:5000});
    assert.match(await page.locator('#change-diff').innerText(),/external line/);
    await page.screenshot({path:path.join(work,'batch.png')});
    await page.locator('#open-revert').click();
    await page.locator('#confirm-revert').click();
    await page.locator('#revert-dialog').waitFor({state:'hidden',timeout:5000});
    assert.equal(fs.readFileSync(path.join(cwd,'build.log'),'utf8'),'external line\nINFO in fixture');
    assert.ok((await changes()).some(x=>x.undo_of===added[0].id));
    await page.locator('#open-files').click();
    await expectPreview('external line\nINFO in fixture');
    const trace = Array.from({length:620}, (_, i) =>
      `${String(i+1).padStart(4,'0')}    分镜 ${Math.floor(i/17)+1}    帧 ${i%17+1}    ${[3,397].includes(i) ? '素材 未对齐' : '时间轴核对通过'}`).join('\r\n');
    fs.writeFileSync(path.join(cwd,'trace.txt'),trace);
    const handoff = process.argv.includes('--long-history') ? trace.slice(0, 8650) + '\n交接批次 2026，' : '';
    await run(handoff + '读取分镜导出记录',14);
    await page.locator('#tab-execution').click();
    const row = page.locator('.ledger-entry[data-receipt-id="10"]');
    await row.locator('summary').click();
    assert.match(await row.locator('.ledger-detail').innerText(),/读取/);
    await row.locator('.ledger-output').click();
    await page.locator('#receipt-next').click();
    await page.waitForFunction(()=>document.querySelector('#receipt-range').textContent.includes('8,001'));
    await page.locator('#receipt-prev').click();
    await page.waitForFunction(()=>document.querySelector('#receipt-prev').disabled);
    assert.ok((await page.locator('#receipt-text').textContent()).includes('0001'));
    await page.locator('#receipt-query').fill('素材 未对齐');
    await page.locator('#receipt-find').click();
    await page.waitForFunction(()=>document.querySelector('#receipt-text mark')?.textContent==='素材 未对齐');
    assert.ok((await page.locator('#receipt-text').textContent()).includes('0004'));
    await page.locator('#receipt-find').click();
    await page.waitForFunction(()=>document.querySelector('#receipt-text').textContent.includes('0398'));
    assert.equal(await page.locator('#receipt-text mark').textContent(),'素材 未对齐');
    assert.equal(await page.locator('#receipt-prev').isEnabled(),true);
    assert.equal(await page.locator('#receipt-next').isEnabled(),false);
    await page.evaluate(() => Promise.all(document.querySelector('#receipt-dialog').getAnimations({subtree:true})
      .filter(animation => animation.effect.getComputedTiming().iterations !== Infinity).map(animation=>animation.finished)));
    await page.screenshot({path:path.join(work,'receipt.png')});
    await page.locator('#receipt-find').click();
    await page.waitForFunction(()=>document.querySelector('#receipt-text').textContent.includes('已到最后'));
    assert.equal(await page.locator('#receipt-text mark').count(),0);
    await page.locator('#receipt-close').click();
    await page.locator('#receipt-reference').fill('#10');
    await page.locator('#receipt-reference').press('Enter');
    await page.locator('#receipt-dialog').waitFor({state:'visible'});
    assert.ok((await page.locator('#receipt-text').textContent()).includes('0001'));
    await page.locator('#receipt-close').click();
    await page.locator('#receipt-reference').fill('#9');
    await page.locator('#receipt-reference').press('Enter');
    await page.locator('#receipt-dialog').waitFor({state:'visible'});
    assert.match(await page.locator('#receipt-title').textContent(),/失败/);
    assert.equal(await page.locator('#receipt-part').inputValue(),'error');
    assert.match(await page.locator('#receipt-text').textContent(),/第 2 处未找到 old_text/);
    assert.match(await page.locator('#receipt-description').textContent(),/请求 6/);
    await page.locator('#receipt-close').click();
    await page.locator('#more-menu summary').click();
    const forkButton = page.locator('#fork-cli');
    await forkButton.waitFor({state:'visible'});
    await forkButton.evaluate(button => Promise.all(button.parentElement.getAnimations().map(a=>a.finished)));
    assert.ok(await forkButton.evaluate(button => {
      const rect = button.getBoundingClientRect();
      return rect.bottom <= innerHeight && rect.right <= innerWidth && button.scrollWidth <= button.clientWidth;
    }));
    await page.screenshot({path:path.join(work,'handoff-menu.png')});
    await forkButton.click();
    await page.getByText(/已创建独立分支.*粘贴 \/resume/).waitFor({timeout:5000});
    assert.ok(await page.locator('#toast').evaluate(el => {
      const rect = el.getBoundingClientRect();
      const composer = document.getElementById('composer').getBoundingClientRect();
      return getComputedStyle(el).pointerEvents === 'none' && rect.bottom < composer.top &&
        rect.left >= composer.left && rect.right <= composer.right;
    }), 'handoff notice must leave the composer and controls accessible');
    const command = await app.evaluate(()=>globalThis.copiedReply);
    assert.match(command,/^\/resume /);
    const branch = command.slice('/resume '.length);
    assert.ok(path.resolve(branch).startsWith(path.resolve(profile,'.thinkflow')+path.sep));
    const savedBranch = JSON.parse(fs.readFileSync(branch,'utf8'));
    assert.notEqual(savedBranch.session_id,after.session_id);
    assert.equal(savedBranch.desktop,undefined);
    assert.ok(savedBranch.outputs.entries && Object.keys(savedBranch.outputs.entries).length);
    assert.ok(fs.statSync(path.resolve(path.dirname(branch),savedBranch.outputs.root)).isDirectory());
    assert.equal((await page.evaluate(()=>window.thinkflow.request('get_state'))).session_id,after.session_id);
    await page.screenshot({path:path.join(work,'handoff.png')});
    await page.locator('#prompt').fill('待编辑的草稿');
    await page.locator('#send').click({trial:true, timeout:2000});
    await page.locator('#prompt').fill('');
    assert.equal(requests.length,12);
    let history = null;
    if (process.argv.includes('--long-history')) {
      // Cross the presentation window, compact, and reopen the same profile in a new process.
      bodies.push(Array.from({length:52}, (_, i) => check(i+20)).join('\n') + '核对完成。');
      for (let i = 1; i <= 55; i++) {
        await page.evaluate(i => window.thinkflow.request('run', {prompt:'归档样张 ' + i}), i);
        await waitForState(page, s => s.status === 'idle' && s.transcript_window.total === 14 + 2*i);
      }
      const saved = await page.evaluate(()=>window.thinkflow.request('compact'));
      assert.ok(saved.transcript_window.total > 120 && saved.messages.length === 120);
      assert.ok(saved.context.compactions > 0);
      const calls = requests.length;
      await app.close();
      app = await launch();
      const next = await app.firstWindow();
      next.on('pageerror', e=>errors.push(e.message));
      await next.waitForFunction(()=>document.querySelector('#connection-label').textContent==='本地后端已连接');
      await waitForState(next, s => s.session_id === saved.session_id);
      await next.locator('#execution-summary').click();
      const jump = next.locator('#receipt-reference');
      await jump.fill('归档样张');
      await jump.press('Enter');
      await next.locator('.request-nav').getByText('下一页').click();
      await next.waitForFunction(()=>document.querySelector('.request-hit strong')?.textContent==='请求 50');
      await next.locator('.request-nav').getByText('上一页').click();
      await next.waitForFunction(()=>document.querySelector('.request-hit strong')?.textContent==='请求 62');
      await jump.fill('request:8');
      await jump.press('Enter');
      const related = next.locator('#receipt-related');
      await related.getByText('下一组').click();
      await related.locator('select').selectOption('receipt:62');
      await next.locator('#receipt-description button').click();
      await related.getByText('上一组').waitFor();
      assert.equal(await related.locator('option').count(),5);
      await next.screenshot({path:path.join(work,'history-group.png')});
      await related.getByText('上一组').click();
      await related.getByText('下一组').waitFor();
      assert.equal(await related.locator('option').count(),49);
      await next.locator('#receipt-close').click();
      await jump.fill('2026');
      await next.locator('#find-literal-request').click();
      await next.locator('.request-hit').click();
      const firstMatch = await next.locator('#receipt-range').textContent();
      assert.ok(Number(firstMatch.match(/第 ([0-9,]+)/)[1].replaceAll(',', '')) > 8000);
      await next.locator('#receipt-related select').selectOption('receipt:11');
      await next.locator('#receipt-description button').click();
      await next.waitForFunction(()=>document.querySelector('#receipt-text mark')?.textContent==='2026');
      assert.equal(await next.locator('#receipt-range').textContent(),firstMatch);
      assert.equal(await next.locator('#receipt-query').isEnabled(),true);
      await next.locator('#receipt-close').click();
      await jump.fill('清单');
      await jump.press('Enter');
      await next.locator('.request-hit').click();
      await next.waitForFunction(()=>document.querySelector('#receipt-text mark')?.textContent==='清单');
      assert.equal(await next.locator('#receipt-text').textContent(),'检查清单并生成标记');
      const choices = next.locator('#receipt-related select');
      await choices.selectOption('receipt:2');
      await next.waitForFunction(()=>document.querySelector('#receipt-title').textContent.includes('receipt:2'));
      assert.match(await next.locator('#receipt-description').textContent(),/ready/);
      await next.locator('#receipt-description button').click();
      await next.waitForFunction(()=>document.querySelector('#receipt-title').textContent.includes('第 1 次交办'));
      await next.locator('#receipt-query').fill('生成标记');
      await next.locator('#receipt-find').click();
      await next.waitForFunction(()=>document.querySelector('#receipt-text mark')?.textContent==='生成标记');
      assert.ok(await next.locator('#receipt-dialog').evaluate(d=>d.offsetHeight<500));
      await next.screenshot({path:path.join(work,'history.png')});
      await next.locator('#receipt-close').click();
      assert.equal(requests.length, calls);
      history = {total:saved.transcript_window.total, shown:saved.messages.length,
        compactions:saved.context.compactions, reloaded:true, searchCalls:requests.length-calls};
    }
    assert.deepEqual(errors,[]);
    console.log(JSON.stringify({info,work,history,settings:box,requests:requests.length,
      statuses:after.ledger.map(x=>x.status),batchChanges:added.length,reverted:true}));
  } finally {
    if (app) await app.close();
    server.closeAllConnections();
    server.close();
  }
}
main().catch(err=>{console.error(err);process.exitCode=1;});
