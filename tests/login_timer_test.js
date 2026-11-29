const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

const html = fs.readFileSync(path.join(__dirname, '../src/arr2wetrakr/static/index.html'), 'utf8');
const source = html.slice(html.indexOf('    async function startLogin()'), html.indexOf('    async function logoutWeTrakr()'));

async function check(terminal, initialTerminal) {
  let callback, active = false, refreshes = 0, polls = 0, finishPoll;
  const elements = new Map();
  const context = {
    document: {getElementById(id) {
      if (!elements.has(id)) elements.set(id, {disabled: false, classList: {add() {}, remove() {}}});
      return elements.get(id);
    }},
    fetch: async url => {
      if (url.endsWith('/start')) return {json: async () => ({status: initialTerminal ? terminal : 'pending'})};
      polls++;
      return {json: () => new Promise(resolve => { finishPoll = resolve; })};
    },
    setInterval(fn) { callback = fn; active = true; return 1; },
    clearInterval(id) { assert.equal(id, 1); active = false; },
    loadStatus() { refreshes++; },
  };
  vm.createContext(context);
  vm.runInContext('let loginTimer = null;\n' + source, context);
  await context.startLogin();
  if (!initialTerminal) {
    assert.equal(active, true);
    const first = callback();
    await Promise.resolve();
    await callback();
    assert.equal(polls, 1, 'an unfinished poll must not overlap another');
    finishPoll({status: terminal});
    await first;
  }
  assert.equal(active, false);
  assert.equal(refreshes, 1);
  assert.equal(elements.get('btn-login-start').disabled, false);
}

(async () => {
  for (const status of ['connected', 'error', 'expired']) {
    await check(status, false);
    await check(status, true);
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
