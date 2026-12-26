/* Standalone Studio UI logic (zero external CDN, strict allowlisted bridge) */
(function () {
  "use strict";

  const FALLBACK_CATALOG = {
    game_id: "ggx",
    version: "1",
    tasks: [],
    capabilities: [],
    presets: [],
    strings: {},
  };

  const DEFAULT_SETTINGS = {
    lang: "system",
    theme: "light",
    ui_scale: 100,
    reduced_motion: false,
    adb_path: "",
    default_device_serial: "",
    capture_mode: "auto",
    mumu_vm_index: 0,
    ocr_fast_mode: true,
    ocr_threads: 0,
    script_capture_interval_ms: 250,
    preview_max_fps: 30,
    ui_event_poll_ms: 150,
    poll_interval_ms: 150,
    recovery_mode: "wait",
    recovery_max_retries: 2,
    recovery_timeout_s: 180,
    auto_insert_launch: false,
    zero_diamond_guard: true,
    log_max_kb: 256,
    log_max_files: 5,
    max_events: 2000,
    screenshots_enabled: false,
  };

  const state = {
    settings: Object.assign({}, DEFAULT_SETTINGS),
    paths: { data_dir: "", ledger_path: "" },
    version: "",
    langPref: "system",
    lang: "zh-CN",
    themePref: "light",
    theme: "light",
    catalog: FALLBACK_CATALOG,
    profiles: [],
    history: [],
    pending: { ok: true, count: 0, items: [] },
    mode: "replay",
    caseName: "launch_replay",
    deviceSerial: "",
    queue: [],
    selectedIndex: -1,
    issues: [],
    runStatus: "idle",
    elapsedMs: 0,
    events: [],
    totalEvents: 0,
    results: {},
    lastSeq: 0,
    previewPaused: true,
    monitorActive: false,
    monitorPaused: false,
    monitorCollapsed: false,
    monitorLastSeq: 0,
    monitorLastFrameId: 0,
    monitorTimer: null,
    monitorBoxes: [],
    currentPage: { page: "", state: "idle", frame_id: null, overlay: null, tab: null, fields: {}, missing_signals: [], conflict_signals: [], evidence: [] },
    activeLogTab: "run",
    logPaused: false,
    logUnread: 0,
    pendingConfirmDigest: "",
    pendingConfirmPlan: null,
    pollTimer: null,
  };

  function bridge() {
    return (window.pywebview && window.pywebview.api) ? window.pywebview.api : null;
  }

  function resolveLang(pref) {
    if (pref && pref !== "system") return pref;
    const raw = (navigator.language || "zh-CN").toLowerCase();
    if (raw.startsWith("zh-tw") || raw.startsWith("zh-hk") || raw.startsWith("zh-hant")) return "zh-TW";
    if (raw.startsWith("ja")) return "ja-JP";
    if (raw.startsWith("ko")) return "ko-KR";
    if (raw.startsWith("en")) return "en-US";
    return "zh-CN";
  }

  function resolveTheme(pref) {
    if (pref === "dark" || pref === "light") return pref;
    if (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches) return "dark";
    return "light";
  }

  function t(key) {
    const table = (window.STUDIO_I18N && window.STUDIO_I18N[state.lang]) || {};
    if (Object.prototype.hasOwnProperty.call(table, key)) return table[key];
    const fallback = (window.STUDIO_I18N && window.STUDIO_I18N["zh-CN"]) || {};
    return fallback[key] || key;
  }

  function catText(key) {
    const table = (window.STUDIO_I18N && window.STUDIO_I18N[state.lang]) || {};
    if (Object.prototype.hasOwnProperty.call(table, key)) return table[key];
    return (state.catalog.strings && state.catalog.strings[key]) || key;
  }

  function choiceText(paramName, choice) {
    if (choice === "") return paramName === "exchange" ? t("common.none") : t("common.default");
    const prefixes = ["choice.team.", "choice.difficulty.", "choice.recover.", "choice.branch.", "choice.child."];
    for (const pf of prefixes) {
      const k = pf + choice;
      const table = (window.STUDIO_I18N && window.STUDIO_I18N[state.lang]) || {};
      if (Object.prototype.hasOwnProperty.call(table, k)) return table[k];
    }
    return String(choice);
  }

  function toast(msg, kind) {
    const stack = document.getElementById("toastStack");
    if (!stack) return;
    const el = document.createElement("div");
    el.className = "toast" + (kind ? " " + kind : "");
    el.textContent = msg;
    stack.appendChild(el);
    setTimeout(() => { if (el.parentNode) el.parentNode.removeChild(el); }, 2800);
  }

  function applyThemeAndScale() {
    state.theme = resolveTheme(state.themePref);
    document.documentElement.setAttribute("data-theme", state.theme);
    document.documentElement.setAttribute("data-reduced-motion", state.settings.reduced_motion ? "true" : "false");
    const sc = Number(state.settings.ui_scale) || 100;
    document.documentElement.style.fontSize = (13 * (sc / 100)).toFixed(2) + "px";
  }

  function applyI18n() {
    state.lang = resolveLang(state.langPref);
    document.documentElement.setAttribute("lang", state.lang);
    applyThemeAndScale();
    document.querySelectorAll("[data-i18n]").forEach((el) => {
      el.textContent = t(el.getAttribute("data-i18n"));
    });
    document.querySelectorAll("[data-i18n-placeholder]").forEach((el) => {
      el.setAttribute("placeholder", t(el.getAttribute("data-i18n-placeholder")));
    });
    const langSel = document.getElementById("langSelect");
    if (langSel) langSel.value = state.langPref;
    renderPresets();
    renderStatus();
    renderPendingBanner();
    renderLibrary();
    renderQueue();
    renderInspector();
    renderEvidence();
    renderCapabilities();
  }

  function isLocked() {
    return state.runStatus === "running" || state.runStatus === "stopping";
  }

  function taskSpec(taskKey) {
    return (state.catalog.tasks || []).find((x) => x.key === taskKey) || null;
  }

  function makeDefaultParams(spec) {
    const out = {};
    if (!spec) return out;
    (spec.params || []).forEach((p) => {
      out[p.name] = JSON.parse(JSON.stringify(p.default));
    });
    return out;
  }

  const draftAuth = window.MuvDraftAuth.createDraftAuth({ state, isLocked });
  const logPoller = window.MuvLogPoller.createLogPoller({ state, t });

  function buildRawPlan(withAuth) {
    return draftAuth.buildRawPlan(withAuth);
  }

  function invalidateConfirmation() {
    draftAuth.invalidatePendingConfirmation();
  }

  function renderStatus() {
    const island = document.getElementById("statusIsland");
    island.className = "status-island " + state.runStatus;
    document.getElementById("statusText").textContent = t("status." + state.runStatus);
    document.getElementById("elapsedText").textContent = (state.elapsedMs / 1000).toFixed(1) + "s";
    document.getElementById("btnStart").disabled = isLocked();
    document.getElementById("queueLockBadge").classList.toggle("hidden", !isLocked());
    document.getElementById("selectedDeviceBadge").textContent = state.deviceSerial || t("device.none");
    ["modeReplay", "modeObserve", "modeLive"].forEach((id) => {
      const btn = document.getElementById(id);
      btn.classList.toggle("active", btn.getAttribute("data-mode") === state.mode);
      btn.disabled = isLocked();
    });
  }

  function renderPendingBanner() {
    const banner = document.getElementById("pendingBanner");
    const hasPending = !state.pending.ok || state.pending.count > 0;
    banner.classList.toggle("hidden", !hasPending);
    if (hasPending) {
      const txt = state.pending.ok
        ? `${t("pending.banner")} (${state.pending.count})`
        : `${t("pending.banner")}: ${state.pending.error}`;
      document.getElementById("pendingBannerText").textContent = txt;
    }
  }

  function renderPresets() {
    const sel = document.getElementById("presetSelect");
    const prev = sel.value;
    sel.innerHTML = "";
    (state.catalog.presets || []).forEach((p) => {
      const opt = document.createElement("option");
      opt.value = "preset:" + p.key;
      opt.textContent = catText(p.label_key);
      sel.appendChild(opt);
    });
    (state.profiles || []).forEach((p) => {
      const opt = document.createElement("option");
      opt.value = "profile:" + p.name;
      opt.textContent = "★ " + p.name;
      sel.appendChild(opt);
    });
    if (prev && Array.from(sel.options).some((o) => o.value === prev)) {
      sel.value = prev;
    } else if (sel.options.length) {
      sel.value = "preset:" + (state.catalog.presets && state.catalog.presets[0] ? state.catalog.presets[0].key : "launch_replay");
    }
  }

  function loadPresetByKey(key, preserveMode) {
    if (isLocked()) return;
    const preset = (state.catalog.presets || []).find((p) => p.key === key);
    if (!preset) return;
    if (!preserveMode) state.mode = preset.mode || "replay";
    state.caseName = preset.key;
    state.queue = (preset.queue || []).map((it, idx) => {
      const sp = taskSpec(it.task);
      const merged = Object.assign(makeDefaultParams(sp), JSON.parse(JSON.stringify(it.params || {})));
      return { item_id: it.item_id || `i${idx + 1}`, task: it.task, params: merged };
    });
    state.selectedIndex = state.queue.length ? 0 : -1;
    state.issues = [];
    invalidateConfirmation();
    renderStatus();
    renderQueue();
    renderInspector();
  }

  function loadProfileByName(name) {
    if (isLocked()) return;
    const pf = state.profiles.find((p) => p.name === name);
    if (!pf || !pf.plan) return;
    state.mode = pf.plan.mode || "replay";
    state.caseName = pf.plan.case || name;
    state.queue = JSON.parse(JSON.stringify(pf.plan.queue || []));
    state.selectedIndex = state.queue.length ? 0 : -1;
    state.issues = [];
    invalidateConfirmation();
    document.getElementById("presetSelect").value = "profile:" + name;
    renderStatus();
    renderQueue();
    renderInspector();
  }

  function renderLibrary() {
    const container = document.getElementById("libraryList");
    const q = (document.getElementById("taskSearch").value || "").trim().toLowerCase();
    const tasks = state.catalog.tasks || [];
    document.getElementById("taskCountBadge").textContent = String(tasks.length);
    container.innerHTML = "";

    const groups = ["system", "claim", "daily", "battle", "maze"];
    groups.forEach((grp) => {
      const items = tasks.filter((sp) => {
        if (sp.group !== grp) return false;
        const lbl = catText(sp.label_key).toLowerCase();
        return !q || sp.key.toLowerCase().includes(q) || lbl.includes(q);
      });
      if (!items.length) return;
      const gEl = document.createElement("div");
      gEl.className = "group-label";
      gEl.textContent = t("group." + grp);
      container.appendChild(gEl);

      items.forEach((sp) => {
        const card = document.createElement("div");
        card.className = "task-card";
        card.setAttribute("data-task-key", sp.key);
        const badges = `<span class="badge badge-green">${t("badge.replay")}</span>` +
          (sp.beta ? `<span class="badge badge-pink">${t("badge.beta")}</span>` : "") +
          (!sp.live_enabled ? `<span class="badge">${t("badge.disabled")}</span>` : "");
        card.innerHTML = `
          <div class="card-meta">
            <div class="card-title">${catText(sp.label_key)}</div>
            <div class="card-sub">${sp.key} ${badges}</div>
          </div>
          <button class="btn btn-sm" ${isLocked() ? "disabled" : ""}>+</button>`;
        card.querySelector("button").addEventListener("click", (ev) => {
          ev.stopPropagation();
          addTaskToQueue(sp.key);
        });
        card.addEventListener("click", () => addTaskToQueue(sp.key));
        container.appendChild(card);
      });
    });
  }

  function addTaskToQueue(taskKey) {
    if (isLocked()) return;
    const sp = taskSpec(taskKey);
    if (!sp) return;
    const item = {
      item_id: `${taskKey}_${Date.now().toString(36).slice(-4)}_${state.queue.length + 1}`,
      task: taskKey,
      params: makeDefaultParams(sp),
    };
    state.queue.push(item);
    state.selectedIndex = state.queue.length - 1;
    invalidateConfirmation();
    renderQueue();
    renderInspector();
    validateLive();
  }

  function moveQueueItem(idx, delta) {
    if (isLocked()) return;
    const target = idx + delta;
    if (target < 0 || target >= state.queue.length) return;
    const tmp = state.queue[idx];
    state.queue[idx] = state.queue[target];
    state.queue[target] = tmp;
    state.selectedIndex = target;
    invalidateConfirmation();
    renderQueue();
    validateLive();
  }

  function renderQueue() {
    const list = document.getElementById("queueList");
    list.innerHTML = "";
    if (!state.queue.length) {
      list.innerHTML = `<div class="field-note">${t("queue.empty")}</div>`;
      return;
    }
    state.queue.forEach((item, idx) => {
      const sp = taskSpec(item.task);
      const card = document.createElement("div");
      card.className = "queue-card" + (idx === state.selectedIndex ? " selected" : "") + (isLocked() ? " locked" : "");
      card.tabIndex = 0;
      const r = state.results[item.item_id];
      const stBadge = r ? `<span class="badge ${r.status === "SUCCESS" ? "badge-green" : "badge-amber"}">${r.status}</span>` : "";
      const summary = Object.entries(item.params || {}).slice(0, 3).map(([k, v]) => {
        const param = sp?.params?.find(p => p.name === k);
        const label = param ? catText(param.label_key) : k;
        const value = Array.isArray(v) ? v.filter(Boolean).map(x => choiceText(k, x)).join(", ") || t("common.default")
          : typeof v === "boolean" ? t(v ? "common.on" : "common.off")
          : typeof v === "object" ? "…" : choiceText(k, v);
        return `${label} ${value}`;
      }).join(" · ");
      card.innerHTML = `
        <div class="card-meta">
          <div class="card-title">${idx + 1}. ${sp ? catText(sp.label_key) : item.task} ${stBadge}</div>
          <div class="card-sub"></div>
        </div>
        <div class="queue-actions">
          <button class="btn btn-sm" data-act="up" title="${t("btn.up")}" ${isLocked() || idx === 0 ? "disabled" : ""}>↑</button>
          <button class="btn btn-sm" data-act="down" title="${t("btn.down")}" ${isLocked() || idx === state.queue.length - 1 ? "disabled" : ""}>↓</button>
          <button class="btn btn-sm" data-act="dup" title="${t("btn.dup")}" ${isLocked() ? "disabled" : ""}>⧉</button>
          <button class="btn btn-sm" data-act="del" title="${t("btn.del")}" ${isLocked() ? "disabled" : ""}>×</button>
        </div>`;
      card.querySelector(".card-sub").textContent = r?.reason && !["SUCCESS","NOT_RUN"].includes(r.status)
        ? r.reason : (summary || item.item_id);
      card.addEventListener("click", () => {
        state.selectedIndex = idx;
        renderQueue();
        renderInspector();
      });
      card.addEventListener("keydown", (ev) => {
        if (ev.altKey && ev.key === "ArrowUp") { ev.preventDefault(); moveQueueItem(idx, -1); }
        if (ev.altKey && ev.key === "ArrowDown") { ev.preventDefault(); moveQueueItem(idx, 1); }
      });
      card.querySelector('[data-act="up"]').addEventListener("click", (e) => { e.stopPropagation(); moveQueueItem(idx, -1); });
      card.querySelector('[data-act="down"]').addEventListener("click", (e) => { e.stopPropagation(); moveQueueItem(idx, 1); });
      card.querySelector('[data-act="dup"]').addEventListener("click", (e) => {
        e.stopPropagation();
        if (isLocked()) return;
        const copy = { item_id: `${item.task}_dup_${Date.now().toString(36).slice(-4)}`, task: item.task, params: JSON.parse(JSON.stringify(item.params)) };
        state.queue.splice(idx + 1, 0, copy);
        state.selectedIndex = idx + 1;
        invalidateConfirmation();
        renderQueue();
        renderInspector();
      });
      card.querySelector('[data-act="del"]').addEventListener("click", (e) => {
        e.stopPropagation();
        if (isLocked()) return;
        state.queue.splice(idx, 1);
        state.selectedIndex = Math.min(state.selectedIndex, state.queue.length - 1);
        invalidateConfirmation();
        renderQueue();
        renderInspector();
        validateLive();
      });
      list.appendChild(card);
    });
  }

  function findFieldIssue(idx, paramName) {
    const prefix = `queue[${idx}].params.${paramName}`;
    return state.issues.find((i) => i.path === prefix || i.path.startsWith(prefix + ".") || i.path.startsWith(prefix + "["));
  }

  function renderInspector() {
    const body = document.getElementById("inspectorBody");
    body.innerHTML = "";
    const item = state.queue[state.selectedIndex];
    if (!item) {
      body.innerHTML = `<div class="field-note">${t("inspector.empty")}</div>`;
      return;
    }
    const spec = taskSpec(item.task);
    if (!spec) return;

    const head = document.createElement("div");
    head.className = "field";
    head.innerHTML = `<div class="field-head"><span>${catText(spec.label_key)}</span><span class="badge badge-pink">${t("choice.risk." + spec.risk)}</span></div><div class="field-note">${catText(spec.desc_key)}</div>`;
    body.appendChild(head);

    (spec.params || []).forEach((p) => {
      const f = document.createElement("div");
      const issue = findFieldIssue(state.selectedIndex, p.name);
      f.className = "field" + (issue ? " invalid" : "");
      const title = document.createElement("div");
      title.className = "field-head";
      title.innerHTML = `<span>${catText(p.label_key)}</span>${p.risk === "high" ? `<span class="badge badge-amber">${t("common.high_risk")}</span>` : ""}`;
      f.appendChild(title);

      const val = item.params[p.name];
      const disabled = isLocked();

      if (p.kind === "bool") {
        const lbl = document.createElement("label");
        lbl.style.cssText = "display:flex;align-items:center;gap:6px;cursor:pointer";
        const chk = document.createElement("input");
        chk.type = "checkbox";
        chk.className = "toggle-check";
        chk.checked = Boolean(val);
        chk.disabled = disabled;
        chk.addEventListener("change", () => {
          item.params[p.name] = chk.checked;
          invalidateConfirmation();
          renderQueue();
          renderInspector();
          validateLive();
        });
        lbl.appendChild(chk);
        lbl.appendChild(document.createTextNode(chk.checked ? t("common.on") : t("common.off")));
        f.appendChild(lbl);
      } else if (p.kind === "int" || p.kind === "positive_or_infinite") {
        const inp = document.createElement("input");
        inp.type = "number";
        inp.value = val;
        inp.disabled = disabled;
        inp.addEventListener("change", () => {
          const parsed = parseInt(inp.value, 10);
          if (Number.isNaN(parsed)) {
            inp.value = item.params[p.name];
            return;
          }
          item.params[p.name] = parsed;
          invalidateConfirmation();
          renderQueue();
          validateLive();
        });
        f.appendChild(inp);
        if ((p.quick_choices || []).length && p.quick_choices.length <= 10) {
          const row = document.createElement("div");
          row.className = "chip-row";
          p.quick_choices.forEach((qc) => {
            const btn = document.createElement("button");
            btn.className = "chip" + (val === qc ? " active" : "");
            btn.textContent = qc === -1 ? "∞" : String(qc);
            btn.disabled = disabled;
            btn.addEventListener("click", () => {
              item.params[p.name] = qc;
              invalidateConfirmation();
              renderQueue();
              renderInspector();
              validateLive();
            });
            row.appendChild(btn);
          });
          f.appendChild(row);
        }
      } else if (p.kind === "enum") {
        const sel = document.createElement("select");
        sel.disabled = disabled;
        (p.choices || []).forEach((c) => {
          const opt = document.createElement("option");
          opt.value = c;
          opt.textContent = choiceText(p.name, c);
          sel.appendChild(opt);
        });
        sel.value = val;
        sel.addEventListener("change", () => {
          item.params[p.name] = sel.value;
          invalidateConfirmation();
          renderQueue();
          validateLive();
        });
        f.appendChild(sel);
      } else if (p.kind === "multi_enum") {
        const row = document.createElement("div");
        row.className = "chip-row";
        const arr = Array.isArray(val) ? val : [];
        (p.choices || []).forEach((c) => {
          const btn = document.createElement("button");
          btn.className = "chip" + (arr.includes(c) ? " active" : "");
          btn.textContent = choiceText(p.name, c);
          btn.disabled = disabled;
          btn.addEventListener("click", () => {
            const next = new Set(Array.isArray(item.params[p.name]) ? item.params[p.name] : []);
            if (next.has(c)) next.delete(c); else next.add(c);
            item.params[p.name] = Array.from(next);
            invalidateConfirmation();
            renderQueue();
            renderInspector();
            validateLive();
          });
          row.appendChild(btn);
        });
        f.appendChild(row);
      } else if (p.kind === "team_map" || p.kind === "exchange_map") {
        const mapVal = (val && typeof val === "object") ? val : {};
        (p.sub_keys || []).forEach((sk) => {
          const row = document.createElement("div");
          row.style.cssText = "display:flex;align-items:center;justify-content:space-between;gap:8px";
          const lbl = document.createElement("span");
          lbl.textContent = choiceText(p.name, sk);
          const sel = document.createElement("select");
          sel.disabled = disabled;
          (p.choices || []).forEach((c) => {
            const opt = document.createElement("option");
            opt.value = c;
            opt.textContent = choiceText(p.name, c);
            sel.appendChild(opt);
          });
          sel.value = mapVal[sk] || "";
          sel.addEventListener("change", () => {
            item.params[p.name][sk] = sel.value;
            invalidateConfirmation();
            renderQueue();
            validateLive();
          });
          row.appendChild(lbl);
          row.appendChild(sel);
          f.appendChild(row);
        });
        (p.disabled_sub_keys || []).forEach((dk) => {
          const note = document.createElement("div");
          note.className = "field-note";
          note.textContent = `${dk}: ${t("badge.disabled")}`;
          f.appendChild(note);
        });
      } else if (p.kind === "char_slots") {
        const slots = Array.isArray(val) ? val : ["", "", "", "", ""];
        for (let i = 0; i < 5; i++) {
          const sel = document.createElement("select");
          sel.disabled = disabled;
          (p.choices || []).forEach((c) => {
            const opt = document.createElement("option");
            opt.value = c;
            opt.textContent = c === "" ? `#${i + 1} ${t("common.auto_slot")}` : c;
            sel.appendChild(opt);
          });
          sel.value = slots[i] || "";
          sel.addEventListener("change", () => {
            if (!Array.isArray(item.params[p.name])) item.params[p.name] = ["", "", "", "", ""];
            item.params[p.name][i] = sel.value;
            invalidateConfirmation();
            renderQueue();
            validateLive();
          });
          f.appendChild(sel);
        }
      }

      if (item.task === "daily" && p.name === "allow_children") {
        const note = document.createElement("div");
        note.className = "field-note";
        note.textContent = t("mon.backfill");
        f.appendChild(note);
      }
      if (p.legacy_default_note) {
        const note = document.createElement("div");
        note.className = "field-note";
        note.textContent = p.legacy_default_note;
        f.appendChild(note);
      }
      if (issue) {
        const err = document.createElement("div");
        err.className = "field-err";
        err.textContent = `${issue.path}: ${issue.message}`;
        f.appendChild(err);
      }
      body.appendChild(f);
    });
  }

  const displayedFrames = [];
  let lastPaintRate = 0, lastRateAt = 0;
  document.getElementById("monitorImg").addEventListener("load", () => {
    const now = performance.now();
    displayedFrames.push(now);
    while (displayedFrames.length && displayedFrames[0] < now - 2000) displayedFrames.shift();
    if (now - lastRateAt >= 500 && displayedFrames.length >= 2) {
      lastPaintRate = 1000 * (displayedFrames.length - 1) / Math.max(1, now - displayedFrames[0]);
      lastRateAt = now;
    }
  });

  function renderMonitor(snap) {
    const dot = document.getElementById("monDot");
    const modeBadge = document.getElementById("monModeBadge");
    const meta = document.getElementById("monMeta");
    const img = document.getElementById("monitorImg");
    const ph = document.getElementById("monPlaceholder");
    const stale = document.getElementById("monStaleBanner");
    const fpsInfo = document.getElementById("monFpsInfo");
    const btnToggle = document.getElementById("btnMonToggle");
    const btnPause = document.getElementById("btnMonPause");
    if (!dot || !img) return;

    state.monitorActive = Boolean(snap.active);
    state.monitorPaused = Boolean(snap.paused && snap.active);
    if (btnPause) btnPause.disabled = !snap.active;
    document.getElementById("btnMonParse").disabled = !snap.active || snap.paused || snap.foreground_state !== "game" || snap.stale_level !== "none";
    if (btnToggle) btnToggle.textContent = state.monitorActive ? t("mon.btn.stop") : t("mon.btn.start");
    if (btnPause) btnPause.textContent = state.monitorPaused ? t("mon.btn.resume") : t("mon.btn.pause");

    const sInt = Number(snap.script_capture_interval_ms || state.settings.script_capture_interval_ms || 250);
    document.querySelectorAll("#cadenceQuickGroup button").forEach((b) => {
      b.classList.toggle("active", Number(b.getAttribute("data-interval")) === sInt);
    });
    if (fpsInfo) {
      const eff = snap.effective_preview_fps || snap.max_fps || state.settings.preview_max_fps || 30;
      const resLabel = (snap.width && snap.height) ? `${snap.width}×${snap.height} · ` : "";
      if (!snap.active || snap.paused || snap.foreground_state !== "game" || snap.stale_level !== "none") {
        displayedFrames.length = 0;
        lastPaintRate = 0;
      }
      const act = lastPaintRate && performance.now() - lastRateAt < 2200 ? `${lastPaintRate.toFixed(1)} / ` : "– / ";
      fpsInfo.textContent = snap.active ? `${resLabel}${act}${eff} FPS` : "";
      fpsInfo.title = `${snap.backend || "–"} · ${snap.actual_fps || 0} FPS · ${t("mon.fps_cap")}: ${eff} FPS`;
    }

    const clearPreviewCaches = () => {
      img.removeAttribute("src");
      state.monitorLastSeq = 0;
      state.monitorLastFrameId = 0;
      state.monitorBoxes = [];
      clearOverlayCanvas();
      const parseEl = document.getElementById("monParseResult");
      if (parseEl) parseEl.textContent = "";
    };

    dot.className = "mon-dot" + (snap.device_online ? (snap.stale_level === "none" ? " on" : " warn") : "");
    if (!snap.active) {
      modeBadge.textContent = t("mon.mode.idle");
      modeBadge.className = "badge";
      meta.textContent = "";
      meta.title = state.deviceSerial || "";
      img.classList.add("hidden");
      ph.classList.remove("hidden");
      ph.textContent = t("mon.placeholder");
      stale.classList.add("hidden");
      clearPreviewCaches();
      return;
    }

    modeBadge.textContent = snap.script_running ? t("mon.mode.script") : t("mon.mode.readonly");
    modeBadge.className = snap.script_running ? "badge badge-pink" : "badge badge-green";
    const ageTxt = (typeof snap.age_ms === "number" && snap.age_ms >= 0) ? `${snap.age_ms}ms` : "-";
    meta.textContent = ageTxt;
    meta.title = `${snap.serial || ""} · #${snap.frame_id || 0} · ${snap.backend || "-"} · ${ageTxt}`;

    if (snap.paused || (snap.foreground_state && snap.foreground_state !== "game")) {
      dot.className = "mon-dot warn";
      meta.textContent = "";
      modeBadge.textContent = snap.paused ? t("mon.btn.pause") : t("mon.mode.idle");
      img.classList.add("hidden");
      ph.classList.add("hidden");
      stale.classList.remove("hidden");
      stale.textContent = snap.paused ? t("mon.btn.pause") :
        !snap.device_online && snap.error ? t("mon.offline") :
        snap.foreground_state === "sensitive" ? t("mon.sensitive_masked") : t("mon.wait_game");
      clearPreviewCaches();
      return;
    }
    if (snap.stale_level === "clear") {
      img.classList.add("hidden");
      ph.classList.add("hidden");
      stale.classList.remove("hidden");
      stale.textContent = t("mon.stale_clear");
      clearPreviewCaches();
      return;
    }
    if (snap.stale_level === "cover") {
      stale.classList.remove("hidden");
      stale.textContent = `${t("mon.stale_cover")} (${ageTxt})`;
      state.monitorBoxes = [];
      clearOverlayCanvas();
    } else {
      stale.classList.add("hidden");
    }

    if (snap.image_changed && snap.image) {
      state.monitorLastSeq = snap.seq || 0;
      state.monitorLastFrameId = snap.frame_id || 0;
      img.src = snap.image;
      img.classList.remove("hidden");
      ph.classList.add("hidden");
    } else if (!snap.device_online && snap.error) {
      img.classList.add("hidden");
      ph.classList.remove("hidden");
      ph.textContent = `${t("mon.offline")}: ${snap.error}`;
      clearOverlayCanvas();
    }

    // Strict frame_id match: NEVER draw stale boxes on a newer frame!
    if (Array.isArray(snap.boxes) && snap.boxes.length && state.monitorLastFrameId === snap.frame_id) {
      state.monitorBoxes = snap.boxes;
      drawOverlayBoxes(snap.boxes);
    } else if (!snap.boxes || !snap.boxes.length) {
      clearOverlayCanvas();
    }
  }

  function clearOverlayCanvas() {
    const cv = document.getElementById("monitorOverlayCanvas");
    if (!cv) return;
    const ctx = cv.getContext("2d");
    if (ctx) ctx.clearRect(0, 0, cv.width, cv.height);
  }

  function drawOverlayBoxes(boxes) {
    const cv = document.getElementById("monitorOverlayCanvas");
    const img = document.getElementById("monitorImg");
    if (!cv || !img) return;
    const rect = img.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return;
    cv.width = Math.round(rect.width);
    cv.height = Math.round(rect.height);
    const ctx = cv.getContext("2d");
    if (!ctx) return;
    ctx.clearRect(0, 0, cv.width, cv.height);
    // Source coordinates are 1280x720 landscape; compute letterbox-aware scale
    const srcW = 1280, srcH = 720;
    const scale = Math.min(cv.width / srcW, cv.height / srcH);
    const offX = (cv.width - srcW * scale) / 2;
    const offY = (cv.height - srcH * scale) / 2;
    ctx.strokeStyle = "#ec4899";
    ctx.lineWidth = 1.5;
    ctx.font = "10px sans-serif";
    ctx.fillStyle = "rgba(236,72,153,0.9)";
    boxes.forEach((b) => {
      if (!Array.isArray(b.box) || b.box.length !== 4) return;
      const [x, y, w, h] = b.box;
      const dx = offX + x * scale;
      const dy = offY + y * scale;
      ctx.strokeRect(dx, dy, w * scale, h * scale);
      if (b.label) ctx.fillText(String(b.label).slice(0, 12), dx + 2, Math.max(10, dy - 2));
    });
  }

  let monitorGeneration = 0;
  function startMonitorPolling() {
    if (state.monitorTimer) return;
    const generation = ++monitorGeneration;
    let deadline = performance.now();
    const step = async () => {
      if (generation !== monitorGeneration) return;
      const api = bridge();
      let targetFps = Number(state.settings.preview_max_fps) || 30;
      if (api && api.poll_monitor && state.monitorActive) {
        try {
          const snap = await api.poll_monitor(state.monitorLastSeq);
          if (generation !== monitorGeneration) return;
          if (snap) targetFps = Number(snap.effective_preview_fps || snap.max_fps) || targetFps;
          renderMonitor(snap);
        } catch (_) {
          if (generation !== monitorGeneration) return;
          renderMonitor({active:true, foreground_state:"unknown", error:"bridge_offline"});
          targetFps = 2;
        }
      }
      if (generation !== monitorGeneration) return;
      if (state.monitorCollapsed || state.monitorPaused || document.hidden) targetFps = Math.min(targetFps, 4);
      const now = performance.now();
      const period = 1000 / Math.max(1, targetFps);
      deadline = Math.min(now + period, Math.max(now, deadline + period));
      const waitMs = Math.max(1, Math.round(deadline - now));
      state.monitorTimer = setTimeout(step, waitMs);
    };
    state.monitorTimer = setTimeout(step, 33);
  }

  function stopMonitorPolling() {
    if (state.monitorTimer) {
      clearTimeout(state.monitorTimer);
      state.monitorTimer = null;
      monitorGeneration++;
    }
  }

  async function stopPreview() {
    stopMonitorPolling();
    await bridge().stop_monitor();
    state.monitorLastSeq = 0;
    renderMonitor({ active: false, paused: true });
  }

  function formatBusinessLine(e) {
    const fid = e.frame_id ? ` #${e.frame_id}` : "";
    if (e.type === "page_changed") return `[#${e.seq}] ${t("log.ev.page")} ${e.page || "-"}${e.overlay ? " / " + e.overlay : ""}${e.tab ? " [" + e.tab + "]" : ""}${fid}`;
    if (e.type === "field_changed") return `[#${e.seq}] ${t("log.ev.field")} ${e.label || e.field}: ${e.available === false ? t("common.unknown") : e.value}${e.unit || ""}${fid}`;
    if (e.type === "action_simulated") return `[#${e.seq}] ${t("log.ev.sim_action")} ${e.intent || ""} (writes=0)${fid}`;
    if (e.type === "action_dispatched") return `[#${e.seq}] LIVE ${e.intent || ""} (${e.x || 0},${e.y || 0}) ok=${e.executed ? 1 : 0} ${e.reason || ""} w=${e.write_count || 0}${fid}`;
    if (e.type === "verified") return `[#${e.seq}] ${t("log.ev.verified")} ${e.status || ""} ${e.reason || ""}${fid}`;
    if (e.type === "item_done") return `[#${e.seq}] ${e.task || ""} → ${e.status || ""} (${e.reason || ""}) writes=${e.writes || 0}`;
    return `[#${e.seq}] ${e.type} ${e.task || ""} ${e.status || e.state || ""} ${e.reason || e.error || ""}`.trim();
  }

  function renderCurrentPageBar() {
    const nameEl = document.getElementById("curPageName");
    const frameEl = document.getElementById("curPageFrame");
    const sigEl = document.getElementById("curPageSignals");
    if (!nameEl) return;
    const cp = state.currentPage || {};
    const pageTxt = cp.page || t("page.idle_name");
    const extra = [cp.overlay, cp.tab].filter(Boolean).join(" · ");
    nameEl.textContent = `${t("page.prefix")}: ${pageTxt}${extra ? " (" + extra + ")" : ""}`;
    nameEl.className = "badge " + (cp.state === "unknown" || cp.state === "sensitive" ? "badge-amber" : "badge-pink");
    frameEl.textContent = cp.frame_id ? `#${cp.frame_id}` : "#-";
    const warns = [].concat(cp.missing_signals || [], cp.conflict_signals || []);
    sigEl.textContent = warns.length ? `⚠ ${warns.join(", ")}` : "";
  }

  function renderEvidence() {
    const filter = (document.getElementById("logFilter").value || "").trim().toLowerCase();
    document.getElementById("eventCounter").textContent = `${t("summary.events")}: ${state.totalEvents}`;
    renderCurrentPageBar();

    const unreadEl = document.getElementById("logUnreadBadge");
    if (unreadEl) {
      unreadEl.textContent = `+${state.logUnread}`;
      unreadEl.classList.toggle("hidden", !state.logPaused || state.logUnread <= 0);
    }

    const logBox = document.getElementById("evidenceLog");
    const fieldsBox = document.getElementById("pageFieldsBox");
    const evDetailBox = document.getElementById("evidenceDetailBox");
    logBox.classList.toggle("hidden", state.activeLogTab !== "run");
    fieldsBox.classList.toggle("hidden", state.activeLogTab !== "page");
    evDetailBox.classList.toggle("hidden", state.activeLogTab !== "evidence");

    if (state.activeLogTab === "run") {
      const lines = [];
      for (let i = state.events.length - 1; i >= 0 && lines.length < 200; i--) {
        const line = formatBusinessLine(state.events[i]);
        if (!filter || line.toLowerCase().includes(filter)) lines.push(line);
      }
      logBox.textContent = lines.reverse().join("\n");
      if (!state.logPaused) logBox.scrollTop = logBox.scrollHeight;
      return;
    }
    if (state.activeLogTab === "page") {
      // Tab 2: Page Fields
      fieldsBox.innerHTML = "";
      const fields = Object.values((state.currentPage && state.currentPage.fields) || {});
      if (!fields.length) {
        const empty = document.createElement("div");
        empty.className = "field-note";
        empty.textContent = t("log.no_fields");
        fieldsBox.appendChild(empty);
      } else {
        fields.forEach((f) => {
          const card = document.createElement("div");
          card.className = "kv-card";
          const valStr = f.available === false ? t("common.unknown") : `${f.value}${f.unit || ""}`;
          card.innerHTML = `<div class="kv-label">${f.label || f.field}</div><div class="kv-val">${valStr}</div><div class="kv-meta">${f.source || "-"}${f.score != null ? " · " + f.score : ""}${f.frame_id ? " · #" + f.frame_id : ""}</div>`;
          fieldsBox.appendChild(card);
        });
      }
      return;
    }

    // Tab 3: Recognition Evidence
    const evLines = state.events
      .filter((e) => e.type === "page_changed" || e.type === "field_changed" || e.type === "action_simulated" || e.type === "action_dispatched" || e.type === "verified")
      .slice(-80)
      .map((e) => JSON.stringify(e));
    const pageEvidence = (state.currentPage && state.currentPage.evidence) || [];
    const header = pageEvidence.length ? `OCR: ${pageEvidence.join(" | ")}\n---\n` : "";
    evDetailBox.textContent = header + evLines.filter((ln) => !filter || ln.toLowerCase().includes(filter)).join("\n");
  }

  function renderCapabilities() {
    const box = document.getElementById("capListBox");
    if (!box) return;
    box.innerHTML = "";
    (state.catalog.capabilities || []).forEach((c) => {
      const row = document.createElement("div");
      row.className = "cap-row";
      const badgeCls = c.live_enabled ? "badge-green" : (c.disabled ? "badge-red" : "badge-amber");
      const badgeTxt = c.live_enabled ? t("badge.live_ready") : t("badge.disabled");
      row.innerHTML = `
        <div class="card-meta">
          <div class="card-title">${catText(c.label_key)}</div>
          <div class="card-sub">${catText(c.reason_key)}</div>
        </div>
        <span class="badge ${badgeCls}">${badgeTxt}</span>`;
      box.appendChild(row);
    });
    const vEl = document.getElementById("aboutVersion");
    if (vEl) vEl.textContent = state.version ? `v${state.version}` : "-";
    const dEl = document.getElementById("aboutDataDir");
    if (dEl) dEl.textContent = state.paths.data_dir || "-";
    const lEl = document.getElementById("aboutLedgerPath");
    if (lEl) lEl.textContent = state.paths.ledger_path || "-";
  }

  function syncSettingsForm() {
    const s = state.settings;
    document.getElementById("setLang").value = s.lang;
    document.getElementById("setTheme").value = s.theme;
    document.getElementById("setUiScale").value = String(s.ui_scale);
    document.getElementById("setReducedMotion").checked = Boolean(s.reduced_motion);
    document.getElementById("setAdbPath").value = s.adb_path || "";
    document.getElementById("setDefaultDevice").value = s.default_device_serial || "";
    document.getElementById("setCaptureMode").value = s.capture_mode;
    document.getElementById("setMumuVm").value = s.mumu_vm_index;
    document.getElementById("setOcrFast").checked = Boolean(s.ocr_fast_mode);
    document.getElementById("setOcrThreads").value = String(s.ocr_threads);
    const sIntEl = document.getElementById("setScriptIntervalMs");
    if (sIntEl) sIntEl.value = String(s.script_capture_interval_ms || 250);
    const pFpsEl = document.getElementById("setPreviewMaxFps");
    if (pFpsEl) {
      const fps = String(s.preview_max_fps || 30);
      pFpsEl.querySelector("option[data-custom]")?.remove();
      if (!Array.from(pFpsEl.options).some(option => option.value === fps)) {
        const custom = new Option(fps + " FPS", fps);
        custom.dataset.custom = "true";
        pFpsEl.add(custom);
      }
      pFpsEl.value = fps;
    }
    document.getElementById("setPollMs").value = s.ui_event_poll_ms || s.poll_interval_ms || 150;
    document.getElementById("setRecoveryMode").value = s.recovery_mode;
    document.getElementById("setRecoveryRetries").value = s.recovery_max_retries;
    document.getElementById("setRecoveryTimeout").value = s.recovery_timeout_s;
    document.getElementById("setAutoLaunch").checked = Boolean(s.auto_insert_launch);
    document.getElementById("setZeroDiamond").checked = Boolean(s.zero_diamond_guard);
    document.getElementById("setLogMaxKb").value = s.log_max_kb;
    document.getElementById("setLogMaxFiles").value = s.log_max_files;
    document.getElementById("setMaxEvents").value = s.max_events;
    document.getElementById("setScreenshots").checked = Boolean(s.screenshots_enabled);
    const locked = isLocked();
    ["setAdbPath", "setDefaultDevice", "setCaptureMode", "setMumuVm"].forEach((id) => {
      const el = document.getElementById(id);
      if (el) el.disabled = locked;
    });
    renderCapabilities();
  }

  function parseIntOr(id, fallback) {
    const el = document.getElementById(id);
    if (!el) return fallback;
    const raw = String(el.value ?? "").trim();
    if (!raw) return fallback;
    const parsed = parseInt(raw, 10);
    return Number.isNaN(parsed) ? fallback : parsed;
  }

  function readSettingsForm() {
    const s = state.settings;
    const pollMs = parseIntOr("setPollMs", s.ui_event_poll_ms || s.poll_interval_ms || 150);
    return {
      lang: document.getElementById("setLang").value,
      theme: document.getElementById("setTheme").value,
      ui_scale: parseIntOr("setUiScale", s.ui_scale || 100),
      reduced_motion: document.getElementById("setReducedMotion").checked,
      adb_path: cleanAdbPath(document.getElementById("setAdbPath").value),
      default_device_serial: document.getElementById("setDefaultDevice").value.trim(),
      capture_mode: document.getElementById("setCaptureMode").value,
      mumu_vm_index: parseIntOr("setMumuVm", s.mumu_vm_index ?? 0),
      ocr_fast_mode: document.getElementById("setOcrFast").checked,
      ocr_threads: parseIntOr("setOcrThreads", s.ocr_threads ?? 0),
      script_capture_interval_ms: parseIntOr("setScriptIntervalMs", s.script_capture_interval_ms || 250),
      preview_max_fps: parseIntOr("setPreviewMaxFps", s.preview_max_fps || 30),
      ui_event_poll_ms: pollMs,
      poll_interval_ms: pollMs,
      recovery_mode: document.getElementById("setRecoveryMode").value,
      recovery_max_retries: parseIntOr("setRecoveryRetries", s.recovery_max_retries ?? 2),
      recovery_timeout_s: parseIntOr("setRecoveryTimeout", s.recovery_timeout_s || 180),
      auto_insert_launch: document.getElementById("setAutoLaunch").checked,
      zero_diamond_guard: document.getElementById("setZeroDiamond").checked,
      log_max_kb: parseIntOr("setLogMaxKb", s.log_max_kb || 256),
      log_max_files: parseIntOr("setLogMaxFiles", s.log_max_files || 5),
      max_events: parseIntOr("setMaxEvents", s.max_events || 2000),
      screenshots_enabled: document.getElementById("setScreenshots").checked,
    };
  }

  let settingsBootstrapped = false;
  function applySettingsObject(cfg) {
    const prev = state.settings;
    const previousPoll = prev.ui_event_poll_ms;
    const next = Object.assign({}, DEFAULT_SETTINGS, cfg || {});
    const planSettingsChanged = [
      "adb_path", "default_device_serial", "recovery_mode",
      "recovery_max_retries", "recovery_timeout_s", "auto_insert_launch", "zero_diamond_guard",
    ].some((k) => next[k] !== prev[k]);
    const defaultSerialChanged = !settingsBootstrapped || next.default_device_serial !== prev.default_device_serial;
    state.settings = next;
    settingsBootstrapped = true;
    if (state.pollTimer && previousPoll !== next.ui_event_poll_ms) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
      startPolling();
    }
    state.langPref = next.lang;
    state.themePref = next.theme;
    if (defaultSerialChanged && !isLocked()) {
      state.deviceSerial = next.default_device_serial || "";
    }
    if (planSettingsChanged && !isLocked()) {
      invalidateConfirmation();
    }
    const adbInp = document.getElementById("adbPathInput");
    if (adbInp) adbInp.value = next.adb_path || "";
    applyI18n();
  }

  async function persistSettings(patch) {
    if (!bridge()) {
      applySettingsObject(Object.assign({}, state.settings, patch));
      toast(t("toast.saved"), "ok");
      return { ok: true, settings: state.settings };
    }
    const cadenceChanged = patch.script_capture_interval_ms &&
      patch.script_capture_interval_ms !== state.settings.script_capture_interval_ms;
    const res = await bridge().save_settings(patch);
    if (res.ok) {
      if (cadenceChanged && isLocked()) await bridge().set_live_cadence(patch.script_capture_interval_ms);
      const sourceChanged = ["adb_path", "default_device_serial", "capture_mode", "mumu_vm_index"]
        .some(key => res.settings[key] !== state.settings[key]);
      if (sourceChanged && state.monitorActive && !isLocked()) await stopPreview();
      applySettingsObject(res.settings);
      const modal = document.getElementById("settingsModal");
      if (modal && !modal.classList.contains("hidden")) syncSettingsForm();
      toast(t("toast.saved"), "ok");
    } else {
      toast(`${t("toast.error")}: ${res.error || ""}`, "err");
    }
    return res;
  }

  function openModal(id) {
    const el = document.getElementById(id);
    if (el) el.classList.remove("hidden");
  }

  function closeModal(id) {
    const el = document.getElementById(id);
    if (el) el.classList.add("hidden");
  }

  function closeAllModals() {
    document.querySelectorAll(".modal-backdrop").forEach((el) => el.classList.add("hidden"));
  }

  function switchSettingsTab(name) {
    document.querySelectorAll(".settings-tab").forEach((b) => b.classList.toggle("active", b.getAttribute("data-stab") === name));
    document.querySelectorAll(".settings-pane").forEach((p) => p.classList.toggle("hidden", p.getAttribute("data-spane") !== name));
  }

  function invalidatePendingConfirmation() {
    draftAuth.invalidatePendingConfirmation({ preserveResults: true });
  }

  let validationVersion = 0;
  async function validateLive() {
    invalidatePendingConfirmation();
    const api = bridge();
    if (!api) return { ok: true, digest: "" };
    const isDraft = state.mode === "live";
    const request = ++validationVersion;
    const res = await api.validate_plan(buildRawPlan(false), Boolean(state.settings.auto_insert_launch), isDraft);
    if (request !== validationVersion) return {ok:false};
    state.issues = res.issues || [];
    renderInspector();
    return res;
  }

  function switchTab(tab) {
    const isParams = tab === "params";
    document.getElementById("tabParams").classList.toggle("active", isParams);
    document.getElementById("tabEvidence").classList.toggle("active", !isParams);
    document.getElementById("inspectorBody").classList.toggle("hidden", !isParams);
    document.getElementById("evidenceBody").classList.toggle("hidden", isParams);
    if (!isParams) renderEvidence();
  }

  function ingestPollSnapshot(snap, expectedRunId) {
    return logPoller.ingestPollSnapshot(snap, expectedRunId);
  }

  async function refreshPendingAlert(api) {
    if (!api || !api.get_pending) return;
    try {
      const p = await api.get_pending();
      const count = (p && typeof p.count === "number") ? p.count : 0;
      const prev = state.prevPendingCount || 0;
      state.prevPendingCount = count;
      if (prev === 0 && count > 0) {
        const firstOp = (p.items && p.items[0] && p.items[0].operation_id) ? ` (${p.items[0].operation_id})` : "";
        toast(`${t("toast.pending_detected")}${firstOp}`, "err");
      }
    } catch (_) {}
  }

  async function pollUntilDrained(api, expectedRunId) {
    return logPoller.pollUntilDrained(api, expectedRunId);
  }

  window.__muvLogPoller = {
    pollUntilDrained,
    ingestPollSnapshot,
    reset: logPoller.reset,
    getState: logPoller.getState,
  };

  let logPollInFlight = false;
  async function startPolling() {
    if (state.pollTimer) return;
    const pollMs = Math.max(80, Math.min(2000, Number(state.settings.ui_event_poll_ms) || 150));
    state.pollTimer = setInterval(async () => {
      const api = bridge();
      if (!api || logPollInFlight) return;
      logPollInFlight = true;
      const targetRunId = state.activeRunId;
      let snap;
      let anyAdded = 0;
      let statusChanged = false;
      try {
        snap = await api.poll_state(state.lastSeq);
        const r = ingestPollSnapshot(snap, targetRunId);
        if (r.ignored) return;
        anyAdded += r.added;
        statusChanged = r.statusChanged;
        // T10: On terminal status, drain ALL remaining event pages before clearing timer!
        if (!isLocked() && snap.has_more && !r.stalled) {
          let guard = 0;
          while (snap.has_more && guard < 50) {
            guard += 1;
            const more = await api.poll_state(state.lastSeq);
            const mr = ingestPollSnapshot(more, targetRunId);
            if (mr.ignored || mr.stalled) break;
            anyAdded += mr.added;
            snap = more;
          }
        }
      } finally {
        logPollInFlight = false;
      }
      if (statusChanged) renderStatus();
      else document.getElementById("elapsedText").textContent = (state.elapsedMs / 1000).toFixed(1) + "s";
      if (statusChanged || anyAdded) renderQueue();
      if ((anyAdded || statusChanged) && !document.getElementById("evidenceBody").classList.contains("hidden")) {
        renderEvidence();
      }
      if (!isLocked() && state.pollTimer) {
        clearInterval(state.pollTimer);
        state.pollTimer = null;
        if (bridge()) {
          state.history = await bridge().get_run_history();
          await refreshPendingAlert(bridge());
        }
      }
    }, pollMs);
  }

  function resetRunView(runId) {
    state.activeRunId = runId || "";
    state.lastSeq = state.elapsedMs = state.totalEvents = state.logUnread = 0;
    state.seenEventSeqs = new Set();
    state.logGapWarning = "";
    state.results = {};
    state.events = [];
    state.currentPage = {page:"", state:"running", fields:{}, evidence:[]};
  }

  async function handleStart() {
    if (isLocked()) return;
    const api = bridge();
    if (!api) return;
    const val = await validateLive();
    if (!val.ok) {
      toast(t("toast.error"), "err");
      return;
    }
    if (state.mode === "live") {
      const signedPlan = buildRawPlan(true);
      const signedVal = await api.validate_plan(signedPlan, Boolean(state.settings.auto_insert_launch), false);
      if (!signedVal.ok) {
        state.issues = signedVal.issues || [];
        renderInspector();
        toast(t("toast.error"), "err");
        return;
      }
      const cs = signedVal.confirmation_summary || {};
      const lines = [
        `模式: ${cs.mode || "live"}`,
        `匿名账号: ${cs.anon_account_id || "(默认本地)"}`,
        `目标区服: ${cs.region || "(未指定)"}`,
        `设备: ${cs.device_serial || "-"}`,
        `队列顺序: ${(cs.tasks || []).join(" → ")}`,
      ];
      if (cs.quest_max_cap) lines.push(`上限提醒: 主线无限推关本次最多 ${cs.quest_max_cap} 次`);
      if (Array.isArray(cs.limited_tasks) && cs.limited_tasks.length) {
        lines.push(`受限项: ${cs.limited_tasks.join("；")}`);
      }
      const summaryEl = document.getElementById("confirmSummary");
      if (summaryEl) {
        summaryEl.textContent = lines.join("\n") + "\n\n" + JSON.stringify(signedVal.plan, null, 2);
      }
      document.getElementById("confirmAccountChk").checked = false;
      document.getElementById("btnConfirmGo").disabled = true;
      openModal("confirmModal");
      draftAuth.setPendingConfirmation(signedPlan, signedVal.digest);
      return;
    }
    const res = await api.start_run(buildRawPlan(), "", Boolean(state.settings.auto_insert_launch));
    if (res.ok) {
      state.runStatus = "running";
      resetRunView(res.run_id || "");
      switchTab("evidence");
      renderStatus();
      renderQueue();
      startPolling();
    } else {
      toast(`${t("toast.error")}: ${res.error || ""}`, "err");
    }
  }

  async function handleStop() {
    const api = bridge();
    if (!api) return;
    state.runStatus = "stopping";
    renderStatus();
    const res = await api.stop_run("ui_stop");
    state.runStatus = res.status || "stopped";
    renderStatus();
    renderQueue();
    await refreshPendingAlert(api);
  }

  async function refreshProfiles() {
    if (bridge()) state.profiles = await bridge().list_profiles();
    renderPresets();
    const box = document.getElementById("profilesListBox");
    if (!box) return;
    box.innerHTML = "";
    if (!state.profiles.length) {
      box.innerHTML = `<div class="field-note">${t("profiles.empty")}</div>`;
      return;
    }
    state.profiles.forEach((pf) => {
      const card = document.createElement("div");
      card.className = "field";
      const qLen = (pf.plan && Array.isArray(pf.plan.queue)) ? pf.plan.queue.length : 0;
      card.innerHTML = `
        <div class="field-head">
          <span>★ ${pf.name}</span>
          <span class="badge">${(pf.plan && pf.plan.mode) || "replay"} · ${qLen}</span>
        </div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">
          <button class="btn btn-sm btn-accent" data-p="load">${t("btn.load")}</button>
          <button class="btn btn-sm" data-p="dup">${t("btn.dup")}</button>
          <input type="text" data-p="rename-inp" placeholder="${t("profiles.rename_placeholder")}" style="width:120px" />
          <button class="btn btn-sm" data-p="rename">${t("btn.rename")}</button>
          <button class="btn btn-sm btn-danger" data-p="del">${t("btn.del")}</button>
        </div>`;
      card.querySelector('[data-p="load"]').addEventListener("click", () => {
        loadProfileByName(pf.name);
        closeModal("profilesModal");
      });
      card.querySelector('[data-p="dup"]').addEventListener("click", async () => {
        if (!bridge()) return;
        const r = await bridge().duplicate_profile(pf.name, "");
        toast(r.ok ? t("toast.profile_duplicated") : `${t("toast.error")}: ${r.error || ""}`, r.ok ? "ok" : "err");
        await refreshProfiles();
      });
      card.querySelector('[data-p="rename"]').addEventListener("click", async () => {
        if (!bridge()) return;
        const newName = card.querySelector('[data-p="rename-inp"]').value.trim();
        const r = await bridge().rename_profile(pf.name, newName);
        toast(r.ok ? t("toast.profile_renamed") : `${t("toast.error")}: ${r.error || ""}`, r.ok ? "ok" : "err");
        if (r.ok) await refreshProfiles();
      });
      card.querySelector('[data-p="del"]').addEventListener("click", async () => {
        if (!bridge()) return;
        const r = await bridge().delete_profile(pf.name);
        toast(r.ok ? t("toast.profile_deleted") : `${t("toast.error")}: ${r.error || ""}`, r.ok ? "ok" : "err");
        await refreshProfiles();
      });
      box.appendChild(card);
    });
  }

  function cleanAdbPath(value) {
    return String(value || "").trim().replace(/^(["'])(.+)\1$/, "$2").trim();
  }

  function inferMuMuVmIndex(serial, adbPath) {
    if (!/mumu/i.test(String(adbPath || ""))) return null;
    const m = /^127\.0\.0\.1:(\d+)$/.exec(String(serial || "").trim());
    if (!m) return null;
    const port = parseInt(m[1], 10);
    if (port < 16384 || (port - 16384) % 32 !== 0) return null;
    const idx = (port - 16384) / 32;
    return (idx >= 0 && idx <= 15) ? idx : null;
  }

  let scanId = 0;
  async function refreshDevices() {
    if (!bridge()) return;
    const scan = ++scanId;
    const input = document.getElementById("adbPathInput");
    const adbPath = cleanAdbPath(input.value);
    const devs = await bridge().list_devices(adbPath);
    const env = await bridge().check_environment("");
    if (scan !== scanId || cleanAdbPath(input.value) !== adbPath) return;
    const box = document.getElementById("deviceListBox");
    box.innerHTML = "";
    if (!devs.devices || !devs.devices.length) {
      const note = document.createElement("div");
      note.className = "field-note";
      note.textContent = devs.error || t("device.empty");
      box.appendChild(note);
    } else {
      devs.devices.forEach((d) => {
        const card = document.createElement("div");
        card.className = "queue-card" + (state.deviceSerial === d.serial ? " selected" : "");
        const stCls = d.online ? "badge-green" : "badge-amber";
        const stTxt = d.online ? t("device.online") : t("device.offline");
        card.innerHTML = `<div class="card-meta"><div class="card-title"><span class="badge ${stCls}">${stTxt}</span></div><div class="card-sub"></div></div><button class="btn btn-sm">${t("btn.select")}</button>`;
        card.querySelector(".card-title").prepend(`${d.serial} (${d.model || d.state}) `);
        card.querySelector(".card-sub").textContent = d.state;
        card.querySelector("button").disabled = !d.online || isLocked();
        card.querySelector("button").addEventListener("click", async () => {
          if (isLocked() || !d.online) return;
          if (scan !== scanId || cleanAdbPath(input.value) !== adbPath) return refreshDevices();
          const chosenAdb = devs.adb_path || adbPath;
          const patch = { adb_path: chosenAdb, default_device_serial: d.serial };
          const vmIdx = inferMuMuVmIndex(d.serial, chosenAdb);
          if (vmIdx !== null) patch.mumu_vm_index = vmIdx;
          const saved = await persistSettings(patch);
          if (!saved.ok) return;
          renderStatus();
          toast(t("toast.device_selected"), "ok");
          refreshDevices();
        });
        box.appendChild(card);
      });
    }
    document.getElementById("envStatusBox").textContent = JSON.stringify(env, null, 2);
  }

  async function openPendingModal() {
    if (!bridge()) return;
    state.pending = await bridge().get_pending();
    renderPendingBanner();
    const box = document.getElementById("pendingListBox");
    box.innerHTML = "";
    const items = state.pending.items || [];
    if (!items.length) {
      box.innerHTML = `<div class="field-note">${t("pending.empty")}</div>`;
    } else {
      items.forEach((it) => {
        const card = document.createElement("div");
        card.className = "field";
        card.innerHTML = `<div class="field-head"><span>${it.operation_id}</span><span class="badge badge-amber">${it.status}</span></div><div class="field-note">${it.task_kind}:${it.target} · pre=${it.pre_evidence}</div><div style="display:flex;gap:6px"><button class="btn btn-sm" data-d="CONFIRMED">${t("btn.resolve_confirm")}</button><button class="btn btn-sm" data-d="REJECTED">${t("btn.resolve_reject")}</button></div>`;
        card.querySelectorAll("button").forEach((b) => {
          b.addEventListener("click", async () => {
            const reason = (document.getElementById("pendingReasonInput").value || "").trim();
            const evidenceEl = document.getElementById("pendingEvidenceInput");
            const evidence = evidenceEl ? (evidenceEl.value || "").trim() : "";
            const r = await bridge().resolve_pending(it.operation_id, b.getAttribute("data-d"), reason, evidence, it.version);
            if (!r.ok) toast(`${t("toast.error")}: ${r.error || ""}`, "err");
            await openPendingModal();
          });
        });
        box.appendChild(card);
      });
    }
    openModal("pendingModal");
  }

  async function refreshExportPreview() {
    if (!bridge()) return;
    const preview = await bridge().export_diagnostics("", true);
    document.getElementById("exportPreviewBox").textContent = JSON.stringify(preview, null, 2);
  }

  async function openHistoryModal() {
    if (bridge()) state.history = await bridge().get_run_history();
    const box = document.getElementById("historyListBox");
    box.innerHTML = "";
    if (!state.history.length) {
      box.innerHTML = `<div class="field-note">${t("history.empty")}</div>`;
    } else {
      state.history.forEach((h) => {
        const card = document.createElement("div");
        card.className = "field";
        const cls = h.status === "done" ? "badge-green" : (h.status === "error" ? "badge-red" : "badge-amber");
        card.innerHTML = `<div class="field-head"><span>${h.run_id} · ${h.mode}</span><span class="badge ${cls}">${h.status}</span></div><div class="field-note">${h.finished_at || ""} · ${(h.elapsed_ms / 1000).toFixed(1)}s · ${t("summary.events")}: ${h.total_events || 0} ${h.error ? "· " + h.error : ""}</div>`;
        box.appendChild(card);
      });
    }
    openModal("historyModal");
  }

  async function bootWithBridge() {
    const api = bridge();
    if (!api) {
      applyI18n();
      return;
    }
    const boot = await api.get_bootstrap();
    state.version = boot.version || "";
    state.catalog = boot.catalog || FALLBACK_CATALOG;
    state.profiles = boot.profiles || [];
    state.history = boot.history || [];
    state.paths = boot.paths || state.paths;
    state.pending = boot.pending || { ok: true, count: 0, items: [] };
    document.getElementById("versionTag").textContent = `v${boot.version}`;
    applySettingsObject(boot.settings || DEFAULT_SETTINGS);
    loadPresetByKey(boot.default_preset || "launch_replay");
    renderPendingBanner();
  }

  function wireEvents() {
    document.getElementById("btnLibToggle").addEventListener("click", () => {
      document.getElementById("libraryPanel").classList.toggle("open");
    });
    document.getElementById("taskSearch").addEventListener("input", renderLibrary);
    document.getElementById("presetSelect").addEventListener("change", (ev) => {
      const val = ev.target.value;
      if (val.startsWith("preset:")) loadPresetByKey(val.slice(7), true);
      else if (val.startsWith("profile:")) loadProfileByName(val.slice(8));
    });
    ["modeReplay", "modeObserve", "modeLive"].forEach((id) => {
      document.getElementById(id).addEventListener("click", (ev) => {
        if (isLocked()) return;
        state.mode = ev.currentTarget.getAttribute("data-mode");
        invalidateConfirmation();
        renderQueue();
        renderStatus();
        validateLive();
      });
    });
    document.getElementById("langSelect").addEventListener("change", async (ev) => {
      await persistSettings({ lang: ev.target.value });
    });
    document.getElementById("btnTheme").addEventListener("click", async () => {
      const next = state.theme === "light" ? "dark" : "light";
      await persistSettings({ theme: next });
    });
    document.getElementById("btnSettings").addEventListener("click", () => {
      syncSettingsForm();
      openModal("settingsModal");
    });
    document.getElementById("btnCloseSettings").addEventListener("click", () => closeModal("settingsModal"));
    document.getElementById("btnCancelSettings").addEventListener("click", () => closeModal("settingsModal"));
    document.getElementById("btnSaveSettings").addEventListener("click", async () => {
      const r = await persistSettings(readSettingsForm());
      if (r.ok) closeModal("settingsModal");
    });
    document.getElementById("btnResetSettings").addEventListener("click", async () => {
      if (!bridge()) {
        applySettingsObject(DEFAULT_SETTINGS);
        syncSettingsForm();
        toast(t("toast.reset"), "ok");
        return;
      }
      const r = await bridge().reset_settings();
      if (r.ok) {
        if (state.monitorActive && !isLocked()) await stopPreview();
        applySettingsObject(r.settings);
        syncSettingsForm();
        toast(t("toast.reset"), "ok");
      }
    });
    document.querySelectorAll(".settings-tab").forEach((btn) => {
      btn.addEventListener("click", () => switchSettingsTab(btn.getAttribute("data-stab")));
    });

    document.getElementById("btnStart").addEventListener("click", handleStart);
    document.getElementById("btnStop").addEventListener("click", handleStop);
    document.getElementById("tabParams").addEventListener("click", () => switchTab("params"));
    document.getElementById("tabEvidence").addEventListener("click", () => switchTab("evidence"));
    document.getElementById("logFilter").addEventListener("input", renderEvidence);
    document.querySelectorAll("[data-logtab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.activeLogTab = btn.getAttribute("data-logtab");
        document.querySelectorAll("[data-logtab]").forEach((b) => b.classList.toggle("active", b === btn));
        renderEvidence();
      });
    });
    document.getElementById("btnLogPause").addEventListener("click", () => {
      state.logPaused = !state.logPaused;
      if (!state.logPaused) state.logUnread = 0;
      document.getElementById("btnLogPause").textContent = state.logPaused ? t("log.btn.resume") : t("log.btn.pause");
      renderEvidence();
    });
    document.getElementById("btnMonToggle").addEventListener("click", async () => {
      const api = bridge();
      if (!api) return;
      if (state.monitorActive) {
        await stopPreview();
      } else {
        const serial = state.deviceSerial || state.settings.default_device_serial || "";
        if (!serial) {
          toast(t("mon.no_device"), "err");
          return;
        }
        const snap = await api.start_monitor(serial, state.settings.adb_path || "", state.settings.preview_max_fps || 30);
        if (snap.ok) {
          renderMonitor(snap);
          startMonitorPolling();
        } else {
          toast(`${t("toast.error")}: ${snap.error || ""}`, "err");
        }
      }
    });
    document.getElementById("btnMonPause").addEventListener("click", async () => {
      const api = bridge();
      const next = !state.monitorPaused;
      if (!api || !state.monitorActive) return;
      const result = await api.set_monitor_paused(next);
      if (!result.ok) return;
      state.monitorPaused = result.paused;
      stopMonitorPolling();
      startMonitorPolling();
      document.getElementById("btnMonPause").textContent = next ? t("mon.btn.resume") : t("mon.btn.pause");
    });
    document.getElementById("btnMonParse").addEventListener("click", async () => {
      const api = bridge();
      if (!api || !api.parse_monitor_frame) return;
      const generation = monitorGeneration;
      const res = await api.parse_monitor_frame();
      if (generation !== monitorGeneration) return;
      if (res.ok) {
        state.currentPage = {
          page: res.page || "unknown",
          state: "confirmed",
          frame_id: res.frame_id,
          overlay: null,
          tab: null,
          fields: {},
          missing_signals: [],
          conflict_signals: [],
          evidence: res.texts || [],
        };
        if (state.monitorLastFrameId === res.frame_id && Array.isArray(res.boxes)) drawOverlayBoxes(res.boxes);
        switchTab("evidence");
        renderEvidence();
        toast(`${t("mon.parse_ok")} #${res.frame_id}`, "ok");
      } else {
        toast(`${t("toast.error")}: ${res.error || ""}`, "err");
      }
    });
    document.getElementById("btnMonPopout").addEventListener("click", async () => {
      const api = bridge();
      if (!api || !api.open_popout_monitor) return;
      const res = await api.open_popout_monitor();
      if (!res.ok) toast(`${t("toast.error")}: ${res.error || ""}`, "err");
    });
    document.getElementById("btnMonCollapse").addEventListener("click", () => {
      state.monitorCollapsed = !state.monitorCollapsed;
      document.getElementById("monBody").classList.toggle("hidden", state.monitorCollapsed);
      document.getElementById("btnMonCollapse").textContent = state.monitorCollapsed ? t("mon.btn.expand") : t("mon.btn.collapse");
    });
    document.querySelectorAll("#cadenceQuickGroup button").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const ms = parseInt(btn.getAttribute("data-interval"), 10) || 250;
        const api = bridge();
        if (api && api.set_live_cadence) {
          const res = await api.set_live_cadence(ms);
          if (res.ok) {
            state.settings.script_capture_interval_ms = res.interval_ms;
            if (res.forwarded) return;
            document.querySelectorAll("#cadenceQuickGroup button").forEach((b) => {
              b.classList.toggle("active", Number(b.getAttribute("data-interval")) === res.interval_ms);
            });
            toast(`${t("cadence.label")}: ${res.interval_ms}ms`, "ok");
          }
        } else {
          state.settings.script_capture_interval_ms = ms;
          document.querySelectorAll("#cadenceQuickGroup button").forEach((b) => b.classList.toggle("active", b === btn));
        }
      });
    });
    document.getElementById("btnCopyLog").addEventListener("click", async () => {
      const box = state.activeLogTab === "evidence"
        ? document.getElementById("evidenceDetailBox")
        : state.activeLogTab === "page"
          ? (document.getElementById("pageContentBox") || document.getElementById("evidenceLog"))
          : document.getElementById("evidenceLog");
      const text = box ? box.textContent : "";
      if (!navigator.clipboard || !navigator.clipboard.writeText) {
        toast(t("toast.copy_failed"), "err");
        return;
      }
      try {
        await navigator.clipboard.writeText(text);
        toast(t("toast.copied"), "ok");
      } catch (_) {
        toast(t("toast.copy_failed"), "err");
      }
    });
    document.getElementById("confirmAccountChk").addEventListener("change", (ev) => {
      document.getElementById("btnConfirmGo").disabled = !ev.target.checked;
    });
    document.getElementById("btnCancelConfirm").addEventListener("click", () => closeModal("confirmModal"));
    document.getElementById("btnConfirmGo").addEventListener("click", async () => {
      closeModal("confirmModal");
      if (!bridge()) return;
      const planToRun = state.pendingConfirmPlan || buildRawPlan(true);
      const digestToRun = state.pendingConfirmDigest;
      const res = await bridge().start_run(planToRun, digestToRun, Boolean(state.settings.auto_insert_launch));
      if (res.ok) {
        state.runStatus = "running";
        resetRunView(res.run_id || "");
        switchTab("evidence");
        renderStatus();
        renderQueue();
        startPolling();
      } else {
        state.runStatus = "error";
        renderStatus();
        toast(`${t("toast.error")}: ${res.error || ""}`, "err");
      }
    });

    // Profile Manager (no browser prompt())
    document.getElementById("btnSaveProfile").addEventListener("click", async () => {
      openModal("profilesModal");
      await refreshProfiles();
      document.getElementById("profileNameInput").focus();
    });
    document.getElementById("btnManageProfiles").addEventListener("click", async () => {
      openModal("profilesModal");
      await refreshProfiles();
    });
    document.getElementById("btnCloseProfiles").addEventListener("click", () => closeModal("profilesModal"));
    document.getElementById("btnProfileSaveNew").addEventListener("click", async () => {
      if (!bridge()) return;
      const name = document.getElementById("profileNameInput").value.trim() || "custom_plan";
      const res = await bridge().save_profile(name, buildRawPlan());
      if (res.ok) {
        document.getElementById("profileNameInput").value = "";
        toast(t("toast.profile_saved"), "ok");
        await refreshProfiles();
      } else {
        toast(`${t("toast.error")}: ${res.error || ""}`, "err");
      }
    });

    // Devices & Doctor
    document.getElementById("btnDevices").addEventListener("click", async () => {
      document.getElementById("btnLocalConnect").disabled = isLocked();
      const endpoint = document.getElementById("localEndpoint");
      if (!endpoint.value && state.deviceSerial.startsWith("127.0.0.1:")) endpoint.value = state.deviceSerial;
      openModal("devicesModal");
      await refreshDevices();
    });
    document.getElementById("btnCloseDevices").addEventListener("click", () => closeModal("devicesModal"));
    document.getElementById("btnLocalConnect").addEventListener("click", async (event) => {
      if (!bridge() || isLocked()) return;
      const button = event.currentTarget;
      const input = document.getElementById("localEndpoint");
      const path = cleanAdbPath(document.getElementById("adbPathInput").value);
      button.disabled = true;
      try {
        const result = await bridge().connect_local_device(input.value.trim(), path);
        if (!result.ok) return toast(result.error || t("toast.error"), "err");
        input.value = result.serial;
        toast(`${t("device.online")}: ${result.serial}`, "ok");
        await refreshDevices();
      } finally {
        button.disabled = isLocked();
      }
    });
    document.getElementById("btnScanDevices").addEventListener("click", refreshDevices);
    document.getElementById("adbPathInput").addEventListener("input", () => {
      ++scanId;
      document.getElementById("deviceListBox").replaceChildren();
    });
    document.getElementById("btnDoctorOffline").addEventListener("click", async () => {
      if (!bridge()) return;
      const res = await bridge().run_doctor("offline", "", "");
      document.getElementById("envStatusBox").textContent = JSON.stringify(res, null, 2);
      toast(res.ok ? t("toast.doctor_ok") : t("toast.error"), res.ok ? "ok" : "err");
    });
    document.getElementById("btnDoctorObserve").addEventListener("click", async () => {
      if (!bridge()) return;
      const adbPath = cleanAdbPath(document.getElementById("adbPathInput").value);
      const res = await bridge().run_doctor("observe", adbPath, state.deviceSerial);
      document.getElementById("envStatusBox").textContent = JSON.stringify(res, null, 2);
      toast(res.ok ? t("toast.doctor_observe_ok") : t("toast.error"), res.ok ? "ok" : "err");
    });

    // Pending
    document.getElementById("btnReviewPending").addEventListener("click", openPendingModal);
    document.getElementById("btnClosePending").addEventListener("click", () => closeModal("pendingModal"));

    // Import
    document.getElementById("btnImport").addEventListener("click", () => openModal("importModal"));
    document.getElementById("btnCloseImport").addEventListener("click", () => closeModal("importModal"));
    document.getElementById("btnImportPreview").addEventListener("click", async () => {
      if (!bridge()) return;
      const res = await bridge().import_legacy_preview(document.getElementById("importPathInput").value);
      document.getElementById("importDiffBox").textContent = JSON.stringify(res, null, 2);
    });
    document.getElementById("btnImportSave").addEventListener("click", async () => {
      if (!bridge()) return;
      const name = document.getElementById("importSaveName").value || "imported_plan";
      const res = await bridge().import_legacy_save(name, document.getElementById("importPathInput").value);
      document.getElementById("importDiffBox").textContent = JSON.stringify(res, null, 2);
      if (res.ok) {
        toast(t("toast.profile_saved"), "ok");
        await refreshProfiles();
      } else {
        toast(t("toast.error"), "err");
      }
    });

    // Export Diagnostics Modal
    document.getElementById("btnExport").addEventListener("click", async () => {
      openModal("exportModal");
      await refreshExportPreview();
    });
    document.getElementById("btnCloseExport").addEventListener("click", () => closeModal("exportModal"));
    document.getElementById("btnExportRefresh").addEventListener("click", refreshExportPreview);
    document.getElementById("btnExportZip").addEventListener("click", async () => {
      if (!bridge()) return;
      const res = await bridge().export_diagnostics("", false);
      document.getElementById("exportPreviewBox").textContent = JSON.stringify(res, null, 2);
      toast(t("toast.exported"), "ok");
    });

    // Run History Modal
    document.getElementById("btnHistory").addEventListener("click", openHistoryModal);
    document.getElementById("btnCloseHistory").addEventListener("click", () => closeModal("historyModal"));

    // Backdrop click & Escape key close for standard modals
    document.querySelectorAll('.modal-backdrop[data-close-backdrop="true"]').forEach((bd) => {
      bd.addEventListener("click", (ev) => { if (ev.target === bd) bd.classList.add("hidden"); });
    });
    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") closeAllModals();
    });
    if (window.matchMedia) {
      const mq = window.matchMedia("(prefers-color-scheme: dark)");
      if (mq.addEventListener) mq.addEventListener("change", () => { if (state.themePref === "system") applyThemeAndScale(); });
    }
  }

  // Expose lightweight state hook for automated WebView2 UI checks
  window.__STUDIO_DEBUG__ = {
    getState: () => ({
      lang: state.lang,
      langPref: state.langPref,
      theme: state.theme,
      themePref: state.themePref,
      mode: state.mode,
      caseName: state.caseName,
      taskCount: (state.catalog.tasks || []).length,
      queueLen: state.queue.length,
      queueSnapshot: JSON.parse(JSON.stringify(state.queue)),
      runStatus: state.runStatus,
    }),
    getSettings: () => JSON.parse(JSON.stringify(state.settings)),
    saveSettings: (patch) => persistSettings(patch),
    setLang: (lang) => { state.langPref = lang; applyI18n(); },
    setTheme: (theme) => { state.themePref = theme; applyThemeAndScale(); },
    openModal: (id) => {
      if (id === "settingsModal") syncSettingsForm();
      openModal(id);
    },
    switchSettingsTab,
    closeModals: closeAllModals,
    getDraftAuthState: () => draftAuth.getPendingConfirmation(),
    getLocalizedSample: () => {
      const firstLib = document.querySelector("#libraryList .card-title");
      const firstPreset = document.querySelector("#presetSelect option");
      return {
        lang: state.lang,
        btnSettings: document.getElementById("btnSettings").textContent,
        btnHistory: document.getElementById("btnHistory").textContent,
        btnStart: document.getElementById("btnStart").textContent,
        btnStop: document.getElementById("btnStop").textContent,
        firstTaskTitle: firstLib ? firstLib.textContent : "",
        firstPresetTitle: firstPreset ? firstPreset.textContent : "",
      };
    },
  };

  wireEvents();
  if (window.pywebview && window.pywebview.api) {
    bootWithBridge();
  } else {
    window.addEventListener("pywebviewready", bootWithBridge);
    applyI18n();
  }
})();
