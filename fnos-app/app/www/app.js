(function () {
  "use strict";

  var versionEl = document.getElementById("version");
  var healthEl = document.getElementById("health");

  function setHealth(text, ok) {
    healthEl.textContent = text;
    healthEl.classList.remove("ok", "bad");
    healthEl.classList.add(ok ? "ok" : "bad");
  }

  // Relative URL works both behind the unified gateway
  // (/app/pvestorage-lab/healthz) and for direct socket access (/healthz).
  fetch("healthz", { cache: "no-store" })
    .then(function (response) {
      if (!response.ok) {
        throw new Error("HTTP " + response.status);
      }
      return response.json();
    })
    .then(function (data) {
      if (data.version) {
        versionEl.textContent = data.version;
      } else {
        versionEl.textContent = "unknown";
      }
      var ok = data.status === "ok";
      setHealth(ok ? "healthy" : data.status, ok);
    })
    .catch(function () {
      versionEl.textContent = "unknown";
      setHealth("unreachable", false);
    });
})();
