const chatForm = document.querySelector("#chat-form");
const chatFeed = document.querySelector("#chat-feed");
const messageInput = document.querySelector("#message");
const sendButton = document.querySelector("#send-button");
const uploadForm = document.querySelector("#upload-form");
const uploadButton = document.querySelector("#upload-button");
const uploadFeedback = document.querySelector("#upload-feedback");
const fileInput = document.querySelector("#document-file");
const fileLabel = document.querySelector("#file-label");
const statusList = document.querySelector("#document-status-list");
const traceList = document.querySelector("#trace-list");
const traceFeedback = document.querySelector("#trace-feedback");
const chatView = document.querySelector("#chat-view");
const historyView = document.querySelector("#request-history");
const detailView = document.querySelector("#trace-detail");
const detailContent = document.querySelector("#trace-detail-content");
const detailFeedback = document.querySelector("#trace-detail-feedback");
const backButton = document.querySelector("#back-to-history");
const dashboardContent = document.querySelector("#dashboard-content");
const dashboardFeedback = document.querySelector("#dashboard-feedback");
const dashboardBatch = document.querySelector("#dashboard-batch");
let dashboardTable = null;
let dashboardGroups = [];
const dashboardView = document.querySelector("#dashboard");
// 評価データの三つのページは、同じ領域とバッチ選択を使い、内容だけを切り替える。
function boardPage(page, title, description, backLabel, path, render) {
  return {
    view: dashboardView, hash: `#${page}`, title, description, backLabel, path, render,
    tab: document.querySelector(`#tab-${page}`), detailUrl: "/api/dashboard/traces/",
    table: () => dashboardTable || dashboardContent, load: () => loadBoard(lists[page]),
    clear() {
      dashboardContent.replaceChildren();
      dashboardBatch.replaceChildren();
      dashboardFeedback.textContent = "ユーザー設定が変更されました。ダッシュボードを更新してください。";
    },
    buttons: new Map(), batchId: "", loadedBatchId: "", shownBatchId: "",
  };
}
// 詳細を開ける一覧。位置の復元、応答の順序、身份変更時の消去は共通の処理で扱う。
const lists = {
  history: {
    view: historyView, hash: "#request-history", backLabel: "← リクエスト履歴に戻る", detailUrl: "/api/traces/",
    table: () => document.querySelector(".history-table-wrap"), load: () => loadTraces(),
    clear() {
      traceList.replaceChildren();
      traceFeedback.textContent = "ユーザー設定が変更されました。履歴を更新してください。";
    },
    buttons: new Map(), generation: 0, batchId: "", loadedBatchId: "", shownBatchId: "",
  },
  dashboard: boardPage("dashboard", "ダッシュボード",
    "記録済みの評価バッチを選び、集計と一問ごとの実行記録を確認できます。", "← ダッシュボードに戻る", "", renderDashboard),
  usage: boardPage("usage", "トークン・費用",
    "モデル呼び出しを日付とモデルで集計し、一回ごとの用量と費用を確認できます。", "← トークン・費用に戻る", "/usage", renderUsage),
  errors: boardPage("errors", "エラー分析",
    "回答見送り・権限拒否・システムエラーを分けて集計し、理由から実行記録を確認できます。", "← エラー分析に戻る", "/errors", renderErrors),
};
const boardPages = [lists.dashboard, lists.usage, lists.errors];
let boardGeneration = 0;
const recentCases = 20;
// 折りたたまれた行を、位置の復元前に表示する。
let revealItem = null;
let currentList = lists.history;
let detailGeneration = 0;
// 詳細を開く直前の一覧の位置。再読み込み後も使えるよう履歴エントリにも保存する。
let listPosition = null;
let restorePending = false;
// 一覧の表示を求めた後に、利用者がフォーカスを移したかどうか。
let focusMoved = false;
let focusedElement = null;
const imageDisposers = [];
let identityGeneration = 0;

// 切换身份时释放图片并清除旧用户结果。 / Clears previous identity results.
for (const selector of ["#user-id", "#department-id", "#role-ids"]) {
  document.querySelector(selector).addEventListener("input", () => {
    identityGeneration += 1;
    for (const dispose of imageDisposers) dispose();
    imageDisposers.length = 0;
    chatFeed.replaceChildren();
    statusList.replaceChildren();
    for (const list of Object.values(lists)) {
      list.buttons.clear();
      list.clear();
      list.batchId = "";
      list.shownBatchId = "";
    }
    revealItem = null;
    updateTabs("");
    listPosition = null;
    restorePending = false;
    if (!detailView.hidden || !dashboardView.hidden) {
      currentList.view.hidden = false;
      // 旧ユーザーの Trace ID やバッチ ID を URL に残さない。
      window.history.replaceState(null, "", currentList.hash);
    }
    closeTraceDetail();
  });
}
window.addEventListener("pagehide", () => {
  for (const dispose of imageDisposers) dispose();
});

function authenticationHeaders() {
  const headers = {
    "X-User-Id": document.querySelector("#user-id").value.trim(),
  };
  const departmentId = document.querySelector("#department-id").value.trim();
  const roleIds = document.querySelector("#role-ids").value.trim();
  if (departmentId) headers["X-Department-Id"] = departmentId;
  if (roleIds) headers["X-Role-Ids"] = roleIds;
  return headers;
}

function createElement(tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== undefined) element.textContent = text;
  return element;
}

function addMessage(role, text, options = {}) {
  const article = createElement(
    "article",
    `message ${role === "user" ? "user-message" : "assistant-message"}`,
  );
  if (options.error) article.classList.add("error-message");
  if (options.loading) article.classList.add("loading-message");

  article.append(
    createElement("div", "message-label", role === "user" ? "You" : "Assistant"),
    options.claims?.length ? claimList(options.claims, options.sources) : createElement("p", "", text),
  );
  chatFeed.append(article);
  chatFeed.scrollTop = chatFeed.scrollHeight;
  return article;
}

function citationButton(source, number, text) {
  const button = createElement("button", "citation-button", text);
  button.type = "button";
  button.setAttribute("aria-label", `参照元 ${number} の原文を表示：${source.location || source.source_name}`);
  button.setAttribute("aria-haspopup", "dialog");
  button.addEventListener("click", () =>
    citationSidebar.open(source.citation_id, number, button, authenticationHeaders));
  return button;
}

