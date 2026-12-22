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
    remove() {}, focus() { this.focused = true; },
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
    window: { location: { hash: '' }, events: {}, scrollY: 0, scrollTo(_x, y) { this.scrollY = y; }, addEventListener(name, callback) { this.events[name] = callback; } },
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

const traceFixture = {
  trace_id: "trace-detail-1", method: "POST", path: "/api/chat", status_code: 200,
  status: "success", started_at: "2026-12-13T00:00:00Z", duration_ms: 190,
  total_tokens: null, cost_amount: null, currency: null,
  spans: [
    { span_id: "root", parent_span_id: null, name: "request", kind: "http", status: "success", duration_ms: 190, retry_index: 0, usage_kind: "none" },
    { span_id: "attempt-1", parent_span_id: "root", name: "generate", kind: "llm", status: "system_error", reason: "timeout", duration_ms: 105, retry_index: 0, usage_kind: "unknown" },
    { span_id: "attempt-2", parent_span_id: "root", name: "generate", kind: "llm", status: "success", duration_ms: 42, retry_index: 1, usage_kind: "actual", total_tokens: 0, input_tokens: 0, output_tokens: 0, cost_amount: "0.00000000", currency: "USD" },
  ],
};

function flatten(node) {
  return [node.textContent, ...node.children.flatMap(flatten)].filter(Boolean);
}

test("階層・失敗・再試行・不明とゼロを表示して履歴位置へ戻る", async () => {
  const calls = [];
  const { context, get } = harness(async (url, options) => {
    calls.push({ url, options });
    const data = url === "/api/admin/documents" ? [] : url === "/api/traces" ? [traceFixture] : traceFixture;
    return { ok: true, json: async () => data };
  });
  context.window.location.hash = "#request-history";
  context.window.events.hashchange();
  await new Promise(setImmediate);
  const oldRows = get("#trace-list").children;
  const trigger = oldRows[0].children[0].children[0];
  context.window.scrollY = 467;
  get(".history-table-wrap").scrollLeft = 120;
  await trigger.events.click();
  const detailCall = calls.at(-1);
  assert.equal(detailCall.url, "/api/traces/trace-detail-1");
  assert.equal(detailCall.options.headers["X-Role-Ids"], "EMPLOYEE,ADMIN");
  assert.equal(get("#request-history").hidden, true);
  assert.equal(get("#trace-detail").hidden, false);
  const nodes = get("#trace-detail-content").children;
  const tree = nodes[1].children[1];
  assert.equal(tree.children.length, 1);
  const nested = tree.children[0].children[1].children;
  assert.equal(nested.length, 2);
  assert.equal(nested[0].children[0].open, true);
  assert.equal(nested[1].children[0].open, true);
  const texts = flatten(get("#trace-detail-content"));
  for (const expected of ["timeout", "再試行 1", "不明", "対象外", "0", "USD 0.00000000"]) {
    assert.ok(texts.includes(expected), expected);
  }
  get(".history-table-wrap").scrollLeft = 0;
  get("#back-to-history").events.click();
  assert.equal(get("#trace-detail").hidden, true);
  assert.equal(get("#request-history").hidden, false);
  assert.equal(context.window.scrollY, 467);
  assert.equal(get(".history-table-wrap").scrollLeft, 120);
  assert.equal(trigger.focused, true);
  assert.equal(get("#trace-list").children, oldRows);
  assert.equal(calls.filter(({url}) => url === "/api/traces").length, 1);
});

test("詳細取得中に身份変更した場合は旧ユーザーの応答を破棄する", async () => {
  let finish;
  const { context, get } = harness(async (url) => {
    if (url === "/api/traces/trace-detail-1") return new Promise((resolve) => { finish = resolve; });
    return { ok: true, json: async () => url === "/api/traces" ? [traceFixture] : [] };
  });
  context.window.location.hash = "#request-history";
  context.window.events.hashchange();
  await new Promise(setImmediate);
  const trigger = get("#trace-list").children[0].children[0].children[0];
  const pending = trigger.events.click();
  get("#role-ids").events.input();
  finish({ ok: true, json: async () => traceFixture });
  await pending;
  assert.equal(get("#trace-detail").hidden, true);
  assert.equal(get("#trace-detail-content").children.length, 0);
  assert.equal(get("#trace-list").children.length, 0);
  assert.match(get("#trace-feedback").textContent, /ユーザー設定が変更/);
});

async function overviewFields(overrides) {
  const data = { ...traceFixture, ...overrides };
  const { context, get } = harness(async (url) => ({
    ok: true, json: async () => url === "/api/admin/documents" ? [] : url === "/api/traces" ? [data] : data,
  }));
  context.window.location.hash = "#request-history";
  context.window.events.hashchange();
  await new Promise(setImmediate);
  await get("#trace-list").children[0].children[0].children[0].events.click();
  const overview = get("#trace-detail-content").children[0];
  return Object.fromEntries(overview.children.at(-1).children.map(
    (field) => field.children.map((node) => node.textContent)));
}

test("不明な呼び出しがある合計は判明分の小計と不明件数を別に表示する", async () => {
  const fields = await overviewFields({
    known_total_tokens: 10, unknown_token_calls: 1,
    known_costs: [{ currency: "USD", amount: "0.013" }], unknown_cost_calls: 2,
  });
  assert.equal(fields["合計 Token"], "不明");
  assert.equal(fields["判明分の Token 小計"], "10（ほか不明 1 件）");
  assert.equal(fields["合計費用"], "不明");
  assert.equal(fields["判明分の費用小計"], "USD 0.013（ほか不明 2 件）");
});

test("判明分がない場合もゼロを合計のように見せない", async () => {
  const fields = await overviewFields({
    known_total_tokens: 0, unknown_token_calls: 2, known_costs: [], unknown_cost_calls: 2,
  });
  assert.equal(fields["判明分の Token 小計"], "なし（不明 2 件）");
  assert.equal(fields["判明分の費用小計"], "なし（不明 2 件）");
});

test("通貨が異なる費用は合算せず通貨別に表示する", async () => {
  const fields = await overviewFields({
    total_tokens: 14, known_total_tokens: 14, unknown_token_calls: 0,
    known_costs: [{ currency: "JPY", amount: "2" }, { currency: "USD", amount: "0.013" }], unknown_cost_calls: 0,
  });
  assert.equal(fields["合計 Token"], "14");
  assert.equal("判明分の Token 小計" in fields, false);
  assert.equal(fields["合計費用"], "通貨が異なるため合算なし");
  assert.equal(fields["通貨別の費用"], "JPY 2、USD 0.013");
});

test("すべて判明している場合は合計だけを表示する", async () => {
  const fields = await overviewFields({
    total_tokens: 10, cost_amount: "0.013", currency: "USD", known_total_tokens: 10, unknown_token_calls: 0,
    known_costs: [{ currency: "USD", amount: "0.013" }], unknown_cost_calls: 0,
  });
  assert.equal(fields["合計費用"], "USD 0.013");
  assert.equal(Object.keys(fields).some((label) => label.includes("判明分") || label.includes("通貨別")), false);
});

test("判明したゼロと未報告を区別する", async () => {
  const fields = await overviewFields({
    known_total_tokens: 0, unknown_token_calls: 1,
    spans: [{ kind: "model_call", total_tokens: 0 }, { kind: "model_call", total_tokens: null }],
  });
  assert.equal(fields["判明分の Token 小計"], "0（ほか不明 1 件）");
});
