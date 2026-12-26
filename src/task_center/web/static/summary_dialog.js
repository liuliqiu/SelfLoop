(function () {
  "use strict";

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
      "textarea:not([disabled]), input:not([type=hidden]):not([disabled]), select:not([disabled])"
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

  function initDialogs(root) {
    const scope = root || document;
    const dialogs = Array.from(scope.querySelectorAll("dialog.summary-dialog"));
    dialogs.forEach(function (dialog) {
      if (dialog.dataset.summaryDialogBound === "true") {
        return;
      }
      dialog.dataset.summaryDialogBound = "true";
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
    syncBodyLock();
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

  window.TCSummaryDialog = {
    init: initDialogs,
    show: show,
    hide: hide,
    syncBodyLock: syncBodyLock
  };

  initDialogs(document);
})();
