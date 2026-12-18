const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.resolve(__dirname, '../renderer/settings-panel.js'), 'utf8')
  + '\n;globalThis.__updateThinkingSettings = updateThinkingSettings;';

function loadPanel() {
  const option = value => ({ value, textContent: '', hidden: false, disabled: false });
  const elements = {
    'thinking-settings-fields': { hidden: false },
    'thinking-budget-field': { hidden: true },
    'thinking-mode-label': { textContent: '' },
    'thinking-settings-hint': { textContent: '' },
  };
  const form = { elements: {
    provider: { value: 'anthropic' },
    model: { value: 'deepseek-flash' },
    base_url: { value: 'https://gateway.example/v1' },
    thinking_budget: { value: '4096' },
    thinking_mode: { value: 'disabled', options: [option('disabled'), option('enabled'), option('adaptive')] },
    reasoning_effort: { value: 'high', disabled: false,
      options: ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'].map(option) },
  } };
  const sandbox = {
    matchMedia: () => ({ matches: false, addEventListener() {} }),
    document: { documentElement: { dataset: {} }, querySelectorAll: () => [], querySelector: () => ({}), addEventListener() {} },
    $: id => id === 'settings-form' ? form : elements[id],
    state: { thinking: { deepseek_aliases: { none: 'off', minimal: 'low', medium: 'high', xhigh: 'high', ultra: 'max' } } },
    console,
  };
  vm.createContext(sandbox);
  vm.runInContext(source, sandbox);
  return { sandbox, form, elements };
}

test('anthropic adaptive with deepseek-named model keeps medium visible and unconverted', () => {
  const { sandbox, form } = loadPanel();
  form.elements.provider.value = 'anthropic';
  form.elements.model.value = 'DeepSeek-V4.1-Flash';
  form.elements.thinking_mode.value = 'adaptive';
  form.elements.reasoning_effort.value = 'medium';
  sandbox.__updateThinkingSettings();
  const visible = form.elements.reasoning_effort.options.filter(option => !option.hidden).map(option => option.value);
  assert.ok(visible.includes('medium'), `medium should stay visible: ${visible}`);
  assert.equal(form.elements.reasoning_effort.value, 'medium');
  assert.equal(form.elements.reasoning_effort.disabled, false);
  assert.equal(form.elements.thinking_mode.value, 'adaptive');
});

test('non-anthropic deepseek keeps alias hiding and conversion', () => {
  const { sandbox, form } = loadPanel();
  form.elements.provider.value = 'openai';
  form.elements.model.value = 'DeepSeek-V4.1-Flash';
  form.elements.thinking_mode.value = 'enabled';
  form.elements.reasoning_effort.value = 'medium';
  sandbox.__updateThinkingSettings();
  const option = form.elements.reasoning_effort.options.find(item => item.value === 'medium');
  assert.equal(option.hidden, true);
  assert.equal(form.elements.reasoning_effort.value, 'high');
});

test('switching from Anthropic adaptive through off and a manual budget restores OpenAI default', () => {
  const { sandbox, form } = loadPanel();
  const fields = form.elements;
  fields.model.value = 'fixture-claude';
  fields.reasoning_effort.value = 'medium';
  for (const mode of ['adaptive', 'disabled', 'enabled']) {
    fields.thinking_mode.value = mode;
    if (mode === 'enabled') fields.thinking_budget.value = '4096';
    sandbox.__updateThinkingSettings();
  }
  fields.provider.value = 'openai';
  fields.model.value = 'fixture-compatible';
  sandbox.__updateThinkingSettings({ target: fields.provider });
  assert.equal(fields.thinking_mode.value, 'disabled');
  assert.equal(fields.thinking_budget.value, '0');
  assert.equal(fields.reasoning_effort.disabled, true);
  fields.thinking_mode.value = 'enabled';
  sandbox.__updateThinkingSettings({ target: fields.thinking_mode });
  assert.equal(fields.reasoning_effort.disabled, false);
});

test('selecting disabled clears a residual thinking budget value', () => {
  const { sandbox, form } = loadPanel();
  form.elements.provider.value = 'anthropic';
  form.elements.thinking_mode.value = 'disabled';
  form.elements.thinking_budget.value = '4096';
  sandbox.__updateThinkingSettings();
  assert.equal(form.elements.thinking_budget.value, '0');
});
