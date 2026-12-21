(function () {
  "use strict";

  const importData = document.getElementById("import-data");
  const commandEl = document.getElementById("command");
  const parseButton = document.getElementById("parse-button");
  const parseError = document.getElementById("parse-error");
  const parseStatus = document.getElementById("parse-status");
  const resultEl = document.getElementById("parse-result");
  const slotsEl = document.getElementById("slots");
  const warningsEl = document.getElementById("parse-warnings");
  const notesEl = document.getElementById("parse-notes");
  const introspectHelp = document.getElementById("introspect-help");
  const paramEditor = document.getElementById("param-editor");
  const recipeBadge = document.getElementById("recipe-badge");
  const saveButton = document.getElementById("save-button");
  const saveStatus = document.getElementById("save-status");
  const defaultCwd = importData ? importData.dataset.defaultCwd : "";
  const defaultTimeout = importData ? Number(importData.dataset.defaultTimeout) : 3600;
  let parsed = null;

  function showError(message) {
    parseError.textContent = message;
    parseError.hidden = false;
  }

  function clearError() {
    parseError.hidden = true;
    parseError.textContent = "";
  }

  function renderSlots() {
    slotsEl.textContent = "";
    (parsed.slots || []).forEach(function (slot) {
      const row = document.createElement("div");
      row.className = "slot";
      const kind = document.createElement("span");
      kind.className = "slot-type";
      kind.textContent = slot.kind;
      row.appendChild(kind);
      const code = document.createElement("code");
      code.textContent = (slot.tokens || []).join("  ");
      row.appendChild(code);
      if (slot.suggested) {
        const badge = document.createElement("span");
        badge.className = "pill";
        badge.textContent = "参数 " + slot.suggested.key;
        row.appendChild(badge);
      } else {
        const badge = document.createElement("span");
        badge.className = "muted small";
        badge.textContent = "固定";
        row.appendChild(badge);
      }
      slotsEl.appendChild(row);
    });
  }

  function paramCard(param) {
    const card = document.createElement("div");
    card.className = "param-card";
    card.dataset.paramId = param.id;
    const head = document.createElement("div");
    head.className = "param-card-head";
    const title = document.createElement("strong");
    title.textContent = param.label + " · " + param.key;
    head.appendChild(title);
    const idLabel = document.createElement("span");
    idLabel.className = "muted small";
    idLabel.textContent = param.id;
    head.appendChild(idLabel);
    card.appendChild(head);

    const grid = document.createElement("div");
    grid.className = "form-grid";

    function field(labelText, control) {
      const wrapper = document.createElement("div");
      wrapper.className = "field";
      const label = document.createElement("label");
      label.textContent = labelText;
      wrapper.appendChild(label);
      wrapper.appendChild(control);
      grid.appendChild(wrapper);
      return wrapper;
    }

    const key = document.createElement("input");
    key.value = param.key;
    key.dataset.field = "key";
    field("key", key);

    const labelInput = document.createElement("input");
    labelInput.value = param.label;
    labelInput.dataset.field = "label";
    field("显示名", labelInput);

    const type = document.createElement("select");
    type.dataset.field = "type";
    ["text", "number", "boolean", "select", "path"].forEach(function (value) {
      const option = document.createElement("option");
      option.value = value;
      option.textContent = value;
      if (param.type === value) {
        option.selected = true;
      }
      type.appendChild(option);
    });
    field("类型", type);

    const pathKind = document.createElement("select");
    pathKind.dataset.field = "path_kind";
    ["any", "file", "directory"].forEach(function (value) {
      const option = document.createElement("option");
      option.value = value;
      option.textContent = value;
      if (param.path_kind === value) {
        option.selected = true;
      }
      pathKind.appendChild(option);
    });
    field("路径类型", pathKind);

    const choices = document.createElement("input");
    choices.value = (param.choices || []).join(", ");
    choices.dataset.field = "choices";
    field("候选值（逗号分隔）", choices);

    const description = document.createElement("input");
    description.value = param.description || "";
    description.dataset.field = "description";
    field("描述", description);

    const defaultWrapper = document.createElement("div");
    defaultWrapper.className = "field";
    const defaultLabel = document.createElement("label");
    defaultLabel.textContent = param.multiple ? "默认值（每行一个）" : "默认值";
    defaultWrapper.appendChild(defaultLabel);
    let defaultValue;
    if (param.multiple) {
      defaultValue = document.createElement("textarea");
      defaultValue.rows = 3;
      defaultValue.value = (param.default || []).join("\n");
    } else {
      defaultValue = document.createElement("input");
      defaultValue.value = param.default === null || param.default === undefined ? "" : String(param.default);
    }
    defaultValue.dataset.field = "default";
    defaultWrapper.appendChild(defaultValue);
    grid.appendChild(defaultWrapper);

    const checks = document.createElement("div");
    checks.className = "checks";
    const requiredLabel = document.createElement("label");
    requiredLabel.className = "check";
    const required = document.createElement("input");
    required.type = "checkbox";
    required.dataset.field = "required";
    required.checked = Boolean(param.required);
    requiredLabel.appendChild(required);
    requiredLabel.appendChild(document.createTextNode(" 必填"));
    checks.appendChild(requiredLabel);

    const multipleLabel = document.createElement("label");
    multipleLabel.className = "check";
    const multiple = document.createElement("input");
    multiple.type = "checkbox";
    multiple.dataset.field = "multiple";
    multiple.checked = Boolean(param.multiple);
    multipleLabel.appendChild(multiple);
    multipleLabel.appendChild(document.createTextNode(" 多值"));
    checks.appendChild(multipleLabel);

    const existLabel = document.createElement("label");
    existLabel.className = "check";
    const mustExist = document.createElement("input");
    mustExist.type = "checkbox";
    mustExist.dataset.field = "must_exist";
    mustExist.checked = Boolean(param.must_exist);
    existLabel.appendChild(mustExist);
    existLabel.appendChild(document.createTextNode(" 必须存在"));
    checks.appendChild(existLabel);

    const parentLabel = document.createElement("label");
    parentLabel.className = "check";
    const requireParent = document.createElement("input");
    requireParent.type = "checkbox";
    requireParent.dataset.field = "require_parent";
    requireParent.checked = Boolean(param.require_parent);
    parentLabel.appendChild(requireParent);
    parentLabel.appendChild(document.createTextNode(" 父目录存在"));
    checks.appendChild(parentLabel);
    grid.appendChild(checks);

    card.appendChild(grid);
    return card;
  }

  function renderParams() {
    paramEditor.textContent = "";
    (parsed.params || []).forEach(function (param) {
      paramEditor.appendChild(paramCard(param));
    });
    if (!(parsed.params || []).length) {
      const empty = document.createElement("p");
      empty.className = "muted";
      empty.textContent = "该命令没有识别到参数，将以原命令保存。";
      paramEditor.appendChild(empty);
    }
  }

  function collectParams() {
    const params = [];
    paramEditor.querySelectorAll(".param-card").forEach(function (card) {
      const original = (parsed.params || []).find(function (item) {
        return item.id === card.dataset.paramId;
      });
      if (!original) {
        return;
      }
      const raw = {};
      card.querySelectorAll("[data-field]").forEach(function (input) {
        const field = input.dataset.field;
        raw[field] = input.type === "checkbox" ? input.checked : input.value;
      });
      const param = Object.assign({}, original);
      param.key = String(raw.key || "").trim();
      param.label = String(raw.label || "").trim();
      param.type = String(raw.type || "text");
      param.path_kind = String(raw.path_kind || "any");
      param.description = String(raw.description || "");
      param.required = Boolean(raw.required);
      param.multiple = Boolean(raw.multiple);
      param.must_exist = Boolean(raw.must_exist);
      param.require_parent = Boolean(raw.require_parent);
      const choices = String(raw.choices || "")
        .split(",")
        .map(function (item) {
          return item.trim();
        })
        .filter(Boolean);
      param.choices = param.type === "select" ? choices : null;
      const defaultRaw = String(raw.default === undefined ? "" : raw.default);
      if (param.type === "boolean") {
        param.default = defaultRaw === "true" || defaultRaw === "on";
      } else if (param.multiple) {
        param.default = defaultRaw
          .split(/\r?\n/)
          .map(function (line) {
            return line.trim();
          })
          .filter(function (line) {
            return line !== "";
          });
      } else if (param.type === "number") {
        param.default = defaultRaw === "" ? null : Number(defaultRaw);
      } else {
        param.default = defaultRaw === "" ? null : defaultRaw;
      }
      params.push(param);
    });
    return params;
  }

  function renderWarnings(data) {
    warningsEl.textContent = "";
    (data.warnings || []).forEach(function (warning) {
      const line = document.createElement("div");
      line.textContent = warning;
      warningsEl.appendChild(line);
    });
    (data.dangerous || []).forEach(function (warning) {
      const line = document.createElement("div");
      line.textContent = warning;
      warningsEl.appendChild(line);
    });
    warningsEl.hidden = !(data.warnings || []).length && !(data.dangerous || []).length;
  }

  function renderNotes(data) {
    if (!notesEl) {
      return;
    }
    notesEl.textContent = "";
    (data.notes || []).forEach(function (note) {
      const line = document.createElement("div");
      line.textContent = note;
      notesEl.appendChild(line);
    });
    notesEl.hidden = !(data.notes || []).length;
  }

  function defaultScriptName(data) {
    let program = "";
    if (data.script) {
      program = String(data.script).split(/[\\/]/).pop();
    } else {
      program = String(data.executable || "").split("/").pop();
    }
    program = program.replace(/\.(py|sh|js|mjs|cjs|rb|pl)$/i, "");
    return program ? program + " 任务" : "任务";
  }

  async function doParse() {
    clearError();
    parsed = null;
    resultEl.hidden = true;
    const wantHelp = Boolean(introspectHelp && introspectHelp.checked);
    parseStatus.textContent = wantHelp ? "解析中（读取 --help）…" : "解析中…";
    parseButton.disabled = true;
    if (introspectHelp) {
      introspectHelp.disabled = true;
    }
    try {
      const cwdInput = document.getElementById("script-cwd");
      const cwdValue = cwdInput && cwdInput.value.trim() ? cwdInput.value.trim() : defaultCwd;
      const data = await TC.api("/api/v1/commands/parse", {
        method: "POST",
        body: {
          command: commandEl.value,
          cwd: cwdValue,
          introspect: wantHelp
        }
      });
      parsed = data;
      const recipeLabels = {
        rsync: "rsync 规则",
        python: "Python 脚本",
        shell: "Shell 脚本",
        node: "Node 脚本",
        generic: "通用模式"
      };
      recipeBadge.textContent = recipeLabels[data.recipe] || "通用模式";
      renderWarnings(data);
      renderNotes(data);
      renderSlots();
      renderParams();
      const nameInput = document.getElementById("script-name");
      if (!nameInput.value) {
        nameInput.value = defaultScriptName(data);
      }
      if (cwdInput && data.suggested_cwd) {
        cwdInput.value = data.suggested_cwd;
      } else if (cwdInput && !cwdInput.value) {
        cwdInput.value = defaultCwd;
      }
      const timeoutInput = document.getElementById("script-timeout");
      if (timeoutInput && !timeoutInput.value) {
        timeoutInput.value = String(defaultTimeout);
      }
      resultEl.hidden = false;
      parseStatus.textContent =
        "解析完成" + (data.suggested_cwd ? " · 已设置工作目录" : "");
    } catch (error) {
      showError(error.message);
      parseStatus.textContent = "";
    } finally {
      parseButton.disabled = false;
      if (introspectHelp) {
        introspectHelp.disabled = false;
      }
    }
  }

  async function save() {
    if (!parsed) {
      return;
    }
    clearError();
    saveButton.disabled = true;
    saveStatus.textContent = "保存中…";
    try {
      const name = document.getElementById("script-name").value.trim();
      if (!name) {
        throw new Error("脚本名称不能为空");
      }
      const cwd = document.getElementById("script-cwd").value.trim();
      if (!cwd) {
        throw new Error("工作目录不能为空");
      }
      const timeout = Number(document.getElementById("script-timeout").value);
      const params = collectParams();
      const script = await TC.api("/api/v1/scripts", {
        method: "POST",
        body: {
          name: name,
          description: document.getElementById("script-description").value,
          executable: parsed.executable,
          argv_template: parsed.argv_template,
          params: params,
          cwd: cwd,
          timeout_seconds: Number.isFinite(timeout) ? timeout : defaultTimeout,
          source_command: parsed.source_command,
          warnings: (parsed.warnings || []).concat(parsed.dangerous || [])
        }
      });
      window.location.href = "/scripts/" + script.id;
    } catch (error) {
      showError(error.message);
      saveStatus.textContent = "";
      saveButton.disabled = false;
    }
  }

  if (parseButton) {
    parseButton.addEventListener("click", doParse);
  }
  if (saveButton) {
    saveButton.addEventListener("click", save);
  }
  const chooseCwd = document.getElementById("choose-cwd");
  if (chooseCwd) {
    chooseCwd.addEventListener("click", function () {
      const input = document.getElementById("script-cwd");
      window.tcOpenPicker("directory", false, input.value || defaultCwd, function (paths) {
        input.value = paths[0];
      });
    });
  }
  if (commandEl) {
    commandEl.addEventListener("keydown", function (event) {
      if ((event.metaKey || event.ctrlKey) && event.key === "Enter") {
        doParse();
      }
    });
  }
})();