// 結論ごとに、その結論が引用した参照元だけを示す。結論がない回答は通常の本文のまま表示する。
function claimList(claims, sources) {
  const list = createElement("ul", "claim-list");
  for (const claim of claims) {
    const item = createElement("li", "claim");
    item.append(createElement("p", "", claim.text));
    const references = createElement("div", "claim-references");
    for (const number of claim.citation_status === "linked" ? claim.source_indices : []) {
      const source = sources[number - 1];
      if (source?.citation_id) references.append(citationButton(source, number, `[${number}]`));
    }
    if (references.children.length === 0) {
      references.append(createElement("span", "claim-unlinked", "根拠を確認できません"));
    }
    item.append(references);
    list.append(item);
  }
  return list;
}

function addSources(messageElement, sources) {
  if (!sources || sources.length === 0) return;

  messageElement.append(
    createElement("span", "evidence-note", `${sources.length} 件の出典`),
  );
  const list = createElement("div", "source-list");
  for (const [index, source] of sources.entries()) {
    const card = createElement("article", "source-card");
    const line = createElement("div", "source-line");
    line.append(
      createElement("strong", "", `[${index + 1}] ${source.location || source.source_name}`),
      createElement(
        "span",
        "source-score",
        `score ${Number(source.score || 0).toFixed(3)}`,
      ),
    );
    const detail = [source.content_type, source.section].filter(Boolean).join(" · ");
    card.append(line);
    if (detail) card.append(createElement("div", "source-meta", detail));
    if (source.citation_id) card.append(citationButton(source, index + 1, "原文を表示"));
    const dispose = attachImageEvidence(card, source, authenticationHeaders);
    if (dispose) imageDisposers.push(dispose);
    list.append(card);
  }
  messageElement.append(list);
}

