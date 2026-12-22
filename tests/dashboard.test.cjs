const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const html = fs.readFileSync('app/static/index.html', 'utf8');
const source = fs.readFileSync('app/static/app.js', 'utf8');
const RUN = 'a'.repeat(32);
const OLD_RUN = 'b'.repeat(32);

function element(value = '') {
  return {
    value, textContent: '', className: '', children: [], events: {}, attributes: {}, dataset: {},
    classList: { add() {} },
    addEventListener(name, callback) { this.events[name] = callback; },
    setAttribute(name, content) { this.attributes[name] = content; },
    replaceChildren(...items) { this.children = items; },
    append(...items) { this.children.push(...items); },
    remove() {}, focus() { this.focused = true; },
  };
}

// 画面の初期状態は index.html の hidden 属性に合わせる。
function harness(fetch) {
  const nodes = new Map();
  const get = (selector) => {
    if (!nodes.has(selector)) {
      const values = { '#user-id': 'U001', '#department-id': 'D-SALES', '#role-ids': 'EMPLOYEE,ADMIN' };
      const node = element(values[selector] || '');
      node.hidden = ['#request-history', '#trace-detail', '#dashboard'].includes(selector);
      nodes.set(selector, node);
    }
    return nodes.get(selector);
  };
  const entries = [{ hash: '', state: null }];
  let index = 0;
  const location = { get hash() { return entries[index].hash; } };
  const go = (step) => {
    const before = location.hash;
    index = Math.min(entries.length - 1, Math.max(0, index + step));
    return location.hash === before ? undefined : context.window.events.hashchange();
  };
  const history = {
    get state() { return entries[index].state; },
    pushState(state, _title, hash) { entries.splice(++index, Infinity, { hash, state }); },
    replaceState(state, _title, hash = location.hash) { entries[index] = { hash, state }; },
    back: () => go(-1), forward: () => go(1),
  };
  const context = vm.createContext({
    document: {
      querySelector: get, querySelectorAll: () => [], hasFocus: () => true,
      createElement: (tag) => Object.assign(element(), { tag }), createTextNode: (text) => ({ textContent: text }),
    },
    window: { location, history, events: {}, scrollY: 0, scrollTo(_x, y) { this.scrollY = y; },
      addEventListener(name, callback) { this.events[name] = callback; } },
    navigator: {}, fetch,
  });
  vm.runInContext(source, context);
  const show = async (hash) => {
    history.pushState(null, '', hash);
    await context.window.events.hashchange();
    await settle();
  };
  return { context, get, show, history };
}

const settle = () => new Promise(setImmediate);
const flatten = (node) => [node.textContent, ...(node.children || []).flatMap(flatten)].filter(Boolean);
const find = (node, predicate) => [node, ...(node.children || []).flatMap((child) => find(child, predicate))].filter(
  (item) => predicate(item));

const batch = (run_id, overrides = {}) => ({
  run_id, source: 'prius', dataset: 'questions-v1', status: 'completed', run_mode: 'offline', search_mode: 'exact',
  code_version: 'c08386c746ed16a4767a7997725224f30e508393', started_at: '2026-12-22T13:00:00Z',
  finished_at: '2026-12-22T13:05:00Z', cases: 93, ...overrides,
});
const summary = (overrides = {}) => ({
  batch: batch(RUN), period: { start: '2026-12-22T13:00:00Z', end: '2026-12-22T13:05:00Z' }, requests: 93,
  outcomes: { success: 75, refusal: 18, system_error: 0 }, refusal_rate: 18 / 93,
  latency: { p95_ms: 412.34, samples: 93, minimum_samples: 50 }, model_calls: 0, total_tokens: 0, known_total_tokens: 0,
  unknown_token_calls: 0, cost_amount: '0', currency: null, known_costs: [], unknown_cost_calls: 0,
  cases: ['Q02', 'Q01'].map((case_id, position) => ({
    trace_id: `trace-${case_id}`, case_id, repetition: 1, status: position ? 'success' : 'refusal',
    reason: position ? null : 'insufficient_evidence', started_at: '2026-12-22T13:04:00Z', duration_ms: 210.5 })),
  ...overrides,
});
const detail = (trace_id) => ({
  trace_id, method: null, path: null, status_code: null, status: 'success', reason: null, started_at: '2026-12-22T13:04:00Z',
  duration_ms: 210.5, total_tokens: 0, known_total_tokens: 0, unknown_token_calls: 0, cost_amount: '0', currency: null,
  known_costs: [], unknown_cost_calls: 0, evaluation: { batch_id: RUN, source: 'prius', case_id: 'Q01', repetition: 1 },
  spans: [{ span_id: 'root', parent_span_id: null, name: 'evaluation.case', kind: 'evaluation', status: 'success',
    duration_ms: 210.5, retry_index: 0, usage_kind: 'none' }],
});

const manyCases = (count) => Array.from({ length: count }, (_, index) => ({
  trace_id: `trace-${count - index}`, case_id: `Q${count - index}`, repetition: 1, status: 'success', reason: null,
  started_at: '2026-12-22T13:04:00Z', duration_ms: 210.5 }));

