(function () {
  "use strict";

  const view = document.getElementById("run-view");
  if (!view) {
    return;
  }
  const runId = view.dataset.runId;
  let status = view.dataset.status;
  let activeStream = "stdout";
  let pollTimer = null;
  let logsTimer = null;

  const terminal = ["success", "failed", "timed_out", "cancelled", "interrupted"];
  const labels = {
    queued: "排队中",
    running: "运行中",
    success: "成功",
    failed: "失败",
    timed_out: "超时",
    cancelled: "已取消",
    interrupted: "中断"
  };
  const classes = {
    queued: "status-queued",
    running: "status-running",
    success: "status-success",
    failed: "status-failed",
    timed_out: "status-warn",
    cancelled: "status-muted",
    interrupted: "status-warn"
  };

  function logView() {
    return document.getElementById("log-view");
  }

  function renderStatus(data) {
    status = data.status;
    view.dataset.status = status;
    const badge = document.getElementById("run-status");
    if (badge) {
      badge.textContent = labels[status] || status;
      badge.className = "badge " + (classes[status] || "");
    }
    const duration = document.getElementById("run-duration");
    if (duration) {
      duration.textContent = TC.formatDuration(data.duration_ms);
    }
    renderSummary(data);
    if (terminal.indexOf(status) !== -1) {
      stopPolling();
    }
  }

  function renderSummary(data) {
    const panel = document.getElementById("summary-panel");
    if (!panel) {
      return;
    }
    panel.textContent = "";
    const title = document.createElement("h2");
    title.textContent = "执行摘要";
    panel.appendChild(title);
    if (data.summary) {
      const headline = document.createElement("p");
      headline.className = "summary-headline";
      headline.textContent = data.summary.headline || "";
      panel.appendChild(headline);
      if (data.summary.bullets && data.summary.bullets.length) {
        const list = document.createElement("ul");
        list.className = "summary-bullets";
        data.summary.bullets.forEach(function (item) {
          const li = document.createElement("li");
          li.textContent = item;
          list.appendChild(li);
        });
        panel.appendChild(list);
      }
    } else if (status === "queued" || status === "running") {
      const p = document.createElement("p");
      p.className = "muted";
      p.textContent = "运行中，摘要将在结束后生成。";
      panel.appendChild(p);
    } else {
      const p = document.createElement("p");
      p.className = "muted";
      p.textContent = "暂无摘要。";
      panel.appendChild(p);
    }
    if (data.error_message) {
      const alert = document.createElement("div");
      alert.className = "alert error";
      alert.textContent = data.error_message;
      panel.appendChild(alert);
    }
  }

  async function updateRun() {
    try {
      const data = await TC.api("/api/v1/runs/" + runId);
      const previous = status;
      renderStatus(data);
      if (previous !== data.status && terminal.indexOf(data.status) !== -1) {
        // Refresh actions/summary once the run reaches a terminal state.
        window.location.reload();
      }
    } catch (error) {
      TC.toast(error.message);
    }
  }

  async function fetchLogs() {
    const viewEl = logView();
    if (!viewEl) {
      return;
    }
    const nearBottom = viewEl.scrollTop + viewEl.clientHeight >= viewEl.scrollHeight - 30;
    try {
      const response = await fetch(
        "/api/v1/runs/" +
          encodeURIComponent(runId) +
          "/logs?stream=" +
          activeStream +
          "&tail_bytes=262144",
        {
          credentials: "same-origin"
        }
      );
      if (!response.ok) {
        let message = "日志不可用";
        try {
          const data = await response.json();
          message = data.error ? data.error.message : message;
        } catch (err) {
          /* ignore */
        }
        viewEl.textContent = message;
        return;
      }
      const bytes = response.headers.get("X-Log-Bytes") || "0";
      const truncated = response.headers.get("X-Log-Truncated") === "true";
      const meta = document.getElementById("log-meta");
      if (meta) {
        meta.textContent =
          (activeStream === "stdout" ? "stdout" : "stderr") +
          " · " +
          TC.formatBytes(Number(bytes)) +
          (truncated ? " · 仅显示末尾" : "");
      }
      viewEl.textContent = await response.text();
      if (nearBottom) {
        viewEl.scrollTop = viewEl.scrollHeight;
      }
    } catch (error) {
      viewEl.textContent = error.message;
    }
  }

  function stopPolling() {
    if (pollTimer) {
      window.clearInterval(pollTimer);
      pollTimer = null;
    }
    if (logsTimer) {
      window.clearInterval(logsTimer);
      logsTimer = null;
    }
  }

  document.querySelectorAll("[data-log-tab]").forEach(function (button) {
    button.addEventListener("click", function () {
      activeStream = button.dataset.logTab;
      document.querySelectorAll("[data-log-tab]").forEach(function (item) {
        item.classList.toggle("primary", item === button);
      });
      fetchLogs();
    });
  });

  const cancelButton = document.querySelector("[data-cancel-run]");
  if (cancelButton) {
    cancelButton.addEventListener("click", async function () {
      if (!window.confirm("取消这次运行？")) {
        return;
      }
      try {
        await TC.api("/api/v1/runs/" + runId + "/cancel", { method: "POST" });
        TC.toast("已发送取消请求");
        updateRun();
      } catch (error) {
        TC.toast(error.message);
      }
    });
  }

  const deleteButton = document.querySelector("[data-delete-run]");
  if (deleteButton) {
    deleteButton.addEventListener("click", async function () {
      if (!window.confirm("删除这次运行及其日志？此操作不可恢复。")) {
        return;
      }
      try {
        await TC.api("/api/v1/runs/" + runId, { method: "DELETE" });
        window.location.href = "/runs";
      } catch (error) {
        TC.toast(error.message);
      }
    });
  }

  document.querySelectorAll("[data-download-log]").forEach(function (link) {
    link.addEventListener("click", async function (event) {
      event.preventDefault();
      const stream = link.dataset.downloadLog || "stdout";
      try {
        const response = await fetch(
          "/api/v1/runs/" +
            encodeURIComponent(runId) +
            "/logs?stream=" +
            stream +
            "&download=1",
          {
            credentials: "same-origin"
          }
        );
        if (!response.ok) {
          throw new Error("下载失败");
        }
        const blob = await response.blob();
        const url = URL.createObjectURL(blob);
        const anchor = document.createElement("a");
        anchor.href = url;
        anchor.download = runId + "-" + stream + ".log";
        document.body.appendChild(anchor);
        anchor.click();
        anchor.remove();
        URL.revokeObjectURL(url);
      } catch (error) {
        TC.toast(error.message);
      }
    });
  });

  fetchLogs();
  if (terminal.indexOf(status) === -1) {
    pollTimer = window.setInterval(updateRun, 1000);
    logsTimer = window.setInterval(fetchLogs, 1000);
  }
})();
