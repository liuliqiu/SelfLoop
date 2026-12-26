(function () {
  "use strict";

  function createPhilosophyItem(title) {
    const item = document.createElement("li");
    item.setAttribute("data-philosophy-item", "");
    const input = document.createElement("input");
    input.name = "titles";
    input.maxLength = 40;
    input.setAttribute("aria-label", "复盘理念标题");
    input.placeholder = "新的理念标题";
    if (title) {
      input.value = title;
    }
    item.appendChild(input);
    const actions = document.createElement("span");
    actions.className = "row";
    actions.setAttribute("data-philosophy-actions", "");
    const buttons = [
      { action: "move", direction: "up", label: "↑", aria: "上移", title: "上移", cls: "btn small ghost" },
      { action: "move", direction: "down", label: "↓", aria: "下移", title: "下移", cls: "btn small ghost" },
      { action: "remove", label: "删除", aria: "删除这一项", title: "", cls: "btn small danger ghost" },
    ];
    buttons.forEach(function (spec) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = spec.cls;
      button.textContent = spec.label;
      button.setAttribute("aria-label", spec.aria);
      if (spec.title) {
        button.title = spec.title;
      }
      if (spec.action === "move") {
        button.setAttribute("data-philosophy-move", spec.direction);
      } else {
        button.setAttribute("data-philosophy-remove", "");
      }
      actions.appendChild(button);
    });
    item.appendChild(actions);
    return item;
  }

  function initPhilosophyForm() {
    const form = document.querySelector("[data-philosophy-form]");
    if (!form) {
      return;
    }
    const list = form.querySelector("[data-philosophy-list]");
    const addButton = form.querySelector("[data-philosophy-add]");
    if (!list || !addButton) {
      return;
    }
    addButton.addEventListener("click", function () {
      const item = createPhilosophyItem("");
      list.appendChild(item);
      const input = item.querySelector("input");
      if (input) {
        input.focus();
      }
    });
    list.addEventListener("click", function (event) {
      const target = event.target;
      if (!target || !target.closest) {
        return;
      }
      const item = target.closest("[data-philosophy-item]");
      if (!item || !list.contains(item)) {
        return;
      }
      const move = target.closest("[data-philosophy-move]");
      if (move) {
        const direction = move.getAttribute("data-philosophy-move");
        if (direction === "up" && item.previousElementSibling) {
          list.insertBefore(item, item.previousElementSibling);
          const input = item.querySelector("input");
          if (input) {
            input.focus();
          }
        } else if (direction === "down" && item.nextElementSibling) {
          list.insertBefore(item.nextElementSibling, item);
          const input = item.querySelector("input");
          if (input) {
            input.focus();
          }
        }
        return;
      }
      if (target.closest("[data-philosophy-remove]")) {
        // 至少保留一项复盘理念（服务端同样校验）。
        if (list.querySelectorAll("[data-philosophy-item]").length <= 1) {
          return;
        }
        item.remove();
      }
    });
  }

  function initGapActions() {
    document.querySelectorAll("[data-gap-now-form]").forEach(function (form) {
      if (form.getAttribute("data-gap-bound") === "1") {
        return;
      }
      form.setAttribute("data-gap-bound", "1");
      form.addEventListener("submit", function (event) {
        const textarea = document.querySelector(
          "[data-review-message-form] textarea[name='message']"
        );
        if (!textarea) {
          return;
        }
        // Progressive enhancement: focus the conversation composer with the
        // gap question prefilled so the user can answer directly instead of
        // only flipping the gap badge. No-JS still posts the real form.
        event.preventDefault();
        const question = form.getAttribute("data-gap-question") || "";
        const gapIndex = form.getAttribute("data-gap-index") || "";
        const prefix = question ? "关于「" + question + "」：" : "";
        const current = textarea.value.trim();
        if (!current) {
          textarea.value = prefix;
        } else if (current.indexOf(prefix) !== 0) {
          textarea.value = prefix + current;
        }
        const messageForm = textarea.closest("[data-review-message-form]") || document.querySelector(
          "[data-review-message-form]"
        );
        if (messageForm && gapIndex) {
          let hidden = messageForm.querySelector("input[name='gap_index']");
          if (!hidden) {
            hidden = document.createElement("input");
            hidden.type = "hidden";
            hidden.name = "gap_index";
            messageForm.appendChild(hidden);
          }
          hidden.value = gapIndex;
        }
        textarea.scrollIntoView({ block: "center" });
        textarea.focus();
        const end = textarea.value.length;
        if (typeof textarea.setSelectionRange === "function") {
          textarea.setSelectionRange(end, end);
        }
      });
    });
  }

  function initWorkbench() {
    const workspace = document.querySelector("[data-review-workspace]");
    if (!workspace) {
      return;
    }
    // View switch links use a plain GET navigation (no fetch, no AI call); keep
    // the "markdown" query param out of forms by only relying on server state.
    initGapActions();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", function () {
      initPhilosophyForm();
      initWorkbench();
    });
  } else {
    initPhilosophyForm();
    initWorkbench();
  }
})();