function formatTraceTime(value) {
  if (value == null) return "日時不明";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "日時不明";
  return new Intl.DateTimeFormat("ja-JP", {
    timeZone: "Asia/Tokyo",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(date);
}

async function copyTraceId(traceId, feedback = traceFeedback) {
  const generation = identityGeneration;
  try {
    if (globalThis.navigator?.clipboard?.writeText) {
      await globalThis.navigator.clipboard.writeText(traceId);
      if (generation === identityGeneration) feedback.textContent = "Trace ID をコピーしました。";
      return;
    }
    feedback.textContent = "この環境ではクリップボードを利用できません。";
  } catch (_error) {
    if (generation === identityGeneration) feedback.textContent = "Trace ID をコピーできませんでした。";
  }
}

// key は一覧の中で行を特定する値。同じ Trace が複数の行に現れるページでは Trace ID と異なる。
function detailButton(list, key, text, label, hash) {
  const button = createElement("button", "trace-open-button", text);
  button.type = "button";
  button.setAttribute("aria-label", label);
  button.addEventListener("click", () => {
    // state は「直前のエントリが一覧」の印も兼ねるため、ここでだけ新しく付ける。
    window.history.pushState({ listPosition: currentListPosition(key) }, "", hash);
    return updatePageView();
  });
  list.buttons.set(key, button);
  return button;
}

function renderTraces(traces) {
  traceList.replaceChildren();
  lists.history.buttons.clear();
  if (traces.length === 0) {
    const row = createElement("tr");
    row.append(createElement("td", "history-message", "記録されたリクエストはありません。"));
    row.children[0].colSpan = 7;
    traceList.append(row);
    return;
  }

  for (const item of traces) {
    const row = createElement("tr");
    const traceCell = createElement("td", "trace-id-cell");
    traceCell.append(detailButton(lists.history, item.trace_id, item.trace_id,
      `Trace ID ${item.trace_id} の詳細を開く`, `#request-history/${item.trace_id}`));
    const copyButton = createElement("button", "trace-copy-button", "コピー");
    copyButton.type = "button";
    copyButton.setAttribute("aria-label", `Trace ID ${item.trace_id} をコピー`);
    copyButton.addEventListener("click", () => copyTraceId(item.trace_id));
    traceCell.append(copyButton);

    const status = item.status_code;
    const statusCell = createElement("td", `status-code${Number(status) >= 400 ? " error" : ""}`, status == null ? "—" : String(status));

    row.append(
      traceCell,
      createElement("td", "", item.method || "—"),
      createElement("td", "history-path", item.path || "—"),
      statusCell,
      createElement("td", "", formatTraceTime(item.started_at)),
      createElement("td", "", formatDuration(item.duration_ms)),
      createElement("td", "trace-result-cell"),
    );
    row.children[6].append(traceStatus(item.status));
    if (item.reason) row.children[6].append(createElement("small", "trace-reason", item.reason));
    traceList.append(row);
  }
}

function formatDuration(value) {
  return value != null && Number.isFinite(Number(value)) ? `${Number(value).toFixed(1)} ms` : "不明";
}

function traceStatus(status) {
  const labels = {
    success: "成功", refusal: "回答見送り", permission_denied: "権限拒否",
    system_error: "システムエラー", failed: "失敗", error: "エラー",
    skipped: "スキップ", empty: "結果なし",
  };
  const tone = status === "success" ? "ok" :
    ["system_error", "failed", "error", "permission_denied"].includes(status) ? "error" : "neutral";
  return createElement("span", `trace-status ${tone}`, labels[status] || status || "不明");
}

function displayValue(value, fallback = "不明") {
  return value == null ? fallback : String(value);
}

// Number に変換すると桁が失われるため、文字列のまま指数を展開し末尾のゼロを除く。
function formatDecimal(value) {
  const match = String(value).match(/^(-?)(\d+)(?:\.(\d+))?(?:e([+-]?\d{1,3}))?$/i);
  if (!match) return String(value);
  const [, sign, whole, fraction = "", exponent = "0"] = match;
  const digits = whole + fraction;
  const point = whole.length + Number(exponent);
  const integer = digits.slice(0, Math.max(0, point)).padEnd(point, "0").replace(/^0+/, "") || "0";
  const rest = (point < 0 ? "0".repeat(-point) + digits : digits.slice(point)).replace(/0+$/, "");
  const text = rest ? `${integer}.${rest}` : integer;
  return text === "0" ? text : sign + text;
}

function displayCost(amount, currency) {
  if (amount != null && !currency && Number(amount) === 0) return "0";
  return amount == null ? "不明" : `${currency || "通貨不明"} ${formatDecimal(amount)}`;
}

// ページや回数で課金する呼び出しは Token を伴わない。それだけの場合、合計は 0 でも不明でもない。
function hasOnlyTokenlessCalls(result) {
  if (result.known_token_calls != null) {
    return result.model_calls > 0 && result.known_token_calls + result.unknown_token_calls === 0;
  }
  const calls = (result.spans || []).filter((span) => span.kind === "model_call");
  return calls.length > 0 && calls.every((call) => tokenFallback(call) === "対象外");
}

function tokenFallback(call) {
  return call.billing_unit && call.billing_unit !== "token" && call.total_tokens == null ? "対象外" : "不明";
}

function addTokenSummary(fields, result) {
  addTraceField(fields, "合計 Token", hasOnlyTokenlessCalls(result) ? "対象外" : displayValue(result.total_tokens));
  const unknownTokens = result.unknown_token_calls || 0;
  if (unknownTokens > 0) {
    // 判明分は合計ではないため、別の項目に不明件数を添えて表示する。
    const hasKnownTokens = result.known_total_tokens > 0 || result.known_token_calls > 0 ||
      (result.spans || []).some((span) => span.kind === "model_call" && span.total_tokens === 0);
    addTraceField(fields, "判明分の Token 小計", hasKnownTokens
      ? `${result.known_total_tokens}（ほか不明 ${unknownTokens} 件）` : `なし（不明 ${unknownTokens} 件）`);
  }
}

function addUsageSummary(fields, result) {
  addTokenSummary(fields, result);
  const costs = result.known_costs || [];
  const unknownCosts = result.unknown_cost_calls || 0;
  const amounts = costs.map((cost) => displayCost(cost.amount, cost.currency)).join("、");
  const mixed = unknownCosts === 0 && costs.length > 1;
  addTraceField(fields, "合計費用", mixed ? "通貨が異なるため合算なし" : displayCost(result.cost_amount, result.currency));
  if (unknownCosts > 0) {
    addTraceField(fields, "判明分の費用小計", amounts
      ? `${amounts}（ほか不明 ${unknownCosts} 件）` : `なし（不明 ${unknownCosts} 件）`);
  } else if (mixed) {
    addTraceField(fields, "通貨別の費用", amounts);
  }
}

function addTraceField(list, label, value) {
  const field = createElement("div", "trace-field");
  field.append(createElement("dt", "", label), createElement("dd", "", value));
  list.append(field);
}

function stageLabel(name, kind) {
  const labels = {
    "http.request": "リクエスト", authentication: "認証", authorization: "権限確認",
    routing: "ルーティング", parsing: "文書解析", retrieval: "検索", rerank: "再順位付け",
    evidence: "根拠の確認", generation: "回答生成", answer_generation: "モデルによる回答生成",
    get_leave_balance: "有給残日数の照会", search_document: "文書検索",
    embedding: "ベクトル化", vision: "画像解析", ocr: "文字認識",
    "evaluation.case": "評価の一問",
  };
  if (kind === "model_call") labels.rerank = "モデルによる再順位付け";
  return labels[name] || name;
}

function spanCard(span, duration) {
  const card = createElement("details", "span-card");
  const title = createElement("summary", "span-heading");
  const stage = createElement("span", "span-stage");
  const label = stageLabel(span.name, span.kind);
  stage.append(createElement("strong", "", label), createElement("small", "", label === span.name ? span.kind : span.name));
  if (span.retry_index > 0) stage.append(createElement("span", "retry-label", `再試行 ${span.retry_index}`));
  title.append(stage, traceStatus(span.status), createElement("span", "span-duration", formatDuration(span.duration_ms)));
  const bar = createElement("progress", "span-duration-bar");
  bar.max = duration > 0 ? duration : 1;
  if (span.duration_ms != null) bar.value = Math.max(0, Number(span.duration_ms));
  bar.setAttribute("aria-label", `処理時間 ${formatDuration(span.duration_ms)}`);
  title.append(bar);
  card.append(title);
  const fields = createElement("dl", "span-fields");
  if (span.reason) {
    card.open = true;
    addTraceField(fields, "理由", span.reason);
  }
  if (span.status !== "success" || span.retry_index > 0) card.open = true;
  addTraceField(fields, "Span ID", span.span_id);
  addTraceField(fields, "親 Span ID", displayValue(span.parent_span_id, "なし"));
  addTraceField(fields, "開始時刻（JST）", formatTraceTime(span.started_at));
  addTraceField(fields, "モデル", displayValue(span.model_name, "—"));
  const usageLabels = { actual: "実測", estimated: "推定", unknown: "不明", none: "対象外" };
  addTraceField(fields, "用量の種類", usageLabels[span.usage_kind] || "不明");
  const usageFallback = span.usage_kind === "none" ? "対象外" : "不明";
  const tokenText = span.usage_kind === "none" ? "対象外" : tokenFallback(span);
  addTraceField(fields, "入力 Token", displayValue(span.input_tokens, tokenText));
  addTraceField(fields, "出力 Token", displayValue(span.output_tokens, tokenText));
  addTraceField(fields, "合計 Token", displayValue(span.total_tokens, tokenText));
  addTraceField(fields, "課金単位", displayValue(span.billing_unit, usageFallback));
  addTraceField(fields, "課金量", span.billed_units == null ? usageFallback : formatDecimal(span.billed_units));
  addTraceField(fields, "費用", span.cost_amount == null ? usageFallback : displayCost(span.cost_amount, span.currency));
  addTraceField(fields, "価格バージョン", displayValue(span.price_version, usageFallback));
  card.append(fields);
  return card;
}

function renderTraceDetail(result) {
  const summary = createElement("section", "trace-overview");
  const identifier = createElement("div", "trace-identifier");
  identifier.append(createElement("code", "", result.trace_id));
  const copyButton = createElement("button", "trace-copy-button", "コピー");
  copyButton.type = "button";
  copyButton.setAttribute("aria-label", "Trace ID をコピー");
  copyButton.addEventListener("click", () => copyTraceId(result.trace_id, detailFeedback));
  identifier.append(copyButton);
  const header = createElement("div", "trace-overview-heading");
  header.append(createElement("h3", "", [result.method, result.path].filter(Boolean).join(" ") || "記録された実行"), traceStatus(result.status));
  summary.append(header, identifier);
  const fields = createElement("dl", "trace-metrics");
  if (result.evaluation) {
    const { source, case_id: caseId, repetition, batch_id: batchId } = result.evaluation;
    addTraceField(fields, "評価セット / 問題番号", `${sourceLabel(source)} / ${caseId}`);
    addTraceField(fields, "繰り返し", `${repetition} 回目`);
    addTraceField(fields, "評価バッチ", batchId);
  }
  addTraceField(fields, "HTTP", displayValue(result.status_code, "—"));
  addTraceField(fields, "処理時間", formatDuration(result.duration_ms));
  addUsageSummary(fields, result);
  addTraceField(fields, "開始時刻（JST）", formatTraceTime(result.started_at));
  if (result.reason) addTraceField(fields, "理由", result.reason);
  summary.append(fields);

  const timeline = createElement("section", "trace-timeline");
  const spans = result.spans || [];
  timeline.append(createElement("h3", "", `実行ステージ（${spans.length} 件）`));
  if (!spans.length) {
    timeline.append(createElement("p", "empty-state", "記録されたステージはありません。"));
  } else {
    const tree = createElement("ul", "span-tree");
    const items = new Map();
    const visited = new Set();
    for (const span of spans) {
      const item = createElement("li", "span-tree-item");
      item.append(spanCard(span, result.duration_ms));
      items.set(span.span_id, { item, children: [] });
    }
    for (const span of spans) {
      const entry = items.get(span.span_id);
      const parent = items.get(span.parent_span_id);
      if (parent && parent !== entry) parent.children.push(entry);
    }
    function appendEntry(entry, list) {
      if (visited.has(entry)) return;
      visited.add(entry);
      list.append(entry.item);
      if (entry.children.length) {
        const children = createElement("ul", "span-tree");
        for (const child of entry.children) appendEntry(child, children);
        if (children.children.length) entry.item.append(children);
      }
    }
    for (const span of spans) {
      if (!items.has(span.parent_span_id)) appendEntry(items.get(span.span_id), tree);
    }
    for (const entry of items.values()) appendEntry(entry, tree);
    timeline.append(tree);
  }
  detailContent.replaceChildren(summary, timeline);
}

async function openTraceDetail(traceId) {
  const generation = ++detailGeneration;
  const identity = identityGeneration;
  for (const list of Object.values(lists)) list.view.hidden = true;
  detailView.hidden = false;
  backButton.textContent = currentList.backLabel;
  detailFeedback.textContent = "";
  detailContent.replaceChildren(createElement("p", "empty-state", "Trace 詳細を取得しています…"));
  document.querySelector("#trace-title").focus();
  window.scrollTo?.(0, 0);
  try {
    const response = await fetch(currentList.detailUrl + encodeURIComponent(traceId), { headers: authenticationHeaders() });
    if (!response.ok) throw new Error(await responseError(response));
    const result = await response.json();
    if (generation !== detailGeneration || identity !== identityGeneration) return;
    renderTraceDetail(result);
  } catch (error) {
    if (generation !== detailGeneration || identity !== identityGeneration) return;
    detailContent.replaceChildren(createElement("p", "empty-state",
      error instanceof TypeError ? "通信に失敗しました。再試行してください。" : error.message));
  }
}

function closeTraceDetail() {
  detailGeneration += 1;
  detailView.hidden = true;
  detailContent.replaceChildren();
  detailFeedback.textContent = "";
}

function tableOf(key) {
  return currentList.buttons.get(key)?.closest?.(".history-table-wrap") || currentList.table();
}

function currentListPosition(key) {
  // 位置はバッチごとのものなので、どのバッチの一覧かも記録する。
  return {
    traceId: key, batchId: currentList.shownBatchId, top: window.scrollY || 0, left: tableOf(key).scrollLeft || 0,
    open: dashboardGroups.flatMap((group, index) => group.open ? [index] : []),
  };
}

function returnToList() {
  restorePending = true;
  // 詳細から始まった場合や再読み込み後は一覧がまだないため、取得後に復元する。
  if (currentList.buttons.size === 0) return currentList.load();
  restoreListPosition();
}

// 一覧が表示された時点で一度だけ復元し、その後の更新や遅れた応答では利用者の位置を動かさない。
// 待つ間に利用者がフォーカスを移していれば、その操作を優先して復元を取りやめる。
function restoreListPosition() {
  if (!restorePending || !listPosition || currentList.view.hidden) return;
  restorePending = false;
  if ((listPosition.batchId || "") !== currentList.shownBatchId) return window.scrollTo(0, 0);
  if (focusMoved) return;
  if (currentList !== lists.history) revealItem?.(listPosition);
  currentList.buttons.get(listPosition.traceId)?.focus({ preventScroll: true });
  tableOf(listPosition.traceId).scrollLeft = listPosition.left;
  window.scrollTo(0, listPosition.top);
}

async function loadTraces() {
  // 応答の順序に関係なく、最後に始めた取得だけを表示する。
  const generation = ++lists.history.generation;
  const requestGeneration = identityGeneration;
  lists.history.buttons.clear();
  traceFeedback.textContent = "";
  const loading = createElement("tr");
  const loadingCell = createElement("td", "history-message", "履歴を取得しています…");
  loadingCell.colSpan = 7;
  loading.append(loadingCell);
  traceList.replaceChildren(loading);
  try {
    const response = await fetch("/api/traces", { headers: authenticationHeaders() });
    if (!response.ok) throw new Error(await responseError(response));
    const traces = await response.json();
    if (requestGeneration !== identityGeneration || generation !== lists.history.generation) return;
    renderTraces(Array.isArray(traces) ? traces : []);
    restoreListPosition();
  } catch (error) {
    if (requestGeneration !== identityGeneration || generation !== lists.history.generation) return;
    const row = createElement("tr");
    const cell = createElement("td", "history-message", (error instanceof TypeError ? "通信に失敗しました。再試行してください。" : error.message) || "履歴を取得できませんでした。");
    cell.colSpan = 7;
    row.append(cell);
    traceList.replaceChildren(row);
  }
}

const batchStatuses = { completed: "完了", running: "実行中", failed: "途中で失敗" };

function sourceLabel(source) {
  return { prius: "PRIUS 取扱書", hokan: "保安基準", corpus: "企業サンプル" }[source] || source;
}

function searchModeLabel(mode) {
  return { exact: "全件比較（exact）", hnsw: "近似検索（HNSW）" }[mode] || "不明";
}

function renderBatchOptions(batches) {
  dashboardBatch.replaceChildren(...batches.map((batch) => {
    const parts = [formatTraceTime(batch.started_at), sourceLabel(batch.source), batch.search_mode, `${batch.cases} 件`];
    if (batch.status !== "completed") parts.push(batchStatuses[batch.status] || batch.status);
    const option = createElement("option", "", parts.filter(Boolean).join("・"));
    option.value = batch.run_id;
    return option;
  }));
}

function metricCard(label, value, notes) {
  const card = createElement("article", "metric-card");
  card.append(createElement("h3", "", label), createElement("strong", "", value),
    ...notes.map((note) => createElement("p", "", note)));
  return card;
}

function costSummary(result) {
  const costs = result.known_costs || [];
  const amounts = costs.map((cost) => displayCost(cost.amount, cost.currency)).join("、");
  const unknown = result.unknown_cost_calls;
  if (unknown > 0) {
    // 判明分は合計ではないため、値の欄には出さない。
    return ["不明", amounts ? `判明分 ${amounts}（ほか不明 ${unknown} 件）` : `判明分 なし（不明 ${unknown} 件）`];
  }
  if (costs.length > 1) return ["通貨別", amounts, "通貨が異なるため合算していません。"];
  return [displayCost(result.cost_amount, result.currency),
    result.model_calls === 0 ? "モデル呼び出しはありません。" : `モデル呼び出し ${result.model_calls} 回・料金表による推定`];
}

function costCard(result) {
  const [value, ...notes] = costSummary(result);
  return metricCard("推定費用", value, notes);
}

function outcomeText(outcomes) {
  const parts = [`成功 ${outcomes.success}`, `回答見送り ${outcomes.refusal}`];
  if (outcomes.permission_denied > 0) parts.push(`権限拒否 ${outcomes.permission_denied}`);
  return [...parts, `システムエラー ${outcomes.system_error}`].join("・");
}

function reasonLabel(reason) {
  const labels = {
    insufficient_evidence: "根拠不足", empty_retrieval: "検索結果なし", model_timeout: "モデルの応答待ち時間超過",
    permission_denied: "権限なし", external_service_error: "外部サービスのエラー", parse_failure: "文書の解析失敗",
    stage_error: "処理中のエラー", unhandled_exception: "想定外のエラー",
  };
  if (!reason) return "理由の記録なし";
  return labels[reason] ? `${labels[reason]}（${reason}）` : reason;
}

function renderDashboard(result) {
  const { batch, latency, outcomes } = result;
  const cards = createElement("div", "metric-grid");
  cards.append(
    metricCard("リクエスト数", `${result.requests} 件`, [
      outcomeText(outcomes)]),
    metricCard("正常拒否率", result.refusal_rate == null ? "—" : `${(result.refusal_rate * 100).toFixed(1)}%`, [
      `根拠不足で回答を見送った割合（${outcomes.refusal} / ${result.requests} 件）`,
      "拒否の正しさは評価していません。"]),
    metricCard("P95 応答時間", latency.p95_ms == null ? "—" : formatDuration(latency.p95_ms), [
      latency.p95_ms == null ? `${latency.minimum_samples} 件未満のため表示しません（${latency.samples} 件）`
        : `${latency.samples} 件の処理時間（最近順位法）`]),
    costCard(result),
  );

  const fields = createElement("dl", "trace-metrics");
  addTraceField(fields, "データの出所", `${sourceLabel(batch.source)}（${batch.dataset}）`);
  addTraceField(fields, "集計期間（JST）", result.period
    ? `${formatTraceTime(result.period.start)} 〜 ${formatTraceTime(result.period.end)}` : "—");
  addTraceField(fields, "バッチの状態", batchStatuses[batch.status] || batch.status);
  addTraceField(fields, "実行方式", batch.run_mode === "offline" ? "オフライン（外部モデルなし）" : "実モデル");
  addTraceField(fields, "検索方式", searchModeLabel(batch.search_mode));
  addTokenSummary(fields, result);
  addTraceField(fields, "コード版", batch.code_version);
  addTraceField(fields, "評価バッチ", batch.run_id);

  return [cards, fields, casesSection(batch.run_id, result.cases)];
}

// 詳細の行をまとめた折りたたみ。戻った時は、開いていたものを開き直す。
function collapsibleGroup(title, notes, table) {
  const group = createElement("details", "dashboard-group");
  const summary = createElement("summary", "dashboard-group-heading");
  summary.append(createElement("strong", "", title), ...notes.map((note) => createElement("span", "", note)));
  group.append(summary, table);
  dashboardGroups.push(group);
  return group;
}

function revealGroups(position) {
  for (const index of position.open || []) if (dashboardGroups[index]) dashboardGroups[index].open = true;
}

function groupSection(title, groups, emptyText, description) {
  const section = createElement("section", "dashboard-recent");
  section.append(createElement("h3", "", title));
  if (description) section.append(createElement("p", "history-description", description));
  section.append(...(groups.length ? groups : [createElement("p", "empty-state", emptyText)]));
  return section;
}

function renderUsage(result) {
  const { batch } = result;
  const fields = createElement("dl", "trace-metrics");
  addTraceField(fields, "モデル呼び出し", callText(result));
  addUsageSummary(fields, result);
  addTraceField(fields, "データの出所", `${sourceLabel(batch.source)}（${batch.dataset}）`);
  addTraceField(fields, "評価バッチ", batch.run_id);
  revealItem = revealGroups;
  const emptyText = batch.run_mode === "offline"
    ? "このバッチはモデルを呼び出していません。オフライン評価はローカルのハッシュ Embedding と根拠の提示だけで回答するため、Token と費用は 0 です。"
    : "このバッチにモデル呼び出しの記録はありません。";
  const groups = result.groups.map((group) => {
    const tokens = hasOnlyTokenlessCalls(group) ? "Token 対象外" : group.unknown_token_calls > 0
      ? `Token 判明分 ${group.known_token_calls > 0 ? group.known_total_tokens : "なし"}（不明 ${group.unknown_token_calls} 件）`
      : `Token ${group.total_tokens}`;
    const [cost, note] = costSummary(group);
    return collapsibleGroup(`${group.date.replaceAll("-", "/")}・${group.model || "モデル名不明"}`,
      [group.provider || "提供元不明", callText(group), tokens, `費用 ${group.unknown_cost_calls > 0 || group.known_costs.length > 1 ? note : cost}`],
      callsTable(batch.run_id, group.calls));
  });
  return [fields, groupSection("日付（JST）・モデル別", groups, emptyText)];
}

function callText(result) {
  return `${result.model_calls} 回${result.retries > 0 ? `（うち再試行 ${result.retries} 回）` : ""}`;
}

function callsTable(batchId, calls) {
  const { wrap, body } = dataTable([
    "問題番号", "処理", "試行", "結果", "用量の種類", "入力 Token", "出力 Token", "合計 Token", "課金量", "費用", "価格バージョン", "開始時刻（JST）"]);
  for (const call of calls) {
    const row = createElement("tr");
    const cell = createElement("td");
    // 同じ問題の再試行を区別するため、行は Span で特定する。
    cell.append(detailButton(lists.usage, call.span_id, call.case_id,
      `問題 ${call.case_id}（${call.repetition} 回目）の${stageLabel(call.operation, "model_call")}の実行記録を開く`,
      `#usage/${batchId}/${call.trace_id}`));
    const outcome = createElement("td", "trace-result-cell");
    outcome.append(traceStatus(call.status));
    if (call.reason) outcome.append(createElement("small", "trace-reason", reasonLabel(call.reason)));
    row.append(cell, ...[stageLabel(call.operation, "model_call"), call.retry_index > 0 ? `再試行 ${call.retry_index}` : "初回"].map(
      (text) => createElement("td", "", text)), outcome, ...[
      { actual: "実測", estimated: "推定" }[call.usage_kind] || "不明",
      ...[call.input_tokens, call.output_tokens, call.total_tokens].map(
        (count) => displayValue(count, tokenFallback(call))),
      `${call.billed_units == null ? "不明" : formatDecimal(call.billed_units)}（単位：${displayValue(call.billing_unit)}）`,
      displayCost(call.cost_amount, call.currency), displayValue(call.price_version), formatTraceTime(call.started_at),
    ].map((text) => createElement("td", "", text)));
    body.append(row);
  }
  return wrap;
}

function renderErrors(result) {
  const { batch, outcomes } = result;
  const cards = createElement("div", "metric-grid");
  const share = (count) => result.requests ? `全 ${result.requests} 件の ${(count / result.requests * 100).toFixed(1)}%` : "対象なし";
  cards.append(
    metricCard("システムエラー", `${outcomes.system_error} 件`, [share(outcomes.system_error)]),
    metricCard("権限拒否", `${outcomes.permission_denied} 件`, [share(outcomes.permission_denied)]),
    metricCard("正常拒否", `${outcomes.refusal} 件`, [share(outcomes.refusal), "根拠不足で回答を見送ったもので、エラーではありません。"]),
    metricCard("成功", `${outcomes.success} 件`, [share(outcomes.success), "再試行で回復したリクエストを含みます。"]),
  );
  revealItem = revealGroups;
  const statuses = { system_error: "システムエラー", permission_denied: "権限拒否", refusal: "回答見送り" };
  const table = (prefix, cases) => {
    const { wrap, body } = casesTable();
    body.append(...cases.map((item) => caseRow(lists.errors, `${prefix}-${item.trace_id}`, batch.run_id, item)));
    return wrap;
  };
  const groups = result.groups.map((group, index) => collapsibleGroup(
    `${statuses[group.status] || group.status}：${reasonLabel(group.reason)}`, [`${group.cases.length} 件`],
    table(`outcome${index}`, group.cases)));
  const stages = result.stage_reasons.map((item, index) => collapsibleGroup(
    `${stageLabel(item.stage, item.kind)}：${reasonLabel(item.reason)}`,
    [`${item.occurrences} 回・対象 ${item.cases.length} 件`, `最終結果：${outcomeText(item.outcomes)}`],
    table(`stage${index}`, item.cases)));
  return [cards,
    groupSection("最終結果の理由", groups, "回答見送り・権限拒否・システムエラーはありません。",
      "一つのリクエストは、最終結果で一度だけ数えます。"),
    groupSection("途中のステージで記録された理由", stages, "最終結果と異なる理由の記録はありません。",
      "上の件数には加えていません。再試行で回復したものや、検索結果がなく回答を見送ったものを確認できます。"),
  ];
}

// 最初は最近の分だけを表示し、残りも同じ表からすべて開けるようにする。
function casesSection(batchId, cases) {
  const section = createElement("section", "dashboard-recent");
  const heading = createElement("h3", "", `リクエスト（新しい順に全 ${cases.length} 件）`);
  section.append(heading);
  if (!cases.length) {
    section.append(createElement("p", "empty-state", "このバッチに記録された問題はありません。"));
    return section;
  }
  const { wrap, body } = casesTable();
  const append = (items) => body.append(...items.map((item) => caseRow(lists.dashboard, item.trace_id, batchId, item)));
  append(cases.slice(0, recentCases));
  section.append(wrap);
  if (cases.length > recentCases) {
    const rest = cases.slice(recentCases);
    const complete = heading.textContent;
    heading.textContent = `最近のリクエスト（新しい順に ${recentCases} / ${cases.length} 件）`;
    const more = createElement("button", "dashboard-more", `残り ${rest.length} 件を表示`);
    more.type = "button";
    const showAll = () => {
      if (more.hidden) return;
      append(rest);
      more.hidden = true;
      heading.textContent = complete;
    };
    revealItem = (position) => {
      if (!lists.dashboard.buttons.has(position.traceId)) showAll();
    };
    more.addEventListener("click", () => {
      showAll();
      lists.dashboard.buttons.get(rest[0].trace_id).focus({ preventScroll: true });
    });
    section.append(more);
  }
  return section;
}

function casesTable() {
  return dataTable(["問題番号", "繰り返し", "開始時刻（JST）", "処理時間", "結果"]);
}

function dataTable(columns) {
  const wrap = createElement("div", "history-table-wrap");
  const table = createElement("table", "history-table");
  const head = createElement("thead");
  const headings = createElement("tr");
  for (const text of columns) {
    const heading = createElement("th", "", text);
    heading.scope = "col";
    headings.append(heading);
  }
  head.append(headings);
  const body = createElement("tbody");
  table.append(head, body);
  wrap.append(table);
  dashboardTable = wrap;
  return { wrap, body };
}

function caseRow(list, key, batchId, item) {
  const row = createElement("tr");
  const cell = createElement("td");
  cell.append(detailButton(list, key, item.case_id,
    `問題 ${item.case_id}（${item.repetition} 回目）の実行記録を開く`, `${list.hash}/${batchId}/${item.trace_id}`));
  const outcome = createElement("td", "trace-result-cell");
  outcome.append(traceStatus(item.status));
  if (item.reason) outcome.append(createElement("small", "trace-reason", item.reason));
  row.append(cell, createElement("td", "", `${item.repetition} 回目`),
    createElement("td", "", formatTraceTime(item.started_at)), createElement("td", "", formatDuration(item.duration_ms)), outcome);
  return row;
}

// タブは表示中のバッチを引き継ぐ。
function updateTabs(batchId) {
  for (const page of boardPages) {
    page.tab.href = page.hash + (batchId && `/${batchId}`);
    page.tab.setAttribute("aria-current", page === currentList ? "page" : "false");
  }
}

async function loadBoard(list) {
  const generation = ++boardGeneration;
  const requestGeneration = identityGeneration;
  const isStale = () => requestGeneration !== identityGeneration || generation !== boardGeneration;
  const requested = list.batchId;
  const message = (text) => dashboardContent.replaceChildren(createElement("p", "empty-state", text));
  const get = async (url) => {
    const response = await fetch(url, { headers: authenticationHeaders() });
    if (!response.ok) throw new Error(await responseError(response));
    return response.json();
  };
  // 三つのページは同じ領域を使うため、他のページの行も残っていない。
  for (const page of boardPages) {
    page.buttons.clear();
    page.shownBatchId = "";
  }
  list.loadedBatchId = requested;
  revealItem = null;
  dashboardTable = null;
  dashboardGroups = [];
  document.querySelector("#dashboard-title").textContent = list.title;
  document.querySelector("#dashboard-description").textContent = list.description;
  updateTabs(requested);
  dashboardFeedback.textContent = "";
  message("評価バッチを取得しています…");
  try {
    const { configured, batches, unreadable } = await get("/api/dashboard/batches");
    if (isStale()) return;
    renderBatchOptions(batches);
    if (unreadable > 0) dashboardFeedback.textContent = `記録が壊れていて読み込めないバッチが ${unreadable} 件あります。`;
    if (!configured) return message("評価 DB が設定されていません。サーバーの環境変数 EVALUATION_TRACE_DB を指定してください。");
    if (!batches.length) return message("評価バッチはまだありません。評価コマンドに --trace-db を付けて実行すると記録されます。");
    const selected = requested || (batches.find((batch) => batch.status === "completed") || batches[0]).run_id;
    dashboardBatch.value = selected;
    updateTabs(selected);
    const result = await get(`/api/dashboard/batches/${encodeURIComponent(selected)}${list.path}`);
    if (isStale()) return;
    const parts = list.render(result);
    const { status, run_id: shownBatchId } = result.batch;
    if (status !== "completed") {
      parts.unshift(createElement("p", "dashboard-notice",
        `このバッチは${{ running: "実行中です", failed: "途中で失敗しました" }[status] || `${status} の状態です`}。記録済みの分だけを集計しています。`));
    }
    dashboardContent.replaceChildren(...parts);
    list.shownBatchId = shownBatchId;
    restoreListPosition();
  } catch (error) {
    if (isStale()) return;
    message(error instanceof TypeError ? "通信に失敗しました。再試行してください。" : error.message);
  }
}

async function responseError(response) {
  try {
    const body = await response.json();
    if (typeof body.detail === "string") {
      const messages = {
        "Trace administration permission is required.": "リクエスト履歴と評価記録の閲覧には ADMIN 権限が必要です。",
        "Evaluation records are unavailable.": "評価記録を読み込めません。サーバーの設定と記録の整合性を確認してください。",
        "Evaluation batch not found.": "指定された評価バッチが見つかりません。",
        "Trace not found.": "指定されたリクエストが見つかりません。",
        "Document administration permission is required.": "文書管理にはADMIN権限が必要です。",
        "The document could not be parsed into indexable content.": "検索可能な内容を文書から抽出できませんでした。",
        "Document processing failed.": "文書の処理に失敗しました。",
        "Only .pdf and .xlsx files are supported.": "PDFとXLSXのみ対応しています。",
        "The document exceeds the 10 MB upload limit.": "文書サイズは10 MB以下にしてください。",
        "The uploaded document is empty.": "アップロードした文書が空です。",
        "Leave balance not found.": "有給休暇の残日数情報が見つかりません。",
        "RAG provider is unavailable or its index needs reindexing.": "回答サービスを利用できません。設定と索引を確認してください。",
        "画像を閲覧する権限がありません。": "画像を閲覧する権限がありません。",
        "画像が見つかりません。": "画像が見つかりません。",
      };
      return messages[body.detail] || `リクエストに失敗しました（HTTP ${response.status}）`;
    }
    if (Array.isArray(body.detail)) return "入力内容とユーザー設定を確認してください。";
  } catch (_error) {
    // The fallback below is intentionally safe and does not expose response internals.
  }
  return `リクエストに失敗しました（HTTP ${response.status}）`;
}

chatForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const message = messageInput.value.trim();
  if (!message) return;
  const requestGeneration = identityGeneration;

  addMessage("user", message);
  messageInput.value = "";
  sendButton.disabled = true;
  const loading = addMessage("assistant", "権限を確認し、資料を検索しています…", {
    loading: true,
  });

  const contentType = document.querySelector("#content-type").value;
  const sheet = document.querySelector("#sheet-filter").value.trim();
  const retrievalFilter = {};
  if (contentType) retrievalFilter.content_types = [contentType];
  if (sheet) retrievalFilter.sheets = [sheet];

  const requestBody = { message };
  if (Object.keys(retrievalFilter).length > 0) {
    requestBody.retrieval_filter = retrievalFilter;
  }

  try {
    const response = await fetch("/api/chat", {
      method: "POST",
      headers: {
        ...authenticationHeaders(),
        "Content-Type": "application/json",
      },
      body: JSON.stringify(requestBody),
    });
    if (!response.ok) throw new Error(await responseError(response));

    const result = await response.json();
    if (requestGeneration !== identityGeneration) return;
    loading.remove();
    const answer = addMessage("assistant", result.answer, result);
    addSources(answer, result.sources);
  } catch (error) {
    loading.remove();
    if (requestGeneration !== identityGeneration) return;
    addMessage("assistant", (error instanceof TypeError ? "通信に失敗しました。再試行してください。" : error.message) || "照会を完了できませんでした。", { error: true });
  } finally {
    sendButton.disabled = false;
    messageInput.focus();
  }
});