function server({
  batches = [batch(RUN), batch(OLD_RUN, { source: 'hokan' })], data = summary(), configured = true, unreadable = 0 } = {}) {
  const calls = [];
  const fetch = async (url, options) => {
    calls.push({ url, headers: options?.headers });
    const body = url === '/api/dashboard/batches' ? { configured, batches, unreadable }
      : url.startsWith('/api/dashboard/batches/') ? { ...data, batch: { ...data.batch, run_id: url.split('/').at(-1) } }
        : url.startsWith('/api/dashboard/traces/') ? detail(url.split('/').at(-1)) : [];
    return { ok: true, json: async () => body };
  };
  return { fetch, calls, dashboardCalls: () => calls.map((call) => call.url).filter((url) => url.startsWith('/api/dashboard')) };
}

const cards = (get) => Object.fromEntries(find(get('#dashboard-content'), (node) => node.className === 'metric-card').map(
  (card) => [card.children[0].textContent, card.children.slice(1).map((node) => node.textContent)]));
const caseButtons = (get) => find(get('#dashboard-content'), (node) => node.className === 'trace-open-button');

test('日本語ナビゲーションからダッシュボードを開け、開くまで取得しない', async () => {
  assert.match(html, /href="#dashboard">ダッシュボード/);
  assert.match(html, /<section id="dashboard"[^>]*lang="ja"[^>]*hidden>/);
  assert.match(html, /<label[^>]*for="dashboard-batch"/);
  const { fetch, calls, dashboardCalls } = server();
  const { get, show } = harness(fetch);
  await settle();
  assert.deepEqual(dashboardCalls(), []);
  await show('#dashboard');
  assert.deepEqual(dashboardCalls(), ['/api/dashboard/batches', `/api/dashboard/batches/${RUN}`]);
  assert.equal(calls.at(-1).headers['X-Role-Ids'], 'EMPLOYEE,ADMIN');
  assert.equal(get('#dashboard').hidden, false);
  assert.equal(get('#chat-view').hidden, true);
  assert.equal(get('#request-history').hidden, true);
});

test('四つの指標に根拠となる件数を添え、品質の指標は表示しない', async () => {
  const { get, show } = harness(server().fetch);
  await show('#dashboard');
  const shown = cards(get);
  assert.deepEqual(Object.keys(shown), ['リクエスト数', '正常拒否率', 'P95 応答時間', '推定費用']);
  assert.equal(shown['リクエスト数'][0], '93 件');
  assert.match(shown['リクエスト数'][1], /成功 75.*回答見送り 18.*システムエラー 0/);
  assert.equal(shown['正常拒否率'][0], '19.4%');
  assert.match(shown['正常拒否率'][1], /18 \/ 93 件/);
  assert.match(shown['正常拒否率'][2], /正しさは評価していません/);
  assert.equal(shown['P95 応答時間'][0], '412.3 ms');
  assert.match(shown['P95 応答時間'][1], /93 件/);
  assert.equal(shown['推定費用'][0], '0');
  assert.match(shown['推定費用'][1], /モデル呼び出しはありません/);
  const texts = flatten(get('#dashboard-content'));
  assert.ok(texts.some((text) => text.includes('PRIUS 取扱書') && text.includes('questions-v1')));
  assert.ok(texts.some((text) => text.includes('2026/12/22 22:00:00') && text.includes('2026/12/22 22:05:00')));
  assert.equal(texts.some((text) => /正答|精度|Hit@/.test(text)), false);
});

test('50 件未満では P95 を表示せず理由を示す', async () => {
  const { get, show } = harness(server({
    data: summary({ latency: { p95_ms: null, samples: 24, minimum_samples: 50 } }) }).fetch);
  await show('#dashboard');
  assert.deepEqual(cards(get)['P95 応答時間'].slice(0, 2), ['—', '50 件未満のため表示しません（24 件）']);
});

test('費用は不明件数と通貨を分け、小計を合計のように見せない', async () => {
  for (const [overrides, value, note] of [
    [{ model_calls: 2, cost_amount: '0.00015', currency: 'USD', known_costs: [{ currency: 'USD', amount: '0.00015' }] },
      'USD 0.00015', /2 回/],
    [{ model_calls: 3, cost_amount: null, known_costs: [{ currency: 'USD', amount: '1.5E-7' }], unknown_cost_calls: 1 },
      '不明', /判明分 USD 0\.00000015（ほか不明 1 件）/],
    [{ model_calls: 1, cost_amount: null, known_costs: [], unknown_cost_calls: 1 }, '不明', /判明分 なし（不明 1 件）/],
    [{ model_calls: 2, cost_amount: null, known_costs: [{ currency: 'JPY', amount: '4' }, { currency: 'USD', amount: '1' }] },
      '通貨別', /JPY 4、USD 1/],
  ]) {
    const { get, show } = harness(server({ data: summary(overrides) }).fetch);
    await show('#dashboard');
    const [shown, ...notes] = cards(get)['推定費用'];
    assert.equal(shown, value);
    assert.match(notes.join(' '), note);
  }
});

test('Token の判明分と不明件数を分けて表示する', async () => {
  const { get, show } = harness(server({ data: summary({
    model_calls: 3, total_tokens: null, known_total_tokens: 20, unknown_token_calls: 1, cost_amount: null, unknown_cost_calls: 3 }) }).fetch);
  await show('#dashboard');
  const fields = Object.fromEntries(find(get('#dashboard-content'), (node) => node.className === 'trace-field').map(
    (field) => field.children.map((node) => node.textContent)));
  assert.equal(fields['合計 Token'], '不明');
  assert.equal(fields['判明分の Token 小計'], '20（ほか不明 1 件）');
});

