(function () {
  "use strict";

  const KINDS = ["week", "month", "quarter", "year", "multi_year"];
  const form = document.querySelector("[data-summary-period-form]");
  const select = document.querySelector("[data-summary-period-select]");
  const initialRegion = document.getElementById("summary-panel-region");
  if (!form || !select || !initialRegion) {
    return;
  }

  const ownerId = (form.dataset.ownerId || "").trim();
  const panelUrl = initialRegion.dataset.panelUrl || "/periods/summaries/panel";
  const state = { kind: "", key: "" };
  let loadSeq = 0;
  let activeController = null;
  let pendingKey = "";
  const loadingNode = document.querySelector("[data-summary-loading]");

  function readRegionRegion() {
    return document.getElementById("summary-panel-region");
  }

  function validKind(kind) {
    return KINDS.indexOf(kind) !== -1;
  }

  function parseHash() {
    const raw = window.location.hash.replace(/^#/, "");
    if (!raw) {
      return null;
    }
    const params = new URLSearchParams(raw);
    const kind = params.get("kind") || "";
    const key = (params.get("key") || "").trim();
    if (!validKind(kind) || !key) {
      return null;
    }
    return { kind: kind, key: key };
  }

  function parseSelectValue() {
    const raw = select.value || "";
    const index = raw.indexOf("|");
    if (index <= 0) {
      return null;
    }
    const kind = raw.slice(0, index);
    const key = raw.slice(index + 1).trim();
    if (!validKind(kind) || !key) {
      return null;
    }
    return { kind: kind, key: key };
  }

  function ownerQuery() {
    return ownerId ? "?owner_id=" + encodeURIComponent(ownerId) : "";
  }

  function buildHash(target) {
    const params = new URLSearchParams();
    params.set("kind", target.kind);
    params.set("key", target.key);
    return "#" + params.toString();
  }

  function buildPageUrl(target) {
    return "/periods/summaries" + ownerQuery() + buildHash(target);
  }

  function buildPanelUrl(target) {
    const params = new URLSearchParams();
    params.set("kind", target.kind);
    params.set("key", target.key);
    if (ownerId) {
      params.set("owner_id", ownerId);
    }
    return panelUrl + "?" + params.toString();
  }

  function buildFallbackUrl(target) {
    const params = new URLSearchParams();
    params.set("kind", target.kind);
    params.set("key", target.key);
    if (ownerId) {
      params.set("owner_id", ownerId);
    }
    return "/periods/summaries?" + params.toString() + buildHash(target);
  }

  function setUrl(target, mode) {
    const url = buildPageUrl(target);
    if (mode === "replace") {
      window.history.replaceState({ kind: target.kind, key: target.key }, "", url);
    } else if (mode === "push") {
      window.history.pushState({ kind: target.kind, key: target.key }, "", url);
    }
  }

  function syncSelect(target) {
    if (!target) {
      return;
    }
    const value = target.kind + "|" + target.key;
    const hasOption = Array.from(select.options).some(function (option) {
      return option.value === value;
    });
    if (hasOption) {
      select.value = value;
    }
  }

  function setLoading(active) {
    const region = readRegionRegion();
    if (region) {
      region.setAttribute("aria-busy", active ? "true" : "false");
      region.classList.toggle("is-loading", active);
    }
    if (loadingNode) {
      loadingNode.hidden = !active;
    }
  }

  function initDynamicDialogs(root) {
    if (window.TCSummaryDialog && typeof window.TCSummaryDialog.init === "function") {
      window.TCSummaryDialog.init(root);
    }
  }

  async function loadState(target, options) {
    const opts = Object.assign({ history: "push" }, options || {});
    if (!target || !validKind(target.kind) || !target.key) {
      return;
    }
    const same = target.kind === state.kind && target.key === state.key;
    if (same) {
      syncSelect(target);
      if (opts.history === "replace") {
        setUrl(target, "replace");
      } else if (opts.history === "push" && window.location.hash !== buildHash(target)) {
        setUrl(target, "push");
      }
      return;
    }
    const key = target.kind + "|" + target.key;
    if (pendingKey === key && activeController) {
      return;
    }
    pendingKey = key;
    const seq = ++loadSeq;
    if (activeController) {
      activeController.abort();
    }
    const controller = new AbortController();
    activeController = controller;
    setLoading(true);
    try {
      const response = await fetch(buildPanelUrl(target), {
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
      const newRegion = doc.getElementById("summary-panel-region");
      const oldRegion = readRegionRegion();
      if (!newRegion || !oldRegion) {
        throw new Error("页面结构不完整");
      }
      const scrollY = window.scrollY;
      const imported = document.importNode(newRegion, true);
      oldRegion.replaceWith(imported);
      state.kind = imported.dataset.kind || target.kind;
      state.key = imported.dataset.key || target.key;
      syncSelect(state);
      setUrl({ kind: state.kind, key: state.key }, opts.history);
      initDynamicDialogs(imported);
      window.scrollTo(0, scrollY);
    } catch (error) {
      if (error && error.name === "AbortError") {
        return;
      }
      if (seq !== loadSeq) {
        return;
      }
      setLoading(false);
      if (window.TC && typeof window.TC.toast === "function") {
        window.TC.toast(error && error.message ? error.message : "加载失败", "error");
      }
      window.location.assign(buildFallbackUrl(target));
    } finally {
      if (activeController === controller) {
        activeController = null;
      }
      if (seq === loadSeq) {
        pendingKey = "";
        setLoading(false);
      }
    }
  }

  function restoreFromLocation() {
    const fromHash = parseHash();
    if (fromHash) {
      loadState(fromHash, { history: "none" });
    } else {
      const current = readRegionRegion();
      if (current) {
        setUrl(
          { kind: current.dataset.kind || state.kind, key: current.dataset.key || state.key },
          "replace"
        );
      }
    }
  }

  const initialRegionNode = readRegionRegion();
  state.kind = initialRegionNode.dataset.kind || "";
  state.key = initialRegionNode.dataset.key || "";
  const initialHash = parseHash();
  if (initialHash) {
    syncSelect(initialHash);
    loadState(initialHash, { history: "replace" });
  } else if (state.kind && state.key) {
    setUrl({ kind: state.kind, key: state.key }, "replace");
  }

  form.addEventListener("submit", function (event) {
    event.preventDefault();
    const target = parseSelectValue();
    if (target) {
      loadState(target, { history: "push" });
    }
  });

  select.addEventListener("change", function () {
    const target = parseSelectValue();
    if (target) {
      loadState(target, { history: "push" });
    }
  });

  document.addEventListener("click", function (event) {
    const target = event.target;
    if (!target || typeof target.closest !== "function") {
      return;
    }
    const link = target.closest("[data-summary-period-link]");
    if (!link) {
      return;
    }
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) {
      return;
    }
    const kind = link.getAttribute("data-kind") || "";
    const key = link.getAttribute("data-key") || "";
    if (!validKind(kind) || !key) {
      return;
    }
    event.preventDefault();
    loadState({ kind: kind, key: key }, { history: "push" });
  });

  window.addEventListener("popstate", restoreFromLocation);
  window.addEventListener("hashchange", restoreFromLocation);
})();
