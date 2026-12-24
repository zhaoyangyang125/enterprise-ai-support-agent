/* 参照元サイドバー。開くたびにサーバーが権限を再確認し、根拠の原文を返す。 / Opens evidence after a fresh authorization. */
(function (root) {
  const NARROW = "(max-width: 980px)";
  const MESSAGES = {
    401: "ユーザー設定を確認してください。",
    403: "この参照元を閲覧する権限がないか、文書の版が無効になっています。",
    404: "参照元が更新または削除されたため、原文を表示できません。もう一度質問してください。",
    422: "ユーザー設定を確認してください。",
  };
  const FAILED = "参照元を読み込めませんでした。通信状態を確認して再試行してください。";

  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    // textContent のみを使い、原文やモデルの文字を HTML として解釈しない。
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function createCitationSidebar() {
    const panel = document.querySelector("#citation-panel");
    const title = document.querySelector("#citation-title");
    const status = document.querySelector("#citation-status");
    const retry = document.querySelector("#citation-retry");
    const content = document.querySelector("#citation-content");
    const narrow = root.matchMedia(NARROW);
    // 開き直しや身份変更のたびに増やし、遅れて届いた応答を捨てる。
    let generation = 0;
    let controller = null;
    let disposeImage = null;
    let current = null;

    function clear() {
      generation += 1;
      controller?.abort();
      controller = null;
      disposeImage?.();
      disposeImage = null;
      content.replaceChildren();
      status.textContent = "";
      retry.hidden = true;
    }

    function show() {
      // 狭い画面では全幅で覆うため、背後を操作できないモーダルにする。
      if (narrow.matches) panel.showModal();
      else panel.show();
      title.focus();
    }

    function close({ restoreFocus = true } = {}) {
      const opener = current?.opener;
      clear();
      current = null;
      if (!panel.open) return;
      panel.close();
      if (restoreFocus && opener?.isConnected) opener.focus();
    }

    function render(detail) {
      const facts = element("dl", "citation-facts");
      const rows = [
        ["文書名", detail.source_name],
        ["版", detail.document_version_id],
        ["ページ", detail.page],
        ["シート", detail.sheet],
        ["セル", detail.cell_range],
        ["行", detail.cell_range ? null : detail.rows],
        ["節", detail.section],
        ["改正", detail.revised_at],
      ];
      for (const [label, value] of rows) {
        if (value === null || value === undefined || value === "") continue;
        facts.append(element("dt", "", label), element("dd", "", String(value)));
      }
      const count = detail.passages.length;
      const passages = detail.passages.map((text, index) => {
        const figure = element("figure", "citation-passage");
        if (count > 1) figure.append(element("figcaption", "", `${index + 1} / ${count}`));
        figure.append(element("blockquote", "", text));
        return figure;
      });
      content.replaceChildren(
        facts,
        element("h3", "", count > 1 ? `根拠の原文（${count} 件）` : "根拠の原文"),
        ...passages,
      );
      if (detail.modality === "image") {
        content.append(element("p", "citation-note", "この原文は画像から読み取ったものです。画像と照合してください。"));
      }
      disposeImage = root.attachImageEvidence(content, detail, current.getHeaders) || null;
    }

    async function load() {
      clear();
      const requested = generation;
      const { citationId, getHeaders } = current;
      controller = new AbortController();
      status.textContent = "権限を確認し、参照元を読み込んでいます…";
      let failure = FAILED;
      try {
        const response = await root.fetch("/api/citations", {
          method: "POST",
          headers: { ...getHeaders(), "Content-Type": "application/json" },
          body: JSON.stringify({ citation_id: citationId }),
          signal: controller.signal, cache: "no-store", redirect: "error",
        });
        if (requested !== generation) return;
        if (response.ok) {
          const detail = await response.json();
          if (requested !== generation) return;
          render(detail);
          status.textContent = "";
          return;
        }
        failure = MESSAGES[response.status] || FAILED;
      } catch (_error) {
        // 通信や応答形式の失敗。詳細は表示しない。
        if (requested !== generation) return;
      }
      content.replaceChildren();
      status.textContent = failure;
      retry.hidden = failure !== FAILED;
    }

    function open(citationId, number, opener, getHeaders) {
      current = { citationId, opener, getHeaders };
      title.textContent = `参照元 [${number}]`;
      if (panel.open) title.focus();
      else show();
      return load();
    }

    document.querySelector("#citation-close").addEventListener("click", () => close());
    retry.addEventListener("click", () => {
      title.focus();
      return load();
    });
    panel.addEventListener("cancel", (event) => {
      event.preventDefault();
      close();
    });
    root.addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || event.isComposing || !panel.open) return;
      event.preventDefault();
      close();
    });
    narrow.addEventListener("change", () => {
      if (!panel.open) return;
      panel.close();
      show();
    });
    // 身份を変えた入力欄や移動先のページから、フォーカスを奪わない。
    for (const selector of ["#user-id", "#department-id", "#role-ids"]) {
      document.querySelector(selector).addEventListener("input", () => close({ restoreFocus: false }));
    }
    for (const name of ["hashchange", "pagehide"]) {
      root.addEventListener(name, () => close({ restoreFocus: false }));
    }
    return { open, close };
  }

  root.createCitationSidebar = createCitationSidebar;
  if (root.document?.querySelector("#citation-panel")) root.citationSidebar = createCitationSidebar();
})(globalThis);
