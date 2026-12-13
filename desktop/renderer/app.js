'use strict';
const $ = id => document.getElementById(id);
const api = window.thinkflow;
let state = { config: {}, messages: [], sessions: [], ledger: [], usage: {}, context: {}, thinking: {kind:'openai',setting:'default',label:'模型默认',output_limit:null} };
let connected = false, busy = false, renderTimer, refreshTimer, toastTimer, lastErrorSeen = '';
const activeTools = new Map();
let draftKey = '', queue = [], queuePaused = true, sending = false;
let composing = false, showArchived = false, messageContext = '', messageNodes = [], followBottom = true, localWarning = '';
let projectionStream = '', projectionSeq = -1, activityPhase = '', statusNotice = '', navigationGeneration = 0;
const retiredStreams = new Set(), localFallback = new Map();
const contextKey = source => JSON.stringify([source.cwd || '', source.session_id || 'new']);
const storagePrefix = 'thinkflow-v07:';
function readLocal(key, fallback) {
  if (localFallback.has(key)) return localFallback.get(key);
  try { const value = localStorage.getItem(storagePrefix + key); return value === null ? fallback : JSON.parse(value); }
  catch { showError('本机草稿或待确认内容无法读取，原记录未覆盖。'); return fallback; }
}
function writeLocal(key, value) {
  if (key.startsWith('draft:')) localFallback.set(key, value);
  try { localStorage.setItem(storagePrefix + key, JSON.stringify(value)); return true; }
  catch { localWarning = '本机保存失败；请复制草稿或待确认内容后再关闭应用。'; showError(localWarning); return false; }
}
function saveDraft() { return !draftKey || writeLocal('draft:' + draftKey, $('prompt').value); }
function resizePrompt() { const prompt = $('prompt'); prompt.style.height = 'auto'; const limit = parseFloat(getComputedStyle(prompt).maxHeight) || 144; prompt.style.height = Math.min(prompt.scrollHeight, limit) + 'px'; }
function acceptProjection(source, snapshot = false) {
  if (!source.stream_id || !Number.isInteger(source.seq)) return true;
  if (retiredStreams.has(source.stream_id)) return false;
  if (source.stream_id !== projectionStream) {
    if (!snapshot && projectionStream) { scheduleRefresh(); return false; }
    if (projectionStream) retiredStreams.add(projectionStream);
    projectionStream = source.stream_id; projectionSeq = -1;
  }
  if (source.seq < projectionSeq || (!snapshot && source.seq === projectionSeq)) return false;
  if (!snapshot && projectionSeq >= 0 && source.seq > projectionSeq + 1) { scheduleRefresh(); return false; }
  if (!snapshot && source.session_id && source.session_id !== state.session_id) { scheduleRefresh(); return false; }
  projectionSeq = source.seq; return true;
}
const policyNames = { balanced: '平衡', 'read-only': '只读', open: '开放' };
const policies = {
  balanced: '文件工具限制在工作区内，并拦截常见敏感文件；命令等高风险操作需要逐次授权。',
  'read-only': '可以读取和检索工作区，阻止文件写入与命令执行。联网与其他工具仍遵循各自规则。',
  open: '放宽命令及敏感读取限制，可读取工作区之外的路径；带变更记录的文件写入仍限当前工作区。'
};
const numeric = new Intl.NumberFormat('zh-CN');
const sessionDate = new Intl.DateTimeFormat('zh-CN', { month: 'numeric', day: 'numeric' });
const number = value => numeric.format(Number(value) || 0);
const running = () => ['running', 'approval'].includes(state.status);
const currentSession = () => state.sessions?.find(item => item.id === state.session_id);
function blockedReason() {
  if (!connected) return '本地后端连接断开';
  if (state.recovery_required) return '请先核对上次中断的操作';
  if (!state.cwd) return '请先选择工作区';
  if (state.settings_warning) return '请先在设置中处理配置错误';
  if (!state.config.base_url || !state.config.model) return '请先在设置中连接模型端点';
  if (currentSession()?.archived) return '会话已归档，请先恢复';
  return '';
}
const canRun = () => !blockedReason();
function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}
function showError(message) { $('error-text').textContent = message; $('error-banner').hidden = false; }
function toast(message) { $('toast').textContent = message; $('toast').hidden = false; clearTimeout(toastTimer); toastTimer = setTimeout(() => { $('toast').hidden = true; }, 3500); }
async function perform(action, { notify, settings = false, navigation = false } = {}) {
  if (busy) return null;
  const generation = navigation ? ++navigationGeneration : navigationGeneration;
  busy = true; updateControls();
  try {
    const result = await action();
    if (generation === navigationGeneration) {
      if (result?.state?.messages) applyState(result.state, { navigation });
      else if (result?.messages && result?.config) applyState(result, { navigation });
    }
    if (notify) toast(notify);
    return result;
  } catch (error) {
    if (settings) {
      const warning = $('settings-error');
      warning.textContent = error.message; warning.hidden = false;
      warning.scrollIntoView({ block: 'nearest' });
    }
    else showError(error.message);
    return null;
  } finally { busy = false; updateControls(); }
}
function applyState(next, { navigation = false } = {}) {
  if (!navigation && projectionStream && next.stream_id === projectionStream && next.seq === projectionSeq && contextKey(next) !== contextKey(state)) return false;
  if (!acceptProjection(next, true)) return false;
  if (!next.last_error && !next.settings_warning &&
      (next.session_id !== state.session_id || !['running', 'approval'].includes(next.status))) {
    $('error-banner').hidden = true;
    $('error-text').textContent = '';
  }
  const nextKey = contextKey(next);
  if (draftKey !== nextKey) { saveDraft(); draftKey = nextKey; $('prompt').value = readLocal('draft:' + draftKey, ''); resizePrompt(); loadInputContext(); resetWorkspacePanel({workspaceChanged: state.cwd !== next.cwd}); messageContext = ''; }
  if (nextKey !== contextKey(state)) activeTools.clear();
  for (const [key, tool] of activeTools) {
    if (next.ledger?.some(row => String(row.id) === String(tool.id) && row.tool === tool.tool)) activeTools.delete(key);
  }
  const previousWorkspace = state.cwd;
  state = next; connected = true; queue = state.input_queue || []; queuePaused = state.queue_paused === true;
  if (previousWorkspace !== state.cwd) resetTerminalWorkspace(state.cwd || '');
  if (state.navigation_warning) showError(state.navigation_warning);
  if (localWarning) showError(localWarning);
  if (state.settings_warning) showError(state.settings_warning);
  if (!running()) { activeTools.clear(); activityPhase = ''; statusNotice = ''; }
  if (state.last_error && state.last_error !== lastErrorSeen) showError(state.last_error);
  lastErrorSeen = state.last_error || '';
  render();
}
function updateControls() {
  const active = running();
  for (const id of ['new-session', 'workspace', 'setup-workspace', 'settings-top', 'settings-side', 'setup-model']) $(id).disabled = busy || active || !connected;
  for (const id of ['fork', 'fork-cli', 'compact', 'export']) {
    $(id).disabled = busy || active || !connected || !state.session_id || (id.startsWith('fork') && state.recovery_required);
  }
  $('send').disabled = busy || sending || !canRun() || !$('prompt').value.trim() || queue.filter(item => item.status !== 'running').length >= 20 || Boolean(pendingInput);
  $('send').hidden = active && !$('prompt').value.trim();
  const delivery = $('input-delivery');
  delivery.hidden = !active;
  if (!active) delivery.value = 'steer';
  const sendLabel = sending ? '提交中…' : active ? (delivery.value === 'steer' ? '补充当前任务' : '排队任务') : queue.some(item => item.status !== 'running') ? '加入队列' : '发送';
  $('send').setAttribute('aria-label',sendLabel); $('send').title = sendLabel; $('send').classList.toggle('submitting',sending);
  $('stop').hidden = !active || Boolean($('prompt').value.trim());
  $('stop').disabled = busy || !connected;
  $('prompt').disabled = false;
  $('approve').disabled = busy || !connected;
  $('reject').disabled = busy || !connected;
  $('acknowledge-recovery').disabled = busy || active || !connected;
  $('save-settings').disabled = busy;
  $('close-settings').disabled = busy;
  $('cancel-settings').disabled = busy;
  document.querySelectorAll('.session-button, .session-menu-button, .recent-item').forEach(button => { button.disabled = busy || active || !connected; });
  for (const id of ['rename-current', 'pin-current', 'archive-current', 'recent-workspaces']) $(id).disabled = busy || active || !connected || (id !== 'recent-workspaces' && !state.session_id);
  $('policy-button').disabled = $('settings-top').disabled;
  $('resume-queue').disabled = busy || sending || !canRun();
  $('pause-queue').disabled = busy || !connected;
  updateWorkspaceControls();
  $('new-terminal').disabled = !connected || !state.cwd || terminalCreating;
  $('composer-hint').textContent = blockedReason() || (active
    ? 'Enter 发送 · Shift + Enter 换行 · Alt + Enter 排队任务' : 'Enter 发送 · Shift + Enter 换行');
  renderComposerControls();
}
function render() {
  const config = state.config || {};
  $('connection-dot').className = `connection-dot ${connected ? 'connected' : 'failed'}`;
  $('connection-label').textContent = connected ? '本地后端已连接' : '本地后端连接断开';
  const session = (state.sessions || []).find(item => item.id === state.session_id);
  $('session-caption').textContent = state.session_id ? `会话 · ${state.session_id.slice(0, 8)}` : '新的会话';
  $('session-title').textContent = session?.title && session.title !== '新会话' ? session.title : '新会话';
  $('session-title').title = $('session-title').textContent;
  $('model-label').textContent = config.model || '尚未配置模型';
  $('model-label').title = config.model || '';
  const directory = state.cwd?.split(/[\\/]/).filter(Boolean).pop();
  $('workspace-name').textContent = directory || '尚未选择';
  $('workspace-path').textContent = state.cwd || '文件操作将在您选择的目录内进行。';
  $('workspace').title = state.cwd ? `切换工作区：${state.cwd}` : '选择工作区';
  $('setup-workspace-detail').textContent = state.cwd || '指定本次任务可以访问的目录';
  $('setup-workspace-action').textContent = state.cwd ? '更换 →' : '选择 →';
  $('setup-model-detail').textContent = config.model && config.base_url ? `${config.model} · ${config.provider === 'anthropic' ? 'Anthropic' : 'OpenAI'} 兼容` : '配置兼容接口、模型和密钥';
  $('setup-model-action').textContent = config.model && config.base_url ? '修改 →' : '设置 →';
  const configured = Boolean(state.cwd && config.model && config.base_url);
  document.querySelector('.setup-steps').hidden = configured;
  document.querySelector('.welcome h2').textContent = configured ? `在 ${directory} 里继续` : '开始一项任务';
  document.querySelector('.welcome > p').textContent = configured ? '描述要完成的改动，或引用文件开始。' : '选择工作区，连接您使用的模型。';
  $('policy-label').textContent = policyNames[config.security_profile] || '平衡';
  $('archived-notice').hidden = !session?.archived;
  $('pin-current').textContent = session?.pinned ? '取消置顶' : '置顶会话';
  $('archive-current').textContent = session?.archived ? '恢复会话' : '归档会话';
  renderSessions(); renderMessages(); renderLedger(); renderApproval(); renderQueue(); renderAttachments(); renderInputReceipt(); renderTaskPlan();
  const usage = state.usage || {};
  for (const [id, key] of [['usage-calls', 'api_calls'], ['usage-commands', 'commands'], ['usage-input', 'prompt_tokens'], ['usage-output', 'completion_tokens'], ['usage-saved', 'estimated_saved_api_calls']]) $(id).textContent = number(usage[key]);
  const usageReported = usage.reported === true;
  if (usage.legacy_turns) $('usage-calls').textContent = usage.api_calls ? `≥ ${number(usage.api_calls)}` : '—';
  if (!usageReported) {
    $('usage-input').textContent = usage.input_reported ? `≥ ${number(usage.prompt_tokens)}` : '—';
    $('usage-output').textContent = usage.output_reported ? `≥ ${number(usage.completion_tokens)}` : '—';
  }
  const usageDetails = [];
  if (usage.logical_turns) usageDetails.push(`${number(usage.logical_turns)} 个逻辑轮`);
  if (usage.unknown_usage_requests) usageDetails.push(`${number(usage.unknown_usage_requests)} 次未报用量`);
  if (usage.partial_usage_requests) usageDetails.push(`${number(usage.partial_usage_requests)} 次用量不完整`);
  if (usage.legacy_turns) usageDetails.push(`${number(usage.legacy_turns)} 个旧轮未记录请求次数`);
  document.querySelector('.usage-note').textContent = `${usageDetails.length ? usageDetails.join(' · ') + '。' : ''}往返估算以每个工具单独返回模型为对照。`;
  $('recovery').hidden = !state.recovery_required;
  $('recovery-details').textContent = (state.recovery || []).map(item => `${item.tool || '未知工具'} · ${item.id || '无编号'}\n${item.cmd || item.input_summary || item.path || '请核对工作区实际状态'}${item.input_hash ? `\n输入摘要 ${item.input_hash}` : ''}`).join('\n\n');
  updateControls();
  return true;
}
function renderSessions() {
  const list = $('session-list'); list.replaceChildren();
  const query = $('session-search').value.trim().toLowerCase();
  const sessions = (state.sessions || []).filter(item => (showArchived || !item.archived) && (!query || (item.title || '新会话').toLowerCase().includes(query))).sort((a,b) => Number(b.pinned) - Number(a.pinned));
  $('session-count').textContent = sessions.length;
  if (!sessions.length) { list.append(element('p', 'muted side-empty', query ? '没有匹配的会话' : state.cwd ? '新会话将在这里保存' : '选择工作区后查看历史会话')); return; }
  for (const item of sessions) {
    const row = element('div', `session-row${item.id === state.session_id ? ' active' : ''}`);
    const button = element('button', 'session-button');
    button.dataset.sessionId = item.id;
    button.setAttribute('aria-current', item.id === state.session_id ? 'true' : 'false');
    button.title = item.title || '新会话';
    button.append(element('strong', '', `${item.pinned ? '· ' : ''}${item.title || '新会话'}`));
    const date = new Date(item.updated_at * 1000);
    button.append(element('small', '', item.archived ? '已归档' : Number.isNaN(date.getTime()) ? '本地会话' : sessionDate.format(date)));
    button.addEventListener('click', () => selectSession(item.id));
    const menu = element('button', 'session-menu-button', '···');
    menu.setAttribute('aria-label', `编辑会话：${item.title || '新会话'}`);
    menu.addEventListener('click', async () => { if (item.id !== state.session_id) { const result = await selectSession(item.id); if (!result) return; } $('more-menu').open = true; $('rename-current').focus(); });
    row.append(button, menu); list.append(row);
  }
}
async function selectSession(id) {
  if (running() || busy || !connected) return null;
  return perform(() => api.request('resume_session', { session_id: id }), { navigation: true });
}
function positionBottomButton() {
  const box = $('messages-scroll').getBoundingClientRect(), parent = document.querySelector('.conversation').getBoundingClientRect();
  $('back-to-bottom').style.bottom = Math.max(8, parent.bottom - box.bottom + 8) + 'px';
}
function renderMessages() {
  const scroller = $('messages-scroll'), list = $('message-list');
  const changedContext = messageContext !== contextKey(state);
  if (changedContext) { list.replaceChildren(); messageNodes = []; messageContext = contextKey(state); followBottom = true; }
  const messages = state.messages || [], previous = new Map(messageNodes.map(record => [record.id, record])), nextNodes = [];
  $('welcome').hidden = messages.length > 0;
  list.hidden = messages.length === 0;
  const conversation = document.querySelector('.conversation'), isDraft = messages.length === 0 && !running();
  const composerBefore = $('composer').getBoundingClientRect(), changedPlacement = conversation.classList.contains('draft') !== isDraft;
  conversation.classList.toggle('draft',isDraft);
  if (changedPlacement && !changedContext) animateComposerPosition(composerBefore);
  messages.forEach((message, index) => {
    const isUser = message.role === 'user', id = message.id || `legacy-${index}-${message.role}`;
    let record = previous.get(id);
    if (!record || record.role !== message.role) {
      const article = element('article', `message ${isUser ? 'user' : 'assistant'}`), header = element('div', 'message-header');
      article.dataset.messageId = id;
      if (!changedContext) article.classList.add('message-new');
      header.append(element('span', 'message-role', isUser ? '您' : message.role === 'tool' ? '工具结果' : '续想'));
      const copy = element('button', 'message-copy', '复制'); copy.setAttribute('aria-label', '复制此消息');
      const body = element('div', 'message-body'), stream = element('div', 'stream-label');
      record = { id, article, body, stream, role: message.role, content: null, message };
      copy.addEventListener('click', async () => { try { await api.copyText(String(record.message.content || '')); toast('已复制消息'); } catch { showError('无法写入剪贴板，请选择文本后复制'); } });
      header.append(copy); article.append(header, body, stream);
    }
    previous.delete(id); nextNodes.push(record);
    if (list.children[index] !== record.article) list.insertBefore(record.article, list.children[index] || null);
    record.message = message;
    if (message.progress && !record.progress) {
      record.progress = element('details', 'message-progress');
      record.progress.append(element('summary', '', '查看处理过程'), element('div', 'message-body'));
      record.body.before(record.progress);
    }
    if (record.progress) {
      record.progress.hidden = !message.progress;
      if (record.progressText !== message.progress) {
        record.progressText = message.progress;
        record.progress.lastChild.textContent = message.progress || '';
      }
    }
    const content = String(message.content || '');
    if (content !== record.content) {
      if (isUser) record.body.textContent = content;
      else updateMarkdown(record, content);
      record.content = content;
    }
    record.stream.hidden = true;
  });
  for (const record of previous.values()) record.article.remove();
  messageNodes = nextNodes; positionBottomButton();
  if (followBottom) scroller.scrollTop = messages.length ? scroller.scrollHeight : 0;
  $('back-to-bottom').hidden = followBottom || messages.length === 0;
}
const ledgerStatuses = { success: '成功', failed: '失败', conflict: '冲突', unknown: '待核对', pending: '排队', running: '执行中', approval: '等待授权', cancelled: '已停止', denied: '已拒绝', error: '错误', skipped: '已跳过' };
function renderActivity(ledger = [...(state.ledger || []), ...activeTools.values()]) {
  const count = Math.max(ledger.length, state.usage?.commands || 0);
  const caption = count > ledger.length ? `最近 ${number(ledger.length)} / ${number(count)}` : number(count);
  $('ledger-count').textContent = number(count);
  $('ledger-count').title = caption;
  const latest = ledger.at(-1);
  const active = running(), current = [...activeTools.values()].at(-1);
  function summary() {
    const counts = new Map();
    for (const item of ledger) {
      const label = ledgerStatuses[item.status] || '待核对';
      counts.set(label, (counts.get(label) || 0) + 1);
    }
    return [...counts].map(([label, count]) => `${label} ${count}`).join(' · ');
  }
  const activity = current ? `${current.tool} · ${current.path || current.input_summary || '执行中'}` : active ? (statusNotice || (activityPhase === 'thinking' ? '正在思考' : activityPhase === 'waiting_feedback' ? '等待工具结果' : '正在生成')) : summary();
  const activityText = element('span','activity-text',activity);
  $('execution-summary').replaceChildren(element('span',`activity-dot${active ? ' active' : ''}`), activityText,element('span','activity-detail',ledger.length ? `${caption} 项操作 ›` : '查看活动 ›'));
  $('execution-summary').title = latest?.output_summary || latest?.path || '打开执行账本';
  $('execution-summary').hidden = Boolean(state.pending_approval) || (!ledger.length && !active);
}