test('報告された 0 Token と未報告だけの場合を区別する', async () => {
  for (const [known_token_calls, expected] of [[1, '0（ほか不明 1 件）'], [0, 'なし（不明 1 件）']]) {
    const { get, show } = harness(server({ data: summary({
      model_calls: known_token_calls + 1, total_tokens: null, known_total_tokens: 0, known_token_calls,
      unknown_token_calls: 1, cost_amount: null, unknown_cost_calls: 1 }) }).fetch);
    await show('#dashboard');
    const field = find(get('#dashboard-content'), (node) => node.className === 'trace-field').find(
      (node) => node.children[0].textContent === '判明分の Token 小計');
    assert.equal(field.children[1].textContent, expected);
  }
});

test('未設定・記録なし・空のバッチを区別し、架空の数値を出さない', async () => {
  for (const [options, message] of [
    [{ configured: false, batches: [] }, /EVALUATION_TRACE_DB/],
    [{ batches: [] }, /評価バッチはまだありません/],
    [{ data: summary({ requests: 0, period: null, refusal_rate: null, outcomes: { success: 0, refusal: 0, system_error: 0 },
      latency: { p95_ms: null, samples: 0, minimum_samples: 50 }, cases: [] }) }, /記録された問題はありません/],
  ]) {
    const { get, show } = harness(server(options).fetch);
    await show('#dashboard');
    assert.ok(flatten(get('#dashboard-content')).some((text) => message.test(text)), String(message));
    const shown = cards(get);
    if (Object.keys(shown).length) assert.equal(shown['正常拒否率'][0], '—');
  }
});

test('完了していないバッチは状態を明示し、既定では選ばない', async () => {
  const running = batch(OLD_RUN, { status: 'running', cases: 3 });
  const { get, show } = harness(server({ batches: [running, batch(RUN)] }).fetch);
  await show('#dashboard');
  assert.equal(get('#dashboard-batch').value, RUN);
  assert.match(get('#dashboard-batch').children[0].textContent, /実行中/);
  const failed = harness(server({ data: summary({ batch: batch(RUN, { status: 'failed' }) }) }).fetch);
  await failed.show('#dashboard');
  assert.ok(flatten(failed.get('#dashboard-content')).some((text) => /途中で失敗/.test(text)));
});

test('バッチを選ぶと固有の URL になり、後退で元のバッチに戻る', async () => {
  const { fetch, dashboardCalls } = server();
  const { context, get, show, history } = harness(fetch);
  await show('#dashboard');
  get('#dashboard-batch').value = OLD_RUN;
  await get('#dashboard-batch').events.change();
  await settle();
  assert.equal(context.window.location.hash, `#dashboard/${OLD_RUN}`);
  assert.equal(dashboardCalls().at(-1), `/api/dashboard/batches/${OLD_RUN}`);
  await history.back();
  await settle();
  assert.equal(get('#dashboard-batch').value, RUN);
});

test('最近のリクエストから詳細を開き、戻ると位置とフォーカスを復元する', async () => {
  const { fetch, dashboardCalls } = server();
  const { context, get, show, history } = harness(fetch);
  await show('#dashboard');
  context.window.scrollY = 240;
  const [table] = find(get('#dashboard-content'), (node) => node.className === 'history-table-wrap');
  table.scrollLeft = 60;
  await caseButtons(get)[1].events.click();
  table.scrollLeft = 0; // 非表示の間にブラウザーが横位置を失う
  assert.equal(context.window.location.hash, `#dashboard/${RUN}/trace-Q01`);
  assert.equal(dashboardCalls().at(-1), '/api/dashboard/traces/trace-Q01');
  assert.equal(get('#dashboard').hidden, true);
  assert.equal(get('#back-to-history').textContent, '← ダッシュボードに戻る');
  const texts = flatten(get('#trace-detail-content'));
  for (const expected of ['PRIUS 取扱書 / Q01', '評価の一問', '—']) assert.ok(texts.includes(expected), expected);

  const requests = dashboardCalls().length;
  await get('#back-to-history').events.click();
  assert.equal(context.window.location.hash, '#dashboard');
  assert.equal(get('#dashboard').hidden, false);
  assert.equal(context.window.scrollY, 240);
  assert.equal(table.scrollLeft, 60);
  assert.equal(caseButtons(get)[1].focused, true);
  assert.equal(dashboardCalls().length, requests, 'the kept dashboard must not be reloaded');
  await history.forward();
  assert.equal(get('#trace-detail').hidden, false);
});

test('詳細を直接開いた場合や再読み込み後も、同じバッチへ戻る', async () => {
  const { fetch, dashboardCalls } = server();
  const { context, get, show } = harness(fetch);
  await show(`#dashboard/${OLD_RUN}/trace-Q01`);
  assert.equal(get('#trace-detail').hidden, false);
  await get('#back-to-history').events.click();
  await settle();
  assert.equal(context.window.location.hash, `#dashboard/${OLD_RUN}`);
  assert.equal(dashboardCalls().at(-1), `/api/dashboard/batches/${OLD_RUN}`);
  assert.equal(get('#dashboard-batch').value, OLD_RUN);
});

