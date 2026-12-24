// 引用側栏と結論の表示。偽の DOM と通信だけを使う。
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const tick = () => new Promise(setImmediate);
const files = ['image-evidence.js', 'citation-sidebar.js', 'app.js']
  .map((name) => fs.readFileSync(`app/static/${name}`, 'utf8'));

function harness({ narrow = false, status = 200, chat } = {}) {
  const page = { focused: null, modal: null, calls: [], pending: [], revoked: [] };
  function element(tag) {
    return {
      tag, children: [], events: {}, attributes: {}, dataset: {}, value: '', className: '', isConnected: true,
      classList: { add() {} },
      addEventListener(name, callback) { (this.events[name] ||= []).push(callback); },
      // テストは実際に登録された処理だけを呼ぶ。
      fire(name, event = {}) { return Promise.all((this.events[name] || []).map((callback) => callback(event))); },
      setAttribute(name, value) { this.attributes[name] = value; },
      removeAttribute(name) { delete this[name]; },
      append(...items) { this.children.push(...items); },
      replaceChildren(...items) { this.children = items; },
      remove() { this.removed = true; }, focus() { page.focused = this; },
      show() { this.open = true; page.modal = false; },
      showModal() { this.open = true; page.modal = true; },
      close() { this.open = false; },
      set innerHTML(_value) { throw new Error('HTML must not be interpreted'); },
    };
  }
  const nodes = new Map();
  const get = (selector) => {
    if (!nodes.has(selector)) nodes.set(selector, element(selector));
    return nodes.get(selector);
  };
  get('#user-id').value = 'U001';
  const windowEvents = element('window');
  const media = Object.assign(element('media'), { matches: narrow });
  const context = vm.createContext({
    document: { querySelector: get, querySelectorAll: () => [], createElement: element },
    matchMedia: () => media, AbortController, setImmediate, console,
    URL: { createObjectURL: () => 'blob:test', revokeObjectURL: (url) => page.revoked.push(url) },
    addEventListener: (name, callback) => windowEvents.addEventListener(name, callback),
    fetch: async (url, options) => {
      if (url === '/api/chat') return { ok: true, status: 200, json: async () => chat };
      if (url !== '/api/citations') return { ok: true, status: 200, json: async () => [], blob: async () => ({ type: 'image/png' }) };
      page.calls.push({ ...options, body: JSON.parse(options.body) });
      return new Promise((resolve, reject) => page.pending.push({ resolve, reject }));
    },
  });
  context.window = context;
  for (const file of files) vm.runInContext(file, context);
  page.answer = (index, body, code = status) =>
    page.pending[index].resolve({ ok: code === 200, status: code, json: async () => body });
  return { page, get, media, context, window: windowEvents };
}

const texts = (node) => [node.textContent, ...node.children.flatMap(texts)].filter((text) => text !== undefined);
const find = (node, name) => [
  ...(node.className === name ? [node] : []), ...node.children.flatMap((child) => find(child, name))];
const detail = (changes = {}) => ({
  document_id: 'D', document_version_id: 'POLICY-V2', source_name: 'policy.pdf', modality: 'text', image_url: null,
  page: 3, section: null, revised_at: null, sheet: null, cell_range: null, rows: null, passages: ['原文 A'], ...changes });
const headers = () => ({ 'X-User-Id': 'U001' });
const source = (number, changes = {}) => ({ source_name: 's.pdf', location: `s.pdf / Page ${number}`, score: 0.5, citation_id: `id-${number}`, ...changes });

async function ask(chat, options) {
  const page = harness({ chat, ...options });
  page.get('#message').value = '質問';
  await page.get('#chat-form').fire('submit', { preventDefault() {} });
  await tick();
  return { ...page, message: page.get('#chat-feed').children.at(-1) };
}

test('結論ごとに自分の引用番号だけを示し、番号は返された参照元に一致する', async () => {
  const { page, message } = await ask({
    answer: 'A\n二行目\nB\nC', sources: [source(1), source(2), source(3)],
    claims: [
      { text: 'A\n二行目', source_indices: [1, 3], citation_status: 'linked' },
      { text: '<img src=x onerror=alert(1)>', source_indices: [3], citation_status: 'linked' },
      { text: 'C', source_indices: [], citation_status: 'unlinked' },
    ] });
  const claims = find(message, 'claim');
  assert.deepEqual(claims.map((claim) => claim.children[0].textContent), ['A\n二行目', '<img src=x onerror=alert(1)>', 'C']);
  const numbers = claims.map((claim) => find(claim, 'citation-button').map((button) => button.textContent));
  assert.deepEqual(numbers, [['[1]', '[3]'], ['[3]'], []]);
  assert.deepEqual(texts(claims[2]), ['C', '根拠を確認できません']);
  assert.equal(texts(message).includes('根拠を確認できません') && find(message, 'claim-unlinked').length, 1);
  find(claims[0], 'citation-button')[1].fire('click');
  assert.deepEqual({ ...page.calls[0].body }, { citation_id: 'id-3' });
  assert.equal(page.calls[0].headers['X-User-Id'], 'U001');
});

