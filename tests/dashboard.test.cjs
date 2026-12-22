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