for (const button of document.querySelectorAll("[data-prompt]")) {
  button.addEventListener("click", () => {
    messageInput.value = button.dataset.prompt;
    messageInput.focus();
  });
}

fileInput.addEventListener("change", () => {
  const file = fileInput.files[0];
  if (!file) return;
  fileLabel.textContent = file.name;

  const stem = file.name.replace(/\.[^.]+$/, "");
  const normalized = stem.replace(/[^a-zA-Z0-9_-]+/g, "-").toUpperCase();
  const timestamp = new Date().toISOString().replace(/[-:TZ.]/g, "").slice(0, 14);
  document.querySelector("#document-id").value ||= normalized || "DOCUMENT";
  document.querySelector("#document-version-id").value ||=
    `${normalized || "DOCUMENT"}-${timestamp}`;
  document.querySelector("#document-title").value ||= stem;
});

uploadForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  uploadButton.disabled = true;
  uploadFeedback.className = "form-feedback";
  uploadFeedback.textContent = "原本を保存し、文書を解析して索引を作成しています…";

  try {
    const response = await fetch("/api/admin/documents", {
      method: "POST",
      headers: authenticationHeaders(),
      body: new FormData(uploadForm),
    });
    if (!response.ok) throw new Error(await responseError(response));

    const result = await response.json();
    uploadFeedback.classList.add("success");
    uploadFeedback.textContent =
      `処理完了：${({ active: "有効", failed: "失敗", processing: "処理中", inactive: "無効" })[result.status] || "完了"}、${result.chunk_count} Chunkを作成しました。`;
    await loadDocumentStatuses();
  } catch (error) {
    uploadFeedback.classList.add("error");
    uploadFeedback.textContent = (error instanceof TypeError ? "通信に失敗しました。再試行してください。" : error.message) || "文書の処理に失敗しました。";
  } finally {
    uploadButton.disabled = false;
  }
});

