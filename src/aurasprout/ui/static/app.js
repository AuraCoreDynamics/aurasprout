(function () {
  "use strict";

  var csrfToken = "";
  try {
    csrfToken = window.sessionStorage.getItem("aurasprout_csrf") || "";
  } catch (_) {}

  function setStatus(text, ok) {
    var el = document.getElementById("auth-status");
    if (!el) return;
    el.textContent = text;
    el.style.color = ok ? "#34d399" : "#fbbf24";
  }

  async function runAction(fn) {
    try {
      await fn();
    } catch (err) {
      setStatus("Action failed: " + (err && err.message ? err.message : String(err)), false);
    }
  }

  async function exchangeTokenIfPresent() {
    var hash = window.location.hash || "";
    var rawToken = hash.startsWith("#") ? hash.slice(1) : hash;
    if (!rawToken) {
      if (csrfToken) {
        try {
          await apiFetch("/api/v1/apps");
          setStatus("Authenticated (Loopback)", true);
          return true;
        } catch (_) {
          csrfToken = "";
        }
      }
      setStatus("Missing URL #token fragment", false);
      return false;
    }
    try {
      window.history.replaceState(null, document.title, window.location.pathname + window.location.search);
    } catch (_) {}

    var resp = await fetch("/api/v1/auth/session", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token: rawToken })
    });
    if (!resp.ok) {
      setStatus("Session authentication failed", false);
      return false;
    }
    var data = await resp.json();
    csrfToken = data.csrfToken || "";
    try {
      if (csrfToken) window.sessionStorage.setItem("aurasprout_csrf", csrfToken);
    } catch (_) {}
    setStatus("Authenticated (Loopback)", true);
    return true;
  }

  async function apiFetch(path, options) {
    var opts = Object.assign({ credentials: "same-origin" }, options || {});
    opts.headers = Object.assign({}, opts.headers || {}, {
      "X-CSRF-Token": csrfToken
    });
    var resp = await fetch(path, opts);
    if (!resp.ok) {
      var detail = "";
      try {
        var errJson = await resp.json();
        detail = errJson && (errJson.detail || errJson.error) ? (": " + (errJson.detail || errJson.error)) : "";
      } catch (_) {}
      throw new Error("HTTP " + resp.status + " on " + path + detail);
    }
    return resp.json();
  }

  function escapeHtml(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function formatStateBadge(state) {
    var s = String(state || "Unknown");
    var cls = "badge-stopped";
    if (s === "Running" || s === "Active") cls = "badge-running";
    else if (s === "Crashed" || s === "ConflictPending") cls = "badge-crashed";
    return "<span class='badge " + cls + "'>" + escapeHtml(s) + "</span>";
  }

  function formatDuration(sec) {
    if (sec == null) return "-";
    var s = Math.max(0, Math.floor(Number(sec)));
    if (s < 60) return s + "s";
    var m = Math.floor(s / 60);
    if (m < 60) return m + "m " + (s % 60) + "s";
    var h = Math.floor(m / 60);
    return h + "h " + (m % 60) + "m";
  }

  var selectedAppId = "";
  var activeLogProcessId = "";

  async function refreshAll() {
    await Promise.all([
      loadApps(),
      loadSources(),
      loadCatalog(),
      loadRuntimes(),
      loadProcesses()
    ]);
    if (selectedAppId) {
      await loadAppDetails(selectedAppId);
    }
    if (activeLogProcessId) {
      await loadProcessLogs(activeLogProcessId);
    }
  }

  async function loadProcessLogs(processId) {
    var panel = document.getElementById("process-logs-panel");
    var titleEl = document.getElementById("process-logs-title");
    var outEl = document.getElementById("process-logs-stdout");
    var errEl = document.getElementById("process-logs-stderr");
    if (!panel || !outEl || !errEl) return;
    activeLogProcessId = processId;
    panel.style.display = "block";
    try {
      var data = await apiFetch("/api/v1/processes/" + encodeURIComponent(processId) + "/logs?tail=250");
      if (titleEl) {
        titleEl.textContent = "Logs: " + (data.appId || "") + " / " + (data.masId || processId) +
          " (PID " + (data.pid != null ? data.pid : "-") + " · " + (data.state || "") + ")";
      }
      outEl.textContent = (data.stdout && data.stdout.length) ? data.stdout.join("\n") : "(no stdout captured)";
      errEl.textContent = (data.stderr && data.stderr.length) ? data.stderr.join("\n") : "(no stderr captured)";
    } catch (err) {
      if (titleEl) titleEl.textContent = "Logs unavailable for " + processId;
      outEl.textContent = err.message || String(err);
      errEl.textContent = "";
    }
  }

  async function loadProcesses() {
    var box = document.getElementById("processes-list");
    if (!box) return;
    var data = await apiFetch("/api/v1/processes");
    var procs = data.processes || [];
    if (!procs.length) {
      box.textContent = "No managed processes recorded yet.";
      return;
    }
    var html = "<table><tr><th>Kind</th><th>App</th><th>Target</th><th>PID</th><th>Port</th><th>State</th><th>Uptime / Exit</th><th>RSS</th><th>Actions</th></tr>";
    procs.forEach(function (p) {
      var target = p.kind === "entrypoint" ? (p.entryPoint || p.masId) : p.masId;
      var timing = p.state === "Running"
        ? formatDuration(p.uptimeSeconds)
        : (p.exitCode != null ? ("exit " + p.exitCode) : "-");
      var rss = p.rssMb != null ? (Number(p.rssMb).toFixed(1) + " MB") : "-";
      var isRunning = p.state === "Running";
      var actions = "<button class='secondary' data-proc-logs='" + escapeHtml(p.processId) + "'>Logs</button>";
      if (isRunning) {
        actions += "<button class='warn' data-proc-stop='" + escapeHtml(p.processId) + "'>Stop</button>" +
          "<button class='danger' data-proc-kill='" + escapeHtml(p.processId) + "'>Kill Tree</button>";
      } else {
        actions += "<button data-proc-restart='" + escapeHtml(p.processId) + "'>Restart</button>";
      }
      html += "<tr><td>" + escapeHtml(p.kind) + "</td><td><strong>" + escapeHtml(p.appId) +
        "</strong></td><td><code>" + escapeHtml(target) + "</code></td><td>" +
        escapeHtml(p.pid != null ? p.pid : "-") + "</td><td>" +
        escapeHtml(p.port != null ? p.port : "-") + "</td><td>" +
        formatStateBadge(p.state) + "</td><td>" + escapeHtml(timing) + "</td><td>" +
        escapeHtml(rss) + "</td><td>" + actions + "</td></tr>";
    });
    box.innerHTML = html + "</table>";

    box.querySelectorAll("[data-proc-logs]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        runAction(async function () {
          await loadProcessLogs(btn.dataset.procLogs);
        });
      });
    });
    box.querySelectorAll("[data-proc-stop]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        runAction(async function () {
          await apiFetch("/api/v1/processes/" + encodeURIComponent(btn.dataset.procStop) + "/stop", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ force: false })
          });
          setStatus("Stopped process " + btn.dataset.procStop, true);
          await refreshAll();
        });
      });
    });
    box.querySelectorAll("[data-proc-kill]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        runAction(async function () {
          await apiFetch("/api/v1/processes/" + encodeURIComponent(btn.dataset.procKill) + "/stop", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ force: true })
          });
          setStatus("Killed process tree " + btn.dataset.procKill, true);
          await refreshAll();
        });
      });
    });
    box.querySelectorAll("[data-proc-restart]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        runAction(async function () {
          await apiFetch("/api/v1/processes/" + encodeURIComponent(btn.dataset.procRestart) + "/restart", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({})
          });
          setStatus("Restarted process " + btn.dataset.procRestart, true);
          await refreshAll();
        });
      });
    });
  }

  async function loadAppDetails(appId) {
    var box = document.getElementById("app-details");
    if (!box) return;
    selectedAppId = appId;
    try {
      var d = await apiFetch("/api/v1/apps/" + encodeURIComponent(appId));
      var eps = d.guiEntryPoints || [];
      var svcs = d.services || [];
      var html = "<div style='margin-bottom:0.75rem;'>" +
        "<strong>" + escapeHtml(d.name) + "</strong> (<code>" + escapeHtml(d.appId) + "</code> v" + escapeHtml(d.version) +
        " &middot; channel: " + escapeHtml(d.channel) + " &middot; port: " + escapeHtml(d.port) + ")<br/>" +
        "<span class='muted'>" + escapeHtml(d.description || "No description.") + "</span><br/>" +
        "<span class='muted'>Install Path: <code>" + escapeHtml(d.installPath) + "</code> &middot; MVenv: <code>" +
        escapeHtml(d.mvenvName || "-") + "</code></span></div>";

      html += "<div class='toolbar-inline'>" +
        "<h3 style='font-size:0.95rem;margin:0;'>GUI Entry Points (" + eps.length + ")</h3>" +
        "<label>Port <input id='ep-port-input' type='number' value='" + escapeHtml(d.port || 8000) + "' style='width:88px;' /></label>" +
        "<label>Extra Args <input id='ep-args-input' type='text' placeholder='--reload' style='width:180px;' /></label>" +
        "</div>";
      if (eps.length) {
        html += "<table><tr><th>Name</th><th>Context</th><th>Command</th><th>Description</th><th>Launch</th></tr>";
        eps.forEach(function (ep) {
          html += "<tr><td><strong>" + escapeHtml(ep.name) + "</strong></td><td>" +
            escapeHtml(ep.context) + "</td><td><code>" + escapeHtml(ep.entryCommand) + "</code></td><td>" +
            escapeHtml(ep.description || "") + "</td><td><button data-launch-ep='" + escapeHtml(ep.name) +
            "'>Launch</button></td></tr>";
        });
        html += "</table>";
      } else {
        html += "<div class='muted'>No GUI entry points declared.</div>";
      }

      if (svcs.length) {
        html += "<h3 style='font-size:0.95rem;margin:0.85rem 0 0.4rem 0;'>MAS Services (" + svcs.length + ")</h3>";
        html += "<table><tr><th>MAS ID</th><th>Declared Mode</th><th>Runtime</th><th>Live State</th><th>PID</th><th>Actions</th></tr>";
        svcs.forEach(function (s) {
          var liveState = s.liveState || s.state || "Stopped";
          var isRunning = Boolean(s.running || liveState === "Running");
          var btns = "";
          if (isRunning) {
            btns += "<button class='warn' data-svc-stop='" + escapeHtml(s.masId) + "'>Stop</button>" +
              "<button class='danger' data-svc-kill='" + escapeHtml(s.masId) + "'>Kill</button>" +
              "<button class='secondary' data-svc-restart='" + escapeHtml(s.masId) + "'>Restart</button>";
          } else {
            btns += "<button class='ok' data-svc-start='" + escapeHtml(s.masId) + "' data-local='true'>Start</button>";
          }
          if (s.processId) {
            btns += "<button class='secondary' data-svc-logs='" + escapeHtml(s.processId) + "'>Logs</button>";
          }
          html += "<tr><td><code>" + escapeHtml(s.masId) + "</code></td><td>" + escapeHtml(s.mode) +
            "</td><td>" + escapeHtml(s.runtime) +
            "</td><td>" + formatStateBadge(liveState) + "</td><td>" +
            escapeHtml(s.pid != null ? s.pid : "-") + "</td><td>" + btns + "</td></tr>";
        });
        html += "</table>";
      }
      box.innerHTML = html;
      box.querySelectorAll("[data-launch-ep]").forEach(function (btn) {
        btn.addEventListener("click", function () {
          runAction(async function () {
            var pEl = document.getElementById("ep-port-input");
            var aEl = document.getElementById("ep-args-input");
            var payload = { entrypointName: btn.dataset.launchEp };
            if (pEl && pEl.value.trim()) payload.port = Number(pEl.value.trim());
            if (aEl && aEl.value.trim()) payload.extraArgs = aEl.value.trim();
            var res = await apiFetch("/api/v1/apps/" + encodeURIComponent(d.appId) + "/launch", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify(payload)
            });
            setStatus("Launched " + d.appId + " (" + btn.dataset.launchEp + ") PID " + res.pid, true);
            await refreshAll();
          });
        });
      });
      box.querySelectorAll("[data-svc-start]").forEach(function (btn) {
        btn.addEventListener("click", function () {
          runAction(async function () {
            var pEl = document.getElementById("ep-port-input");
            var payload = { allowLocalOverride: btn.dataset.local === "true" };
            if (pEl && pEl.value.trim()) payload.port = Number(pEl.value.trim());
            var res = await apiFetch(
              "/api/v1/apps/" + encodeURIComponent(d.appId) + "/services/" + encodeURIComponent(btn.dataset.svcStart) + "/start",
              {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(payload)
              }
            );
            setStatus("Started service " + btn.dataset.svcStart + " (PID " + (res.process ? res.process.pid : "-") + ")", true);
            await refreshAll();
          });
        });
      });
      box.querySelectorAll("[data-svc-stop]").forEach(function (btn) {
        btn.addEventListener("click", function () {
          runAction(async function () {
            await apiFetch(
              "/api/v1/apps/" + encodeURIComponent(d.appId) + "/services/" + encodeURIComponent(btn.dataset.svcStop) + "/stop",
              {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ force: false })
              }
            );
            setStatus("Stopped service " + btn.dataset.svcStop, true);
            await refreshAll();
          });
        });
      });
      box.querySelectorAll("[data-svc-kill]").forEach(function (btn) {
        btn.addEventListener("click", function () {
          runAction(async function () {
            await apiFetch(
              "/api/v1/apps/" + encodeURIComponent(d.appId) + "/services/" + encodeURIComponent(btn.dataset.svcKill) + "/stop",
              {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ force: true })
              }
            );
            setStatus("Killed service " + btn.dataset.svcKill, true);
            await refreshAll();
          });
        });
      });
      box.querySelectorAll("[data-svc-restart]").forEach(function (btn) {
        btn.addEventListener("click", function () {
          runAction(async function () {
            await apiFetch(
              "/api/v1/apps/" + encodeURIComponent(d.appId) + "/services/" + encodeURIComponent(btn.dataset.svcRestart) + "/restart",
              {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ allowLocalOverride: true })
              }
            );
            setStatus("Restarted service " + btn.dataset.svcRestart, true);
            await refreshAll();
          });
        });
      });
      box.querySelectorAll("[data-svc-logs]").forEach(function (btn) {
        btn.addEventListener("click", function () {
          runAction(async function () {
            await loadProcessLogs(btn.dataset.svcLogs);
          });
        });
      });
    } catch (err) {
      box.textContent = "Could not load details for " + appId + ": " + err.message;
    }
  }

  async function loadApps() {
    var box = document.getElementById("apps-list");
    var data = await apiFetch("/api/v1/apps");
    var apps = data.apps || [];
    if (!apps.length) {
      box.textContent = "No applications installed yet.";
      return;
    }
    var html = "<table><tr><th>App</th><th>Version</th><th>MVenv</th><th>Actions</th></tr>";
    apps.forEach(function (a) {
      html += "<tr><td><strong>" + escapeHtml(a.name) + "</strong></td><td>" +
        escapeHtml(a.version) + "</td><td>" + escapeHtml(a.mvenvName || "-") +
        "</td><td><button data-details='" + escapeHtml(a.appId) + "'>Details</button>" +
        "<button data-launch='" + escapeHtml(a.appId) + "'>Launch</button>" +
        "<button class='danger' data-uninstall='" + escapeHtml(a.appId) + "'>Uninstall</button></td></tr>";
    });
    box.innerHTML = html + "</table>";
    box.querySelectorAll("[data-details]").forEach(function (btn) {
      btn.addEventListener("click", async function () {
        await loadAppDetails(btn.dataset.details);
      });
    });
    box.querySelectorAll("[data-launch]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        runAction(async function () {
          await apiFetch("/api/v1/apps/" + encodeURIComponent(btn.dataset.launch) + "/launch", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({})
          });
          await refreshAll();
        });
      });
    });
    box.querySelectorAll("[data-uninstall]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        runAction(async function () {
          await apiFetch("/api/v1/apps/" + encodeURIComponent(btn.dataset.uninstall), { method: "DELETE" });
          if (selectedAppId === btn.dataset.uninstall) selectedAppId = "";
          await refreshAll();
        });
      });
    });
  }

  async function loadSources() {
    var box = document.getElementById("sources-list");
    if (!box) return;
    var data = await apiFetch("/api/v1/catalog/sources");
    var sources = data.sources || [];
    if (!sources.length) {
      box.textContent = "No catalogs connected.";
      return;
    }
    var html = "<table><tr><th>Label</th><th>Source</th><th>Action</th></tr>";
    sources.forEach(function (s) {
      html += "<tr><td>" + escapeHtml(s.label || s.url) + (s.isDefault ? " <em>(default)</em>" : "") +
        "</td><td><code>" + escapeHtml(s.url) + "</code></td><td><button class='danger' data-rm-src='" +
        escapeHtml(s.url) + "'>Remove</button></td></tr>";
    });
    box.innerHTML = html + "</table>";
    box.querySelectorAll("[data-rm-src]").forEach(function (btn) {
      btn.addEventListener("click", async function () {
        await apiFetch("/api/v1/catalog/sources?url=" + encodeURIComponent(btn.dataset.rmSrc), { method: "DELETE" });
        await refreshAll();
      });
    });
  }

  async function loadCatalog() {
    var box = document.getElementById("catalog-list");
    var qEl = document.getElementById("catalog-search");
    var q = qEl ? qEl.value.trim() : "";
    var data = await apiFetch("/api/v1/catalog" + (q ? ("?q=" + encodeURIComponent(q)) : ""));
    var apps = data.apps || [];
    if (!apps.length) {
      box.textContent = "Catalog empty.";
      return;
    }
    var html = "<table><tr><th>App</th><th>Latest</th><th>Channel</th><th>Action</th></tr>";
    apps.forEach(function (c) {
      html += "<tr><td>" + escapeHtml(c.displayName || c.name) + "</td><td>" +
        escapeHtml(c.latestVersion) + "</td><td>" + escapeHtml(c.channel) +
        "</td><td><button data-install='" + escapeHtml(c.appId) + "'>Install</button></td></tr>";
    });
    box.innerHTML = html + "</table>";
    box.querySelectorAll("[data-install]").forEach(function (btn) {
      btn.addEventListener("click", async function () {
        await apiFetch("/api/v1/apps/install", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ appId: btn.dataset.install })
        });
        await refreshAll();
      });
    });
  }

  async function loadRuntimes() {
    var box = document.getElementById("runtimes-list");
    var data = await apiFetch("/api/v1/runtimes");
    var runtimes = data.runtimes || [];
    if (!runtimes.length) {
      box.textContent = "No runtimes discovered.";
      return;
    }
    var html = "<table><tr><th>Name</th><th>Type</th><th>Version</th><th>Executable</th></tr>";
    runtimes.forEach(function (r) {
      html += "<tr><td>" + escapeHtml(r.name) + "</td><td>" +
        (r.isMvenv ? "Sovereign MVenv" : "Host Python") + "</td><td>" +
        escapeHtml(r.version) + "</td><td><code>" + escapeHtml(r.pythonExecutable) + "</code></td></tr>";
    });
    box.innerHTML = html + "</table>";
  }

  document.addEventListener("DOMContentLoaded", async function () {
    var searchBtn = document.getElementById("btn-refresh-catalog");
    if (searchBtn) {
      searchBtn.addEventListener("click", loadCatalog);
    }
    var attachBtn = document.getElementById("btn-attach-source");
    if (attachBtn) {
      attachBtn.addEventListener("click", async function () {
        var inp = document.getElementById("catalog-source-url");
        var url = inp ? inp.value.trim() : "";
        if (!url) return;
        await apiFetch("/api/v1/catalog/sources", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ url: url, label: url })
        });
        inp.value = "";
        await refreshAll();
      });
    }
    var refreshProcsBtn = document.getElementById("btn-refresh-procs");
    if (refreshProcsBtn) {
      refreshProcsBtn.addEventListener("click", function () {
        runAction(async function () {
          await loadProcesses();
          if (selectedAppId) await loadAppDetails(selectedAppId);
        });
      });
    }
    var clearProcsBtn = document.getElementById("btn-clear-procs");
    if (clearProcsBtn) {
      clearProcsBtn.addEventListener("click", function () {
        runAction(async function () {
          await apiFetch("/api/v1/processes/clear", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({})
          });
          await loadProcesses();
        });
      });
    }
    var refreshLogsBtn = document.getElementById("btn-refresh-logs");
    if (refreshLogsBtn) {
      refreshLogsBtn.addEventListener("click", function () {
        if (activeLogProcessId) {
          runAction(async function () { await loadProcessLogs(activeLogProcessId); });
        }
      });
    }
    var closeLogsBtn = document.getElementById("btn-close-logs");
    if (closeLogsBtn) {
      closeLogsBtn.addEventListener("click", function () {
        activeLogProcessId = "";
        var panel = document.getElementById("process-logs-panel");
        if (panel) panel.style.display = "none";
      });
    }
    window.setInterval(function () {
      var chk = document.getElementById("auto-refresh-procs");
      if (!chk || !chk.checked || !csrfToken) return;
      loadProcesses().catch(function () {});
      if (selectedAppId) loadAppDetails(selectedAppId).catch(function () {});
      if (activeLogProcessId) loadProcessLogs(activeLogProcessId).catch(function () {});
    }, 2500);
    if (await exchangeTokenIfPresent()) {
      await refreshAll();
    }
  });
})();

