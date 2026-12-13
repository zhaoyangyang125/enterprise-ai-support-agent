const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const html = fs.readFileSync('app/static/index.html', 'utf8');
const source = fs.readFileSync('app/static/app.js', 'utf8');

function element(value = '') {
  return {
    value, textContent: '', className: '', children: [], events: {}, attributes: {}, dataset: {},
    classList: { add() {} },
    addEventListener(name, callback) { this.events[name] = callback; },
    setAttribute(name, value) { this.attributes[name] = value; },
    replaceChildren(...items) { this.children = items; },
    append(...items) { this.children.push(...items); },
    remove() {}, focus() {},
  };
}

function harness(fetch) {
  const nodes = new Map();
  const get = (selector) => {
    if (!nodes.has(selector)) {
      const values = { '#user-id': 'U001', '#department-id': 'D-SALES', '#role-ids': 'EMPLOYEE,ADMIN' };
      nodes.set(selector, element(values[selector] || ''));
    }
    return nodes.get(selector);
  };
  const context = vm.createContext({
    document: {
      querySelector: get,
      querySelectorAll: () => [],
      createElement: () => element(),
      createTextNode: (text) => ({ textContent: text }),
    },
    window: { location: { hash: '' }, events: {}, addEventListener(name, callback) { this.events[name] = callback; } },
    navigator: { clipboard: { writeText: async (text) => { context.copied = text; } } },
    fetch,
  });
  vm.runInContext(source, context);
  return { context, get };
}

test('日本語ナビゲーションと履歴テーブルを提供する', () => {
  assert.match(html, /<nav class="primary-nav"[^>]*aria-label="メインナビゲーション"/);
  assert.match(html, /href="#chat">AIチャット/);
  assert.match(html, /href="#request-history">リクエスト履歴/);
  assert.match(html, /id="request-history"/);
  for (const heading of ['Trace ID', 'メソッド', 'パス', 'HTTP', '開始時刻', '処理時間']) {
    assert.ok(html.includes(heading), `missing history column: ${heading}`);
  }
  assert.match(html, /id="refresh-traces"/);
});

test('履歴ビューだけで認証付き取得を行い、コピーと身份変更時の消去を行う', async () => {
  const calls = [];
  const { context, get } = harness(async (url, options) => {
    calls.push({ url, options });
    if (url === '/api/admin/documents') return { ok: true, json: async () => [] };
    return { ok: true, json: async () => [{
      trace_id: 'trace-001', method: 'GET', path: '/api/chat', status_code: 200,
      started_at: '2026-12-13T00:00:00Z', duration_ms: 12.34,
    }] };
  });
  await new Promise(setImmediate);

  assert.equal(calls.some(({ url }) => url === '/api/traces'), false, 'chat landing must not fetch admin history');
  assert.equal(get('#chat-view').hidden, false);
  assert.equal(get('#request-history').hidden, true);
  context.window.location.hash = '#request-history';
  context.window.events.hashchange();
  await new Promise(setImmediate);

  const traceCall = calls.find(({ url }) => url === '/api/traces');
  assert.ok(traceCall);
  assert.equal(traceCall.options.headers['X-User-Id'], 'U001');
  assert.equal(traceCall.options.headers['X-Department-Id'], 'D-SALES');
  assert.equal(traceCall.options.headers['X-Role-Ids'], 'EMPLOYEE,ADMIN');
  const row = get('#trace-list').children[0];
  assert.equal(row.children[0].children[0].textContent, 'trace-001');
  assert.equal(row.children[1].textContent, 'GET');
  assert.equal(row.children[3].textContent, '200');
  assert.equal(row.children[5].textContent, '12.3 ms');

  await row.children[0].children[1].events.click();
  assert.equal(context.copied, 'trace-001');
  assert.equal(get('#trace-feedback').textContent, 'Trace ID をコピーしました。');

  get('#user-id').events.input();
  assert.equal(get('#trace-list').children.length, 0);
  assert.match(get('#trace-feedback').textContent, /ユーザー設定が変更/);
});