function renderStatuses(statuses) {
  statusList.replaceChildren();
  if (statuses.length === 0) {
    statusList.append(createElement("p", "empty-state", "文書バージョンの記録はありません。"));
    return;
  }

  for (const item of statuses) {
    const card = createElement("article", "document-status");
    const title = createElement("strong", "", item.title);
    const meta = createElement(
      "small",
      "",
      `${item.document_version_id} · ${item.version_label}`,
    );
    const knownStatus = ["active", "failed", "processing", "inactive"].includes(
      item.status,
    )
      ? item.status
      : "inactive";
    const status = createElement("span", `status-pill ${knownStatus}`, ({ active: "有効", failed: "失敗", processing: "処理中", inactive: "無効" })[knownStatus]);
    card.append(title, meta, status);
    statusList.append(card);
  }
}

async function loadDocumentStatuses() {
  const requestGeneration = identityGeneration;
  statusList.replaceChildren(
    createElement("p", "empty-state", "状態を取得しています…"),
  );
  try {
    const response = await fetch("/api/admin/documents", {
      headers: authenticationHeaders(),
    });
    if (!response.ok) throw new Error(await responseError(response));
    const statuses = await response.json();
    if (requestGeneration !== identityGeneration) return;
    renderStatuses(statuses);
  } catch (error) {
    if (requestGeneration !== identityGeneration) return;
    statusList.replaceChildren(
      createElement(
        "p",
        "empty-state",
        (error instanceof TypeError ? "通信に失敗しました。再試行してください。" : error.message) || "文書の状態を取得できませんでした。",
      ),
    );
  }
}

