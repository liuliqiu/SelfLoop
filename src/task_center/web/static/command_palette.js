(function () {
  "use strict";

  var PALETTE_ID = "command-palette";
  var INPUT_ID = "command-palette-input";
  var LIST_ID = "command-palette-list";
  var ITEMS_URL = "/api/v1/nav";

  var allItems = null;
  var loading = false;
  var activeIndex = 0;
  var filtered = [];
  var opened = false;

  function paletteEl() {
    return document.getElementById(PALETTE_ID);
  }

  function inputEl() {
    return document.getElementById(INPUT_ID);
  }

  function listEl() {
    return document.getElementById(LIST_ID);
  }

  function normalize(value) {
    return String(value || "").toLowerCase();
  }

  function matches(item, query) {
    if (!query) {
      return true;
    }
    var needle = normalize(query);
    var haystack = normalize(
      [item.title, item.keywords, item.group, item.href, item.title].join(" ")
    );
    return haystack.indexOf(needle) !== -1;
  }

  function render() {
    var list = listEl();
    if (!list) {
      return;
    }
    while (list.firstChild) {
      list.removeChild(list.firstChild);
    }
    if (loading && !allItems) {
      var loadingItem = document.createElement("li");
      loadingItem.className = "palette-empty muted";
      loadingItem.textContent = "加载中…";
      list.appendChild(loadingItem);
      return;
    }
    if (!filtered.length) {
      var empty = document.createElement("li");
      empty.className = "palette-empty muted";
      empty.textContent = (allItems || []).length ? "没有匹配的结果" : "暂无可用入口";
      list.appendChild(empty);
      return;
    }
    for (var i = 0; i < filtered.length; i += 1) {
      var item = filtered[i];
      var li = document.createElement("li");
      li.className = "palette-item" + (i === activeIndex ? " active" : "");
      li.setAttribute("role", "option");
      li.setAttribute("data-href", item.href);
      li.setAttribute("aria-selected", i === activeIndex ? "true" : "false");
      li.id = LIST_ID + "-option-" + i;
      var title = document.createElement("span");
      title.className = "palette-item-title";
      title.textContent = item.title;
      var meta = document.createElement("span");
      meta.className = "palette-item-meta";
      meta.textContent = item.group + (item.kind ? " · " + item.kind : "");
      li.appendChild(title);
      li.appendChild(meta);
      li.addEventListener("mousedown", function (event) {
        event.preventDefault();
        var href = event.currentTarget.getAttribute("data-href");
        go(href);
      });
      li.addEventListener("mouseenter", function (event) {
        var node = event.currentTarget;
        activeIndex = Number(String(node.id).split("-").pop());
        updateActive();
      });
      list.appendChild(li);
    }
    updateAria();
  }

  function updateActive() {
    var list = listEl();
    if (!list) {
      return;
    }
    var nodes = list.querySelectorAll(".palette-item");
    for (var i = 0; i < nodes.length; i += 1) {
      var isActive = i === activeIndex;
      nodes[i].className = "palette-item" + (isActive ? " active" : "");
      nodes[i].setAttribute("aria-selected", isActive ? "true" : "false");
      if (isActive && nodes[i].scrollIntoView) {
        nodes[i].scrollIntoView({ block: "nearest" });
      }
    }
    updateAria();
  }

  function updateAria() {
    var input = inputEl();
    if (!input) {
      return;
    }
    var active = filtered[activeIndex];
    if (active) {
      input.setAttribute("aria-activedescendant", LIST_ID + "-option-" + activeIndex);
    } else {
      input.removeAttribute("aria-activedescendant");
    }
  }

  function applyFilter() {
    var input = inputEl();
    var query = input ? input.value.trim() : "";
    var items = allItems || [];
    filtered = [];
    for (var i = 0; i < items.length && filtered.length < 60; i += 1) {
      if (matches(items[i], query)) {
        filtered.push(items[i]);
      }
    }
    activeIndex = 0;
    render();
  }

  function go(href) {
    if (!href) {
      return;
    }
    close();
    window.location.href = href;
  }

  function loadItems() {
    if (allItems || loading) {
      return;
    }
    loading = true;
    if (window.TC && typeof window.TC.api === "function") {
      window.TC.api(ITEMS_URL)
        .then(function (data) {
          allItems = (data && data.items) || [];
          loading = false;
          if (opened) {
            applyFilter();
          }
        })
        .catch(function () {
          allItems = [];
          loading = false;
          if (opened) {
            applyFilter();
          }
        });
      return;
    }
    if (typeof window.fetch !== "function") {
      loading = false;
      allItems = [];
      return;
    }
    window
      .fetch(ITEMS_URL, { credentials: "same-origin", headers: { Accept: "application/json" } })
      .then(function (response) {
        return response.ok ? response.json() : { items: [] };
      })
      .then(function (data) {
        allItems = (data && data.items) || [];
        loading = false;
        if (opened) {
          applyFilter();
        }
      })
      .catch(function () {
        allItems = [];
        loading = false;
        if (opened) {
          applyFilter();
        }
      });
  }

  function open() {
    var backdrop = paletteEl();
    if (!backdrop) {
      return;
    }
    opened = true;
    backdrop.hidden = false;
    document.documentElement.classList.add("palette-open");
    var input = inputEl();
    if (input) {
      input.value = "";
      input.focus();
      input.select();
    }
    if (allItems === null) {
      loadItems();
    }
    applyFilter();
  }

  function close() {
    var backdrop = paletteEl();
    if (!backdrop) {
      return;
    }
    opened = false;
    backdrop.hidden = true;
    document.documentElement.classList.remove("palette-open");
  }

  function toggle() {
    if (opened) {
      close();
    } else {
      open();
    }
  }

  function move(delta) {
    if (!filtered.length) {
      return;
    }
    activeIndex = (activeIndex + delta + filtered.length) % filtered.length;
    updateActive();
  }

  function onKeydown(event) {
    var key = (event.key || "").toLowerCase();
    var isToggle =
      (event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey && key === "k";
    if (isToggle) {
      if (!paletteEl()) {
        return;
      }
      event.preventDefault();
      toggle();
      return;
    }
    if (!opened) {
      return;
    }
    if (key === "escape") {
      event.preventDefault();
      close();
      return;
    }
    if (key === "arrowdown") {
      event.preventDefault();
      move(1);
      return;
    }
    if (key === "arrowup") {
      event.preventDefault();
      move(-1);
      return;
    }
    if (key === "enter") {
      event.preventDefault();
      var item = filtered[activeIndex];
      if (item) {
        go(item.href);
      }
    }
  }

  function init() {
    var backdrop = paletteEl();
    if (!backdrop) {
      return;
    }
    var input = inputEl();
    if (input) {
      input.addEventListener("input", applyFilter);
    }
    backdrop.addEventListener("click", function (event) {
      if (event.target === backdrop) {
        close();
      }
      var closer = event.target.closest ? event.target.closest("[data-command-palette-close]") : null;
      if (closer) {
        close();
      }
    });
    document.addEventListener("keydown", onKeydown);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }

  window.TCCommandPalette = {
    open: open,
    close: close,
    toggle: toggle,
    isOpen: function () {
      return opened;
    }
  };
})();
