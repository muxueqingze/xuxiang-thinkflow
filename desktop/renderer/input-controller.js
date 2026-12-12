
'use strict';
let pendingInput = null, legacyInputs = [], editingInput = null, attachments = [];
let receiptState = {}, receiptQuery = null;
const inputStatusNames = { received: '已接收', queued: '待执行', running: '正在执行', awaiting_input: '等待您回复', completed: '已完成', failed: '执行失败', cancelled: '已取消', interrupted: '中断待核对' };
function loadInputContext() {
  pendingInput = readLocal('v08-pending:' + draftKey, null);
  receiptState = {message: pendingInput ? '正在查询原提交的回执…' : ''};
  const savedAttachments = readLocal('v08-attachments:' + draftKey, []);
  attachments = Array.isArray(savedAttachments) ? savedAttachments.filter(item => typeof item?.path === 'string' && typeof item.revision === 'string') : [];
  const oldQueue = readLocal('queue:' + draftKey, []), oldOutbox = readLocal('outbox:' + draftKey, null);
  legacyInputs = Array.isArray(oldQueue) ? oldQueue.filter(item => typeof item?.prompt === 'string') : [];
  if (oldOutbox && typeof oldOutbox.prompt === 'string' && !legacyInputs.some(item => item.id === oldOutbox.id)) legacyInputs = [{ ...oldOutbox, uncertain: true }, ...legacyInputs];
  $('legacy-input-notice').hidden = !legacyInputs.length;
  if (pendingInput) setTimeout(() => queryInputReceipt(), 0);
}
function saveAttachments() { return writeLocal('v08-attachments:' + draftKey, attachments); }
function canTakeDraft() {
  if (!$('prompt').value && !attachments.length) return true;
  showError('输入框已有草稿或附件，请先保存或清空后再取回。');
  return false;
}
function replaceInputDraft(prompt, files) {
  const previousText = $('prompt').value, previousFiles = attachments;
  $('prompt').value = prompt;
  attachments = files;
  if (saveDraft() && saveAttachments()) return true;
  $('prompt').value = previousText;
  attachments = previousFiles;
  saveDraft();
  return false;
}
function renderAttachments() {
  const list = $('attachment-chips'); list.replaceChildren(); list.hidden = !attachments.length;
  for (const item of attachments) {
    const chip = element('div', 'attachment-chip'), open = element('button', '', item.path), remove = element('button', '', '×');
    open.title = `查看只读文件：${item.path}\n引用版本：${item.revision}`;
    open.addEventListener('click', () => { selectWorkspaceTab('files'); toggleLedger(true); openWorkspaceFile(item.path); });
    remove.setAttribute('aria-label', `移除文件引用：${item.path}`);
    remove.addEventListener('click', () => { const previous = attachments; attachments = attachments.filter(entry => entry.path !== item.path); if (!saveAttachments()) attachments = previous; renderAttachments(); });
    chip.append(open, remove); list.append(chip);
  }
}
function attachWorkspaceFile(file) {
  if (!file?.revision || !file.path) { showError('文件版本尚未读取，请先刷新预览。'); return; }
  if (attachments.length >= 8 && !attachments.some(item => item.path === file.path)) { showError('每条任务最多引用8个文件，请先移除现有引用。'); return; }
  const previous = attachments;
  attachments = [...attachments.filter(item => item.path !== file.path), { path: file.path, revision: file.revision }];
  if (!saveAttachments()) { attachments = previous; return; }
  renderAttachments(); $('prompt').focus();
}
function renderInputReceipt() {
  const checking = pendingInput && pendingInput === receiptQuery;
  $('input-receipt-panel').hidden = !pendingInput || sending;
  $('input-receipt-status').textContent = [receiptState.error, receiptState.message].filter(Boolean).join(' ');
  $('query-input-receipt').disabled = checking || !connected;
  $('retry-input').hidden = !pendingInput || !receiptState.missing;
  $('retry-input').disabled = sending || checking || !canRun();
  $('restore-unreceived-input').hidden = $('retry-input').hidden;
  $('restore-unreceived-input').disabled = sending || checking;
}
async function acceptInputReceipt(receipt, key, commandId) {
  if (!receipt || key !== draftKey || pendingInput?.command_id !== commandId) return false;
  if (!writeLocal('v08-pending:' + key, null)) {
    receiptState = {message:`后端已确认${inputStatusNames[receipt.status] || receipt.status}。本机待确认标记保存失败，请再次查询。`};
    renderInputReceipt(); return true;
  }
  pendingInput = null; receiptState = {}; renderInputReceipt(); updateControls();
  scheduleRefresh(); return true;
}
async function queryInputReceipt() {
  if (!pendingInput || pendingInput === receiptQuery || !connected) return;
  const candidate = pendingInput, key = draftKey; receiptQuery = candidate; renderInputReceipt();
  try {
    const result = await api.request('get_input_receipt', { command_id: candidate.command_id, session_id: candidate.session_id });
    if (pendingInput !== candidate) return;
    if (result?.receipt === null) {
      receiptState = {error:receiptState.error, missing:true, message:'未查到接收记录。内容已保留，可重试原提交或返回草稿。'};
    } else if (!(await acceptInputReceipt(result?.receipt, key, candidate.command_id))) {
      receiptState = {message:'回执不完整，内容已保留。请再次查询。'};
    }
  } catch (error) {
    if (pendingInput === candidate) receiptState = {message:`暂时无法查询回执。内容已保留，恢复连接后再查询。 ${error.message}`};
  } finally {
    if (receiptQuery === candidate) receiptQuery = null;
    renderInputReceipt(); updateControls();
  }
}
async function submitPrompt(prompt, { delivery, retry = false } = {}) {
  if (sending || !canRun() || (retry && (!receiptState.missing || receiptQuery === pendingInput))) return;
  const key = draftKey;
  const candidate = retry ? pendingInput : { command_id: crypto.randomUUID(), prompt, session_id: state.session_id, attachments: attachments.map(item => ({ ...item })), delivery };
  if (!candidate) return;
  if (!retry) {
    if (!writeLocal('v08-pending:' + key, candidate)) return;
    if (!replaceInputDraft('', [])) {
      writeLocal('v08-pending:' + key, null);
      return;
    }
    pendingInput = candidate;
    renderAttachments(); resizePrompt();
    $('input-delivery').value = 'steer';
  }
  sending = true; receiptState = {message:'正在提交，等待后端确认接收…'}; renderInputReceipt(); updateControls();
  try {
    const result = await api.request('submit_input', candidate);
    if (result?.state) applyState(result.state);
    if (!(await acceptInputReceipt(result?.receipt, key, candidate.command_id)) && key === draftKey)
      receiptState = {message:'没有收到完整回执，正在查询原提交。'};
  } catch (error) {
    if (key === draftKey) receiptState = {error:error.message, message:'正在查询原提交。'};
  } finally {
    sending = false; renderInputReceipt(); updateControls();
    if (key === draftKey && pendingInput?.command_id === candidate.command_id) await queryInputReceipt();
  }
}
function renderQueue() {
  const waiting = queue.filter(item => item.status !== 'running');
  $('queue-panel').hidden = !waiting.length;
  $('queue-status').textContent = `${queue.some(item => item.status === 'running') ? '执行中 · ' : ''}待发 ${waiting.length} 条${queuePaused ? ' · 已暂停' : ''}`;
  $('resume-queue').hidden = !queuePaused; $('pause-queue').hidden = queuePaused;
  const hasSteer = waiting.some(item => item.delivery === 'steer');
  $('queue-reason').textContent = state.queue_pause_reason || (hasSteer && running() ? '本轮生成和工具执行结束后送入补充。' : '当前任务成功完成后，按顺序继续。');
  const list = $('queue-list'); list.replaceChildren();
  for (const item of waiting) {
    const mode = item.delivery === 'steer' ? '补充当前' : '排队任务';
    const row = element('li'), label = element('span', '', `${mode} · ${item.prompt || ''}`), id = item.id || item.command_id;
    row.dataset.commandId = id; label.title = label.textContent;
    const edit = element('button', 'queue-edit', '编辑'), remove = element('button', 'queue-remove', '移除');
    edit.disabled = remove.disabled = item.status === 'running' || busy || !connected;
    edit.addEventListener('click', () => openQueueEditor(item));
    remove.addEventListener('click', () => perform(() => api.request('update_input', { command_id: id, action: 'remove' })));
    row.append(label, edit, remove); list.append(row);
  }
}
function openQueueEditor(item) {
  editingInput = item; $('queue-edit-title').textContent = item.delivery === 'steer' ? '编辑待发补充' : '编辑待发任务'; $('queue-edit-prompt').value = item.prompt || '';
  $('queue-edit-prompt').readOnly = false; $('save-queue-edit').hidden = false; $('queue-edit-error').hidden = true;
  $('queue-edit-note').textContent = '只修改尚未运行的任务；文件引用保持不变。';
  $('queue-edit-dialog').showModal(); $('queue-edit-prompt').focus();
}
function initializeInputController() {
  $('query-input-receipt').addEventListener('click', queryInputReceipt);
  $('retry-input').addEventListener('click', () => submitPrompt(pendingInput?.prompt, { retry: true }));
  $('restore-unreceived-input').addEventListener('click', () => {
    if (!pendingInput || sending || receiptQuery === pendingInput || !receiptState.missing) return;
    if (!canTakeDraft()) return;
    const candidate = pendingInput;
    // The durable pending entry is the only complete copy until both writes succeed.
    if (!replaceInputDraft(candidate.prompt, candidate.attachments || [])) return;
    if (!writeLocal('v08-pending:' + draftKey, null)) { replaceInputDraft('', []); return; }
    if (running()) $('input-delivery').value = candidate.delivery || 'follow_up';
    pendingInput = null; receiptState = {}; renderInputReceipt(); renderAttachments(); resizePrompt(); updateControls(); $('prompt').focus();
  });
  $('edit-pending-input').addEventListener('click', () => {
    editingInput = null; $('queue-edit-title').textContent = '待确认提交内容'; $('queue-edit-prompt').value = pendingInput?.prompt || '';
    $('queue-edit-prompt').readOnly = true; $('save-queue-edit').hidden = true; $('queue-edit-error').hidden = true;
    $('queue-edit-note').textContent = '接收结果未确认；先查询回执。可选择内容复制，当前不会自动重发。'; $('queue-edit-dialog').showModal();
  });
  for (const id of ['close-queue-edit','cancel-queue-edit']) $(id).addEventListener('click', () => $('queue-edit-dialog').close());
  $('queue-edit-form').addEventListener('submit', async event => {
    event.preventDefault(); if (!editingInput || !$('queue-edit-prompt').value.trim()) return;
    const id = editingInput.id || editingInput.command_id; $('save-queue-edit').disabled = true;
    try { applyState(await api.request('update_input', { command_id: id, action: 'edit', prompt: $('queue-edit-prompt').value })); $('queue-edit-dialog').close(); }
    catch (error) { $('queue-edit-error').textContent = error.message; $('queue-edit-error').hidden = false; }
    finally { $('save-queue-edit').disabled = false; }
  });
  $('legacy-input-notice').addEventListener('click', () => {
    const list = $('legacy-input-list'); list.replaceChildren();
    for (const item of legacyInputs) {
      const entry = element('section','legacy-input-entry'), body = element('pre','',item.prompt), copy = element('button','quiet-button','复制'), take = element('button','quiet-button','取回草稿');
      copy.addEventListener('click', () => api.copyText(item.prompt).then(() => toast('已复制旧版内容')).catch(error => showError(error.message)));
      take.addEventListener('click', () => {
        if (!canTakeDraft() || !replaceInputDraft(item.prompt, [])) return;
        resizePrompt(); updateControls(); $('legacy-input-dialog').close(); $('prompt').focus();
      });
      entry.append(body,copy,take); list.append(entry);
    }
    $('legacy-input-dialog').showModal();
  });
  $('close-legacy-input').addEventListener('click', () => $('legacy-input-dialog').close());
  for (const id of ['queue-edit-dialog','legacy-input-dialog']) $(id).addEventListener('close', () => $('prompt').focus());
}
