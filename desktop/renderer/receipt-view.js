// Output belongs to a session and a receipt, not to a row in the visible window.
let receiptRequest = 0;
let currentReceipt;
let requestSearch = 0;
let requestOrigin;

function isReceiptKey(value) {
  return /^(?:#|\d+$|receipt:|request:)/.test(value) || state.ledger?.some(row=>row.id===value);
}

function resetLookup() {
  if (!$('receipt-dialog').open) receiptRequest++;
  clearRequestSearch();
  const key = isReceiptKey($('receipt-reference').value.trim());
  $('receipt-lookup').textContent = key ? '查编号' : '查找';
  $('find-literal-request').hidden = !key;
}

function clearRequestSearch() {
  requestSearch++;
  $('request-results').replaceChildren();
  $('request-results').hidden = true;
  $('ledger-list').hidden = false;
}

async function searchRequests(query, offset = 0) {
  const request = ++requestSearch;
  const session_id = state.session_id;
  try {
    const {hits, more} = await api.request('receipt_view', {session_id, reference:'requests', offset, query});
    if (request !== requestSearch || session_id !== state.session_id) return;
    const list = $('request-results');
    const nav = element('div','request-nav');
    const link = (label, action) => {
      const button = element('button','text-button',label);
      button.addEventListener('click',action);
      nav.append(button);
    };
    link('返回执行记录', () => { $('receipt-reference').value=''; resetLookup(); });
    if (offset) link('上一页', () => searchRequests(query,offset-12));
    if (more) link('下一页', () => searchRequests(query,offset+12));
    list.replaceChildren(nav);
    if (!hits.length) list.append(element('p','panel-feedback','未找到对应的用户原话。'));
    for (const row of hits) {
      const hit = element('button','request-hit');
      hit.append(element('strong','',row.ref.replace('request:', '请求 ')),element('span','',row.excerpt));
      hit.addEventListener('click',()=>openReceipt(row.ref,query));
      list.append(hit);
    }
    $('ledger-list').hidden = true;
    list.hidden = false;
    list.scrollTop = 0;
  } catch (error) {
    if (request === requestSearch) showError(error.message);
  }
}

function resetReceiptView() {
  receiptRequest++;
  currentReceipt = null;
  requestOrigin = null;
  $('ledger-list').replaceChildren();
  $('receipt-dialog').close();
  $('receipt-reference').value = '';
  resetLookup();
  $('receipt-query').value = '';
  $('receipt-text').replaceChildren();
  $('receipt-description').textContent = '';
  $('receipt-related').replaceChildren();
}

async function openReceipt(reference, query = '') {
  $('receipt-query').value = query;
  await loadReceiptPage(reference, '', 0, query, 0);
}

async function loadReceiptPage(reference, output, offset, query, relatedOffset = currentReceipt?.relatedOffset || 0) {
  const request = ++receiptRequest;
  const session_id = state.session_id;
  const controls = ['receipt-part','receipt-query','receipt-find','receipt-prev','receipt-next','receipt-copy'];
  const links = $('receipt-related');
  const info = $('receipt-description');
  const focused = document.activeElement;
  const disabled = controls.map(id => $(id).disabled);
  const restore = () => {
    links.inert = false;
    info.inert = false;
    controls.forEach((id, i) => { $(id).disabled = disabled[i]; });
    if (controls.includes(focused.id)) focused.focus();
  };
  if ($('receipt-dialog').open) {
    links.inert = true;
    info.inert = true;
    controls.forEach(id => { $(id).disabled = true; });
  }
  try {
    const result = await api.request('receipt_view', { session_id, reference, output, offset, query, related_offset:relatedOffset });
    if (receiptRequest !== request || session_id !== state.session_id) return;
    restore();
    const { page, selected, outputs } = result;
    const statuses = {success:'成功', failed:'失败', denied:'已拒绝', error:'错误', conflict:'冲突', skipped:'已跳过', cancelled:'已停止', unknown:'待核对'};
    const labels = {stdout:'标准输出', stderr:'标准错误', error:'错误详情', result_content:'执行说明',
      content:'命令正文', old_text:'修改前', new_text:'修改后'};
    const types = {request:'用户原话', read:'读取', list_files:'目录', grep:'搜索', glob:'路径匹配', write:'写入', edit:'编辑', append:'追加'};
    const partial = result.truncated && ['read','list_files','glob','grep'].includes(result.tool);
    const original = result.tool === 'request';
    $('receipt-dialog').classList.toggle('request-view', original);
    $('receipt-title').textContent = original ? result.reference.replace('request:', '第 ') + ' 次交办 · 原话' :
      [types[result.tool] || result.tool || '工具回执', result.id && '#' + result.id, result.reference, statuses[result.status] || result.status].filter(Boolean).join('  ·  ');
    info.replaceChildren();
    if (result.request_ref) {
      const origin = element('button','text-button',result.request_ref.replace('request:', '请求 ')+' · 查看原话');
      origin.addEventListener('click',()=>{
        if (requestOrigin?.reference === result.request_ref) {
          $('receipt-query').value = requestOrigin.query;
            loadReceiptPage(result.request_ref, '', requestOrigin.offset, requestOrigin.query, requestOrigin.relatedOffset);
        } else openReceipt(result.request_ref);
      });
      info.append(origin);
    }
    const detail = [result.path, result.read_note, partial ? '本次只返回了部分内容' : '', page && result.error].filter(Boolean).join('  ·  ') || (page ? result.summary : '');
    if (detail) info.append((result.request_ref ? '  ·  ' : '') + detail);
    links.replaceChildren();
    links.hidden = !result.related?.length;
    if (!links.hidden) {
      const choices = element('select');
      choices.setAttribute('aria-label','本次交办的执行回执');
      const span = relatedOffset || result.related_next != null ?
        (relatedOffset+1)+'–'+(relatedOffset+result.related.length) : result.related.length;
      choices.add(new Option('查看关联操作（'+span+' 条）', ''));
      for (const item of result.related) {
        choices.add(new Option([item.ref, types[item.tool] || item.tool, statuses[item.status] || item.status, item.path].filter(Boolean).join(' · '),item.ref));
      }
      choices.addEventListener('change',()=>{
        if (!choices.value) return;
        requestOrigin = {reference:result.reference, query, offset, relatedOffset};
        openReceipt(choices.value);
      });
      links.append(choices);
      for (const [label, target] of [['上一组', result.related_prev], ['下一组', result.related_next]]) {
        if (target == null) continue;
        const button = element('button', 'text-button', label);
        button.addEventListener('click', () => loadReceiptPage(reference, output, offset, query, target));
        links.append(button);
      }
    }
    $('receipt-search').hidden = !page;
    const part = $('receipt-part');
    part.replaceChildren(...outputs.map(item => new Option((labels[item.name] || item.name) + ' · ' + number(item.chars) + ' 字', item.name)));
    part.value = selected;
    part.hidden = outputs.length < 2;
    const text = $('receipt-text');
    const miss = page?.match === -1;
    const found = page?.match >= 0 && !!query;
    currentReceipt = { reference:result.reference, output:selected, page, query, relatedOffset, text:page?.text || '' };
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
    const value = $('receipt-reference').value.trim();
    if (isReceiptKey(value)) {
      clearRequestSearch();
      openReceipt(value);
    } else searchRequests(value);
  });
  $('receipt-reference').addEventListener('input', resetLookup);
  $('find-literal-request').addEventListener('click', () => {
    receiptRequest++;
    searchRequests($('receipt-reference').value.trim());
  });
  $('receipt-close').addEventListener('click', () => $('receipt-dialog').close());
  $('receipt-dialog').addEventListener('close', () => {
    receiptRequest++;
    currentReceipt = null;
    requestOrigin = null;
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
