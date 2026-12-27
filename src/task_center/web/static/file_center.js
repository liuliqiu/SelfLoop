// File center interactions: auto-submit filters, copy links, dialogs, upload queue, TOC.
(function () {
  "use strict";

  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

  function toast(message) {
    const node = $("#toast");
    if (!node) return;
    node.textContent = message;
    node.hidden = false;
    clearTimeout(node._fcTimer);
    node._fcTimer = setTimeout(() => {
      node.hidden = true;
    }, 2200);
  }

  // Auto submit GET filter forms (debounced for search fields).
  $$("[data-auto-submit]").forEach((field) => {
    const form = field.closest("form");
    if (!form) return;
    const submit = () => {
      if (typeof form.requestSubmit === "function") form.requestSubmit();
      else form.submit();
    };
    if (field.tagName === "INPUT" && field.type === "search") {
      field.addEventListener("input", () => {
        clearTimeout(field._fcTimer);
        field._fcTimer = setTimeout(submit, 420);
      });
    } else {
      field.addEventListener("change", submit);
    }
  });

  // Copy relative link buttons.
  async function copyText(text) {
    if (!text) return false;
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
        return true;
      }
    } catch (err) {
      // fall through to legacy fallback
    }
    const area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.select();
    let ok = false;
    try {
      ok = document.execCommand("copy");
    } catch (err) {
      ok = false;
    }
    area.remove();
    return ok;
  }

  $$("[data-copy-text]").forEach((button) => {
    button.addEventListener("click", async () => {
      const text = button.getAttribute("data-copy-text") || "";
      const ok = await copyText(text);
      toast(ok ? button.getAttribute("data-copy-label") || "已复制" : "复制失败，请手动复制");
    });
  });

  // Native dialogs for document-center actions.
  function openDialog(id) {
    const dialog = document.getElementById(id);
    if (!dialog) return;
    if (typeof dialog.showModal === "function") dialog.showModal();
    else dialog.setAttribute("open", "");
  }

  function closeDialog(dialog) {
    if (!dialog) return;
    if (typeof dialog.close === "function") dialog.close();
    else dialog.removeAttribute("open");
  }

  $$("[data-open-dialog]").forEach((button) => {
    button.addEventListener("click", () => {
      const dialog = document.getElementById(button.getAttribute("data-open-dialog") || "");
      openDialog(dialog && dialog.id);
      const input = dialog && dialog.querySelector("input[type=text]");
      if (input) {
        input.focus();
        if (typeof input.select === "function") input.select();
      }
    });
  });

  $$("[data-close-dialog]").forEach((button) => {
    button.addEventListener("click", () => closeDialog(button.closest("dialog")));
  });

  $$("[data-doc-rename]").forEach((button) => {
    button.addEventListener("click", () => {
      const relative = button.getAttribute("data-relative") || "";
      const name = button.getAttribute("data-name") || "";
      const dialog = document.getElementById("doc-rename");
      if (!dialog) return;
      const relativeInput = $("#rename-relative", dialog);
      const nameInput = $("#rename-name", dialog);
      if (relativeInput) relativeInput.value = relative;
      if (nameInput) {
        nameInput.value = name;
        nameInput.focus();
        nameInput.select();
      }
      openDialog("doc-rename");
    });
  });

  $$("[data-doc-move]").forEach((button) => {
    button.addEventListener("click", () => {
      const relative = button.getAttribute("data-relative") || "";
      const name = button.getAttribute("data-name") || "";
      const dialog = document.getElementById("doc-move");
      if (!dialog) return;
      const relativeInput = $("#move-relative", dialog);
      if (relativeInput) relativeInput.value = relative;
      const label = $("#move-item-name", dialog);
      if (label) label.textContent = `移动「${name}」`;
      openDialog("doc-move");
    });
  });

  $$("[data-doc-delete]").forEach((button) => {
    button.addEventListener("click", () => {
      const relative = button.getAttribute("data-relative") || "";
      const name = button.getAttribute("data-name") || "";
      const dialog = document.getElementById("doc-delete");
      if (!dialog) return;
      const relativeInput = $("#delete-relative", dialog);
      if (relativeInput) relativeInput.value = relative;
      const label = $("#delete-item-name", dialog);
      if (label) label.textContent = name;
      openDialog("doc-delete");
    });
  });

  // Markdown table of contents on the artifact preview page.
  const markdown = document.getElementById("artifact-markdown");
  const toc = document.getElementById("artifact-toc");
  const tocLinks = document.getElementById("artifact-toc-links");
  if (markdown && toc && tocLinks) {
    const headings = $$("h2, h3", markdown).filter(
      (heading) => (heading.textContent || "").trim().length > 0
    );
    if (headings.length) {
      headings.forEach((heading, index) => {
        heading.id = `fc-sec-${index}`;
        const link = document.createElement("a");
        link.href = `#fc-sec-${index}`;
        link.textContent = heading.textContent || "";
        if (heading.tagName === "H3") link.classList.add("fc-toc-sub");
        link.addEventListener("click", (event) => {
          event.preventDefault();
          heading.scrollIntoView({ behavior: "smooth", block: "start" });
        });
        tocLinks.appendChild(link);
      });
      toc.hidden = false;
    }
  }

  // Document-center uploads with drag & drop, multi-file queue and progress.
  const uploadForm = document.getElementById("upload-form");
  const fileInput = document.getElementById("upload-file-input");
  const dropzone = document.getElementById("upload-dropzone");
  const queueEl = document.getElementById("upload-queue");
  const selectionHint = document.getElementById("upload-selection-hint");
  const uploadSubmit = document.getElementById("upload-submit");

  if (!uploadForm || !fileInput) {
    return;
  }

  function updateSelectionHint(files) {
    if (!selectionHint) return;
    if (!files || !files.length) {
      selectionHint.textContent = "未选择文件";
      return;
    }
    if (files.length === 1) {
      selectionHint.textContent = `已选择：${files[0].name}`;
    } else {
      selectionHint.textContent = `已选择 ${files.length} 个文件`;
    }
  }

  fileInput.addEventListener("change", () => updateSelectionHint(fileInput.files));

  $$("[data-trigger-upload]").forEach((button) => {
    button.addEventListener("click", () => {
      fileInput.click();
    });
  });

  if (dropzone) {
    ["dragenter", "dragover"].forEach((name) => {
      dropzone.addEventListener(name, (event) => {
        event.preventDefault();
        dropzone.classList.add("dragover");
      });
    });
    ["dragleave", "drop"].forEach((name) => {
      dropzone.addEventListener(name, (event) => {
        event.preventDefault();
        dropzone.classList.remove("dragover");
      });
    });
    dropzone.addEventListener("drop", (event) => {
      const files = event.dataTransfer && event.dataTransfer.files;
      if (!files || !files.length) return;
      try {
        const transfer = new DataTransfer();
        Array.from(files).forEach((file) => transfer.items.add(file));
        fileInput.files = transfer.files;
      } catch (err) {
        // Older browsers: queue the dropped files directly.
        startUploadQueue(Array.from(files));
        return;
      }
      updateSelectionHint(fileInput.files);
      startUploadQueue(Array.from(fileInput.files));
    });
  }

  function csrfToken() {
    const meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute("content") || "" : "";
  }

  function makeQueueRow(file, index) {
    const row = document.createElement("div");
    row.className = "fc-upload-item";
    row.dataset.uploadIndex = String(index);

    const name = document.createElement("div");
    name.className = "fc-upload-name";
    name.textContent = file.name;

    const state = document.createElement("div");
    state.className = "fc-upload-state";
    state.textContent = "等待中";

    const progress = document.createElement("div");
    progress.className = "fc-progress";
    const bar = document.createElement("span");
    progress.appendChild(bar);

    const target = document.createElement("div");
    target.className = "fc-upload-target muted small";
    target.textContent = "上传到当前文件夹";

    row.appendChild(name);
    row.appendChild(state);
    row.appendChild(progress);
    row.appendChild(target);
    return { row, state, bar };
  }

  function uploadOne(file, targetPath, view) {
    return new Promise((resolve) => {
      const xhr = new XMLHttpRequest();
      xhr.open("POST", "/api/v1/uploads");
      xhr.setRequestHeader("X-CSRF-Token", csrfToken());
      xhr.upload.addEventListener("progress", (event) => {
        if (!event.lengthComputable) return;
        const pct = Math.max(0, Math.min(99, Math.round((event.loaded / event.total) * 100)));
        view.bar.style.width = `${pct}%`;
        view.state.textContent = `${pct}%`;
      });
      xhr.addEventListener("load", () => {
        if (xhr.status >= 200 && xhr.status < 300) {
          view.bar.style.width = "100%";
          view.state.textContent = "已完成";
          view.row.classList.add("done");
          try {
            const payload = JSON.parse(xhr.responseText || "{}");
            resolve({ ok: true, payload });
          } catch (err) {
            resolve({ ok: true, payload: {} });
          }
          return;
        }
        let message = `上传失败 (${xhr.status})`;
        try {
          const payload = JSON.parse(xhr.responseText || "{}");
          if (payload.error && payload.error.message) message = payload.error.message;
        } catch (err) {
          // ignore parse errors
        }
        view.state.textContent = message;
        view.row.classList.add("failed");
        resolve({ ok: false, message });
      });
      xhr.addEventListener("error", () => {
        view.state.textContent = "网络错误，上传失败";
        view.row.classList.add("failed");
        resolve({ ok: false, message: "网络错误" });
      });
      const formData = new FormData();
      formData.append("file", file, file.name);
      formData.append("path", targetPath || "");
      xhr.send(formData);
    });
  }

  let uploading = false;

  async function startUploadQueue(files) {
    const list = Array.from(files || []);
    if (!list.length || uploading) return;
    uploading = true;
    const targetPath = ($("#upload-path-input") && $("#upload-path-input").value) || "";
    if (queueEl) {
      queueEl.hidden = false;
      queueEl.textContent = "";
    }
    if (uploadSubmit) uploadSubmit.disabled = true;
    const rows = list.map((file, index) => {
      const view = makeQueueRow(file, index);
      if (queueEl) queueEl.appendChild(view.row);
      return view;
    });
    const uploadedNames = [];
    let failed = 0;
    for (let index = 0; index < list.length; index += 1) {
      const view = rows[index];
      view.state.textContent = "上传中…";
      const result = await uploadOne(list[index], targetPath, view);
      if (result.ok) {
        uploadedNames.push(list[index].name);
        const items = (result.payload && result.payload.items) || [];
        if (items.length && items[0].name) uploadedNames[uploadedNames.length - 1] = items[0].name;
      } else {
        failed += 1;
      }
    }
    if (uploadSubmit) uploadSubmit.disabled = false;
    uploading = false;
    if (failed === 0) {
      const url = new URL(window.location.href);
      url.searchParams.set("uploaded", uploadedNames.join(", "));
      window.location.href = url.toString();
    } else if (uploadedNames.length) {
      toast(`部分文件上传失败（${failed} 个）`);
    } else {
      toast("上传失败，请检查文件后重试");
    }
  }

  uploadForm.addEventListener("submit", (event) => {
    const files = fileInput.files;
    if (!files || !files.length) return;
    event.preventDefault();
    startUploadQueue(files);
  });

  // Also support automatic upload for dropped files when no submit happens.
  const originalDrop = dropzone;
  if (originalDrop) {
    originalDrop.addEventListener("drop", () => {
      if (uploading) return;
      if (fileInput.files && fileInput.files.length) {
        startUploadQueue(fileInput.files);
      }
    });
  }
})();
