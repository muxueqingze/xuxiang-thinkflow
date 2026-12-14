// waitForFunction tests the immediate return value of the browser predicate.
// Check the resolved IPC response in the test process instead.
const { setTimeout: delay } = require('node:timers/promises');

async function waitForState(page, matches, timeoutMs = 15000) {
  const deadline = Date.now() + timeoutMs;
  while (true) {
    const state = await page.evaluate(() => window.thinkflow.request('get_state'));
    if (matches(state)) return state;
    if (Date.now() >= deadline) {
      throw new Error(JSON.stringify({ status:state.status, messages:state.transcript_window.total, error:state.last_error }));
    }
    await delay(50);
  }
}

module.exports = { waitForState };
