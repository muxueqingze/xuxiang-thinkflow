// Output belongs to a session and a receipt, not to a row in the visible window.
let receiptRequest = 0;
let currentReceipt;

function resetReceiptView() {
  receiptRequest++;
  currentReceipt = null;
  $('ledger-list').replaceChildren();
  $('receipt-dialog').close();
  $('receipt-reference').value = '';
  $('receipt-query').value = '';
  $('receipt-text').replaceChildren();
  $('receipt-description').textContent = '';
}

async function openReceipt(reference) {
  $('receipt-query').value = '';
  await loadReceiptPage(reference, '', 0, '');
}

async function loadReceiptPage(reference, output, offset, query) {
  const request = ++receiptRequest;
  const session_id = state.session_id;
  const controls = ['receipt-part','receipt-query','receipt-find','receipt-prev','receipt-next','receipt-copy'];
  const focused = document.activeElement;
  const disabled = controls.map(id => $(id).disabled);
  const restore = () => {
    controls.forEach((id, i) => { $(id).disabled = disabled[i]; });
    if (controls.includes(focused.id)) focused.focus();
  };
  if ($('receipt-dialog').open) controls.forEach(id => { $(id).disabled = true; });
  try {
    const result = await api.request('receipt_view', { session_id, reference, output, offset, query });
    if (receiptRequest !== request || session_id !== state.session_id) return;
    restore();
    const { page, selected, outputs } = result;
    const statuses = {success:'成功', failed:'失败', denied:'已拒绝', error:'错误', conflict:'冲突', skipped:'已跳过', cancelled:'已停止', unknown:'待核对'};
    const labels = {stdout:'标准输出', stderr:'标准错误', error:'错误详情', result_content:'执行说明',
      content:'命令正文', old_text:'修改前', new_text:'修改后'};
    const types = {read:'读取', list_files:'目录', grep:'搜索', glob:'路径匹配', write:'写入', edit:'编辑'};
    const partial = result.truncated && ['read','list_files','glob','grep'].includes(result.tool);
    $('receipt-title').textContent = [types[result.tool] || result.tool || '工具回执', result.id && '#' + result.id, result.reference, statuses[result.status] || result.status].filter(Boolean).join('  ·  ');
    $('receipt-description').textContent = [result.request_ref?.replace('request:', '请求 '), result.path, result.read_note, partial ? '本次只返回了部分内容' : '', page && result.error].filter(Boolean).join('  ·  ') || (page ? result.summary : '');
    $('receipt-search').hidden = !page;
    const part = $('receipt-part');
    part.replaceChildren(...outputs.map(item => new Option((labels[item.name] || item.name) + ' · ' + number(item.chars) + ' 字', item.name)));
    part.value = selected;
    part.hidden = outputs.length < 2;
    const text = $('receipt-text');
    const miss = page?.match === -1;
    const found = page?.match >= 0 && !!query;
    currentReceipt = { reference:result.reference, output:selected, page, query, text:page?.text || '' };
    if (found) {
      // JavaScript string indices count UTF-16 units. The archive counts Unicode code points.
      const pos = page.match - page.start;
      const chars = Array.from(page.text);
      const end = pos + Array.from(query).length;
      text.replaceChildren(chars.slice(0, pos).join(''), element('mark', '', chars.slice(pos, end).join('')), chars.slice(end).join(''));
    } else {
      text.textContent = miss ? (offset ? '已到最后一处，再查找将从头开始。' : '未找到匹配内容。') : page?.text || result.error || result.summary || '没有额外输出。';
    }
    $('receipt-find').textContent = found && $('receipt-query').value === query ? '下一处' : '查找';
    $('receipt-range').textContent = !page ? '执行摘要' : miss ? '共 ' + number(page.total) + ' 字符' :
      (found ? '命中第 ' + number(page.match + 1) + ' 字符  ·  ' : '') + number(page.start + 1) + '–' + number(page.end) + ' / ' + number(page.total) + ' 字符';
    $('receipt-prev').disabled = !page || (!miss && !page.start);
    $('receipt-prev').textContent = miss ? '回到开头' : '上一页';
    $('receipt-next').disabled = !page || miss || page.end >= page.total;
    $('receipt-copy').disabled = !page?.text;
    if (!$('receipt-dialog').open) {
      $('receipt-dialog').showModal();
      if (page) $('receipt-query').focus();
    }
    text.scrollTop = 0;
    if (found) text.querySelector('mark').scrollIntoView({block:'nearest'});
  } catch (error) {
    if (request === receiptRequest) {
      restore();
      $('receipt-part').value = currentReceipt?.output || '';
      if ($('receipt-dialog').open) $('receipt-range').textContent = error.message;
      else showError(error.message);
    }
  }
}

function initializeReceiptView() {
  $('receipt-jump').addEventListener('submit', event => {
    event.preventDefault();
    openReceipt($('receipt-reference').value.trim());
  });
  $('receipt-close').addEventListener('click', () => $('receipt-dialog').close());
  $('receipt-dialog').addEventListener('close', () => {
    receiptRequest++;
    currentReceipt = null;
    for (const id of ['receipt-part', 'receipt-query', 'receipt-find']) $(id).disabled = false;
  });
  $('receipt-query').addEventListener('input', () => { $('receipt-find').textContent = '查找'; });
  $('receipt-search').addEventListener('submit', event => {
    event.preventDefault();
    const {reference, output, page, query} = currentReceipt;
    const value = $('receipt-query').value;
    const start = value && value === query && page.match >= 0 ? page.match + Array.from(value).length : 0;
    loadReceiptPage(reference, output, start, value);
  });
  $('receipt-part').addEventListener('change', event => {
    loadReceiptPage(currentReceipt.reference, event.target.value, 0, $('receipt-query').value);
  });
  $('receipt-prev').addEventListener('click', () => {
    const {reference, output, page} = currentReceipt;
    loadReceiptPage(reference, output, page.match === -1 ? 0 : Math.max(0, page.start - 8000), '');
  });
  $('receipt-next').addEventListener('click', () => {
    const {reference, output, page} = currentReceipt;
    loadReceiptPage(reference, output, page.end, '');
  });
  $('receipt-copy').addEventListener('click', async () => {
    const request = receiptRequest;
    try {
      await api.copyText(currentReceipt.text);
      if (request === receiptRequest) $('receipt-range').textContent = '已复制本页';
    } catch {
      if (request === receiptRequest) $('receipt-range').textContent = '无法写入剪贴板，请选择文本后复制';
    }
  });
}
