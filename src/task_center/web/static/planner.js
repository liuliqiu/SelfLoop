(function () {
  "use strict";

  const entryDialog = document.getElementById("entry-dialog");
  if (!entryDialog) {
    return;
  }
  const entryForm = document.getElementById("entry-form");
  const deleteForm = document.getElementById("entry-delete-form");
  const deleteButton = document.getElementById("entry-delete");
  const dialogTitle = document.getElementById("entry-dialog-title");
  const dialogError = document.getElementById("entry-dialog-error");
  const saveButton = document.getElementById("entry-save");
  const weekDialog = document.getElementById("week-jump-dialog");
  const weekInput = document.getElementById("jump-week");

  const TAG_RE = /^(work|life|工作|生活)(\/[^/\x00-\x1f]{1,40})?$/i;
  const WEEK_RE = /^(\d{4})-W?(\d{1,2})$/;

  const state = { week: "", tag: "" };
  let currentWeek = "";
  let loadSeq = 0;
  let activeController = null;
  let pendingKey = null;
  let draggedCard = null;
  let dragSourceColumn = null;

  function show(dialog) {
    if (!dialog) {
      return;
    }
    if (typeof dialog.showModal === "function") {
      if (!dialog.open) {
        dialog.showModal();
      }
    } else {
      dialog.setAttribute("open", "");
    }
    syncBodyLock();
  }

  function hide(dialog) {
    if (!dialog) {
      return;
    }
    if (typeof dialog.close === "function") {
      dialog.close();
    } else {
      dialog.removeAttribute("open");
      syncBodyLock();
    }
  }

  function syncBodyLock() {
    const open = document.querySelector("dialog[open]");
    document.body.classList.toggle("dialog-open", Boolean(open));
  }

  function field(name) {
    return entryForm.elements.namedItem(name);
  }

  function setField(name, value) {
    const node = field(name);
    if (node) {
      node.value = value === null || value === undefined ? "" : String(value);
    }
  }

  function clearError() {
    if (dialogError) {
      dialogError.hidden = true;
      dialogError.textContent = "";
    }
  }

  function displayTag(tag) {
    const parts = String(tag || "").split("/");
    const top = parts[0];
    const label = top === "life" || top === "生活" ? "生活" : "工作";
    if (parts.length > 1 && parts[1]) {
      return label + "/" + parts.slice(1).join("/");
    }
    return label;
  }

  function filterTag() {
    const hidden = entryForm.querySelector('input[name="tag"]');
    return hidden ? String(hidden.value || "") : "";
  }

  function syncFormWidgets() {
    if (window.TCPlannerForm) {
      window.TCPlannerForm.sync(entryForm);
    }
  }

  function openCreate(dateValue, dateLabel) {
    entryForm.action = "/planner/entries";
    dialogTitle.textContent = "新建卡片" + (dateLabel ? " · " + dateLabel : "");
    setField("entry_date", dateValue);
    setField("tag_input", displayTag(filterTag() || "work"));
    setField("start_time", "");
    setField("end_time", "");
    setField("content", "");
    deleteButton.hidden = true;
    deleteForm.action = "";
    clearError();
    syncFormWidgets();
    show(entryDialog);
    const content = field("content");
    if (content) {
      content.focus();
    }
  }

  function openEdit(card) {
    const column = card.closest(".day-column");
    const label = column ? column.dataset.dateLabel : "";
    entryForm.action = "/planner/entries/" + encodeURIComponent(card.dataset.entryId) + "/edit";
    dialogTitle.textContent = "编辑卡片" + (label ? " · " + label : "");
    setField("entry_date", card.dataset.entryDate);
    setField("tag_input", displayTag(card.dataset.tag || "work"));
    setField("start_time", card.dataset.startTime);
    setField("end_time", card.dataset.endTime);
    setField("content", card.dataset.content);
    deleteForm.action = "/planner/entries/" + encodeURIComponent(card.dataset.entryId) + "/delete";
    deleteButton.hidden = false;
    clearError();
    syncFormWidgets();
    show(entryDialog);
    const content = field("content");
    if (content) {
      content.focus();
    }
  }

  function normalizeWeek(value) {
    const match = String(value || "").trim().match(WEEK_RE);
    if (!match) {
      return "";
    }
    const week = Number(match[2]);
    if (week < 1 || week > 53) {
      return "";
    }
    return match[1] + "-W" + String(week).padStart(2, "0");
  }

  function parseHash() {
    const raw = window.location.hash.replace(/^#/, "");
    const params = new URLSearchParams(raw);
    let week = normalizeWeek(params.get("week") || "");
    let tag = (params.get("tag") || "").trim();
    if (tag && !TAG_RE.test(tag)) {
      tag = "";
    }
    return { week: week, tag: tag };
  }

  function buildQuery(target) {
    const params = new URLSearchParams();
    if (target.week) {
      params.set("week", target.week);
    }
    if (target.tag) {
      params.set("tag", target.tag);
    }
    return params.toString();
  }

  function setUrl(target, mode) {
    const query = buildQuery(target);
    const url = "/planner" + (query ? "#" + query : "");
    if (mode === "replace") {
      window.history.replaceState(null, "", url);
    } else if (mode === "push") {
      window.history.pushState(null, "", url);
    }
  }

  function updateStateFromWorkspace() {
    const workspace = document.getElementById("planner-workspace");
    if (!workspace) {
      return;
    }
    state.week = workspace.dataset.week || state.week;
    state.tag = workspace.dataset.tag || "";
    currentWeek = workspace.dataset.currentWeek || currentWeek;
  }

  function syncChrome() {
    document.querySelectorAll("[data-planner-week]").forEach(function (node) {
      node.value = state.week;
    });
    document.querySelectorAll("[data-planner-tag]").forEach(function (node) {
      node.value = state.tag;
    });
    if (weekInput && document.activeElement !== weekInput) {
      weekInput.value = state.week;
    }
  }

  function removePending() {
    document.documentElement.classList.remove("planner-hash-pending");
  }

  function cleanupDrag() {
    document.querySelectorAll(".planner-card.is-dragging").forEach(function (card) {
      card.classList.remove("is-dragging");
    });
    document.querySelectorAll(".day-column.drop-target").forEach(function (column) {
      column.classList.remove("drop-target");
    });
    draggedCard = null;
    dragSourceColumn = null;
  }

  async function loadState(target, options) {
    const opts = Object.assign({ history: "push" }, options || {});
    const week = normalizeWeek(target.week) || currentWeek;
    const tag = target.tag || "";
    if (!week) {
      removePending();
      return;
    }
    const same = week === state.week && tag === state.tag;
    if (same) {
      if (opts.history !== "none") {
        setUrl(state, opts.history);
      }
      syncChrome();
      removePending();
      return;
    }
    const key = week + "|" + tag;
    if (pendingKey === key && activeController) {
      return;
    }
    const seq = ++loadSeq;
    if (activeController) {
      activeController.abort();
    }
    const controller = new AbortController();
    activeController = controller;
    pendingKey = key;
    const url = "/planner?" + buildQuery({ week: week, tag: tag });
    try {
      const response = await fetch(url, {
        credentials: "same-origin",
        headers: { Accept: "text/html" },
        signal: controller.signal
      });
      if (!response.ok) {
        throw new Error("加载失败 (" + response.status + ")");
      }
      const html = await response.text();
      if (seq !== loadSeq) {
        return;
      }
      const doc = new DOMParser().parseFromString(html, "text/html");
      const newWorkspace = doc.getElementById("planner-workspace");
      const newNav = doc.getElementById("planner-week-nav");
      const oldWorkspace = document.getElementById("planner-workspace");
      const oldNav = document.getElementById("planner-week-nav");
      if (!newWorkspace || !newNav || !oldWorkspace) {
        throw new Error("页面结构不完整");
      }
      cleanupDrag();
      const oldBoard = oldWorkspace.querySelector(".week-board");
      const scrollY = window.scrollY;
      const boardScroll = oldBoard ? oldBoard.scrollLeft : 0;
      if (oldNav) {
        oldNav.replaceWith(document.importNode(newNav, true));
      }
      oldWorkspace.replaceWith(document.importNode(newWorkspace, true));
      updateStateFromWorkspace();
      if (opts.history !== "none") {
        setUrl(state, opts.history);
      }
      if (doc.title) {
        document.title = doc.title;
      }
      syncChrome();
      const newBoard = document.querySelector("#planner-workspace .week-board");
      window.scrollTo(0, scrollY);
      if (newBoard) {
        newBoard.scrollLeft = boardScroll;
      }
      removePending();
    } catch (error) {
      if (error && error.name === "AbortError") {
        return;
      }
      if (seq !== loadSeq) {
        return;
      }
      removePending();
      window.TC.toast(error && error.message ? error.message : "加载失败", "error");
      window.location.assign(url);
    } finally {
      if (activeController === controller) {
        activeController = null;
      }
      if (seq === loadSeq) {
        pendingKey = null;
      }
    }
  }

  function navigate(week, tag, options) {
    loadState({ week: week, tag: tag }, options);
  }

  function restoreFromHash() {
    const parsed = parseHash();
    const target = { week: parsed.week || currentWeek, tag: parsed.tag };
    loadState(target, { history: "replace" });
  }

  function sortEntries(list) {
    const cards = Array.from(list.children).filter(function (node) {
      return node.classList && node.classList.contains("planner-card");
    });
    cards.sort(function (left, right) {
      const leftTime = left.dataset.startTime || "";
      const rightTime = right.dataset.startTime || "";
      if (leftTime && rightTime) {
        return leftTime.localeCompare(rightTime);
      }
      if (leftTime) {
        return -1;
      }
      if (rightTime) {
        return 1;
      }
      return 0;
    });
    cards.forEach(function (card) {
      list.appendChild(card);
    });
  }

  function syncEmpty(column) {
    if (!column) {
      return;
    }
    const list = column.querySelector(".day-entries");
    if (!list) {
      return;
    }
    const hasCard = Boolean(list.querySelector(".planner-card"));
    const empty = list.querySelector(".day-empty");
    if (!hasCard && !empty) {
      const note = document.createElement("p");
      note.className = "muted small day-empty";
      note.textContent = "没有卡片，双击空白处新建";
      list.appendChild(note);
    } else if (hasCard && empty) {
      empty.remove();
    }
  }

  async function moveCard(card, targetColumn, targetDate) {
    const sourceColumn = card.closest(".day-column");
    if (!sourceColumn || sourceColumn === targetColumn) {
      return;
    }
    const sourceList = sourceColumn.querySelector(".day-entries");
    const targetList = targetColumn.querySelector(".day-entries");
    if (!sourceList || !targetList) {
      return;
    }
    const originalDate = card.dataset.entryDate;
    const originalNext = card.nextElementSibling;

    targetList.appendChild(card);
    card.dataset.entryDate = targetDate;
    sortEntries(targetList);
    syncEmpty(sourceColumn);
    syncEmpty(targetColumn);

    try {
      await window.TC.api("/planner/entries/" + encodeURIComponent(card.dataset.entryId) + "/move", {
        method: "POST",
        body: { entry_date: targetDate }
      });
      window.TC.toast("已移动到 " + targetDate.slice(5));
    } catch (error) {
      if (originalNext && originalNext.parentNode === sourceList) {
        sourceList.insertBefore(card, originalNext);
      } else {
        sourceList.appendChild(card);
      }
      card.dataset.entryDate = originalDate;
      sortEntries(sourceList);
      sortEntries(targetList);
      syncEmpty(sourceColumn);
      syncEmpty(targetColumn);
      window.TC.toast(error && error.message ? error.message : "移动失败", "error");
    }
  }

  document.addEventListener("dblclick", function (event) {
    if (event.target.closest("dialog")) {
      return;
    }
    const card = event.target.closest(".planner-card");
    if (card) {
      event.preventDefault();
      openEdit(card);
      return;
    }
    const column = event.target.closest(".day-column");
    if (!column || event.target.closest(".day-head")) {
      return;
    }
    if (event.target.closest("a, button, input, textarea, select, label")) {
      return;
    }
    event.preventDefault();
    openCreate(column.dataset.date, column.dataset.dateLabel);
  });

  document.addEventListener("click", function (event) {
    const weekLink = event.target.closest("[data-week-nav]");
    if (weekLink) {
      event.preventDefault();
      navigate(weekLink.dataset.week || "", weekLink.dataset.tag || "");
      return;
    }
    const tagLink = event.target.closest("[data-tag-filter]");
    if (tagLink) {
      event.preventDefault();
      navigate(tagLink.dataset.week || "", tagLink.dataset.tag || "");
      return;
    }
    const edit = event.target.closest("[data-edit-entry]");
    if (edit) {
      const card = edit.closest(".planner-card");
      if (card) {
        event.preventDefault();
        openEdit(card);
      }
      return;
    }
    if (event.target.closest("[data-close-dialog]")) {
      event.preventDefault();
      hide(entryDialog);
      return;
    }
    if (event.target.closest("[data-open-week-jump]")) {
      event.preventDefault();
      if (weekInput) {
        weekInput.value = state.week;
        weekInput.dispatchEvent(new Event("input", { bubbles: true }));
      }
      if (window.TCWeekPicker) {
        window.TCWeekPicker.sync();
        window.TCWeekPicker.close();
      }
      show(weekDialog);
      if (weekInput) {
        weekInput.focus();
        if (typeof weekInput.select === "function") {
          weekInput.select();
        }
      }
      return;
    }
    if (event.target.closest("[data-close-week-dialog]")) {
      event.preventDefault();
      hide(weekDialog);
    }
  });

  document.addEventListener("dragstart", function (event) {
    const card = event.target.closest(".planner-card");
    if (!card || !event.dataTransfer) {
      return;
    }
    draggedCard = card;
    dragSourceColumn = card.closest(".day-column");
    card.classList.add("is-dragging");
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData("text/plain", card.dataset.entryId || "");
  });

  document.addEventListener("dragover", function (event) {
    if (!draggedCard) {
      return;
    }
    const column = event.target.closest(".day-column");
    if (!column) {
      return;
    }
    event.preventDefault();
    if (event.dataTransfer) {
      event.dataTransfer.dropEffect = "move";
    }
    document.querySelectorAll(".day-column.drop-target").forEach(function (node) {
      if (node !== column) {
        node.classList.remove("drop-target");
      }
    });
    column.classList.add("drop-target");
  });

  document.addEventListener("dragleave", function (event) {
    const column = event.target.closest(".day-column");
    if (!column) {
      return;
    }
    if (event.relatedTarget && column.contains(event.relatedTarget)) {
      return;
    }
    column.classList.remove("drop-target");
  });

  document.addEventListener("drop", function (event) {
    if (!draggedCard) {
      return;
    }
    const column = event.target.closest(".day-column");
    if (!column) {
      return;
    }
    event.preventDefault();
    const card = draggedCard;
    const targetDate = column.dataset.date;
    cleanupDrag();
    if (targetDate) {
      moveCard(card, column, targetDate);
    }
  });

  document.addEventListener("dragend", function () {
    cleanupDrag();
  });

  [entryDialog, weekDialog].forEach(function (dialog) {
    if (!dialog) {
      return;
    }
    dialog.addEventListener("click", function (event) {
      if (event.target === dialog) {
        hide(dialog);
      }
    });
    dialog.addEventListener("close", syncBodyLock);
  });

  if (weekDialog) {
    weekDialog.addEventListener("close", function () {
      if (window.TCWeekPicker) {
        window.TCWeekPicker.close();
      }
    });
  }

  entryForm.addEventListener("submit", function () {
    if (saveButton) {
      saveButton.disabled = true;
    }
  });

  window.addEventListener("pageshow", function () {
    if (saveButton) {
      saveButton.disabled = false;
    }
    if (deleteButton) {
      deleteButton.disabled = false;
    }
  });

  window.addEventListener("popstate", restoreFromHash);
  window.addEventListener("hashchange", restoreFromHash);

  if (weekInput) {
    weekInput.addEventListener("input", function () {
      weekInput.setCustomValidity("");
    });
    const weekForm = weekInput.closest("form");
    if (weekForm) {
      weekForm.addEventListener("submit", function (event) {
        event.preventDefault();
        const week = normalizeWeek(weekInput.value);
        if (!week) {
          weekInput.setCustomValidity("请输入 YYYY-Www，例如 2026-W49");
          weekInput.reportValidity();
          return;
        }
        weekInput.value = week;
        weekInput.setCustomValidity("");
        hide(weekDialog);
        navigate(week, state.tag);
      });
    }
  }

  updateStateFromWorkspace();
  const initial = parseHash();
  if (!initial.week && !initial.tag) {
    setUrl(state, "replace");
    removePending();
  } else {
    loadState(
      { week: initial.week || currentWeek, tag: initial.tag },
      { history: "replace" }
    );
  }
  syncChrome();

  if (entryDialog.dataset.openOnLoad === "true") {
    show(entryDialog);
    const content = field("content");
    if (content) {
      content.focus();
    }
  }
})();
