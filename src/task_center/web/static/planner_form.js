(function () {
  "use strict";

  const WEEKDAYS = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"];
  const ROW_LABELS = ["6点", "9点", "12点", "15点", "18点", "21点"];
  const SLOT_MINUTES = 30;
  const SLOT_COUNT = 36;
  const START_MINUTES = 6 * 60;

  function pad(value) {
    return String(value).padStart(2, "0");
  }

  function parseIsoDate(value) {
    const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(value || ""));
    if (!match) {
      return null;
    }
    const date = new Date(Number(match[1]), Number(match[2]) - 1, Number(match[3]));
    return Number.isNaN(date.getTime()) ? null : date;
  }

  function formatIsoDate(date) {
    return date.getFullYear() + "-" + pad(date.getMonth() + 1) + "-" + pad(date.getDate());
  }

  function formatShortDate(date) {
    return pad(date.getMonth() + 1) + "-" + pad(date.getDate());
  }

  function addDays(date, days) {
    const result = new Date(date.getFullYear(), date.getMonth(), date.getDate());
    result.setDate(result.getDate() + days);
    return result;
  }

  function startOfWeek(date) {
    const weekday = date.getDay();
    return addDays(date, weekday === 0 ? -6 : 1 - weekday);
  }

  function sameDate(left, right) {
    return (
      left.getFullYear() === right.getFullYear() &&
      left.getMonth() === right.getMonth() &&
      left.getDate() === right.getDate()
    );
  }

  function weekdayLabel(date) {
    return WEEKDAYS[(date.getDay() + 6) % 7];
  }

  function parseTime(value) {
    const match = /^(\d{1,2}):(\d{2})$/.exec(String(value || "").trim());
    if (!match) {
      return null;
    }
    const hours = Number(match[1]);
    const minutes = Number(match[2]);
    if (minutes > 59 || hours > 24 || (hours === 24 && minutes !== 0)) {
      return null;
    }
    return hours * 60 + minutes;
  }

  function formatMinutes(total) {
    const hours = Math.floor(total / 60);
    const minutes = total % 60;
    return pad(hours) + ":" + pad(minutes);
  }

  function dispatchChange(input) {
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.dispatchEvent(new Event("change", { bubbles: true }));
  }

  function closeAllPopovers() {
    document.querySelectorAll("[data-picker-popover]").forEach(function (popover) {
      popover.hidden = true;
    });
    document.querySelectorAll("[data-picker-trigger]").forEach(function (trigger) {
      trigger.setAttribute("aria-expanded", "false");
    });
  }

  function positionPopover(popover, trigger) {
    popover.hidden = false;
    const rect = trigger.getBoundingClientRect();
    const width = popover.offsetWidth;
    const height = popover.offsetHeight;
    const margin = 12;
    let left = rect.left;
    if (left + width > window.innerWidth - margin) {
      left = window.innerWidth - width - margin;
    }
    if (left < margin) {
      left = margin;
    }
    let top = rect.bottom + 6;
    if (top + height > window.innerHeight - margin) {
      top = rect.top - height - 6;
    }
    if (top < margin) {
      top = margin;
    }
    popover.style.left = left + "px";
    popover.style.top = top + "px";
  }

  function openPopover(popover, trigger) {
    if (!popover) {
      return;
    }
    closeAllPopovers();
    positionPopover(popover, trigger);
    if (trigger) {
      trigger.setAttribute("aria-expanded", "true");
    }
  }

  function closePopover(popover, trigger) {
    if (popover) {
      popover.hidden = true;
    }
    if (trigger) {
      trigger.setAttribute("aria-expanded", "false");
    }
  }

  document.addEventListener(
    "click",
    function (event) {
      if (event.target.closest("[data-picker-popover]")) {
        return;
      }
      if (event.target.closest("[data-picker-trigger]")) {
        return;
      }
      closeAllPopovers();
    },
    true
  );

  document.addEventListener("keydown", function (event) {
    if (event.key === "Escape") {
      closeAllPopovers();
    }
  });

  window.addEventListener("resize", closeAllPopovers);

  function initDatePicker(form) {
    const root = form.querySelector("[data-date-picker]");
    const input = form.elements.namedItem("entry_date");
    const trigger = form.querySelector("[data-date-trigger]");
    const display = form.querySelector("[data-date-display]");
    const popover = form.querySelector("[data-date-popover]");
    if (!root || !input || !trigger || !display || !popover) {
      return null;
    }
    let viewStart = null;

    function updateDisplay() {
      const selected = parseIsoDate(input.value);
      display.textContent = selected
        ? formatIsoDate(selected) + " " + weekdayLabel(selected)
        : "选择日期";
    }

    function render() {
      const selected = parseIsoDate(input.value);
      if (!viewStart) {
        viewStart = startOfWeek(selected || new Date());
      }
      root.textContent = "";

      const head = document.createElement("div");
      head.className = "date-week-head";
      const previous = document.createElement("button");
      previous.type = "button";
      previous.className = "btn ghost small";
      previous.textContent = "←";
      previous.title = "上一周";
      previous.setAttribute("aria-label", "上一周");
      previous.addEventListener("click", function () {
        viewStart = addDays(viewStart, -7);
        render();
      });

      const range = document.createElement("span");
      range.className = "date-week-range";
      range.textContent =
        formatIsoDate(viewStart) + " ~ " + formatIsoDate(addDays(viewStart, 6));

      const next = document.createElement("button");
      next.type = "button";
      next.className = "btn ghost small";
      next.textContent = "→";
      next.title = "下一周";
      next.setAttribute("aria-label", "下一周");
      next.addEventListener("click", function () {
        viewStart = addDays(viewStart, 7);
        render();
      });

      head.append(previous, range, next);

      const grid = document.createElement("div");
      grid.className = "date-week-grid";
      WEEKDAYS.forEach(function (label, index) {
        const day = addDays(viewStart, index);
        const iso = formatIsoDate(day);
        const active = Boolean(selected) && sameDate(day, selected);
        const button = document.createElement("button");
        button.type = "button";
        button.className = "date-day" + (active ? " is-selected" : "");
        button.dataset.date = iso;
        button.setAttribute("aria-pressed", active ? "true" : "false");

        const dayName = document.createElement("span");
        dayName.className = "date-day-name";
        dayName.textContent = label;
        const dayNumber = document.createElement("span");
        dayNumber.className = "date-day-num";
        dayNumber.textContent = formatShortDate(day);
        button.append(dayName, dayNumber);
        button.addEventListener("click", function () {
          input.value = iso;
          dispatchChange(input);
          render();
          closePopover(popover, trigger);
        });
        grid.append(button);
      });

      root.append(head, grid);
      updateDisplay();
    }

    function sync() {
      const selected = parseIsoDate(input.value);
      viewStart = startOfWeek(selected || new Date());
      render();
      closePopover(popover, trigger);
    }

    trigger.addEventListener("click", function () {
      if (!popover.hidden) {
        closePopover(popover, trigger);
        return;
      }
      const selected = parseIsoDate(input.value);
      viewStart = startOfWeek(selected || new Date());
      render();
      openPopover(popover, trigger);
    });

    sync();
    return { sync: sync };
  }

  function initTimeGrid(form) {
    const root = form.querySelector("[data-time-grid]");
    const summary = form.querySelector("[data-time-summary]");
    const clear = form.querySelector("[data-time-clear]");
    const done = form.querySelector("[data-time-done]");
    const trigger = form.querySelector("[data-time-trigger]");
    const display = form.querySelector("[data-time-display]");
    const popover = form.querySelector("[data-time-popover]");
    const nativeStart = form.elements.namedItem("start_time");
    const nativeEnd = form.elements.namedItem("end_time");
    if (!root || !summary || !trigger || !display || !popover || !nativeStart || !nativeEnd) {
      return null;
    }
    // Native time inputs reject "24:00". Keep them as the no-JS fallback and
    // submit values through hidden inputs once the custom grid is active.
    const startInput = document.createElement("input");
    startInput.type = "hidden";
    startInput.name = "start_time";
    startInput.value = nativeStart.dataset.rawValue || nativeStart.value;
    const endInput = document.createElement("input");
    endInput.type = "hidden";
    endInput.name = "end_time";
    endInput.value = nativeEnd.dataset.rawValue || nativeEnd.value;
    nativeStart.removeAttribute("name");
    nativeEnd.removeAttribute("name");
    form.append(startInput, endInput);

    let startIndex = null;
    let endIndex = null;
    let awaitingEnd = false;
    let outOfRange = false;

    function updateDisplay() {
      if (startInput.value && endInput.value) {
        display.textContent = startInput.value + "–" + endInput.value;
      } else {
        display.textContent = "未设置";
      }
    }

    function updateSummary() {
      if (outOfRange) {
        summary.textContent =
          "当前时间 " +
          (startInput.value || "—") +
          "–" +
          (endInput.value || "—") +
          " 不在 6:00–24:00 的 30 分钟网格上";
        summary.classList.add("is-warning");
      } else if (startIndex === null || endIndex === null) {
        summary.textContent = "未选择时间段";
        summary.classList.remove("is-warning");
      } else {
        const startMinutes = START_MINUTES + SLOT_MINUTES * startIndex;
        const endMinutes = START_MINUTES + SLOT_MINUTES * (endIndex + 1);
        summary.textContent =
          formatMinutes(startMinutes) +
          "–" +
          formatMinutes(endMinutes) +
          (awaitingEnd ? "（再次点击选择结束）" : "");
        summary.classList.remove("is-warning");
      }
      if (clear) {
        clear.hidden = !(startInput.value || endInput.value);
      }
      updateDisplay();
    }

    function render() {
      root.textContent = "";
      for (let row = 0; row < ROW_LABELS.length; row += 1) {
        const rowNode = document.createElement("div");
        rowNode.className = "time-row";
        const label = document.createElement("span");
        label.className = "time-row-label";
        label.textContent = ROW_LABELS[row];
        const slots = document.createElement("div");
        slots.className = "time-slot-row";
        for (let column = 0; column < 6; column += 1) {
          const index = row * 6 + column;
          const slotStart = START_MINUTES + SLOT_MINUTES * index;
          const slotEnd = slotStart + SLOT_MINUTES;
          const button = document.createElement("button");
          button.type = "button";
          button.className = "time-dot";
          button.dataset.timeIndex = String(index);
          button.setAttribute(
            "aria-label",
            formatMinutes(slotStart) + "–" + formatMinutes(slotEnd)
          );
          if (
            startIndex !== null &&
            endIndex !== null &&
            index >= startIndex &&
            index <= endIndex
          ) {
            button.classList.add("is-selected");
            if (index === startIndex) {
              button.classList.add("is-start");
            }
            if (index === endIndex) {
              button.classList.add("is-end");
            }
          }
          button.addEventListener(
            "click",
            (function (slot) {
              return function () {
                choose(slot);
              };
            })(index)
          );
          slots.append(button);
        }
        rowNode.append(label, slots);
        root.append(rowNode);
      }
      updateSummary();
    }

    function writeInputs() {
      const startMinutes = START_MINUTES + SLOT_MINUTES * startIndex;
      const endMinutes = START_MINUTES + SLOT_MINUTES * (endIndex + 1);
      startInput.value = formatMinutes(startMinutes);
      endInput.value = formatMinutes(endMinutes);
      dispatchChange(startInput);
      dispatchChange(endInput);
    }

    function choose(index) {
      if (startIndex === null || !awaitingEnd) {
        startIndex = index;
        endIndex = index;
        awaitingEnd = true;
      } else {
        const first = Math.min(startIndex, index);
        const last = Math.max(startIndex, index);
        startIndex = first;
        endIndex = last;
        awaitingEnd = false;
      }
      outOfRange = false;
      writeInputs();
      render();
    }

    function sync() {
      startIndex = null;
      endIndex = null;
      awaitingEnd = false;
      outOfRange = false;
      const start = parseTime(startInput.value);
      const end = parseTime(endInput.value);
      if (start === null || end === null || start >= end) {
        if (startInput.value || endInput.value) {
          outOfRange = true;
        }
        render();
        closePopover(popover, trigger);
        return;
      }
      const startOffset = start - START_MINUTES;
      const endOffset = end - START_MINUTES;
      if (
        startOffset < 0 ||
        endOffset > SLOT_COUNT * SLOT_MINUTES ||
        startOffset % SLOT_MINUTES !== 0 ||
        endOffset % SLOT_MINUTES !== 0
      ) {
        outOfRange = true;
        render();
        closePopover(popover, trigger);
        return;
      }
      startIndex = Math.floor(startOffset / SLOT_MINUTES);
      endIndex = Math.ceil(endOffset / SLOT_MINUTES) - 1;
      if (
        startIndex < 0 ||
        startIndex >= SLOT_COUNT ||
        endIndex < 0 ||
        endIndex >= SLOT_COUNT
      ) {
        startIndex = null;
        endIndex = null;
        outOfRange = true;
      }
      render();
      closePopover(popover, trigger);
    }

    if (clear) {
      clear.addEventListener("click", function () {
        startInput.value = "";
        endInput.value = "";
        startIndex = null;
        endIndex = null;
        awaitingEnd = false;
        outOfRange = false;
        dispatchChange(startInput);
        dispatchChange(endInput);
        render();
      });
    }

    if (done) {
      done.addEventListener("click", function () {
        closePopover(popover, trigger);
      });
    }

    trigger.addEventListener("click", function () {
      if (!popover.hidden) {
        closePopover(popover, trigger);
        return;
      }
      render();
      openPopover(popover, trigger);
    });

    sync();
    return { sync: sync };
  }

  function normalizeTagValue(value) {
    const text = String(value || "").trim();
    if (!text) {
      return "";
    }
    const parts = text.split("/").map(function (part) {
      return part.trim();
    });
    const rawTop = parts[0];
    let top = rawTop;
    if (/^work$/i.test(rawTop) || rawTop === "工作") {
      top = "工作";
    } else if (/^life$/i.test(rawTop) || rawTop === "生活") {
      top = "生活";
    }
    const rest = parts.slice(1).join("/");
    return rest ? top + "/" + rest : top;
  }

  function initTagChips(form) {
    const input = form.elements.namedItem("tag_input");
    const container = form.querySelector("[data-tag-chips]");
    if (!input || !container) {
      return null;
    }

    function sync() {
      const current = normalizeTagValue(input.value);
      container.querySelectorAll("[data-tag-pick]").forEach(function (button) {
        const active =
          Boolean(current) &&
          normalizeTagValue(button.dataset.tagPick) === current;
        button.classList.toggle("is-active", active);
        button.setAttribute("aria-pressed", active ? "true" : "false");
      });
    }

    container.addEventListener("click", function (event) {
      const button = event.target.closest("[data-tag-pick]");
      if (!button) {
        return;
      }
      event.preventDefault();
      const value = button.dataset.tagPick || "";
      if (normalizeTagValue(input.value) === normalizeTagValue(value)) {
        input.value = "";
      } else {
        input.value = value;
      }
      dispatchChange(input);
      sync();
      input.focus();
    });
    input.addEventListener("input", sync);
    input.addEventListener("change", sync);
    sync();
    return { sync: sync };
  }

  function isoWeekLabel(date) {
    const target = new Date(date.getFullYear(), date.getMonth(), date.getDate());
    const dayNumber = (target.getDay() + 6) % 7;
    target.setDate(target.getDate() - dayNumber + 3);
    const isoYear = target.getFullYear();
    const firstThursday = new Date(isoYear, 0, 4);
    const firstDayNumber = (firstThursday.getDay() + 6) % 7;
    firstThursday.setDate(firstThursday.getDate() - firstDayNumber + 3);
    const week = 1 + Math.round((target - firstThursday) / (7 * 86400000));
    return isoYear + "-W" + pad(week);
  }

  function normalizeWeekInput(value) {
    const match = /^(\d{4})-W(\d{1,2})$/.exec(String(value || "").trim());
    if (!match) {
      return "";
    }
    const week = Number(match[2]);
    if (week < 1 || week > 53) {
      return "";
    }
    return match[1] + "-W" + pad(week);
  }

  function parseWeekMonday(value) {
    const normalized = normalizeWeekInput(value);
    if (!normalized) {
      return null;
    }
    const [yearText, weekText] = normalized.split("-W");
    const year = Number(yearText);
    const week = Number(weekText);
    const jan4 = new Date(year, 0, 4);
    const jan4Day = (jan4.getDay() + 6) % 7;
    const week1Monday = addDays(jan4, -jan4Day);
    const monday = addDays(week1Monday, (week - 1) * 7);
    return isoWeekLabel(monday) === normalized ? monday : null;
  }

  function initWeekPicker() {
    const root = document.querySelector("[data-week-picker]");
    if (!root) {
      return;
    }
    const input = root.querySelector('input[name="week"]');
    const trigger = root.querySelector("[data-week-toggle]");
    const popover = root.querySelector("[data-week-popover]");
    const calendar = root.querySelector("[data-week-calendar]");
    if (!input || !trigger || !popover || !calendar) {
      return;
    }
    let viewMonth = new Date(new Date().getFullYear(), new Date().getMonth(), 1);

    function render() {
      const selectedWeek = normalizeWeekInput(input.value);
      calendar.textContent = "";

      const head = document.createElement("div");
      head.className = "week-calendar-head";
      const previous = document.createElement("button");
      previous.type = "button";
      previous.className = "btn ghost small";
      previous.textContent = "←";
      previous.title = "上一月";
      previous.setAttribute("aria-label", "上一月");
      previous.addEventListener("click", function () {
        viewMonth = new Date(viewMonth.getFullYear(), viewMonth.getMonth() - 1, 1);
        render();
      });
      const title = document.createElement("span");
      title.className = "week-calendar-title";
      title.textContent = viewMonth.getFullYear() + "年" + (viewMonth.getMonth() + 1) + "月";
      const next = document.createElement("button");
      next.type = "button";
      next.className = "btn ghost small";
      next.textContent = "→";
      next.title = "下一月";
      next.setAttribute("aria-label", "下一月");
      next.addEventListener("click", function () {
        viewMonth = new Date(viewMonth.getFullYear(), viewMonth.getMonth() + 1, 1);
        render();
      });
      head.append(previous, title, next);

      const weekdays = document.createElement("div");
      weekdays.className = "week-calendar-weekdays";
      WEEKDAYS.forEach(function (label) {
        const node = document.createElement("span");
        node.textContent = label;
        weekdays.append(node);
      });

      const grid = document.createElement("div");
      grid.className = "week-calendar-grid";
      const first = new Date(viewMonth.getFullYear(), viewMonth.getMonth(), 1);
      const leading = (first.getDay() + 6) % 7;
      const start = addDays(first, -leading);
      for (let index = 0; index < 42; index += 1) {
        const day = addDays(start, index);
        const week = isoWeekLabel(day);
        const button = document.createElement("button");
        button.type = "button";
        button.className = "week-day";
        if (day.getMonth() !== viewMonth.getMonth()) {
          button.classList.add("is-outside");
        }
        if (week === selectedWeek) {
          button.classList.add("is-selected");
        }
        button.textContent = String(day.getDate());
        button.setAttribute("aria-label", formatIsoDate(day) + " " + week);
        button.addEventListener("click", function () {
          input.value = week;
          dispatchChange(input);
          render();
          closePopover(popover, trigger);
          input.focus();
        });
        grid.append(button);
      }

      calendar.append(head, weekdays, grid);
    }

    function syncFromInput() {
      const monday = parseWeekMonday(input.value);
      if (monday) {
        viewMonth = new Date(monday.getFullYear(), monday.getMonth(), 1);
      }
      render();
    }

    trigger.addEventListener("click", function () {
      if (!popover.hidden) {
        closePopover(popover, trigger);
        return;
      }
      syncFromInput();
      openPopover(popover, trigger);
    });
    input.addEventListener("input", syncFromInput);
    input.addEventListener("change", syncFromInput);

    window.TCWeekPicker = {
      sync: syncFromInput,
      close: function () {
        closePopover(popover, trigger);
      }
    };

    syncFromInput();
  }

  function initForm(form) {
    if (form.dataset.plannerFormReady === "1") {
      return;
    }
    const date = initDatePicker(form);
    const time = initTimeGrid(form);
    const tags = initTagChips(form);
    form.classList.add("is-enhanced");
    form.dataset.plannerFormReady = "1";
    form.__tcPlannerForm = {
      sync: function () {
        closeAllPopovers();
        if (date) {
          date.sync();
        }
        if (time) {
          time.sync();
        }
        if (tags) {
          tags.sync();
        }
      }
    };
  }

  window.TCPlannerForm = {
    sync: function (form) {
      if (!form) {
        return;
      }
      if (!form.__tcPlannerForm) {
        initForm(form);
      }
      if (form.__tcPlannerForm) {
        form.__tcPlannerForm.sync();
      }
    }
  };

  document.querySelectorAll("[data-planner-entry-form]").forEach(initForm);
  initWeekPicker();
})();