test('範囲外・未確認の番号からは引用を作らない', async () => {
  const { message } = await ask({ answer: 'A', sources: [source(1), source(2, { citation_id: null })], claims: [
    { text: 'a', source_indices: [0, 4, -1], citation_status: 'linked' },
    { text: 'b', source_indices: [2], citation_status: 'linked' },
    { text: 'c', source_indices: [1], citation_status: 'unlinked' },
  ] });
  const list = find(message, 'claim-list')[0];
  assert.equal(find(list, 'citation-button').length, 0);
  assert.equal(find(list, 'claim-unlinked').length, 3);
});

test('結論のない回答・拒否・通常の会話は本文のまま表示する', async () => {
  for (const chat of [
    { answer: '原文の引用', sources: [source(1)], claims: [] },
    { answer: '回答できません', sources: [], claims: [], evidence_found: false },
    { answer: '残り 8 日', sources: [] },
  ]) {
    const { message } = await ask(chat);
    assert.equal(message.children[1].textContent, chat.answer);
    assert.equal(find(message, 'claim-list').length + find(message, 'claim-unlinked').length, 0);
    assert.equal(find(message, 'citation-button').length, chat.sources.length);
  }
});

test('文書名・版・位置と、結合された全ての原文を文字として示す', async () => {
  const { page, get, context } = harness();
  const opener = get('#opener');
  context.citationSidebar.open('id', 2, opener, headers);
  assert.match(get('#citation-status').textContent, /読み込んでいます/);
  assert.equal(page.focused, get('#citation-title'));
  page.answer(0, detail({ source_name: '<b>spec</b>.xlsx', page: null, sheet: '機能', cell_range: 'A1:B2', rows: '1-2',
    passages: ['<script>alert(1)</script>\n二行目', '原文 B'] }));
  await tick();
  const shown = texts(get('#citation-content'));
  for (const text of ['<b>spec</b>.xlsx', 'POLICY-V2', '機能', 'A1:B2', '<script>alert(1)</script>\n二行目', '原文 B', '1 / 2', '2 / 2', '根拠の原文（2 件）']) {
    assert.ok(shown.includes(text), text);
  }
  assert.ok(!shown.includes('ページ') && !shown.includes('行'));
  assert.equal(get('#citation-title').textContent, '参照元 [2]');
  assert.equal(get('#citation-status').textContent, '');
});

test('開くたびに取得し直し、遅れた応答は現在の内容を上書きしない', async () => {
  const { page, get, context } = harness();
  const open = (number) => context.citationSidebar.open(`id-${number}`, number, get('#opener'), headers);
  open(1); open(2);
  assert.equal(page.calls[0].signal.aborted, true);
  page.answer(1, detail({ passages: ['二番目'] }));
  await tick();
  page.answer(0, detail({ passages: ['一番目'] }));
  await tick();
  assert.ok(texts(get('#citation-content')).includes('二番目'));
  assert.ok(!texts(get('#citation-content')).includes('一番目'));
  open(1);
  assert.equal(get('#citation-content').children.length, 0, 'old text must go before the new one arrives');
  page.pending[2].reject(new TypeError('offline'));
  open(1);
  await tick();
  assert.equal(get('#citation-retry').hidden, true, 'a late failure must not replace the new request');
  assert.equal(page.calls.length, 4);
});

test('本文の受信中に切り替えても、古い内容や失敗を表示しない', async () => {
  for (const finish of ['resolve', 'reject']) {
    const { page, get, context } = harness();
    let body;
    context.citationSidebar.open('id-1', 1, get('#opener'), headers);
    page.pending[0].resolve({ ok: true, status: 200, json: () => new Promise((resolve, reject) => { body = { resolve, reject }; }) });
    await tick();
    context.citationSidebar.open('id-2', 2, get('#opener'), headers);
    page.answer(1, detail({ passages: ['二番目'] }));
    await tick();
    body[finish](finish === 'resolve' ? detail({ passages: ['一番目'] }) : new Error('aborted'));
    await tick();
    const shown = texts(get('#citation-content'));
    assert.ok(shown.includes('二番目') && !shown.includes('一番目'), finish);
    assert.equal(get('#citation-status').textContent, '');
  }
});