document
  .querySelector("#refresh-status")
  .addEventListener("click", loadDocumentStatuses);
backButton.addEventListener("click", () => {
  // 一覧から開いた詳細は履歴を戻る。直接開いた詳細には戻り先がないため置き換える。
  if (window.history.state?.listPosition) return window.history.back();
  window.history.replaceState(null, "", currentList.hash + (currentList.batchId && `/${currentList.batchId}`));
  return updatePageView();
});

for (const selector of ["#refresh-traces", "#refresh-dashboard"]) {
  document.querySelector(selector).addEventListener("click", () => {
    // ボタンへのフォーカス移動は、一覧の表示を求める操作の一部とみなす。
    focusMoved = false;
    return currentList.load();
  });
}
dashboardBatch.addEventListener("change", () => {
  window.history.pushState(null, "", `${currentList.hash}/${dashboardBatch.value}`);
  return updatePageView();
});
window.addEventListener("focusout", ({ target }) => {
  // ページ内でフォーカスを外した場合だけ、同じ入力欄の再選択を新しい操作として扱う。
  if (target === focusedElement && document.hasFocus()) focusedElement = null;
});
window.addEventListener("focusin", ({ target }) => {
  // ウィンドウを切り替えて戻ると、同じ要素に focusin が再発火する。これは利用者の移動ではない。
  if (target !== focusedElement) focusMoved = true;
  focusedElement = target;
});
window.addEventListener("keydown", (event) => {
  // 次の要素がなくページの外へ移る場合、focusin は発火しない。
  if (event.key === "Tab" && !event.altKey && !event.ctrlKey && !event.metaKey) focusMoved = true;
});

