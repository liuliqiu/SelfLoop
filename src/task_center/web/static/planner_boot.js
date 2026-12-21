(function () {
  "use strict";

  const raw = window.location.hash.replace(/^#/, "");
  if (!raw) {
    return;
  }
  const params = new URLSearchParams(raw);
  if (!params.get("week") && !params.get("tag")) {
    return;
  }
  document.documentElement.classList.add("planner-hash-pending");
  window.setTimeout(function () {
    document.documentElement.classList.remove("planner-hash-pending");
  }, 4000);
})();