test('身份変更・ページ移動・閉じる操作で内容を消し、遅れた応答も捨てる', async () => {
  for (const leave of [
    (h) => h.get('#user-id').fire('input'), (h) => h.get('#department-id').fire('input'),
    (h) => h.get('#role-ids').fire('input'), (h) => h.window.fire('hashchange'), (h) => h.window.fire('pagehide'),
    (h) => h.get('#citation-close').fire('click'),
  ]) {
    const page = harness();
    const { get, context } = page;
    context.citationSidebar.open('id', 1, get('#opener'), headers);
    page.page.answer(0, detail());
    await tick();
    assert.ok(get('#citation-content').children.length > 0);
    context.citationSidebar.open('id', 1, get('#opener'), headers);
    leave(page);
    page.page.answer(1, detail());
    await tick();
    assert.equal(get('#citation-panel').open, false);
    assert.equal(get('#citation-content').children.length, 0);
    assert.equal(get('#citation-status').textContent, '');
  }
});

test('権限なし・失効・設定不備・通信失敗を区別し、再試行は通信失敗だけに出す', async () => {
  const seen = new Set();
  for (const [code, retry] of [[403, false], [404, false], [422, false], [500, true], ['network', true], ['shape', true]]) {
    const { page, get, context } = harness();
    context.citationSidebar.open('id', 1, get('#opener'), headers);
    if (code === 'network') page.pending[0].reject(new TypeError('private detail'));
    else page.answer(0, { detail: 'private detail' }, code === 'shape' ? 200 : code);
    await tick();
    const message = get('#citation-status').textContent;
    assert.ok(message && !message.includes('private'), String(code));
    assert.equal(get('#citation-retry').hidden, !retry, String(code));
    assert.equal(get('#citation-content').children.length, 0);
    seen.add(message);
    if (retry) {
      get('#citation-retry').fire('click');
      page.answer(1, detail());
      await tick();
      assert.ok(texts(get('#citation-content')).includes('原文 A'));
    }
  }
  assert.equal(seen.size, 4);
});

test('Esc と閉じるでフォーカスを戻し、身份変更では奪わない', async () => {
  const { page, get, window, context } = harness();
  const opener = get('#opener');
  const open = () => context.citationSidebar.open('id', 1, opener, headers);
  const escape = (changes) => window.fire('keydown', { key: 'Escape', preventDefault() {}, ...changes });
  open();
  escape({ isComposing: true });
  assert.equal(get('#citation-panel').open, true);
  escape();
  assert.equal(get('#citation-panel').open, false);
  assert.equal(page.focused, opener);
  open();
  page.focused = get('#user-id');
  get('#user-id').fire('input');
  assert.equal(page.focused, get('#user-id'));
  open();
  opener.isConnected = false;
  get('#citation-close').fire('click');
  assert.equal(page.focused, get('#citation-title'));
});

test('狭い画面ではモーダル、広い画面では並べて表示し、幅の変化に追従する', async () => {
  const { page, get, media, context } = harness({ narrow: true });
  context.citationSidebar.open('id', 1, get('#opener'), headers);
  page.answer(0, detail());
  await tick();
  assert.equal(page.modal, true);
  media.matches = false;
  media.fire('change');
  assert.equal(page.modal, false);
  assert.ok(texts(get('#citation-content')).includes('原文 A'), 'switching keeps the content');
  get('#citation-panel').fire('cancel', { preventDefault() {} });
  assert.equal(get('#citation-panel').open, false);
  media.fire('change');
  assert.equal(get('#citation-panel').open, false);
});

test('画像の参照元は既存の権限付き画像読み込みを使い、閉じると解放する', async () => {
  const { page, get, context } = harness();
  context.citationSidebar.open('id', 1, get('#opener'), headers);
  page.answer(0, detail({ modality: 'image', image_url: '/api/documents/D/versions/V/assets/img_' + 'a'.repeat(64) }));
  await tick();
  const content = get('#citation-content');
  assert.ok(texts(content).some((text) => text.includes('画像から読み取った')));
  await find(content, 'image-evidence-button')[0].fire('click');
  assert.equal(find(content, 'evidence-image')[0].src, 'blob:test');
  get('#citation-close').fire('click');
  assert.deepEqual(page.revoked, ['blob:test']);
});
