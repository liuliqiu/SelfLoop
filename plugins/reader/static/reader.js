// Reader plugin client script: block selection, notes, PDF.js rendering and Q&A.
// Uses only local bundled assets (no CDN, no inline scripts).

const root = document.querySelector("[data-reader-page]");

function apiFetch(path, options) {
  const meta = document.querySelector('meta[name="csrf-token"]');
  const csrf = meta ? meta.getAttribute("content") || "" : "";
  const opts = Object.assign({ method: "POST", headers: {} }, options || {});
  if (opts.method !== "GET") {
    opts.headers["X-CSRF-Token"] = csrf;
  }
  return fetch(path, {
    method: opts.method,
    headers: opts.headers,
    body: opts.body,
    credentials: "same-origin",
  }).then((response) =>
    response.json().catch(() => ({ ok: false, error: "无法解析响应 (" + response.status + ")" }))
  );
}

function readState() {
  const el = document.getElementById("reader-state");
  if (!el) {
    return {};
  }
  try {
    return JSON.parse(el.textContent || "{}");
  } catch (err) {
    return {};
  }
}

if (root) {
  const state = readState();
  const kind = root.getAttribute("data-reader-kind") || "text";
  const docRoot = root.getAttribute("data-reader-root") || "";
  const docPath = root.getAttribute("data-reader-path") || "";
  const versionHash = root.getAttribute("data-reader-version") || "";
  const maxQuestion = Number(root.getAttribute("data-reader-max-question") || 2000);
  const maxQuote = Number(root.getAttribute("data-reader-max-quote") || 2000);

  const blockMeta = new Map();
  for (const block of state.blocks || []) {
    blockMeta.set(block.id, block);
  }

  // ---- tab switching + narrow-screen drawer ----
  const panel = root.querySelector("[data-reader-panel]");
  const panelToggle = root.querySelector("[data-reader-panel-toggle]");
  if (panelToggle && panel) {
    panel.setAttribute("data-collapsed", "true");
    panelToggle.addEventListener("click", () => {
      const collapsed = panel.getAttribute("data-collapsed") === "true";
      panel.setAttribute("data-collapsed", collapsed ? "false" : "true");
    });
  }
  const tabs = Array.from(root.querySelectorAll("[data-reader-tab]"));
  const tabPanels = Array.from(root.querySelectorAll("[data-reader-tab-panel]"));
  tabs.forEach((tab) => {
    tab.addEventListener("click", () => {
      const target = tab.getAttribute("data-reader-tab");
      tabs.forEach((item) => item.classList.toggle("active", item === tab));
      tabPanels.forEach((pane) => {
        pane.hidden = pane.getAttribute("data-reader-tab-panel") !== target;
      });
      if (panel && panel.getAttribute("data-collapsed") === "true") {
        panel.setAttribute("data-collapsed", "false");
      }
    });
  });

  // ---- notes: selection / block selection ----
  const noteBlockInput = root.querySelector("[data-reader-note-block]");
  const notePageInput = root.querySelector("[data-reader-note-page]");
  const noteHeadingInput = root.querySelector("[data-reader-note-heading]");
  const noteQuoteInput = root.querySelector("[data-reader-note-quote]");
  const noteQuotePreview = root.querySelector("[data-reader-note-quote-preview]");
  const noteStatus = root.querySelector("[data-reader-note-status]");
  const selectionHint = root.querySelector("[data-reader-selection-hint]");

  function setSelection(blockId, page, heading, quote) {
    if (noteBlockInput) noteBlockInput.value = blockId || "";
    if (notePageInput) notePageInput.value = page || "";
    if (noteHeadingInput) noteHeadingInput.value = heading || "";
    if (noteQuoteInput) noteQuoteInput.value = (quote || "").slice(0, maxQuote);
    if (noteQuotePreview) noteQuotePreview.textContent = (quote || "").slice(0, 160);
    if (selectionHint) {
      selectionHint.textContent = page
        ? "已选择第 " + page + " 页文字"
        : blockId
          ? "已选择文本块 " + blockId + (heading ? "（" + heading + "）" : "")
          : "在文档中选中文字或点击文本块后记笔记。";
    }
    root.querySelectorAll(".reader-block.is-selected").forEach((el) => el.classList.remove("is-selected"));
    if (blockId) {
      const target = root.querySelector('.reader-block[data-block-id="' + CSS.escape(blockId) + '"]');
      if (target) target.classList.add("is-selected");
    }
    syncQaScope();
  }

  if (kind === "markdown" || kind === "html") {
    root.querySelectorAll(".reader-block").forEach((block) => {
      const choose = () => {
        const id = block.getAttribute("data-block-id") || "";
        const meta = blockMeta.get(id);
        const heading = (meta && meta.heading) || block.getAttribute("data-block-heading") || "";
        const quote = (meta && meta.quote_excerpt) || block.textContent || "";
        setSelection(id, null, heading, quote);
      };
      block.addEventListener("click", choose);
      const selectBtn = block.querySelector("[data-reader-select-block]");
      if (selectBtn) {
        selectBtn.addEventListener("click", (event) => {
          event.stopPropagation();
          choose();
        });
      }
    });
    const docBody = root.querySelector("[data-reader-markdown], [data-reader-html]");
    if (docBody) {
      docBody.addEventListener("mouseup", () => {
        const selection = window.getSelection();
        if (!selection || selection.isCollapsed) return;
        const text = selection.toString().trim();
        if (!text) return;
        const anchorNode = selection.anchorNode;
        const element = anchorNode && anchorNode.nodeType === 1 ? anchorNode : anchorNode && anchorNode.parentElement;
        const block = element ? element.closest(".reader-block") : null;
        if (!block) return;
        const id = block.getAttribute("data-block-id") || "";
        const meta = blockMeta.get(id);
        const heading = (meta && meta.heading) || "";
        setSelection(id, null, heading, text);
      });
    }
  }

  // ---- note form submit ----
  const noteForm = root.querySelector("[data-reader-note-form]");
  if (noteForm) {
    noteForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const noteText = (noteForm.querySelector("[data-reader-note-text]") || {}).value || "";
      const payload = {
        root: docRoot,
        path: docPath,
        version_hash: versionHash,
        block_id: noteBlockInput ? noteBlockInput.value : "",
        page: notePageInput && notePageInput.value ? Number(notePageInput.value) : null,
        heading: noteHeadingInput ? noteHeadingInput.value : "",
        quote: noteQuoteInput ? noteQuoteInput.value : "",
        note: noteText,
      };
      if (!payload.note.trim()) {
        if (noteStatus) noteStatus.textContent = "笔记内容不能为空";
        return;
      }
      if (noteStatus) noteStatus.textContent = "保存中…";
      const data = await apiFetch("/reader/notes", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!data.ok) {
        if (noteStatus) noteStatus.textContent = data.error || "保存失败";
        return;
      }
      if (noteStatus) noteStatus.textContent = "已保存";
      const notesEl = root.querySelector("[data-reader-notes]");
      if (notesEl) {
        const empty = notesEl.querySelector("[data-reader-notes-empty]");
        if (empty) empty.remove();
        notesEl.appendChild(renderNote(data.note));
      }
      noteForm.reset();
      if (noteQuotePreview) noteQuotePreview.textContent = "";
    });
  }

  function renderNote(note) {
    const article = document.createElement("article");
    article.className = "reader-note";
    article.setAttribute("data-note-id", note.id);
    article.setAttribute("data-note-block", note.block_id || "");
    article.setAttribute("data-note-page", note.page || "");
    article.setAttribute("data-note-version", note.version_hash || "");
    const meta = document.createElement("div");
    meta.className = "reader-note-meta muted small";
    meta.textContent =
      (note.page ? "第 " + note.page + " 页" : "") +
      (note.heading ? " · " + note.heading : "") +
      " · " + (note.version_hash || versionHash).slice(0, 12);
    const quote = document.createElement("blockquote");
    quote.className = "reader-note-quote";
    quote.textContent = note.quote || "";
    const body = document.createElement("div");
    body.className = "reader-note-body";
    body.textContent = note.note || "";
    const actions = document.createElement("div");
    actions.className = "row";
    const locate = document.createElement("button");
    locate.type = "button";
    locate.className = "btn small ghost";
    locate.setAttribute("data-reader-note-locate", "");
    locate.textContent = "定位";
    const del = document.createElement("button");
    del.type = "button";
    del.className = "btn small danger ghost";
    del.setAttribute("data-reader-note-delete", "");
    del.textContent = "删除";
    actions.appendChild(locate);
    actions.appendChild(del);
    article.appendChild(meta);
    article.appendChild(quote);
    article.appendChild(body);
    article.appendChild(actions);
    return article;
  }

  root.addEventListener("click", async (event) => {
    const locate = event.target.closest ? event.target.closest("[data-reader-note-locate]") : null;
    if (locate) {
      const card = locate.closest("[data-note-id]");
      if (!card) return;
      const noteBlock = card.getAttribute("data-note-block") || "";
      const notePage = card.getAttribute("data-note-page") || "";
      locateNote(noteBlock, notePage);
      return;
    }
    const del = event.target.closest ? event.target.closest("[data-reader-note-delete]") : null;
    if (del) {
      const card = del.closest("[data-note-id]");
      if (!card) return;
      const id = card.getAttribute("data-note-id") || "";
      const data = await apiFetch("/reader/notes/" + encodeURIComponent(id) + "/delete", {
        method: "POST",
      });
      if (data.ok) {
        card.remove();
      }
      return;
    }
    const cite = event.target.closest ? event.target.closest("[data-reader-citation]") : null;
    if (cite) {
      const citePage = cite.getAttribute("data-cite-page");
      const citeBlock = cite.getAttribute("data-cite-block") || "";
      if (citePage) {
        goToPage(Number(citePage));
      } else if (citeBlock) {
        locateBlock(citeBlock);
      }
      return;
    }
  });

  function highlight(el) {
    if (!el) return;
    el.classList.add("is-highlighted");
    el.scrollIntoView({ behavior: "smooth", block: "center" });
    window.setTimeout(() => el.classList.remove("is-highlighted"), 2600);
  }

  function locateBlock(blockId) {
    if (!blockId) return;
    const el = root.querySelector('.reader-block[data-block-id="' + CSS.escape(blockId) + '"]');
    highlight(el);
  }

  // ---- Q&A scope ----
  const qaScopeKind = root.querySelector("[data-reader-qa-scope-kind]");
  const qaScopeId = root.querySelector("[data-reader-qa-scope-id]");
  const qaPage = root.querySelector("[data-reader-qa-page]");
  const qaScopeText = root.querySelector("[data-reader-qa-scope-text]");
  const qaScopeLabel = root.querySelector("[data-reader-qa-scope-label]");

  function syncQaScope() {
    if (!qaScopeKind) return;
    if (kind === "pdf") {
      const page = Number((notePageInput && notePageInput.value) || currentPage() || 1);
      qaScopeKind.value = "page";
      qaPage.value = String(page);
      qaScopeId.value = String(page);
      qaScopeText.value = (currentPageText() || "").slice(0, 6000);
      if (qaScopeLabel) {
        qaScopeLabel.textContent = "提问范围：第 " + page + " 页（" + (qaScopeText.value ? "当前页文本" : "尚无文本") + "）";
      }
      return;
    }
    const blockId = noteBlockInput ? noteBlockInput.value : "";
    const meta = blockMeta.get(blockId);
    qaScopeKind.value = noteQuoteInput && noteQuoteInput.value ? "selection" : "block";
    qaScopeId.value = blockId;
    qaPage.value = "";
    qaScopeText.value = (meta && meta.quote_excerpt) || (noteQuoteInput ? noteQuoteInput.value : "");
    if (qaScopeLabel) {
      qaScopeLabel.textContent = blockId
        ? "提问范围：" + (meta && meta.heading ? meta.heading + " / " : "") + "块 " + blockId
        : "提问范围：请先选择文本块或选区";
    }
  }

  const qaForm = root.querySelector("[data-reader-qa-form]");
  const qaStatus = root.querySelector("[data-reader-qa-status]");
  const qaMessages = root.querySelector("[data-reader-qa-messages]");
  if (qaForm) {
    qaForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const questionEl = qaForm.querySelector("[data-reader-qa-question]");
      const question = (questionEl && questionEl.value ? questionEl.value : "").trim();
      if (!question) return;
      if (question.length > maxQuestion) {
        if (qaStatus) qaStatus.textContent = "问题过长";
        return;
      }
      syncQaScope();
      if (kind === "pdf") {
        const page = currentPage();
        const pageText = currentPageText();
        if (qaPage) qaPage.value = String(page);
        if (qaScopeId) qaScopeId.value = String(page);
        if (qaScopeText) qaScopeText.value = (pageText || "").slice(0, 6000);
      }
      if (!qaScopeId || !qaScopeId.value || (kind !== "pdf" && !qaScopeText.value)) {
        if (qaStatus) qaStatus.textContent = "请先选择要提问的选区、当前页或章节";
        return;
      }
      if (qaStatus) qaStatus.textContent = "思考中…";
      const data = await apiFetch("/reader/qa", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          root: docRoot,
          path: docPath,
          version_hash: versionHash,
          question: question,
          scope_kind: qaScopeKind ? qaScopeKind.value : "block",
          scope_id: qaScopeId ? qaScopeId.value : "",
          page: qaPage && qaPage.value ? Number(qaPage.value) : null,
          scope_text: qaScopeText ? qaScopeText.value : "",
        }),
      });
      if (!data.ok) {
        if (qaStatus) qaStatus.textContent = data.error || "AI 不可用";
        return;
      }
      if (qaStatus) qaStatus.textContent = "";
      if (qaMessages) qaMessages.appendChild(renderQaMessage(question, data.answer, data.citations || []));
      qaForm.reset();
    });
  }

  function renderQaMessage(question, answer, citations) {
    const article = document.createElement("article");
    article.className = "reader-qa-message";
    article.setAttribute("data-reader-qa-message", "");
    const q = document.createElement("div");
    q.className = "strong";
    q.textContent = "问：" + question;
    const a = document.createElement("div");
    a.className = "reader-qa-answer";
    a.textContent = answer;
    const cites = document.createElement("div");
    cites.className = "reader-qa-citations";
    (citations || []).forEach((cite) => {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "btn small ghost";
      button.setAttribute("data-reader-citation", "");
      if (cite.page) button.setAttribute("data-cite-page", String(cite.page));
      if (cite.block_id) button.setAttribute("data-cite-block", String(cite.block_id));
      button.textContent = cite.page ? "第 " + cite.page + " 页" : "块 " + cite.block_id;
      cites.appendChild(button);
    });
    const saveRow = document.createElement("div");
    saveRow.className = "reader-qa-citation-save";
    const saveBtn = document.createElement("button");
    saveBtn.type = "button";
    saveBtn.className = "btn small ghost";
    saveBtn.setAttribute("data-reader-save-answer", "");
    saveBtn.textContent = "保存为笔记";
    saveRow.appendChild(saveBtn);
    article.appendChild(q);
    article.appendChild(a);
    article.appendChild(cites);
    article.appendChild(saveRow);
    return article;
  }

  // Explicit user action only: answers are never auto-saved as notes.
  root.addEventListener("click", async (event) => {
    const save = event.target.closest ? event.target.closest("[data-reader-save-answer]") : null;
    if (!save) return;
    const article = save.closest("[data-reader-qa-message]");
    if (!article) return;
    const answer = (article.querySelector(".reader-qa-answer") || {}).textContent || "";
    const firstCite = (article.querySelector("[data-reader-citation]") || {});
    const citeBlock = firstCite.getAttribute ? firstCite.getAttribute("data-cite-block") || "" : "";
    const citePage = firstCite.getAttribute ? firstCite.getAttribute("data-cite-page") || "" : "";
    const payload = {
      root: docRoot,
      path: docPath,
      version_hash: versionHash,
      block_id: citeBlock,
      page: citePage ? Number(citePage) : null,
      heading: "",
      quote: (qaScopeText ? qaScopeText.value : "").slice(0, maxQuote),
      note: answer,
    };
    const data = await apiFetch("/reader/notes", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (data.ok) {
      save.textContent = "已保存为笔记";
      save.disabled = true;
    } else {
      save.textContent = data.error || "保存失败";
    }
  });

  // ---- PDF.js local rendering ----
  let pdfPageNumber = 1;
  let pdfPageCount = 0;
  let pdfZoom = 1.0;
  let pdfDocument = null;
  let pdfTextContent = "";

  function currentPage() {
    return pdfPageNumber;
  }

  function currentPageText() {
    return pdfTextContent;
  }

  function goToPage(page) {
    if (kind !== "pdf" || !pdfDocument) return;
    const clamped = Math.max(1, Math.min(pdfPageCount || 1, Number(page) || 1));
    pdfPageNumber = clamped;
    renderPdfPage();
  }

  function locateNote(noteBlock, notePage) {
    if (kind === "pdf") {
      if (notePage) goToPage(Number(notePage));
      return;
    }
    locateBlock(noteBlock);
  }

  async function initPdf() {
    const stage = root.querySelector("[data-reader-pdf]");
    if (!stage) return;
    const pdfUrl = stage.getAttribute("data-reader-pdf-url");
    const workerUrl = stage.getAttribute("data-reader-pdf-worker");
    const mount = stage.querySelector("[data-reader-pdf-mount]");
    const statusEl = stage.querySelector("[data-reader-pdf-status]");
    const setStatus = (text) => {
      if (statusEl) statusEl.textContent = text || "";
    };
    try {
      const pdfjs = await import("/reader/static/pdfjs/pdf.min.mjs");
      pdfjs.GlobalWorkerOptions.workerSrc = workerUrl;
      const loadingTask = pdfjs.getDocument({
        url: pdfUrl,
        cMapUrl: "/reader/static/pdfjs/cmaps/",
        cMapPacked: true,
        standardFontDataUrl: "/reader/static/pdfjs/standard_fonts/",
      });
      pdfDocument = await loadingTask.promise;
      pdfPageCount = pdfDocument.numPages;
      const countEl = root.querySelector("[data-reader-pagecount]");
      if (countEl) countEl.textContent = String(pdfPageCount);
      const pageInput = root.querySelector("[data-reader-pageno-input]");
      if (pageInput) pageInput.max = String(pdfPageCount);
      await renderPdfPage();
      setStatus("");
    } catch (err) {
      setStatus("PDF 渲染失败：" + (err && err.message ? err.message : err));
    }
  }

  async function renderPdfPage() {
    if (!pdfDocument) return;
    const stage = root.querySelector("[data-reader-pdf]");
    const mount = stage.querySelector("[data-reader-pdf-mount]");
    const pageInput = root.querySelector("[data-reader-pageno-input]");
    const zoomLabel = root.querySelector("[data-reader-zoom-label]");
    if (pageInput) pageInput.value = String(pdfPageNumber);
    if (zoomLabel) zoomLabel.textContent = Math.round(pdfZoom * 100) + "%";
    const page = await pdfDocument.getPage(pdfPageNumber);
    const viewport = page.getViewport({ scale: 1.35 * pdfZoom });
    mount.innerHTML = "";
    const pageEl = document.createElement("div");
    pageEl.className = "reader-pdf-page";
    pageEl.style.width = Math.floor(viewport.width) + "px";
    pageEl.style.height = Math.floor(viewport.height) + "px";
    pageEl.style.setProperty("--scale-factor", String(viewport.scale));
    const canvas = document.createElement("canvas");
    const ratio = window.devicePixelRatio || 1;
    canvas.width = Math.floor(viewport.width * ratio);
    canvas.height = Math.floor(viewport.height * ratio);
    canvas.style.width = Math.floor(viewport.width) + "px";
    canvas.style.height = Math.floor(viewport.height) + "px";
    const ctx = canvas.getContext("2d");
    pageEl.appendChild(canvas);
    mount.appendChild(pageEl);
    await page.render({
      canvasContext: ctx,
      viewport: viewport,
      transform: ratio !== 1 ? [ratio, 0, 0, ratio, 0, 0] : null,
    }).promise;
    const textContent = await page.getTextContent();
    const textLayerDiv = document.createElement("div");
    textLayerDiv.className = "textLayer";
    pageEl.appendChild(textLayerDiv);
    try {
      const pdfjs = await import("/reader/static/pdfjs/pdf.min.mjs");
      if (pdfjs.TextLayer) {
        const textLayer = new pdfjs.TextLayer({
          textContentSource: textContent,
          container: textLayerDiv,
          viewport: viewport,
        });
        await textLayer.render();
      }
    } catch (err) {
      /* text selection layer best-effort */
    }
    pdfTextContent = textContent.items.map((item) => item.str || "").join(" ");
    const pageElhint = root.querySelector("[data-reader-note-page]");
    if (pageElhint) pageElhint.value = String(pdfPageNumber);
    setPdfSelectionHandler(pageEl, textLayerDiv);
    syncQaScope();
  }

  function setPdfSelectionHandler(pageEl, textLayerDiv) {
    const onSelect = () => {
      const selection = window.getSelection();
      if (!selection || selection.isCollapsed) return;
      const text = selection.toString().trim();
      if (!text) return;
      setSelection("", pdfPageNumber, "", text);
    };
    pageEl.addEventListener("mouseup", onSelect);
    textLayerDiv.addEventListener("mouseup", onSelect);
  }

  if (kind === "pdf") {
    const prev = root.querySelector("[data-reader-prev]");
    const next = root.querySelector("[data-reader-next]");
    const zoomIn = root.querySelector("[data-reader-zoom-in]");
    const zoomOut = root.querySelector("[data-reader-zoom-out]");
    const pageInput = root.querySelector("[data-reader-pageno-input]");
    if (prev) prev.addEventListener("click", () => goToPage(pdfPageNumber - 1));
    if (next) next.addEventListener("click", () => goToPage(pdfPageNumber + 1));
    if (pageInput) pageInput.addEventListener("change", () => goToPage(Number(pageInput.value)));
    if (zoomIn) zoomIn.addEventListener("click", () => {
      pdfZoom = Math.min(3.0, pdfZoom + 0.2);
      renderPdfPage();
    });
    if (zoomOut) zoomOut.addEventListener("click", () => {
      pdfZoom = Math.max(0.5, pdfZoom - 0.2);
      renderPdfPage();
    });
    setSelection("", 1, "", "");
    initPdf();
  } else {
    syncQaScope();
  }

  root.addEventListener("click", (event) => {
    if (kind !== "pdf") return;
    const pageEl = event.target.closest ? event.target.closest(".reader-pdf-page") : null;
    if (!pageEl) return;
    const selection = window.getSelection();
    if (selection && !selection.isCollapsed) {
      const text = selection.toString().trim();
      if (text) setSelection("", pdfPageNumber, "", text);
      return;
    }
    setSelection("", pdfPageNumber, "", "");
  });

  // HTML iframe single-click focus: allow selecting text inside a block.
  if (kind === "html") {
    root.querySelectorAll(".reader-html-frame").forEach((frame) => {
      frame.addEventListener("load", () => {
        try {
          const doc = frame.contentDocument;
          if (!doc) return;
          doc.addEventListener("mouseup", () => {
            const selection = doc.getSelection();
            if (!selection || selection.isCollapsed) return;
            const text = selection.toString().trim();
            if (!text) return;
            const blockEl = frame.closest(".reader-block");
            const id = blockEl ? blockEl.getAttribute("data-block-id") || "" : "";
            const meta = blockMeta.get(id);
            setSelection(id, null, (meta && meta.heading) || "", text);
          });
        } catch (err) {
          /* sandboxed iframe without scripts still allows selection in some browsers */
        }
      });
    });
  }
}