test('別のバッチには以前の位置を持ち込まず、上書きもしない', async () => {
  const { context, get, show, history } = harness(server({ data: summary({ cases: manyCases(2) }) }).fetch);
  await show(`#dashboard/${OLD_RUN}`);
  context.window.scrollY = 1367;
  await caseButtons(get)[1].events.click();
  context.window.scrollY = 700;
  await show('#dashboard');
  assert.equal(get('#dashboard-batch').value, RUN);
  assert.equal(context.window.scrollY, 0);
  assert.equal(caseButtons(get).some((button) => button.focused), false);

  context.window.scrollY = 100;
  await history.back();
  await settle();
  await history.back();
  await settle();
  assert.equal(get('#dashboard-batch').value, OLD_RUN);
  assert.equal(context.window.scrollY, 1367);
  assert.equal(caseButtons(get)[1].focused, true);
});

test('復元を待つ間に別のバッチを選んだ場合は先頭から表示する', async () => {
  let failing = true;
  const { fetch } = server();
  const { context, get, show, history } = harness(async (url, options) => {
    if (failing && url === `/api/dashboard/batches/${OLD_RUN}`) return { ok: false, status: 500, json: async () => ({}) };
    return fetch(url, options);
  });
  history.replaceState(null, '', `#dashboard/${OLD_RUN}`);
  history.pushState({ listPosition: { traceId: 'trace-Q01', batchId: OLD_RUN, top: 1367, left: 0 } }, '',
    `#dashboard/${OLD_RUN}/trace-Q01`);
  await context.window.events.hashchange();
  await history.back();
  await settle();
  get('#dashboard-batch').value = RUN;
  await get('#dashboard-batch').events.change();
  await settle();
  assert.equal(context.window.scrollY, 0);
  assert.equal(caseButtons(get).some((button) => button.focused), false);
});

test('最近の 20 件の先もすべて開け、戻った時に必要な行まで表示する', async () => {
  const { fetch } = server({ data: summary({ cases: manyCases(31), requests: 31 }) });
  const { context, get, show, history } = harness(fetch);
  await show('#dashboard');
  const more = () => find(get('#dashboard-content'), (node) => node.className === 'dashboard-more')[0];
  assert.equal(caseButtons(get).length, 20);
  assert.ok(flatten(get('#dashboard-content')).includes('最近のリクエスト（新しい順に 20 / 31 件）'));
  assert.equal(more().textContent, '残り 11 件を表示');
  more().events.click();
  assert.equal(caseButtons(get).length, 31);
  assert.equal(caseButtons(get)[20].focused, true);
  assert.equal(more().hidden, true);
  assert.ok(flatten(get('#dashboard-content')).includes('リクエスト（新しい順に全 31 件）'));
  await caseButtons(get)[30].events.click();
  assert.equal(context.window.location.hash, `#dashboard/${RUN}/trace-1`);

  // 再読み込み後は 20 件に戻るが、開いていた行が隠れていれば表示して復元する。
  const reloaded = harness(fetch);
  reloaded.history.replaceState(null, '', '#dashboard');
  reloaded.history.pushState({ listPosition: { traceId: 'trace-1', batchId: RUN, top: 1500, left: 0 } }, '',
    `#dashboard/${RUN}/trace-1`);
  await reloaded.context.window.events.hashchange();
  await reloaded.history.back();
  await settle();
  assert.equal(caseButtons(reloaded.get)[30].focused, true);
  assert.equal(reloaded.context.window.scrollY, 1500);
});

test('読み込めないバッチがあれば件数を示し、他のバッチは表示する', async () => {
  const { get, show } = harness(server({ unreadable: 2 }).fetch);
  await show('#dashboard');
  assert.equal(Object.keys(cards(get)).length, 4);
  assert.match(get('#dashboard-feedback').textContent, /読み込めないバッチが 2 件/);
  const empty = harness(server({ batches: [], unreadable: 1 }).fetch);
  await empty.show('#dashboard');
  assert.match(empty.get('#dashboard-feedback').textContent, /1 件/);
});

test('リクエスト履歴とダッシュボードの位置を取り違えない', async () => {
  const { fetch } = server();
  const { context, get, show } = harness(async (url, options) => url === '/api/traces'
    ? { ok: true, json: async () => [{ trace_id: 'trace-Q01', method: 'GET', path: '/', status_code: 200, status: 'success' }] }
    : url.startsWith('/api/traces/') ? { ok: true, json: async () => detail('trace-Q01') } : fetch(url, options));
  await show('#request-history');
  context.window.scrollY = 900;
  await get('#trace-list').children[0].children[0].children[0].events.click();
  assert.equal(get('#back-to-history').textContent, '← リクエスト履歴に戻る');
  await show('#dashboard');
  assert.notEqual(context.window.scrollY, 900);
  assert.equal(caseButtons(get).some((button) => button.focused), false);
});

