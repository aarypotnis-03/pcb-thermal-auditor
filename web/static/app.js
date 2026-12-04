/* PCB Thermal & Fabrication Auditor — LTspice x ANSYS Multiphysics EDA Workbench */

(function () {
  "use strict";

  const state = {
    selectedFiles: [],       // File[] when user drags/picks one or more files / .zip
    selectedSample: null,    // Sample filename when user picks from Load Sample
    sessionId: null,         // Server upload session_id for multi-file / .zip boards
    baseReport: null,        // Original JSON payload from /api/upload-analyze or /api/synthesize-and-run
    report: null,            // Working JSON payload (with What-If package overrides applied)
    packageRatings: {},      // Loaded from /api/ratings (backed by data/component_ratings.json)
    overrides: {},           // { [reference]: newPackageName }
    railOverrides: {},       // { [railName]: voltageNumber }
    componentOverrides: {},  // { [reference]: powerWatts } for unrecognized ICs
    statusFilter: "ALL",     // ALL | FAIL | WARN | PASS
    searchQuery: "",
    sortKey: "power_utilization_pct",
    sortDir: "desc",         // asc | desc
    selectedRef: null,
    inspectorOpen: false,
    activeTab: "schematic",  // schematic | matrix | charts | advisories
    canvasView: "schematic", // schematic | pcb
    pcbLayerFilter: "ALL",   // ALL | F.Cu | B.Cu
    zoom: 1.0,
    panX: 0,
    panY: 0,
    baseViewBox: { w: 860, h: 500 },
    pcbCoordMap: null,
    nodeCenterMap: {},
    highlightedRef: null,
    hoveredNet: null,
    showWires: true,
    showNetLabels: true,
    showThermalBadges: true,
    showThermalGlow: true,
    isRunning: false,
  };

  const $ = (id) => document.getElementById(id);

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function statusDisplayLabel(status) {
    if (status === "FAIL") return "CRITICAL";
    if (status === "WARN") return "WARNING";
    if (status === "PASS") return "OPTIMAL";
    return status || "INFO";
  }

  function fmtNum(val, decimals = 2) {
    const n = Number(val);
    return Number.isFinite(n) ? n.toFixed(decimals) : "—";
  }

  function fmtPowerAuto(powerW) {
    const p = Math.abs(Number(powerW || 0));
    if (!Number.isFinite(p)) return "0.00 µW";
    if (p >= 1.0) return `${p.toFixed(3)} W`;
    if (p >= 0.001) return `${(p * 1000).toFixed(2)} mW`;
    if (p > 0) return `${(p * 1e6).toFixed(2)} µW`;
    return "0.00 µW";
  }

  function deepClone(obj) {
    return JSON.parse(JSON.stringify(obj));
  }

  // ANSYS Thermal Rainbow Contour Color Mapper (25C deep blue -> cyan -> green -> yellow -> 125C+ crimson)
  const THERMAL_STOPS = [
    { t: 25, rgb: [29, 78, 216] },    // #1d4ed8 Deep Blue
    { t: 50, rgb: [6, 182, 212] },    // #06b6d4 Cyan
    { t: 75, rgb: [34, 197, 94] },    // #22c55e Green
    { t: 100, rgb: [234, 179, 8] },   // #eab308 Yellow
    { t: 125, rgb: [220, 38, 38] },   // #dc2626 Crimson
  ];

  function tempToThermalColor(tempC) {
    const t = Number.isFinite(Number(tempC)) ? Number(tempC) : 25;
    if (t <= THERMAL_STOPS[0].t) {
      const [r, g, b] = THERMAL_STOPS[0].rgb;
      return `rgb(${r}, ${g}, ${b})`;
    }
    const last = THERMAL_STOPS[THERMAL_STOPS.length - 1];
    if (t >= last.t) {
      const [r, g, b] = last.rgb;
      return `rgb(${r}, ${g}, ${b})`;
    }
    for (let i = 0; i < THERMAL_STOPS.length - 1; i++) {
      const a = THERMAL_STOPS[i];
      const b = THERMAL_STOPS[i + 1];
      if (t >= a.t && t <= b.t) {
        const u = (t - a.t) / (b.t - a.t);
        const r = Math.round(a.rgb[0] + (b.rgb[0] - a.rgb[0]) * u);
        const g = Math.round(a.rgb[1] + (b.rgb[1] - a.rgb[1]) * u);
        const bl = Math.round(a.rgb[2] + (b.rgb[2] - a.rgb[2]) * u);
        return `rgb(${r}, ${g}, ${bl})`;
      }
    }
    return "#22c55e";
  }

  function tempToContourPct(tempC) {
    const t = Number.isFinite(Number(tempC)) ? Number(tempC) : 25;
    return Math.max(0, Math.min(100, ((t - 25) / 100) * 100));
  }

  // =========================================================================
  // 1. Initial Metadata & Status Loading
  // =========================================================================
  async function loadPackageRatings() {
    try {
      const resp = await fetch("/api/ratings");
      if (!resp.ok) return;
      const data = await resp.json();
      if (data && typeof data.packages === "object") {
        state.packageRatings = data.packages;
      }
    } catch (_err) {
      // Non-fatal fallback
    }
  }

  async function loadToolStatus() {
    try {
      const resp = await fetch("/api/status");
      if (!resp.ok) return;
      const data = await resp.json();
      const tools = data.tools || {};
      updateToolPill("pill-kicad", "KiCad CLI", tools.kicad_cli);
      updateToolPill("pill-ltspice", "LTspice", tools.ltspice);
      updateToolPill("pill-ngspice", "ngspice", tools.ngspice);
    } catch (_err) {
      // Non-fatal on initial load
    }
  }

  function updateToolPill(pillId, label, info) {
    const el = $(pillId);
    if (!el) return;
    const dot = el.querySelector(".dot");
    const avail = Boolean(info && info.available);
    if (dot) {
      dot.classList.remove("dot-green", "dot-amber");
      dot.classList.add(avail ? "dot-green" : "dot-amber");
    }
    if (avail && info.path) {
      const ver = info.version ? ` (${info.version})` : "";
      el.title = `${label}: ${info.path}${ver} [${info.source}]`;
    } else {
      el.title = `${label}: Not detected in config.json (built-in analytical engine active)`;
    }
  }

  async function loadSamples() {
    const select = $("sample-select");
    const quick = $("quick-samples");
    try {
      const resp = await fetch("/api/samples");
      if (!resp.ok) return;
      const data = await resp.json();
      const samples = data.samples || [];
      if (select) {
        select.innerHTML = '<option value="">Load Sample...</option>';
        for (const s of samples) {
          const opt = document.createElement("option");
          opt.value = s.name;
          const tag = s.format === "kicad_sch" ? "KiCad" : "LTspice";
          opt.textContent = `${s.name} (${tag})`;
          select.appendChild(opt);
        }
      }
      if (quick) {
        quick.innerHTML = samples
          .map((s) => {
            const tag = s.format === "kicad_sch" ? "KiCad" : "LTspice";
            return `<button type="button" class="quick-sample-btn" data-quick-sample="${escapeHtml(s.name)}">
              <span class="mono" style="color:var(--accent-blue)">[${escapeHtml(tag)}]</span>
              <span>${escapeHtml(s.name)}</span>
            </button>`;
          })
          .join("");
      }
    } catch (_err) {
      // Ignore transient error
    }
  }

  // =========================================================================
  // 2. Pipeline Status Tree (ANSYS A1-A5)
  // =========================================================================
  function setStepState(stepId, stepState, metaText) {
    const icon = $(`step-icon-${stepId}`);
    const meta = $(`step-meta-${stepId}`);
    if (icon) {
      icon.className = `step-icon state-${stepState}`;
    }
    if (meta && metaText !== undefined) {
      meta.textContent = metaText;
    }
  }

  function setPipelineRunning() {
    const badge = $("pipeline-status-badge");
    if (badge) {
      badge.textContent = "SOLVING";
      badge.className = "pane-badge mono badge-running";
    }
    setStepState("A1", "running", "Importing schematic & BOM...");
    setStepState("A2", "running", "Extracting SPICE rails & nets...");
    setStepState("A3", "running", "Solving dissipation...");
    setStepState("A4", "idle", "Pending thermal derating...");
    setStepState("A5", "idle", "Pending DFM checks...");
  }

  function updatePipelineFromReport(report) {
    if (!report) return;
    const sch = report.schematic || {};
    const sum = report.summary || {};
    const failCount = Number(sum.fail_count || 0);
    const warnCount = Number(sum.warn_count || 0);
    const verdict = report.feasibility_verdict || "REVIEW_REQUIRED";
    const fmtLabel = sch.format === "kicad_sch" ? "KiCad" : "LTspice";

    setStepState("A1", "pass", `${sum.active_bom_components || 0} BOM parts • ${fmtLabel}`);

    const syn = report.synthesis || {};
    const rails = syn.rails ? syn.rails.map((r) => `${r.name}=${fmtNum(r.voltage, 1)}V`) : Object.keys(sch.power_rails || {});
    const railStr = rails.length ? rails.slice(0, 2).join(", ") : `${(sch.nets || []).length} nets`;
    const modelNote = syn.models_count ? ` • ${syn.models_count} models` : "";
    setStepState("A2", "pass", `${railStr}${modelNote}`);

    const solverLabel = syn.used_external_ltspice
      ? "LTspice Batch"
      : syn.solver_mode === "built_in_mna_spice_solver"
        ? "MNA SPICE Solver"
        : sch.used_external_tool && sch.external_tool_name
          ? sch.external_tool_name
          : "Analytical Solver";
    setStepState("A3", "pass", `${fmtNum(sum.total_dissipated_power_w, 3)} W • ${solverLabel}`);

    const thermalState = failCount > 0 ? "fail" : warnCount > 0 ? "warn" : "pass";
    setStepState(
      "A4",
      thermalState,
      `Max Tj ${fmtNum(sum.max_estimated_temp_c, 1)}°C • ${failCount}F / ${warnCount}W`
    );

    const dfmState = verdict === "BLOCKED" ? "fail" : verdict === "REVIEW_REQUIRED" ? "warn" : "pass";
    setStepState("A5", dfmState, `${verdict} • ${report.feasibility_score ?? 0}/100`);

    const badge = $("pipeline-status-badge");
    if (badge) {
      if (verdict === "BLOCKED") {
        badge.textContent = "CRITICAL";
        badge.className = "pane-badge mono badge-fail";
      } else if (verdict === "REVIEW_REQUIRED") {
        badge.textContent = "REVIEW";
        badge.className = "pane-badge mono badge-warn";
      } else {
        badge.textContent = "READY";
        badge.className = "pane-badge mono badge-pass";
      }
    }
  }

  // =========================================================================
  // 3. Error / Run State / Analysis Calls
  // =========================================================================
  function showError(msg) {
    const banner = $("error-banner");
    const msgEl = $("error-message");
    if (banner && msgEl) {
      msgEl.textContent = msg;
      banner.hidden = false;
    }
  }

  function clearError() {
    const banner = $("error-banner");
    if (banner) banner.hidden = true;
  }

  function setRunning(running) {
    state.isRunning = running;
    const runBtn = $("run-btn");
    const spinner = $("run-spinner");
    const label = $("run-btn-label");
    if (spinner) spinner.hidden = !running;
    if (label) label.textContent = running ? "Solving..." : "Run Thermal Audit";
    if (runBtn) {
      runBtn.disabled = running || (!state.selectedFiles.length && !state.selectedSample && !state.sessionId && !state.baseReport);
    }
    if (running) {
      setPipelineRunning();
    }
  }

  const ALLOWED_UPLOAD_EXTS = [
    ".kicad_sch",
    ".kicad_pcb",
    ".asc",
    ".cir",
    ".net",
    ".sp",
    ".lib",
    ".mod",
    ".sub",
    ".asy",
    ".txt",
    ".zip",
  ];

  function setSelectedUpload(fileList) {
    const files = Array.from(fileList || []).filter(Boolean);
    if (!files.length) return;
    for (const f of files) {
      const low = f.name.toLowerCase();
      if (!ALLOWED_UPLOAD_EXTS.some((ext) => low.endsWith(ext))) {
        showError(`Unsupported file "${f.name}". Supported: .kicad_sch, .kicad_pcb, .asc, .cir, .lib, .zip.`);
        return;
      }
    }
    clearError();
    state.selectedFiles = files;
    state.selectedSample = null;
    state.sessionId = null;
    const sampleSelect = $("sample-select");
    if (sampleSelect) sampleSelect.value = "";

    const displayName = files.length === 1 ? files[0].name : `${files[0].name} (+${files.length - 1} files)`;
    const totalKb = files.reduce((s, f) => s + f.size, 0) / 1024;
    const chip = $("active-file-chip");
    if (chip) {
      chip.textContent = displayName;
      chip.title = files.map((f) => f.name).join(", ");
    }
    const lbl = $("selected-file-label");
    if (lbl) lbl.innerHTML = `Selected: <code>${escapeHtml(displayName)}</code>`;
    const meta = $("selected-file-meta");
    if (meta) meta.textContent = `${totalKb.toFixed(1)} KB • Ready to upload & audit`;
    $("run-btn").disabled = false;
  }

  function setSelectedSample(sampleName) {
    clearError();
    state.selectedSample = sampleName;
    state.selectedFiles = [];
    state.sessionId = null;
    const fileInput = $("file-input");
    if (fileInput) fileInput.value = "";
    const sampleSelect = $("sample-select");
    if (sampleSelect) sampleSelect.value = sampleName;

    const chip = $("active-file-chip");
    if (chip) {
      chip.textContent = sampleName;
      chip.title = `Sample schematic: samples/${sampleName}`;
    }
    const lbl = $("selected-file-label");
    if (lbl) lbl.innerHTML = `Sample: <code>${escapeHtml(sampleName)}</code>`;
    const meta = $("selected-file-meta");
    if (meta) meta.textContent = "Loaded from samples/ directory";
    $("run-btn").disabled = false;
  }

  function getAmbientTemp() {
    const raw = parseFloat($("ambient-input").value);
    return Number.isFinite(raw) ? raw : 25.0;
  }

  function readRailOverridesFromDom() {
    const out = {};
    document.querySelectorAll("input[data-rail-name]").forEach((inp) => {
      const name = inp.getAttribute("data-rail-name");
      const val = parseFloat(inp.value);
      if (name && Number.isFinite(val)) {
        out[name] = val;
      }
    });
    return out;
  }

  async function loadRecentUploads() {
    const container = $("recent-uploads-list");
    if (!container) return;
    try {
      const resp = await fetch("/api/recent-uploads");
      if (!resp.ok) return;
      const data = await resp.json();
      const uploads = data.uploads || [];
      if (!uploads.length) {
        container.innerHTML = '<div class="rails-empty mono">No custom uploads yet</div>';
        return;
      }
      container.innerHTML = uploads
        .map((u) => {
          const isActive = state.sessionId && state.sessionId === u.session_id;
          const tag = u.has_pcb_layout && u.entry_type === "kicad_sch"
            ? "SCH+PCB"
            : u.entry_type === "kicad_pcb"
              ? "PCB"
              : u.entry_type === "ltspice_asc"
                ? "ASC"
                : "SCH";
          return `
            <button type="button" class="recent-upload-btn${isActive ? " active" : ""}" data-upload-session="${escapeHtml(u.session_id)}" title="${escapeHtml((u.uploaded_files || []).join(', '))}">
              <span class="recent-upload-info">
                <span class="recent-upload-name mono">${escapeHtml(u.entry_filename)}</span>
                <span class="recent-upload-meta mono">${escapeHtml(u.feasibility_verdict || "DONE")} • ${fmtNum(u.ambient_temp_c, 0)}°C</span>
              </span>
              <span class="recent-upload-tag mono">${tag}</span>
            </button>
          `;
        })
        .join("");
    } catch (_err) {
      // Non-fatal
    }
  }

  async function runUploadAnalysis(resetOverrides = true) {
    if (!state.selectedFiles.length && !state.sessionId) return;
    if (resetOverrides) {
      state.railOverrides = {};
      state.componentOverrides = {};
    }
    clearError();
    setRunning(true);
    try {
      const form = new FormData();
      if (state.selectedFiles.length) {
        for (const f of state.selectedFiles) {
          form.append("files", f);
        }
      } else if (state.sessionId) {
        form.append("session_id", state.sessionId);
      }
      form.append("ambient_temp", String(getAmbientTemp()));
      if (Object.keys(state.railOverrides).length) {
        form.append("rail_overrides", JSON.stringify(state.railOverrides));
      }
      if (Object.keys(state.componentOverrides).length) {
        form.append("component_overrides", JSON.stringify(state.componentOverrides));
      }
      if (Object.keys(state.overrides).length) {
        form.append("package_overrides", JSON.stringify(state.overrides));
      }
      const resp = await fetch("/api/upload-analyze", { method: "POST", body: form });
      const data = await resp.json();
      if (!resp.ok) {
        throw new Error(data.detail || `Server returned HTTP ${resp.status}`);
      }
      state.sessionId = data.session_id || state.sessionId;
      state.selectedFiles = []; // Subsequent re-runs reuse server session_id without re-uploading
      setBaseReport(data, !resetOverrides);
      loadRecentUploads();
    } catch (err) {
      showError(err.message || "Failed to upload and analyze project.");
      if (state.report) updatePipelineFromReport(state.report);
    } finally {
      setRunning(false);
    }
  }

  async function switchToUploadSession(sessionId) {
    if (!sessionId || state.isRunning) return;
    state.selectedFiles = [];
    state.selectedSample = null;
    state.sessionId = sessionId;
    state.railOverrides = {};
    state.componentOverrides = {};
    const sampleSelect = $("sample-select");
    if (sampleSelect) sampleSelect.value = "";
    await runUploadAnalysis(true);
  }

  async function runSampleAnalysis(sampleName, resetRails = true) {
    if (!sampleName) return;
    if (resetRails) {
      state.railOverrides = {};
      state.componentOverrides = {};
    }
    clearError();
    setRunning(true);
    try {
      let resp = await fetch("/api/synthesize-and-run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          sample_name: sampleName,
          ambient_temp: getAmbientTemp(),
          rail_overrides: state.railOverrides,
          component_overrides: state.componentOverrides,
          package_overrides: resetRails ? {} : state.overrides,
        }),
      });
      if (resp.status === 404) {
        resp = await fetch("/api/analyze-sample", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            sample_name: sampleName,
            ambient_temp: getAmbientTemp(),
          }),
        });
      }
      const data = await resp.json();
      if (!resp.ok) {
        throw new Error(data.detail || `Server returned HTTP ${resp.status}`);
      }
      setBaseReport(data, !resetRails);
    } catch (err) {
      showError(err.message || "Failed to analyze sample schematic.");
      if (state.report) updatePipelineFromReport(state.report);
    } finally {
      setRunning(false);
    }
  }

  async function rerunCurrentAudit(useRailOverrides = true) {
    if (state.isRunning) return;
    if (useRailOverrides) {
      const domRails = readRailOverridesFromDom();
      if (Object.keys(domRails).length) {
        state.railOverrides = domRails;
      }
    }
    if (state.selectedFiles.length || state.sessionId) {
      await runUploadAnalysis(false);
    } else if (state.selectedSample) {
      await runSampleAnalysis(state.selectedSample, false);
    } else if (state.baseReport?.report_id) {
      clearError();
      setRunning(true);
      try {
        const resp = await fetch("/api/synthesize-and-run", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            report_id: state.baseReport.report_id,
            ambient_temp: getAmbientTemp(),
            rail_overrides: state.railOverrides,
            component_overrides: state.componentOverrides,
            package_overrides: state.overrides,
          }),
        });
        const data = await resp.json();
        if (!resp.ok) {
          throw new Error(data.detail || `Server returned HTTP ${resp.status}`);
        }
        setBaseReport(data, true);
      } catch (err) {
        showError(err.message || "Failed to re-run audit.");
        if (state.report) updatePipelineFromReport(state.report);
      } finally {
        setRunning(false);
      }
    }
  }

  // =========================================================================
  // 4. Live What-If Package Override Engine
  // =========================================================================
  function effectiveRthJa(baseRth, settings) {
    const copperOz = Number(settings.copper_oz ?? 1.0);
    const layers = Number(settings.board_layers ?? 2);
    const airflow = Number(settings.airflow_lfm ?? 0.0);

    let copperFactor = 1.0;
    if (copperOz >= 2.0) copperFactor = 0.85;
    else if (copperOz <= 0.5) copperFactor = 1.12;

    const layerFactor = layers >= 4 ? 0.9 : 1.0;
    const airflowFactor = 1.0 / (1.0 + 0.0012 * Math.max(0.0, Math.min(airflow, 400.0)));
    return Math.round(baseRth * copperFactor * layerFactor * airflowFactor * 100) / 100;
  }

  function buildRecommendation(status, category) {
    if (status === "FAIL") {
      if (category === "Voltage Regulator / PMIC") {
        return "CRITICAL: Switch linear regulator to buck converter, add heatsink, or expand copper pour + thermal vias.";
      }
      if (category === "Resistor") {
        return "CRITICAL: Upgrade resistor package (e.g., 0805 -> 1206/2512) or split power across parallel resistors.";
      }
      return "CRITICAL: Add thermal relief vias, increase copper to 2 oz, or select a lower-Rth_JA package.";
    }
    if (status === "WARN") {
      return "Elevated thermal stress: verify actual load current, add ground-plane thermal stitching, or derate package.";
    }
    return "Within nominal thermal envelope.";
  }

  function recomputeWithOverrides() {
    if (!state.baseReport) return;

    const report = deepClone(state.baseReport);
    const settings = report.settings || {};
    const optRatio = Number(settings.optimum_derating_ratio ?? 0.6);
    const warnRatio = Number(settings.derating_warn_ratio ?? 0.6);
    const failRatio = Number(settings.derating_fail_ratio ?? 0.95);
    const maxBoardTemp = Number(settings.max_board_temp_c ?? 85.0);
    const tamb = Number(settings.ambient_temp_c ?? 25.0);

    const origByRef = {};
    for (const r of state.baseReport.thermal_table || []) {
      origByRef[r.reference] = r;
    }

    for (const row of report.thermal_table || []) {
      const origRow = origByRef[row.reference] || row;
      row._origPackage = origRow.package;
      row._modified = false;

      const overridePkg = state.overrides[row.reference];
      if (!overridePkg || overridePkg === origRow.package) {
        continue;
      }
      const spec = state.packageRatings[overridePkg];
      if (!spec) {
        continue;
      }

      row._modified = true;
      row.package = overridePkg;
      const powerW = Number(row.power_w || 0);
      const rthJa = effectiveRthJa(Number(spec.rth_ja_c_per_w), settings);
      const ratedP = Number(spec.rated_power_w);
      const maxT = Number(spec.max_temp_c);
      const deltaT = Math.round(powerW * rthJa * 100) / 100;
      const estTemp = Math.round((tamb + deltaT) * 100) / 100;
      const margin = Math.round((maxT - estTemp) * 100) / 100;
      const utilPct = ratedP > 0 ? Math.round((powerW / ratedP) * 10000) / 100 : 0.0;
      const optLimit = Math.round(ratedP * optRatio * 1000000) / 1000000;

      let status = "PASS";
      if (estTemp > maxT || utilPct >= failRatio * 100.0) {
        status = "FAIL";
      } else if (margin < 15.0 || utilPct >= warnRatio * 100.0 || estTemp > maxBoardTemp) {
        status = "WARN";
      }

      row.rth_ja_c_per_w = rthJa;
      row.rated_power_w = Math.round(ratedP * 1000000) / 1000000;
      row.optimum_limit_w = optLimit;
      row.power_display = fmtPowerAuto(powerW);
      row.power_utilization_pct = utilPct;
      row.delta_t_c = deltaT;
      row.estimated_temp_c = estTemp;
      row.max_allowed_temp_c = Math.round(maxT * 10) / 10;
      row.thermal_margin_c = margin;
      row.status = status;
      row.recommendation = buildRecommendation(status, row.category);
    }

    const rows = report.thermal_table || [];
    const totalPower = Math.round(rows.reduce((acc, r) => acc + Number(r.power_w || 0), 0) * 1000000) / 1000000;
    const passCount = rows.filter((r) => r.status === "PASS").length;
    const warnCount = rows.filter((r) => r.status === "WARN").length;
    const failCount = rows.filter((r) => r.status === "FAIL").length;

    let hottest = null;
    for (const r of rows) {
      if (!hottest || Number(r.estimated_temp_c) > Number(hottest.estimated_temp_c)) {
        hottest = r;
      }
    }

    const summary = report.summary || {};
    summary.total_dissipated_power_w = totalPower;
    summary.pass_count = passCount;
    summary.warn_count = warnCount;
    summary.fail_count = failCount;
    summary.max_estimated_temp_c = hottest ? hottest.estimated_temp_c : tamb;
    summary.max_temp_component = hottest ? `${hottest.reference} (${hottest.value})` : "N/A";
    summary.recommended_copper_oz =
      totalPower >= 5.0 || failCount > 0 ? Math.max(Number(settings.copper_oz ?? 1.0), 2.0) : Number(settings.copper_oz ?? 1.0);

    if (failCount > 0) {
      summary.cooling_recommendation =
        `${failCount} component(s) exceed thermal/derating limits. Recommend 2 oz copper, thermal via arrays, and package/topology mitigation on flagged hotspots.`;
    } else if (warnCount > 0) {
      summary.cooling_recommendation =
        `${warnCount} component(s) near derating threshold. Ensure solid ground planes and thermal stitching under power devices.`;
    } else {
      summary.cooling_recommendation =
        "Natural convection on standard FR4 is sufficient for estimated dissipation.";
    }

    const baseChecks = state.baseReport.fab_checks || [];
    const nonThermalChecks = baseChecks.filter((c) => c.check_id !== "FAB-007");
    let penalty = nonThermalChecks.reduce((acc, c) => acc + Number(c.impact_points || 0), 0);
    if (failCount > 0) penalty += 25;
    else if (warnCount > 0) penalty += 8;

    const score = Math.max(0, Math.min(100, 100 - penalty));
    const hasNonThermalFail = nonThermalChecks.some((c) => c.status === "FAIL");
    const hasNonThermalWarn = nonThermalChecks.some((c) => c.status === "WARN");

    let readiness = "READY";
    if (failCount > 0 || hasNonThermalFail || score < 60) {
      readiness = "BLOCKED";
    } else if (warnCount > 0 || hasNonThermalWarn || score < 85) {
      readiness = "REVIEW_REQUIRED";
    }

    report.feasibility_score = score;
    report.feasibility_verdict = readiness;
    state.report = report;

    renderActiveReport();
  }

  function setBaseReport(report, preserveOverrides = false) {
    state.baseReport = deepClone(report);
    if (!preserveOverrides) {
      state.overrides = {};
      state.zoom = 1.0;
      state.panX = 0;
      state.panY = 0;
      state.pcbLayerFilter = "ALL";
      state.highlightedRef = null;
      const hasPcbInit = Boolean(
        report.pcb_layout && Array.isArray(report.pcb_layout.components) && report.pcb_layout.components.length
      );
      state.canvasView = hasPcbInit ? "pcb" : "schematic";
      document.querySelectorAll("#pcb-layer-switch [data-layer]").forEach((btn) => {
        btn.classList.toggle("active", btn.getAttribute("data-layer") === "ALL");
      });
    }
    const chip = $("active-file-chip");
    if (chip && report.input_filename) {
      chip.textContent = report.input_filename;
      chip.title = report.input_filename;
    }
    recomputeWithOverrides();
    if (state.selectedRef) {
      const stillExists = (state.report?.thermal_table || []).some((r) => r.reference === state.selectedRef);
      if (stillExists && state.inspectorOpen) {
        renderInspector(state.selectedRef);
      } else if (!stillExists) {
        state.selectedRef = null;
        renderInspectorEmpty();
      }
    }
  }

  function applyPackageOverride(ref, newPkg) {
    if (!state.baseReport) return;
    const orig = (state.baseReport.thermal_table || []).find((r) => r.reference === ref);
    if (!orig) return;
    if (!newPkg || newPkg === orig.package) {
      delete state.overrides[ref];
    } else {
      state.overrides[ref] = newPkg;
    }
    recomputeWithOverrides();
    if (state.selectedRef === ref && state.inspectorOpen) {
      renderInspector(ref);
    }
  }

  function resetAllOverrides() {
    if (!Object.keys(state.overrides).length) return;
    state.overrides = {};
    recomputeWithOverrides();
    if (state.selectedRef && state.inspectorOpen) {
      renderInspector(state.selectedRef);
    }
  }

  // =========================================================================
  // 5. Right Properties Inspector (Docked Collapsible Column)
  // =========================================================================
  function setInspectorOpen(open) {
    state.inspectorOpen = Boolean(open);
    const shell = $("workbench-shell");
    const toggleBtn = $("inspector-toggle-btn");
    if (shell) {
      shell.setAttribute("data-inspector", state.inspectorOpen ? "open" : "closed");
    }
    if (toggleBtn) {
      toggleBtn.classList.toggle("is-active", state.inspectorOpen);
      toggleBtn.setAttribute("aria-expanded", state.inspectorOpen ? "true" : "false");
    }
  }

  function openInspectorForRef(ref) {
    if (!state.report) return;
    const row = (state.report.thermal_table || []).find((r) => r.reference === ref);
    if (!row) return;
    state.selectedRef = ref;
    state.highlightedRef = ref;
    setInspectorOpen(true);
    renderInspector(ref);
    syncSelectionHighlight();
    updateLocatorBeacon();
  }

  function closeInspector() {
    setInspectorOpen(false);
    state.selectedRef = null;
    syncSelectionHighlight();
    updateLocatorBeacon();
  }

  function renderInspectorEmpty() {
    $("drawer-ref").textContent = "INSPECTOR";
    $("drawer-status-pill").className = "";
    $("drawer-status-pill").textContent = "";
    $("inspector-empty").hidden = false;
    $("inspector-content").hidden = true;
  }

  function computeUpgradeSuggestions(row, settings) {
    const pdiss = Number(row.power_w || 0);
    const tamb = Number(row.ambient_temp_c ?? settings.ambient_temp_c ?? 25.0);
    const optRatio = Number(settings.optimum_derating_ratio ?? 0.6);
    const cat = String(row.category || "").toLowerCase();

    const candidates = [];
    for (const [pkg, spec] of Object.entries(state.packageRatings)) {
      if (pkg === row.package) continue;
      const pkgUpper = pkg.toUpperCase();
      // Filter sensibly by category family when possible
      if (cat.includes("resistor") && !/^(0201|0402|0603|0805|1206|1210|1812|2010|2512|AXIAL)/.test(pkgUpper)) {
        continue;
      }
      if (cat.includes("capacitor") && !/^(0402|0603|0805|1206|1210|1812|RADIAL)/.test(pkgUpper)) {
        continue;
      }
      if (cat.includes("diode") && !/^(SOD|SMA|SMB|SMC|DO-|TO-220|TO-252)/.test(pkgUpper)) {
        continue;
      }
      if ((cat.includes("regulator") || cat.includes("transistor") || cat.includes("ic")) &&
          /^(0201|0402|0603|0805|1206|1210|1812|2010|2512|AXIAL|RADIAL|SOD|SMA|SMB|SMC)/.test(pkgUpper)) {
        continue;
      }

      const rth = effectiveRthJa(Number(spec.rth_ja_c_per_w), settings);
      const rated = Number(spec.rated_power_w);
      const maxT = Number(spec.max_temp_c);
      const estTj = tamb + pdiss * rth;
      const util = rated > 0 ? (pdiss / rated) * 100 : 999;
      const passes = estTj <= maxT && util < optRatio * 100;
      if (rth < row.rth_ja_c_per_w || rated > row.rated_power_w) {
        candidates.push({ pkg, rth, rated, estTj, util, passes });
      }
    }

    candidates.sort((a, b) => {
      if (a.passes !== b.passes) return a.passes ? -1 : 1;
      return a.estTj - b.estTj;
    });

    return candidates.slice(0, 3);
  }

  function renderInspector(ref) {
    if (!state.report) {
      renderInspectorEmpty();
      return;
    }
    const row = (state.report.thermal_table || []).find((r) => r.reference === ref);
    if (!row) {
      renderInspectorEmpty();
      return;
    }

    $("inspector-empty").hidden = true;
    $("inspector-content").hidden = false;

    const isModified = Boolean(row._modified);
    const origPkg = row._origPackage || row.package;

    $("drawer-ref").textContent = row.reference;
    const pill = $("drawer-status-pill");
    pill.className = `status-pill status-${row.status}`;
    pill.textContent = statusDisplayLabel(row.status);
    $("drawer-part").textContent = `${row.value} • ${row.package} (${row.category})`;

    // Thermal contour bar indicator
    const tj = Number(row.estimated_temp_c || 25);
    const tmax = Number(row.max_allowed_temp_c || 150);
    const tjBadge = $("inspector-tj-badge");
    tjBadge.textContent = `${fmtNum(tj, 2)} °C`;
    tjBadge.style.color = tempToThermalColor(tj);
    $("inspector-tj-needle").style.left = `${tempToContourPct(tj)}%`;
    $("inspector-tmax-pin").style.left = `${tempToContourPct(tmax)}%`;

    // What-If Package Override
    $("drawer-modified-pill").hidden = !isModified;
    $("drawer-reset-part-btn").hidden = !isModified;
    const drawerPkgSel = $("drawer-pkg-select");
    drawerPkgSel.innerHTML = buildPackageOptionsHtml(row.package, origPkg, true);
    drawerPkgSel.classList.toggle("is-modified", isModified);
    $("drawer-whatif-hint").textContent = isModified
      ? `Original: ${origPkg} → Overridden: ${row.package}. Recalculated live and included in .xlsx export.`
      : `Swap package footprint from data/component_ratings.json to simulate thermal reduction live.`;

    const tamb = Number(row.ambient_temp_c ?? state.report.settings?.ambient_temp_c ?? 25.0);
    const pdiss = Number(row.power_w || 0);
    const rth = Number(row.rth_ja_c_per_w || 0);
    const deltaT = Number(row.delta_t_c ?? pdiss * rth);

    $("drawer-formula").innerHTML =
      `T<sub>J</sub> = T<sub>ambient</sub> + (P<sub>diss</sub> × θ<sub>JA</sub>)<br/>` +
      `T<sub>J</sub> = ${fmtNum(tamb, 1)} °C + (${fmtNum(pdiss, 6)} W × ${fmtNum(rth, 1)} °C/W)<br/>` +
      `T<sub>J</sub> = ${fmtNum(tamb, 1)} °C + ${fmtNum(deltaT, 2)} °C = <strong style="color:${tempToThermalColor(tj)}">${fmtNum(tj, 2)} °C</strong>`;

    let capKvHtml = "";
    if (row.capacitance_uf !== null && row.capacitance_uf !== undefined) {
      const capText = row.capacitance_display || `${fmtNum(row.capacitance_uf, 3)} µF`;
      capKvHtml += `
        <span class="kv-label">Capacitance</span>
        <span class="kv-val mono" style="color:var(--accent-blue)">${escapeHtml(capText)}</span>
      `;
    }
    if (row.voltage_rating_v !== null && row.voltage_rating_v !== undefined) {
      const vRat = Number(row.voltage_rating_v);
      const hasVApp = row.applied_voltage_v !== null && row.applied_voltage_v !== undefined;
      const vApp = hasVApp ? Number(row.applied_voltage_v) : null;
      const vPct = row.voltage_utilization_pct !== null && row.voltage_utilization_pct !== undefined
        ? Number(row.voltage_utilization_pct)
        : (hasVApp && vRat > 0 ? (vApp / vRat) * 100 : null);
      const vColor = vPct === null ? "var(--text-primary)" : vPct >= 100 ? "var(--fail-fg)" : vPct >= 75 ? "var(--warn-fg)" : "var(--pass-fg)";
      const vStr = hasVApp
        ? `${fmtNum(vApp, 2)} V / ${fmtNum(vRat, 1)} V (${fmtNum(vPct, 1)}%)`
        : `Rated ${fmtNum(vRat, 1)} V`;
      capKvHtml += `
        <span class="kv-label">Voltage Margin</span>
        <span class="kv-val mono" style="color:${vColor}">${escapeHtml(vStr)}</span>
      `;
    }

    $("drawer-kv").innerHTML = `
      <span class="kv-label">Power Source</span>
      <span class="kv-val mono">${escapeHtml(row.power_source)}</span>
      <span class="kv-label">Ambient (T_amb)</span>
      <span class="kv-val mono">${fmtNum(tamb, 1)} °C</span>
      <span class="kv-label">Thermal Res. (θ_JA)</span>
      <span class="kv-val mono">${fmtNum(rth, 2)} °C/W</span>
      <span class="kv-label">Temp Rise (ΔT)</span>
      <span class="kv-val mono">+${fmtNum(deltaT, 2)} °C</span>
      <span class="kv-label">Max Junction (T_J,max)</span>
      <span class="kv-val mono">${fmtNum(tmax, 1)} °C</span>
      <span class="kv-label">Thermal Margin</span>
      <span class="kv-val mono" style="color:${row.thermal_margin_c >= 15 ? "var(--pass-fg)" : row.thermal_margin_c >= 0 ? "var(--warn-fg)" : "var(--fail-fg)"}">${fmtNum(row.thermal_margin_c, 2)} °C</span>
      ${capKvHtml}
    `;

    const optLimit = Number(row.optimum_limit_w || 0);
    const ratedMax = Number(row.rated_power_w || 0);
    const optHeadroom = optLimit - pdiss;
    const absHeadroom = ratedMax - pdiss;

    $("drawer-headroom").innerHTML = `
      <span class="kv-label">Actual Power (P_diss)</span>
      <span class="kv-val mono">${escapeHtml(fmtPowerAuto(pdiss))} (${fmtNum(pdiss, 6)} W)</span>
      <span class="kv-label">60% Optimum Limit</span>
      <span class="kv-val mono">${fmtNum(optLimit, 4)} W</span>
      <span class="kv-label">60% Headroom</span>
      <span class="kv-val mono" style="color:${optHeadroom >= 0 ? "var(--pass-fg)" : "var(--fail-fg)"}">
        ${optHeadroom >= 0 ? "+" : ""}${fmtNum(optHeadroom, 6)} W
      </span>
      <span class="kv-label">100% Max Rating</span>
      <span class="kv-val mono">${fmtNum(ratedMax, 4)} W</span>
      <span class="kv-label">100% Headroom</span>
      <span class="kv-val mono" style="color:${absHeadroom >= 0 ? "var(--pass-fg)" : "var(--fail-fg)"}">
        ${absHeadroom >= 0 ? "+" : ""}${fmtNum(absHeadroom, 6)} W
      </span>
      <span class="kv-label">Power Utilization</span>
      <span class="kv-val mono">${fmtNum(row.power_utilization_pct, 2)}%</span>
    `;

    $("drawer-guidance").textContent = row.recommendation || "Within nominal thermal envelope.";

    const upgrades = computeUpgradeSuggestions(row, state.report.settings || {});
    const upEl = $("drawer-upgrades");
    if (row.status !== "PASS" && upgrades.length) {
      upEl.innerHTML = upgrades
        .map(
          (u) => `
          <button type="button" class="upgrade-btn" data-apply-pkg="${escapeHtml(u.pkg)}">
            <span>
              <strong class="mono">${escapeHtml(u.pkg)}</strong>
              <span class="mono" style="color:var(--text-muted);margin-left:4px;">${fmtNum(u.rated, 2)}W • ${fmtNum(u.rth, 0)}°C/W</span>
            </span>
            <span class="mono" style="color:${u.passes ? "var(--pass-fg)" : "var(--accent-blue)"}">
              Tj ${fmtNum(u.estTj, 0)}°C → Apply
            </span>
          </button>`
        )
        .join("");
    } else {
      upEl.innerHTML = "";
    }
  }

  function syncSelectionHighlight() {
    document.querySelectorAll(".sch-node[data-ref]").forEach((el) => {
      el.classList.toggle("is-selected", el.getAttribute("data-ref") === state.selectedRef);
    });
    document.querySelectorAll("#thermal-tbody tr[data-ref]").forEach((tr) => {
      tr.classList.toggle("row-selected", tr.getAttribute("data-ref") === state.selectedRef);
    });
    document.querySelectorAll(".bar-row[data-ref]").forEach((bar) => {
      bar.classList.toggle("is-selected", bar.getAttribute("data-ref") === state.selectedRef);
    });
  }

  // =========================================================================
  // 6. Main Render Orchestration
  // =========================================================================
  function renderActiveReport() {
    const report = state.report;
    if (!report) return;

    $("empty-state").hidden = true;
    $("results-root").hidden = false;

    const dlBtn = $("download-btn");
    if (dlBtn) dlBtn.disabled = !report.download_url;
    const dlAscBtn = $("download-asc-btn");
    const hasAsc = report.schematic?.format !== "kicad_pcb" && Boolean(report.download_asc_url || report.report_id);
    if (dlAscBtn) dlAscBtn.disabled = !hasAsc;

    // Enable PCB Layout View toggle when paired/standalone .kicad_pcb coordinates exist
    const hasPcb = Boolean(report.pcb_layout && Array.isArray(report.pcb_layout.components) && report.pcb_layout.components.length);
    const pcbBtn = $("view-mode-pcb");
    const schBtn = $("view-mode-schematic");
    if (pcbBtn) {
      pcbBtn.disabled = !hasPcb;
      if (!hasPcb && state.canvasView === "pcb") {
        state.canvasView = "schematic";
      }
      if (report.schematic?.format === "kicad_pcb" && hasPcb) {
        state.canvasView = "pcb";
      }
      pcbBtn.classList.toggle("active", state.canvasView === "pcb");
    }
    if (schBtn) {
      schBtn.classList.toggle("active", state.canvasView === "schematic");
    }
    const layerSwitch = $("pcb-layer-switch");
    if (layerSwitch) {
      layerSwitch.hidden = !(hasPcb && state.canvasView === "pcb");
    }

    const settings = report.settings || {};
    const tamb = Number(settings.ambient_temp_c ?? 25);
    $("sidebar-tamb-readout").textContent = `${fmtNum(tamb, 1)} °C`;
    $("env-copper").textContent = `${fmtNum(settings.copper_oz ?? 1, 1)} oz`;
    $("env-layers").textContent = `${settings.board_layers ?? 2} Layers`;

    const overrideCount = Object.keys(state.overrides).length;
    $("override-count").textContent = String(overrideCount);
    $("reset-overrides-btn").disabled = overrideCount === 0;

    updatePipelineFromReport(report);
    renderRailsEditor(report);
    renderUnrecognizedBanner(report);
    renderContourScale(report);
    renderVerdictAndKpis(report);
    renderCounters(report);
    renderCanvasView(report);
    renderThermalTable();
    renderCharts(report);
    renderAdvisoriesAndFab(report);
    renderLogs(report);
  }

  function renderUnrecognizedBanner(report) {
    const banner = $("unrecognized-ic-banner");
    const inputsEl = $("unrec-inputs");
    if (!banner || !inputsEl) return;

    const unrec = (report.unrecognized_ics || []).filter(
      (item) => !(item.reference in state.componentOverrides)
    );
    if (!unrec.length) {
      banner.hidden = true;
      inputsEl.innerHTML = "";
      return;
    }
    banner.hidden = false;
    inputsEl.innerHTML = unrec
      .map(
        (u) => `
        <label class="unrec-field mono" title="${escapeHtml(u.value)} (${escapeHtml(u.package)})">
          <span>${escapeHtml(u.reference)} (${escapeHtml(String(u.value).slice(0, 12))})</span>
          <input class="unrec-input mono" type="number" step="0.01" min="0" max="100" data-unrec-ref="${escapeHtml(u.reference)}" value="${fmtNum(u.estimated_power_w, 3)}" />
          <span>W</span>
        </label>
      `
      )
      .join("");
  }

  function applySvgViewBox() {
    const svg = $("schematic-svg");
    if (!svg) return;
    const w = Math.max(100, state.baseViewBox?.w || 860);
    const h = Math.max(100, state.baseViewBox?.h || 500);
    const z = Math.max(0.4, Math.min(8.0, state.zoom || 1.0));
    const vw = w / z;
    const vh = h / z;
    const vx = (w - vw) / 2 + (state.panX || 0);
    const vy = (h - vh) / 2 + (state.panY || 0);
    svg.setAttribute("viewBox", `${vx.toFixed(2)} ${vy.toFixed(2)} ${vw.toFixed(2)} ${vh.toFixed(2)}`);
    svg.setAttribute("preserveAspectRatio", "xMidYMid meet");
    svg.style.width = "100%";
    svg.style.height = "100%";
    const readout = $("zoom-readout");
    if (readout) readout.textContent = `${Math.round(z * 100)}%`;
  }

  function updateLocatorBeacon() {
    const layer = document.getElementById("locator-beacon-layer");
    if (!layer) return;
    const targetRef = state.highlightedRef || state.selectedRef;
    const pos = targetRef ? state.nodeCenterMap[targetRef] : null;
    if (!pos) {
      layer.innerHTML = "";
      return;
    }
    const cx = pos.x;
    const cy = pos.y;
    const arm = Math.max(22, Math.min(38, 28 / Math.sqrt(state.zoom || 1)));
    layer.innerHTML = `
      <g class="pcb-locator-beacon" transform="translate(${cx.toFixed(1)}, ${cy.toFixed(1)})" pointer-events="none">
        <circle class="beacon-ring" cx="0" cy="0" r="${(arm * 0.85).toFixed(1)}" fill="rgba(56, 189, 248, 0.08)" stroke="#38bdf8" stroke-width="1.8" stroke-dasharray="4 3" />
        <line x1="${-arm}" y1="0" x2="${-6}" y2="0" stroke="#38bdf8" stroke-width="1.5" />
        <line x1="${6}" y1="0" x2="${arm}" y2="0" stroke="#38bdf8" stroke-width="1.5" />
        <line x1="0" y1="${-arm}" x2="0" y2="${-6}" stroke="#38bdf8" stroke-width="1.5" />
        <line x1="0" y1="${6}" x2="0" y2="${arm}" stroke="#38bdf8" stroke-width="1.5" />
        <rect x="10" y="${-arm - 6}" width="54" height="15" rx="3" fill="#0c4a6e" stroke="#38bdf8" stroke-width="1" />
        <text x="37" y="${-arm + 4}" text-anchor="middle" fill="#e0f2fe" font-size="9.5" font-weight="700" class="mono">${escapeHtml(targetRef)}</text>
      </g>
    `;
  }

  function focusComponentOnCanvas(ref, switchToCanvas = false) {
    if (!ref || !state.report) return;
    if (switchToCanvas) {
      switchTab("schematic");
    }
    state.highlightedRef = ref;
    if (state.canvasView === "pcb" && !state.nodeCenterMap[ref] && state.pcbLayerFilter !== "ALL") {
      state.pcbLayerFilter = "ALL";
      document.querySelectorAll("#pcb-layer-switch [data-layer]").forEach((b) => {
        b.classList.toggle("active", b.getAttribute("data-layer") === "ALL");
      });
      renderCanvasView(state.report);
    }
    const pos = state.nodeCenterMap[ref];
    if (pos) {
      state.zoom = Math.max(state.zoom || 1.0, 2.2);
      state.panX = pos.x - (state.baseViewBox?.w || 860) / 2;
      state.panY = pos.y - (state.baseViewBox?.h || 500) / 2;
      applySvgViewBox();
    }
    updateLocatorBeacon();
    updateProbeHud(ref);
  }

  function renderCanvasView(report) {
    const hasPcb = Boolean(report.pcb_layout && report.pcb_layout.components?.length);
    const layerSwitch = $("pcb-layer-switch");
    if (layerSwitch) {
      layerSwitch.hidden = !(hasPcb && state.canvasView === "pcb");
    }
    if (state.canvasView === "pcb" && hasPcb) {
      renderPcbLayoutCanvas(report);
    } else {
      renderSchematicCanvas(report);
    }
    if (state.hoveredNet) {
      applyHoveredNetHighlight(state.hoveredNet);
    }
  }

  function applyHoveredNetHighlight(netName) {
    const svg = $("schematic-svg");
    if (!svg) return;
    svg.querySelectorAll(".is-net-active").forEach((el) => el.classList.remove("is-net-active"));
    if (!netName) return;
    svg.querySelectorAll("[data-net]").forEach((el) => {
      if (el.getAttribute("data-net") === netName) {
        el.classList.add("is-net-active");
      }
    });
  }

  function updateNetProbeHud(netName, voltStr) {
    const hud = $("probe-readout");
    if (!hud) return;
    const vNum = voltStr !== null && voltStr !== "" && voltStr !== "null" && voltStr !== "undefined"
      ? Number(voltStr)
      : NaN;
    const vText = Number.isFinite(vNum) ? `${fmtNum(vNum, 3)} V` : "solved n/a";
    hud.innerHTML =
      `Net: <strong style="color:#38bdf8">${escapeHtml(netName)}</strong> ` +
      `• DC Operating Point: <strong style="color:#4ade80">${escapeHtml(vText)}</strong> ` +
      `| Click any component to open What-If Inspector.`;
  }

  function renderRailsEditor(report) {
    const container = $("rails-editor-list");
    const applyBtn = $("apply-rails-btn");
    if (!container) return;

    const synRails = report.synthesis?.rails;
    const rawRails = report.schematic?.power_rails || {};
    const rails = Array.isArray(synRails) && synRails.length
      ? synRails
      : Object.entries(rawRails).map(([name, voltage]) => ({
          name,
          voltage,
          source_kind: "inferred",
        }));

    if (!rails.length) {
      container.innerHTML = '<div class="rails-empty mono">No DC rails detected</div>';
      if (applyBtn) applyBtn.disabled = true;
      return;
    }

    if (applyBtn) applyBtn.disabled = false;
    container.innerHTML = rails
      .map((r) => {
        const kindTag =
          r.source_kind === "user_override"
            ? "Override"
            : r.source_kind === "regulated_rail"
              ? "Regulated"
              : r.source_ref
                ? `Auto ${r.source_ref}`
                : "Inferred";
        return `
          <div class="rail-row">
            <div class="rail-row-label">
              <span class="rail-name mono">${escapeHtml(r.name)}</span>
              <span class="rail-kind mono">${escapeHtml(kindTag)}</span>
            </div>
            <div class="rail-input-wrap">
              <input class="rail-input mono" type="number" step="0.1" min="0" max="200" data-rail-name="${escapeHtml(r.name)}" value="${fmtNum(r.voltage, 1)}" aria-label="Voltage for ${escapeHtml(r.name)}" />
              <span class="rail-unit mono">V</span>
            </div>
          </div>
        `;
      })
      .join("");
  }

  function renderContourScale(report) {
    const maxTj = Number(report.summary?.max_estimated_temp_c ?? 25);
    const readout = $("contour-peak-readout");
    const marker = $("contour-peak-marker");
    if (readout) {
      readout.textContent = `Peak: ${fmtNum(maxTj, 1)}°C`;
      readout.style.color = tempToThermalColor(maxTj);
    }
    if (marker) {
      marker.hidden = false;
      marker.style.left = `${tempToContourPct(maxTj)}%`;
    }
  }

  function renderVerdictAndKpis(report) {
    const summary = report.summary || {};
    const sch = report.schematic || {};
    const verdict = report.feasibility_verdict || "REVIEW_REQUIRED";
    const failCount = Number(summary.fail_count || 0);
    const warnCount = Number(summary.warn_count || 0);
    const overrideCount = Object.keys(state.overrides).length;
    const isBlocked = verdict === "BLOCKED" || failCount > 0;
    const isReview = !isBlocked && verdict === "REVIEW_REQUIRED";

    const badge = $("verdict-badge");
    badge.className = `verdict-badge ${isBlocked ? "is-blocked" : isReview ? "is-review" : "is-feasible"}`;
    badge.textContent = isBlocked ? "NOT FEASIBLE" : "FEASIBLE";

    const modTag =
      overrideCount > 0
        ? ` (${overrideCount} What-If override${overrideCount > 1 ? "s" : ""} active)`
        : "";

    if (isBlocked) {
      $("verdict-headline").textContent = "NOT FEASIBLE FOR FABRICATION";
      $("verdict-subtitle").textContent =
        `${failCount} critical thermal/derating violation(s)${modTag} — ${summary.cooling_recommendation || ""}`;
    } else if (isReview) {
      $("verdict-headline").textContent = "FEASIBLE — ENGINEERING REVIEW REQUIRED";
      $("verdict-subtitle").textContent =
        warnCount > 0
          ? `0 critical faults, ${warnCount} warning(s) near 60% derating threshold${modTag}`
          : `All parts thermally nominal (${summary.unassigned_footprint_count || 0} unassigned PCB footprints)${modTag}`;
    } else {
      $("verdict-headline").textContent = "FEASIBLE FOR FABRICATION";
      $("verdict-subtitle").textContent = `All components within 60% thermal derating and DFM envelope${modTag}`;
    }

    $("verdict-format-pill").textContent = `${report.input_filename || sch.title || "schematic"} • ${sch.format || ""}`;
    $("verdict-score-pill").textContent = `Score: ${report.feasibility_score ?? 0}/100`;

    $("metric-power").textContent = `${fmtNum(summary.total_dissipated_power_w, 3)} W`;

    const maxTj = Number(summary.max_estimated_temp_c ?? 25);
    const hottestEl = $("metric-hottest");
    hottestEl.textContent =
      summary.max_temp_component && summary.max_temp_component !== "N/A"
        ? `${fmtNum(maxTj, 2)} °C (${summary.max_temp_component})`
        : "N/A";
    hottestEl.style.color = tempToThermalColor(maxTj);

    const activeTotal = Number(summary.active_bom_components || 0);
    const passCount = Number(summary.pass_count || 0);
    const ratioPct = activeTotal > 0 ? Math.round((passCount / activeTotal) * 100) : 100;
    $("metric-passed").textContent = `${passCount} / ${activeTotal} (${ratioPct}%)`;

    const flaggedEl = $("metric-flagged");
    flaggedEl.textContent = `${failCount + warnCount} (${failCount} Crit / ${warnCount} Warn)`;
    flaggedEl.style.color = failCount > 0 ? "var(--fail-fg)" : warnCount > 0 ? "var(--warn-fg)" : "var(--pass-fg)";
  }

  function renderCounters(report) {
    const rows = report.thermal_table || [];
    const failCount = rows.filter((r) => r.status === "FAIL").length;
    const warnCount = rows.filter((r) => r.status === "WARN").length;
    const passCount = rows.filter((r) => r.status === "PASS").length;

    $("tab-count-schematic").textContent = String(rows.length);
    $("tab-count-matrix").textContent = String(rows.length);
    $("tab-count-advisories").textContent = String(failCount + warnCount);
    $("cnt-all").textContent = String(rows.length);
    $("cnt-fail").textContent = String(failCount);
    $("cnt-warn").textContent = String(warnCount);
    $("cnt-pass").textContent = String(passCount);
  }

  // =========================================================================
  // 7. LTspice Thermal Schematic Canvas (Interactive Non-Overlapping SVG)
  // =========================================================================
  function symbolKindForRow(row) {
    const ref = (row.reference || "").toUpperCase();
    const cat = (row.category || "").toLowerCase();
    if (ref.startsWith("R") || cat.includes("resistor")) return "R";
    if (ref.startsWith("C") || cat.includes("capacitor")) return "C";
    if (ref.startsWith("L") || cat.includes("inductor")) return "L";
    if (ref.startsWith("D") || ref.startsWith("LED") || cat.includes("diode")) return "D";
    if (ref.startsWith("Q") || ref.startsWith("M") || cat.includes("transistor")) return "Q";
    return "U";
  }

  function svgSymbolMarkup(kind, strokeColor) {
    if (kind === "R") {
      return `
        <line x1="-38" y1="0" x2="-22" y2="0" stroke="${strokeColor}" stroke-width="2" />
        <polyline points="-22,0 -18,-9 -11,9 -4,-9 3,9 10,-9 17,9 22,0" fill="none" stroke="${strokeColor}" stroke-width="2" stroke-linejoin="round" />
        <line x1="22" y1="0" x2="38" y2="0" stroke="${strokeColor}" stroke-width="2" />
      `;
    }
    if (kind === "C") {
      return `
        <line x1="-38" y1="0" x2="-5" y2="0" stroke="${strokeColor}" stroke-width="2" />
        <line x1="-5" y1="-14" x2="-5" y2="14" stroke="${strokeColor}" stroke-width="2.5" />
        <line x1="5" y1="-14" x2="5" y2="14" stroke="${strokeColor}" stroke-width="2.5" />
        <line x1="5" y1="0" x2="38" y2="0" stroke="${strokeColor}" stroke-width="2" />
      `;
    }
    if (kind === "L") {
      return `
        <line x1="-38" y1="0" x2="-24" y2="0" stroke="${strokeColor}" stroke-width="2" />
        <path d="M-24,0 A6,8 0 0,1 -12,0 A6,8 0 0,1 0,0 A6,8 0 0,1 12,0 A6,8 0 0,1 24,0" fill="none" stroke="${strokeColor}" stroke-width="2" />
        <line x1="24" y1="0" x2="38" y2="0" stroke="${strokeColor}" stroke-width="2" />
      `;
    }
    if (kind === "D") {
      return `
        <line x1="-38" y1="0" x2="-12" y2="0" stroke="${strokeColor}" stroke-width="2" />
        <polygon points="-12,-11 -12,11 10,0" fill="rgba(255,255,255,0.06)" stroke="${strokeColor}" stroke-width="2" stroke-linejoin="round" />
        <line x1="10" y1="-12" x2="10" y2="12" stroke="${strokeColor}" stroke-width="2.5" />
        <line x1="10" y1="0" x2="38" y2="0" stroke="${strokeColor}" stroke-width="2" />
      `;
    }
    if (kind === "Q") {
      return `
        <circle cx="0" cy="0" r="18" fill="rgba(255,255,255,0.03)" stroke="${strokeColor}" stroke-width="1.6" />
        <line x1="-34" y1="0" x2="-8" y2="0" stroke="${strokeColor}" stroke-width="2" />
        <line x1="-8" y1="-11" x2="-8" y2="11" stroke="${strokeColor}" stroke-width="2.5" />
        <polyline points="-8,-6 10,-14 10,-26" fill="none" stroke="${strokeColor}" stroke-width="2" />
        <polyline points="-8,6 10,14 10,26" fill="none" stroke="${strokeColor}" stroke-width="2" />
      `;
    }
    // U / IC / Regulator block
    return `
      <rect x="-26" y="-18" width="52" height="36" rx="3" fill="rgba(22,26,32,0.9)" stroke="${strokeColor}" stroke-width="2" />
      <line x1="-40" y1="-8" x2="-26" y2="-8" stroke="${strokeColor}" stroke-width="2" />
      <line x1="-40" y1="8" x2="-26" y2="8" stroke="${strokeColor}" stroke-width="2" />
      <line x1="26" y1="-8" x2="40" y2="-8" stroke="${strokeColor}" stroke-width="2" />
      <line x1="26" y1="8" x2="40" y2="8" stroke="${strokeColor}" stroke-width="2" />
      <line x1="0" y1="18" x2="0" y2="28" stroke="${strokeColor}" stroke-width="2" />
      <text x="0" y="4" text-anchor="middle" fill="${strokeColor}" font-size="10" font-weight="700" class="mono">IC</text>
    `;
  }

  function cleanPinText(txt) {
    return String(txt || "").replace(/~\{([^}]*)\}/g, "/$1");
  }

  function detailedSymbolKind(gc, row) {
    const lib = String(gc?.lib_id || "").toUpperCase();
    const ref = String(gc?.reference || row?.reference || "").toUpperCase();
    const val = String(gc?.value || row?.value || "").toUpperCase();
    const cat = String(row?.category || gc?.category || "").toLowerCase();
    if (ref.startsWith("F") || lib.includes("FUSE") || cat.includes("fuse")) return "F";
    if (ref.startsWith("J") || ref.startsWith("TP") || lib.includes("CONN") || lib.includes("JUMPER") || cat.includes("connector") || cat.includes("switch")) return "J";
    if (lib.includes("CP") || lib.includes("POLARIZED")) return "CP";
    if (ref.startsWith("C") || cat.includes("capacitor")) return "C";
    if (ref.startsWith("R") || cat.includes("resistor")) return "R";
    if (ref.startsWith("L") || cat.includes("inductor")) return "L";
    if (ref.startsWith("D") || ref.startsWith("LED") || cat.includes("diode")) {
      if (lib.includes("LED") || val.includes("LED") || val.includes("BLUE")) return "LED";
      if (lib.includes("SCHOTTKY") || val.includes("MBR") || val.includes("SS") || val.includes("PMEG")) return "DS";
      if (lib.includes("ZENER") || lib.includes("TVS") || val.includes("SMBJ") || val.includes("SMB")) return "DZ";
      return "D";
    }
    if (ref.startsWith("Q") || ref.startsWith("M") || cat.includes("transistor")) return "Q";
    return "U";
  }

  function renderComponentBetweenPins(kind, p1x, p1y, p2x, p2y, strokeColor, thermalColor, isPolarizedAnodeFirst) {
    const dx = p2x - p1x;
    const dy = p2y - p1y;
    const L = Math.hypot(dx, dy);
    if (L < 4) return "";
    const mx = (p1x + p2x) / 2;
    const my = (p1y + p2y) / 2;
    const ang = (Math.atan2(dy, dx) * 180) / Math.PI;
    const h = Math.max(4.5, Math.min(9.5, L * 0.28));
    const sw = Math.max(1.3, Math.min(2.0, L * 0.065));

    if (kind === "R") {
      const bz = Math.min(L * 0.36, 11);
      return `
        <g transform="translate(${mx.toFixed(1)}, ${my.toFixed(1)}) rotate(${ang.toFixed(1)})">
          <line x1="${(-L / 2).toFixed(1)}" y1="0" x2="${(-bz).toFixed(1)}" y2="0" stroke="#2ea043" stroke-width="${sw.toFixed(1)}" />
          <polyline points="${(-bz).toFixed(1)},0 ${(-bz * 0.72).toFixed(1)},${(-h * 0.65).toFixed(1)} ${(-bz * 0.36).toFixed(1)},${(h * 0.65).toFixed(1)} 0,${(-h * 0.65).toFixed(1)} ${(bz * 0.36).toFixed(1)},${(h * 0.65).toFixed(1)} ${(bz * 0.72).toFixed(1)},${(-h * 0.65).toFixed(1)} ${bz.toFixed(1)},0" fill="none" stroke="${strokeColor}" stroke-width="${(sw * 1.15).toFixed(1)}" stroke-linejoin="round" />
          <line x1="${bz.toFixed(1)}" y1="0" x2="${(L / 2).toFixed(1)}" y2="0" stroke="#2ea043" stroke-width="${sw.toFixed(1)}" />
        </g>
      `;
    }
    if (kind === "C" || kind === "CP") {
      const gap = Math.max(2.0, Math.min(4.2, L * 0.14));
      const plateH = Math.max(6.5, Math.min(13, L * 0.44));
      return `
        <g transform="translate(${mx.toFixed(1)}, ${my.toFixed(1)}) rotate(${ang.toFixed(1)})">
          <line x1="${(-L / 2).toFixed(1)}" y1="0" x2="${(-gap).toFixed(1)}" y2="0" stroke="#2ea043" stroke-width="${sw.toFixed(1)}" />
          <line x1="${(-gap).toFixed(1)}" y1="${(-plateH).toFixed(1)}" x2="${(-gap).toFixed(1)}" y2="${plateH.toFixed(1)}" stroke="${strokeColor}" stroke-width="${(sw * 1.4).toFixed(1)}" />
          ${kind === "CP"
            ? `<path d="M ${gap.toFixed(1)},${(-plateH).toFixed(1)} Q ${(gap - 3).toFixed(1)},0 ${gap.toFixed(1)},${plateH.toFixed(1)}" fill="none" stroke="${strokeColor}" stroke-width="${(sw * 1.4).toFixed(1)}" />`
            : `<line x1="${gap.toFixed(1)}" y1="${(-plateH).toFixed(1)}" x2="${gap.toFixed(1)}" y2="${plateH.toFixed(1)}" stroke="${strokeColor}" stroke-width="${(sw * 1.4).toFixed(1)}" />`}
          <line x1="${gap.toFixed(1)}" y1="0" x2="${(L / 2).toFixed(1)}" y2="0" stroke="#2ea043" stroke-width="${sw.toFixed(1)}" />
        </g>
      `;
    }
    if (kind === "L") {
      const span = Math.min(L * 0.72, 24);
      const step = span / 4;
      const startX = -span / 2;
      const arcR = (step / 2).toFixed(2);
      const arch = Math.min(7.5, step * 1.25).toFixed(2);
      return `
        <g transform="translate(${mx.toFixed(1)}, ${my.toFixed(1)}) rotate(${ang.toFixed(1)})">
          <line x1="${(-L / 2).toFixed(1)}" y1="0" x2="${startX.toFixed(1)}" y2="0" stroke="#2ea043" stroke-width="${sw.toFixed(1)}" />
          <path d="M${startX.toFixed(1)},0 A${arcR},${arch} 0 0,1 ${(startX + step).toFixed(1)},0 A${arcR},${arch} 0 0,1 ${(startX + step * 2).toFixed(1)},0 A${arcR},${arch} 0 0,1 ${(startX + step * 3).toFixed(1)},0 A${arcR},${arch} 0 0,1 ${(startX + span).toFixed(1)},0" fill="none" stroke="${strokeColor}" stroke-width="${(sw * 1.2).toFixed(1)}" />
          <line x1="${(startX + span).toFixed(1)}" y1="0" x2="${(L / 2).toFixed(1)}" y2="0" stroke="#2ea043" stroke-width="${sw.toFixed(1)}" />
        </g>
      `;
    }
    if (kind === "D" || kind === "DS" || kind === "DZ" || kind === "LED") {
      const dir = isPolarizedAnodeFirst ? 1 : -1;
      const triW = Math.min(L * 0.42, 11);
      const triH = Math.max(5.5, Math.min(10, triW * 0.95));
      const xBase = -dir * (triW * 0.55);
      const xTip = dir * (triW * 0.55);
      let cathodeWing = "";
      if (kind === "DS") {
        cathodeWing = `<polyline points="${(xTip - dir * 2.5).toFixed(1)},${(-triH + 1).toFixed(1)} ${xTip.toFixed(1)},${(-triH).toFixed(1)} ${xTip.toFixed(1)},${triH.toFixed(1)} ${(xTip + dir * 2.5).toFixed(1)},${(triH - 1).toFixed(1)}" fill="none" stroke="${strokeColor}" stroke-width="${(sw * 1.3).toFixed(1)}" />`;
      } else if (kind === "DZ") {
        cathodeWing = `<polyline points="${(xTip - dir * 3).toFixed(1)},${(-triH - 2).toFixed(1)} ${xTip.toFixed(1)},${(-triH).toFixed(1)} ${xTip.toFixed(1)},${triH.toFixed(1)} ${(xTip + dir * 3).toFixed(1)},${(triH + 2).toFixed(1)}" fill="none" stroke="${strokeColor}" stroke-width="${(sw * 1.3).toFixed(1)}" />`;
      } else {
        cathodeWing = `<line x1="${xTip.toFixed(1)}" y1="${(-triH).toFixed(1)}" x2="${xTip.toFixed(1)}" y2="${triH.toFixed(1)}" stroke="${strokeColor}" stroke-width="${(sw * 1.4).toFixed(1)}" />`;
      }
      const ledArrows = kind === "LED"
        ? `<line x1="1" y1="${(-triH - 3).toFixed(1)}" x2="5" y2="${(-triH - 7).toFixed(1)}" stroke="#60a5fa" stroke-width="1.2" /><line x1="5" y1="${(-triH - 1).toFixed(1)}" x2="9" y2="${(-triH - 5).toFixed(1)}" stroke="#60a5fa" stroke-width="1.2" />`
        : "";
      return `
        <g transform="translate(${mx.toFixed(1)}, ${my.toFixed(1)}) rotate(${ang.toFixed(1)})">
          <line x1="${(-L / 2).toFixed(1)}" y1="0" x2="${xBase.toFixed(1)}" y2="0" stroke="#2ea043" stroke-width="${sw.toFixed(1)}" />
          <polygon points="${xBase.toFixed(1)},${(-triH).toFixed(1)} ${xBase.toFixed(1)},${triH.toFixed(1)} ${xTip.toFixed(1)},0" fill="rgba(56,189,248,0.12)" stroke="${strokeColor}" stroke-width="${(sw * 1.2).toFixed(1)}" stroke-linejoin="round" />
          ${cathodeWing}
          ${ledArrows}
          <line x1="${xTip.toFixed(1)}" y1="0" x2="${(L / 2).toFixed(1)}" y2="0" stroke="#2ea043" stroke-width="${sw.toFixed(1)}" />
        </g>
      `;
    }
    if (kind === "F") {
      const fw = Math.min(L * 0.56, 18);
      const fh = Math.max(5.5, fw * 0.44);
      return `
        <g transform="translate(${mx.toFixed(1)}, ${my.toFixed(1)}) rotate(${ang.toFixed(1)})">
          <line x1="${(-L / 2).toFixed(1)}" y1="0" x2="${(L / 2).toFixed(1)}" y2="0" stroke="#2ea043" stroke-width="${sw.toFixed(1)}" />
          <rect x="${(-fw / 2).toFixed(1)}" y="${(-fh / 2).toFixed(1)}" width="${fw.toFixed(1)}" height="${fh.toFixed(1)}" rx="2" fill="rgba(22,26,32,0.85)" stroke="${strokeColor}" stroke-width="${(sw * 1.2).toFixed(1)}" />
          <line x1="${(-fw / 2).toFixed(1)}" y1="0" x2="${(fw / 2).toFixed(1)}" y2="0" stroke="${thermalColor}" stroke-width="${(sw * 1.1).toFixed(1)}" />
        </g>
      `;
    }
    // Connector / Switch fallback along span
    const hw = Math.min(L * 0.42, 12);
    return `
      <g transform="translate(${mx.toFixed(1)}, ${my.toFixed(1)}) rotate(${ang.toFixed(1)})">
        <line x1="${(-L / 2).toFixed(1)}" y1="0" x2="${(-hw).toFixed(1)}" y2="0" stroke="#2ea043" stroke-width="${sw.toFixed(1)}" />
        <rect x="${(-hw).toFixed(1)}" y="-5" width="${(hw * 2).toFixed(1)}" height="10" rx="2" fill="rgba(22,26,32,0.85)" stroke="${strokeColor}" stroke-width="1.4" />
        <line x1="${hw.toFixed(1)}" y1="0" x2="${(L / 2).toFixed(1)}" y2="0" stroke="#2ea043" stroke-width="${sw.toFixed(1)}" />
      </g>
    `;
  }

  function renderKicadComponentSvg(gc, row, toX, toY, scale, showGlow) {
    const tj = Number(row?.estimated_temp_c ?? 25);
    const thermalColor = tempToThermalColor(tj);
    const strokeColor = row?.status === "FAIL" ? "#ef4444" : row?.status === "WARN" ? "#f59e0b" : "#e2e8f0";
    const isSelected = state.selectedRef === gc.reference;
    const kind = detailedSymbolKind(gc, row);

    const sx = toX(gc.x);
    const sy = toY(gc.y);
    state.nodeCenterMap[gc.reference] = { x: sx, y: sy };

    const bb = gc.bbox || { x1: gc.x - 4, y1: gc.y - 4, x2: gc.x + 4, y2: gc.y + 4 };
    const bx1 = toX(bb.x1);
    const by1 = toY(bb.y1);
    const bx2 = toX(bb.x2);
    const by2 = toY(bb.y2);
    const bw = Math.max(16, bx2 - bx1);
    const bh = Math.max(14, by2 - by1);
    const glowR = Math.max(20, Math.hypot(bw, bh) * 0.56);

    const glow = showGlow
      ? `<circle cx="${((bx1 + bx2) / 2).toFixed(1)}" cy="${((by1 + by2) / 2).toFixed(1)}" r="${glowR.toFixed(1)}" fill="${thermalColor}" opacity="${row?.status === "FAIL" ? "0.28" : row?.status === "WARN" ? "0.20" : "0.14"}" />`
      : "";

    let bodySvg = "";
    const pins = gc.pins || [];

    if ((gc.rects && gc.rects.length) || pins.length > 3 || kind === "U" || kind === "J") {
      // Multi-pin IC / Connector / Boxed Component with exact KiCad symbol rects & named pin stubs
      const rectSvg = (gc.rects && gc.rects.length)
        ? gc.rects
            .map((r) => {
              const rx = toX(r.x);
              const ry = toY(r.y);
              const rw = Math.max(10, r.w * scale);
              const rh = Math.max(10, r.h * scale);
              return `<rect x="${rx.toFixed(1)}" y="${ry.toFixed(1)}" width="${rw.toFixed(1)}" height="${rh.toFixed(1)}" rx="2" fill="rgba(17, 23, 31, 0.90)" stroke="${thermalColor}" stroke-width="1.6" />`;
            })
            .join("")
        : `<rect x="${bx1.toFixed(1)}" y="${by1.toFixed(1)}" width="${bw.toFixed(1)}" height="${bh.toFixed(1)}" rx="2" fill="rgba(17, 23, 31, 0.90)" stroke="${thermalColor}" stroke-width="1.5" />`;

      const pinSvg = pins
        .map((p) => {
          const px = toX(p.x);
          const py = toY(p.y);
          const pbx = toX(p.bx);
          const pby = toY(p.by);
          const dx = pbx - px;
          const dy = pby - py;
          const pname = cleanPinText(p.name);
          const netAttr = p.net ? `data-net="${escapeHtml(p.net)}" data-voltage="${p.voltage ?? ""}"` : "";

          let nameMarkup = "";
          if (pname && pname !== "~") {
            if (Math.abs(dx) >= Math.abs(dy)) {
              const anchor = dx >= 0 ? "start" : "end";
              const tx = pbx + (dx >= 0 ? 3 : -3);
              nameMarkup = `<text x="${tx.toFixed(1)}" y="${(pby + 2.5).toFixed(1)}" text-anchor="${anchor}" fill="#cbd5e1" font-size="6.8" class="mono">${escapeHtml(pname.slice(0, 9))}</text>`;
            } else {
              const anchor = dy >= 0 ? "end" : "start";
              const ty = pby + (dy >= 0 ? 7.5 : -3.5);
              nameMarkup = `<text x="${pbx.toFixed(1)}" y="${ty.toFixed(1)}" text-anchor="middle" fill="#cbd5e1" font-size="6.4" class="mono">${escapeHtml(pname.slice(0, 6))}</text>`;
            }
          }
          const numX = (px + pbx) / 2 + (Math.abs(dy) > Math.abs(dx) ? 3.5 : 0);
          const numY = (py + pby) / 2 - (Math.abs(dx) >= Math.abs(dy) ? 2.5 : 0);
          return `
            <line class="eda-wire" ${netAttr} x1="${px.toFixed(1)}" y1="${py.toFixed(1)}" x2="${pbx.toFixed(1)}" y2="${pby.toFixed(1)}" stroke="#2ea043" stroke-width="1.35" />
            <circle cx="${px.toFixed(1)}" cy="${py.toFixed(1)}" r="1.4" fill="#94a3b8" />
            <text x="${numX.toFixed(1)}" y="${numY.toFixed(1)}" text-anchor="middle" fill="#94a3b8" font-size="5.8" class="mono">${escapeHtml(p.number)}</text>
            ${nameMarkup}
          `;
        })
        .join("");

      const midX = (bx1 + bx2) / 2;
      const midY = (by1 + by2) / 2;
      const showCenterLabel = bw >= 38 && bh >= 24;
      bodySvg = `
        ${rectSvg}
        ${pinSvg}
        ${showCenterLabel
          ? `<text x="${midX.toFixed(1)}" y="${(by1 - 4).toFixed(1)}" text-anchor="middle" fill="#f8fafc" font-size="9.5" font-weight="700" class="mono">${escapeHtml(gc.reference)}</text>
             <text x="${midX.toFixed(1)}" y="${(midY + 3).toFixed(1)}" text-anchor="middle" fill="#94a3b8" font-size="8" font-weight="600" class="mono">${escapeHtml(String(gc.value || "").slice(0, 14))}</text>`
          : `<text x="${midX.toFixed(1)}" y="${(by1 - 3).toFixed(1)}" text-anchor="middle" fill="#f8fafc" font-size="8.5" font-weight="700" class="mono">${escapeHtml(gc.reference)} ${escapeHtml(String(gc.value || "").slice(0, 10))}</text>`}
      `;
    } else if (pins.length >= 2) {
      // Authentic 2-pin vector symbol spanning directly between real wire pin tips
      const p1 = pins[0];
      const p2 = pins[1];
      const p1x = toX(p1.x);
      const p1y = toY(p1.y);
      const p2x = toX(p2.x);
      const p2y = toY(p2.y);
      const isAnodeFirst = String(p1.name || "").toUpperCase() === "A" || String(p2.name || "").toUpperCase() === "K";
      bodySvg = renderComponentBetweenPins(kind, p1x, p1y, p2x, p2y, strokeColor, thermalColor, isAnodeFirst);
      const lx = (p1x + p2x) / 2;
      const ly = Math.min(p1y, p2y) - 8;
      bodySvg += `<text x="${lx.toFixed(1)}" y="${ly.toFixed(1)}" text-anchor="middle" fill="#f1f5f9" font-size="8.2" font-weight="700" class="mono">${escapeHtml(gc.reference)} <tspan fill="#94a3b8" font-weight="500">${escapeHtml(String(gc.value || "").slice(0, 10))}</tspan></text>`;
    } else {
      bodySvg = `<g transform="translate(${sx.toFixed(1)}, ${sy.toFixed(1)}) scale(0.55)">${svgSymbolMarkup(symbolKindForRow(row || gc), thermalColor)}</g>`;
    }

    const hitPad = 4;
    const itemSvg = `
      <g class="sch-node${isSelected ? " is-selected" : ""}" data-ref="${escapeHtml(gc.reference)}">
        <rect class="node-hit" x="${(bx1 - hitPad).toFixed(1)}" y="${(by1 - hitPad).toFixed(1)}" width="${(bw + hitPad * 2).toFixed(1)}" height="${(bh + hitPad * 2).toFixed(1)}" rx="4" />
        ${bodySvg}
      </g>
    `;

    return {
      svg: itemSvg,
      glowSvg: glow,
      cx: (bx1 + bx2) / 2,
      cy: (by1 + by2) / 2,
      bbox: { x1: bx1, y1: by1, x2: bx2, y2: by2 },
      gc,
      row,
    };
  }

  function placeThermalCalloutPills(items, wireBoxes) {
    if (!state.showThermalBadges || !items.length) return "";
    // Prioritize ICs, inductors, diodes, fuses first so key thermal callouts stay closest to parts
    const order = [...items].sort((a, b) => {
      const pa = Number(a.row?.power_w || 0);
      const pb = Number(b.row?.power_w || 0);
      if (Math.abs(pb - pa) > 0.01) return pb - pa;
      const aa = (a.bbox.x2 - a.bbox.x1) * (a.bbox.y2 - a.bbox.y1);
      const ab = (b.bbox.x2 - b.bbox.x1) * (b.bbox.y2 - b.bbox.y1);
      return ab - aa;
    });

    const occupied = items.map((it) => ({ ...it.bbox }));
    const pillsSvg = [];

    const overlapArea = (a, b) => {
      const ix = Math.max(0, Math.min(a.x2, b.x2) - Math.max(a.x1, b.x1));
      const iy = Math.max(0, Math.min(a.y2, b.y2) - Math.max(a.y1, b.y1));
      return ix * iy;
    };

    for (const item of order) {
      const row = item.row;
      if (!row) continue;
      const ref = row.reference;
      const pdiss = Number(row.power_w || 0);
      const tj = Number(row.estimated_temp_c ?? 25);
      const thermalColor = tempToThermalColor(tj);
      const pw = 108;
      const ph = 20;
      const b = item.bbox;

      const candidates = [
        [b.x2 + 10, b.y1 - ph - 4],
        [b.x1 - pw - 10, b.y1 - ph - 4],
        [b.x2 + 10, b.y2 + 6],
        [b.x1 - pw - 10, b.y2 + 6],
        [(b.x1 + b.x2 - pw) / 2, b.y1 - ph - 12],
        [(b.x1 + b.x2 - pw) / 2, b.y2 + 12],
        [b.x2 + 14, (b.y1 + b.y2 - ph) / 2],
        [b.x1 - pw - 14, (b.y1 + b.y2 - ph) / 2],
        [b.x2 + 28, b.y1 - ph - 18],
        [b.x1 - pw - 28, b.y1 - ph - 18],
        [b.x2 + 28, b.y2 + 20],
        [b.x1 - pw - 28, b.y2 + 20],
        [(b.x1 + b.x2 - pw) / 2, b.y1 - ph - 34],
        [(b.x1 + b.x2 - pw) / 2, b.y2 + 34],
      ];

      let bestCand = candidates[0];
      let bestCost = Infinity;
      for (const [cx0, cy0] of candidates) {
        const rect = { x1: cx0 - 2, y1: cy0 - 2, x2: cx0 + pw + 2, y2: cy0 + ph + 2 };
        let cost = Math.hypot(cx0 + pw / 2 - item.cx, cy0 + ph / 2 - item.cy) * 0.08;
        for (const occ of occupied) {
          const ov = overlapArea(rect, occ);
          if (ov > 0) cost += 8000 + ov * 8;
        }
        for (const wb of wireBoxes) {
          const ov = overlapArea(rect, wb);
          if (ov > 0) cost += 45 + ov * 0.3;
        }
        if (cost < bestCost) {
          bestCost = cost;
          bestCand = [cx0, cy0];
        }
      }

      const [px, py] = bestCand;
      occupied.push({ x1: px, y1: py, x2: px + pw, y2: py + ph });

      const anchorX = Math.max(px, Math.min(item.cx, px + pw));
      const anchorY = Math.max(py, Math.min(item.cy, py + ph));
      const pText = row.power_display || fmtPowerAuto(pdiss);
      const labelTxt = `${ref} ${pText} • ${fmtNum(tj, 2)}°C`;

      pillsSvg.push(`
        <g class="thermal-pill-group" data-ref="${escapeHtml(ref)}">
          <line x1="${item.cx.toFixed(1)}" y1="${item.cy.toFixed(1)}" x2="${anchorX.toFixed(1)}" y2="${anchorY.toFixed(1)}" stroke="${thermalColor}" stroke-width="0.9" stroke-dasharray="2.5 2" opacity="0.7" />
          <rect x="${px.toFixed(1)}" y="${py.toFixed(1)}" width="${pw}" height="${ph}" rx="3.5" fill="rgba(13, 17, 23, 0.92)" stroke="${thermalColor}" stroke-width="1.15" />
          <text x="${(px + pw / 2).toFixed(1)}" y="${(py + 13.5).toFixed(1)}" text-anchor="middle" fill="${thermalColor}" font-size="8.6" font-weight="700" class="mono">${escapeHtml(labelTxt)}</text>
        </g>
      `);
    }
    return pillsSvg.join("");
  }

  function renderSchematicCanvas(report) {
    const svg = $("schematic-svg");
    if (!svg) return;

    const sch = report.schematic || {};
    const rows = report.thermal_table || [];
    const rails = Object.entries(sch.power_rails || {});

    const railChipsEl = $("rail-chips");
    if (railChipsEl) {
      railChipsEl.innerHTML = rails
        .slice(0, 4)
        .map(([name, v]) => `<span class="rail-chip">${escapeHtml(name)} (${fmtNum(v, 1)}V)</span>`)
        .join("");
    }

    if (!rows.length) {
      svg.innerHTML = "";
      state.nodeCenterMap = {};
      state.pcbCoordMap = null;
      return;
    }

    state.nodeCenterMap = {};
    const rowByRef = {};
    for (const r of rows) rowByRef[r.reference] = r;

    // 1. Prefer full wired schematic_geometry whenever real wires or 2D component center spread exist
    const geo = report.schematic_geometry;
    const geoBounds = geo?.bounds || {};
    const geoComps = geo?.components || [];
    let has2DCenters = false;
    if (geoComps.length >= 2) {
      const cxs = geoComps.map((c) => Number(c.x || 0));
      const cys = geoComps.map((c) => Number(c.y || 0));
      has2DCenters = (Math.max(...cxs) - Math.min(...cxs)) > 2 && (Math.max(...cys) - Math.min(...cys)) > 2;
    }
    const hasWiredGeo = Boolean(
      geo && ((geo.wires && geo.wires.length > 0) || has2DCenters)
    );

    if (hasWiredGeo) {
      const b = geoBounds;
      const bw = Math.max(20, Number(b.width || 200));
      const bh = Math.max(20, Number(b.height || 120));
      const minX = Number(b.min_x || 0);
      const minY = Number(b.min_y || 0);
      const baseW = 1220;
      const baseH = 740;
      const pad = 74;
      const scale = Math.min((baseW - pad * 2) / bw, (baseH - pad * 2) / bh);
      const offX = (baseW - bw * scale) / 2;
      const offY = (baseH - bh * scale) / 2;
      const toX = (x) => offX + (Number(x) - minX) * scale;
      const toY = (y) => offY + (Number(y) - minY) * scale;

      state.baseViewBox = { w: baseW, h: baseH };
      state.pcbCoordMap = { kind: "sch", minX, minY, scale, offX, offY, bw, bh };

      const sheetW = bw * scale + 76;
      const sheetH = bh * scale + 76;
      const parts = [
        `<g class="sch-sheet-frame">
          <rect x="${(offX - 38).toFixed(1)}" y="${(offY - 38).toFixed(1)}" width="${sheetW.toFixed(1)}" height="${sheetH.toFixed(1)}" rx="4" fill="rgba(12, 16, 22, 0.65)" stroke="#2d3748" stroke-width="1.2" />
          <text x="${(offX - 30).toFixed(1)}" y="${(offY - 45).toFixed(1)}" fill="#94a3b8" font-size="10.5" font-weight="600" class="mono">EDA SCHEMATIC • ${(geo.wires || []).length} WIRES • ${(geo.junctions || []).length} JUNCTIONS • ${rows.length} PARTS</text>
        </g>`,
      ];

      // Wires (graphic dashed notes + green EDA wires + invisible net-probe hit lines)
      const wireBoxes = [];
      if (state.showWires) {
        const wireParts = [];
        for (const w of geo.wires || []) {
          const x1 = toX(w.x1);
          const y1 = toY(w.y1);
          const x2 = toX(w.x2);
          const y2 = toY(w.y2);
          if (w.is_graphic) {
            wireParts.push(`<line x1="${x1.toFixed(1)}" y1="${y1.toFixed(1)}" x2="${x2.toFixed(1)}" y2="${y2.toFixed(1)}" stroke="#475569" stroke-width="1" stroke-dasharray="4 3" />`);
            continue;
          }
          wireBoxes.push({ x1: Math.min(x1, x2) - 2, y1: Math.min(y1, y2) - 2, x2: Math.max(x1, x2) + 2, y2: Math.max(y1, y2) + 2 });
          const netAttr = w.net ? `data-net="${escapeHtml(w.net)}" data-voltage="${w.voltage ?? ""}"` : "";
          const strokeCol = w.is_bus ? "#3fb950" : "#2ea043";
          const strokeW = w.is_bus ? "2.6" : "1.55";
          wireParts.push(`<line class="eda-wire" ${netAttr} x1="${x1.toFixed(1)}" y1="${y1.toFixed(1)}" x2="${x2.toFixed(1)}" y2="${y2.toFixed(1)}" stroke="${strokeCol}" stroke-width="${strokeW}" stroke-linecap="round" />`);
          wireParts.push(`<line class="eda-wire-hit" ${netAttr} x1="${x1.toFixed(1)}" y1="${y1.toFixed(1)}" x2="${x2.toFixed(1)}" y2="${y2.toFixed(1)}" stroke-width="10" />`);
        }
        // Solder junctions & no-connects
        for (const j of geo.junctions || []) {
          const jx = toX(j.x);
          const jy = toY(j.y);
          const netAttr = j.net ? `data-net="${escapeHtml(j.net)}" data-voltage="${j.voltage ?? ""}"` : "";
          wireParts.push(`<circle class="eda-junction" ${netAttr} cx="${jx.toFixed(1)}" cy="${jy.toFixed(1)}" r="2.7" fill="#2ea043" />`);
        }
        for (const nc of geo.no_connects || []) {
          const nx = toX(nc.x);
          const ny = toY(nc.y);
          wireParts.push(`<path d="M${(nx - 3).toFixed(1)},${(ny - 3).toFixed(1)} L${(nx + 3).toFixed(1)},${(ny + 3).toFixed(1)} M${(nx + 3).toFixed(1)},${(ny - 3).toFixed(1)} L${(nx - 3).toFixed(1)},${(ny + 3).toFixed(1)}" stroke="#64748b" stroke-width="1.3" />`);
        }
        parts.push(`<g class="eda-wiring-layer">${wireParts.join("")}</g>`);
      }

      // Prepare Authentic EDA Component Symbols & Thermal Glow Layer (behind wires & components)
      const renderedItems = [];
      const glowParts = [];
      for (const gc of geo.components || []) {
        const row = rowByRef[gc.reference] || { reference: gc.reference, value: gc.value, category: gc.category, estimated_temp_c: 25, power_w: 0, status: "PASS" };
        const rendered = renderKicadComponentSvg(gc, row, toX, toY, scale, state.showThermalGlow);
        renderedItems.push(rendered);
        if (rendered.glowSvg) glowParts.push(rendered.glowSvg);
      }
      if (glowParts.length) {
        parts.splice(1, 0, `<g class="eda-glow-layer">${glowParts.join("")}</g>`);
      }
      for (const rendered of renderedItems) {
        parts.push(rendered.svg);
      }

      // Power Ports (GND triangles & Rail symbols) + Net Labels
      if (state.showNetLabels) {
        const lblParts = [];
        for (const pp of geo.power_ports || []) {
          const px = toX(pp.x);
          const py = toY(pp.y);
          const netAttr = pp.net ? `data-net="${escapeHtml(pp.net)}" data-voltage="${pp.voltage ?? ""}"` : "";
          if (pp.is_gnd) {
            lblParts.push(`
              <g class="eda-net-label" ${netAttr} transform="translate(${px.toFixed(1)}, ${py.toFixed(1)})">
                <line x1="0" y1="0" x2="0" y2="5.5" stroke="#2ea043" stroke-width="1.3" />
                <polygon points="-6,5.5 6,5.5 0,11.5" fill="none" stroke="#94a3b8" stroke-width="1.3" />
              </g>
            `);
          } else if (!pp.is_flag) {
            lblParts.push(`
              <g class="eda-net-label" ${netAttr} transform="translate(${px.toFixed(1)}, ${py.toFixed(1)})">
                <line x1="0" y1="0" x2="0" y2="-6" stroke="#22c55e" stroke-width="1.3" />
                <circle cx="0" cy="-7" r="2.2" fill="none" stroke="#22c55e" stroke-width="1.2" />
                <text x="0" y="-11.5" text-anchor="middle" fill="#4ade80" font-size="8" font-weight="700" class="mono">${escapeHtml(pp.net)}</text>
              </g>
            `);
          }
        }
        for (const lb of geo.labels || []) {
          const lx = toX(lb.x);
          const ly = toY(lb.y);
          const txt = lb.text || lb.net || "";
          const w = Math.max(30, txt.length * 5.6 + 10);
          const netAttr = lb.net ? `data-net="${escapeHtml(lb.net)}" data-voltage="${lb.voltage ?? ""}"` : "";
          const vSuffix = lb.voltage !== null && lb.voltage !== undefined ? ` (${fmtNum(lb.voltage, 1)}V)` : "";
          const isLeft = Number(lb.rotation_deg || 0) === 180;
          const rx = isLeft ? lx - w - 2 : lx + 2;
          lblParts.push(`
            <g class="eda-net-label" ${netAttr}>
              <rect x="${rx.toFixed(1)}" y="${(ly - 12).toFixed(1)}" width="${w.toFixed(1)}" height="13" rx="2" fill="rgba(16, 40, 28, 0.88)" stroke="#2ea043" stroke-width="1" />
              <text x="${(rx + w / 2).toFixed(1)}" y="${(ly - 2.5).toFixed(1)}" text-anchor="middle" fill="#86efac" font-size="8" font-weight="700" class="mono">${escapeHtml(txt)}${escapeHtml(vSuffix)}</text>
            </g>
          `);
        }
        parts.push(`<g class="eda-labels-layer">${lblParts.join("")}</g>`);
      }

      // Non-overlapping Thermal Callout Pills
      parts.push(`<g class="eda-thermal-pills-layer">${placeThermalCalloutPills(renderedItems, wireBoxes)}</g>`);
      parts.push('<g id="locator-beacon-layer"></g>');
      svg.innerHTML = parts.join("");
      applySvgViewBox();
      updateLocatorBeacon();
      return;
    }

    // 2. Fallback: Orthogonal 3-stage LTspice view for schematics without wire/2D geometry
    state.pcbCoordMap = null;
    const parts = [];
    const stageCols = [[], [], []];
    for (const r of rows) {
      const k = symbolKindForRow(r);
      if (k === "U" || k === "Q" || k === "L") {
        stageCols[1].push(r);
      } else if (k === "D" && stageCols[0].length <= stageCols[2].length) {
        stageCols[0].push(r);
      } else if (k === "C" && stageCols[0].length === 0) {
        stageCols[0].push(r);
      } else {
        stageCols[2].push(r);
      }
    }
    if (!stageCols[0].length && stageCols[2].length > 1) {
      stageCols[0].push(stageCols[2].shift());
    }

    const columns = [];
    for (const col of stageCols) {
      if (!col.length) continue;
      for (let i = 0; i < col.length; i += 4) {
        columns.push(col.slice(i, i + 4));
      }
    }

    const cellW = 210;
    const cellH = 148;
    const padX = 76;
    const padY = 64;
    const maxRows = Math.max(...columns.map((c) => c.length), 1);
    const baseW = Math.max(760, padX * 2 + columns.length * cellW);
    const baseH = Math.max(360, padY * 2 + maxRows * cellH);

    state.baseViewBox = { w: baseW, h: baseH };

    const busTopY = 34;
    const busBotY = baseH - 28;
    const inRailLabel = rails[0] ? `${rails[0][0]} (${fmtNum(rails[0][1], 1)}V)` : "VIN BUS";
    const outRailLabel = rails.length > 1 ? `${rails[rails.length - 1][0]} (${fmtNum(rails[rails.length - 1][1], 1)}V)` : "VOUT / LOAD";

    parts.push(`
      <g class="ltspice-wires">
        <line x1="40" y1="${busTopY}" x2="${baseW - 40}" y2="${busTopY}" stroke="#22c55e" stroke-width="2" />
        <line x1="40" y1="${busBotY}" x2="${baseW - 40}" y2="${busBotY}" stroke="#475569" stroke-width="1.8" stroke-dasharray="6 4" />
        <rect x="38" y="${busTopY - 20}" width="118" height="18" rx="3" fill="#1e242d" stroke="#22c55e" stroke-width="1" />
        <text x="97" y="${busTopY - 7}" text-anchor="middle" fill="#4ade80" font-size="10.5" font-weight="700" class="mono">${escapeHtml(inRailLabel)}</text>
        <rect x="${baseW - 170}" y="${busTopY - 20}" width="132" height="18" rx="3" fill="#1e242d" stroke="#38bdf8" stroke-width="1" />
        <text x="${baseW - 104}" y="${busTopY - 7}" text-anchor="middle" fill="#38bdf8" font-size="10.5" font-weight="700" class="mono">${escapeHtml(outRailLabel)}</text>
        <text x="56" y="${busBotY + 15}" fill="#94a3b8" font-size="10" font-weight="700" class="mono">GND (0V REF)</text>
      </g>
    `);

    columns.forEach((col, cIdx) => {
      const colCenterX = padX + cIdx * cellW + cellW / 2;
      parts.push(`
        <line x1="${colCenterX}" y1="${busTopY}" x2="${colCenterX}" y2="${busBotY}" stroke="#1f3a2e" stroke-width="1.5" />
        <circle cx="${colCenterX}" cy="${busTopY}" r="3.5" fill="#22c55e" />
        <circle cx="${colCenterX}" cy="${busBotY}" r="3" fill="#64748b" />
      `);

      col.forEach((row, rIdx) => {
        const cx = colCenterX;
        const cy = padY + rIdx * cellH + 56;
        state.nodeCenterMap[row.reference] = { x: cx, y: cy };
        const kind = symbolKindForRow(row);
        const tj = Number(row.estimated_temp_c || 25);
        const thermalColor = tempToThermalColor(tj);
        const statusColor =
          row.status === "FAIL" ? "#ef4444" : row.status === "WARN" ? "#f59e0b" : "#22c55e";
        const isSelected = state.selectedRef === row.reference;
        const valShort = String(row.value || "").slice(0, 14);
        const pkgShort = String(row.package || "").slice(0, 14);

        parts.push(`
          <line x1="${cx - 64}" y1="${cy}" x2="${cx - 38}" y2="${cy}" stroke="#22c55e" stroke-width="1.4" opacity="0.65" />
          <line x1="${cx + 38}" y1="${cy}" x2="${cx + 64}" y2="${cy}" stroke="#22c55e" stroke-width="1.4" opacity="0.65" />
        `);

        const glowMarkup = state.showThermalGlow
          ? `<ellipse cx="0" cy="0" rx="58" ry="38" fill="${thermalColor}" opacity="${row.status === "FAIL" ? "0.22" : row.status === "WARN" ? "0.16" : "0.10"}" />`
          : "";

        const modBadge = row._modified
          ? `<rect x="40" y="-48" width="32" height="14" rx="2" fill="#0c4a6e" stroke="#38bdf8" stroke-width="1" />
             <text x="56" y="-38" text-anchor="middle" fill="#38bdf8" font-size="8.5" font-weight="700" class="mono">MOD</text>`
          : "";

        parts.push(`
          <g class="sch-node${isSelected ? " is-selected" : ""}" data-ref="${escapeHtml(row.reference)}" transform="translate(${cx}, ${cy})">
            ${glowMarkup}
            <rect class="node-hit" x="-88" y="-54" width="176" height="122" rx="6" />
            <rect x="-82" y="-50" width="164" height="114" rx="5" fill="rgba(17,21,27,0.72)" stroke="${statusColor}" stroke-width="${row.status === "FAIL" ? "1.6" : "1"}" stroke-opacity="0.7" />
            ${modBadge}
            <text x="-74" y="-34" fill="#e6edf3" font-size="12" font-weight="700" class="mono">${escapeHtml(row.reference)}</text>
            <text x="74" y="-34" text-anchor="end" fill="#94a3b8" font-size="10" class="mono">${escapeHtml(pkgShort)}</text>
            <g transform="translate(0, -2)">
              ${svgSymbolMarkup(kind, thermalColor)}
            </g>
            <text x="0" y="34" text-anchor="middle" fill="#cbd5e1" font-size="10.5" class="mono">${escapeHtml(valShort)}</text>
            <rect x="-74" y="42" width="148" height="17" rx="3" fill="#0d1117" stroke="${thermalColor}" stroke-width="1" />
            <text x="0" y="54" text-anchor="middle" fill="${thermalColor}" font-size="10.2" font-weight="700" class="mono">${escapeHtml(row.power_display || fmtPowerAuto(row.power_w))} | ${fmtNum(tj, 2)}°C</text>
          </g>
        `);
      });
    });

    parts.push('<g id="locator-beacon-layer"></g>');
    svg.innerHTML = parts.join("");
    applySvgViewBox();
    updateLocatorBeacon();
  }

  function renderPcbLayoutCanvas(report) {
    const svg = $("schematic-svg");
    const pcb = report.pcb_layout;
    if (!svg || !pcb || !pcb.board_outline) return;

    const sch = report.schematic || {};
    const rails = Object.entries(sch.power_rails || {});
    const railChipsEl = $("rail-chips");
    if (railChipsEl) {
      railChipsEl.innerHTML = rails
        .slice(0, 5)
        .map(([name, v]) => `<span class="rail-chip">${escapeHtml(name)} (${fmtNum(v, 1)}V)</span>`)
        .join("");
    }

    const outline = pcb.board_outline;
    const bw = Math.max(10, Number(outline.width_mm || 80));
    const bh = Math.max(10, Number(outline.height_mm || 50));
    const minX = Number(outline.min_x || 0);
    const minY = Number(outline.min_y || 0);

    const viewW = 920;
    const viewH = 540;
    const pad = 54;
    const scale = Math.min((viewW - pad * 2) / bw, (viewH - pad * 2) / bh);
    const drawW = bw * scale;
    const drawH = bh * scale;
    const offX = (viewW - drawW) / 2;
    const offY = (viewH - drawH) / 2;

    state.baseViewBox = { w: viewW, h: viewH };
    state.pcbCoordMap = { kind: "pcb", minX, minY, scale, offX, offY, bw, bh };
    state.nodeCenterMap = {};

    const thermalByRef = {};
    for (const r of report.thermal_table || []) {
      thermalByRef[r.reference] = r;
    }

    const parts = [];

    // 5mm CAD grid clipped gently over board bounding box
    const gridLines = [];
    for (let gx = 0; gx <= bw + 0.01; gx += 5) {
      const px = offX + gx * scale;
      gridLines.push(`<line x1="${px.toFixed(1)}" y1="${offY.toFixed(1)}" x2="${px.toFixed(1)}" y2="${(offY + drawH).toFixed(1)}" stroke="#1b2c22" stroke-width="0.7" />`);
    }
    for (let gy = 0; gy <= bh + 0.01; gy += 5) {
      const py = offY + gy * scale;
      gridLines.push(`<line x1="${offX.toFixed(1)}" y1="${py.toFixed(1)}" x2="${(offX + drawW).toFixed(1)}" y2="${py.toFixed(1)}" stroke="#1b2c22" stroke-width="0.7" />`);
    }

    // Edge.Cuts polygon segments (fallback to rect if missing)
    const segs = Array.isArray(outline.segments) ? outline.segments : [];
    const edgeMarkup = segs.length
      ? segs
          .map((s) => {
            if (s.kind === "circle") {
              const cx = offX + (Number(s.cx) - minX) * scale;
              const cy = offY + (Number(s.cy) - minY) * scale;
              const r = Math.max(2, Number(s.r || 1) * scale);
              return `<circle cx="${cx.toFixed(1)}" cy="${cy.toFixed(1)}" r="${r.toFixed(1)}" fill="none" stroke="#eab308" stroke-width="2" />`;
            }
            const x1 = offX + (Number(s.x1) - minX) * scale;
            const y1 = offY + (Number(s.y1) - minY) * scale;
            const x2 = offX + (Number(s.x2) - minX) * scale;
            const y2 = offY + (Number(s.y2) - minY) * scale;
            return `<line x1="${x1.toFixed(1)}" y1="${y1.toFixed(1)}" x2="${x2.toFixed(1)}" y2="${y2.toFixed(1)}" stroke="#eab308" stroke-width="2" stroke-linecap="round" />`;
          })
          .join("")
      : `<rect x="${offX.toFixed(1)}" y="${offY.toFixed(1)}" width="${drawW.toFixed(1)}" height="${drawH.toFixed(1)}" rx="3" fill="none" stroke="#eab308" stroke-width="2" />`;

    parts.push(`
      <g class="pcb-board-outline">
        <rect x="${offX.toFixed(1)}" y="${offY.toFixed(1)}" width="${drawW.toFixed(1)}" height="${drawH.toFixed(1)}" rx="2" fill="rgba(14, 27, 20, 0.78)" />
        ${gridLines.join("")}
        ${edgeMarkup}
        <text x="${offX.toFixed(1)}" y="${(offY - 12).toFixed(1)}" fill="#eab308" font-size="11" font-weight="700" class="mono">PCB EDGE.CUTS: ${fmtNum(bw, 1)} × ${fmtNum(bh, 1)} mm (${escapeHtml(pcb.paired_pcb || "board.kicad_pcb")}) • Layer: ${escapeHtml(state.pcbLayerFilter)}</text>
        <text x="${(offX + drawW).toFixed(1)}" y="${(offY + drawH + 16).toFixed(1)}" text-anchor="end" fill="#94a3b8" font-size="10" class="mono">Origin (${fmtNum(minX, 1)}, ${fmtNum(minY, 1)}) mm • Scale ${scale.toFixed(1)} px/mm</text>
      </g>
    `);

    const layerFilter = state.pcbLayerFilter || "ALL";
    const pcbGeo = report.pcb_geometry || {};
    const layerMatches = (layer) => {
      if (layerFilter === "ALL") return true;
      return String(layer || "F.Cu") === layerFilter || String(layer || "") === "*.Cu";
    };

    // Render copper zones underneath routed tracks & components
    if (Array.isArray(pcbGeo.zones) && pcbGeo.zones.length) {
      const zoneParts = [];
      for (const zn of pcbGeo.zones) {
        if (!layerMatches(zn.layer) || !Array.isArray(zn.points) || zn.points.length < 3) continue;
        const ptsAttr = zn.points
          .map(([zx, zy]) => `${(offX + (zx - minX) * scale).toFixed(1)},${(offY + (zy - minY) * scale).toFixed(1)}`)
          .join(" ");
        const isBackZ = String(zn.layer || "").startsWith("B.");
        const fillZ = isBackZ ? "rgba(59, 130, 246, 0.12)" : "rgba(220, 38, 38, 0.10)";
        const strokeZ = isBackZ ? "rgba(59, 130, 246, 0.35)" : "rgba(239, 68, 68, 0.32)";
        const netAttr = zn.net ? `data-net="${escapeHtml(zn.net)}" data-voltage="${zn.voltage ?? ""}"` : "";
        zoneParts.push(`<polygon class="pcb-zone" ${netAttr} points="${ptsAttr}" fill="${fillZ}" stroke="${strokeZ}" stroke-width="0.9" />`);
      }
      if (zoneParts.length) parts.push(`<g class="pcb-zones-layer">${zoneParts.join("")}</g>`);
    }

    // Render actual routed copper tracks (F.Cu red / B.Cu blue) & vias when Wires / Traces toggle is on
    if (state.showWires && Array.isArray(pcbGeo.tracks) && pcbGeo.tracks.length) {
      const trackParts = [];
      for (const tr of pcbGeo.tracks) {
        if (!layerMatches(tr.layer)) continue;
        const x1 = offX + (Number(tr.x1) - minX) * scale;
        const y1 = offY + (Number(tr.y1) - minY) * scale;
        const x2 = offX + (Number(tr.x2) - minX) * scale;
        const y2 = offY + (Number(tr.y2) - minY) * scale;
        const tw = Math.max(1.2, Number(tr.width || 0.25) * scale);
        const isBackT = String(tr.layer || "").startsWith("B.");
        const tColor = isBackT ? "#3b82f6" : "#dc2626";
        const netAttr = tr.net ? `data-net="${escapeHtml(tr.net)}" data-voltage="${tr.voltage ?? ""}"` : "";
        trackParts.push(`<line class="pcb-trace" ${netAttr} x1="${x1.toFixed(1)}" y1="${y1.toFixed(1)}" x2="${x2.toFixed(1)}" y2="${y2.toFixed(1)}" stroke="${tColor}" stroke-width="${tw.toFixed(2)}" stroke-linecap="round" opacity="0.78" />`);
        trackParts.push(`<line class="pcb-trace-hit" ${netAttr} x1="${x1.toFixed(1)}" y1="${y1.toFixed(1)}" x2="${x2.toFixed(1)}" y2="${y2.toFixed(1)}" stroke-width="${Math.max(8, tw + 4).toFixed(1)}" />`);
      }
      for (const via of pcbGeo.vias || []) {
        const vx = offX + (Number(via.x) - minX) * scale;
        const vy = offY + (Number(via.y) - minY) * scale;
        const vr = Math.max(2.2, (Number(via.size || 0.6) * scale) / 2);
        const dr = Math.max(0.9, (Number(via.drill || 0.3) * scale) / 2);
        const netAttr = via.net ? `data-net="${escapeHtml(via.net)}" data-voltage="${via.voltage ?? ""}"` : "";
        trackParts.push(`<circle class="pcb-via" ${netAttr} cx="${vx.toFixed(1)}" cy="${vy.toFixed(1)}" r="${vr.toFixed(1)}" fill="#d97706" stroke="#fbbf24" stroke-width="0.7" />`);
        trackParts.push(`<circle cx="${vx.toFixed(1)}" cy="${vy.toFixed(1)}" r="${dr.toFixed(1)}" fill="#0d1117" pointer-events="none" />`);
      }
      parts.push(`<g class="pcb-traces-layer">${trackParts.join("")}</g>`);
    }

    // Render global-coordinate footprint pads (gold/copper rectangles/circles)
    if (Array.isArray(pcbGeo.pads) && pcbGeo.pads.length) {
      const padParts = [];
      for (const pad of pcbGeo.pads) {
        if (!layerMatches(pad.layer) && !(pad.layers || []).includes("*.Cu")) continue;
        const px = offX + (Number(pad.x_mm) - minX) * scale;
        const py = offY + (Number(pad.y_mm) - minY) * scale;
        const pw = Math.max(2.5, Number(pad.width_mm || 0.6) * scale);
        const ph = Math.max(2.5, Number(pad.height_mm || 0.6) * scale);
        const prot = Number(pad.rotation_deg || 0);
        const netAttr = pad.net ? `data-net="${escapeHtml(pad.net)}" data-voltage="${pad.voltage ?? ""}"` : "";
        if (pad.shape === "circle") {
          padParts.push(`<circle class="pcb-pad" ${netAttr} cx="${px.toFixed(1)}" cy="${py.toFixed(1)}" r="${(pw / 2).toFixed(1)}" fill="#d97706" opacity="0.88" />`);
        } else {
          padParts.push(`<rect class="pcb-pad" ${netAttr} x="${(-pw / 2).toFixed(1)}" y="${(-ph / 2).toFixed(1)}" width="${pw.toFixed(1)}" height="${ph.toFixed(1)}" rx="0.8" transform="translate(${px.toFixed(1)}, ${py.toFixed(1)}) rotate(${(-prot).toFixed(1)})" fill="#d97706" opacity="0.88" />`);
        }
      }
      if (padParts.length) parts.push(`<g class="pcb-pads-layer">${padParts.join("")}</g>`);
    }

    const sortedComps = [...(pcb.components || [])].filter((c) => {
      const layer = c.layer || "F.Cu";
      return layerFilter === "ALL" || layer === layerFilter;
    });
    // Draw B.Cu first so F.Cu topside footprints render cleanly above bottom-side parts
    sortedComps.sort((a, b) => {
      const la = (a.layer || "F.Cu").startsWith("B.") ? 0 : 1;
      const lb = (b.layer || "F.Cu").startsWith("B.") ? 0 : 1;
      return la - lb;
    });

    const pcbBadgeItems = [];
    const pcbGlows = [];
    for (const comp of sortedComps) {
      const row = thermalByRef[comp.reference] || {};
      const tj = Number(row.estimated_temp_c ?? 25);
      const thermalColor = tempToThermalColor(tj);
      const isBack = String(comp.layer || "F.Cu").startsWith("B.");
      const statusColor =
        row.status === "FAIL" ? "#ef4444" : row.status === "WARN" ? "#f59e0b" : thermalColor;
      const isSelected = state.selectedRef === comp.reference;

      const cx = offX + (Number(comp.x_mm) - minX) * scale;
      const cy = offY + (Number(comp.y_mm) - minY) * scale;
      state.nodeCenterMap[comp.reference] = { x: cx, y: cy };

      const wPx = Math.max(14, Number(comp.width_mm || 2.2) * scale);
      const hPx = Math.max(11, Number(comp.height_mm || 1.6) * scale);
      const rot = Number(comp.rotation_deg || 0);
      const pourArea = Number(comp.copper_pour_area_mm2 || 0);

      const minDim = Math.min(wPx, hPx);
      const maxDim = Math.max(wPx, hPx);
      const fontSize = Math.max(6.5, Math.min(11, minDim * 0.44, maxDim * 0.25));
      const glowRadius = Math.max(maxDim * 0.72, pourArea >= 50 ? 28 : 18);

      if (state.showThermalGlow) {
        pcbGlows.push(`<circle cx="${cx.toFixed(1)}" cy="${cy.toFixed(1)}" r="${glowRadius.toFixed(1)}" fill="${thermalColor}" opacity="${row.status === "FAIL" ? "0.28" : "0.18"}" />`);
      }
      const pourRing = pourArea >= 50
        ? `<rect x="${(-wPx / 2 - 4).toFixed(1)}" y="${(-hPx / 2 - 4).toFixed(1)}" width="${(wPx + 8).toFixed(1)}" height="${(hPx + 8).toFixed(1)}" rx="3" fill="rgba(217, 119, 6, 0.12)" stroke="#d97706" stroke-width="1" stroke-dasharray="3 2" />`
        : "";
      const hitPad = 6;

      parts.push(`
        <g class="sch-node${isSelected ? " is-selected" : ""}" data-ref="${escapeHtml(comp.reference)}" transform="translate(${cx.toFixed(1)}, ${cy.toFixed(1)})" opacity="${isBack && layerFilter === "ALL" ? "0.75" : "1"}">
          <g transform="rotate(${(-rot).toFixed(1)})">
            ${pourRing}
            <rect class="node-hit" x="${(-wPx / 2 - hitPad).toFixed(1)}" y="${(-hPx / 2 - hitPad).toFixed(1)}" width="${(wPx + hitPad * 2).toFixed(1)}" height="${(hPx + hitPad * 2).toFixed(1)}" rx="3" />
            <rect x="${(-wPx / 2).toFixed(1)}" y="${(-hPx / 2).toFixed(1)}" width="${wPx.toFixed(1)}" height="${hPx.toFixed(1)}" rx="2" fill="rgba(13, 17, 23, 0.65)" stroke="${statusColor}" stroke-width="${row.status === "FAIL" ? "2" : "1.3"}" stroke-dasharray="${isBack ? "3 2" : ""}" />
          </g>
          <text x="0" y="3" text-anchor="middle" fill="#f1f5f9" font-size="${fontSize.toFixed(1)}" font-weight="700" class="mono">${escapeHtml(comp.reference)}</text>
        </g>
      `);

      pcbBadgeItems.push({
        cx,
        cy,
        bbox: { x1: cx - wPx / 2, y1: cy - hPx / 2, x2: cx + wPx / 2, y2: cy + hPx / 2 },
        row: row.reference ? row : { reference: comp.reference, power_w: 0, estimated_temp_c: 25 },
      });
    }

    if (pcbGlows.length) {
      parts.splice(1, 0, `<g class="pcb-glow-layer">${pcbGlows.join("")}</g>`);
    }
    parts.push(`<g class="pcb-thermal-pills-layer">${placeThermalCalloutPills(pcbBadgeItems, [])}</g>`);
    parts.push('<g id="locator-beacon-layer"></g>');
    svg.innerHTML = parts.join("");
    applySvgViewBox();
    updateLocatorBeacon();
  }

  function updateProbeHud(ref) {
    const hud = $("probe-readout");
    if (!hud || !state.report) return;
    if (!ref) {
      hud.textContent = "Hover or click any schematic component to probe dissipation, Tj, and open What-If Inspector.";
      return;
    }
    const row = (state.report.thermal_table || []).find((r) => r.reference === ref);
    if (!row) return;
    const capProbe = row.capacitance_display ? ` | Cap: <strong>${escapeHtml(row.capacitance_display)}</strong>` : "";
    const vProbe = (row.applied_voltage_v !== null && row.applied_voltage_v !== undefined && row.voltage_rating_v)
      ? ` | V: <strong>${fmtNum(row.applied_voltage_v, 2)}V / ${fmtNum(row.voltage_rating_v, 1)}V</strong>`
      : "";
    hud.innerHTML =
      `<strong>${escapeHtml(row.reference)}</strong> (${escapeHtml(row.value)}) ` +
      `${capProbe}${vProbe} ` +
      `| Pkg: <strong>${escapeHtml(row.package)}</strong> ` +
      `| P_diss: <strong>${escapeHtml(row.power_display || fmtPowerAuto(row.power_w))}</strong> (${fmtNum(row.power_w, 6)} W) ` +
      `| θ_JA: <strong>${fmtNum(row.rth_ja_c_per_w, 1)} °C/W</strong> ` +
      `| Tj: <strong style="color:${tempToThermalColor(row.estimated_temp_c)}">${fmtNum(row.estimated_temp_c, 2)} °C</strong> ` +
      `(ΔT +${fmtNum(row.delta_t_c, 2)} °C)`;
  }

  // =========================================================================
  // 8. Component Thermal Matrix Table
  // =========================================================================
  function getFilteredSortedRows() {
    if (!state.report) return [];
    const rows = [...(state.report.thermal_table || [])];
    const q = state.searchQuery.trim().toLowerCase();

    const filtered = rows.filter((r) => {
      if (state.statusFilter !== "ALL" && r.status !== state.statusFilter) {
        return false;
      }
      if (!q) return true;
      const hay = `${r.reference} ${r.value} ${r.package} ${r.category}`.toLowerCase();
      return hay.includes(q);
    });

    const key = state.sortKey;
    const dir = state.sortDir === "asc" ? 1 : -1;
    const statusRank = { FAIL: 3, WARN: 2, PASS: 1 };

    filtered.sort((a, b) => {
      let va = a[key];
      let vb = b[key];
      if (key === "status") {
        va = statusRank[va] || 0;
        vb = statusRank[vb] || 0;
      }
      if (typeof va === "number" && typeof vb === "number") {
        return (va - vb) * dir;
      }
      return String(va ?? "").localeCompare(String(vb ?? ""), undefined, { numeric: true }) * dir;
    });

    return filtered;
  }

  function updateSortHeaders() {
    const headers = document.querySelectorAll("#thermal-table thead th[data-sort]");
    headers.forEach((th) => {
      const ind = th.querySelector(".sort-ind");
      const key = th.getAttribute("data-sort");
      if (key === state.sortKey) {
        th.setAttribute("aria-sort", state.sortDir === "asc" ? "ascending" : "descending");
        if (ind) ind.textContent = state.sortDir === "asc" ? "▲" : "▼";
      } else {
        th.removeAttribute("aria-sort");
        if (ind) ind.textContent = "";
      }
    });
  }

  function buildPackageOptionsHtml(currentPkg, origPkg, includeRatings) {
    const knownPkgs = Object.keys(state.packageRatings);
    const seen = new Set();
    const opts = [];

    if (origPkg && !state.packageRatings[origPkg]) {
      seen.add(origPkg);
      opts.push(
        `<option value="${escapeHtml(origPkg)}"${currentPkg === origPkg ? " selected" : ""}>${escapeHtml(origPkg)} (Original)</option>`
      );
    }

    for (const pkg of knownPkgs) {
      seen.add(pkg);
      const spec = state.packageRatings[pkg];
      const isOrig = pkg === origPkg;
      const label = includeRatings
        ? `${pkg} — ${fmtNum(spec.rated_power_w, 2)}W | ${fmtNum(spec.rth_ja_c_per_w, 0)}°C/W${isOrig ? " (Original)" : ""}`
        : `${pkg}${isOrig ? " (orig)" : ""}`;
      opts.push(
        `<option value="${escapeHtml(pkg)}"${currentPkg === pkg ? " selected" : ""}>${escapeHtml(label)}</option>`
      );
    }

    if (currentPkg && !seen.has(currentPkg)) {
      opts.unshift(
        `<option value="${escapeHtml(currentPkg)}" selected>${escapeHtml(currentPkg)}</option>`
      );
    }

    return opts.join("");
  }

  function renderThermalTable() {
    const tbody = $("thermal-tbody");
    if (!tbody) return;
    updateSortHeaders();

    const rows = getFilteredSortedRows();
    if (!rows.length) {
      tbody.innerHTML = `<tr><td colspan="9" style="text-align:center;color:var(--text-muted);padding:24px;">No components match the current filter.</td></tr>`;
      return;
    }

    tbody.innerHTML = rows
      .map((row) => {
        const utilPct = Number(row.power_utilization_pct || 0);
        const barWidth = Math.max(0, Math.min(100, utilPct));
        const fillClass =
          row.status === "FAIL" ? "fail" : row.status === "WARN" ? "warn" : "pass";
        const isModified = Boolean(row._modified);
        const rowClasses = [
          state.selectedRef === row.reference ? "row-selected" : "",
          isModified ? "row-modified" : "",
        ]
          .filter(Boolean)
          .join(" ");
        const modifiedBadge = isModified ? `<span class="modified-pill">MOD</span>` : "";
        const pkgOptions = buildPackageOptionsHtml(row.package, row._origPackage || row.package, false);
        const tjColor = tempToThermalColor(row.estimated_temp_c);

        const pDisplay = row.power_display || fmtPowerAuto(row.power_w);
        const capMetaParts = [];
        if (row.capacitance_display) {
          capMetaParts.push(`<span class="cap-meta-chip mono">${escapeHtml(row.capacitance_display)}</span>`);
        }
        if (row.voltage_rating_v !== null && row.voltage_rating_v !== undefined) {
          const vRat = Number(row.voltage_rating_v);
          const hasVApp = row.applied_voltage_v !== null && row.applied_voltage_v !== undefined;
          const vPct = row.voltage_utilization_pct;
          const vCls = vPct >= 100 ? "is-fail" : vPct >= 75 ? "is-warn" : "";
          const vTxt = hasVApp ? `${fmtNum(row.applied_voltage_v, 1)}/${fmtNum(vRat, 1)}V` : `${fmtNum(vRat, 1)}V`;
          capMetaParts.push(`<span class="cap-meta-chip ${vCls} mono" title="Voltage Margin (V_applied / V_rated)">${escapeHtml(vTxt)}</span>`);
        }
        const capMetaHtml = capMetaParts.length ? `<div class="cap-meta-row">${capMetaParts.join("")}</div>` : "";

        return `
          <tr class="${rowClasses}" data-ref="${escapeHtml(row.reference)}" tabindex="0">
            <td class="mono">
              <strong>${escapeHtml(row.reference)}</strong>${modifiedBadge}<button type="button" class="btn-locate" data-locate-ref="${escapeHtml(row.reference)}" title="Locate ${escapeHtml(row.reference)} on PCB/Schematic Canvas">⊕</button>
            </td>
            <td><div>${escapeHtml(row.value)}</div>${capMetaHtml}</td>
            <td>
              <select class="pkg-select mono${isModified ? " is-modified" : ""}" data-pkg-ref="${escapeHtml(row.reference)}" aria-label="Package for ${escapeHtml(row.reference)}">
                ${pkgOptions}
              </select>
            </td>
            <td class="num mono" title="${fmtNum(row.power_w, 6)} W">${escapeHtml(pDisplay)}</td>
            <td class="num mono">${fmtNum(row.optimum_limit_w, 4)}</td>
            <td class="num mono">${fmtNum(row.rated_power_w, 4)}</td>
            <td>
              <div class="util-cell">
                <div class="util-track">
                  <div class="util-fill ${fillClass}" style="width: ${barWidth.toFixed(1)}%"></div>
                </div>
                <span class="util-pct mono">${fmtNum(utilPct, 2)}%</span>
              </div>
            </td>
            <td class="num mono" title="ΔT = +${fmtNum(row.delta_t_c, 2)} °C">
              <span class="tj-cell">
                <span class="tj-swatch" style="background:${tjColor}"></span>
                <span style="color:${tjColor};font-weight:700">${fmtNum(row.estimated_temp_c, 2)}</span>
              </span>
            </td>
            <td><span class="status-pill status-${escapeHtml(row.status)}">${statusDisplayLabel(row.status)}</span></td>
          </tr>
        `;
      })
      .join("");
  }

  // =========================================================================
  // 9. Power & Thermal Horizontal Bar Charts
  // =========================================================================
  function renderCharts(report) {
    const pwrEl = $("chart-power");
    const tmpEl = $("chart-temp");
    if (!pwrEl || !tmpEl) return;

    const rows = [...(report.thermal_table || [])].sort(
      (a, b) => Number(b.power_utilization_pct || 0) - Number(a.power_utilization_pct || 0)
    );
    const tamb = Number(report.settings?.ambient_temp_c ?? 25.0);
    $("chart-temp-legend").textContent = `T_amb = ${fmtNum(tamb, 1)} °C`;

    if (!rows.length) {
      pwrEl.innerHTML = '<div style="color:var(--text-muted);padding:12px;">No active components.</div>';
      tmpEl.innerHTML = pwrEl.innerHTML;
      return;
    }

    // Power Utilization vs 60% Optimum Limit (normalized to Rated Max = 100%, clamped bar at 120% scale)
    pwrEl.innerHTML = rows
      .map((r) => {
        const pdiss = Number(r.power_w || 0);
        const rated = Math.max(Number(r.rated_power_w || 0.001), 0.0001);
        const opt = Number(r.optimum_limit_w || rated * 0.6);
        const maxScale = Math.max(rated * 1.15, pdiss * 1.05);
        const barPct = Math.max(1, Math.min(100, (pdiss / maxScale) * 100));
        const optPct = Math.max(0, Math.min(100, (opt / maxScale) * 100));
        const ratedPct = Math.max(0, Math.min(100, (rated / maxScale) * 100));
        const color =
          r.status === "FAIL" ? "var(--fail-fg)" : r.status === "WARN" ? "var(--warn-fg)" : "var(--pass-fg)";

        return `
          <div class="bar-row${state.selectedRef === r.reference ? " is-selected" : ""}" data-ref="${escapeHtml(r.reference)}" title="${escapeHtml(r.reference)}: ${fmtNum(pdiss, 6)} W vs ${fmtNum(opt, 4)} W (60% Opt)">
            <span class="bar-ref mono">${escapeHtml(r.reference)}</span>
            <div class="bar-track">
              <div class="bar-fill" style="width:${barPct.toFixed(1)}%;background:${color};"></div>
              <div class="bar-marker marker-opt" style="left:${optPct.toFixed(1)}%;" title="60% Optimum Limit (${fmtNum(opt, 3)} W)"></div>
              <div class="bar-marker marker-max" style="left:${ratedPct.toFixed(1)}%;" title="100% Max Rating (${fmtNum(rated, 3)} W)"></div>
            </div>
            <span class="bar-val mono">${escapeHtml(fmtPowerAuto(pdiss))} / ${fmtNum(opt, 3)} W</span>
          </div>
        `;
      })
      .join("");

    // Estimated Tj vs Max Junction Temp
    const maxAxisTemp = Math.max(
      175,
      ...rows.map((r) => Math.max(Number(r.estimated_temp_c || 0), Number(r.max_allowed_temp_c || 150)) * 1.08)
    );

    tmpEl.innerHTML = rows
      .map((r) => {
        const tj = Number(r.estimated_temp_c || 25);
        const tmax = Number(r.max_allowed_temp_c || 150);
        const barPct = Math.max(2, Math.min(100, (tj / maxAxisTemp) * 100));
        const tmaxPct = Math.max(0, Math.min(100, (tmax / maxAxisTemp) * 100));
        const color = tempToThermalColor(tj);

        return `
          <div class="bar-row${state.selectedRef === r.reference ? " is-selected" : ""}" data-ref="${escapeHtml(r.reference)}" title="${escapeHtml(r.reference)}: Tj ${fmtNum(tj, 1)} °C vs Max ${fmtNum(tmax, 0)} °C">
            <span class="bar-ref mono">${escapeHtml(r.reference)}</span>
            <div class="bar-track">
              <div class="bar-fill" style="width:${barPct.toFixed(1)}%;background:${color};"></div>
              <div class="bar-marker marker-max" style="left:${tmaxPct.toFixed(1)}%;" title="T_J,max (${fmtNum(tmax, 0)} °C)"></div>
            </div>
            <span class="bar-val mono" style="color:${color}">${fmtNum(tj, 1)} / ${fmtNum(tmax, 0)} °C</span>
          </div>
        `;
      })
      .join("");
  }

  // =========================================================================
  // 10. Redesign Advisories, DFM Checks & SPICE Console
  // =========================================================================
  function renderAdvisoriesAndFab(report) {
    const container = $("advisories-list");
    const fabContainer = $("fab-checks-list");
    if (!container) return;

    const flagged = (report.thermal_table || []).filter(
      (r) => r.status === "FAIL" || r.status === "WARN"
    );
    $("adv-flagged-label").textContent = `${flagged.length} Flagged`;

    if (!flagged.length) {
      container.innerHTML = `
        <div class="empty-advisories">
          All ${report.summary?.active_bom_components || 0} active BOM components operate below the 60% power derating limit and within safe junction temperatures.
        </div>
      `;
    } else {
      container.innerHTML = flagged
        .map((item) => {
          const label = statusDisplayLabel(item.status);
          const utilPct = Number(item.power_utilization_pct || 0);
          const tj = Number(item.estimated_temp_c || 0);
          const tmax = Number(item.max_allowed_temp_c || 150);
          const rootCauseParts = [];
          if (utilPct >= 95) {
            rootCauseParts.push(`Dissipates ${fmtNum(item.power_w, 4)} W against ${fmtNum(item.rated_power_w, 4)} W max rating (${fmtNum(utilPct, 1)}%).`);
          } else if (utilPct >= 60) {
            rootCauseParts.push(`Exceeds 60% optimum derating (${fmtNum(item.optimum_limit_w, 4)} W) at ${fmtNum(item.power_w, 4)} W (${fmtNum(utilPct, 1)}%).`);
          }
          if (tj > tmax) {
            rootCauseParts.push(`Estimated Tj ${fmtNum(tj, 1)} °C exceeds T_J,max ${fmtNum(tmax, 1)} °C (ΔT = +${fmtNum(item.delta_t_c, 1)} °C).`);
          } else if (item.thermal_margin_c < 15) {
            rootCauseParts.push(`Low thermal margin (${fmtNum(item.thermal_margin_c, 1)} °C).`);
          }

          return `
            <article class="advisory-card adv-${escapeHtml(item.status)}" data-ref="${escapeHtml(item.reference)}">
              <div class="advisory-head">
                <div>
                  <span class="advisory-title mono">${escapeHtml(item.reference)} — ${escapeHtml(item.value)}</span>
                  <span class="advisory-meta"> • ${escapeHtml(item.package)} • ${escapeHtml(item.category)}</span>
                </div>
                <span class="status-pill status-${escapeHtml(item.status)}">${label}</span>
              </div>
              <div class="advisory-body">
                <div>${escapeHtml(rootCauseParts.join(" "))}</div>
                <div class="advisory-fix-box">
                  <span>${escapeHtml(item.recommendation)}</span>
                  <div class="advisory-actions">
                    <button type="button" class="btn btn-sec btn-xs" data-locate-ref="${escapeHtml(item.reference)}">Locate</button>
                    <button type="button" class="btn btn-sec btn-xs" data-inspect-ref="${escapeHtml(item.reference)}">Inspect</button>
                  </div>
                </div>
              </div>
            </article>
          `;
        })
        .join("");
    }

    if (fabContainer) {
      const checks = report.fab_checks || [];
      $("fab-checks-label").textContent = `${checks.length} Checks`;
      fabContainer.innerHTML = checks
        .map(
          (chk) => `
          <div class="fab-check-row">
            <div class="fab-check-top">
              <span class="fab-check-title"><span class="mono" style="color:var(--accent-blue);margin-right:6px;">${escapeHtml(chk.check_id)}</span>${escapeHtml(chk.title)}</span>
              <span class="status-pill status-${escapeHtml(chk.status)}">${escapeHtml(chk.status)}</span>
            </div>
            <div class="fab-check-detail">${escapeHtml(chk.detail)}</div>
          </div>
        `
        )
        .join("");
    }
  }

  function renderLogs(report) {
    const logs = report.logs || {};
    const sch = report.schematic || {};
    const execLog = (logs.execution_log || "").trim();
    const netlist = (logs.netlist || "").trim();

    $("log-header-title").textContent = `${report.input_filename || sch.title || "schematic"} — SPICE Netlist & Solver Logs`;

    const sections = [];
    if (execLog) {
      sections.push("=== SIMULATOR & PARSER EXECUTION LOG ===", execLog);
    }
    if (netlist) {
      sections.push("", "=== GENERATED SPICE NETLIST / COMPONENT EXTRACT ===", netlist);
    }
    const overrideEntries = Object.entries(state.overrides);
    if (overrideEntries.length) {
      sections.push(
        "",
        "=== ACTIVE WHAT-IF PACKAGE OVERRIDES ===",
        ...overrideEntries.map(([ref, pkg]) => `${ref} -> ${pkg}`)
      );
    }
    $("log-viewer").textContent = sections.join("\n") || "No execution log or netlist output available.";
  }

  // =========================================================================
  // 11. Download .xlsx Export
  // =========================================================================
  async function handleDownload() {
    if (!state.report) return;
    const overrideEntries = Object.keys(state.overrides);
    if (!overrideEntries.length && state.report.download_url) {
      window.location.href = state.report.download_url;
      return;
    }

    const dlBtn = $("download-btn");
    const origText = dlBtn ? dlBtn.textContent : "Download .xlsx";
    try {
      if (dlBtn) {
        dlBtn.disabled = true;
        dlBtn.textContent = "Exporting...";
      }
      const resp = await fetch("/api/export-modified", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          report_id: state.report.report_id,
          package_overrides: state.overrides,
          rail_overrides: state.railOverrides,
          component_overrides: state.componentOverrides,
          ambient_temp: state.report.settings?.ambient_temp_c,
        }),
      });
      if (!resp.ok) {
        const errData = await resp.json().catch(() => ({}));
        throw new Error(errData.detail || `Export failed (HTTP ${resp.status})`);
      }

      const blob = await resp.blob();
      const cd = resp.headers.get("Content-Disposition") || "";
      const match = cd.match(/filename="?([^"]+)"?/i);
      const baseStem = (state.report.input_filename || "schematic").replace(/\.[^.]+$/, "");
      const filename = match ? match[1] : `${baseStem}_modified_thermal_fab_report.xlsx`;

      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
    } catch (err) {
      showError(err.message || "Failed to export modified .xlsx report.");
    } finally {
      if (dlBtn) {
        dlBtn.disabled = false;
        dlBtn.textContent = origText;
      }
    }
  }

  // =========================================================================
  // 12. Tab Switching & Event Wiring
  // =========================================================================
  function switchTab(tabName) {
    state.activeTab = tabName;
    document.querySelectorAll(".eda-tab").forEach((b) => {
      const active = b.getAttribute("data-tab") === tabName;
      b.classList.toggle("active", active);
      b.setAttribute("aria-selected", active ? "true" : "false");
    });
    document.querySelectorAll(".tab-panel").forEach((panel) => {
      const isMatch = panel.id === `panel-${tabName}`;
      panel.classList.toggle("active", isMatch);
      panel.hidden = !isMatch;
    });
  }

  function init() {
    loadPackageRatings();
    loadToolStatus();
    loadSamples();
    loadRecentUploads();

    $("error-dismiss").addEventListener("click", clearError);

    // Upload PCB / Schematic button, Sidebar upload button & Dropzone
    const fileInput = $("file-input");
    const openFileBtn = $("open-file-btn");
    const sidebarUploadBtn = $("sidebar-upload-btn");
    const dropzone = $("dropzone");
    const centerPane = $("center-pane");

    openFileBtn.addEventListener("click", () => fileInput.click());
    if (sidebarUploadBtn) {
      sidebarUploadBtn.addEventListener("click", () => fileInput.click());
    }
    dropzone.addEventListener("click", (e) => {
      if (e.target.closest("[data-quick-sample]")) return;
      fileInput.click();
    });
    dropzone.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        fileInput.click();
      }
    });

    fileInput.addEventListener("change", () => {
      if (fileInput.files && fileInput.files.length) {
        setSelectedUpload(fileInput.files);
        runUploadAnalysis(true);
      }
    });

    centerPane.addEventListener("dragover", (e) => {
      e.preventDefault();
      dropzone.classList.add("drag-over");
    });
    centerPane.addEventListener("dragleave", () => {
      dropzone.classList.remove("drag-over");
    });
    centerPane.addEventListener("drop", (e) => {
      e.preventDefault();
      dropzone.classList.remove("drag-over");
      if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {
        setSelectedUpload(e.dataTransfer.files);
        runUploadAnalysis(true);
      }
    });

    // Recent Uploaded Boards list click -> switch without re-uploading
    $("recent-uploads-list").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-upload-session]");
      if (btn) {
        switchToUploadSession(btn.getAttribute("data-upload-session"));
      }
    });

    // Unrecognized IC Quick-Override Banner actions
    $("unrec-apply-btn").addEventListener("click", () => {
      document.querySelectorAll("input[data-unrec-ref]").forEach((inp) => {
        const ref = inp.getAttribute("data-unrec-ref");
        const val = parseFloat(inp.value);
        if (ref && Number.isFinite(val)) {
          state.componentOverrides[ref] = val;
        }
      });
      rerunCurrentAudit(true);
    });
    $("unrec-dismiss-btn").addEventListener("click", () => {
      $("unrecognized-ic-banner").hidden = true;
    });

    // Schematic View vs PCB Layout View & Layer Filter toggles
    const setCanvasView = (mode) => {
      state.canvasView = mode;
      state.zoom = 1.0;
      state.panX = 0;
      state.panY = 0;
      $("view-mode-schematic").classList.toggle("active", mode === "schematic");
      $("view-mode-pcb").classList.toggle("active", mode === "pcb");
      if (state.report) renderCanvasView(state.report);
    };
    $("view-mode-schematic").addEventListener("click", () => setCanvasView("schematic"));
    $("view-mode-pcb").addEventListener("click", () => {
      if (!$("view-mode-pcb").disabled) setCanvasView("pcb");
    });
    $("pcb-layer-switch")?.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-layer]");
      if (!btn) return;
      state.pcbLayerFilter = btn.getAttribute("data-layer") || "ALL";
      document.querySelectorAll("#pcb-layer-switch [data-layer]").forEach((b) => {
        b.classList.toggle("active", b === btn);
      });
      if (state.report) renderCanvasView(state.report);
    });

    // Quick-launch sample buttons on empty workspace
    $("quick-samples").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-quick-sample]");
      if (!btn) return;
      e.stopPropagation();
      const name = btn.getAttribute("data-quick-sample");
      setSelectedSample(name);
      runSampleAnalysis(name);
    });

    // Sample dropdown -> one-click analysis
    $("sample-select").addEventListener("change", (e) => {
      const sampleName = e.target.value;
      if (!sampleName) return;
      setSelectedSample(sampleName);
      runSampleAnalysis(sampleName);
    });

    // Ambient temperature input & left-pane quick presets
    const ambientInput = $("ambient-input");
    const presetButtons = document.querySelectorAll(".preset-btn");

    function syncPresetButtons(val) {
      presetButtons.forEach((btn) => {
        const t = parseFloat(btn.getAttribute("data-temp"));
        btn.classList.toggle("active", Math.abs(t - val) < 0.01);
      });
      $("sidebar-tamb-readout").textContent = `${fmtNum(val, 1)} °C`;
    }

    presetButtons.forEach((btn) => {
      btn.addEventListener("click", () => {
        const t = btn.getAttribute("data-temp");
        ambientInput.value = t;
        syncPresetButtons(parseFloat(t));
        if (state.selectedFiles.length || state.selectedSample || state.sessionId || state.baseReport) {
          rerunCurrentAudit();
        }
      });
    });

    ambientInput.addEventListener("input", () => {
      const val = parseFloat(ambientInput.value);
      if (Number.isFinite(val)) syncPresetButtons(val);
    });

    // Run & Download buttons
    $("run-btn").addEventListener("click", () => rerunCurrentAudit(true));
    $("download-btn").addEventListener("click", handleDownload);
    $("download-asc-btn").addEventListener("click", () => {
      if (!state.report) return;
      const ascUrl = state.report.download_asc_url || `/api/download-asc/${state.report.report_id}`;
      window.location.href = ascUrl;
    });
    $("apply-rails-btn").addEventListener("click", () => rerunCurrentAudit(true));
    $("rails-editor-list").addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        rerunCurrentAudit(true);
      }
    });
    $("reset-overrides-btn").addEventListener("click", resetAllOverrides);

    // Inspector toggle & close
    $("inspector-toggle-btn").addEventListener("click", () => {
      if (state.inspectorOpen) {
        closeInspector();
      } else {
        if (!state.selectedRef && state.report?.thermal_table?.length) {
          const sorted = [...state.report.thermal_table].sort(
            (a, b) => Number(b.estimated_temp_c) - Number(a.estimated_temp_c)
          );
          openInspectorForRef(sorted[0].reference);
        } else {
          setInspectorOpen(true);
          if (state.selectedRef) renderInspector(state.selectedRef);
          else renderInspectorEmpty();
        }
      }
    });
    $("drawer-close").addEventListener("click", closeInspector);
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && state.inspectorOpen) {
        closeInspector();
      }
    });

    // Left pipeline tree click -> navigate to tab
    $("pipeline-tree").addEventListener("click", (e) => {
      const stepBtn = e.target.closest(".pipeline-step[data-target-tab]");
      if (!stepBtn || !state.report) return;
      switchTab(stepBtn.getAttribute("data-target-tab"));
    });

    // EDA Center Tabs
    document.querySelectorAll(".eda-tab").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.getAttribute("data-tab")));
    });

    // SVG Viewport hover probe, live mm/mil cursor readout, wheel zoom & drag-to-pan
    const viewport = $("ltspice-viewport");
    const svg = $("schematic-svg");
    const coordsEl = $("probe-coords");
    let panDrag = null;
    let suppressNextClick = false;

    const clientToSvgPoint = (clientX, clientY) => {
      const ctm = svg.getScreenCTM();
      if (!ctm) return null;
      const pt = svg.createSVGPoint();
      pt.x = clientX;
      pt.y = clientY;
      return pt.matrixTransform(ctm.inverse());
    };

    svg.addEventListener("mousemove", (e) => {
      const node = e.target.closest(".sch-node[data-ref], .thermal-pill-group[data-ref]");
      const netEl = e.target.closest("[data-net]");
      if (node) {
        if (state.hoveredNet) {
          state.hoveredNet = null;
          applyHoveredNetHighlight(null);
        }
        updateProbeHud(node.getAttribute("data-ref"));
      } else if (netEl) {
        const netName = netEl.getAttribute("data-net");
        const vStr = netEl.getAttribute("data-voltage");
        if (state.hoveredNet !== netName) {
          state.hoveredNet = netName;
          applyHoveredNetHighlight(netName);
        }
        updateNetProbeHud(netName, vStr);
      } else if (state.hoveredNet) {
        state.hoveredNet = null;
        applyHoveredNetHighlight(null);
        updateProbeHud(state.selectedRef);
      }
      if (coordsEl && state.pcbCoordMap) {
        const sp = clientToSvgPoint(e.clientX, e.clientY);
        if (sp) {
          const m = state.pcbCoordMap;
          const xMm = m.minX + (sp.x - m.offX) / m.scale;
          const yMm = m.minY + (sp.y - m.offY) / m.scale;
          const xMil = xMm * 39.3701;
          const yMil = yMm * 39.3701;
          coordsEl.textContent = `X: ${fmtNum(xMm, 1)} mm (${Math.round(xMil)} mil) | Y: ${fmtNum(yMm, 1)} mm (${Math.round(yMil)} mil)`;
        }
      } else if (coordsEl) {
        coordsEl.textContent = "X: — mm | Y: — mm";
      }
    });
    svg.addEventListener("mouseleave", () => {
      if (state.hoveredNet) {
        state.hoveredNet = null;
        applyHoveredNetHighlight(null);
      }
      updateProbeHud(state.selectedRef);
      if (coordsEl) coordsEl.textContent = "X: — mm | Y: — mm";
    });
    svg.addEventListener("click", (e) => {
      if (suppressNextClick) {
        suppressNextClick = false;
        return;
      }
      const node = e.target.closest(".sch-node[data-ref], .thermal-pill-group[data-ref]");
      if (node) {
        const ref = node.getAttribute("data-ref");
        updateProbeHud(ref);
        openInspectorForRef(ref);
      }
    });

    if (viewport) {
      viewport.addEventListener(
        "wheel",
        (e) => {
          if (!state.report) return;
          e.preventDefault();
          const factor = e.deltaY < 0 ? 1.15 : 1 / 1.15;
          const nextZoom = Math.max(0.4, Math.min(8.0, (state.zoom || 1.0) * factor));
          const beforePt = clientToSvgPoint(e.clientX, e.clientY);
          state.zoom = Math.round(nextZoom * 1000) / 1000;
          applySvgViewBox();
          const afterPt = clientToSvgPoint(e.clientX, e.clientY);
          if (beforePt && afterPt) {
            state.panX += beforePt.x - afterPt.x;
            state.panY += beforePt.y - afterPt.y;
            applySvgViewBox();
          }
        },
        { passive: false }
      );

      viewport.addEventListener("mousedown", (e) => {
        if (e.button !== 0 || !state.report) return;
        const startPt = clientToSvgPoint(e.clientX, e.clientY);
        if (!startPt) return;
        panDrag = {
          clientX: e.clientX,
          clientY: e.clientY,
          startPanX: state.panX || 0,
          startPanY: state.panY || 0,
          moved: false,
        };
      });

      window.addEventListener("mousemove", (e) => {
        if (!panDrag) return;
        const dxScreen = e.clientX - panDrag.clientX;
        const dyScreen = e.clientY - panDrag.clientY;
        if (!panDrag.moved && Math.hypot(dxScreen, dyScreen) > 4) {
          panDrag.moved = true;
          viewport.classList.add("is-panning");
        }
        if (panDrag.moved) {
          const rect = svg.getBoundingClientRect();
          const vb = svg.viewBox.baseVal;
          const ux = rect.width > 0 ? vb.width / rect.width : 1;
          const uy = rect.height > 0 ? vb.height / rect.height : 1;
          state.panX = panDrag.startPanX - dxScreen * ux;
          state.panY = panDrag.startPanY - dyScreen * uy;
          applySvgViewBox();
        }
      });

      window.addEventListener("mouseup", () => {
        if (!panDrag) return;
        if (panDrag.moved) {
          suppressNextClick = true;
        }
        panDrag = null;
        viewport.classList.remove("is-panning");
      });
    }

    $("toggle-wires")?.addEventListener("change", (e) => {
      state.showWires = e.target.checked;
      if (state.report) renderCanvasView(state.report);
    });
    $("toggle-net-labels")?.addEventListener("change", (e) => {
      state.showNetLabels = e.target.checked;
      if (state.report) renderCanvasView(state.report);
    });
    $("toggle-thermal-badges")?.addEventListener("change", (e) => {
      state.showThermalBadges = e.target.checked;
      if (state.report) renderCanvasView(state.report);
    });
    $("toggle-thermal-glow").addEventListener("change", (e) => {
      state.showThermalGlow = e.target.checked;
      if (state.report) renderCanvasView(state.report);
    });
    $("zoom-in-btn").addEventListener("click", () => {
      state.zoom = Math.min(8.0, Math.round((state.zoom * 1.2) * 100) / 100);
      if (state.report) applySvgViewBox();
    });
    $("zoom-out-btn").addEventListener("click", () => {
      state.zoom = Math.max(0.4, Math.round((state.zoom / 1.2) * 100) / 100);
      if (state.report) applySvgViewBox();
    });
    $("zoom-fit-btn").addEventListener("click", () => {
      state.zoom = 1.0;
      state.panX = 0;
      state.panY = 0;
      if (state.report) applySvgViewBox();
    });

    // Thermal Matrix search, filters, sorting, and row click
    $("table-search").addEventListener("input", (e) => {
      state.searchQuery = e.target.value;
      renderThermalTable();
    });

    document.querySelectorAll(".filter-pill").forEach((pill) => {
      pill.addEventListener("click", () => {
        state.statusFilter = pill.getAttribute("data-status") || "ALL";
        document.querySelectorAll(".filter-pill").forEach((p) => {
          p.classList.toggle("active", p === pill);
        });
        renderThermalTable();
      });
    });

    document.querySelectorAll("#thermal-table thead th[data-sort]").forEach((th) => {
      th.addEventListener("click", () => {
        const key = th.getAttribute("data-sort");
        if (state.sortKey === key) {
          state.sortDir = state.sortDir === "asc" ? "desc" : "asc";
        } else {
          state.sortKey = key;
          state.sortDir = key === "reference" || key === "value" || key === "package" ? "asc" : "desc";
        }
        renderThermalTable();
      });
    });

    $("thermal-tbody").addEventListener("click", (e) => {
      const locBtn = e.target.closest("[data-locate-ref]");
      if (locBtn) {
        e.stopPropagation();
        focusComponentOnCanvas(locBtn.getAttribute("data-locate-ref"), true);
        return;
      }
      if (e.target.closest("select[data-pkg-ref]")) {
        e.stopPropagation();
        return;
      }
      const tr = e.target.closest("tr[data-ref]");
      if (tr) openInspectorForRef(tr.getAttribute("data-ref"));
    });

    $("thermal-tbody").addEventListener("mouseover", (e) => {
      const tr = e.target.closest("tr[data-ref]");
      if (tr) {
        const ref = tr.getAttribute("data-ref");
        if (state.highlightedRef !== ref) {
          state.highlightedRef = ref;
          updateLocatorBeacon();
          updateProbeHud(ref);
        }
      }
    });

    $("thermal-tbody").addEventListener("change", (e) => {
      const sel = e.target.closest("select[data-pkg-ref]");
      if (sel) {
        applyPackageOverride(sel.getAttribute("data-pkg-ref"), sel.value);
      }
    });

    $("thermal-tbody").addEventListener("keydown", (e) => {
      if (e.target.closest("select[data-pkg-ref]")) return;
      if (e.key === "Enter" || e.key === " ") {
        const tr = e.target.closest("tr[data-ref]");
        if (tr) {
          e.preventDefault();
          openInspectorForRef(tr.getAttribute("data-ref"));
        }
      }
    });

    // Power & Thermal Charts click -> open Inspector
    const handleChartClick = (e) => {
      const bar = e.target.closest(".bar-row[data-ref]");
      if (bar) openInspectorForRef(bar.getAttribute("data-ref"));
    };
    $("chart-power").addEventListener("click", handleChartClick);
    $("chart-temp").addEventListener("click", handleChartClick);

    // Advisories Locate & Inspect actions + two-way hover highlight
    $("advisories-list").addEventListener("click", (e) => {
      const locBtn = e.target.closest("[data-locate-ref]");
      if (locBtn) {
        e.stopPropagation();
        focusComponentOnCanvas(locBtn.getAttribute("data-locate-ref"), true);
        return;
      }
      const btn = e.target.closest("[data-inspect-ref]");
      if (btn) {
        openInspectorForRef(btn.getAttribute("data-inspect-ref"));
        return;
      }
      const card = e.target.closest(".advisory-card[data-ref]");
      if (card) {
        focusComponentOnCanvas(card.getAttribute("data-ref"), true);
      }
    });
    $("advisories-list").addEventListener("mouseover", (e) => {
      const card = e.target.closest(".advisory-card[data-ref]");
      if (card) {
        const ref = card.getAttribute("data-ref");
        if (state.highlightedRef !== ref) {
          state.highlightedRef = ref;
          updateLocatorBeacon();
        }
      }
    });

    // Right Inspector What-If Package Override & Quick Apply Upgrades
    $("drawer-pkg-select").addEventListener("change", (e) => {
      if (state.selectedRef) {
        applyPackageOverride(state.selectedRef, e.target.value);
      }
    });
    $("drawer-reset-part-btn").addEventListener("click", () => {
      if (state.selectedRef) {
        const orig = (state.baseReport?.thermal_table || []).find(
          (r) => r.reference === state.selectedRef
        );
        if (orig) applyPackageOverride(state.selectedRef, orig.package);
      }
    });
    $("drawer-upgrades").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-apply-pkg]");
      if (btn && state.selectedRef) {
        applyPackageOverride(state.selectedRef, btn.getAttribute("data-apply-pkg"));
      }
    });

    // Copy Logs button
    $("copy-logs-btn").addEventListener("click", async () => {
      const text = $("log-viewer").textContent || "";
      const btn = $("copy-logs-btn");
      try {
        await navigator.clipboard.writeText(text);
      } catch (_err) {
        const ta = document.createElement("textarea");
        ta.value = text;
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        document.body.removeChild(ta);
      }
      btn.textContent = "Copied!";
      setTimeout(() => {
        btn.textContent = "Copy Netlist & Logs";
      }, 1500);
    });
  }

  document.addEventListener("DOMContentLoaded", init);
})();
