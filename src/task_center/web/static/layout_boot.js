(function () {
  "use strict";

  try {
    if (window.localStorage.getItem("tc.sidebar.collapsed") === "1") {
      document.documentElement.classList.add("sidebar-collapsed");
    }
  } catch (error) {
    /* storage can be unavailable in private contexts */
  }
})();