test('権限拒否・通信失敗・記録の不整合を日本語で示し、以前の数値を残さない', async () => {
  for (const [failure, message] of [
    [{ ok: false, status: 403, json: async () => ({ detail: 'Trace administration permission is required.' }) }, /ADMIN 権限が必要/],
    [{ ok: false, status: 503, json: async () => ({ detail: 'Evaluation records are unavailable.' }) }, /評価記録を読み込めません/],
    [null, /通信に失敗しました/],
  ]) {
    let broken = false;
    const { fetch } = server();
    const { get, show, context } = harness(async (url, options) => {
      if (broken && url.startsWith('/api/dashboard')) {
        if (!failure) throw vm.runInContext('new TypeError("offline")', context);
        return failure;
      }
      return fetch(url, options);
    });
    await show('#dashboard');
    assert.equal(Object.keys(cards(get)).length, 4);
    broken = true;
    await get('#refresh-dashboard').events.click();
    const texts = flatten(get('#dashboard-content'));
    assert.ok(texts.some((text) => message.test(text)), String(message));
    assert.equal(Object.keys(cards(get)).length, 0);
    assert.equal(context.window.location.hash, '#dashboard');
  }
});

test('身份変更で数値・バッチ・URL を消し、遅れた応答も表示しない', async () => {
  const pending = [];
  let hold = false;
  const { fetch } = server();
  const { context, get, show } = harness((url, options) => hold && url.startsWith('/api/dashboard')
    ? new Promise((resolve) => pending.push(() => resolve(fetch(url, options)))) : fetch(url, options));
  await show('#dashboard');
  hold = true;
  void get('#refresh-dashboard').events.click();
  get('#role-ids').events.input();
  pending.forEach((release) => release());
  await settle();
  assert.equal(Object.keys(cards(get)).length, 0);
  assert.equal(get('#dashboard-batch').children.length, 0);
  assert.match(get('#dashboard-feedback').textContent, /ユーザー設定が変更/);

  hold = false;
  await show(`#dashboard/${RUN}/trace-Q01`);
  get('#user-id').events.input();
  assert.equal(context.window.location.hash, '#dashboard');
  assert.equal(get('#trace-detail').hidden, true);
  assert.equal(get('#trace-detail-content').children.length, 0);
  assert.equal(get('#dashboard').hidden, false);
});

test('応答が逆順に届いても、最後に選んだバッチだけを表示する', async () => {
  const pending = new Map();
  const { fetch } = server();
  const { context, get, history } = harness((url, options) => url.startsWith('/api/dashboard/batches/')
    ? new Promise((resolve) => pending.set(url.split('/').at(-1), () => resolve(fetch(url, options)))) : fetch(url, options));
  for (const run of [RUN, OLD_RUN]) {
    history.pushState(null, '', `#dashboard/${run}`);
    void context.window.events.hashchange();
    await settle();
  }
  pending.get(OLD_RUN)();
  await settle();
  pending.get(RUN)();
  await settle();
  assert.equal(get('#dashboard-batch').value, OLD_RUN);
  const texts = flatten(get('#dashboard-content'));
  assert.ok(texts.includes(OLD_RUN) && !texts.includes(RUN));
});

const usageTotals = (overrides = {}) => ({
  model_calls: 0, retries: 0, total_tokens: 0, known_total_tokens: 0, known_token_calls: 0, unknown_token_calls: 0,
  cost_amount: '0', currency: null, known_costs: [], unknown_cost_calls: 0, ...overrides });
const modelCall = (span_id, overrides = {}) => ({
  span_id, trace_id: 'trace-Q01', case_id: 'Q01', repetition: 1, operation: 'answer_generation', status: 'success',
  reason: null, retry_index: 0, started_at: '2026-12-22T13:04:00Z', usage_kind: 'actual', input_tokens: 10, output_tokens: 5,
  total_tokens: 15, billing_unit: 'token', billed_units: '15.00000000', cost_amount: '0.000000750', currency: 'USD',
  price_version: 'v1', ...overrides });
const usage = () => ({
  batch: batch(RUN, { run_mode: 'live' }),
  ...usageTotals({ model_calls: 3, retries: 1, total_tokens: null, known_total_tokens: 15, known_token_calls: 1,
    unknown_token_calls: 1, cost_amount: null, known_costs: [{ currency: 'JPY', amount: '2' }, { currency: 'USD', amount: '0.00000075' }],
    unknown_cost_calls: 1 }),
  groups: [
    { date: '2026-12-23', provider: 'other', model: 'ranker', calls: [modelCall('span-rank', {
      operation: 'rerank', trace_id: 'trace-Q02', case_id: 'Q02', input_tokens: null, output_tokens: null, total_tokens: null,
      billing_unit: 'search', billed_units: '1', cost_amount: '2', currency: 'JPY' })],
    ...usageTotals({ model_calls: 1, cost_amount: '2', currency: 'JPY', known_costs: [{ currency: 'JPY', amount: '2' }] }) },
    { date: '2026-12-22', provider: 'test', model: 'chat', calls: [
      modelCall('span-timeout', { status: 'system_error', reason: 'model_timeout', usage_kind: 'unknown', input_tokens: null,
        output_tokens: null, total_tokens: null, billed_units: null, cost_amount: null }),
      modelCall('span-retry', { retry_index: 1 })],
    ...usageTotals({ model_calls: 2, retries: 1, total_tokens: null, known_total_tokens: 15, known_token_calls: 1,
      unknown_token_calls: 1, cost_amount: null, known_costs: [{ currency: 'USD', amount: '0.00000075' }], unknown_cost_calls: 1 }) },
  ],
});
const errorCase = (case_id, status, reason) => ({
  trace_id: `trace-${case_id}`, case_id, repetition: 1, status, reason, started_at: '2026-12-22T13:04:00Z', duration_ms: 1 });
