/* Exercise the renderer's receipt state without starting Electron or writing real drafts. */
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../renderer/input-controller.js'), 'utf8');

function fixture(request) {
  const elements = new Map(), saved = new Map(), errors = [];
  function $(id) {
    if (!elements.has(id)) elements.set(id, {
      value:'', focus() {}, replaceChildren() {}, append() {}, setAttribute() {},
      addEventListener(event, handler) { this[event] = handler; }
    });
    return elements.get(id);
  }
  const ctx = vm.createContext({
    $, api:{request}, connected:true, sending:false, draftKey:'first', setTimeout() {},
    state:{session_id:'first'}, crypto:{randomUUID:()=>'new-id'},
    readLocal:(key, fallback) => structuredClone(saved.get(key) ?? fallback),
    writeLocal:(key, value) => { saved.set(key, structuredClone(value)); return true; },
    saveDraft:() => ctx.writeLocal('draft:' + ctx.draftKey, $('prompt').value),
    canRun:() => true, running:() => false, showError:e => errors.push(e),
    updateControls() {}, scheduleRefresh() {}, resizePrompt() {}, element:()=>$('chip'),
  });
  vm.runInContext(source, ctx);
  ctx.initializeInputController();
  function open(name, files=[]) {
    ctx.draftKey = name;
    const candidate = {session_id:name, command_id:name+'-id', prompt:'恢复 '+name, attachments:files};
    saved.set('v08-pending:'+name, candidate);
    ctx.loadInputContext();
    return candidate;
  }
  return {ctx, $, open, saved, errors};
}

test('a delayed receipt cannot disable the next session or restore the wrong draft', async () => {
  const replies = new Map();
  const {ctx, $, open, saved} = fixture((_, params) =>
      new Promise(resolve => replies.set(params.session_id, resolve)));
  const first = open('first');
  const a = ctx.queryInputReceipt();
  open('second');
  const b = ctx.queryInputReceipt();
  assert.equal(replies.size, 2);
  replies.get('first')({receipt:null});
  await a;
  assert.equal($('query-input-receipt').disabled, true);
  assert.equal($('retry-input').hidden, true);
  replies.get('second')({receipt:{status:'completed'}});
  await b;
  assert.equal($('input-receipt-panel').hidden, true);
  assert.equal(saved.get('v08-pending:second'), null);
  assert.deepEqual(saved.get('v08-pending:first'), first);
});

test('retry requires a confirmed missing submission and keeps the original identifier', async () => {
  const calls = [];
  const {ctx, $, open} = fixture(async (method, params) => {
    calls.push(params.command_id);
    if (method === 'submit_input') throw new Error('工作区暂时无法写入');
    return calls.length === 1 ? {} : {receipt:null};
  });
  const original = open('first');
  await ctx.queryInputReceipt();
  assert.equal($('retry-input').hidden, true);
  await ctx.queryInputReceipt();
  assert.equal($('retry-input').hidden, false);
  await $('retry-input').click();
  assert.match($('input-receipt-status').textContent, /工作区暂时无法写入/);
  assert.equal($('retry-input').hidden, false);
  assert.deepEqual(calls, Array(4).fill(original.command_id));
});

test('restore keeps the unreceived copy until both the draft and attachment list are saved', async () => {
  const {ctx, $, open, saved} = fixture(async () => ({receipt:null}));
  const original = open('first', [{path:'plan.md', revision:'1'}]);
  await ctx.queryInputReceipt();
  const write = ctx.writeLocal;
  ctx.writeLocal = (key, value) => !key.startsWith('v08-attachments:') && write(key,value);
  $('restore-unreceived-input').click();
  assert.deepEqual(saved.get('v08-pending:first'), original);
  assert.equal($('prompt').value, '');
  ctx.writeLocal = write;
  $('restore-unreceived-input').click();
  assert.deepEqual(saved.get('v08-attachments:first'), original.attachments);
  assert.equal(saved.get('draft:first'), original.prompt);
  assert.equal(saved.get('v08-pending:first'), null);
});

test('an attachment-only new draft is not overwritten by an older submission', async () => {
  const {ctx, $, open, saved, errors} = fixture(async () => ({receipt:null}));
  const original = open('first');
  await ctx.queryInputReceipt();
  ctx.attachWorkspaceFile({path:'new.txt', revision:'2'});
  $('restore-unreceived-input').click();
  assert.equal(errors.length, 1);
  assert.equal($('prompt').value, '');
  assert.equal(saved.get('v08-attachments:first')[0].path, 'new.txt');
  assert.deepEqual(saved.get('v08-pending:first'), original);
});

test('attachment reset failure keeps the original draft and stops dispatch', async () => {
  const calls = [];
  const {ctx, $, saved} = fixture(async (_, candidate) => {
    calls.push(candidate);
    return {receipt:{status:'queued'}};
  });
  ctx.attachWorkspaceFile({path:'first.txt',revision:'v1'});
  $('prompt').value = '带附件';
  ctx.saveDraft();
  const write = ctx.writeLocal;
  ctx.writeLocal = (key, value) => !(key.startsWith('v08-attachments:') && !value.length) && write(key,value);
  await ctx.submitPrompt('带附件');
  assert.equal(calls.length, 0);
  assert.equal($('prompt').value, '带附件');
  assert.equal(saved.get('draft:first'), '带附件');
  assert.equal(saved.get('v08-attachments:first')[0].path, 'first.txt');
  ctx.writeLocal = write;
  await ctx.submitPrompt('带附件');
  assert.equal(calls.length, 1);
  assert.equal(calls[0].attachments[0].path, 'first.txt');
  assert.deepEqual(saved.get('v08-attachments:first'), []);
});

test('taking legacy text into a draft cannot silently combine it with a new attachment', () => {
  const {ctx, $, saved, errors} = fixture();
  saved.set('queue:first', [{prompt:'旧任务'}]);
  ctx.loadInputContext();
  ctx.attachWorkspaceFile({path:'new.txt',revision:'v2'});
  $('legacy-input-dialog').showModal = () => {};
  $('legacy-input-dialog').close = () => {};
  ctx.element = (_, __, text) => $(text);
  $('legacy-input-notice').click();
  $('取回草稿').click();
  assert.equal(errors.length, 1);
  assert.equal($('prompt').value, '');
  assert.equal(saved.get('v08-attachments:first')[0].path, 'new.txt');
});
