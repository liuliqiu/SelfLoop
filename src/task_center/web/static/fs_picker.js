(function () {
  "use strict";

  function joinPath(base, name) {
    if (base.endsWith("/")) {
      return base + name;
    }
    return base + "/" + name;
  }

  function parentPath(path) {
    if (!path || path === "/") {
      return null;
    }
    const trimmed = path.endsWith("/") ? path.slice(0, -1) : path;
    const index = trimmed.lastIndexOf("/");
    if (index <= 0) {
      return "/";
    }
    return trimmed.slice(0, index);
  }

  window.tcOpenPicker = function (kind, multiple, initialPath, onSelect) {
    const overlay = document.createElement("div");
    overlay.className = "modal-backdrop";
    overlay.innerHTML = [
      '<div class="modal" role="dialog" aria-modal="true" aria-label="选择路径">',
      '  <div class="modal-head"><strong id="fs-title"></strong><button class="btn ghost" type="button" id="fs-close">关闭</button></div>',
      '  <div class="modal-body">',
      '    <div class="toolbar">',
      '      <select id="fs-root" aria-label="根目录"></select>',
      '      <button class="btn small" type="button" id="fs-up">上一级</button>',
      '      <button class="btn small" type="button" id="fs-mkdir">新建文件夹</button>',
      '      <label class="check"><input type="checkbox" id="fs-hidden"> 显示隐藏文件</label>',
      '    </div>',
      '    <div class="breadcrumb" id="fs-breadcrumb"></div>',
      '    <div class="alert error" id="fs-error" hidden></div>',
      '    <div class="fs-list" id="fs-list"></div>',
      '  </div>',
      '  <div class="modal-foot">',
      '    <span class="muted small" id="fs-count"></span>',
      '    <button class="btn" type="button" id="fs-cancel">取消</button>',
      '    <button class="btn primary" type="button" id="fs-confirm">选择</button>',
      '  </div>',
      '</div>'
    ].join("");
    document.body.appendChild(overlay);

    const title = overlay.querySelector("#fs-title");
    const rootSelect = overlay.querySelector("#fs-root");
    const list = overlay.querySelector("#fs-list");
    const breadcrumb = overlay.querySelector("#fs-breadcrumb");
    const errorBox = overlay.querySelector("#fs-error");
    const count = overlay.querySelector("#fs-count");
    const showHidden = overlay.querySelector("#fs-hidden");
    const upButton = overlay.querySelector("#fs-up");
    const confirmButton = overlay.querySelector("#fs-confirm");
    const mkdirButton = overlay.querySelector("#fs-mkdir");
    const selection = new Set();
    let currentPath = "";
    let roots = [];
    let loading = false;

    title.textContent =
      kind === "directory" ? "选择目录" : kind === "file" ? "选择文件" : "选择文件或目录";

    function fail(message) {
      errorBox.textContent = message;
      errorBox.hidden = false;
    }

    function clearError() {
      errorBox.hidden = true;
      errorBox.textContent = "";
    }

    function isSelectable(entry) {
      if (entry.kind === "directory") {
        return kind === "directory" || kind === "any";
      }
      if (entry.kind === "file") {
        return kind === "file" || kind === "any";
      }
      return false;
    }

    function updateCount() {
      count.textContent = selection.size ? "已选 " + selection.size + " 项" : "";
      confirmButton.disabled = selection.size === 0 && !(kind === "directory" && currentPath);
    }

    function renderBreadcrumb() {
      breadcrumb.textContent = "";
      const root = roots.find(function (item) {
        return currentPath === item.path || currentPath.startsWith(item.path + "/");
      });
      const rootPath = root ? root.path : (roots[0] ? roots[0].path : "/");
      const relative = currentPath.startsWith(rootPath) ? currentPath.slice(rootPath.length) : "";
      const rootButton = document.createElement("a");
      rootButton.href = "#";
      rootButton.textContent = root ? root.name : rootPath;
      rootButton.addEventListener("click", function (event) {
        event.preventDefault();
        navigate(rootPath);
      });
      breadcrumb.appendChild(rootButton);
      const parts = relative.split("/").filter(Boolean);
      let built = rootPath;
      parts.forEach(function (part) {
        built = joinPath(built, part);
        const sep = document.createElement("span");
        sep.className = "muted";
        sep.textContent = "/";
        breadcrumb.appendChild(sep);
        const link = document.createElement("a");
        link.href = "#";
        link.textContent = part;
        link.addEventListener("click", function (event) {
          event.preventDefault();
          navigate(built);
        });
        breadcrumb.appendChild(link);
      });
    }

    function toggleSelection(entry, checked) {
      if (checked) {
        if (!multiple) {
          selection.clear();
        }
        selection.add(entry.path);
      } else {
        selection.delete(entry.path);
      }
      renderListFromCache();
      updateCount();
    }

    let entriesCache = [];

    function renderListFromCache() {
      list.textContent = "";
      if (!entriesCache.length) {
        const empty = document.createElement("div");
        empty.className = "empty";
        empty.textContent = "空目录";
        list.appendChild(empty);
        return;
      }
      entriesCache.forEach(function (entry) {
        const row = document.createElement("div");
        row.className = "fs-entry";
        const selectable = isSelectable(entry);
        if (selectable) {
          const checkbox = document.createElement("input");
          checkbox.type = multiple ? "checkbox" : "radio";
          checkbox.name = "fs-entry";
          checkbox.checked = selection.has(entry.path);
          checkbox.addEventListener("change", function () {
            if (multiple) {
              toggleSelection(entry, checkbox.checked);
            } else {
              selection.clear();
              selection.add(entry.path);
              renderListFromCache();
              updateCount();
            }
          });
          row.appendChild(checkbox);
        } else {
          const spacer = document.createElement("span");
          spacer.className = "kind";
          spacer.textContent = "·";
          row.appendChild(spacer);
        }
        const name = document.createElement("span");
        name.className = "name";
        name.textContent = entry.name;
        row.appendChild(name);
        const kindLabel = document.createElement("span");
        kindLabel.className = "kind";
        kindLabel.textContent = entry.kind === "directory" ? "目录" : entry.kind === "file" ? "文件" : "其他";
        row.appendChild(kindLabel);
        if (entry.kind === "directory") {
          const open = document.createElement("button");
          open.className = "btn small ghost";
          open.type = "button";
          open.textContent = "进入";
          open.addEventListener("click", function (event) {
            event.stopPropagation();
            navigate(entry.path);
          });
          row.appendChild(open);
        }
        row.addEventListener("click", function (event) {
          if (!selectable || event.target.tagName === "BUTTON" || event.target.tagName === "INPUT") {
            return;
          }
          if (multiple) {
            toggleSelection(entry, !selection.has(entry.path));
          } else {
            selection.clear();
            selection.add(entry.path);
            renderListFromCache();
            updateCount();
          }
        });
        list.appendChild(row);
      });
    }

    async function loadRoots() {
      const data = await TC.api("/api/v1/fs/roots");
      roots = data.roots || [];
      rootSelect.textContent = "";
      roots.forEach(function (root) {
        const option = document.createElement("option");
        option.value = root.path;
        option.textContent = root.name + " (" + root.path + ")";
        rootSelect.appendChild(option);
      });
    }

    async function navigate(path) {
      if (loading) {
        return;
      }
      loading = true;
      clearError();
      list.textContent = "加载中…";
      try {
        const data = await TC.api(
          "/api/v1/fs/list?path=" +
            encodeURIComponent(path) +
            "&show_hidden=" +
            (showHidden.checked ? "true" : "false")
        );
        currentPath = data.path;
        entriesCache = data.entries || [];
        if (data.warnings && data.warnings.length) {
          fail(data.warnings.join("；"));
        }
        upButton.disabled = !data.parent;
        updateCount();
        renderBreadcrumb();
        renderListFromCache();
      } catch (error) {
        fail(error.message);
        list.textContent = "";
      } finally {
        loading = false;
      }
    }

    rootSelect.addEventListener("change", function () {
      navigate(rootSelect.value);
    });
    showHidden.addEventListener("change", function () {
      navigate(currentPath);
    });
    upButton.addEventListener("click", function () {
      const parent = parentPath(currentPath);
      if (parent) {
        navigate(parent);
      }
    });
    mkdirButton.addEventListener("click", async function () {
      const name = window.prompt("新文件夹名称");
      if (!name || name.indexOf("/") !== -1 || name === "." || name === "..") {
        return;
      }
      try {
        await TC.api("/api/v1/fs/mkdir", {
          method: "POST",
          body: { path: joinPath(currentPath, name) }
        });
        await navigate(currentPath);
      } catch (error) {
        fail(error.message);
      }
    });
    confirmButton.addEventListener("click", function () {
      let selected = Array.from(selection);
      if (!selected.length && kind === "directory" && currentPath) {
        selected = [currentPath];
      }
      if (!selected.length) {
        fail("请选择一个路径");
        return;
      }
      onSelect(selected);
      close();
    });

    function close() {
      overlay.remove();
      document.removeEventListener("keydown", onKey);
    }

    function onKey(event) {
      if (event.key === "Escape") {
        close();
      }
    }

    overlay.querySelector("#fs-close").addEventListener("click", close);
    overlay.querySelector("#fs-cancel").addEventListener("click", close);
    overlay.addEventListener("click", function (event) {
      if (event.target === overlay) {
        close();
      }
    });
    document.addEventListener("keydown", onKey);

    (async function init() {
      try {
        await loadRoots();
        let start = initialPath || (roots[0] ? roots[0].path : "/");
        if (kind === "file" && start && !start.endsWith("/")) {
          start = parentPath(start) || start;
        }
        await navigate(start);
        if (!currentPath) {
          await navigate(roots[0] ? roots[0].path : "/");
        }
      } catch (error) {
        fail(error.message);
      }
    })();
  };
})();