const errors = () => ({
  batch: batch(RUN), requests: 5, outcomes: { success: 2, refusal: 1, permission_denied: 1, system_error: 1 },
  groups: [
    { status: 'system_error', reason: 'external_service_error', cases: [errorCase('Q05', 'system_error', 'external_service_error')] },
    { status: 'permission_denied', reason: 'permission_denied', cases: [errorCase('Q04', 'permission_denied', 'permission_denied')] },
    { status: 'refusal', reason: 'insufficient_evidence', cases: [errorCase('Q03', 'refusal', 'insufficient_evidence')] },
  ],
  stage_reasons: [
    { stage: 'answer_generation', kind: 'model_call', status: 'system_error', reason: 'model_timeout', occurrences: 2,
      outcomes: { success: 1, refusal: 0, permission_denied: 0, system_error: 0 }, cases: [errorCase('Q02', 'success', null)] },
    { stage: 'retrieval', kind: 'stage', status: 'success', reason: 'empty_retrieval', occurrences: 1,
      outcomes: { success: 0, refusal: 1, permission_denied: 0, system_error: 0 }, cases: [errorCase('Q03', 'refusal', 'insufficient_evidence')] },
  ],
});

// 三つのページを返すサーバー。
function boardServer(options = {}) {
  const base = server(options);
  const pages = { usage: options.usage || usage(), errors: options.errors || errors() };
  return { ...base, fetch: async (url, request) => {
    const [, page] = url.match(/\/batches\/[^/]+\/(usage|errors)$/) || [];
    const response = await base.fetch(url, request);
    if (!page) return response;
    return { ok: true, json: async () => ({ ...pages[page], batch: { ...pages[page].batch, run_id: url.split('/').at(-2) } }) };
  } };
}
const groupsOf = (get) => find(get('#dashboard-content'), (node) => node.className === 'dashboard-group');
const heading = (group) => group.children[0].children.map((node) => node.textContent);
const cells = (group) => find(group, (node) => node.tag === 'tbody')[0].children.map(
  (row) => row.children.map((cell) => flatten(cell).join(' ')));

test('トークン・費用を日付とモデルで集計し、一回ごとの記録まで表示する', async () => {
  const { fetch, dashboardCalls } = boardServer();
  const { get, show } = harness(fetch);
  await show('#usage');
  assert.deepEqual(dashboardCalls(), ['/api/dashboard/batches', `/api/dashboard/batches/${RUN}/usage`]);
  assert.equal(get('#dashboard-title').textContent, 'トークン・費用');
  const [rank, chat] = groupsOf(get);
  assert.deepEqual(heading(rank), ['2026/12/23・ranker', 'other', '1 回', 'Token 対象外', '費用 JPY 2']);
  assert.deepEqual(heading(chat), ['2026/12/22・chat', 'test', '2 回（うち再試行 1 回）', 'Token 判明分 15（不明 1 件）',
    '費用 判明分 USD 0.00000075（ほか不明 1 件）']);
  const [timeout, retry] = cells(chat);
  assert.deepEqual(timeout, ['Q01', 'モデルによる回答生成', '初回', 'システムエラー モデルの応答待ち時間超過（model_timeout）', '不明',
    '不明', '不明', '不明', '不明（単位：token）', '不明', 'v1', '2026/12/22 22:04:00']);
  assert.deepEqual(retry, ['Q01', 'モデルによる回答生成', '再試行 1', '成功', '実測', '10', '5', '15', '15（単位：token）',
    'USD 0.00000075', 'v1', '2026/12/22 22:04:00']);
  assert.equal(cells(rank)[0][1], 'モデルによる再順位付け');
  // 回数課金の呼び出しは Token を伴わないため、不明とは区別する。
  assert.deepEqual(cells(rank)[0].slice(4, 9), ['実測', '対象外', '対象外', '対象外', '1（単位：search）']);
  const fields = Object.fromEntries(find(get('#dashboard-content'), (node) => node.className === 'trace-field').map(
    (field) => field.children.map((node) => node.textContent)));
  assert.equal(fields['モデル呼び出し'], '3 回（うち再試行 1 回）');
  assert.equal(fields['合計 Token'], '不明');
  assert.equal(fields['合計費用'], '不明');
  assert.equal(fields['判明分の費用小計'], 'JPY 2、USD 0.00000075（ほか不明 1 件）');
});

test('モデル呼び出しがない場合は、実行方式に応じて理由を説明する', async () => {
  for (const [run_mode, message] of [['offline', /オフライン評価は.*Token と費用は 0/], ['live', /モデル呼び出しの記録はありません/]]) {
    const { get, show } = harness(boardServer({ usage: { batch: batch(RUN, { run_mode }), ...usageTotals(), groups: [] } }).fetch);
    await show('#usage');
    assert.ok(flatten(get('#dashboard-content')).some((text) => message.test(text)), run_mode);
    assert.equal(groupsOf(get).length, 0);
  }
});

