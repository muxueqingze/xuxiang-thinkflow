'use strict';

const modelEndpointKey = () => `models:${state.config.provider}:${state.config.base_url}`;
async function fetchModelCatalog() {
  const key = modelEndpointKey();
  const result = await api.request('model_catalog');
  writeLocal(key, result.models);
  return result;
}

function initializeModelTools() {
  const form = $('settings-form'), list = $('model-catalog-list'), status = $('model-probe-result');
  const help = status.textContent, probe = $('model-probe'), catalog = $('model-catalog');
  let pending;
  function reset() {
    pending = null;
    probe.disabled = catalog.disabled = false;
    list.replaceChildren();
    status.textContent = help;
  }
  $('settings-dialog').addEventListener('close', reset);
  for (const name of ['provider', 'base_url', 'api_path']) form.elements.namedItem(name).addEventListener('input', reset);
  $('deepseek-preset').addEventListener('click', () => {
    reset();
    for (const [name,value] of Object.entries({provider:'openai',base_url:'https://api.deepseek.com',model:'deepseek-flash',api_path:'',thinking_mode:'disabled',reasoning_effort:'high'})) form.elements.namedItem(name).value = value;
    updateThinkingSettings();
    status.textContent = 'DeepSeek 配置已填入，尚未保存。请填写密钥并保存后再测试。';
    form.elements.namedItem('api_key').focus();
  });
  probe.addEventListener('click', () => run(true));
  catalog.addEventListener('click', () => run(false));

  async function run(testConnection) {
    if (pending || busy || running()) return;
    probe.disabled = catalog.disabled = true;
    status.textContent = testConnection ? '正在测试已保存连接…' : '正在获取已保存端点的模型列表…';
    const request = pending = testConnection ? api.request('model_probe') : fetchModelCatalog();
    try {
      const result = await request;
      if (request !== pending) return;
      const ms = number(result.latency_ms);
      if (testConnection) {
        status.textContent = `连接测试通过 · ${result.model} · ${ms} 毫秒`;
        if (result.usage.total_tokens != null) status.textContent += ` · 用量 ${number(result.usage.total_tokens)} token`;
        return;
      }
      status.textContent = `模型列表已获取 · ${ms} 毫秒`;
      list.replaceChildren();
      for (const name of result.models) {
        const button = element('button', 'model-option', name);
        button.type = 'button';
        button.addEventListener('click', () => {
          form.elements.namedItem('model').value = name;
          updateThinkingSettings();
          status.textContent = `已选择 ${name}，请保存后使用。`;
        });
        list.append(button);
      }
    } catch (error) {
      if (request === pending) status.textContent = `请求失败：${error.message}。请检查已保存的端点、模型和密钥。`;
    } finally {
      if (request === pending) {
        pending = null;
        probe.disabled = catalog.disabled = false;
      }
    }
  }
}
