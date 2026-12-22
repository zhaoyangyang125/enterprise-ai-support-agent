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
  // ブラウザー履歴の最小モデル。後退・前進で hash が変われば hashchange を発火する。
  const entries = [{ hash: '', state: null }];
  let index = 0;
  const location = { get hash() { return entries[index].hash; }, set hash(value) { entries[index].hash = value; } };
  const go = (step) => {
    const before = location.hash;
    index = Math.min(entries.length - 1, Math.max(0, index + step));
    return location.hash === before ? undefined : context.window.events.hashchange();
  };
  const history = {
    get state() { return entries[index].state; }, get length() { return entries.length; },
    pushState(state, _title, hash) { entries.splice(++index, Infinity, { hash, state }); },
    replaceState(state, _title, hash = location.hash) { entries[index] = { hash, state }; },
    back: () => go(-1), forward: () => go(1),
  };
  const context = vm.createContext({
    document: {
      querySelector: get,
      querySelectorAll: () => [],
      createElement: () => element(),
      createTextNode: (text) => ({ textContent: text }),
    },
    window: { location, history, events: {}, scrollY: 0, scrollTo(_x, y) { this.scrollY = y; }, addEventListener(name, callback) { this.events[name] = callback; } },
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
  for (const expected of ["timeout", "再試行 1", "不明", "対象外", "0", "USD 0"]) {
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

async function openHistory(data = [traceFixture]) {
  const calls = [];
  const app = harness(async (url) => {
    calls.push(url);
    const trace = data.find((item) => url === `/api/traces/${item.trace_id}`);
    return { ok: true, json: async () => trace || (url === "/api/traces" ? data : []) };
  });
  const show = async (hash) => {
    app.context.window.history.pushState(null, "", hash);
    await app.context.window.events.hashchange();
    await new Promise(setImmediate);
  };
  const open = (row) => app.get("#trace-list").children[row].children[0].children[0].events.click();
  return { ...app, calls, show, open, history: app.context.window.history };
}

test("詳細は固有の URL を持ち、後退で一覧の位置とフォーカス、前進で詳細に戻る", async () => {
  const second = { ...traceFixture, trace_id: "trace-detail-2" };
  const { context, get, calls, show, open, history } = await openHistory([traceFixture, second]);
  await show("#request-history");
  context.window.scrollY = 300;
  get(".history-table-wrap").scrollLeft = 40;
  await open(1);
  assert.equal(context.window.location.hash, "#request-history/trace-detail-2");
  assert.equal(context.window.scrollY, 0);

  await history.back();
  assert.equal(get("#trace-detail").hidden, true);
  assert.equal(get("#request-history").hidden, false);
  assert.equal(context.window.scrollY, 300);
  assert.equal(get(".history-table-wrap").scrollLeft, 40);
  assert.equal(get("#trace-list").children[1].children[0].children[0].focused, true);
  assert.equal(calls.filter((url) => url === "/api/traces").length, 1, "the kept list must not be reloaded");

  context.window.scrollY = 120;
  await history.forward();
  assert.equal(get("#trace-detail").hidden, false);
  assert.ok(flatten(get("#trace-detail-content")).includes("trace-detail-2"));
  // 画面内のボタンも履歴を戻るため、次の後退で詳細が再表示されない。
  await get("#back-to-history").events.click();
  assert.equal(context.window.scrollY, 120);
  await history.back();
  assert.equal(get("#trace-detail").hidden, true);
});

test("再読み込み後も詳細を表示し、戻ると一覧を取得して位置を復元する", async () => {
  const { context, get, calls, show, history } = await openHistory();
  // 再読み込みでは画面の状態が失われ、履歴エントリの state だけが残る。
  history.replaceState(null, "", "#request-history");
  history.pushState({ listPosition: { traceId: "trace-detail-1", top: 210, left: 15 } }, "", "#request-history/trace-detail-1");
  await context.window.events.hashchange();
  assert.equal(get("#chat-view").hidden, true);
  assert.equal(get("#trace-detail").hidden, false);
  assert.ok(flatten(get("#trace-detail-content")).includes("trace-detail-1"));

  await get("#back-to-history").events.click();
  await new Promise(setImmediate);
  assert.equal(calls.filter((url) => url === "/api/traces").length, 1);
  assert.equal(context.window.scrollY, 210);
  assert.equal(get(".history-table-wrap").scrollLeft, 15);
  assert.equal(get("#trace-list").children[0].children[0].children[0].focused, true);
});

test("詳細 URL を直接開いた場合もボタンで一覧へ移動し、詳細を履歴に残さない", async () => {
  const { context, get, calls, show, history } = await openHistory();
  await show("#request-history/trace-detail-1");
  assert.equal(get("#trace-detail").hidden, false);
  const length = history.length;
  await get("#back-to-history").events.click();
  assert.equal(context.window.location.hash, "#request-history");
  assert.equal(history.length, length);
  assert.equal(get("#request-history").hidden, false);
  assert.ok(calls.includes("/api/traces"));
});

test("直接開いた詳細へ一覧から後退しても、戻るボタンはアプリ内の一覧を表示する", async () => {
  const { context, get, show, history } = await openHistory();
  await show("#request-history/trace-detail-1");
  await show("#request-history");
  context.window.scrollY = 90;
  await history.back();
  assert.equal(get("#trace-detail").hidden, false);
  // 直前の履歴エントリは一覧ではないため、history.back() を使うと一覧から離れてしまう。
  await get("#back-to-history").events.click();
  assert.equal(context.window.location.hash, "#request-history");
  assert.equal(get("#request-history").hidden, false);
  assert.equal(get("#chat-view").hidden, true);
  assert.equal(context.window.scrollY, 90);
});

test("一覧の読み込み中に前進しても、保存済みの位置を上書きしない", async () => {
  for (const reloadList of [false, true]) {
    let hold = false;
    const release = [];
    const { context, get } = harness(async (url) => {
      if (url === "/api/traces" && hold) await new Promise((resolve) => release.push(resolve));
      return { ok: true, json: async () => url === "/api/traces" ? [traceFixture] : url.startsWith("/api/traces/") ? traceFixture : [] };
    });
    const { history } = context.window;
    history.replaceState(null, "", "#request-history");
    if (reloadList) {
      // 一覧を表示した後に「更新」を押し、応答を待っている状態。
      await context.window.events.hashchange();
      context.window.scrollY = 1662;
      await get("#trace-list").children[0].children[0].children[0].events.click();
      await history.back();
      hold = true;
      void get("#refresh-traces").events.click();
    } else {
      // 詳細を再読み込みした後に一覧へ戻り、応答を待っている状態。
      history.pushState({ listPosition: { traceId: "trace-detail-1", top: 1662, left: 0 } }, "", "#request-history/trace-detail-1");
      await context.window.events.hashchange();
      hold = true;
      void history.back();
    }
    context.window.scrollY = 0;
    await history.forward();
    hold = false;
    await history.back();
    release.forEach((resolve) => resolve());
    await new Promise(setImmediate);
    assert.equal(context.window.scrollY, 1662, `reloadList=${reloadList}`);
  }
});

test("身份変更後は URL と一覧位置を消し、前進しても旧ユーザーの詳細を表示しない", async () => {
  let allowed = true;
  const { context, get } = harness(async (url) => allowed
    ? { ok: true, json: async () => url === "/api/traces" ? [traceFixture] : url.startsWith("/api/traces/") ? traceFixture : [] }
    : { ok: false, status: 403, json: async () => ({ detail: "Trace administration permission is required." }) });
  const { history } = context.window;
  history.pushState(null, "", "#request-history");
  await context.window.events.hashchange();
  const open = () => get("#trace-list").children[0].children[0].children[0].events.click();
  await open();
  await history.back();
  allowed = false;
  get("#role-ids").events.input();
  await history.forward();
  const texts = flatten(get("#trace-detail-content"));
  assert.equal(texts.includes("trace-detail-1"), false);
  assert.ok(texts.some((text) => text.includes("ADMIN 権限が必要")));

  get("#role-ids").events.input();
  assert.equal(context.window.location.hash, "#request-history");
  assert.equal(history.state, null);
  assert.equal(get("#trace-detail").hidden, true);
  assert.equal(get("#trace-list").children.length, 0);
});

test("再順位付けの段階とモデル呼び出しを別の日本語名で表示する", () => {
  const { context } = harness(async () => ({ ok: true, json: async () => [] }));
  const label = (kind) => context.spanCard({ name: "rerank", kind, status: "success", retry_index: 0 }, 1)
    .children[0].children[0].children[0].textContent;
  assert.equal(label("stage"), "再順位付け");
  assert.equal(label("model_call"), "モデルによる再順位付け");
});

test("数量の末尾ゼロと指数表記を、値を変えずに読みやすくする", () => {
  const { context } = harness(async () => ({ ok: true, json: async () => [] }));
  for (const [raw, expected] of [
    ["120.00000000", "120"], ["0.50000000", "0.5"], ["0E-8", "0"], ["0.00000000", "0"], ["0", "0"], [0, "0"],
    ["7.5E-8", "0.000000075"], ["1.50e+3", "1500"], ["1E3", "1000"], ["12.345E1", "123.45"], ["1000", "1000"],
    ["123456789012.12345678", "123456789012.12345678"], [1e-8, "0.00000001"], ["-1.50", "-1.5"], ["n/a", "n/a"],
  ]) assert.equal(context.formatDecimal(raw), expected, String(raw));
  assert.equal(context.displayCost("0.01300000", "USD"), "USD 0.013");
  assert.equal(context.displayCost("7.5E-8", "USD"), "USD 0.000000075");
  assert.equal(context.displayCost("0E-8", null), "0");
  assert.equal(context.displayCost(null, "USD"), "不明");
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

// 一覧の応答を一つずつ手動で返す。身份変更や失敗と応答順の組み合わせを確かめるため。
async function heldLists() {
  const pending = [];
  const app = harness((url) => {
    if (url === "/api/traces") return new Promise((resolve) => pending.push(resolve));
    const data = url.startsWith("/api/traces/") ? traceFixture : [];
    return Promise.resolve({ ok: true, json: async () => data });
  });
  const settle = () => new Promise(setImmediate);
  const respond = async (index, ids) => {
    pending[index](ids
      ? { ok: true, json: async () => ids.map((trace_id) => ({ ...traceFixture, trace_id })) }
      : { ok: false, status: 500, json: async () => ({}) });
    await settle();
  };
  const rows = () => app.get("#trace-list").children.map((row) => row.children[0].children[0]?.textContent);
  const { history } = app.context.window;
  history.replaceState(null, "", "#request-history");
  void app.context.window.events.hashchange();
  await respond(0, ["trace-detail-1"]);
  app.context.window.scrollY = 1662;
  await app.get("#trace-list").children[0].children[0].children[0].events.click();
  await history.back();
  // 「更新」の応答（1）を待つ間に詳細へ進んで戻り、もう一度取得する（2）。
  void app.get("#refresh-traces").events.click();
  app.context.window.scrollY = 0;
  await history.forward();
  void history.back();
  await settle();
  assert.equal(pending.length, 3);
  return { ...app, respond, rows, settle };
}

test("一覧の応答が逆順に届いても、新しい一覧・位置・フォーカスを保つ", async () => {
  for (const order of [[2, 1], [1, 2]]) {
    const { context, get, respond, rows } = await heldLists();
    const lists = { 1: ["old-only"], 2: ["new-only", "trace-detail-1"] };
    for (const index of order) await respond(index, lists[index]);
    assert.deepEqual(rows(), lists[2], String(order));
    const button = get("#trace-list").children[1].children[0].children[0];
    assert.equal(button.focused, true, String(order));
    assert.equal(context.window.scrollY, 1662, String(order));
  }
});

test("古い一覧の失敗は新しい一覧を消さず、新しい失敗は古い一覧で隠さない", async () => {
  const first = await heldLists();
  await first.respond(2, ["trace-detail-1"]);
  await first.respond(1, null);
  assert.deepEqual(first.rows(), ["trace-detail-1"]);

  const second = await heldLists();
  await second.respond(2, null);
  await second.respond(1, ["old-only"]);
  assert.deepEqual(second.rows(), [undefined]);
  assert.ok(flatten(second.get("#trace-list")).some((text) => text.includes("HTTP 500")));
});

test("戻った直後に更新しても、最新の一覧で位置を復元する", async () => {
  const pending = [];
  const { context, get } = harness((url) => url === "/api/traces"
    ? new Promise((resolve) => pending.push(resolve))
    : Promise.resolve({ ok: true, json: async () => url.startsWith("/api/traces/") ? traceFixture : [] }));
  const { history } = context.window;
  history.replaceState(null, "", "#request-history");
  history.pushState({ listPosition: { traceId: "trace-detail-1", top: 210, left: 0 } }, "", "#request-history/trace-detail-1");
  await context.window.events.hashchange();
  void history.back();
  void get("#refresh-traces").events.click();
  for (const resolve of pending) {
    resolve({ ok: true, json: async () => [traceFixture] });
    await new Promise(setImmediate);
  }
  assert.equal(pending.length, 2);
  assert.equal(context.window.scrollY, 210);
  assert.equal(get("#trace-list").children[0].children[0].children[0].focused, true);
});

test("待機中に身份変更した場合は、どの順の応答も表示しない", async () => {
  for (const order of [[2, 1], [1, 2]]) {
    const { context, get, respond, rows } = await heldLists();
    get("#role-ids").events.input();
    context.window.scrollY = 5;
    for (const index of order) await respond(index, ["trace-detail-1"]);
    assert.deepEqual(rows(), []);
    assert.equal(context.window.scrollY, 5);
  }
});

test("最新の一覧が表示された時点で一度だけ復元し、遅れた古い応答では何も動かさない", async () => {
  for (const [interrupt, lateFails] of [["refresh", false], ["refresh", true], ["chat", false], ["error", false]]) {
    const pending = [];
    const { context, get } = harness((url) => url === "/api/traces"
      ? new Promise((resolve, reject) => pending.push({ resolve, reject }))
      : Promise.resolve({ ok: true, json: async () => url.startsWith("/api/traces/") ? traceFixture : [] }));
    const settle = () => new Promise(setImmediate);
    const list = { ok: true, json: async () => [traceFixture] };
    const { history } = context.window;
    const button = () => get("#trace-list").children[0].children[0].children[0];
    const label = `${interrupt} lateFails=${lateFails}`;

    // 再読み込み後の詳細から戻る。最初の取得（0）は遅い。
    history.replaceState(null, "", "#request-history");
    history.pushState({ listPosition: { traceId: "trace-detail-1", top: 1662, left: 30 } }, "", "#request-history/trace-detail-1");
    await context.window.events.hashchange();
    void history.back();
    if (interrupt === "chat") {
      for (const hash of ["#chat", "#request-history"]) {
        history.pushState(null, "", hash);
        void context.window.events.hashchange();
      }
    } else {
      void get("#refresh-traces").events.click();
    }
    if (interrupt === "error") {
      // 失敗した場合は、次に成功した一覧で復元する。
      pending[1].resolve({ ok: false, status: 500, json: async () => ({}) });
      await settle();
      void get("#refresh-traces").events.click();
    }
    pending.at(-1).resolve(list);
    await settle();
    assert.equal(context.window.scrollY, 1662, label);
    assert.equal(get(".history-table-wrap").scrollLeft, 30, label);
    assert.equal(button().focused, true, label);

    // 利用者が移動した後に古い応答が届く。
    button().focused = false;
    context.window.scrollY = 500;
    if (lateFails) pending[0].reject(new TypeError("late"));
    else pending[0].resolve(list);
    await settle();
    assert.equal(context.window.scrollY, 500, label);
    assert.equal(button().focused, false, label);

    // 復元済みなので、通常の更新でも位置とフォーカスを動かさない。
    void get("#refresh-traces").events.click();
    pending.at(-1).resolve(list);
    await settle();
    assert.equal(context.window.scrollY, 500, label);
    assert.notEqual(button().focused, true, label);
  }
});

test("一覧を待つ間に身份変更した場合は、その後の一覧で旧ユーザーの位置を復元しない", async () => {
  const pending = [];
  const { context, get } = harness((url) => url === "/api/traces"
    ? new Promise((resolve) => pending.push(resolve))
    : Promise.resolve({ ok: true, json: async () => url.startsWith("/api/traces/") ? traceFixture : [] }));
  const { history } = context.window;
  history.replaceState(null, "", "#request-history");
  history.pushState({ listPosition: { traceId: "trace-detail-1", top: 1662, left: 0 } }, "", "#request-history/trace-detail-1");
  await context.window.events.hashchange();
  void history.back();
  get("#user-id").events.input();
  void get("#refresh-traces").events.click();
  for (const resolve of pending.reverse()) {
    resolve({ ok: true, json: async () => [traceFixture] });
    await new Promise(setImmediate);
  }
  assert.equal(context.window.scrollY, 0);
  assert.notEqual(get("#trace-list").children[0].children[0].children[0].focused, true);
});

// 詳細から戻って一覧の応答を待っている状態を作る。focus() はブラウザーの focusin を再現する。
async function returningToList(beforeBack) {
  const pending = [];
  const { context, get } = harness((url) => url === "/api/traces"
    ? new Promise((resolve) => pending.push(resolve))
    : Promise.resolve({ ok: true, json: async () => url.startsWith("/api/traces/") ? traceFixture : [] }));
  const { history } = context.window;
  const settle = () => new Promise(setImmediate);
  history.replaceState(null, "", "#request-history");
  history.pushState({ listPosition: { traceId: "trace-detail-1", top: 1662, left: 30 } }, "", "#request-history/trace-detail-1");
  await context.window.events.hashchange();
  beforeBack?.(context, get);
  void history.back();
  const respond = async (ok = true) => {
    pending.at(-1)({ ok, status: ok ? 200 : 500, json: async () => ok ? [traceFixture] : {} });
    await settle();
  };
  const focus = (selector = "#user-id") => context.window.events.focusin?.({ target: get(selector) });
  const press = (key, modifiers = {}) => context.window.events.keydown?.({ key, ...modifiers });
  const refresh = () => { focus("#refresh-traces"); void get("#refresh-traces").events.click(); };
  const state = () => ({
    top: context.window.scrollY, left: get(".history-table-wrap").scrollLeft || 0,
    focused: get("#trace-list").children[0].children[0].children[0].focused === true,
  });
  return { context, history, respond, focus, press, refresh, state };
}

const restored = { top: 1662, left: 30, focused: true };
const untouched = { top: 0, left: 0, focused: false };

test("一覧を待つ間に利用者がフォーカスを移した場合は、フォーカスも位置も動かさない", async () => {
  const { respond, focus, refresh, state } = await returningToList();
  focus();
  await respond();
  assert.deepEqual(state(), untouched);
  // 復元は取り消し済みなので、後の更新で突然動くこともない。
  refresh();
  await respond();
  assert.deepEqual(state(), untouched);
});

test("操作がない場合と、一覧を表示する操作の場合は、これまでどおり復元する", async () => {
  const idle = await returningToList();
  await idle.respond();
  assert.deepEqual(idle.state(), restored);

  // 「更新」のクリックでもフォーカスは移るが、一覧の表示を求める操作である。
  const refreshed = await returningToList();
  refreshed.refresh();
  await refreshed.respond();
  assert.deepEqual(refreshed.state(), restored);

  const retried = await returningToList();
  await retried.respond(false);
  retried.refresh();
  await retried.respond();
  assert.deepEqual(retried.state(), restored);

  const navigated = await returningToList();
  for (const hash of ["#chat", "#request-history"]) {
    navigated.focus();
    navigated.history.pushState(null, "", hash);
    void navigated.context.window.events.hashchange();
  }
  await navigated.respond();
  assert.deepEqual(navigated.state(), restored);
});

test("更新を始めた後にフォーカスを移した場合も、利用者の操作を優先する", async () => {
  const { respond, focus, refresh, state } = await returningToList();
  refresh();
  focus();
  await respond();
  assert.deepEqual(state(), untouched);
});

test("ウィンドウを切り替えて同じ要素に focusin が再発火しても、復元を取りやめない", async () => {
  const refreshed = await returningToList();
  refreshed.refresh();
  refreshed.focus("#refresh-traces");
  await refreshed.respond();
  assert.deepEqual(refreshed.state(), restored);

  const retried = await returningToList();
  await retried.respond(false);
  retried.refresh();
  retried.focus("#refresh-traces");
  await retried.respond();
  assert.deepEqual(retried.state(), restored);

  // 移した先の要素で再発火しても、移した事実は変わらない。
  const moved = await returningToList();
  moved.focus();
  moved.focus();
  await moved.respond();
  assert.deepEqual(moved.state(), untouched);
  // 元の要素に戻しても、利用者の操作を優先する。
  const returned = await returningToList();
  returned.refresh();
  returned.focus();
  returned.focus("#refresh-traces");
  await returned.respond();
  assert.deepEqual(returned.state(), untouched);
});

test("Tab でページの外へ移動した場合も復元せず、他のキーでは復元する", async () => {
  for (const [key, modifiers, expected] of [
    ["Tab", {}, untouched], ["Tab", { shiftKey: true }, untouched],
    ["Tab", { altKey: true }, restored], ["Tab", { ctrlKey: true }, restored], ["Escape", {}, restored],
  ]) {
    const { respond, press, state } = await returningToList();
    press(key, modifiers);
    await respond();
    assert.deepEqual(state(), expected, `${key} ${JSON.stringify(modifiers)}`);
  }
  // キーボードで「更新」まで移動して押した場合は、一覧の表示を求める操作である。
  const { respond, press, refresh, state } = await returningToList();
  press("Tab");
  refresh();
  await respond();
  assert.deepEqual(state(), restored);
});

test("ページ内で一度離れた入力欄を再選択しても一覧にフォーカスを奪われない", async () => {
  const list = await returningToList(({ window, document }, get) => {
    document.hasFocus = () => true;
    const target = get("#user-id");
    window.events.focusin({ target });
    window.events.focusout?.({ target });
  });
  list.focus();
  await list.respond();
  assert.deepEqual(list.state(), untouched);
});

test("ウィンドウ切り替えによる focusout では復元を取り消さない", async () => {
  const list = await returningToList();
  list.refresh();
  list.context.document.hasFocus = () => false;
  list.context.window.events.focusout?.({ target: list.context.document.querySelector("#refresh-traces") });
  list.context.document.hasFocus = () => true;
  list.focus("#refresh-traces");
  await list.respond();
  assert.deepEqual(list.state(), restored);
});