test('最終結果は一度だけ数え、途中の理由は別に示す', async () => {
  const { get, show } = harness(boardServer().fetch);
  await show('#errors');
  assert.equal(get('#dashboard-title').textContent, 'エラー分析');
  const shown = cards(get);
  assert.deepEqual(Object.entries(shown).map(([label, [value]]) => [label, value]), [
    ['システムエラー', '1 件'], ['権限拒否', '1 件'], ['正常拒否', '1 件'], ['成功', '2 件']]);
  assert.match(shown['正常拒否'].join(' '), /20\.0%.*エラーではありません/);
  assert.match(shown['成功'].join(' '), /再試行で回復/);
  assert.deepEqual(groupsOf(get).map(heading), [
    ['システムエラー：外部サービスのエラー（external_service_error）', '1 件'],
    ['権限拒否：権限なし（permission_denied）', '1 件'],
    ['回答見送り：根拠不足（insufficient_evidence）', '1 件'],
    ['モデルによる回答生成：モデルの応答待ち時間超過（model_timeout）', '2 回・対象 1 件',
      '最終結果：成功 1・回答見送り 0・システムエラー 0'],
    ['検索：検索結果なし（empty_retrieval）', '1 回・対象 1 件', '最終結果：成功 0・回答見送り 1・システムエラー 0']]);
  assert.ok(flatten(get('#dashboard-content')).some((text) => /上の件数には加えていません/.test(text)));
});

test('エラーがないバッチでは空であることを示す', async () => {
  const { get, show } = harness(boardServer({ errors: { batch: batch(RUN), requests: 0,
    outcomes: { success: 0, refusal: 0, permission_denied: 0, system_error: 0 }, groups: [], stage_reasons: [] } }).fetch);
  await show('#errors');
  const texts = flatten(get('#dashboard-content'));
  assert.ok(texts.includes('回答見送り・権限拒否・システムエラーはありません。'));
  assert.equal(cards(get)['システムエラー'][1], '対象なし');
});

test('タブは表示中のバッチを引き継ぎ、選択したバッチも同じページに反映する', async () => {
  const { fetch, dashboardCalls } = boardServer();
  const { context, get, show } = harness(fetch);
  await show('#dashboard');
  assert.equal(get('#tab-usage').href, `#usage/${RUN}`);
  assert.equal(get('#tab-dashboard').attributes['aria-current'], 'page');
  await show(get('#tab-usage').href);
  assert.equal(get('#tab-usage').attributes['aria-current'], 'page');
  assert.equal(get('#tab-dashboard').attributes['aria-current'], 'false');
  get('#dashboard-batch').value = OLD_RUN;
  await get('#dashboard-batch').events.change();
  await settle();
  assert.equal(context.window.location.hash, `#usage/${OLD_RUN}`);
  assert.equal(dashboardCalls().at(-1), `/api/dashboard/batches/${OLD_RUN}/usage`);
  assert.equal(get('#tab-errors').href, `#errors/${OLD_RUN}`);
  await get('#refresh-dashboard').events.click();
  assert.equal(dashboardCalls().at(-1), `/api/dashboard/batches/${OLD_RUN}/usage`);
});

test('報告された 0 Token は対象外にしない', async () => {
  const data = usage();
  Object.assign(data.groups[1], usageTotals({ model_calls: 1, known_token_calls: 1 }),
    { calls: [modelCall('span-zero', { input_tokens: 0, output_tokens: 0, total_tokens: 0 })] });
  const { get, show } = harness(boardServer({ usage: data }).fetch);
  await show('#usage');
  assert.equal(heading(groupsOf(get)[1])[3], 'Token 0');
  assert.deepEqual(cells(groupsOf(get)[1])[0].slice(5, 8), ['0', '0', '0']);
});

test('Token を伴わない課金だけの場合は合計も対象外とし、0 や不明と区別する', async () => {
  for (const [totals, expected] of [
    [{ model_calls: 2 }, '対象外'],
    [{ model_calls: 2, known_token_calls: 2 }, '0'],
    [{ model_calls: 2, unknown_token_calls: 2, total_tokens: null }, '不明'],
    [{}, '0'],
  ]) {
    const values = usageTotals(totals);
    for (const page of ['dashboard', 'usage']) {
      const { get, show } = harness(boardServer({
        data: summary(values), usage: { batch: batch(RUN, { run_mode: 'live' }), ...values, groups: [] } }).fetch);
      await show(`#${page}`);
      const field = find(get('#dashboard-content'), (node) => node.className === 'trace-field').find(
        (node) => node.children[0].textContent === '合計 Token');
      assert.equal(field.children[1].textContent, expected, `${page} ${JSON.stringify(totals)}`);
    }
  }
});

test('実行記録の詳細でも、ページ課金の Token を対象外と表示する', async () => {
  for (const [span, total, expected] of [
    [{ billing_unit: 'page', billed_units: '1', total_tokens: null }, 0, '対象外'],
    [{ billing_unit: 'token', total_tokens: 0, input_tokens: 0, output_tokens: 0 }, 0, '0'],
    [{ billing_unit: 'token', total_tokens: null }, null, '不明'],
    [{ billing_unit: 'search', billed_units: '1', total_tokens: 22 }, 22, '22'],
  ]) {
    const call = { span_id: 'call', parent_span_id: 'root', name: 'ocr', kind: 'model_call', status: 'success',
      duration_ms: 1, retry_index: 0, usage_kind: 'actual', ...span };
    const { fetch } = boardServer();
    const { get, show } = harness(async (url, options) => url.startsWith('/api/dashboard/traces/')
      ? { ok: true, json: async () => ({ ...detail('trace-Q01'), total_tokens: total, spans: [...detail('x').spans, call] }) }
      : fetch(url, options));
    await show(`#dashboard/${RUN}/trace-Q01`);
    const totals = find(get('#trace-detail-content'), (node) => node.className === 'trace-field').filter(
      (node) => node.children[0].textContent === '合計 Token').map((node) => node.children[1].textContent);
    // 一つ目は全体、二つ目は根のステージ、三つ目がこの呼び出し。
    assert.deepEqual(totals, [expected, '対象外', expected], JSON.stringify(span));
  }
});

