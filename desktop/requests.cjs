// Only methods in this table can cross the renderer boundary.
const { DEFAULTS, RUNTIME_CONFIG_FIELDS } = require('./settings.cjs');
const REQUEST_FIELDS = {
  get_state: [],
  receipt_view: ['session_id', 'reference', 'output', 'offset', 'query', 'related_offset'],
  configure: [...Object.keys(DEFAULTS), 'api_key', 'clear_api_key', 'runtime_config', ...RUNTIME_CONFIG_FIELDS],
  new_session: [], resume_session: ['session_id'], fork_session: [], fork_cli_session: ['session_id'],
  update_session: ['session_id', 'title', 'pinned', 'archived'], run: ['prompt'], cancel: [],
  approve: ['request_id', 'approved'], compact: [], acknowledge_recovery: [],
  submit_input: ['command_id', 'prompt', 'session_id', 'attachments', 'delivery'],
  get_input_receipt: ['command_id', 'session_id'], update_input: ['command_id', 'action', 'prompt'],
  resume_queue: [], pause_queue: [], workspace_files: ['path', 'query'], read_workspace_file: ['path'],
  workspace_changes: [], workspace_diff: ['change_id'],
  revert_workspace_change: ['change_id', 'expected_revision'], model_probe: [], model_catalog: [],
  git_status: [], git_diff: ['path', 'staged'], terminal_list: [], terminal_create: ['cols', 'rows'],
  terminal_input: ['id', 'data'], terminal_resize: ['id', 'cols', 'rows'], terminal_close: ['id'],
  runtime_catalog: [], read_catalog_skill: ['name'],
};

function validateParams(method, params) {
  if (!params || typeof params !== 'object' || Array.isArray(params) || JSON.stringify(params).length > 1024 * 1024) throw new Error('请求参数无效或过大');
  if (typeof method !== 'string' || !Object.hasOwn(REQUEST_FIELDS, method)) throw new Error('不支持的操作');
  const fields = REQUEST_FIELDS[method];
  if (Object.keys(params).some(key => !fields.includes(key))) throw new Error('不支持的请求参数');
  if (['run', 'submit_input'].includes(method) && (typeof params.prompt !== 'string' || !params.prompt.trim() || params.prompt.length > 200000)) throw new Error('请输入有效任务，最多 20 万字符');
  if (['submit_input', 'get_input_receipt', 'update_input'].includes(method) && (typeof params.command_id !== 'string' || !/^[A-Za-z0-9_-]{1,128}$/.test(params.command_id))) throw new Error('输入命令编号无效');
  if (['submit_input', 'get_input_receipt', 'receipt_view'].includes(method) && (typeof params.session_id !== 'string' || !/^[a-f0-9]{32}$/.test(params.session_id))) throw new Error('会话标识无效');
  if (method === 'receipt_view' && (typeof params.reference !== 'string' || !params.reference || params.reference.length > 2048 ||
      ('output' in params && typeof params.output !== 'string') ||
      ['offset', 'related_offset'].some(key => key in params && (!Number.isSafeInteger(params[key]) || params[key] < 0)))) throw new Error('回执参数无效');
  if (method === 'submit_input' && params.attachments !== undefined && (!Array.isArray(params.attachments) || params.attachments.length > 8 || params.attachments.some(item => !item || typeof item !== 'object' || Array.isArray(item) || Object.keys(item).sort().join(',') !== 'path,revision' || typeof item.path !== 'string' || item.path.length > 32768 || typeof item.revision !== 'string' || item.revision.length > 128))) throw new Error('附件参数无效');
  if (method === 'update_input' && (!['remove', 'edit'].includes(params.action) || (params.action === 'edit' && (typeof params.prompt !== 'string' || !params.prompt.trim() || params.prompt.length > 200000)))) throw new Error('队列编辑参数无效');
  for (const field of ['path', 'query', 'change_id', 'expected_revision']) if (field in params && (typeof params[field] !== 'string' || params[field].length > (field === 'path' ? 32768 : 2048))) throw new Error('文件参数无效');
  if (method === 'read_workspace_file' && typeof params.path !== 'string') throw new Error('缺少文件路径');
  if (['workspace_diff', 'revert_workspace_change'].includes(method) && (typeof params.change_id !== 'string' || !params.change_id)) throw new Error('缺少变更编号');
  if (method === 'revert_workspace_change' && (typeof params.expected_revision !== 'string' || !/^[a-f0-9]{64}$/.test(params.expected_revision))) throw new Error('文件版本无效');
  if (['resume_session', 'update_session', 'fork_cli_session'].includes(method) && (typeof params.session_id !== 'string' || !/^[a-f0-9]{32}$/.test(params.session_id))) throw new Error('会话标识无效');
  if (method === 'update_session') {
    if ('title' in params && (typeof params.title !== 'string' || !params.title.trim() || params.title.trim().length > 120)) throw new Error('会话标题须为 1–120 字符');
    for (const name of ['pinned', 'archived']) if (name in params && typeof params[name] !== 'boolean') throw new Error('置顶和归档须为布尔值');
  }
  if (method === 'approve' && (typeof params.request_id !== 'string' || typeof params.approved !== 'boolean')) throw new Error('授权参数无效');
}

module.exports = { validateParams };
