(function () {
  "use strict";

  const dataEl = document.getElementById("run-data");
  const formEl = document.getElementById("run-form");
  if (!dataEl || !formEl) {
    return;
  }
  const data = JSON.parse(dataEl.dataset.json);
  const script = data.script;
  const task = data.task;
  const mode = data.mode;
  const history = data.history || { recent_sets: [], fields: {} };
  let values = Object.assign({}, data.initial_params || {});
  let previewTimer = null;
  let submitting = false;

  function eachParam(fn) {
    (script.params || []).forEach(fn);
  }

  function historyValues(paramId) {
    return (history.fields && history.fields[paramId]) || [];
  }

  function addDatalist(field, param) {
    const items = historyValues(param.id);
    if (!items.length) {
      return;
    }
    const listId = "hist_" + param.id;
    const datalist = document.createElement("datalist");
    datalist.id = listId;
    items.forEach(function (value) {
      const option = document.createElement("option");
      option.value = String(value);
      datalist.appendChild(option);
    });
    field.appendChild(datalist);
    const input = field.querySelector("input");
    if (input) {
      input.setAttribute("list", listId);
    }
  }

  function pathValueWithSlash(value, previous) {
    if (previous && previous.endsWith("/") && value && !value.endsWith("/")) {
      return value + "/";
    }
    return value;
  }

  function pathButton(currentValue, onPick, kind) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "btn small";
    button.textContent = "选择";
    button.addEventListener("click", function () {
      const previous = currentValue();
      window.tcOpenPicker(kind || "any", false, previous, function (paths) {
        onPick(pathValueWithSlash(paths[0], previous));
      });
    });
    return button;
  }

  function addPathRow(container, param, value) {
    const row = document.createElement("div");
    row.className = "input-with-button";
    const input = document.createElement("input");
    input.type = "text";
    input.value = value === null || value === undefined ? "" : String(value);
    input.placeholder = param.placeholder || "";
    input.dataset.paramId = param.id;
    const choose = pathButton(
      function () {
        return input.value;
      },
      function (selected) {
        input.value = selected;
        schedulePreview();
      },
      param.path_kind
    );
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "btn small ghost";
    remove.textContent = "删除";
    remove.addEventListener("click", function () {
      row.remove();
      schedulePreview();
    });
    row.appendChild(input);
    row.appendChild(choose);
    row.appendChild(remove);
    container.appendChild(row);
  }

  function renderParam(param) {
    const field = document.createElement("div");
    field.className = "field";
    field.dataset.paramId = param.id;
    const label = document.createElement("label");
    label.textContent = param.label + (param.required ? " *" : "");
    field.appendChild(label);
    if (param.description) {
      const hint = document.createElement("p");
      hint.className = "hint";
      hint.textContent = param.description;
      field.appendChild(hint);
    }

    const current = values[param.id];
    if (param.type === "boolean") {
      const check = document.createElement("input");
      check.type = "checkbox";
      check.checked = Boolean(current);
      check.dataset.role = "boolean";
      field.appendChild(check);
    } else if (param.type === "select") {
      const select = document.createElement("select");
      select.dataset.role = "value";
      (param.choices || []).forEach(function (choice) {
        const option = document.createElement("option");
        option.value = choice;
        option.textContent = choice;
        if (String(current || "") === String(choice)) {
          option.selected = true;
        }
        select.appendChild(option);
      });
      field.appendChild(select);
    } else if (param.type === "path" && param.multiple) {
      const container = document.createElement("div");
      container.className = "stack";
      container.dataset.role = "multiple";
      const initial = Array.isArray(current) ? current : current ? [current] : [];
      initial.forEach(function (value) {
        addPathRow(container, param, value);
      });
      field.appendChild(container);
      const add = document.createElement("button");
      add.type = "button";
      add.className = "btn small";
      add.textContent = "+ 添加路径";
      add.addEventListener("click", function () {
        addPathRow(container, param, "");
      });
      field.appendChild(add);
    } else if (param.multiple) {
      const container = document.createElement("div");
      container.className = "stack";
      container.dataset.role = "multiple";
      const initial = Array.isArray(current) ? current : current ? [current] : [];
      initial.forEach(function (value) {
        const row = document.createElement("input");
        row.type = "text";
        row.value = String(value);
        row.dataset.paramId = param.id;
        container.appendChild(row);
      });
      field.appendChild(container);
      const add = document.createElement("button");
      add.type = "button";
      add.className = "btn small";
      add.textContent = "+ 添加";
      add.addEventListener("click", function () {
        const row = document.createElement("input");
        row.type = "text";
        row.dataset.paramId = param.id;
        container.appendChild(row);
      });
      field.appendChild(add);
    } else {
      const input = document.createElement("input");
      input.type = param.type === "number" ? "number" : "text";
      input.dataset.role = "value";
      input.value = current === null || current === undefined ? "" : String(current);
      input.placeholder = param.placeholder || "";
      field.appendChild(input);
      if (param.type === "path") {
        const wrapper = document.createElement("div");
        wrapper.className = "input-with-button";
        wrapper.appendChild(input);
        wrapper.appendChild(
          pathButton(
            function () {
              return input.value;
            },
            function (selected) {
              input.value = selected;
              schedulePreview();
            },
            param.path_kind
          )
        );
        field.appendChild(wrapper);
      }
      addDatalist(field, param);
    }
    return field;
  }

  function renderMeta() {
    if (mode !== "save_task" && mode !== "edit_task") {
      return null;
    }
    const panel = document.createElement("section");
    panel.className = "panel";
    const title = document.createElement("h2");
    title.textContent = mode === "edit_task" ? "任务信息" : "保存为任务";
    panel.appendChild(title);
    const grid = document.createElement("div");
    grid.className = "form-grid";
    const nameField = document.createElement("div");
    nameField.className = "field";
    nameField.innerHTML = '<label for="task-name">任务名称 *</label>';
    const nameInput = document.createElement("input");
    nameInput.id = "task-name";
    nameInput.value = task ? task.name : script.name + " 任务";
    nameField.appendChild(nameInput);
    const descField = document.createElement("div");
    descField.className = "field";
    descField.innerHTML = '<label for="task-description">描述</label>';
    const descInput = document.createElement("input");
    descInput.id = "task-description";
    descInput.value = task ? task.description : "";
    descField.appendChild(descInput);
    grid.appendChild(nameField);
    grid.appendChild(descField);
    panel.appendChild(grid);
    formEl.appendChild(panel);
    return { nameInput: nameInput, descInput: descInput };
  }

  function renderHistory() {
    const sets = history.recent_sets || [];
    if (!sets.length) {
      return;
    }
    const panel = document.createElement("section");
    panel.className = "panel";
    const title = document.createElement("h2");
    title.textContent = "最近使用";
    panel.appendChild(title);
    const row = document.createElement("div");
    row.className = "row";
    sets.forEach(function (set) {
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "btn small";
      const when = set.last_used_at ? new Date(set.last_used_at).toLocaleString("zh-CN") : "";
      chip.textContent = when + " · " + set.last_status + (set.count > 1 ? " ×" + set.count : "");
      chip.addEventListener("click", function () {
        values = Object.assign({}, values, set.params || {});
        render();
      });
      row.appendChild(chip);
    });
    panel.appendChild(row);
    formEl.appendChild(panel);
  }

  function renderParams() {
    const panel = document.createElement("section");
    panel.className = "panel";
    const title = document.createElement("h2");
    title.textContent = mode === "save_task" || mode === "edit_task" ? "参数" : "运行参数";
    panel.appendChild(title);
    const grid = document.createElement("div");
    grid.className = "form-grid";
    (script.params || []).forEach(function (param) {
      grid.appendChild(renderParam(param));
    });
    if (!(script.params || []).length) {
      const empty = document.createElement("p");
      empty.className = "muted";
      empty.textContent = "该脚本没有参数。";
      grid.appendChild(empty);
    }
    panel.appendChild(grid);
    formEl.appendChild(panel);
  }

  function renderPreview() {
    const panel = document.createElement("section");
    panel.className = "panel";
    const title = document.createElement("h2");
    title.textContent = "命令预览";
    panel.appendChild(title);
    const preview = document.createElement("pre");
    preview.className = "code-block";
    preview.id = "command-preview";
    preview.textContent = "…";
    panel.appendChild(preview);
    const errors = document.createElement("div");
    errors.className = "alert error";
    errors.id = "preview-errors";
    errors.hidden = true;
    panel.appendChild(errors);

    if (data.dangerous && data.dangerous.length) {
      const warning = document.createElement("div");
      warning.className = "alert warn";
      data.dangerous.forEach(function (item) {
        const line = document.createElement("div");
        line.textContent = item;
        warning.appendChild(line);
      });
      const label = document.createElement("label");
      label.className = "check";
      const check = document.createElement("input");
      check.type = "checkbox";
      check.id = "dangerous-confirm";
      label.appendChild(check);
      label.appendChild(document.createTextNode(" 我已确认执行该危险操作"));
      warning.appendChild(label);
      panel.appendChild(warning);
    }

    const row = document.createElement("div");
    row.className = "row";
    const submit = document.createElement("button");
    submit.type = "button";
    submit.className = "btn primary";
    submit.id = "run-submit";
    submit.textContent =
      mode === "save_task" ? "保存任务" : mode === "edit_task" ? "保存修改" : "运行";
    submit.addEventListener("click", submitForm);
    row.appendChild(submit);
    const status = document.createElement("span");
    status.className = "muted small";
    status.id = "run-status";
    row.appendChild(status);
    panel.appendChild(row);
    formEl.appendChild(panel);
  }

  function render() {
    formEl.textContent = "";
    renderHistory();
    metaFields = renderMeta();
    renderParams();
    renderPreview();
    schedulePreview();
  }

  let metaFields = null;

  function collect() {
    const params = {};
    eachParam(function (param) {
      const field = formEl.querySelector('[data-param-id="' + param.id + '"]');
      if (!field) {
        return;
      }
      if (param.type === "boolean") {
        const box = field.querySelector('input[data-role="boolean"]');
        params[param.id] = Boolean(box && box.checked);
        return;
      }
      if (param.multiple) {
        const inputs = field.querySelectorAll('input[data-param-id="' + param.id + '"]');
        const items = [];
        inputs.forEach(function (input) {
          const value = input.value.trim();
          if (value !== "") {
            items.push(value);
          }
        });
        params[param.id] = items;
        return;
      }
      const input = field.querySelector('[data-role="value"]');
      if (!input) {
        params[param.id] = null;
        return;
      }
      const value = input.value;
      if (param.type === "number") {
        params[param.id] = value === "" ? null : Number(value);
      } else {
        params[param.id] = value.trim() === "" ? "" : value;
      }
    });
    return params;
  }

  function schedulePreview() {
    if (previewTimer) {
      window.clearTimeout(previewTimer);
    }
    previewTimer = window.setTimeout(runPreview, 300);
  }

  async function runPreview() {
    const preview = document.getElementById("command-preview");
    const errors = document.getElementById("preview-errors");
    if (!preview) {
      return;
    }
    try {
      const result = await TC.api("/api/v1/scripts/" + script.id + "/preview", {
        method: "POST",
        body: { params: collect() }
      });
      if (result.ok) {
        preview.textContent = result.command_preview || "（空命令）";
        errors.hidden = true;
        errors.textContent = "";
      } else {
        preview.textContent = "参数尚未完整";
        errors.textContent = (result.errors || []).join("；");
        errors.hidden = false;
      }
    } catch (error) {
      preview.textContent = "预览失败";
      errors.textContent = error.message;
      errors.hidden = false;
    }
  }

  function validate() {
    const params = collect();
    const messages = [];
    eachParam(function (param) {
      const value = params[param.id];
      if (!param.required) {
        return;
      }
      if (param.type === "boolean") {
        return;
      }
      if (param.multiple) {
        if (!Array.isArray(value) || value.length === 0) {
          messages.push(param.label + " 是必填项");
        }
      } else if (value === null || value === "" || value === undefined) {
        messages.push(param.label + " 是必填项");
      } else if (param.type === "number" && !Number.isFinite(Number(value))) {
        messages.push(param.label + " 必须是数字");
      }
    });
    if (messages.length) {
      TC.toast(messages.join("；"));
      return null;
    }
    return params;
  }

  async function submitForm() {
    if (submitting) {
      return;
    }
    const params = validate();
    if (!params) {
      return;
    }
    if (data.dangerous && data.dangerous.length) {
      const confirmBox = document.getElementById("dangerous-confirm");
      if (!confirmBox || !confirmBox.checked) {
        TC.toast("请先确认危险操作");
        return;
      }
    }
    const confirmDangerous = data.dangerous && data.dangerous.length;
    submitting = true;
    const button = document.getElementById("run-submit");
    if (button) {
      button.disabled = true;
    }
    const status = document.getElementById("run-status");
    if (status) {
      status.textContent = "提交中…";
    }
    try {
      let result;
      if (mode === "save_task") {
        const name = metaFields ? metaFields.nameInput.value.trim() : "";
        if (!name) {
          throw new Error("任务名称不能为空");
        }
        result = await TC.api("/api/v1/tasks", {
          method: "POST",
          body: {
            name: name,
            description: metaFields ? metaFields.descInput.value : "",
            script_id: script.id,
            params: params
          }
        });
        window.location.href = "/tasks/" + result.id;
        return;
      }
      if (mode === "edit_task") {
        const name = metaFields ? metaFields.nameInput.value.trim() : "";
        if (!name) {
          throw new Error("任务名称不能为空");
        }
        result = await TC.api("/api/v1/tasks/" + task.id, {
          method: "PATCH",
          body: {
            name: name,
            description: metaFields ? metaFields.descInput.value : "",
            params: params
          }
        });
        window.location.href = "/tasks/" + task.id;
        return;
      }
      const url =
        mode === "run_task"
          ? "/api/v1/tasks/" + task.id + "/runs"
          : "/api/v1/scripts/" + script.id + "/runs";
      result = await TC.api(url, {
        method: "POST",
        body: {
          params: params,
          confirm_dangerous: Boolean(confirmDangerous)
        }
      });
      window.location.href = "/runs/" + result.id;
    } catch (error) {
      submitting = false;
      if (button) {
        button.disabled = false;
      }
      if (status) {
        status.textContent = "";
      }
      TC.toast(error.message);
    }
  }

  render();
})();