test('別のバッチやページへ移る時は、読み込みを待たずに先頭へ戻す', async () => {
  let hold = false;
  const { fetch } = boardServer();
  const { context, get, show, history } = harness((url, options) => hold && url.startsWith('/api/dashboard')
    ? new Promise(() => {}) : fetch(url, options));
  await show(`#dashboard/${OLD_RUN}`);
  await show(`#dashboard/${RUN}`);
  await show(`#usage/${RUN}`);
  hold = true;
  for (const expected of [`#dashboard/${RUN}`, `#dashboard/${OLD_RUN}`]) {
    context.window.scrollY = 900;
    void history.back();
    await settle();
    assert.equal(context.window.location.hash, expected);
    assert.equal(context.window.scrollY, 0);
  }
  // 更新は同じ一覧の操作なので、位置を変えない。
  hold = false;
  context.window.scrollY = 500;
  await get('#refresh-dashboard').events.click();
  assert.equal(context.window.scrollY, 500);
});

test('同じ Trace の複数の行を区別し、開いていた行と折りたたみを復元する', async () => {
  const { fetch } = boardServer();
  const app = harness(fetch);
  await app.show('#usage');
  const [, chat] = groupsOf(app.get);
  chat.open = true;
  app.context.window.scrollY = 333;
  const buttons = () => find(groupsOf(app.get)[1], (node) => node.className === 'trace-open-button');
  await buttons()[1].events.click();
  assert.equal(app.context.window.location.hash, `#usage/${RUN}/trace-Q01`);
  assert.equal(app.get('#back-to-history').textContent, '← トークン・費用に戻る');
  const { state } = app.history;
  await app.get('#back-to-history').events.click();
  assert.equal(app.context.window.scrollY, 333);
  assert.deepEqual(buttons().map((button) => Boolean(button.focused)), [false, true]);

  // 再読み込み後は折りたたまれているため、開き直してから復元する。
  const reloaded = harness(fetch);
  reloaded.history.replaceState(null, '', '#usage');
  reloaded.history.pushState(state, '', `#usage/${RUN}/trace-Q01`);
  await reloaded.context.window.events.hashchange();
  await reloaded.history.back();
  await settle();
  const groups = groupsOf(reloaded.get);
  assert.deepEqual(groups.map((group) => Boolean(group.open)), [false, true]);
  assert.equal(find(groups[1], (node) => node.className === 'trace-open-button')[1].focused, true);
  assert.equal(reloaded.context.window.scrollY, 333);
});

test('最終結果と途中の理由に同じ問題があっても、開いた側の行へ戻る', async () => {
  const { get, show } = harness(boardServer().fetch);
  await show('#errors');
  const button = (index) => find(groupsOf(get)[index], (node) => node.className === 'trace-open-button')[0];
  await button(4).events.click();
  assert.equal(get('#back-to-history').textContent, '← エラー分析に戻る');
  await get('#back-to-history').events.click();
  assert.equal(Boolean(button(2).focused), false);
  assert.equal(button(4).focused, true);
});

test('別のページの位置と遅れた応答を持ち込まない', async () => {
  const pending = [];
  const { fetch } = boardServer();
  const { context, get, show, history } = harness((url, options) => url.endsWith('/usage')
    ? new Promise((resolve) => pending.push(() => resolve(fetch(url, options)))) : fetch(url, options));
  await show('#errors');
  context.window.scrollY = 700;
  await find(groupsOf(get)[0], (node) => node.className === 'trace-open-button')[0].events.click();
  history.pushState(null, '', '#usage');
  void context.window.events.hashchange();
  await settle();
  await show('#errors');
  pending.forEach((release) => release());
  await settle();
  assert.equal(get('#dashboard-title').textContent, 'エラー分析');
  assert.equal(groupsOf(get).length, 5);
  assert.equal(get('#dashboard').hidden, false);
});

test('費用とエラーのページでも、身份変更と権限拒否で以前の内容を残さない', async () => {
  for (const page of ['usage', 'errors']) {
    let denied = false;
    const { fetch } = boardServer();
    const { context, get, show } = harness(async (url, options) => denied && url.startsWith('/api/dashboard')
      ? { ok: false, status: 403, json: async () => ({ detail: 'Trace administration permission is required.' }) } : fetch(url, options));
    await show(`#${page}/${RUN}`);
    assert.ok(groupsOf(get).length > 0);
    denied = true;
    get('#role-ids').events.input();
    assert.equal(context.window.location.hash, `#${page}`);
    assert.equal(get('#dashboard-content').children.length, 0);
    assert.equal(get('#tab-usage').href, '#usage');
    await get('#refresh-dashboard').events.click();
    assert.ok(flatten(get('#dashboard-content')).some((text) => /ADMIN 権限が必要/.test(text)));
    assert.equal(groupsOf(get).length, 0);
  }
});