function pageRoute(hash) {
  const history = hash.match(/^#request-history(?:\/([\w-]+))?$/);
  if (history) return { list: lists.history, batchId: "", traceId: history[1] };
  const board = hash.match(/^#(dashboard|usage|errors)(?:\/([\w-]+)(?:\/([\w-]+))?)?$/);
  if (board) return { list: lists[board[1]], batchId: board[2] || "", traceId: board[3] };
  return null;
}

function updatePageView() {
  const route = pageRoute(window.location?.hash || "");
  const list = route?.list;
  chatView.hidden = Boolean(route);
  // 一覧の位置は自分で復元する。
  if (window.history) window.history.scrollRestoration = chatView.hidden ? "manual" : "auto";
  if (list && list !== currentList) {
    // 別の一覧の位置を持ち込まない。
    listPosition = null;
    restorePending = false;
  }
  const returning = !detailView.hidden && list === currentList;
  if (list) {
    currentList = list;
    list.batchId = route.batchId;
  }
  if (route?.traceId) {
    const { traceId } = route;
    restorePending = false;
    const saved = window.history.state?.listPosition;
    // 読み込み中の一覧には位置がないため、保存済みの値を使う。
    // 別のバッチの一覧が見えている場合も、その位置で上書きしない。
    const listReady = !list.view.hidden && list.buttons.size > 0 && list.shownBatchId === route.batchId;
    listPosition = listReady ? currentListPosition(saved?.traceId || traceId) : saved || null;
    if (listReady && saved) window.history.replaceState({ listPosition }, "");
    return openTraceDetail(traceId);
  }
  closeTraceDetail();
  for (const { view } of Object.values(lists)) view.hidden = view !== list?.view;
  focusMoved = false;
  if (!list) return;
  // 残っている一覧が別のバッチなら、取得し直す。
  if (list.loadedBatchId !== list.batchId) list.buttons.clear();
  // 読み込み中に位置が残ると、差し替えた内容の途中が表示される。
  if (!returning && boardPages.includes(list)) window.scrollTo(0, 0);
  return returning ? returnToList() : list.load();
}

window.addEventListener("hashchange", updatePageView);

loadDocumentStatuses();
updatePageView();
