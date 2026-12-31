(function () {
  "use strict";

  var csrfToken = "";
  var bridgeReady = false;
  var activePage = "apps";
  var activeAppSubtab = "overview";
  var activeRuntimeTab = "mvenvs";
  var activeCatalogTab = "browse";
  var pipAuditStatus = { state: "idle", current: 0, total: 0, message: "", report: null };
  var pipAuditGroupBy = "app";
  var pipAuditPollTimer = null;
  var pipConfirmAction = null;
  var selectedAppId = "";
  var selectedCatalogAppId = "";
  var activeLogProcessId = "";
  var cachedApps = [];
  var cachedAppDetails = {};
  var cachedCatalogApps = [];
  var cachedCatalogErrors = [];
  var cachedProcesses = [];
  var cachedMasRows = [];
  var cachedRuntimes = [];
  var cachedDoctorReport = null;
  var cachedOperations = [];
  var selectedOperationId = "";
  var opsPollTimer = null;
  var activeInstallJob = null;
  var installModalOpen = false;
  var manualBusyLabel = "";

  try {
    csrfToken = window.sessionStorage.getItem("aurasprout_csrf") || "";
  } catch (_) {}

  function hasPywebview() {
    return Boolean(
      window.pywebview &&
      window.pywebview.api &&
      typeof window.pywebview.api.request === "function"
    );
  }

  function waitForBridge() {
    if (hasPywebview()) return Promise.resolve(true);
    if (window.location.protocol === "http:" || window.location.protocol === "https:") {
      return Promise.resolve(false);
    }
    return new Promise(function (resolve) {
      var done = false;
      function finish(val) {
        if (done) return;
        done = true;
        resolve(val);
      }
      window.addEventListener("pywebviewready", function () { finish(true); }, { once: true });
      window.setTimeout(function () { finish(hasPywebview()); }, 600);
    });
  }

  function setConnStatus(text, ok) {
    var pill = document.getElementById("conn-pill");
    var label = document.getElementById("auth-status");
    if (label) label.textContent = text;
    if (pill) pill.classList.toggle("ok", Boolean(ok));
  }

  function showToast(message, isError) {
    var container = document.getElementById("toast-container");
    if (!container) return;
    var el = document.createElement("div");
    el.className = "toast" + (isError ? " err" : "");
    var msgSpan = document.createElement("span");
    msgSpan.textContent = message;
    var closeBtn = document.createElement("button");
    closeBtn.className = "ghost btn-xs";
    closeBtn.type = "button";
    closeBtn.textContent = "×";
    closeBtn.style.height = "20px";
    closeBtn.style.padding = "0 6px";
    closeBtn.addEventListener("click", function () { el.remove(); });
    el.appendChild(msgSpan);
    el.appendChild(closeBtn);
    container.appendChild(el);
    window.setTimeout(function () {
      if (el.parentNode) el.remove();
    }, isError ? 6000 : 3500);
  }

  function compareVersions(a, b) {
    var pa = String(a || "0").replace(/-/g, ".").split(".");
    var pb = String(b || "0").replace(/-/g, ".").split(".");
    var len = Math.max(pa.length, pb.length);
    for (var i = 0; i < len; i++) {
      var ta = pa[i] || "0";
      var tb = pb[i] || "0";
      var na = /^\d+$/.test(ta) ? Number(ta) : NaN;
      var nb = /^\d+$/.test(tb) ? Number(tb) : NaN;
      if (!isNaN(na) && !isNaN(nb)) {
        if (na !== nb) return na > nb ? 1 : -1;
      } else if (ta !== tb) {
        return ta > tb ? 1 : -1;
      }
    }
    return 0;
  }

  function getAvailableUpdate(appRec) {
    if (!appRec || !appRec.appId) return null;
    var catEntry = cachedCatalogApps.find(function (c) { return c.appId === appRec.appId; });
    if (!catEntry || !catEntry.latestVersion) return null;
    if (compareVersions(catEntry.latestVersion, appRec.version) > 0) {
      return catEntry;
    }
    return null;
  }

  function showRestartBanner(version) {
    var banner = document.getElementById("restart-banner");
    var textEl = document.getElementById("restart-banner-text");
    if (textEl) {
      textEl.textContent = "AuraSprout" + (version ? (" v" + version) : "") + " updated — restart to apply";
    }
    if (banner) {
      banner.style.display = "inline-flex";
    }
  }

  function setBusy(active, label) {
    manualBusyLabel = active ? (label || "Working...") : "";
    updateBusyBanner();
  }

  function updateBusyBanner() {
    var banner = document.getElementById("busy-banner");
    var textEl = document.getElementById("busy-banner-text");
    var hintEl = document.getElementById("busy-banner-hint");
    var runningOps = cachedOperations.filter(function (j) { return j.status === "running"; });
    var isActive = runningOps.length > 0 || Boolean(manualBusyLabel);
    var displayText = manualBusyLabel;
    if (runningOps.length === 1) {
      var j = runningOps[0];
      var steps = Array.isArray(j.steps) ? j.steps : [];
      var doneCount = steps.filter(function (s) { return s.status === "completed"; }).length;
      var elapsed = j.startedAt ? Math.max(0, Math.round(Date.now() / 1000 - j.startedAt)) : 0;
      var stepPart = j.currentStep ? (": " + j.currentStep) : "";
      var progPart = steps.length > 0 ? (doneCount + "/" + steps.length + " · ") : "";
      displayText = "Installing " + (j.appId || "application") + stepPart + " (" + progPart + elapsed + "s)";
    } else if (runningOps.length > 1) {
      var names = runningOps.map(function (j) { return j.appId || "app"; }).join(", ");
      displayText = runningOps.length + " operations running (" + names + ")";
    }
    if (textEl && displayText) textEl.textContent = displayText;
    if (banner) {
      banner.classList.toggle("active", isActive);
      banner.classList.toggle("clickable", runningOps.length > 0 || Boolean(activeInstallJob));
    }
    if (hintEl) {
      var showHint = runningOps.length > 0 || Boolean(activeInstallJob);
      hintEl.textContent = runningOps.length > 0 ? "Click to view Operations" : "Click to view progress";
      hintEl.style.display = showHint ? "inline" : "none";
    }
  }

  function openInstallModal() {
    if (!activeInstallJob) return;
    installModalOpen = true;
    var modal = document.getElementById("install-progress-modal");
    if (modal) modal.classList.add("open");
    renderInstallModal();
  }

  function closeInstallModal() {
    installModalOpen = false;
    var modal = document.getElementById("install-progress-modal");
    if (modal) modal.classList.remove("open");
    if (activeInstallJob && activeInstallJob.data && activeInstallJob.data.status !== "running") {
      activeInstallJob = null;
    }
  }

  function renderInstallModal() {
    if (!installModalOpen || !activeInstallJob) return;
    var data = activeInstallJob.data || {};
    var steps = Array.isArray(data.steps) ? data.steps : [];
    var status = data.status || "running";
    var started = activeInstallJob.started || Date.now();
    var finishedMs = data.finishedAt ? data.finishedAt * 1000 : Date.now();
    var elapsed = Math.max(0, Math.round((finishedMs - started) / 1000));

    var titleEl = document.getElementById("install-modal-title");
    var badgeEl = document.getElementById("install-modal-badge");
    var summaryEl = document.getElementById("install-modal-summary");
    var elapsedEl = document.getElementById("install-modal-elapsed");
    var barEl = document.getElementById("install-modal-bar");
    var listEl = document.getElementById("install-modal-steps");
    var dismissBtn = document.getElementById("btn-dismiss-install-modal");

    if (titleEl) {
      titleEl.textContent = activeInstallJob.label || ("Installing " + (data.appId || "application"));
    }
    if (badgeEl) {
      badgeEl.className = "badge" + (status === "succeeded" ? " ok" : (status === "failed" ? " err" : ""));
      badgeEl.textContent = status === "succeeded" ? "Completed" : (status === "failed" ? "Failed" : "Running");
    }
    var completedCount = steps.filter(function (s) { return s.status === "completed"; }).length;
    var totalCount = steps.length;
    var pct = totalCount > 0 ? Math.round((completedCount / totalCount) * 100) : (status === "succeeded" ? 100 : 10);
    if (status === "succeeded") pct = 100;

    if (summaryEl) {
      if (status === "failed") {
        var logNote = data.logFile ? (" (Log: " + data.logFile + ")") : "";
        summaryEl.textContent = (data.error || data.message || "Installation failed") + logNote;
      } else if (totalCount > 0) {
        summaryEl.textContent = completedCount + " of " + totalCount + " steps completed";
      } else {
        summaryEl.textContent = data.message || "Preparing installation...";
      }
    }
    if (elapsedEl) elapsedEl.textContent = elapsed + "s";
    if (barEl) {
      barEl.style.width = pct + "%";
      barEl.className = "progress-fill" + (status === "succeeded" ? " succeeded" : (status === "failed" ? " failed" : ""));
    }
    if (dismissBtn) {
      dismissBtn.textContent = status === "running" ? "Hide" : "Close";
    }
    if (listEl) {
      listEl.innerHTML = "";
      if (steps.length === 0) {
        var emptyLi = document.createElement("li");
        emptyLi.className = "step-item in_progress";
        emptyLi.innerHTML = '<span class="step-icon"><span class="busy-spinner"></span></span>' +
          '<div class="step-content"><div class="step-label">Initializing installation</div></div>';
        listEl.appendChild(emptyLi);
      } else {
        steps.forEach(function (step) {
          var st = step.status || "pending";
          var li = document.createElement("li");
          li.className = "step-item " + st;

          var iconSpan = document.createElement("span");
          iconSpan.className = "step-icon";
          if (st === "completed") {
            iconSpan.textContent = "✓";
          } else if (st === "failed") {
            iconSpan.textContent = "✕";
          } else if (st === "in_progress") {
            var sp = document.createElement("span");
            sp.className = "busy-spinner";
            iconSpan.appendChild(sp);
          } else {
            iconSpan.textContent = "○";
          }

          var contentDiv = document.createElement("div");
          contentDiv.className = "step-content";
          var labelDiv = document.createElement("div");
          labelDiv.className = "step-label";
          labelDiv.textContent = step.label || step.id || "Step";
          contentDiv.appendChild(labelDiv);
          if (step.detail) {
            var detailDiv = document.createElement("div");
            detailDiv.className = "step-detail";
            detailDiv.textContent = step.detail;
            contentDiv.appendChild(detailDiv);
          }

          li.appendChild(iconSpan);
          li.appendChild(contentDiv);

          if (step.startedAt && step.finishedAt) {
            var metaSpan = document.createElement("span");
            metaSpan.className = "step-meta";
            metaSpan.textContent = Math.max(0, Math.round(step.finishedAt - step.startedAt)) + "s";
            li.appendChild(metaSpan);
          }
          listEl.appendChild(li);
        });
      }
    }
  }

  async function runAction(fn, opts) {
    var btn = opts && opts.button ? opts.button : null;
    var label = opts && opts.label ? opts.label : "";
    var isInstallOp = Boolean(opts && opts.isInstall);
    var prevDisabled = btn ? btn.disabled : false;
    var prevText = btn ? btn.textContent : "";
    if (btn) {
      btn.disabled = true;
      if (opts && opts.buttonText) btn.textContent = opts.buttonText;
    }
    if (label && !isInstallOp) setBusy(true, label);
    try {
      await fn();
    } catch (err) {
      showToast(err && err.message ? err.message : String(err), true);
    } finally {
      if (label && !isInstallOp) setBusy(false, "");
      if (btn) {
        btn.disabled = prevDisabled;
        if (opts && opts.buttonText) btn.textContent = prevText;
      }
    }
  }

  function upsertOperation(job) {
    if (!job || !job.jobId) return;
    var idx = cachedOperations.findIndex(function (j) { return j.jobId === job.jobId; });
    if (idx >= 0) {
      cachedOperations[idx] = job;
    } else {
      cachedOperations.unshift(job);
    }
    if (!selectedOperationId) selectedOperationId = job.jobId;
  }

  function ensureOperationsPolling() {
    var hasRunning = cachedOperations.some(function (j) { return j.status === "running"; });
    if (hasRunning && !opsPollTimer) {
      opsPollTimer = window.setInterval(function () {
        loadOperations().catch(function () {});
      }, 1000);
    } else if (!hasRunning && opsPollTimer) {
      window.clearInterval(opsPollTimer);
      opsPollTimer = null;
    }
  }

  function renderOperationsList() {
    var box = document.getElementById("operations-list");
    var badge = document.getElementById("operations-summary-badge");
    var runningCount = cachedOperations.filter(function (j) { return j.status === "running"; }).length;
    setText("nav-count-operations", runningCount > 0 ? runningCount : cachedOperations.length);
    if (badge) {
      badge.textContent = runningCount + " active · " + cachedOperations.length + " total";
      badge.className = runningCount > 0 ? "tag tag-accent" : "tag";
    }
    if (!box) return;
    if (!cachedOperations.length) {
      box.innerHTML = "<div class='empty-state'>No operations recorded yet.</div>";
      return;
    }
    if (!cachedOperations.some(function (j) { return j.jobId === selectedOperationId; })) {
      selectedOperationId = cachedOperations[0].jobId;
    }
    var html = "<div class='app-list-items'>";
    cachedOperations.forEach(function (j) {
      var sel = j.jobId === selectedOperationId ? " selected" : "";
      var pillClass = j.status === "succeeded" ? "ok" : (j.status === "failed" ? "err" : "warn");
      var verPart = j.version ? (" v" + j.version) : "";
      var elapsed = j.startedAt
        ? Math.max(0, Math.round(((j.finishedAt || (Date.now() / 1000)) - j.startedAt))) + "s"
        : "-";
      html += "<button type='button' class='app-list-item" + sel + "' data-select-op='" + escapeHtml(j.jobId) + "'>" +
        "<div class='app-item-top'>" +
        "<span class='app-item-name'>" + escapeHtml((j.appId || "application") + verPart) + "</span>" +
        "<span class='pill " + pillClass + "'>" + escapeHtml(j.status || "running") + "</span>" +
        "</div>" +
        "<div class='app-item-sub'>" + escapeHtml(j.currentStep || j.message || "-") + " · " + escapeHtml(elapsed) + "</div>" +
        "</button>";
    });
    box.innerHTML = html + "</div>";
    box.querySelectorAll("[data-select-op]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        selectedOperationId = btn.dataset.selectOp;
        renderOperationsList();
        renderOperationDetails();
      });
    });
  }

  function renderOperationDetails() {
    var box = document.getElementById("operation-details");
    if (!box) return;
    var j = cachedOperations.find(function (op) { return op.jobId === selectedOperationId; });
    if (!j) {
      box.className = "empty-state";
      box.textContent = "Select an operation on the left to inspect its step-by-step progress and logs.";
      return;
    }
    var steps = Array.isArray(j.steps) ? j.steps : [];
    var doneCount = steps.filter(function (s) { return s.status === "completed"; }).length;
    var pct = j.status === "succeeded" ? 100 : (steps.length > 0 ? Math.round((doneCount / steps.length) * 100) : 12);
    var elapsed = j.startedAt
      ? Math.max(0, Math.round(((j.finishedAt || (Date.now() / 1000)) - j.startedAt))) + "s"
      : "0s";
    var pillClass = j.status === "succeeded" ? "ok" : (j.status === "failed" ? "err" : "warn");

    var html = "<div class='inspector-head'>" +
      "<div style='min-width:0;flex:1;'>" +
      "<div class='inspector-title-row'>" +
      "<span class='inspector-name'>" + escapeHtml(j.appId || "application") + (j.version ? (" v" + escapeHtml(j.version)) : "") + "</span>" +
      "<span class='pill " + pillClass + "'>" + escapeHtml(j.status) + "</span>" +
      "<span class='tag'>" + escapeHtml(elapsed) + "</span>" +
      "</div>" +
      "<p class='inspector-desc'>" + escapeHtml(j.message || j.currentStep || "") + "</p>" +
      "</div>" +
      "</div>";

    html += "<div class='meta-grid'>" +
      "<div><div class='meta-label'>Job ID</div><div class='meta-val'><code class='inline'>" + escapeHtml(j.jobId) + "</code></div></div>" +
      "<div><div class='meta-label'>Source</div><div class='meta-val' title='" + escapeHtml(j.source || "default") + "'>" + escapeHtml(j.source || "default") + "</div></div>" +
      "<div><div class='meta-label'>Log File</div><div class='meta-val' title='" + escapeHtml(j.logFile || "-") + "'>" + escapeHtml(j.logFile || "-") + "</div></div>" +
      "</div>";

    html += "<div class='progress-track' style='margin:10px 0 14px;'><div class='progress-fill' style='width:" + pct + "%;'></div></div>";

    if (steps.length) {
      html += "<ul class='step-list'>";
      steps.forEach(function (step) {
        var st = step.status || "pending";
        var dur = (step.startedAt && step.finishedAt) ? (Math.max(0, Math.round(step.finishedAt - step.startedAt)) + "s") : "";
        var iconHtml = st === "completed" ? "✓" : (st === "failed" ? "✕" : (st === "in_progress" ? "<span class='busy-spinner'></span>" : "○"));
        html += "<li class='step-item " + escapeHtml(st) + "'>" +
          "<span class='step-icon'>" + iconHtml + "</span>" +
          "<div class='step-content'>" +
          "<div class='step-label'>" + escapeHtml(step.label || step.id || "Step") + "</div>" +
          (step.detail ? "<div class='step-detail'>" + escapeHtml(step.detail) + "</div>" : "") +
          "</div>" +
          (dur ? "<span class='step-meta'>" + escapeHtml(dur) + "</span>" : "") +
          "</li>";
      });
      html += "</ul>";
    }
    if (j.error) {
      html += "<pre class='log-box' style='margin-top:12px;height:auto;max-height:220px;color:#fca5a5;'>" + escapeHtml(j.error) + "</pre>";
    }
    box.className = "";
    box.innerHTML = html;
  }

  async function loadOperations() {
    var data = await apiFetch("/api/v1/apps/install-jobs");
    cachedOperations = data.jobs || [];
    if (data.restartRequired) {
      showRestartBanner(data.restartVersion || "");
    }
    renderOperationsList();
    renderOperationDetails();
    updateBusyBanner();
    ensureOperationsPolling();
  }

  async function promptDependencyPreflight(payload, label) {
    var plan = null;
    try {
      plan = await apiFetch("/api/v1/apps/install/preflight", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload || {})
      });
    } catch (_) {
      return { proceed: true, installDeps: [] };
    }
    var entries = (plan && Array.isArray(plan.entries)) ? plan.entries : [];
    if (!entries.length) {
      return { proceed: true, installDeps: [] };
    }
    var modal = document.getElementById("dep-preflight-modal");
    var titleEl = document.getElementById("dep-preflight-title");
    var badgeEl = document.getElementById("dep-preflight-badge");
    var descEl = document.getElementById("dep-preflight-desc");
    var listEl = document.getElementById("dep-preflight-list");
    var okBtn = document.getElementById("btn-ok-dep-preflight");
    var cancelBtn = document.getElementById("btn-cancel-dep-preflight");
    var closeBtn = document.getElementById("btn-close-dep-preflight");
    if (!modal || !listEl || !okBtn || !cancelBtn) {
      return { proceed: true, installDeps: [] };
    }
    if (titleEl) titleEl.textContent = "Install " + (plan.appId || label || "App") + " — Companion Apps";
    if (badgeEl) badgeEl.textContent = entries.length + " companion" + (entries.length === 1 ? "" : "s");
    if (descEl) {
      descEl.textContent = "Optional companion apps are never installed by pip. Select which AuraSprout companion apps to install or upgrade alongside this app; already-installed compatible apps will be linked automatically.";
    }
    var html = "";
    entries.forEach(function (e, idx) {
      var status = e.status || "missing";
      var isInstalled = status === "installed";
      var isUpgrade = status === "upgrade_available";
      var isInstall = status === "install_available";
      var isMissing = status === "missing";
      var isRequired = !e.optional;
      var checked = isInstalled || (isRequired && (isInstall || isUpgrade && !e.compatible));
      var disabled = isInstalled || isMissing || (isRequired && (isInstall || isUpgrade && !e.compatible));
      var badgeText = isInstalled
        ? "Installed v" + (e.installedVersion || "?") + " — will link"
        : isUpgrade
          ? "Upgrade v" + (e.installedVersion || "?") + " → v" + (e.availableVersion || "?")
          : isInstall
            ? "Install v" + (e.availableVersion || "?")
            : "Not found in catalogs";
      var badgeCls = isInstalled ? "badge ok" : (isMissing ? "badge warn" : "badge");
      var reqLabel = isRequired ? "Required" : "Optional";
      var viaLabel = (e.requiredBy && e.requiredBy !== plan.appId) ? (" (via " + escapeHtml(e.requiredBy) + ")") : "";
      html += "<label style='display:flex; align-items:flex-start; gap:10px; padding:10px; border:1px solid var(--border); border-radius:6px; background:var(--surface-2,rgba(255,255,255,0.03)); cursor:" + (disabled ? "default" : "pointer") + ";'>" +
        "<input type='checkbox' data-dep-idx='" + idx + "' data-dep-app='" + escapeHtml(e.appId) + "'" +
        " data-dep-action='" + escapeHtml(status) + "'" +
        (checked ? " checked" : "") + (disabled ? " disabled" : "") + " style='margin-top:3px;' />" +
        "<div style='flex:1; min-width:0;'>" +
          "<div style='display:flex; align-items:center; gap:6px; flex-wrap:wrap;'>" +
            "<strong>" + escapeHtml(e.name || e.appId) + "</strong>" +
            "<span class='muted' style='font-size:11px;'>" + escapeHtml(e.contractId || "") + " " + escapeHtml(e.specifier || "") + viaLabel + "</span>" +
            "<span class='" + badgeCls + "' style='font-size:10px;'>" + escapeHtml(badgeText) + "</span>" +
            "<span class='badge' style='font-size:10px;'>" + escapeHtml(reqLabel) + "</span>" +
          "</div>" +
          (e.description ? "<div class='muted' style='font-size:11px; margin-top:3px;'>" + escapeHtml(e.description) + "</div>" : "") +
        "</div>" +
      "</label>";
    });
    listEl.innerHTML = html;
    modal.classList.add("open");

    return await new Promise(function (resolve) {
      function finish(proceed) {
        modal.classList.remove("open");
        okBtn.removeEventListener("click", onOk);
        cancelBtn.removeEventListener("click", onCancel);
        if (closeBtn) closeBtn.removeEventListener("click", onCancel);
        modal.removeEventListener("click", onBackdrop);
        if (!proceed) {
          resolve({ proceed: false, installDeps: [] });
          return;
        }
        var picked = [];
        listEl.querySelectorAll("input[type='checkbox'][data-dep-app]").forEach(function (chk) {
          var act = chk.dataset.depAction || "";
          if (chk.checked && (act === "install_available" || act === "upgrade_available")) {
            picked.push(chk.dataset.depApp);
          }
        });
        resolve({ proceed: true, installDeps: picked });
      }
      function onOk() { finish(true); }
      function onCancel() { finish(false); }
      function onBackdrop(ev) { if (ev.target === modal) finish(false); }
      okBtn.addEventListener("click", onOk);
      cancelBtn.addEventListener("click", onCancel);
      if (closeBtn) closeBtn.addEventListener("click", onCancel);
      modal.addEventListener("click", onBackdrop);
    });
  }

  async function installAppAsync(payload, label) {
    var started = Date.now();
    var reqBody = Object.assign({}, payload || {}, { async: true });
    var job = await apiFetch("/api/v1/apps/install", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(reqBody)
    });
    if (job && job.appId && !job.jobId) {
      return job;
    }
    var jobId = job && job.jobId ? job.jobId : "";
    if (!jobId) {
      throw new Error("Install job failed to start");
    }
    upsertOperation(job);
    selectedOperationId = jobId;
    activeInstallJob = { jobId: jobId, label: label || "Installing...", started: started, data: job };
    renderOperationsList();
    renderOperationDetails();
    updateBusyBanner();
    ensureOperationsPolling();
    try {
      while (true) {
        if (activeInstallJob && activeInstallJob.jobId === jobId) {
          renderInstallModal();
        }
        await new Promise(function (resolve) { window.setTimeout(resolve, 600); });
        var cur = await apiFetch("/api/v1/apps/install-jobs/" + encodeURIComponent(jobId));
        upsertOperation(cur);
        if (activeInstallJob && activeInstallJob.jobId === jobId) {
          activeInstallJob.data = cur;
          renderInstallModal();
        }
        renderOperationsList();
        if (selectedOperationId === jobId) {
          renderOperationDetails();
        }
        updateBusyBanner();
        if (cur.status === "succeeded") {
          ensureOperationsPolling();
          return cur.result || {};
        }
        if (cur.status === "failed") {
          ensureOperationsPolling();
          throw new Error(cur.error || cur.message || "Installation failed");
        }
      }
    } finally {
      if (!installModalOpen && activeInstallJob && activeInstallJob.jobId === jobId) {
        activeInstallJob = null;
      }
      updateBusyBanner();
    }
  }

  async function exchangeTokenIfPresent() {
    if (await waitForBridge()) {
      bridgeReady = true;
      ["btn-browse-file", "btn-browse-dir", "btn-pub-browse-file", "btn-pub-browse-dir"].forEach(function (id) {
        var el = document.getElementById(id);
        if (el) el.style.display = "inline-flex";
      });
      setConnStatus("Desktop Bridge (No TCP)", true);
      return true;
    }
    var hash = window.location.hash || "";
    var rawToken = hash.startsWith("#") ? hash.slice(1) : hash;
    if (!rawToken) {
      if (csrfToken) {
        try {
          await apiFetch("/api/v1/apps");
          setConnStatus("Loopback HTTP", true);
          return true;
        } catch (_) {
          csrfToken = "";
        }
      }
      setConnStatus("Missing Token", false);
      return false;
    }
    try {
      window.history.replaceState(
        null,
        document.title,
        window.location.pathname + window.location.search
      );
    } catch (_) {}

    var resp = await fetch("/api/v1/auth/session", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token: rawToken })
    });
    if (!resp.ok) {
      setConnStatus("Auth Failed", false);
      return false;
    }
    var data = await resp.json();
    csrfToken = data.csrfToken || "";
    try {
      if (csrfToken) window.sessionStorage.setItem("aurasprout_csrf", csrfToken);
    } catch (_) {}
    setConnStatus("Loopback HTTP", true);
    return true;
  }

  async function apiFetch(path, options) {
    var opts = Object.assign({ credentials: "same-origin" }, options || {});
    if (hasPywebview()) {
      var method = (opts.method || "GET").toUpperCase();
      var bodyObj = null;
      if (opts.body) {
        try {
          bodyObj = typeof opts.body === "string" ? JSON.parse(opts.body) : opts.body;
        } catch (_) {
          bodyObj = null;
        }
      }
      var res = await window.pywebview.api.request(method, path, bodyObj);
      var status = res && typeof res.status === "number" ? res.status : 500;
      var payload = (res && res.data) || {};
      if (status < 200 || status >= 300) {
        var detail = payload && (payload.detail || payload.error)
          ? (": " + (payload.detail || payload.error))
          : "";
        var pywErr = new Error("HTTP " + status + " on " + path + detail);
        pywErr.status = status;
        pywErr.payload = payload;
        throw pywErr;
      }
      return payload;
    }
    opts.headers = Object.assign({}, opts.headers || {}, {
      "X-CSRF-Token": csrfToken
    });
    var resp = await fetch(path, opts);
    if (!resp.ok) {
      var detail = "";
      var errPayload = null;
      try {
        errPayload = await resp.json();
        detail = errPayload && (errPayload.detail || errPayload.error)
          ? (": " + (errPayload.detail || errPayload.error))
          : "";
      } catch (_) {}
      var httpErr = new Error("HTTP " + resp.status + " on " + path + detail);
      httpErr.status = resp.status;
      httpErr.payload = errPayload || {};
      throw httpErr;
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

  function formatStatePill(state) {
    var s = String(state || "Stopped");
    var cls = "state-stopped";
    if (s === "Running" || s === "Active") cls = "state-running";
    else if (s === "Crashed" || s === "ConflictPending") cls = "state-crashed";
    return "<span class='state-pill " + cls + "'><span class='state-dot'></span>" +
      escapeHtml(s) + "</span>";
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

  function formatBytes(n) {
    if (n == null || Number.isNaN(Number(n))) return "-";
    var num = Number(n);
    if (num < 1024) return num + " B";
    if (num < 1024 * 1024) return (num / 1024).toFixed(1) + " KB";
    return (num / (1024 * 1024)).toFixed(2) + " MB";
  }

  function setText(id, val) {
    var el = document.getElementById(id);
    if (el) el.textContent = String(val);
  }

  function switchPage(pageName) {
    activePage = pageName;
    document.querySelectorAll(".nav-btn").forEach(function (btn) {
      btn.classList.toggle("active", btn.dataset.page === pageName);
    });
    document.querySelectorAll(".page").forEach(function (sec) {
      sec.classList.toggle("active", sec.id === ("page-" + pageName));
    });
    if (pageName === "runtimes" && cachedDoctorReport === null) {
      loadDoctor().catch(function () {});
    }
  }

  async function loadTraySettings() {
    var badge = document.getElementById("tray-status-badge");
    var desktopChk = document.getElementById("tray-opt-desktop");
    var loginChk = document.getElementById("tray-opt-login");
    var notifyChk = document.getElementById("tray-opt-notify");
    var summary = document.getElementById("tray-sync-summary");
    if (!badge) return;
    try {
      var data = await apiJson("/api/v1/tray/settings");
      var s = data.settings || {};
      var st = data.state || {};
      if (desktopChk) desktopChk.checked = s.autoStartOnDesktop !== false;
      if (loginChk) loginChk.checked = !!s.autoStartOnLogin;
      if (notifyChk) notifyChk.checked = s.notificationsEnabled !== false;
      badge.textContent = data.running ? ("Running (PID " + data.pid + ")") : "Stopped";
      badge.className = "badge " + (data.running ? "ok" : "");
      if (summary) {
        var updCount = Array.isArray(st.availableUpdates) ? st.availableUpdates.length : 0;
        summary.textContent = st.lastSyncAt
          ? ("Last sync: " + st.lastSyncAt.slice(0, 19).replace("T", " ") + " UTC • " + updCount + " update(s)")
          : "Not synced yet";
      }
    } catch (_e) {
      badge.textContent = "Unavailable";
    }
  }

  async function saveTraySettings() {
    var desktopChk = document.getElementById("tray-opt-desktop");
    var loginChk = document.getElementById("tray-opt-login");
    var notifyChk = document.getElementById("tray-opt-notify");
    var payload = {
      autoStartOnDesktop: desktopChk ? !!desktopChk.checked : true,
      autoStartOnLogin: loginChk ? !!loginChk.checked : false,
      notificationsEnabled: notifyChk ? !!notifyChk.checked : true
    };
    await apiJson("/api/v1/tray/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    await loadTraySettings();
    showToast("Saved tray & background sync settings", false);
  }

  async function refreshAll() {
    await Promise.all([
      loadApps(),
      loadSources(),
      loadCatalog(),
      loadRuntimes(),
      loadProcesses(),
      loadTraySettings(),
      loadOperations()
    ]);
    await loadAllMasServices();
    renderAppsList();
    renderCatalogList();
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
      var data = await apiFetch(
        "/api/v1/processes/" + encodeURIComponent(processId) + "/logs?tail=250"
      );
      if (titleEl) {
        titleEl.textContent = "Logs · " + (data.appId || "") + " / " + (data.masId || processId) +
          " (PID " + (data.pid != null ? data.pid : "-") + " · " + (data.state || "") + ")";
      }
      outEl.textContent = (data.stdout && data.stdout.length)
        ? data.stdout.join("\n")
        : "(no stdout captured)";
      errEl.textContent = (data.stderr && data.stderr.length)
        ? data.stderr.join("\n")
        : "(no stderr captured)";
    } catch (err) {
      if (titleEl) titleEl.textContent = "Logs unavailable for " + processId;
      outEl.textContent = err.message || String(err);
      errEl.textContent = "";
    }
  }

  function renderProcessesTable() {
    var box = document.getElementById("processes-list");
    if (!box) return;
    var kindEl = document.getElementById("proc-filter-kind");
    var stateEl = document.getElementById("proc-filter-state");
    var qEl = document.getElementById("proc-filter-query");
    var kindFilter = kindEl ? kindEl.value : "";
    var stateFilter = stateEl ? stateEl.value : "";
    var qFilter = qEl ? qEl.value.trim().toLowerCase() : "";

    var filtered = cachedProcesses.filter(function (p) {
      if (kindFilter && p.kind !== kindFilter) return false;
      if (stateFilter === "Running" && p.state !== "Running") return false;
      if (stateFilter === "Stopped" && p.state === "Running") return false;
      if (qFilter) {
        var hay = [p.appId, p.masId, p.entryPoint, p.pid].join(" ").toLowerCase();
        if (hay.indexOf(qFilter) === -1) return false;
      }
      return true;
    });

    if (!filtered.length) {
      box.innerHTML = "<div class='empty-state'>" +
        (cachedProcesses.length ? "No processes match the current filters." : "No managed processes recorded yet.") +
        "</div>";
      return;
    }

    var html = "<div class='table-wrap'><table><thead><tr>" +
      "<th>Kind</th><th>Application</th><th>Target</th><th class='num'>PID</th>" +
      "<th class='num'>Port</th><th>State</th><th class='num'>Uptime / Exit</th>" +
      "<th class='num'>RSS</th><th class='actions-head'>Actions</th></tr></thead><tbody>";
    filtered.forEach(function (p) {
      var target = p.kind === "entrypoint" ? (p.entryPoint || p.masId) : p.masId;
      var timing = p.state === "Running"
        ? formatDuration(p.uptimeSeconds)
        : (p.exitCode != null ? ("exit " + p.exitCode) : "-");
      var rss = p.rssMb != null ? (Number(p.rssMb).toFixed(1) + " MB") : "-";
      var isRunning = p.state === "Running";
      var actions = "<div class='btn-row'>" +
        "<button class='ghost btn-xs' data-proc-logs='" + escapeHtml(p.processId) + "'>Logs</button>";
      if (isRunning) {
        actions += "<button class='warn btn-xs' data-proc-stop='" + escapeHtml(p.processId) + "'>Stop</button>" +
          "<button class='danger btn-xs' data-proc-kill='" + escapeHtml(p.processId) + "'>Kill</button>";
      } else {
        actions += "<button class='secondary btn-xs' data-proc-restart='" + escapeHtml(p.processId) + "'>Restart</button>";
      }
      actions += "</div>";
      html += "<tr><td><span class='tag'>" + escapeHtml(p.kind) + "</span></td>" +
        "<td><strong>" + escapeHtml(p.appId) + "</strong></td>" +
        "<td><code class='inline'>" + escapeHtml(target) + "</code></td>" +
        "<td class='num'>" + escapeHtml(p.pid != null ? p.pid : "-") + "</td>" +
        "<td class='num'>" + escapeHtml(p.port != null ? p.port : "-") + "</td>" +
        "<td>" + formatStatePill(p.state) + "</td>" +
        "<td class='num'>" + escapeHtml(timing) + "</td>" +
        "<td class='num'>" + escapeHtml(rss) + "</td>" +
        "<td class='actions-cell'>" + actions + "</td></tr>";
    });
    box.innerHTML = html + "</tbody></table></div>";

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
          showToast("Stopped process " + btn.dataset.procStop, false);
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
          showToast("Killed process tree " + btn.dataset.procKill, false);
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
          showToast("Restarted process " + btn.dataset.procRestart, false);
          await refreshAll();
        });
      });
    });
  }

  async function loadProcesses() {
    var data = await apiFetch("/api/v1/processes");
    cachedProcesses = data.processes || [];

    var runningCount = 0;
    var stoppedCount = 0;
    var totalRss = 0;
    cachedProcesses.forEach(function (p) {
      if (p.state === "Running") runningCount += 1;
      else stoppedCount += 1;
      if (p.rssMb != null) totalRss += Number(p.rssMb);
    });
    setText("nav-count-procs", runningCount);
    setText("stat-procs-running", runningCount);
    setText("stat-procs-stopped", stoppedCount);
    setText("stat-procs-rss", totalRss.toFixed(1) + " MB");

    renderProcessesTable();
  }

  function bindServiceButtons(container, defaultAppId) {
    container.querySelectorAll("[data-svc-start]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        runAction(async function () {
          var appId = btn.dataset.appId || defaultAppId;
          var res = await apiFetch(
            "/api/v1/apps/" + encodeURIComponent(appId) + "/services/" +
            encodeURIComponent(btn.dataset.svcStart) + "/start",
            {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ allowLocalOverride: true })
            }
          );
          showToast("Started " + btn.dataset.svcStart + " (PID " + (res.process ? res.process.pid : "-") + ")", false);
          await refreshAll();
        });
      });
    });
    container.querySelectorAll("[data-svc-stop]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        runAction(async function () {
          var appId = btn.dataset.appId || defaultAppId;
          await apiFetch(
            "/api/v1/apps/" + encodeURIComponent(appId) + "/services/" +
            encodeURIComponent(btn.dataset.svcStop) + "/stop",
            {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ force: false })
            }
          );
          showToast("Stopped " + btn.dataset.svcStop, false);
          await refreshAll();
        });
      });
    });
    container.querySelectorAll("[data-svc-kill]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        runAction(async function () {
          var appId = btn.dataset.appId || defaultAppId;
          await apiFetch(
            "/api/v1/apps/" + encodeURIComponent(appId) + "/services/" +
            encodeURIComponent(btn.dataset.svcKill) + "/stop",
            {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ force: true })
            }
          );
          showToast("Killed " + btn.dataset.svcKill, false);
          await refreshAll();
        });
      });
    });
    container.querySelectorAll("[data-svc-restart]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        runAction(async function () {
          var appId = btn.dataset.appId || defaultAppId;
          await apiFetch(
            "/api/v1/apps/" + encodeURIComponent(appId) + "/services/" +
            encodeURIComponent(btn.dataset.svcRestart) + "/restart",
            {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ allowLocalOverride: true })
            }
          );
          showToast("Restarted " + btn.dataset.svcRestart, false);
          await refreshAll();
        });
      });
    });
    container.querySelectorAll("[data-svc-logs]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        runAction(async function () {
          switchPage("processes");
          await loadProcessLogs(btn.dataset.svcLogs);
        });
      });
    });
    container.querySelectorAll("[data-jump-app]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        runAction(async function () {
          selectedAppId = btn.dataset.jumpApp;
          activeAppSubtab = "services";
          switchPage("apps");
          renderAppsList();
          await loadAppDetails(selectedAppId);
        });
      });
    });
  }

  function updateMasLaunchDatalist() {
    var appSel = document.getElementById("mas-launch-app");
    var dl = document.getElementById("mas-launch-id-list");
    if (!appSel || !dl) return;
    var details = cachedAppDetails[appSel.value];
    var svcs = (details && details.services) || [];
    dl.innerHTML = svcs.map(function (s) {
      return "<option value='" + escapeHtml(s.masId) + "'>";
    }).join("");
  }

  function renderMasServicesTable() {
    var box = document.getElementById("mas-services-list");
    if (!box) return;
    var appFilterEl = document.getElementById("mas-filter-app");
    var qEl = document.getElementById("mas-filter-query");
    var runEl = document.getElementById("mas-filter-running");
    var appFilter = appFilterEl ? appFilterEl.value : "";
    var qFilter = qEl ? qEl.value.trim().toLowerCase() : "";
    var runningOnly = Boolean(runEl && runEl.checked);

    var filtered = cachedMasRows.filter(function (item) {
      var s = item.svc;
      var liveState = s.liveState || s.state || "Stopped";
      var isRunning = Boolean(s.running || liveState === "Running");
      if (appFilter && item.appId !== appFilter) return false;
      if (runningOnly && !isRunning) return false;
      if (qFilter) {
        var hay = [item.appId, item.appName, s.masId, s.mode].join(" ").toLowerCase();
        if (hay.indexOf(qFilter) === -1) return false;
      }
      return true;
    });

    if (!filtered.length) {
      box.innerHTML = "<div class='empty-state'>" +
        (cachedMasRows.length ? "No MAS services match the current filter." : "No MAS services declared across installed applications.") +
        "</div>";
      return;
    }

    var html = "<div class='table-wrap'><table><thead><tr>" +
      "<th>Application</th><th>MAS ID</th><th>Mode</th><th>Runtime</th>" +
      "<th>State</th><th class='num'>PID</th><th class='actions-head'>Actions</th></tr></thead><tbody>";
    filtered.forEach(function (item) {
      var s = item.svc;
      var liveState = s.liveState || s.state || "Stopped";
      var isRunning = Boolean(s.running || liveState === "Running");
      var btns = "<div class='btn-row'>";
      if (isRunning) {
        btns += "<button class='warn btn-xs' data-app-id='" + escapeHtml(item.appId) + "' data-svc-stop='" + escapeHtml(s.masId) + "'>Stop</button>" +
          "<button class='danger btn-xs' data-app-id='" + escapeHtml(item.appId) + "' data-svc-kill='" + escapeHtml(s.masId) + "'>Kill</button>" +
          "<button class='secondary btn-xs' data-app-id='" + escapeHtml(item.appId) + "' data-svc-restart='" + escapeHtml(s.masId) + "'>Restart</button>";
      } else {
        btns += "<button class='ok btn-xs' data-app-id='" + escapeHtml(item.appId) + "' data-svc-start='" + escapeHtml(s.masId) + "'>Start</button>";
      }
      if (s.processId) {
        btns += "<button class='ghost btn-xs' data-svc-logs='" + escapeHtml(s.processId) + "'>Logs</button>";
      }
      btns += "<button class='ghost btn-xs' data-jump-app='" + escapeHtml(item.appId) + "'>App</button>";
      btns += "</div>";
      html += "<tr><td><strong>" + escapeHtml(item.appName) + "</strong></td>" +
        "<td><code class='inline'>" + escapeHtml(s.masId) + "</code></td>" +
        "<td>" + escapeHtml(s.mode) + "</td>" +
        "<td>" + escapeHtml(s.runtime) + "</td>" +
        "<td>" + formatStatePill(liveState) + "</td>" +
        "<td class='num'>" + escapeHtml(s.pid != null ? s.pid : "-") + "</td>" +
        "<td class='actions-cell'>" + btns + "</td></tr>";
    });
    box.innerHTML = html + "</tbody></table></div>";
    bindServiceButtons(box, "");
  }

  async function loadAllMasServices() {
    var selectEl = document.getElementById("mas-launch-app");
    var filterAppEl = document.getElementById("mas-filter-app");
    if (selectEl) {
      var prevVal = selectEl.value;
      var optsHtml = "<option value=''>Select application...</option>";
      cachedApps.forEach(function (a) {
        optsHtml += "<option value='" + escapeHtml(a.appId) + "'>" + escapeHtml(a.name) + " (" + escapeHtml(a.appId) + ")</option>";
      });
      selectEl.innerHTML = optsHtml;
      if (prevVal) selectEl.value = prevVal;
    }
    if (filterAppEl) {
      var prevFilter = filterAppEl.value;
      var fHtml = "<option value=''>All applications</option>";
      cachedApps.forEach(function (a) {
        fHtml += "<option value='" + escapeHtml(a.appId) + "'>" + escapeHtml(a.name) + "</option>";
      });
      filterAppEl.innerHTML = fHtml;
      if (prevFilter) filterAppEl.value = prevFilter;
    }

    if (!cachedApps.length) {
      cachedMasRows = [];
      setText("nav-count-mas", 0);
      renderMasServicesTable();
      return;
    }
    var detailsList = await Promise.all(
      cachedApps.map(function (a) {
        return apiFetch("/api/v1/apps/" + encodeURIComponent(a.appId)).catch(function () { return null; });
      })
    );
    cachedAppDetails = {};
    var rows = [];
    detailsList.forEach(function (d) {
      if (!d) return;
      cachedAppDetails[d.appId] = d;
      if (!d.services) return;
      d.services.forEach(function (s) {
        rows.push({ appId: d.appId, appName: d.name, svc: s });
      });
    });
    cachedMasRows = rows;
    updateMasLaunchDatalist();
    setText("nav-count-mas", rows.length);
    renderMasServicesTable();
  }

  async function loadAppDetails(appId) {
    var box = document.getElementById("app-details");
    if (!box) return;
    selectedAppId = appId;
    try {
      var d = await apiFetch("/api/v1/apps/" + encodeURIComponent(appId));
      cachedAppDetails[appId] = d;
      var eps = d.guiEntryPoints || [];
      var svcs = d.services || [];
      var hasPrev = Array.isArray(d.previousVersions) && d.previousVersions.length > 0;
      var catEntry = getAvailableUpdate(d);
      var canUpdate = Boolean(catEntry);

      var html = "<div class='inspector-head'>" +
        "<div style='min-width:0;flex:1;'>" +
        "<div class='inspector-title-row'>" +
        "<span class='inspector-name'>" + escapeHtml(d.name) + "</span>" +
        "<span class='tag tag-accent'>v" + escapeHtml(d.version) + "</span>" +
        "<span class='tag'>" + escapeHtml(d.channel || "stable") + "</span>" +
        "</div>" +
        "<p class='inspector-desc'>" + escapeHtml(d.description || "No description provided.") + "</p>" +
        "</div>" +
        "<div class='btn-row'>" +
        "<button id='btn-app-launch' class='btn-xs'>Launch</button>" +
        (canUpdate ? "<button id='btn-app-update' class='ok btn-xs'>Update to v" + escapeHtml(catEntry.latestVersion) + "</button>" : "") +
        (hasPrev ? "<button id='btn-app-rollback' class='secondary btn-xs'>Rollback</button>" : "") +
        "<button id='btn-app-open-dir' class='ghost btn-xs'>Open Folder</button>" +
        "<button id='btn-app-open-logs' class='ghost btn-xs'>Open Logs</button>" +
        "<button id='btn-app-uninstall' class='danger btn-xs'>Uninstall</button>" +
        "</div>" +
        "</div>";

      var availMvenvs = cachedRuntimes.filter(function (r) { return Boolean(r.isMvenv); }).map(function (r) { return r.name; });
      if (d.mvenvName && availMvenvs.indexOf(d.mvenvName) === -1) {
        availMvenvs.unshift(d.mvenvName);
      }
      var pinOptions = availMvenvs.map(function (mv) {
        var sel = mv === d.mvenvName ? " selected" : "";
        return "<option value='" + escapeHtml(mv) + "'" + sel + ">" + escapeHtml(mv) + "</option>";
      }).join("");

      html += "<div class='meta-grid'>" +
        "<div><div class='meta-label'>App ID</div><div class='meta-val'>" + escapeHtml(d.appId) + "</div></div>" +
        "<div><div class='meta-label'>Sovereign MVenv</div><div class='meta-val'>" +
        "<div class='btn-row' style='gap:6px;'>" +
        "<select id='app-mvenv-pin-select' style='min-width:130px;'>" + pinOptions + "</select>" +
        "<button id='btn-app-pin-mvenv' class='secondary btn-xs' type='button'>Pin / Move</button>" +
        "</div></div></div>" +
        "<div><div class='meta-label'>Install Path</div><div class='meta-val' title='" + escapeHtml(d.installPath) + "'>" + escapeHtml(d.installPath) + "</div></div>" +
        "</div>";

      html += "<div class='segmented'>" +
        "<button type='button' class='seg-btn " + (activeAppSubtab === "overview" ? "active" : "") + "' data-subtab='overview'>GUI Entry Points (" + eps.length + ")</button>" +
        "<button type='button' class='seg-btn " + (activeAppSubtab === "services" ? "active" : "") + "' data-subtab='services'>MAS Services (" + svcs.length + ")</button>" +
        "</div>";

      if (activeAppSubtab === "overview") {
        html += "<div class='toolbar' style='margin-bottom:10px;'>" +
          "<label class='check-label'>Port <input id='ep-port-input' type='number' value='" + escapeHtml(d.port || 8000) + "' style='width:86px;margin-left:4px;' /></label>" +
          "<input id='ep-args-input' class='grow' type='text' placeholder='Optional extra CLI arguments (e.g. --reload)' />" +
          "</div>";
        if (eps.length) {
          html += "<div class='table-wrap'><table><thead><tr>" +
            "<th>Entry Point</th><th>Context</th><th>Command</th><th class='actions-head'>Action</th></tr></thead><tbody>";
          eps.forEach(function (ep) {
            html += "<tr><td><strong>" + escapeHtml(ep.name) + "</strong>" +
              (ep.description ? "<div class='muted'>" + escapeHtml(ep.description) + "</div>" : "") +
              "</td><td><span class='tag'>" + escapeHtml(ep.context) + "</span></td>" +
              "<td><span class='mono-trunc' title='" + escapeHtml(ep.entryCommand) + "'>" + escapeHtml(ep.entryCommand) + "</span></td>" +
              "<td class='actions-cell'><button class='btn-xs' data-launch-ep='" + escapeHtml(ep.name) + "'>Launch</button></td></tr>";
          });
          html += "</tbody></table></div>";
        } else {
          html += "<div class='empty-state'>No GUI entry points declared for this application.</div>";
        }
      } else {
        if (svcs.length) {
          html += "<div class='table-wrap'><table><thead><tr>" +
            "<th>MAS ID</th><th>Mode</th><th>State</th><th class='num'>PID</th><th class='actions-head'>Actions</th></tr></thead><tbody>";
          svcs.forEach(function (s) {
            var liveState = s.liveState || s.state || "Stopped";
            var isRunning = Boolean(s.running || liveState === "Running");
            var btns = "<div class='btn-row'>";
            if (isRunning) {
              btns += "<button class='warn btn-xs' data-svc-stop='" + escapeHtml(s.masId) + "'>Stop</button>" +
                "<button class='danger btn-xs' data-svc-kill='" + escapeHtml(s.masId) + "'>Kill</button>" +
                "<button class='secondary btn-xs' data-svc-restart='" + escapeHtml(s.masId) + "'>Restart</button>";
            } else {
              btns += "<button class='ok btn-xs' data-svc-start='" + escapeHtml(s.masId) + "'>Start</button>";
            }
            if (s.processId) {
              btns += "<button class='ghost btn-xs' data-svc-logs='" + escapeHtml(s.processId) + "'>Logs</button>";
            }
            btns += "</div>";
            html += "<tr><td><code class='inline'>" + escapeHtml(s.masId) + "</code></td>" +
              "<td>" + escapeHtml(s.mode) + "</td>" +
              "<td>" + formatStatePill(liveState) + "</td>" +
              "<td class='num'>" + escapeHtml(s.pid != null ? s.pid : "-") + "</td>" +
              "<td class='actions-cell'>" + btns + "</td></tr>";
          });
          html += "</tbody></table></div>";
        } else {
          html += "<div class='empty-state'>No MAS services declared for this application.</div>";
        }
      }

      box.classList.remove("empty-state");
      box.innerHTML = html;

      var launchBtn = document.getElementById("btn-app-launch");
      if (launchBtn) {
        launchBtn.addEventListener("click", function () {
          runAction(async function () {
            var res = await apiFetch("/api/v1/apps/" + encodeURIComponent(d.appId) + "/launch", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({})
            });
            showToast("Launched " + d.appId + (res.pid ? (" (PID " + res.pid + ")") : ""), false);
            await refreshAll();
          });
        });
      }
      var updateBtn = document.getElementById("btn-app-update");
      if (updateBtn && catEntry) {
        updateBtn.addEventListener("click", function () {
          var lbl = "Updating " + d.appId + "...";
          runAction(async function () {
            var rec = await installAppAsync({
              appId: d.appId,
              version: catEntry.latestVersion,
              source: catEntry.source
            }, lbl);
            if (rec.restartRecommended) showRestartBanner(rec.version);
            showToast(
              rec.restartRecommended
                ? ("Updated " + rec.appId + " to v" + rec.version + " (restart AuraSprout to apply)")
                : ("Updated " + rec.appId + " to v" + rec.version),
              false
            );
            await refreshAll();
          }, { label: lbl, button: updateBtn, buttonText: "Updating...", isInstall: true });
        });
      }
      var rollbackBtn = document.getElementById("btn-app-rollback");
      if (rollbackBtn) {
        rollbackBtn.addEventListener("click", function () {
          runAction(async function () {
            var rec = await apiFetch("/api/v1/apps/" + encodeURIComponent(d.appId) + "/rollback", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({})
            });
            showToast("Rolled back " + rec.appId + " to v" + rec.version, false);
            await refreshAll();
          });
        });
      }
      var pinBtn = document.getElementById("btn-app-pin-mvenv");
      var pinSel = document.getElementById("app-mvenv-pin-select");
      if (pinBtn && pinSel) {
        pinBtn.addEventListener("click", function () {
          runAction(async function () {
            var target = pinSel.value;
            if (!target) return;
            await apiFetch("/api/v1/runtimes/mvenvs/relink", {
              method: "POST",
              body: JSON.stringify({ appId: d.appId, targetMvenv: target })
            });
            showToast("Pinned " + d.appId + " -> " + target, false);
            await refreshAll();
            await loadAppDetails(d.appId);
          });
        });
      }

      var openLogsBtn = document.getElementById("btn-app-open-logs");
      if (openLogsBtn) {
        openLogsBtn.addEventListener("click", function () {
          runAction(async function () {
            await apiFetch("/api/v1/logs/open", {
              method: "POST",
              body: JSON.stringify({ appId: appId }),
            });
          });
        });
      }
      var openDirBtn = document.getElementById("btn-app-open-dir");
      if (openDirBtn) {
        openDirBtn.addEventListener("click", function () {
          runAction(async function () {
            if (hasPywebview() && typeof window.pywebview.api.open_path === "function") {
              var ok = await window.pywebview.api.open_path(d.installPath);
              if (!ok) showToast("Install folder not found: " + d.installPath, true);
              return;
            }
            if (navigator.clipboard && navigator.clipboard.writeText) {
              await navigator.clipboard.writeText(d.installPath);
              showToast("Copied install path to clipboard", false);
            } else {
              showToast(d.installPath, false);
            }
          });
        });
      }
      var uninstallBtn = document.getElementById("btn-app-uninstall");
      if (uninstallBtn) {
        uninstallBtn.addEventListener("click", function () {
          runAction(async function () {
            await apiFetch("/api/v1/apps/" + encodeURIComponent(d.appId), {
              method: "DELETE"
            });
            if (selectedAppId === d.appId) selectedAppId = "";
            showToast("Uninstalled " + d.appId, false);
            await refreshAll();
          });
        });
      }

      box.querySelectorAll("[data-subtab]").forEach(function (btn) {
        btn.addEventListener("click", function () {
          activeAppSubtab = btn.dataset.subtab;
          loadAppDetails(appId);
        });
      });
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
            showToast("Launched " + d.appId + " (" + btn.dataset.launchEp + ") PID " + res.pid, false);
            await refreshAll();
          });
        });
      });
      bindServiceButtons(box, d.appId);
    } catch (err) {
      box.textContent = "Could not load details for " + appId + ": " + err.message;
    }
  }

  function renderAppsList() {
    var box = document.getElementById("apps-list");
    if (!box) return;
    var fEl = document.getElementById("apps-filter");
    var q = fEl ? fEl.value.trim().toLowerCase() : "";
    var list = cachedApps.filter(function (a) {
      if (!q) return true;
      return (a.name + " " + a.appId + " " + (a.mvenvName || "")).toLowerCase().indexOf(q) !== -1;
    });

    if (!list.length) {
      box.innerHTML = "<div class='empty-state'>" +
        (cachedApps.length ? "No matching applications." : "No applications installed yet.") +
        "</div>";
      return;
    }
    var html = "<div class='app-list-items'>";
    list.forEach(function (a) {
      var sel = a.appId === selectedAppId ? " selected" : "";
      var upd = getAvailableUpdate(a);
      var updBadge = upd ? ("<span class='tag tag-accent' style='margin-left:6px;'>Update v" + escapeHtml(upd.latestVersion) + "</span>") : "";
      html += "<button type='button' class='app-list-item" + sel + "' data-select-app='" + escapeHtml(a.appId) + "'>" +
        "<div class='app-item-top'>" +
        "<span class='app-item-name' title='" + escapeHtml(a.name) + "'>" + escapeHtml(a.name) + "</span>" +
        "<span class='app-item-ver'>v" + escapeHtml(a.version) + updBadge + "</span>" +
        "</div>" +
        "<div class='app-item-sub'>" + escapeHtml(a.appId) + (a.mvenvName ? (" · " + escapeHtml(a.mvenvName)) : "") + "</div>" +
        "</button>";
    });
    box.innerHTML = html + "</div>";
    box.querySelectorAll("[data-select-app]").forEach(function (btn) {
      btn.addEventListener("click", async function () {
        selectedAppId = btn.dataset.selectApp;
        renderAppsList();
        await loadAppDetails(selectedAppId);
      });
    });
  }

  async function loadApps() {
    var data = await apiFetch("/api/v1/apps");
    cachedApps = data.apps || [];
    setText("nav-count-apps", cachedApps.length);

    if (!cachedApps.length) {
      var detailsBox = document.getElementById("app-details");
      if (detailsBox) {
        detailsBox.className = "empty-state";
        detailsBox.textContent = "Install an application from the Catalog or a local .apkg file to inspect it here.";
      }
      renderAppsList();
      return;
    }
    var hasSelected = cachedApps.some(function (a) { return a.appId === selectedAppId; });
    if (!hasSelected) {
      selectedAppId = cachedApps[0].appId;
    }
    renderAppsList();
  }

  async function loadSources() {
    var box = document.getElementById("sources-list");
    var srcSel = document.getElementById("catalog-source-filter");
    var data = await apiFetch("/api/v1/catalog/sources");
    var sources = data.sources || [];
    setText("nav-count-catalogs", sources.length);

    if (srcSel) {
      var prev = srcSel.value;
      var sHtml = "<option value=''>All Sources (Merged)</option><option value='local'>Local Cell Catalog</option>";
      sources.forEach(function (s) {
        sHtml += "<option value='" + escapeHtml(s.url) + "'>" + escapeHtml(s.label || s.url) +
          (s.isDefault ? " [default]" : "") + "</option>";
      });
      srcSel.innerHTML = sHtml;
      if (prev) srcSel.value = prev;
    }

    var mvSrcSel = document.getElementById("mvenv-catalog-source");
    if (mvSrcSel) {
      var prevMv = mvSrcSel.value;
      var mHtml = "<option value=''>All Attached Catalogs</option>";
      sources.forEach(function (s) {
        mHtml += "<option value='" + escapeHtml(s.url) + "'>" + escapeHtml(s.label || s.url) +
          (s.isDefault ? " [default]" : "") + "</option>";
      });
      mvSrcSel.innerHTML = mHtml;
      if (prevMv) {
        mvSrcSel.value = prevMv;
      } else {
        var gh = sources.find(function (s) { return (s.url || "").indexOf("aurasprout-catalog") !== -1; });
        if (gh) mvSrcSel.value = gh.url;
      }
    }

    if (!box) return;
    if (!sources.length) {
      box.innerHTML = "<div class='empty-state'>No external catalog sources attached (using local cell catalog).</div>";
      return;
    }
    var html = "<div class='table-wrap'><table><thead><tr>" +
      "<th>Label / Location</th><th>Branch</th><th>Status</th><th class='actions-head'>Actions</th></tr></thead><tbody>";
    sources.forEach(function (s) {
      var btns = "<div class='btn-row'>";
      if (!s.isDefault) {
        btns += "<button class='secondary btn-xs' data-set-default-src='" + escapeHtml(s.url) +
          "' data-src-label='" + escapeHtml(s.label || s.url) + "' data-src-branch='" +
          escapeHtml(s.branch || "") + "'>Set Default</button>";
      }
      btns += "<button class='danger btn-xs' data-detach='" + escapeHtml(s.url) + "'>Remove</button></div>";
      html += "<tr><td><strong>" + escapeHtml(s.label || s.url) + "</strong><div>" +
        "<span class='mono-trunc mono-trunc-wide' title='" + escapeHtml(s.url) + "'>" + escapeHtml(s.url) + "</span></div></td>" +
        "<td>" + escapeHtml(s.branch || "-") + "</td>" +
        "<td>" + (s.isDefault ? "<span class='tag tag-accent'>Default</span>" : "<span class='tag'>Attached</span>") + "</td>" +
        "<td class='actions-cell'>" + btns + "</td></tr>";
    });
    box.innerHTML = html + "</tbody></table></div>";
    box.querySelectorAll("[data-set-default-src]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        runAction(async function () {
          await apiFetch("/api/v1/catalog/sources", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              url: btn.dataset.setDefaultSrc,
              label: btn.dataset.srcLabel,
              branch: btn.dataset.srcBranch || null,
              isDefault: true
            })
          });
          showToast("Default catalog source updated", false);
          await refreshAll();
        });
      });
    });
    box.querySelectorAll("[data-detach]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        runAction(async function () {
          await apiFetch("/api/v1/catalog/sources", {
            method: "DELETE",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ url: btn.dataset.detach })
          });
          showToast("Removed catalog source", false);
          await refreshAll();
        });
      });
    });
  }

  function renderCatalogDetails() {
    var box = document.getElementById("catalog-details");
    if (!box) return;
    var app = cachedCatalogApps.find(function (c) { return c.appId === selectedCatalogAppId; });
    if (!app) {
      box.className = "empty-state";
      box.textContent = "Select a catalog package on the left to view all versions, SHA-256/commits, and install options.";
      return;
    }
    var installed = cachedApps.find(function (a) { return a.appId === app.appId; });
    var versions = app.versions || [];
    var isLocal = app.source === "local";

    var html = "<div class='inspector-head'>" +
      "<div style='min-width:0;flex:1;'>" +
      "<div class='inspector-title-row'>" +
      "<span class='inspector-name'>" + escapeHtml(app.displayName || app.name) + "</span>" +
      "<span class='tag tag-accent'>v" + escapeHtml(app.latestVersion) + "</span>" +
      (installed ? "<span class='tag'>Installed v" + escapeHtml(installed.version) + "</span>" : "") +
      "</div>" +
      "<p class='inspector-desc'>" + escapeHtml(app.description || "No description provided.") + "</p>" +
      "</div>" +
      "<div class='btn-row'>" +
      "<button id='btn-cat-install-latest' class='btn-xs'>" + (installed ? "Install / Update" : "Install Latest") + "</button>" +
      (hasPywebview() ? "<button id='btn-cat-install-folder' class='secondary btn-xs'>Install to Folder...</button>" : "") +
      (isLocal ? "<button id='btn-cat-remove-app' class='danger btn-xs'>Remove from Catalog</button>" : "") +
      "</div>" +
      "</div>";

    html += "<div class='meta-grid'>" +
      "<div><div class='meta-label'>App ID</div><div class='meta-val'>" + escapeHtml(app.appId) + "</div></div>" +
      "<div><div class='meta-label'>Channels</div><div class='meta-val'>" + escapeHtml((app.channels || [app.channel]).join(", ")) + "</div></div>" +
      "<div><div class='meta-label'>Catalog Source</div><div class='meta-val' title='" + escapeHtml(app.source || "local") + "'>" + escapeHtml(app.source || "local") + "</div></div>" +
      "</div>";

    if (versions.length) {
      html += "<div class='table-wrap'><table><thead><tr>" +
        "<th>Version</th><th>Channel</th><th>Ref / Size</th><th>Commit / SHA-256</th><th>Changelog</th><th class='actions-head'>Action</th></tr></thead><tbody>";
      versions.forEach(function (v) {
        var isGit = Boolean(v.gitUrl);
        var refSize = isGit ? (v.gitBranch || "main") : formatBytes(v.sizeBytes);
        var hashRef = isGit ? (v.gitCommit ? v.gitCommit.slice(0, 10) : "HEAD") : (v.bundleSha256 ? v.bundleSha256.slice(0, 12) : "-");
        html += "<tr><td><strong>" + escapeHtml(v.version) + "</strong></td>" +
          "<td><span class='tag'>" + escapeHtml(v.channel) + "</span></td>" +
          "<td class='num'>" + escapeHtml(refSize) + "</td>" +
          "<td><code class='inline'>" + escapeHtml(hashRef) + "</code></td>" +
          "<td><span class='mono-trunc' title='" + escapeHtml(v.changelog || v.gitUrl || "") + "'>" +
          escapeHtml(v.changelog || v.gitUrl || "-") + "</span></td>" +
          "<td class='actions-cell'><button class='secondary btn-xs' data-cat-install-ver='" + escapeHtml(v.version) +
          "' data-cat-install-ch='" + escapeHtml(v.channel) + "'>Install</button></td></tr>";
      });
      html += "</tbody></table></div>";
    } else {
      html += "<div class='empty-state'>No version entries listed.</div>";
    }

    box.className = "";
    box.innerHTML = html;

    var edChk = document.getElementById("catalog-install-editable");
    var latestBtn = document.getElementById("btn-cat-install-latest");
    if (latestBtn) {
      latestBtn.addEventListener("click", function () {
        var lbl = "Installing " + app.appId + "...";
        runAction(async function () {
          var instPayload = {
            appId: app.appId,
            source: app.source,
            editable: Boolean(edChk && edChk.checked)
          };
          var pre = await promptDependencyPreflight(instPayload, app.appId);
          if (!pre.proceed) return;
          if (pre.installDeps.length) instPayload.installDeps = pre.installDeps;
          var rec = await installAppAsync(instPayload, lbl);
          if (rec.restartRecommended) showRestartBanner(rec.version);
          selectedAppId = rec.appId;
          showToast(
            rec.restartRecommended
              ? ("Updated " + rec.appId + " v" + rec.version + " (restart AuraSprout to apply)")
              : ("Installed " + rec.appId + " v" + rec.version),
            false
          );
          await refreshAll();
        }, { label: lbl, button: latestBtn, buttonText: "Installing...", isInstall: true });
      });
    }
    var folderBtn = document.getElementById("btn-cat-install-folder");
    if (folderBtn) {
      folderBtn.addEventListener("click", function () {
        var lbl = "Installing " + app.appId + "...";
        runAction(async function () {
          if (!hasPywebview()) return;
          var dest = await window.pywebview.api.pick_directory("Select target install folder");
          if (!dest) return;
          var instPayload = {
            appId: app.appId,
            source: app.source,
            destDir: dest,
            editable: Boolean(edChk && edChk.checked)
          };
          var pre = await promptDependencyPreflight(instPayload, app.appId);
          if (!pre.proceed) return;
          if (pre.installDeps.length) instPayload.installDeps = pre.installDeps;
          var rec = await installAppAsync(instPayload, lbl);
          if (rec.restartRecommended) showRestartBanner(rec.version);
          selectedAppId = rec.appId;
          showToast("Installed " + rec.appId + " v" + rec.version + " into " + dest, false);
          await refreshAll();
        }, { label: lbl, button: folderBtn, buttonText: "Installing...", isInstall: true });
      });
    }
    var removeBtn = document.getElementById("btn-cat-remove-app");
    if (removeBtn) {
      removeBtn.addEventListener("click", function () {
        runAction(async function () {
          await apiFetch("/api/v1/catalog/apps/" + encodeURIComponent(app.appId), {
            method: "DELETE"
          });
          selectedCatalogAppId = "";
          showToast("Removed " + app.appId + " from local catalog", false);
          await refreshAll();
        });
      });
    }
    box.querySelectorAll("[data-cat-install-ver]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var ver = btn.dataset.catInstallVer;
        var lbl = "Installing " + app.appId + " v" + ver + "...";
        runAction(async function () {
          var instPayload = {
            appId: app.appId,
            version: ver,
            channel: btn.dataset.catInstallCh,
            source: app.source,
            editable: Boolean(edChk && edChk.checked)
          };
          var pre = await promptDependencyPreflight(instPayload, app.appId);
          if (!pre.proceed) return;
          if (pre.installDeps.length) instPayload.installDeps = pre.installDeps;
          var rec = await installAppAsync(instPayload, lbl);
          if (rec.restartRecommended) showRestartBanner(rec.version);
          selectedAppId = rec.appId;
          showToast(
            rec.restartRecommended
              ? ("Updated " + rec.appId + " v" + rec.version + " (restart AuraSprout to apply)")
              : ("Installed " + rec.appId + " v" + rec.version),
            false
          );
          await refreshAll();
        }, { label: lbl, button: btn, buttonText: "Installing...", isInstall: true });
      });
    });
  }

  function renderCatalogList() {
    var box = document.getElementById("catalog-list");
    if (!box) return;
    if (!cachedCatalogApps.length) {
      if (cachedCatalogErrors.length) {
        var errMsgs = cachedCatalogErrors.map(function (e) {
          return "<div><strong>" + escapeHtml(e.url || "Catalog") + ":</strong> " + escapeHtml(e.error || "Failed to load") + "</div>";
        }).join("");
        box.innerHTML = "<div class='empty-state' style='color:var(--danger-text,#f87171);'>" + errMsgs + "</div>";
      } else {
        box.innerHTML = "<div class='empty-state'>No packages matched in selected catalog.</div>";
      }
      renderCatalogDetails();
      return;
    }
    if (!cachedCatalogApps.some(function (c) { return c.appId === selectedCatalogAppId; })) {
      selectedCatalogAppId = cachedCatalogApps[0].appId;
    }
    var html = "<div class='app-list-items'>";
    cachedCatalogApps.forEach(function (c) {
      var sel = c.appId === selectedCatalogAppId ? " selected" : "";
      var inst = cachedApps.find(function (a) { return a.appId === c.appId; });
      var instLabel = inst ? (" · installed v" + inst.version) : "";
      html += "<button type='button' class='app-list-item" + sel + "' data-select-cat='" + escapeHtml(c.appId) + "'>" +
        "<div class='app-item-top'>" +
        "<span class='app-item-name' title='" + escapeHtml(c.displayName || c.name) + "'>" + escapeHtml(c.displayName || c.name) + "</span>" +
        "<span class='app-item-ver'>v" + escapeHtml(c.latestVersion) + "</span>" +
        "</div>" +
        "<div class='app-item-sub'>" + escapeHtml(c.appId) + " · " + escapeHtml(c.channel) + escapeHtml(instLabel) + "</div>" +
        "</button>";
    });
    box.innerHTML = html + "</div>";
    box.querySelectorAll("[data-select-cat]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        selectedCatalogAppId = btn.dataset.selectCat;
        renderCatalogList();
        renderCatalogDetails();
      });
    });
    renderCatalogDetails();
  }

  async function loadCatalog() {
    var qEl = document.getElementById("catalog-search");
    var chEl = document.getElementById("catalog-channel-filter");
    var srcEl = document.getElementById("catalog-source-filter");
    var params = [];
    if (qEl && qEl.value.trim()) params.push("q=" + encodeURIComponent(qEl.value.trim()));
    if (chEl && chEl.value) params.push("channel=" + encodeURIComponent(chEl.value));
    if (srcEl && srcEl.value) params.push("source=" + encodeURIComponent(srcEl.value));
    var qs = params.length ? ("?" + params.join("&")) : "";
    var data = await apiFetch("/api/v1/catalog" + qs);
    cachedCatalogApps = data.apps || [];
    cachedCatalogErrors = data.errors || [];
    setText("nav-count-catalog", cachedCatalogApps.length);
    renderCatalogList();
    renderAppsList();
    if (cachedCatalogErrors.length) {
      var firstErr = cachedCatalogErrors[0];
      showToast("Catalog error (" + (firstErr.url || "source") + "): " + (firstErr.error || "unreachable"), true);
    }
  }

  async function inspectMvenvPackages(name) {
    var card = document.getElementById("mvenv-packages-card");
    var titleEl = document.getElementById("mvenv-packages-title");
    var bodyEl = document.getElementById("mvenv-packages-body");
    if (!card || !bodyEl) return;
    var data = await apiFetch("/api/v1/runtimes/mvenvs/" + encodeURIComponent(name) + "/packages");
    card.style.display = "block";
    if (titleEl) {
      titleEl.textContent = "Packages in " + data.name + " (" + (data.packages ? data.packages.length : 0) + ")";
    }
    bodyEl.textContent = (data.packages && data.packages.length)
      ? data.packages.join("\n")
      : "(no packages recorded)";
  }

  var cachedMvenvGraph = { mvenvs: [], apps: [], edges: [], availableProfiles: [] };

  function renderCatalogMvenvProfiles() {
    var box = document.getElementById("mvenv-profiles-list");
    if (!box) return;
    var profiles = cachedMvenvGraph.availableProfiles || [];
    if (!profiles.length) {
      box.innerHTML = "<div class='empty-state'>No curated MVenv profiles loaded yet. Click <strong>Fetch Profiles</strong> above.</div>";
      return;
    }
    var html = "<div class='table-wrap'><table><thead><tr>" +
      "<th>Profile</th><th>Version</th><th>Python</th><th>Compatible Apps</th><th>Status</th><th class='actions-head'>Action</th>" +
      "</tr></thead><tbody>";
    profiles.forEach(function (p) {
      var statusLabel = !p.installed ? "Not Installed" : (p.updateAvailable ? "Update Available" : "Installed");
      var btnLabel = !p.installed ? "Make MVenv" : (p.updateAvailable ? "Update MVenv" : "Re-Sync");
      var btnCls = !p.installed || p.updateAvailable ? "" : "secondary";
      html += "<tr><td><strong>" + escapeHtml(p.name) + "</strong>" +
        (p.description ? "<div class='muted' style='font-size:12px;'>" + escapeHtml(p.description) + "</div>" : "") + "</td>" +
        "<td class='num'>v" + escapeHtml(p.version || "1.0.0") + "</td>" +
        "<td class='muted'>" + escapeHtml(p.preferredPython || p.pythonVersion || "-") + "</td>" +
        "<td class='muted'>" + escapeHtml((p.compatibleApps || []).join(", ") || "-") + "</td>" +
        "<td><span class='badge'>" + escapeHtml(statusLabel) + "</span></td>" +
        "<td class='actions-cell'><button class='" + btnCls + " btn-xs' data-make-profile='" + escapeHtml(p.name) +
        "' data-profile-source='" + escapeHtml(p.source || "") + "'>" + btnLabel + "</button></td></tr>";
    });
    box.innerHTML = html + "</tbody></table></div>";

    box.querySelectorAll("[data-make-profile]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        runAction(async function () {
          var srcInput = document.getElementById("mvenv-catalog-source");
          var src = btn.dataset.profileSource || (srcInput ? srcInput.value.trim() : "");
          var res = await apiFetch("/api/v1/runtimes/mvenvs/sync", {
            method: "POST",
            body: JSON.stringify({ name: btn.dataset.makeProfile, source: src || null })
          });
          var relinkCount = (res.relinkedApps || []).length;
          showToast(
            "MVenv " + res.mvenv + " " + res.action + " (v" + res.version + ")" +
            (relinkCount ? " · resolved " + relinkCount + " app(s)" : ""),
            false
          );
          await loadRuntimes(src || null);
          if (typeof loadApps === "function") await loadApps();
        });
      });
    });
  }

  function closePipConfirmModal() {
    var modal = document.getElementById("pip-audit-confirm-modal");
    if (modal) modal.classList.remove("open");
    pipConfirmAction = null;
  }

  function openPipConfirmModal(title, desc, items, onConfirm) {
    var modal = document.getElementById("pip-audit-confirm-modal");
    if (!modal) return;
    setText("pip-audit-confirm-title", title);
    setText("pip-audit-confirm-badge", items.length + " item(s)");
    setText("pip-audit-confirm-desc", desc);
    var pathsEl = document.getElementById("pip-audit-confirm-paths");
    if (pathsEl) {
      pathsEl.textContent = items.map(function (it) {
        return "- " + it.packageName + " (" + it.installedVersion + ", " + it.installType + ") in " + it.venvPath +
          (it.targetPath ? " -> " + it.targetPath : "");
      }).join("\n");
    }
    pipConfirmAction = onConfirm;
    modal.classList.add("open");
  }

  function updatePipAuditChrome() {
    var runBtn = document.getElementById("btn-pip-audit-run");
    var cancelBtn = document.getElementById("btn-pip-audit-cancel");
    var removeAllBtn = document.getElementById("btn-pip-audit-remove-all");
    var progressWrap = document.getElementById("pip-audit-progress");
    var progressBar = document.getElementById("pip-audit-progress-bar");
    var summaryEl = document.getElementById("pip-audit-summary");
    var isRunning = pipAuditStatus && pipAuditStatus.state === "running";

    if (runBtn) runBtn.disabled = isRunning;
    if (cancelBtn) cancelBtn.style.display = isRunning ? "inline-flex" : "none";

    var report = pipAuditStatus ? pipAuditStatus.report : null;
    var shadowFindings = report && report.findings
      ? report.findings.filter(function (f) { return f.classification === "shadow" && !f.isActiveInterpreter; })
      : [];
    if (removeAllBtn) {
      removeAllBtn.style.display = shadowFindings.length > 0 && !isRunning ? "inline-flex" : "none";
      removeAllBtn.textContent = "Remove All Shadow Instances (" + shadowFindings.length + ")";
    }

    if (progressWrap) {
      progressWrap.style.display = isRunning ? "block" : "none";
    }
    if (isRunning) {
      var cur = pipAuditStatus.current || 0;
      var tot = pipAuditStatus.total || 0;
      var pct = tot > 0 ? Math.min(100, Math.round((cur / tot) * 100)) : 8;
      setText("pip-audit-progress-msg", pipAuditStatus.message || "Scanning...");
      setText("pip-audit-progress-count", cur + " / " + tot);
      if (progressBar) {
        progressBar.className = "progress-fill";
        progressBar.style.width = pct + "%";
      }
    }

    if (summaryEl) {
      if (isRunning) {
        summaryEl.textContent = "Audit running...";
      } else if (report && report.summary) {
        var s = report.summary;
        summaryEl.textContent =
          "Scanned " + s.scannedVenvCount + " venv(s) across " + s.catalogAppCount +
          " catalog app(s): " + s.shadowCount + " shadow/rogue, " + s.managedCount + " managed.";
      } else if (pipAuditStatus && pipAuditStatus.message) {
        summaryEl.textContent = pipAuditStatus.message;
      }
    }
    setText("count-pip-audit", report && report.summary ? report.summary.shadowCount || 0 : 0);
  }

  function stopPipAuditPolling() {
    if (pipAuditPollTimer) {
      window.clearInterval(pipAuditPollTimer);
      pipAuditPollTimer = null;
    }
  }

  async function refreshPipAuditStatus() {
    try {
      pipAuditStatus = await apiJson("/api/v1/runtimes/pip-audit/status");
    } catch (err) {
      stopPipAuditPolling();
      return;
    }
    updatePipAuditChrome();
    if (activeRuntimeTab === "audit") {
      renderPipAuditView();
    }
    if (!pipAuditStatus || pipAuditStatus.state !== "running") {
      stopPipAuditPolling();
    }
  }

  async function startPipAudit() {
    var banner = document.getElementById("pip-audit-result-banner");
    if (banner) banner.style.display = "none";
    pipAuditStatus = await apiJson("/api/v1/runtimes/pip-audit/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({})
    });
    updatePipAuditChrome();
    if (activeRuntimeTab === "audit") renderPipAuditView();
    stopPipAuditPolling();
    if (pipAuditStatus && pipAuditStatus.state === "running") {
      pipAuditPollTimer = window.setInterval(function () {
        refreshPipAuditStatus().catch(function () {});
      }, 350);
    }
  }

  async function cancelPipAudit() {
    pipAuditStatus = await apiJson("/api/v1/runtimes/pip-audit/cancel", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({})
    });
    updatePipAuditChrome();
  }

  async function executePipRemoval(payload) {
    var res = await apiJson("/api/v1/runtimes/pip-audit/remove", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    if (res && res.auditStatus) {
      pipAuditStatus = res.auditStatus;
    }
    var sum = (res && res.summary) || { removedCount: 0, failedCount: 0, blockedCount: 0, skippedCount: 0 };
    var msg = "Removed: " + sum.removedCount + " · Failed: " + sum.failedCount +
      (sum.blockedCount ? " · Blocked (active interpreter): " + sum.blockedCount : "") +
      (sum.skippedCount ? " · Skipped (managed): " + sum.skippedCount : "");
    var banner = document.getElementById("pip-audit-result-banner");
    if (banner) {
      var details = [];
      ((res && res.failed) || []).forEach(function (it) {
        details.push("FAILED " + it.packageName + " (" + it.venvPath + "): " + (it.error || "unknown error"));
      });
      ((res && res.blocked) || []).forEach(function (it) {
        details.push("BLOCKED " + it.packageName + " (" + it.venvPath + "): " + (it.error || "active interpreter"));
      });
      banner.style.display = "block";
      banner.textContent = msg + (details.length ? " — " + details.join(" | ") : "");
    }
    showToast(msg, sum.failedCount > 0 || sum.blockedCount > 0);
    updatePipAuditChrome();
    renderPipAuditView();
  }

  function renderPipAuditView() {
    var box = document.getElementById("runtimes-list");
    if (!box) return;
    updatePipAuditChrome();
    var report = pipAuditStatus ? pipAuditStatus.report : null;
    if (!report) {
      if (pipAuditStatus && pipAuditStatus.state === "running") {
        box.innerHTML = "<div class='empty-state'>Scanning discovered virtual environments...</div>";
      } else {
        box.innerHTML = "<div class='empty-state'>No pip audit has been run yet. Click <strong>Run Pip Audit</strong> to scan all discovered venvs and mvenvs.</div>";
      }
      return;
    }
    var findings = report.findings || [];
    if (!findings.length) {
      box.innerHTML = "<div class='empty-state'>Clean! No shadow or managed pip installs of catalog apps were found across " +
        escapeHtml(String((report.scannedVenvs || []).length)) + " scanned environment(s).</div>";
      return;
    }

    var groups = {};
    findings.forEach(function (f) {
      var key = pipAuditGroupBy === "venv" ? f.venvPath : f.appName;
      if (!groups[key]) groups[key] = [];
      groups[key].push(f);
    });

    var html = "";
    Object.keys(groups).sort().forEach(function (groupKey) {
      var items = groups[groupKey];
      var removableShadows = items.filter(function (it) {
        return it.classification === "shadow" && !it.isActiveInterpreter;
      });
      html += "<div style='margin-bottom:14px; border:1px solid var(--border); border-radius:8px; overflow:hidden;'>";
      html += "<div style='display:flex; justify-content:space-between; align-items:center; padding:8px 12px; background:var(--bg-elevated); border-bottom:1px solid var(--border); gap:8px;'>";
      html += "<div><strong>" + escapeHtml(groupKey) + "</strong> <span class='muted'>(" + items.length + " install" + (items.length === 1 ? "" : "s") + ")</span></div>";
      if (pipAuditGroupBy === "app" && removableShadows.length > 0) {
        html += "<button class='danger btn-xs' type='button' data-pip-remove-app='" + escapeHtml(groupKey) + "'>Remove All Shadow for App (" + removableShadows.length + ")</button>";
      }
      html += "</div>";
      html += "<div class='table-wrap'><table><thead><tr>" +
        "<th>" + (pipAuditGroupBy === "venv" ? "App / Package" : "Venv / Environment") + "</th>" +
        "<th>Version</th><th>Type</th><th>Status</th><th>Target Path</th><th class='actions-head'>Action</th>" +
        "</tr></thead><tbody>";

      items.forEach(function (f) {
        var primaryLabel = pipAuditGroupBy === "venv" ? f.appName : f.venvPath;
        var subLabel = pipAuditGroupBy === "venv"
          ? (f.packageName !== f.appName ? f.packageName : "")
          : (f.packageName !== f.appName ? "pkg: " + f.packageName : "");
        var statusBadge = f.classification === "shadow"
          ? "<span class='badge' style='background:var(--danger-soft); color:var(--danger-text);'>shadow/rogue</span>"
          : "<span class='badge' style='background:var(--ok-soft); color:var(--ok-text);'>managed</span>";
        if (f.isActiveInterpreter) {
          statusBadge += " <span class='tag' title='AuraSprout active running interpreter — protected'>active</span>";
        }
        var typeBadge = f.installType === "editable"
          ? "<span class='tag' style='background:var(--warn-soft); color:var(--warn-text);'>editable</span>"
          : "<span class='tag'>" + escapeHtml(f.installType || "wheel") + "</span>";
        var actionHtml = f.isActiveInterpreter
          ? "<button class='secondary btn-xs' type='button' disabled title='Protected: AuraSprout active running interpreter'>Protected</button>"
          : "<button class='" + (f.classification === "shadow" ? "danger" : "secondary") + " btn-xs' type='button' " +
            "data-pip-remove-one='1' data-app='" + escapeHtml(f.appName) + "' data-pkg='" + escapeHtml(f.packageName) + "' " +
            "data-venv='" + escapeHtml(f.venvPath) + "' data-cls='" + escapeHtml(f.classification) + "' " +
            "data-ver='" + escapeHtml(f.installedVersion) + "' data-type='" + escapeHtml(f.installType) + "' " +
            "data-target='" + escapeHtml(f.targetPath || "") + "'>Remove</button>";

        html += "<tr>" +
          "<td><span class='mono-trunc mono-trunc-wide' title='" + escapeHtml(primaryLabel) + "'>" + escapeHtml(primaryLabel) + "</span>" +
          (subLabel ? "<div class='muted' style='font-size:11px;'>" + escapeHtml(subLabel) + "</div>" : "") + "</td>" +
          "<td>" + escapeHtml(f.installedVersion) + "</td>" +
          "<td>" + typeBadge + "</td>" +
          "<td>" + statusBadge + "</td>" +
          "<td><span class='mono-trunc' title='" + escapeHtml(f.targetPath || "") + "'>" + escapeHtml(f.targetPath || "-") + "</span></td>" +
          "<td class='actions-cell'>" + actionHtml + "</td>" +
          "</tr>";
      });
      html += "</tbody></table></div></div>";
    });
    box.innerHTML = html;

    box.querySelectorAll("[data-pip-remove-one]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var item = {
          appName: btn.dataset.app,
          packageName: btn.dataset.pkg,
          venvPath: btn.dataset.venv,
          classification: btn.dataset.cls,
          installedVersion: btn.dataset.ver,
          installType: btn.dataset.type,
          targetPath: btn.dataset.target
        };
        var isManaged = item.classification === "managed";
        openPipConfirmModal(
          isManaged ? "Remove Managed Install?" : "Remove Shadow Install?",
          isManaged
            ? "This is a MANAGED install expected by AuraSprout. Only remove it if you explicitly intend to uninstall it from this environment."
            : "This shadow/rogue pip install will be uninstalled using pip uninstall -y and re-verified.",
          [item],
          function () {
            runAction(async function () {
              await executePipRemoval({
                scope: "single",
                appName: item.appName,
                venvPath: item.venvPath,
                allowManaged: isManaged
              });
            });
          }
        );
      });
    });

    box.querySelectorAll("[data-pip-remove-app]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var appName = btn.dataset.pipRemoveApp;
        var targets = (report.findings || []).filter(function (f) {
          return f.appName === appName && f.classification === "shadow" && !f.isActiveInterpreter;
        });
        if (!targets.length) return;
        openPipConfirmModal(
          "Remove All Shadow Installs for " + appName,
          "The following " + targets.length + " shadow/rogue instance(s) will be removed. Managed installs and AuraSprout's active interpreter are excluded.",
          targets,
          function () {
            runAction(async function () {
              await executePipRemoval({ scope: "app", appName: appName });
            });
          }
        );
      });
    });
  }

  function renderRuntimesTable() {
    var box = document.getElementById("runtimes-list");
    if (!box) return;
    var mvenvs = cachedRuntimes.filter(function (r) { return Boolean(r.isMvenv); });
    var hosts = cachedRuntimes.filter(function (r) { return !r.isMvenv; });
    var graphApps = cachedMvenvGraph.apps || [];
    var graphMvenvs = {};
    (cachedMvenvGraph.mvenvs || []).forEach(function (gm) { graphMvenvs[gm.name] = gm; });
    setText("count-mvenvs", mvenvs.length);
    setText("count-graph", graphApps.length);
    setText("count-hostpy", hosts.length);
    var auditControls = document.getElementById("pip-audit-controls");
    if (auditControls) {
      auditControls.style.display = activeRuntimeTab === "audit" ? "block" : "none";
    }
    var auditShadowCount = 0;
    if (pipAuditStatus && pipAuditStatus.report && pipAuditStatus.report.summary) {
      auditShadowCount = pipAuditStatus.report.summary.shadowCount || 0;
    }
    setText("count-pip-audit", auditShadowCount);

    if (activeRuntimeTab === "audit") {
      renderPipAuditView();
      return;
    }

    if (activeRuntimeTab === "graph") {
      if (!graphApps.length) {
        box.innerHTML = "<div class='empty-state'>No installed apps in the App-MVenv graph yet.</div>";
        return;
      }
      var gHtml = "<div class='table-wrap'><table><thead><tr>" +
        "<th>App</th><th>Bound MVenv</th><th>Declared / Compatible</th><th>Status</th><th class='actions-head'>Relink</th>" +
        "</tr></thead><tbody>";
      graphApps.forEach(function (a) {
        var compatList = [a.declaredMvenv].concat(a.compatibleMvenvs || []).filter(Boolean);
        var uniqueCompat = compatList.filter(function (v, idx, arr) { return arr.indexOf(v) === idx; });
        var options = mvenvs.map(function (m) {
          var sel = m.name === a.mvenvName ? " selected" : "";
          return "<option value='" + escapeHtml(m.name) + "'" + sel + ">" + escapeHtml(m.name) + "</option>";
        }).join("");
        gHtml += "<tr><td><strong>" + escapeHtml(a.appId) + "</strong> <span class='muted'>v" + escapeHtml(a.version) + "</span></td>" +
          "<td>" + escapeHtml(a.mvenvName || "-") + (a.mvenvVersion ? " <span class='muted'>v" + escapeHtml(a.mvenvVersion) + "</span>" : "") + "</td>" +
          "<td class='muted'>" + escapeHtml(uniqueCompat.join(", ") || "-") + "</td>" +
          "<td><span class='badge'>" + escapeHtml(a.status) + "</span></td>" +
          "<td class='actions-cell'><div class='btn-row'>" +
          "<select class='relink-target-select' data-relink-select='" + escapeHtml(a.appId) + "'>" + options + "</select>" +
          "<button class='secondary btn-xs' data-relink-app='" + escapeHtml(a.appId) + "'>Relink</button>" +
          "</div></td></tr>";
      });
      box.innerHTML = gHtml + "</tbody></table></div>";
      box.querySelectorAll("[data-relink-app]").forEach(function (btn) {
        btn.addEventListener("click", function () {
          runAction(async function () {
            var appId = btn.dataset.relinkApp;
            var sel = box.querySelector("[data-relink-select='" + appId + "']");
            var target = sel ? sel.value : "";
            if (!target) return;
            await apiFetch("/api/v1/runtimes/mvenvs/relink", {
              method: "POST",
              body: JSON.stringify({ appId: appId, targetMvenv: target })
            });
            showToast("Relinked " + appId + " -> " + target, false);
            await loadRuntimes();
            if (typeof loadApps === "function") await loadApps();
          });
        });
      });
      return;
    }

    var items = activeRuntimeTab === "mvenvs" ? mvenvs : hosts;
    if (!items.length) {
      box.innerHTML = "<div class='empty-state'>" +
        (activeRuntimeTab === "mvenvs" ? "No Sovereign MVenvs created yet." : "No host Python interpreters discovered.") +
        "</div>";
      return;
    }

    var html = "<div class='table-wrap'><table><thead><tr>" +
      "<th>Name</th><th>Python / Profile</th><th>Details</th><th>Executable</th>" +
      (activeRuntimeTab === "mvenvs" ? "<th class='actions-head'>Actions</th>" : "") +
      "</tr></thead><tbody>";
    items.forEach(function (r) {
      var caps = r.capabilities || {};
      var gm = graphMvenvs[r.name];
      var linkedStr = gm ? (" · " + (gm.appIds || []).length + " apps") : "";
      var updBadge = (gm && gm.updateAvailable) ? " <span class='badge'>Update v" + escapeHtml(gm.catalogVersion || "") + "</span>" : "";
      var profVer = gm ? (" (profile v" + escapeHtml(gm.version || "1.0.0") + ")") : "";
      var detailStr = r.isMvenv
        ? ((caps.packages || "0") + " pkgs" + (caps.sovereign === "True" ? " · Sovereign" : "") + linkedStr)
        : ((caps.architecture || "") + (caps.hasTkinter === "True" ? " · Tk" : ""));
      html += "<tr><td><strong>" + escapeHtml(r.name) + "</strong>" + updBadge + "</td>" +
        "<td class='num'>" + escapeHtml(r.version) + escapeHtml(profVer) + "</td>" +
        "<td class='muted'>" + escapeHtml(detailStr || "-") + "</td>" +
        "<td><span class='mono-trunc mono-trunc-wide' title='" + escapeHtml(r.pythonExecutable) + "'>" +
        escapeHtml(r.pythonExecutable) + "</span></td>" +
        (activeRuntimeTab === "mvenvs"
          ? "<td class='actions-cell'><div class='btn-row'>" +
            "<button class='secondary btn-xs' data-verify-mvenv='" + escapeHtml(r.name) + "'>Verify</button>" +
            "<button class='secondary btn-xs' data-pkgs-mvenv='" + escapeHtml(r.name) + "'>Packages</button>" +
            "<button class='danger btn-xs' data-delete-mvenv='" + escapeHtml(r.name) + "'>Delete</button>" +
            "</div></td>"
          : "") +
        "</tr>";
    });
    box.innerHTML = html + "</tbody></table></div>";

    box.querySelectorAll("[data-verify-mvenv]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        runAction(async function () {
          var res = await apiFetch("/api/v1/runtimes/mvenvs/" + encodeURIComponent(btn.dataset.verifyMvenv) + "/verify", {
            method: "POST",
            body: "{}"
          });
          showToast(res.valid ? ("MVenv " + btn.dataset.verifyMvenv + " verified") : ("Verify failed: " + (res.error || "")), !res.valid);
        });
      });
    });
    box.querySelectorAll("[data-pkgs-mvenv]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        runAction(async function () {
          await inspectMvenvPackages(btn.dataset.pkgsMvenv);
        });
      });
    });
    box.querySelectorAll("[data-delete-mvenv]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        runAction(async function () {
          var mvName = btn.dataset.deleteMvenv;
          var res;
          try {
            res = await apiFetch("/api/v1/runtimes/mvenvs/" + encodeURIComponent(mvName), {
              method: "DELETE"
            });
          } catch (err) {
            if (err && err.status === 409 && err.payload) {
              var p = err.payload;
              var resolutions = p.resolutions || [];
              if (p.allResolvable && resolutions.length) {
                var lines = resolutions.map(function (r) { return "• " + r.appId + " → " + r.toMvenv; }).join("\n");
                if (!window.confirm(
                  "MVenv '" + mvName + "' is currently used by:\n" + lines +
                  "\n\nRelink these app(s) to their resolved MVenv(s) and delete '" + mvName + "'?"
                )) {
                  return;
                }
                res = await apiFetch("/api/v1/runtimes/mvenvs/" + encodeURIComponent(mvName) + "?relink=1", {
                  method: "DELETE"
                });
              } else {
                var depList = (p.dependents || []).join(", ");
                if (!window.confirm(
                  "MVenv '" + mvName + "' is used by: " + depList +
                  "\nNo automatic replacement was found for: " + ((p.unresolved || []).join(", ") || depList) +
                  ".\n\nYou can pin/move them from the Installed Apps pane first, or click OK to force-delete '" + mvName + "'."
                )) {
                  return;
                }
                res = await apiFetch("/api/v1/runtimes/mvenvs/" + encodeURIComponent(mvName) + "?force=1", {
                  method: "DELETE"
                });
              }
            } else {
              throw err;
            }
          }
          var relinked = (res && res.relinkedApps) || [];
          var msg = "Deleted MVenv " + mvName;
          if (relinked.length) {
            msg += " · relinked " + relinked.map(function (x) { return x.appId + " -> " + x.toMvenv; }).join(", ");
          }
          showToast(msg, false);
          await loadRuntimes();
          if (typeof loadApps === "function") await loadApps();
        });
      });
    });
  }

  function renderDoctorPanel() {
    var box = document.getElementById("doctor-panel");
    if (!box) return;
    if (!cachedDoctorReport) {
      box.className = "muted";
      box.textContent = 'Click "Run Doctor" to inspect runtime backend, cache volume, generational MVenvs, and shadow pip installs.';
      return;
    }
    var rt = cachedDoctorReport.runtime || {};
    var profiles = cachedDoctorReport.profiles || [];
    var audit = cachedDoctorReport.pip_audit || {};
    var summary = audit.summary || {};
    var sameVolBadge = rt.cache_same_volume
      ? "<span class='tag' style='color:var(--ok-text);'>same volume</span>"
      : "<span class='tag' style='color:var(--warn-text);'>cross volume</span>";

    var editableHtml = "";
    if (rt.editable_deps_hash_ok === null || rt.editable_deps_hash_ok === undefined) {
      editableHtml = "<span class='tag'>N/A (wheel/standalone)</span>";
    } else if (rt.editable_deps_hash_ok === true) {
      editableHtml = "<span class='tag' style='color:var(--ok-text);'>OK</span>";
    } else {
      editableHtml = "<span class='tag' style='color:var(--danger-text);'>DRIFT / missing stamp</span>";
    }

    var backendTitle = escapeHtml(rt.backend_path || "");
    var idxUrl = rt.active_index_url ? escapeHtml(rt.active_index_url) : "-";
    var html = "<div class='meta-grid'>" +
      "<div><div class='meta-label'>Backend</div><div class='meta-val' title='" + backendTitle + "'>" +
      escapeHtml(rt.backend_kind || "pip") + " (" + escapeHtml(rt.backend_version || "unknown") + ")</div></div>" +
      "<div><div class='meta-label'>UV Cache</div><div class='meta-val' title='" + escapeHtml(rt.uv_cache_dir || "") + "'>" +
      escapeHtml(rt.uv_cache_dir || "-") + " " + sameVolBadge + "</div></div>" +
      "<div><div class='meta-label'>Active Index</div><div class='meta-val' title='" + idxUrl + "'>" +
      escapeHtml(rt.active_index_source || "-") + (rt.active_index_url ? (" · " + idxUrl) : "") + "</div></div>" +
      "<div><div class='meta-label'>Editable Deps Hash</div><div class='meta-val'>" + editableHtml + "</div></div>" +
      "</div>";

    var warnings = Array.isArray(rt.warnings) ? rt.warnings : [];
    if (warnings.length) {
      html += "<div style='margin:8px 0;padding:8px 10px;border-radius:6px;border:1px solid rgba(245,158,11,0.35);background:var(--warn-soft);color:var(--warn-text);font-size:12px;'>";
      warnings.forEach(function (w) {
        html += "<div>" + escapeHtml(w) + "</div>";
      });
      html += "</div>";
    }

    html += "<div style='margin-top:10px;'>";
    if (!profiles.length) {
      html += "<div class='muted' style='margin-bottom:8px;'>No generational MVenv profiles found.</div>";
    } else {
      html += "<div class='table-wrap'><table><thead><tr>" +
        "<th>Profile</th><th>Active Gen</th><th class='num'>Retired</th>" +
        "<th class='num'>Tombstoned</th><th class='num'>GC Deferred</th>" +
        "<th class='num'>Relink Drift</th><th>Lock</th><th class='actions-head'>Actions</th>" +
        "</tr></thead><tbody>";
      profiles.forEach(function (p) {
        var driftStyle = (p.relink_drift || 0) > 0 ? " style='color:var(--warn-text);font-weight:600;'" : "";
        var retiredCount = p.retired_count || 0;
        var canRollback = retiredCount > 0;
        var hashLabel = p.hash_enforced ? "hashed" : "unhashed";
        html += "<tr>" +
          "<td><strong>" + escapeHtml(p.profile_name) + "</strong></td>" +
          "<td><span class='mono-trunc'>" + escapeHtml(p.active_generation_id || "-") + "</span></td>" +
          "<td class='num'>" + escapeHtml(retiredCount) + "</td>" +
          "<td class='num'>" + escapeHtml(p.tombstoned_count || 0) + "</td>" +
          "<td class='num'>" + escapeHtml(p.gc_deferred_count || 0) + "</td>" +
          "<td class='num'" + driftStyle + ">" + escapeHtml(p.relink_drift || 0) + "</td>" +
          "<td><span class='tag'>" + escapeHtml(p.lock_mode || "uv-hashed") + " · " + hashLabel + "</span></td>" +
          "<td class='actions-cell'><button class='secondary btn-xs' type='button' data-doctor-rollback='" +
          escapeHtml(p.profile_name) + "'" + (canRollback ? "" : " disabled title='No retired generation available'") +
          ">Rollback</button></td>" +
          "</tr>";
      });
      html += "</tbody></table></div>";
    }
    html += "</div>";

    var catalogAppCount = summary.catalogAppCount != null
      ? summary.catalogAppCount
      : ((audit.catalogApps || []).length);
    var scannedVenvCount = summary.scannedVenvCount != null
      ? summary.scannedVenvCount
      : ((audit.scannedVenvs || []).length);
    var shadowCount = summary.shadowCount || 0;
    var managedCount = summary.managedCount || 0;
    var totalFindings = summary.totalFindings || 0;
    var errorCount = summary.errorCount || 0;
    var shadowTagColor = shadowCount > 0 ? "var(--danger-text)" : "var(--ok-text)";
    html += "<div style='margin-top:10px;display:flex;flex-wrap:wrap;gap:8px;align-items:center;font-size:12px;'>" +
      "<span class='muted'>Shadow Pip Audit:</span>" +
      "<span class='tag' style='color:" + shadowTagColor + ";'>shadow: " + escapeHtml(shadowCount) + "</span>" +
      "<span class='tag'>managed: " + escapeHtml(managedCount) + "</span>" +
      "<span class='tag'>findings: " + escapeHtml(totalFindings) + "</span>" +
      "<span class='tag'>scanned venvs: " + escapeHtml(scannedVenvCount) + "</span>" +
      "<span class='tag'>catalog apps: " + escapeHtml(catalogAppCount) + "</span>" +
      (errorCount > 0 ? ("<span class='tag' style='color:var(--warn-text);'>errors: " + escapeHtml(errorCount) + "</span>") : "") +
      "</div>";

    box.className = "";
    box.innerHTML = html;

    box.querySelectorAll("[data-doctor-rollback]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var name = btn.dataset.doctorRollback;
        runAction(async function () {
          var res = await apiFetch("/api/v1/runtimes/mvenvs/" + encodeURIComponent(name) + "/rollback", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({})
          });
          var apps = (res.affected_apps || []).join(", ") || "none";
          showToast("Rolled back " + res.mvenv + " -> " + res.generation_id + " (apps: " + apps + ")", false);
          await loadDoctor();
          await loadRuntimes();
        }, { button: btn, label: "Rolling back " + name + "..." });
      });
    });
  }

  async function loadDoctor() {
    cachedDoctorReport = await apiFetch("/api/v1/runtimes/doctor");
    renderDoctorPanel();
    return cachedDoctorReport;
  }

  async function loadRuntimes(catalogSource, forceRefresh) {
    var data = await apiFetch("/api/v1/runtimes");
    cachedRuntimes = data.runtimes || [];
    try {
      var graphUrl = "/api/v1/runtimes/graph";
      var params = [];
      if (forceRefresh || catalogSource) params.push("refresh=1");
      if (catalogSource) params.push("source=" + encodeURIComponent(catalogSource));
      if (params.length) graphUrl += "?" + params.join("&");
      cachedMvenvGraph = await apiFetch(graphUrl);
    } catch (_e) {
      cachedMvenvGraph = { mvenvs: [], apps: [], edges: [], availableProfiles: [] };
    }
    setText("nav-count-runtimes", cachedRuntimes.length);
    renderCatalogMvenvProfiles();
    renderRuntimesTable();
  }

  document.addEventListener("DOMContentLoaded", async function () {
    document.querySelectorAll(".nav-btn").forEach(function (btn) {
      btn.addEventListener("click", function () {
        switchPage(btn.dataset.page);
      });
    });

    document.querySelectorAll("[data-runtime-tab]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        activeRuntimeTab = btn.dataset.runtimeTab;
        document.querySelectorAll("[data-runtime-tab]").forEach(function (b) {
          b.classList.toggle("active", b.dataset.runtimeTab === activeRuntimeTab);
        });
        renderRuntimesTable();
      });
    });

    var appsFilterEl = document.getElementById("apps-filter");
    if (appsFilterEl) appsFilterEl.addEventListener("input", renderAppsList);

    var masFilterApp = document.getElementById("mas-filter-app");
    var masFilterQ = document.getElementById("mas-filter-query");
    var masFilterRun = document.getElementById("mas-filter-running");
    if (masFilterApp) masFilterApp.addEventListener("change", renderMasServicesTable);
    if (masFilterQ) masFilterQ.addEventListener("input", renderMasServicesTable);
    if (masFilterRun) masFilterRun.addEventListener("change", renderMasServicesTable);

    var procFilterKind = document.getElementById("proc-filter-kind");
    var procFilterState = document.getElementById("proc-filter-state");
    var procFilterQ = document.getElementById("proc-filter-query");
    if (procFilterKind) procFilterKind.addEventListener("change", renderProcessesTable);
    if (procFilterState) procFilterState.addEventListener("change", renderProcessesTable);
    if (procFilterQ) procFilterQ.addEventListener("input", renderProcessesTable);

    var toggleInstallBtn = document.getElementById("btn-toggle-install-drawer");
    var closeInstallBtn = document.getElementById("btn-close-install-drawer");
    var installCard = document.getElementById("install-local-card");
    if (toggleInstallBtn && installCard) {
      toggleInstallBtn.addEventListener("click", function () {
        installCard.style.display = installCard.style.display === "none" ? "block" : "none";
      });
    }
    if (closeInstallBtn && installCard) {
      closeInstallBtn.addEventListener("click", function () {
        installCard.style.display = "none";
      });
    }

    var masAppSel = document.getElementById("mas-launch-app");
    if (masAppSel) masAppSel.addEventListener("change", updateMasLaunchDatalist);

    var refreshAllBtn = document.getElementById("btn-refresh-all");
    if (refreshAllBtn) refreshAllBtn.addEventListener("click", function () { runAction(refreshAll); });

    var refreshMasBtn = document.getElementById("btn-refresh-mas");
    if (refreshMasBtn) refreshMasBtn.addEventListener("click", function () { runAction(loadAllMasServices); });

    var refreshRuntimesBtn = document.getElementById("btn-refresh-runtimes");
    if (refreshRuntimesBtn) refreshRuntimesBtn.addEventListener("click", function () { runAction(loadRuntimes); });

    var doctorRefreshBtn = document.getElementById("btn-doctor-refresh");
    if (doctorRefreshBtn) {
      doctorRefreshBtn.addEventListener("click", function () {
        runAction(loadDoctor, { button: doctorRefreshBtn, label: "Running doctor diagnostics..." });
      });
    }
    var doctorGcBtn = document.getElementById("btn-doctor-gc");
    if (doctorGcBtn) {
      doctorGcBtn.addEventListener("click", function () {
        runAction(async function () {
          var res = await apiFetch("/api/v1/runtimes/mvenvs/gc", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({})
          });
          var items = res.results || [];
          var deleted = 0;
          var deferred = 0;
          var skipped = 0;
          items.forEach(function (it) {
            deleted += (it.deleted || []).length;
            deferred += (it.deferred || []).length;
            if (it.skipped_busy) skipped += 1;
          });
          showToast(
            "GC complete across " + items.length + " profile(s): deleted=" + deleted +
            ", deferred=" + deferred + (skipped ? (", skipped_busy=" + skipped) : ""),
            false
          );
          await loadDoctor();
          await loadRuntimes();
        }, { button: doctorGcBtn, label: "Running MVenv GC..." });
      });
    }

    var syncSharedBtn = document.getElementById("btn-sync-shared-mvenv");
    if (syncSharedBtn) {
      syncSharedBtn.addEventListener("click", function () {
        runAction(async function () {
          var srcInput = document.getElementById("mvenv-catalog-source");
          var src = srcInput ? srcInput.value.trim() : "";
          var res = await apiFetch("/api/v1/runtimes/mvenvs/sync", {
            method: "POST",
            body: JSON.stringify({ name: "auracore", source: src || null })
          });
          showToast("Synced " + res.mvenv + " (" + res.action + " v" + res.version + ")", false);
          await loadRuntimes(src || null);
          if (typeof loadApps === "function") await loadApps();
        });
      });
    }

    var mvSrcEl = document.getElementById("mvenv-catalog-source");
    if (mvSrcEl) {
      mvSrcEl.addEventListener("change", function () {
        runAction(function () {
          return loadRuntimes(mvSrcEl.value || null, true);
        });
      });
    }

    var fetchProfilesBtn = document.getElementById("btn-fetch-mvenv-profiles");
    if (fetchProfilesBtn) {
      fetchProfilesBtn.addEventListener("click", function () {
        runAction(async function () {
          var srcInput = document.getElementById("mvenv-catalog-source");
          var src = srcInput ? srcInput.value.trim() : "";
          await loadRuntimes(src || null, true);
          var count = (cachedMvenvGraph.availableProfiles || []).length;
          showToast("Loaded " + count + " catalog MVenv profile(s)", false);
        });
      });
    }
    if (refreshRuntimesBtn) refreshRuntimesBtn.addEventListener("click", function () { runAction(loadRuntimes); });

    var pruneMvenvsBtn = document.getElementById("btn-prune-mvenvs");
    if (pruneMvenvsBtn) {
      pruneMvenvsBtn.addEventListener("click", function () {
        runAction(async function () {
          var res = await apiFetch("/api/v1/runtimes/mvenvs/prune", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ hours: 24.0 })
          });
          showToast("Pruned " + (res.count || 0) + " stale MVenv(s)", false);
          await loadRuntimes();
        });
      });
    }

    var closeMvenvPkgsBtn = document.getElementById("btn-close-mvenv-pkgs");
    if (closeMvenvPkgsBtn) {
      closeMvenvPkgsBtn.addEventListener("click", function () {
        var c = document.getElementById("mvenv-packages-card");
        if (c) c.style.display = "none";
      });
    }

    var masManualStartBtn = document.getElementById("btn-mas-manual-start");
    if (masManualStartBtn) {
      masManualStartBtn.addEventListener("click", function () {
        runAction(async function () {
          var appSel = document.getElementById("mas-launch-app");
          var masInp = document.getElementById("mas-launch-id");
          var portInp = document.getElementById("mas-launch-port");
          var ovChk = document.getElementById("mas-launch-local-override");
          var appId = appSel ? appSel.value.trim() : "";
          var masId = masInp ? masInp.value.trim() : "";
          if (!appId || !masId) return;
          var payload = { allowLocalOverride: Boolean(ovChk && ovChk.checked) };
          if (portInp && portInp.value.trim()) payload.port = Number(portInp.value.trim());
          var res = await apiFetch(
            "/api/v1/apps/" + encodeURIComponent(appId) + "/services/" + encodeURIComponent(masId) + "/start",
            {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify(payload)
            }
          );
          showToast("Started MAS " + masId + " (PID " + (res.process ? res.process.pid : "-") + ")", false);
          await refreshAll();
        });
      });
    }

    var installLocalBtn = document.getElementById("btn-install-local");
    if (installLocalBtn) {
      installLocalBtn.addEventListener("click", function () {
        var inp = document.getElementById("install-pkg-path");
        var pkgPath = inp ? inp.value.trim() : "";
        if (!pkgPath) return;
        var lbl = "Installing package...";
        runAction(async function () {
          var rec = await installAppAsync({ packagePath: pkgPath }, lbl);
          if (inp) inp.value = "";
          if (installCard) installCard.style.display = "none";
          if (rec.restartRecommended) showRestartBanner(rec.version);
          selectedAppId = rec.appId;
          showToast("Installed " + rec.appId + " v" + rec.version, false);
          await refreshAll();
        }, { label: lbl, button: installLocalBtn, buttonText: "Installing..." });
      });
    }

    function wirePicker(btnId, inputId, methodName, title) {
      var btn = document.getElementById(btnId);
      if (!btn) return;
      btn.addEventListener("click", function () {
        runAction(async function () {
          if (!hasPywebview()) return;
          var picked = await window.pywebview.api[methodName](title);
          var inp = document.getElementById(inputId);
          if (picked && inp) inp.value = picked;
        });
      });
    }
    wirePicker("btn-browse-file", "install-pkg-path", "pick_file", "Select .apkg file");
    wirePicker("btn-browse-dir", "install-pkg-path", "pick_directory", "Select application source folder");
    wirePicker("btn-pub-browse-file", "pub-pkg-path", "pick_file", "Select .apkg to publish");
    wirePicker("btn-pub-browse-dir", "pub-pkg-path", "pick_directory", "Select app folder to publish");

    var pullCatalogBtn = document.getElementById("btn-pull-catalog");
    if (pullCatalogBtn) {
      pullCatalogBtn.addEventListener("click", function () {
        runAction(async function () {
          await apiFetch("/api/v1/catalog/pull", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({})
          });
          showToast("Catalogs synced", false);
          await refreshAll();
        });
      });
    }

    var pubPkgBtn = document.getElementById("btn-pub-pkg");
    if (pubPkgBtn) {
      pubPkgBtn.addEventListener("click", function () {
        runAction(async function () {
          var pEl = document.getElementById("pub-pkg-path");
          var chEl = document.getElementById("pub-pkg-channel");
          var pkgPath = pEl ? pEl.value.trim() : "";
          if (!pkgPath) return;
          var res = await apiFetch("/api/v1/catalog/publish", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              packagePath: pkgPath,
              channel: chEl ? chEl.value : "stable"
            })
          });
          if (pEl) pEl.value = "";
          showToast("Published " + res.appId + " v" + res.latestVersion, false);
          await refreshAll();
        });
      });
    }

    var pubGitBtn = document.getElementById("btn-pub-git");
    if (pubGitBtn) {
      pubGitBtn.addEventListener("click", function () {
        runAction(async function () {
          var uEl = document.getElementById("pub-git-url");
          var bEl = document.getElementById("pub-git-branch");
          var cEl = document.getElementById("pub-git-changelog");
          var chEl = document.getElementById("pub-pkg-channel");
          var gitUrl = uEl ? uEl.value.trim() : "";
          if (!gitUrl) return;
          var res = await apiFetch("/api/v1/catalog/publish", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              gitUrl: gitUrl,
              branch: bEl && bEl.value.trim() ? bEl.value.trim() : null,
              changelog: cEl && cEl.value.trim() ? cEl.value.trim() : null,
              channel: chEl ? chEl.value : "stable"
            })
          });
          if (uEl) uEl.value = "";
          if (cEl) cEl.value = "";
          showToast("Added Git app " + res.appId + " v" + res.latestVersion, false);
          await refreshAll();
        });
      });
    }

    var catPushBtn = document.getElementById("btn-cat-git-push");
    if (catPushBtn) {
      catPushBtn.addEventListener("click", function () {
        runAction(async function () {
          var mEl = document.getElementById("cat-push-msg");
          await apiFetch("/api/v1/catalog/git-push", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              commitMessage: mEl && mEl.value.trim() ? mEl.value.trim() : null
            })
          });
          if (mEl) mEl.value = "";
          showToast("Committed and pushed Git catalog", false);
        });
      });
    }

    var catBuildSiteBtn = document.getElementById("btn-cat-build-site");
    if (catBuildSiteBtn) {
      catBuildSiteBtn.addEventListener("click", function () {
        runAction(async function () {
          var res = await apiFetch("/api/v1/catalog/build-site", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({})
          });
          showToast("Generated static site: " + res.htmlPath, false);
        });
      });
    }

    var createMvenvBtn = document.getElementById("btn-create-mvenv");
    if (createMvenvBtn) {
      createMvenvBtn.addEventListener("click", function () {
        runAction(async function () {
          var nEl = document.getElementById("mvenv-name");
          var pEl = document.getElementById("mvenv-pkgs");
          var sEl = document.getElementById("mvenv-spec");
          var name = nEl ? nEl.value.trim() : "";
          if (!name) return;
          var payload = { name: name, sovereign: true };
          if (pEl && pEl.value.trim()) payload.packages = pEl.value.trim();
          if (sEl && sEl.value.trim()) payload.pythonSpec = sEl.value.trim();
          var rec = await apiFetch("/api/v1/runtimes/mvenvs", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload)
          });
          if (nEl) nEl.value = "";
          if (pEl) pEl.value = "";
          showToast("Created MVenv " + rec.name + " (" + rec.version + ")", false);
          await loadRuntimes();
        });
      });
    }

    var searchBtn = document.getElementById("btn-refresh-catalog");
    var searchInp = document.getElementById("catalog-search");
    var chFilter = document.getElementById("catalog-channel-filter");
    var srcFilter = document.getElementById("catalog-source-filter");
    if (searchBtn) searchBtn.addEventListener("click", function () { runAction(loadCatalog); });
    if (chFilter) chFilter.addEventListener("change", function () { runAction(loadCatalog); });
    if (srcFilter) srcFilter.addEventListener("change", function () { runAction(loadCatalog); });
    if (searchInp) {
      searchInp.addEventListener("keydown", function (ev) {
        if (ev.key === "Enter") runAction(loadCatalog);
      });
    }

    var attachBtn = document.getElementById("btn-attach-source");
    if (attachBtn) {
      attachBtn.addEventListener("click", function () {
        runAction(async function () {
          var inp = document.getElementById("catalog-source-url");
          var lbl = document.getElementById("catalog-source-label");
          var br = document.getElementById("catalog-source-branch");
          var def = document.getElementById("catalog-source-default");
          var url = inp ? inp.value.trim() : "";
          if (!url) return;
          await apiFetch("/api/v1/catalog/sources", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              url: url,
              label: lbl && lbl.value.trim() ? lbl.value.trim() : url,
              branch: br && br.value.trim() ? br.value.trim() : null,
              isDefault: Boolean(def && def.checked)
            })
          });
          if (inp) inp.value = "";
          if (lbl) lbl.value = "";
          if (br) br.value = "";
          showToast("Attached catalog source", false);
          await refreshAll();
        });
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
    var copyLogsBtn = document.getElementById("btn-copy-logs");
    if (copyLogsBtn) {
      copyLogsBtn.addEventListener("click", function () {
        runAction(async function () {
          var outEl = document.getElementById("process-logs-stdout");
          var errEl = document.getElementById("process-logs-stderr");
          var text = "=== STDOUT ===\n" + (outEl ? outEl.textContent : "") +
            "\n\n=== STDERR ===\n" + (errEl ? errEl.textContent : "");
          if (navigator.clipboard && navigator.clipboard.writeText) {
            await navigator.clipboard.writeText(text);
            showToast("Copied logs to clipboard", false);
          }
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
    var restartNowBtn = document.getElementById("btn-restart-now");
    if (restartNowBtn) {
      restartNowBtn.addEventListener("click", function () {
        restartNowBtn.disabled = true;
        restartNowBtn.textContent = "Restarting...";
        apiFetch("/api/v1/self/restart", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({})
        }).then(function () {
          showToast("Restarting AuraSprout...", false);
        }).catch(function (err) {
          restartNowBtn.disabled = false;
          restartNowBtn.textContent = "Restart Now";
          showToast(err && err.message ? err.message : String(err), true);
        });
      });
    }
    var refreshOpsBtn = document.getElementById("btn-refresh-operations");
    if (refreshOpsBtn) {
      refreshOpsBtn.addEventListener("click", function () {
        loadOperations().catch(function () {});
      });
    }
    var busyBanner = document.getElementById("busy-banner");
    if (busyBanner) {
      busyBanner.addEventListener("click", function () {
        if (cachedOperations.some(function (j) { return j.status === "running"; })) {
          switchPage("operations");
          loadOperations().catch(function () {});
        } else if (activeInstallJob) {
          openInstallModal();
        }
      });
      busyBanner.addEventListener("keydown", function (ev) {
        if (ev.key === "Enter" || ev.key === " ") {
          if (cachedOperations.some(function (j) { return j.status === "running"; })) {
            ev.preventDefault();
            switchPage("operations");
            loadOperations().catch(function () {});
          } else if (activeInstallJob) {
            ev.preventDefault();
            openInstallModal();
          }
        }
      });
    }
    var closeModalBtn = document.getElementById("btn-close-install-modal");
    var dismissModalBtn = document.getElementById("btn-dismiss-install-modal");
    var installModal = document.getElementById("install-progress-modal");
    if (closeModalBtn) closeModalBtn.addEventListener("click", closeInstallModal);
    if (dismissModalBtn) dismissModalBtn.addEventListener("click", closeInstallModal);
    if (installModal) {
      installModal.addEventListener("click", function (ev) {
        if (ev.target === installModal) closeInstallModal();
      });
    }
    document.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape" && installModalOpen) closeInstallModal();
    });
    window.setInterval(function () {
      var chk = document.getElementById("auto-refresh-procs");
      if (!chk || !chk.checked || (!csrfToken && !bridgeReady)) return;
      loadProcesses().catch(function () {});
      if (activePage === "mas") loadAllMasServices().catch(function () {});
      if (selectedAppId && activePage === "apps") loadAppDetails(selectedAppId).catch(function () {});
      if (activeLogProcessId && activePage === "processes") loadProcessLogs(activeLogProcessId).catch(function () {});
    }, 2500);
    window.setInterval(function () {
      if (!csrfToken && !bridgeReady) return;
      apiFetch("/api/v1/catalog/sync", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({})
      }).then(function () {
        return loadCatalog();
      }).catch(function () {});
    }, 600000);
    var pipRunBtn = document.getElementById("btn-pip-audit-run");
    var pipCancelBtn = document.getElementById("btn-pip-audit-cancel");
    var pipGroupSel = document.getElementById("pip-audit-group-by");
    var pipRemoveAllBtn = document.getElementById("btn-pip-audit-remove-all");
    var pipConfirmClose = document.getElementById("btn-close-pip-confirm");
    var pipConfirmCancel = document.getElementById("btn-cancel-pip-confirm");
    var pipConfirmOk = document.getElementById("btn-ok-pip-confirm");
    var pipConfirmModal = document.getElementById("pip-audit-confirm-modal");

    if (pipRunBtn) pipRunBtn.addEventListener("click", function () { runAction(startPipAudit); });
    if (pipCancelBtn) pipCancelBtn.addEventListener("click", function () { runAction(cancelPipAudit); });
    if (pipGroupSel) {
      pipGroupSel.addEventListener("change", function () {
        pipAuditGroupBy = pipGroupSel.value || "app";
        renderPipAuditView();
      });
    }
    if (pipRemoveAllBtn) {
      pipRemoveAllBtn.addEventListener("click", function () {
        var report = pipAuditStatus ? pipAuditStatus.report : null;
        var targets = report && report.findings
          ? report.findings.filter(function (f) { return f.classification === "shadow" && !f.isActiveInterpreter; })
          : [];
        if (!targets.length) return;
        openPipConfirmModal(
          "Remove All Shadow Instances",
          "The following " + targets.length + " shadow/rogue instance(s) across all apps will be removed. Managed installs and AuraSprout's active interpreter are excluded.",
          targets,
          function () {
            runAction(async function () {
              await executePipRemoval({ scope: "all" });
            });
          }
        );
      });
    }
    if (pipConfirmClose) pipConfirmClose.addEventListener("click", closePipConfirmModal);
    if (pipConfirmCancel) pipConfirmCancel.addEventListener("click", closePipConfirmModal);
    if (pipConfirmOk) {
      pipConfirmOk.addEventListener("click", function () {
        var fn = pipConfirmAction;
        closePipConfirmModal();
        if (typeof fn === "function") fn();
      });
    }
    if (pipConfirmModal) {
      pipConfirmModal.addEventListener("click", function (ev) {
        if (ev.target === pipConfirmModal) closePipConfirmModal();
      });
    }

    var saveTrayBtn = document.getElementById("btn-tray-save");
    var syncTrayBtn = document.getElementById("btn-tray-sync-now");
    if (saveTrayBtn) saveTrayBtn.addEventListener("click", function () { runAction(saveTraySettings); });
    if (syncTrayBtn) syncTrayBtn.addEventListener("click", function () {
      runAction(async function () {
        await apiJson("/api/v1/tray/sync", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({}) });
        await loadTraySettings();
        showToast("Background catalog sync & update check completed", false);
      });
    });
    if (await exchangeTokenIfPresent()) {
      await refreshAll();
    }
  });
})();
