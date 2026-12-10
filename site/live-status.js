(function () {
  "use strict";
  var el = document.getElementById("live-status");
  if (!el) return;
  var cfg = window.MC_LIVE || {};
  var base = (cfg.apiBase || "").replace(/\/+$/, "");
  function set(state, text) {
    el.setAttribute("data-state", state);
    el.textContent = text;
  }
  if (!base) {
    set("static", "Live API: not configured \u00b7 showing static synthetic scenarios");
    return;
  }
  function refresh() {
    set("connecting", "Live API: connecting\u2026");
    fetch(base + "/health", { headers: { Accept: "application/json" } })
      .then(function (r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      })
      .then(function (h) {
        set(
          "live",
          "LIVE demo API \u00b7 env: " + (h.environment || "unknown") +
            " \u00b7 AI: " + (h.ai_provider_mode || "unknown") +
            " \u00b7 integrations: " + (h.integration_mode || "unknown") +
            " \u00b7 refreshed " + new Date().toLocaleTimeString()
        );
      })
      .catch(function (e) {
        set("error", "Live API unreachable (" + e.message + ") \u00b7 showing static synthetic scenarios \u00b7 checked " + new Date().toLocaleTimeString());
      });
  }
  refresh();
  setInterval(refresh, 60000);
})();