function renderLedger() {
  const list = $('ledger-list');
  const ledger = [...(state.ledger || []), ...activeTools.values()];
  renderActivity(ledger);
  if (!ledger.length) {
    if (list.firstElementChild?.classList.contains('ledger-empty')) return;
    const empty = element('div', 'ledger-empty');
    empty.append(element('span', 'empty-ledger-mark', '≡'), element('h3', '', '尚无工具执行'), element('p', '', '文件读写、命令和联网操作将在这里逐条记录。'));
    list.replaceChildren(empty);
    return;
  }
  const flows = { delayed: '持续执行', blocking: '等待结果', confirm: '需授权' };
  const risks = { low: '低风险', medium: '中风险', high: '高风险' };
  // Reuse settled receipts as the 500-row window advances. A new snapshot
  // can still change a row's status, clipping or text under the same reference.
  const previous = new Map(Array.from(list.children, node => [node.dataset.entry, node]));
  const rows = ledger.map((item, index) => {
    const key = item.evidence_ref || `${item.id}-${index}`;
    const old = previous.get(key);
    const visibleStatus = state.pending_approval?.tool === item.tool && item.status === 'running' ? 'approval' : item.status;
    const value = JSON.stringify([item, visibleStatus]);
    if (old?.rendered === value) { previous.delete(key); return old; }
    const entry = element('details', 'ledger-entry');
    entry.dataset.entry = key; entry.dataset.receiptId = String(item.id || '');
    entry.rendered = value; entry.open = old?.open ?? false;
    const summary = element('summary'); const top = element('div', 'ledger-top');
    const statusClass = ['failed', 'error', 'denied', 'conflict', 'unknown'].includes(visibleStatus) ? 'failed' : ['pending', 'running', 'approval'].includes(visibleStatus) ? 'pending' : '';
    top.append(element('span', 'ledger-tool', item.tool || '工具'), element('span', `ledger-status ${statusClass}`, ledgerStatuses[visibleStatus] || visibleStatus || '待确认'), element('span', 'ledger-id', `#${item.id || index + 1}`));
    summary.append(top, element('div', 'ledger-path', item.path || item.output_summary || '展开查看执行详情'));
    if (item.dest) summary.append(element('div', 'ledger-path', `→ ${item.dest}`));
    const meta = element('div', 'ledger-meta');
    meta.append(element('span', '', flows[item.flow] || item.flow || '工具调用'), element('span', '', risks[item.risk] || item.risk || ''));
    if (item.request_ref) meta.append(element('span', '', item.request_ref.replace('request:', '请求 ')));
    summary.append(meta); entry.append(summary);
    const size = item.bytes_written ? `${item.tool === 'read' ? '读取' : '写入'} ${number(item.bytes_written)} 字节` : '';
    const detail = [item.output_summary, item.read_note, item.error, size, item.exit_code != null ? `退出码 ${item.exit_code}` : ''].filter(Boolean).join('\n');
    entry.append(element('div', 'ledger-detail', detail || '没有额外执行详情'));
    if (item.evidence_ref) {
      const action = item.output_sizes?.error ? '查看错误' : Object.keys(item.output_sizes || {}).length ? '查看输出' : '查看回执';
      const button = element('button', 'ledger-output', action + ' · ' + item.evidence_ref);
      button.addEventListener('click', () => openReceipt(item.evidence_ref));
      entry.append(button);
    }
    return entry;
  });
  for (const node of previous.values()) node.remove();
  rows.forEach((entry, i) => {
    if (list.children[i] !== entry) list.insertBefore(entry, list.children[i] || null);
  });
}
function renderApproval() {
  const pending = state.pending_approval;
  $('approval').hidden = !pending;
  $('composer').hidden = Boolean(pending);
  document.querySelector('.context-footer').hidden = Boolean(pending);
  if (pending) $('execution-summary').hidden = true;
  if (pending) {
    if ($('approval').dataset.requestId !== pending.request_id) {
      closeComposerPopover();
      $('approval').dataset.requestId = pending.request_id; $('approval-command').classList.remove('expanded'); $('approval-details').open = false;
      $('expand-approval-command').setAttribute('aria-expanded','false'); $('expand-approval-command').textContent = '展开命令';
      $('approval').focus({preventScroll:true});
    }
    $('approval-tool').textContent = pending.tool;
    $('approval-title').textContent = ['bash','python'].includes(pending.tool) ? '运行这段命令？' : '允许这次操作？';
    const input = pending.input, field = ['cmd','command','code','path','url'].find(key => input && typeof input === 'object' && input[key]);
    $('approval-command').textContent = field ? input[field] : typeof input === 'string' ? input : JSON.stringify(input,null,2);
    const extras = field ? Object.fromEntries(Object.entries(input).filter(([key,value]) => key !== field && key !== 'cwd' && value !== null)) : {};
    $('approval-details').hidden = !Object.keys(extras).length; $('approval-params').textContent = JSON.stringify(extras,null,2);
    $('approval-location').textContent = `工作区 · ${(input?.cwd || state.cwd).split(/[\\/]/).filter(Boolean).pop()}`; $('approval-location').title = input?.cwd || state.cwd;
    requestAnimationFrame(() => { $('expand-approval-command').hidden = $('approval-command').scrollHeight <= 3*parseFloat(getComputedStyle($('approval-command')).lineHeight)+24; });
  }
}
function scheduleRefresh() {
  // A continuous stream after a sequence gap must not postpone recovery.
  if (refreshTimer) return;
  refreshTimer = setTimeout(async () => {
    refreshTimer = null;
    try { applyState(await api.request('get_state')); } catch (error) { showError(error.message); }
  }, 100);
}
function openSettings(page = 'connection') {
  if (running() || busy || !connected) return;
  closeComposerPopover();
  const form = $('settings-form');
  for (const name of ['provider', 'model', 'base_url', 'api_path', 'max_tokens', 'max_run_turns', 'max_run_seconds', 'security_profile', 'thinking_budget']) form.elements.namedItem(name).value = state.config[name] ?? '';
  form.elements.namedItem('thinking_mode').value = state.config.thinking_mode || 'disabled';
  form.elements.namedItem('reasoning_effort').value = state.config.reasoning_effort || 'high';
  form.elements.namedItem('enable_native_tools').checked = state.config.enable_native_tools === true;
  form.elements.namedItem('system_prompt').value = state.config.system_prompt ?? '';
  $('engineering-guidance').value = state.config.system_prompt?.trim() ? 'custom' : state.config.use_builtin_system_prompt !== false ? 'recommended' : 'off';
  updateEngineeringGuidance();
  form.elements.namedItem('api_key').value = '';
  form.elements.namedItem('api_key').disabled = false;
  form.elements.namedItem('clear_api_key').checked = false;
  const editor = $('runtime-config');
  editor.defaultValue = JSON.stringify(state.runtime_config ?? {}, null, 2);
  editor.value = editor.defaultValue;
  $('runtime-config-fields').textContent = `可用字段：${(state.runtime_config_fields ?? []).join('、')}`;
  $('key-state').textContent = state.settings_warning ? '未解锁 · 请替换或清除密钥' : state.config.has_api_key ? '已加密保存 · 留空保留' : '尚未保存';
  $('settings-error').hidden = true;
  $('settings-search').value = ''; $('settings-search-results').hidden = true;
  syncRuntimeFields(); selectSettingsPage(typeof page === 'string' ? page : 'connection');
  updatePolicy(); updateThinkingSettings(); $('settings-dialog').showModal();
}
function closeSettings() { if (!busy) { $('settings-dialog').close(); $('settings-form').elements.namedItem('api_key').value = ''; } }
function updatePolicy() { $('policy-description').textContent = policies[$('settings-form').elements.namedItem('security_profile').value]; }
function updateEngineeringGuidance() { $('custom-engineering-guidance').hidden = $('engineering-guidance').value !== 'custom'; }
async function chooseWorkspace() { await perform(() => api.chooseWorkspace(), { navigation: true }); }
for (const id of ['workspace', 'setup-workspace']) $(id).addEventListener('click', chooseWorkspace);
for (const id of ['settings-side', 'setup-model']) $(id).addEventListener('click', () => openSettings());
for (const id of ['close-settings', 'cancel-settings']) $(id).addEventListener('click', closeSettings);
$('settings-dialog').addEventListener('cancel', event => { if (busy) event.preventDefault(); else $('settings-form').elements.namedItem('api_key').value = ''; });
$('settings-form').elements.namedItem('security_profile').addEventListener('change', updatePolicy);
$('engineering-guidance').addEventListener('change', updateEngineeringGuidance);
$('settings-form').elements.namedItem('clear_api_key').addEventListener('change', event => { $('settings-form').elements.namedItem('api_key').disabled = event.target.checked; });
$('settings-form').addEventListener('submit', async event => {
  event.preventDefault(); $('settings-error').hidden = true;
  const values = Object.fromEntries(new FormData(event.currentTarget));
  for (const field of ['max_run_turns', 'max_run_seconds']) values[field] = values[field] === '' ? null : Number(values[field]);
  values.thinking_budget = Number(values.thinking_budget);
  values.max_tokens = values.max_tokens.trim() === '' ? null : Number(values.max_tokens);
  values.clear_api_key = event.currentTarget.elements.namedItem('clear_api_key').checked;
  values.enable_native_tools = event.currentTarget.elements.namedItem('enable_native_tools').checked;
  values.use_builtin_system_prompt = $('engineering-guidance').value === 'recommended';
  values.system_prompt = $('engineering-guidance').value === 'custom' ? event.currentTarget.elements.namedItem('system_prompt').value : '';
  values.thinking_mode = event.currentTarget.elements.namedItem('thinking_mode').value;
  values.reasoning_effort = event.currentTarget.elements.namedItem('reasoning_effort').value;
  const result = await perform(() => {
    const editor = $('runtime-config');
    if (editor.value !== editor.defaultValue) {
      try { values.runtime_config = JSON.parse(editor.value); }
      catch { throw new Error('更多运行配置不是有效的 JSON。请检查引号、逗号和括号。'); }
    }
    return api.request('configure', values);
  }, { settings: true });
  if (result) { closeSettings(); $('error-banner').hidden = true; toast('设置已保存'); }
});
$('new-session').addEventListener('click', () => perform(() => api.request('new_session'), { navigation: true }));
$('fork').addEventListener('click', () => perform(() => api.request('fork_session'), { notify: '已从当前会话创建分支', navigation: true }));
$('fork-cli').addEventListener('click', () => perform(async () => {
  $('more-menu').open = false;
  const { command } = await api.request('fork_cli_session', { session_id: state.session_id });
  try {
    await api.copyText(command);
    toast('已创建独立分支，请在同一工作区的 ThinkFlow 命令行粘贴 /resume 指令');
  } catch {
    showError('分支已创建，复制失败。请在 ThinkFlow 命令行输入 ' + command);
  }
}));
$('compact').addEventListener('click', () => perform(() => api.request('compact'), { notify: '上下文压缩已处理' }));
$('export').addEventListener('click', async () => { const result = await perform(() => api.exportDialog()); if (result?.saved) toast('会话已导出'); });
function toggleLedger(force) {
  const visible = typeof force === 'boolean' ? force : $('workbench').classList.contains('ledger-hidden');
  animatePane('inspector',visible,parseFloat(getComputedStyle($('workbench')).getPropertyValue('--inspector-width')));
  $('workbench').classList.toggle('ledger-hidden', !visible);
  constrainPaneWidths();
  if (visible) onWorkspacePanelShown(); else onWorkspacePanelHidden();
  syncPanelButtons();
  if (!visible && $('inspector').contains(document.activeElement)) $('toggle-ledger').focus();
}
$('toggle-ledger').addEventListener('click', () => openWorkspacePane('execution'));
$('close-ledger').addEventListener('click', () => toggleLedger(false));
$('execution-summary').addEventListener('click', () => { selectWorkspaceTab('execution'); toggleLedger(true); });
$('dismiss-error').addEventListener('click', () => { $('error-banner').hidden = true; });
$('prompt').addEventListener('input', () => { resizePrompt(); saveDraft(); updateControls(); });
$('prompt').addEventListener('compositionstart', () => { composing = true; });
$('prompt').addEventListener('compositionend', () => { composing = false; });
$('input-delivery').addEventListener('change', updateControls);
$('prompt').addEventListener('keydown', event => {
  if (event.key !== 'Enter' || event.shiftKey || event.isComposing || composing || event.keyCode === 229) return;
  if (event.altKey && !running()) return;
  event.preventDefault();
  submitComposer(event.altKey);
});
$('composer').addEventListener('submit', event => {
  event.preventDefault();
  submitComposer();
});
function submitComposer(queueNext = false) {
  if (busy || sending || pendingInput || !canRun() || !$('prompt').value.trim()) return;
  if ($('prompt').value.length > 200000) { showError('每条任务最多20万字符'); return; }
  if (queue.filter(item => item.status !== 'running').length >= 20) { showError('最多20条待发任务，请先移除或等待执行。'); return; }
  const delivery = queueNext || !running() ? 'follow_up' : $('input-delivery').value;
  submitPrompt($('prompt').value, { delivery });
}
$('stop').addEventListener('click', () => perform(() => api.request('cancel'), { notify: '已停止当前运行，后续任务已保留并暂停' }));
for (const [id, approved] of [['approve', true], ['reject', false]]) $(id).addEventListener('click', async () => {
  const request_id = state.pending_approval?.request_id;
  if (!request_id) return;
  const result = await perform(() => api.request('approve', { request_id, approved }));
  if (result?.accepted) { state.pending_approval = null; renderApproval(); scheduleRefresh(); }
});
$('acknowledge-recovery').addEventListener('click', async () => { const result = await perform(() => api.request('acknowledge_recovery'), { notify: '已确认恢复；旧操作不会自动重放' }); if (result) $('error-banner').hidden = true; });
document.addEventListener('keydown', event => {
  if (event.key === 'Escape' && !event.isComposing && !composing && running() && !document.querySelector('dialog[open]') && !activeComposerPopover && !$('more-menu').open && !$('terminal-panel').contains(event.target)) {
    event.preventDefault(); $('stop').click(); return;
  }
  if (!event.ctrlKey || event.altKey || event.isComposing || composing) return;
  const key = event.key.toLowerCase();
  if (key === 'k') { event.preventDefault(); if (!$('command-dialog').open && !document.querySelector('dialog[open]')) openCommand(); }
  else if (document.querySelector('dialog[open]')) return;
  else if (key === 'n') { event.preventDefault(); if (!$('new-session').disabled) $('new-session').click(); }
  else if (key === 'b') { event.preventDefault(); toggleSidebar(); }
  else if (key === ',') { event.preventDefault(); openSettings(); }
  else if (key === '/') { event.preventDefault(); $('shortcuts-dialog').showModal(); }
});
api.onEvent(event => {
  if (event.type === 'terminal_output' || event.type === 'terminal_exit') { handleTerminalEvent(event); return; }
  if (event.type === 'backend_error') { connected = false; state.status = 'error'; state.pending_approval = null; activeTools.clear(); render(); showError(`${event.message}。请重新启动续想，再查询未确认提交的回执。`); return; }
  if (event.type === 'state' && event.state) { clearTimeout(renderTimer); renderTimer = null; applyState(event.state); return; }
  if (!acceptProjection(event)) return;
  if (event.type === 'text_delta') {
    state.messages ||= [];
    let message = event.message_id ? state.messages.find(item => item.id === event.message_id) : state.messages.at(-1);
    if (!message || message.role !== 'assistant') { message = { id: event.message_id || `stream-${projectionStream}-${projectionSeq}`, role: 'assistant', content: '' }; state.messages.push(message); }
    message.content += event.text || '';
    if (!renderTimer) renderTimer = setTimeout(() => { renderTimer = null; renderMessages(); }, 64);
  } else if (event.type === 'reasoning_activity') { activityPhase = 'thinking'; statusNotice = ''; renderActivity(); }
  else if (event.type === 'stream_started') { activityPhase = 'generating'; statusNotice = ''; renderActivity(); }
  else if (event.type === 'stream_finished') { activityPhase = 'waiting_feedback'; renderActivity(); }
  else if (event.type === 'status_notice') { statusNotice = event.message || ''; renderActivity(); }
  else if (event.type === 'workspace_changed') {
    const names = event.changes.map(item => item.path).slice(0, 2).join('、');
    toast('已提醒模型重新核对 ' + names + (event.changes.length > 2 ? ' 等 ' + event.changes.length + ' 个文件' : ''));
  }
  else if (event.type === 'error') { showError(event.message || event.error || '本次运行发生错误，请查看执行详情。'); scheduleRefresh(); }
  else if (event.type === 'approval_required') { state.pending_approval = event; state.status = 'approval'; renderApproval(); updateControls(); scheduleRefresh(); }
  else if (event.type === 'tool_started') { activeTools.set(`${event.channel}:${event.id}`, { ...event, status: 'running' }); renderLedger(); }
  else if (event.type === 'tool_completed') { activeTools.delete(`${event.channel}:${event.id}`); renderLedger(); scheduleRefresh(); markWorkspaceDirty(); }
  else if (event.type === 'run_finished') { scheduleRefresh(); markWorkspaceDirty(); }
  else if (event.type.startsWith('input_') || event.type.startsWith('queue_')) scheduleRefresh();
});
function toggleSidebar() {
  const visible = $('workbench').classList.contains('sidebar-hidden');
  setSidebarVisible(visible); writeLocal('sidebar-hidden',!visible);
}
function openCommand() {
  $('command-search').value = ''; renderCommand(); $('command-dialog').showModal(); $('command-search').focus();
}
function renderCommand() {
  const query = $('command-search').value.trim().toLowerCase(), list = $('command-results'); list.replaceChildren();
  const actions = [['新建会话','new-session'],['设置','settings-top'],['选择工作区','workspace'],['最近工作区','recent-workspaces'],['查看文件','open-files'],['查看变更','open-changes'],['终端','toggle-terminal'],['查看执行账本','execution-summary'],['快捷键','show-shortcuts'],['创建分支','fork'],['在命令行接续','fork-cli'],['压缩上下文','compact'],['导出会话','export']];
  for (const [title,id] of actions.filter(([title]) => !query || title.includes(query))) {
    const button = element('button','command-result',title); button.disabled = $(id).disabled;
    button.addEventListener('click', () => { $('command-dialog').close(); $(id).click(); }); list.append(button);
  }
  for (const session of (state.sessions || []).filter(item => !query || (item.title || '新会话').toLowerCase().includes(query))) {
    const button = element('button','command-result',session.title || '新会话'); button.append(element('small','',session.archived ? '会话 · 已归档' : session.pinned ? '会话 · 已置顶' : '会话'));
    button.disabled = running() || busy || !connected;
    button.addEventListener('click', () => { $('command-dialog').close(); selectSession(session.id); }); list.append(button);
  }
  if (!list.childElementCount) list.append(element('p','side-empty','没有匹配的会话或操作'));
}
function openRename() {
  if ($('rename-current').disabled) return;
  $('more-menu').open = false; $('rename-input').value = currentSession()?.title || '新会话';
  $('rename-dialog').showModal(); $('rename-input').select();
}
function initializeNavigation() {
  $('toggle-sidebar').addEventListener('click', toggleSidebar);
  $('session-search').addEventListener('input', () => { renderSessions(); updateControls(); });
  $('toggle-session-search').addEventListener('click', () => { const input = $('session-search'); input.hidden = !input.hidden; $('toggle-session-search').setAttribute('aria-expanded',String(!input.hidden)); if (!input.hidden) input.focus(); else { input.value = ''; renderSessions(); } });
  $('session-search').addEventListener('keydown',event=>{if(event.key==='Escape'&&!event.isComposing){event.preventDefault();$('toggle-session-search').click();$('toggle-session-search').focus();}});
  $('show-archived').addEventListener('click', () => { showArchived = !showArchived; $('show-archived').setAttribute('aria-pressed',String(showArchived)); $('show-archived').textContent = showArchived ? '隐藏归档' : '显示归档'; renderSessions(); updateControls(); });
  $('rename-current').addEventListener('click', openRename);
  $('cancel-rename').addEventListener('click', () => $('rename-dialog').close());
  $('rename-form').addEventListener('submit', async event => { event.preventDefault(); const title = $('rename-input').value.trim(); if (!title) return; const result = await perform(() => api.request('update_session',{session_id:state.session_id,title})); if (result) $('rename-dialog').close(); });
  $('pin-current').addEventListener('click', () => { $('more-menu').open = false; perform(() => api.request('update_session',{session_id:state.session_id,pinned:!currentSession()?.pinned})); });
  $('archive-current').addEventListener('click', () => { $('more-menu').open = false; perform(() => api.request('update_session',{session_id:state.session_id,archived:!currentSession()?.archived})); });
  $('open-command').addEventListener('click', openCommand);
  $('close-command').addEventListener('click', () => $('command-dialog').close());
  $('command-search').addEventListener('input',renderCommand);
  $('command-search').addEventListener('keydown',event => { if (event.key === 'ArrowDown') { event.preventDefault(); $('command-results').querySelector('button:not(:disabled)')?.focus(); } if (event.key === 'Enter') { event.preventDefault(); $('command-results').querySelector('button:not(:disabled)')?.click(); } });
  $('command-results').addEventListener('keydown',event => { if (!['ArrowDown','ArrowUp'].includes(event.key)) return; event.preventDefault(); const buttons = [...$('command-results').querySelectorAll('button:not(:disabled)')], index = buttons.indexOf(document.activeElement); buttons[(index + (event.key === 'ArrowDown' ? 1 : -1) + buttons.length) % buttons.length]?.focus(); });
  $('show-shortcuts').addEventListener('click', () => { $('more-menu').open = false; $('shortcuts-dialog').showModal(); });
  $('close-shortcuts').addEventListener('click', () => $('shortcuts-dialog').close());
  $('recent-workspaces').addEventListener('click', () => {
    const list = $('recent-list'); list.replaceChildren();
    for (const item of state.recent_workspaces || []) {
      const button = element('button','recent-item',item.name || item.path); button.append(element('small','',item.path));
      button.disabled = busy || running() || !connected;
      button.addEventListener('click', async () => { const result = await perform(() => api.openRecentWorkspace(item.path), { navigation: true }); if (result) $('workspace-dialog').close(); }); list.append(button);
    }
    if (!list.childElementCount) list.append(element('p','muted','暂无最近工作区'));
    $('workspace-dialog').showModal();
  });
  $('close-recent').addEventListener('click', () => $('workspace-dialog').close());
  $('resume-queue').addEventListener('click', () => perform(() => api.request('resume_queue')));
  $('pause-queue').addEventListener('click', () => perform(() => api.request('pause_queue')));
  $('messages-scroll').addEventListener('scroll', () => { const box = $('messages-scroll'); followBottom = box.scrollHeight - box.scrollTop - box.clientHeight <= 1; $('back-to-bottom').hidden = followBottom || !state.messages?.length; });
  $('back-to-bottom').addEventListener('click', () => { followBottom = true; $('messages-scroll').scrollTop = $('messages-scroll').scrollHeight; $('back-to-bottom').hidden = true; });
  document.addEventListener('click',event => { if (!$('more-menu').contains(event.target)) $('more-menu').open = false; });
  document.addEventListener('keydown',event => { if (event.key === 'Escape' && $('more-menu').open) { $('more-menu').open = false; $('more-menu').querySelector('summary').focus(); } });
  for (const id of ['settings-dialog','command-dialog','rename-dialog','workspace-dialog','shortcuts-dialog']) $(id).addEventListener('close', () => { if (!document.querySelector('dialog[open]')) $('prompt').focus(); });
  new ResizeObserver(() => { positionBottomButton(); resizePrompt(); }).observe($('messages-scroll'));
  addEventListener('beforeunload', saveDraft);
}
initializeWorkbenchLayout();
initializeTerminalPanel();
initializeDeveloperSettings();
initializeSettingsPanel();
initializeGitPanel();
initializeComposerControls();
initializeNavigation();
initializeInputController();
initializeReceiptView();
initializeWorkspacePanel();
initializeModelTools();
updateControls();
api.request('get_state').then(applyState).catch(error => { connected = false; render(); showError(error.message); });
