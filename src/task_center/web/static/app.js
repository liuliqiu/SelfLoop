(function () {
  "use strict";

  let toastTimer = null;

  function csrfToken() {
    const meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute("content") || "" : "";
  }

  async function api(path, options) {
    const opts = Object.assign({ method: "GET", headers: {} }, options || {});
    const headers = Object.assign({}, opts.headers || {});
    const method = (opts.method || "GET").toUpperCase();
    if (method !== "GET" && method !== "HEAD" && method !== "OPTIONS") {
      const token = csrfToken();
      if (token && !headers["X-CSRF-Token"]) {
        headers["X-CSRF-Token"] = token;
      }
    }
    let body = opts.body;
    if (body !== undefined && body !== null && typeof body !== "string") {
      headers["Content-Type"] = "application/json";
      body = JSON.stringify(body);
    }
    const response = await fetch(path, {
      method: opts.method || "GET",
      headers: headers,
      body: body,
      credentials: "same-origin"
    });
    if (!response.ok) {
      let message = "请求失败 (" + response.status + ")";
      let details = null;
      try {
        const data = await response.json();
        if (data && data.error) {
          message = data.error.message || message;
          details = data.error;
        }
      } catch (err) {
        /* ignore non-JSON error bodies */
      }
      const error = new Error(message);
      error.status = response.status;
      error.details = details;
      throw error;
    }
    if (response.status === 204) {
      return null;
    }
    const contentType = response.headers.get("content-type") || "";
    if (contentType.includes("application/json")) {
      return response.json();
    }
    return response.text();
  }

  function toast(message, kind) {
    const el = document.getElementById("toast");
    if (!el) {
      window.alert(message);
      return;
    }
    el.textContent = message;
    el.className = "toast" + (kind ? " " + kind : "");
    el.hidden = false;
    if (toastTimer) {
      window.clearTimeout(toastTimer);
    }
    toastTimer = window.setTimeout(function () {
      el.hidden = true;
    }, 4200);
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) {
      node.className = className;
    }
    if (text !== undefined && text !== null) {
      node.textContent = String(text);
    }
    return node;
  }

  function formatBytes(size) {
    if (size === null || size === undefined) {
      return "—";
    }
    let value = Number(size);
    const units = ["B", "KB", "MB", "GB", "TB"];
    let index = 0;
    while (value >= 1024 && index < units.length - 1) {
      value /= 1024;
      index += 1;
    }
    return index === 0 ? Math.round(value) + " B" : value.toFixed(1) + " " + units[index];
  }

  function formatDuration(ms) {
    if (ms === null || ms === undefined) {
      return "—";
    }
    const seconds = Math.max(0, Math.round(Number(ms) / 1000));
    if (seconds < 60) {
      return seconds + " 秒";
    }
    const minutes = Math.floor(seconds / 60);
    const rest = seconds % 60;
    if (minutes < 60) {
      return minutes + " 分 " + rest + " 秒";
    }
    const hours = Math.floor(minutes / 60);
    return hours + " 小时 " + (minutes % 60) + " 分";
  }

  document.addEventListener("click", async function (event) {
    const button = event.target.closest ? event.target.closest("[data-copy]") : null;
    if (!button) {
      return;
    }
    const text = button.getAttribute("data-copy") || "";
    try {
      await navigator.clipboard.writeText(text);
      toast("已复制");
    } catch (error) {
      window.prompt("复制命令", text);
    }
  });

  document.addEventListener("submit", function (event) {
    const form = event.target;
    if (form && form.dataset && form.dataset.confirm) {
      if (!window.confirm(form.dataset.confirm)) {
        event.preventDefault();
      }
    }
  });

  function setSidebarCollapsed(collapsed) {
    const root = document.documentElement;
    root.classList.toggle("sidebar-collapsed", collapsed);
    const toggle = document.querySelector("[data-sidebar-toggle]");
    if (toggle) {
      toggle.textContent = collapsed ? "›" : "‹";
      toggle.title = collapsed ? "展开导航" : "收起导航";
      toggle.setAttribute("aria-expanded", collapsed ? "false" : "true");
    }
    try {
      window.localStorage.setItem("tc.sidebar.collapsed", collapsed ? "1" : "0");
    } catch (error) {
      /* ignore storage failures */
    }
  }

  const sidebarToggle = document.querySelector("[data-sidebar-toggle]");
  if (sidebarToggle) {
    setSidebarCollapsed(document.documentElement.classList.contains("sidebar-collapsed"));
    sidebarToggle.addEventListener("click", function () {
      setSidebarCollapsed(!document.documentElement.classList.contains("sidebar-collapsed"));
    });
  }

  window.TC = {
    api: api,
    toast: toast,
    el: el,
    formatBytes: formatBytes,
    formatDuration: formatDuration
  };
})();
