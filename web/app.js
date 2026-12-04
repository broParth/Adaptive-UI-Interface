/* Adaptive UI — dashboard page logic.
   Data arrives from the engine via window.app.update(snapshot) (~5 Hz).
   Actions go back through window.pywebview.api. */
(function () {
  "use strict";

  const INTRO_MS = 2100;
  const STATE_NAMES = {
    FOCUS: "Focus", BROWSING: "Browsing", ACTIVE: "Active",
    ASSIST: "Assist", IDLE: "Idle", PAUSED: "Paused",
  };
  const TOASTS = {
    clear_log: "Log cleared",
    copy_log: "Log copied to the clipboard",
    reset_calibration: "Calibration reset to defaults",
  };

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const body = document.body;

  // ─── Small helpers ─────────────────────────────────────────────────────

  const setText = (el, text) => { if (el && el.textContent !== text) el.textContent = text; };

  function fmtDuration(seconds) {
    const s = Math.max(0, Math.floor(seconds || 0));
    if (s < 60) return `${s}s`;
    if (s < 3600) return `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, "0")}s`;
    return `${Math.floor(s / 3600)}h ${String(Math.floor((s % 3600) / 60)).padStart(2, "0")}m`;
  }

  function fmtNumber(value, digits) {
    return value === null || value === undefined ? "–" : Number(value).toFixed(digits);
  }

  function api() {
    return window.pywebview && window.pywebview.api;
  }

  let toastTimer = null;
  function toast(message) {
    const el = $("#toast");
    el.textContent = message;
    el.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove("show"), 2200);
  }

  const store = {
    get(key) { try { return localStorage.getItem(key); } catch (e) { return null; } },
    set(key, value) { try { localStorage.setItem(key, value); } catch (e) { /* ignore */ } },
  };

  // ─── Intro ─────────────────────────────────────────────────────────────

  let introDone = false;
  function finishIntro() {
    if (introDone) return;
    introDone = true;
    body.classList.remove("booting");
    window.removeEventListener("keydown", finishIntro);
    window.removeEventListener("pointerdown", finishIntro);
  }

  function startIntro(play) {
    const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (!play || reduced) {
      body.classList.add("skip-intro");
      finishIntro();
      return;
    }
    $("#intro").classList.add("play");
    window.addEventListener("keydown", finishIntro);
    window.addEventListener("pointerdown", finishIntro);
    setTimeout(finishIntro, INTRO_MS);
  }

  // ─── Navigation ────────────────────────────────────────────────────────

  function showPage(name) {
    const page = $(`#page-${name}`);
    if (!page) return;
    $$(".page").forEach((p) => { p.hidden = p !== page; });
    $$(".nav-item").forEach((b) => {
      if (b.dataset.page === name) b.setAttribute("aria-current", "page");
      else b.removeAttribute("aria-current");
    });
    setText($("#page-title"), page.dataset.title);
    store.set("page", name);
  }

  $$(".nav-item").forEach((b) => b.addEventListener("click", () => showPage(b.dataset.page)));
  $$("[data-goto]").forEach((b) => b.addEventListener("click", () => showPage(b.dataset.goto)));

  // ─── Commands ──────────────────────────────────────────────────────────

  $$("[data-command]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const name = btn.dataset.command;
      if (btn.dataset.confirm && !window.confirm(btn.dataset.confirm)) return;
      const a = api();
      if (!a) { toast("Not connected to the engine"); return; }
      const result = await a.command(name);
      if (result && result.ok && TOASTS[name]) toast(TOASTS[name]);
    });
  });

  const introSwitch = $("#setting-play-intro");
  introSwitch.addEventListener("change", async () => {
    const a = api();
    if (!a) return;
    const result = await a.set_setting("play_intro", introSwitch.checked);
    if (!result.ok) { introSwitch.checked = !introSwitch.checked; toast("Couldn't save that setting"); }
  });

  // ─── Rendering ─────────────────────────────────────────────────────────

  let lastState = null;
  let connected = false;

  function renderState(data) {
    const state = data.paused ? "PAUSED" : data.state;
    if (state !== lastState) {
      body.dataset.state = state;
      const name = $("#state-name");
      setText(name, STATE_NAMES[state] || state);
      if (lastState !== null) {
        name.classList.remove("glint");
        void name.offsetWidth; // restart the animation
        name.classList.add("glint");
      }
      lastState = state;
    }
    setText($("#state-reason"), data.paused ? "Monitoring is paused, so nothing is being measured" : capitalise(data.reason));
    setText($("#state-duration"), data.paused ? "–" : fmtDuration(data.state_duration));
    setText($("#transition-count"), String(data.transition_count));
  }

  // Engine reasons name states in capitals ("below ACTIVE and FOCUS thresholds");
  // show them the way the interface names them everywhere else.
  function capitalise(text) {
    if (!text) return "";
    const named = text.replace(/\b(FOCUS|BROWSING|ACTIVE|ASSIST|IDLE)\b/g, (m) => STATE_NAMES[m]);
    return named.charAt(0).toUpperCase() + named.slice(1);
  }

  function renderStatus(data) {
    const monitor = $("#monitor-status");
    monitor.className = "status " + (data.paused ? "paused" : "on");
    setText($(".text", monitor), data.paused ? "Monitoring paused" : "Monitoring");

    const pauseBtn = $("#pause-btn");
    const wantLabel = data.paused ? "Resume" : "Pause";
    if ($("span", pauseBtn).textContent !== wantLabel) {
      $("span", pauseBtn).textContent = wantLabel;
      $("svg", pauseBtn).innerHTML = data.paused ? '<path d="M7 5l12 7-12 7Z"/>' : '<path d="M8 5v14M16 5v14"/>';
    }
    setText($("#settings-pause"), data.paused ? "Resume monitoring" : "Pause monitoring");

    const ctx = data.context;
    const ctxEl = $("#context-status");
    if (!ctx || !ctx.app) {
      setText(ctxEl, "");
    } else if (ctx.suppress) {
      ctxEl.className = "status warn";
      setText(ctxEl, `Effects held while ${ctx.app} is ${ctx.reason === "media player" ? "playing media" : "full-screen"}`);
    } else {
      ctxEl.className = "status muted";
      setText(ctxEl, `In ${ctx.app}`);
    }
  }

  function renderRates(data) {
    const r = data.rates || {};
    $$("[data-rate]").forEach((el) => {
      const key = el.dataset.rate;
      setText(el, fmtNumber(r[key], key === "movement_per_sec" ? 0 : 1));
    });
    setText($("#idle-time"), fmtNumber(data.idle_time, 1));

    const p = data.perf || {};
    const digits = { cycle_ms: 0, work_ms: 1, cpu_percent: 1, memory_mb: 0, events_per_sec: 0 };
    $$("[data-perf]").forEach((el) => setText(el, fmtNumber(p[el.dataset.perf], digits[el.dataset.perf])));
  }

  function renderCalibration(cal) {
    if (!cal) return;
    const tag = $("#calibration-status");
    const done = cal.confidence >= 1;
    tag.className = "tag" + (done ? " done" : "");
    setText(tag, done ? "Calibrated" : `Learning ${Math.round(cal.confidence * 100)}%`);

    const host = $("#calibration");
    if (host.children.length !== cal.channels.length) {
      host.innerHTML = cal.channels.map((c) => `
        <div class="cal-row" data-key="${c.key}">
          <header><span>${c.label}</span><b></b></header>
          <div class="cal-track"><div class="cal-fill"></div><div class="cal-ref" style="left:50%"></div></div>
        </div>`).join("") + '<p class="cal-note">Dashed line is the default user. Further right means you\'re faster.</p>';
    }
    cal.channels.forEach((c) => {
      const row = $(`.cal-row[data-key="${c.key}"]`, host);
      if (!row) return;
      const digits = c.key === "movement_per_sec" ? 0 : 1;
      const text = c.typical === null
        ? "Not enough data yet"
        : `you ${fmtNumber(c.typical, digits)} vs ${fmtNumber(c.reference, digits)} ${c.unit}`;
      setText($("b", row), text);
      // Track spans 0 → 2× the reference, so the reference sits in the middle
      const pct = c.typical === null ? 0 : Math.min(100, (c.typical / (2 * c.reference)) * 100);
      $(".cal-fill", row).style.width = `${pct.toFixed(1)}%`;
    });
  }

  function chip(state) {
    return `<span class="chip" data-s="${state}">${STATE_NAMES[state] || state}</span>`;
  }

  function renderLog(log, total) {
    if (log === null || log === undefined) return; // unchanged since last snapshot
    const newestFirst = log.slice().reverse();

    const recent = $("#recent-changes");
    recent.innerHTML = newestFirst.length
      ? newestFirst.slice(0, 6).map(([ts, from, to, held]) => `
          <li><time>${ts}</time><span>${chip(from)}<span class="arrow">→</span>${chip(to)}</span>
          <span class="held">${fmtDuration(held)} in ${STATE_NAMES[from] || from}</span></li>`).join("")
      : '<li class="empty">No state changes yet</li>';

    const rows = $("#log-rows");
    rows.innerHTML = newestFirst.length
      ? newestFirst.map(([ts, from, to, held]) => `
          <tr><td>${ts}</td><td>${chip(from)}</td><td>${chip(to)}</td><td class="num">${fmtDuration(held)}</td></tr>`).join("")
      : '<tr class="empty"><td colspan="4">No state changes yet</td></tr>';

    setText($("#log-summary"), log.length
      ? `Showing the latest ${log.length} of ${total} changes this run`
      : `No changes in the log. ${total} so far this run.`);
  }

  window.app = {
    update(data) {
      connected = true;
      renderState(data);
      renderStatus(data);
      renderRates(data);
      renderCalibration(data.calibration);
      renderLog(data.log, data.transition_count);
    },
  };

  // ─── Boot ──────────────────────────────────────────────────────────────

  showPage(store.get("page") || "live");

  let booted = false;
  async function boot() {
    if (booted) return;
    booted = true;
    let play = false;
    try {
      const info = await api().startup();
      play = info.play_intro;
      introSwitch.checked = info.settings.play_intro;
    } catch (e) {
      play = false;
    }
    startIntro(play);
  }

  if (api()) boot();
  else window.addEventListener("pywebviewready", boot);
  // Opened outside the app (e.g. in a browser while designing): no engine, no intro.
  setTimeout(() => { if (!api()) { booted = true; startIntro(false); } }, 1500);
})();
