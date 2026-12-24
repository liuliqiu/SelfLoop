(function () {
  "use strict";

  const dialogs = Array.from(document.querySelectorAll("dialog.accounts-dialog"));
  if (!dialogs.length) {
    return;
  }

  function syncBodyLock() {
    const open = document.querySelector("dialog[open]");
    document.body.classList.toggle("dialog-open", Boolean(open));
  }

  function show(dialog) {
    if (!dialog) {
      return;
    }
    if (typeof dialog.showModal === "function") {
      if (!dialog.open) {
        dialog.showModal();
      }
    } else {
      dialog.setAttribute("open", "");
    }
    syncBodyLock();
    const focusTarget = dialog.querySelector(
      "input:not([type=hidden]):not([disabled]), select:not([disabled]), textarea:not([disabled])"
    );
    if (focusTarget && typeof focusTarget.focus === "function") {
      focusTarget.focus();
    }
  }

  function hide(dialog) {
    if (!dialog) {
      return;
    }
    if (typeof dialog.close === "function") {
      dialog.close();
    } else {
      dialog.removeAttribute("open");
      syncBodyLock();
    }
  }

  document.addEventListener("click", function (event) {
    const target = event.target;
    if (!target || typeof target.closest !== "function") {
      return;
    }
    const opener = target.closest("[data-dialog-open]");
    if (opener) {
      event.preventDefault();
      const id = opener.getAttribute("data-dialog-open") || "";
      const dialog = id ? document.getElementById(id) : null;
      if (dialog) {
        show(dialog);
      }
      return;
    }
    const closer = target.closest("[data-close-dialog]");
    if (closer) {
      event.preventDefault();
      hide(closer.closest("dialog"));
    }
  });

  dialogs.forEach(function (dialog) {
    dialog.addEventListener("click", function (event) {
      if (event.target === dialog) {
        hide(dialog);
      }
    });
    dialog.addEventListener("close", syncBodyLock);
    dialog.addEventListener("cancel", function () {
      window.setTimeout(syncBodyLock, 0);
    });
  });

  dialogs.forEach(function (dialog) {
    if (dialog.dataset.openOnLoad === "true") {
      show(dialog);
    }
  });
})();
