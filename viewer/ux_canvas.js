/* ux_canvas.js - the 3D view's behaviour around viewer.js and designer.js:
   easing, generate progress, the result card, the "before you print" list
   and toasts. Loaded before both, and it works when either is missing (no
   WebGL stops viewer.js at its first line; Download must still be there).

   Rules kept here:
   - Data is never eased. The design, the request, the readouts and what the
     measure tool, cage and zones read are final at once; only the drawing
     catches up.
   - Nothing moves, nothing is drawn: no frame is requested while idle. */
window.UX = window.UX || {};
(function () {
  'use strict';
  const UX = window.UX;
  const $ = id => document.getElementById(id);
  const wrap = $('canvas-wrap');

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    if (tag === 'button') e.type = 'button';
    return e;
  }
  function stored(key) { try { return localStorage.getItem(key); } catch (e) { return null; } }
  function store(key, v) { try { localStorage.setItem(key, v); } catch (e) { /* private mode */ } }
  function show(e, on) { e.style.display = on ? '' : 'none'; }

  // ---- easing ---------------------------------------------------------------
  const SLOW_MS = 40;          // a frame longer than this is worse than a jump
  const HOPELESS_MS = 180;     // counts double
  const jobs = new Map();      // channel -> { ms, step, end, t0, slow }
  let raf = 0, view = null, pressed = false;
  let slowRun = 0;
  let slowAt = Infinity;       // drawing this much took too long on this machine
  const stats = { frames: 0, ms: [] };

  const reduced = () => !!(window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches);
  // `weight` is how much has to be drawn per frame. Once a weight has proved
  // too slow, that much is not tried again; a clearly lighter model is.
  const canMove = weight => !!view && !document.hidden && !reduced() && weight < slowAt * 0.7;

  function complete(ch, job) { jobs.delete(ch); job.step(1); if (job.end) job.end(); }

  // Runs step(0..1) over `ms`. False when it was done at once instead; the
  // caller draws the frame then, exactly as it did before there was easing.
  function tween(ch, o) {
    drop(ch);
    if (!canMove(o.weight)) { o.step(1); if (o.end) o.end(); return false; }
    jobs.set(ch, { ms: o.ms, step: o.step, end: o.end, weight: o.weight, t0: 0 });
    o.step(0);
    if (!raf) raf = requestAnimationFrame(frame);
    return true;
  }
  // Is this machine too slow for it? The count goes on from one easing to the
  // next: at 300 ms a frame a whole easing is over after one or two.
  function judge(took, list) {
    const weight = Math.max(1, ...list.map(([, j]) => j.weight));
    list.forEach(([, j]) => { if (!j.t0) j.t0 = performance.now(); });
    if (took <= SLOW_MS) { slowRun = 0; return; }        // one hiccup is not a slow machine
    // The page's first frames also compile shaders: no verdict from those, but
    // a very slow one is not followed by more.
    if (stats.frames <= 4) { if (took > 400) finish(); return; }
    slowRun += took > HOPELESS_MS ? 2 : 1;
    if (slowRun > 2) { slowAt = Math.min(slowAt, weight); slowRun = 0; finish(); }
  }
  function frame(now) {
    raf = 0;
    if (!jobs.size) return;
    const began = performance.now();
    const list = [...jobs];
    view.hold(() => list.forEach(([ch, j]) => {
      if (jobs.get(ch) !== j) return;
      if (!j.t0) return;                             // first frame: shaders compile, buffers load
      const p = Math.min(1, Math.max(0, now - j.t0) / j.ms);
      if (p >= 1) complete(ch, j); else j.step(1 - Math.pow(1 - p, 3));      // ease-out
    }));
    view.flush();                                  // wait for the pixels, so the time is real
    const took = performance.now() - began;
    stats.frames++; stats.ms.push(took); if (stats.ms.length > 400) stats.ms.shift();
    judge(took, list);
    if (jobs.size && !raf) raf = requestAnimationFrame(frame);
  }
  // Jump to the end: any input, a resize, a hidden tab. One channel, or all.
  function finish(only) {
    const list = [...jobs].filter(([ch]) => !only || ch === only);
    if (!list.length) return;
    view.hold(() => list.forEach(([ch, j]) => complete(ch, j)));
    if (!jobs.size && raf) { cancelAnimationFrame(raf); raf = 0; }
  }
  // Forget it where it is: whoever calls this sets the next state itself.
  function drop(ch) { const j = jobs.get(ch); if (j) { jobs.delete(ch); if (j.end) j.end(); } }

  // Capture phase: a click measures, drags or picks on the finished picture.
  function onInput(e) {
    if (e.type === 'pointerdown') pressed = true;
    // Taking hold of the view stops it under the hand; it must not jump first.
    if (e.type !== 'keydown' && e.target && e.target.tagName === 'CANVAS' && wrap && wrap.contains(e.target)) drop('camera');
    finish();
  }
  ['pointerdown', 'keydown', 'wheel'].forEach(t => window.addEventListener(t, onInput, { capture: true, passive: true }));
  const release = () => { pressed = false; };
  ['pointerup', 'pointercancel', 'blur'].forEach(t => window.addEventListener(t, release, true));
  // A native <select> popup swallows the pointerup.
  window.addEventListener('pointermove', e => { if (pressed && e.buttons === 0) pressed = false; }, { capture: true, passive: true });
  document.addEventListener('visibilitychange', () => { if (document.hidden) finish(); });

  // A preset or another whole design: the next draft gets a fuller change.
  let appliedAt = -Infinity;
  const takeApplied = () => { const yes = performance.now() - appliedAt < 1500; appliedAt = -Infinity; return yes; };

  // ---- toasts ---------------------------------------------------------------
  // For things that went right. An error that needs an answer stays in place.
  const live = el('div', 'uxc-sr');
  live.setAttribute('role', 'status');
  live.setAttribute('aria-live', 'polite');
  const toasts = el('div', 'uxc-toasts');
  if (wrap) wrap.append(toasts, live);
  let sayTimer = 0;
  function say(text) {
    clearTimeout(sayTimer);
    live.textContent = '';                         // the same words twice are still news
    sayTimer = setTimeout(() => { live.textContent = text; }, 60);
  }

  // opts: action (button text), onAction, kind (replaces a toast of the same kind)
  UX.toast = function (text, opts) {
    const o = opts || {};
    const kind = o.kind || o.action || '';
    [...toasts.children].forEach(t => { if (kind && t.__kind === kind) t.remove(); });
    while (toasts.children.length > 1) toasts.firstChild.remove();
    const t = el('div', 'uxc-toast');
    t.__kind = kind;
    t.append(el('span', 'uxc-toast-text', text));
    let timer = 0, left = o.action ? 9000 : 5000, since = 0;
    const close = () => { clearTimeout(timer); t.remove(); };
    const run = () => { clearTimeout(timer); since = Date.now(); timer = setTimeout(close, left); };
    const pause = () => { clearTimeout(timer); left = Math.max(2000, left - (Date.now() - since)); };
    if (o.action) {
      const b = el('button', 'uxc-toast-act', o.action);
      b.addEventListener('click', () => { close(); if (o.onAction) o.onAction(); });
      t.append(b);
    }
    const x = el('button', 'uxc-x', '\u00d7');
    x.setAttribute('aria-label', 'Close message');
    x.addEventListener('click', close);
    t.append(x);
    t.addEventListener('mouseenter', pause);
    t.addEventListener('mouseleave', () => { if (!t.contains(document.activeElement)) run(); });
    t.addEventListener('focusin', pause);
    t.addEventListener('focusout', e => { if (!t.contains(e.relatedTarget)) run(); });
    t.addEventListener('keydown', e => { if (e.key === 'Escape') { e.stopPropagation(); close(); } });
    toasts.append(t);
    say(text + (o.action ? '. ' + o.action + ' is available.' : ''));
    run();
    return close;
  };

  const undo = () => { const b = $('undo-btn'); if (b && !b.disabled) b.click(); };
  // ux_start.js announces its own designs with UX.toast; this file only makes the
  // picture change more fully. The message here is for when that file is missing.
  let announced = -Infinity;
  window.addEventListener('ux:design-applied', () => { appliedAt = announced = performance.now(); });
  function designApplied(name) {
    const at = appliedAt = performance.now();
    setTimeout(() => { if (announced < at) UX.toast('"' + name + '" is on the plate', { action: 'Undo', onAction: undo }); }, 40);
  }
  // The plain list and the right-click menu work without ux_start.js too.
  const presets = $('preset-select');
  if (presets) presets.addEventListener('change', () => {
    const o = presets.options[presets.selectedIndex];
    if (presets.value !== '' && o) designApplied(o.textContent.trim());
  }, true);
  const presetMenu = $('preset-ctx-items');
  if (presetMenu) presetMenu.addEventListener('click', e => {
    const b = e.target.closest('.preset-ctx-item');
    if (b) designApplied(b.textContent.trim());
  }, true);

  const generate = () => { if (UX.generate) UX.generate(); else { const b = $('gen-btn'); if (b) b.click(); } };

  // ---- generating -----------------------------------------------------------
  // Every word and number here comes from the server's progress lines.
  const STAGES = { toolpath: 'Building the toolpath', verify: 'Checking the file against the printer\'s limits' };
  const prog = el('div', 'uxc-prog');
  prog.id = 'ux-progress';
  prog.setAttribute('role', 'group');
  prog.setAttribute('aria-label', 'Generating');
  const progTitle = el('div', 'uxc-prog-title');
  const progBar = el('div', 'uxc-prog-bar');
  progBar.setAttribute('role', 'progressbar');
  progBar.setAttribute('aria-label', 'Generate progress, estimated');
  progBar.setAttribute('aria-valuemin', '0');
  progBar.setAttribute('aria-valuemax', '100');
  const progFill = el('div', 'uxc-prog-fill');
  progBar.append(progFill);
  const progNote = el('div', 'uxc-prog-note');
  const progStop = el('button', 'btn btn-sm', 'Stop');
  progStop.id = 'ux-stop';
  const progClose = el('button', 'btn btn-sm', 'Close');
  const progFoot = el('div', 'uxc-prog-foot');
  progFoot.append(progNote, progStop, progClose);
  prog.append(progTitle, progBar, progFoot);
  show(prog, false);
  if (wrap) wrap.append(prog);

  let working = false, gotResult = false, best = 0, startedAt = 0, clock = 0, lastStage = '';
  let isReading = false;
  function stage(text, quiet) {
    if (text === lastStage) return;
    lastStage = text;
    progTitle.textContent = text;
    if (!quiet) say(text);
  }
  // viewer.js reading a file on to the canvas; its steps have no percentages.
  function reading(text, name) {
    if (working && !gotResult) return;
    isReading = true;
    prog.classList.remove('is-error');
    show(prog, true); show(progBar, false); show(progStop, false); show(progClose, false);
    stage(text, true);
    if (name) progNote.textContent = name;
  }
  function readDone() {
    isReading = false;
    if (!working && !prog.classList.contains('is-error')) show(prog, false);
  }
  function tick() {
    const s = Math.round((Date.now() - startedAt) / 1000);
    progNote.textContent = (best > 0 ? Math.round(best * 100) + '% (estimate)' : '') +
      (s >= 3 ? (best > 0 ? ', ' : '') + s + ' s so far' : '');
  }
  function setBar(frac) {
    best = Math.max(best, Math.min(0.99, frac));   // never backwards, never "done" early
    show(progBar, best > 0);
    progFill.style.transform = 'scaleX(' + best + ')';
    progBar.setAttribute('aria-valuenow', String(Math.round(best * 100)));
    tick();
  }
  function genStart() {
    working = true; gotResult = false; best = 0; startedAt = Date.now(); lastStage = '';
    [...toasts.children].forEach(t => { if (t.__kind === 'Generate again') t.remove(); });
    prog.classList.remove('is-error');
    show(prog, true); show(progClose, false); show(progBar, false);
    show(progStop, !!window.__stopGenerate);
    stage('Sending your design');
    tick();
    clearInterval(clock);
    clock = setInterval(tick, 1000);
  }
  function genEnd() {
    if (!working) return;
    working = false;
    clearInterval(clock);
    const st = $('gen-status');
    const text = st ? st.textContent : '';
    if (gotResult) { if (!isReading) show(prog, false); return; }
    if (st && st.className === 'err') return showError(text);
    if (/^Mesh expired/.test(text)) { stage('Sending your STL again'); show(progBar, false); show(progStop, false); return; }
    show(prog, false);
  }
  // The same words stay on the Generate step; from any other place they would
  // be out of sight, so they are kept here until read.
  function showError(text) {
    prog.classList.add('is-error');
    made = null;                                   // its Download button is gone as well
    if (title.textContent !== 'Opened file') show(card, false);
    lastStage = '';
    show(prog, true); show(progBar, false); show(progStop, false); show(progClose, true);
    stage('No G-code was made');
    progNote.textContent = text;
    const st = $('gen-status');
    if (!(st && st.offsetParent)) say('No G-code was made. ' + text);     // else its own live region says it
  }
  progClose.addEventListener('click', () => { show(prog, false); });
  progStop.addEventListener('click', () => { if (window.__stopGenerate) window.__stopGenerate(); });
  const genBtn = $('gen-btn'), genStatus = $('gen-status');
  if (genBtn) new MutationObserver(() => {
    if (genBtn.disabled && !working) genStart(); else if (!genBtn.disabled) genEnd();
  }).observe(genBtn, { attributes: true, attributeFilter: ['disabled'] });
  if (genStatus) new MutationObserver(() => {
    // Refusals that never reached the server, and a re-sent STL that failed.
    if (genBtn.disabled || genStatus.className !== 'err') return;
    if (/^Cannot generate/.test(genStatus.textContent) ||
        (prog.style.display !== 'none' && !gotResult && !prog.classList.contains('is-error'))) showError(genStatus.textContent);
  }).observe(genStatus, { childList: true, characterData: true, subtree: true, attributes: true, attributeFilter: ['class'] });

  // ---- result card ----------------------------------------------------------
  const card = el('section', 'uxc-result');
  card.id = 'ux-result';
  card.setAttribute('aria-labelledby', 'ux-result-title');
  const title = el('h2', 'uxc-result-title');
  title.id = 'ux-result-title';
  const fileName = el('div', 'uxc-result-file');
  const figs = el('dl', 'uxc-figs');
  const fig = {};
  [['time', 'Print time, estimated'], ['filament', 'Filament'], ['height', 'Height']].forEach(([k, label]) => {
    const d = el('div');
    fig[k] = el('dd');
    d.append(el('dt', '', label), fig[k]);
    figs.append(d);
  });
  const stale = el('div', 'uxc-stale');
  const again = el('button', 'btn btn-sm', 'Generate again');
  again.addEventListener('click', generate);
  stale.append(el('span', '', 'Out of date: the design changed after this file was made.'), again);
  const issues = el('div', 'gen-issues');
  issues.id = 'ux-result-issues';
  const actions = el('div', 'uxc-actions');
  const back = el('button', 'btn btn-block', '');
  const change = el('button', 'btn btn-block', 'Change design');
  change.id = 'ux-change-design';
  change.addEventListener('click', () => { if (window.setAppMode) window.setAppMode('design'); });
  const preBtn = el('button', 'uxc-link', 'Before you print');
  preBtn.id = 'ux-preprint-btn';
  preBtn.setAttribute('aria-controls', 'ux-preprint');
  const pre = el('div', 'uxc-pre');
  pre.id = 'ux-preprint';
  actions.append(change, preBtn);
  card.append(title, fileName, figs, stale, issues, actions, pre);
  show(card, false); show(stale, false); show(pre, false); show(back, false);

  const dl = $('dl-btn'), panel = $('mode-viewer'), statsGroup = $('stats-group');
  if (panel && dl && statsGroup) {
    const bar = panel.querySelector('.mode-bar');
    bar.after(card, statsGroup);                   // result first, then its details, then "open a file"
    actions.prepend(dl, back);
    dl.classList.remove('mt-2');
  }

  let made = null;             // the last generated file: { j, bed, printer }
  const plural = (n, w) => n + ' ' + w + (n === 1 ? '' : 's');

  function figures(o) { fig.time.textContent = o.time || 'not known'; fig.filament.textContent = o.filament || 'not known'; fig.height.textContent = o.height || 'not known'; }

  // designer.js, on a finished generate. `worst` is its own severity rule.
  function result(j, info) {
    gotResult = true;
    made = { j, bed: info.bed, printer: info.printer, filament: info.filament };
    staleNow = false;                              // designer.js corrects this right after
    const s = j.stats || {};
    drawMade();
    figures({ time: s.est_time_s > 0 ? fmt(s.est_time_s) : '', filament: s.filament_m > 0 ? s.filament_m + ' m' : '' });
    drawPre();
    show(pre, false);
    preBtn.setAttribute('aria-expanded', 'false');
    staleTold = false;
    const n = (j.issues || []).length;
    say(title.textContent + '. ' + (n ? '' : 'No warnings. ') + 'Print time about ' + fig.time.textContent + '.');
  }
  function drawMade() {
    const detail = made.j.issues_detail || [];
    const count = sev => detail.filter(d => d.severity === sev).length;
    const risks = count('danger'), warns = detail.length ? count('warn') : (made.j.issues || []).length;
    card.classList.toggle('is-danger', risks > 0);
    title.textContent = risks ? plural(risks, 'risk') + ' found. Read before you print'
      : warns ? 'G-code made, with ' + plural(warns, 'warning') : 'Your G-code is ready';
    fileName.textContent = made.j.filename;
    if (window.__renderIssueRows) window.__renderIssueRows(made.j, issues);
    show(card, true); show(issues, (made.j.issues || []).length > 0); show(preBtn, true); show(back, false); show(stale, staleNow);
    dl.classList.toggle('btn-primary', !risks);
  }
  function fmt(secs) {
    secs = Math.round(secs);
    const h = Math.floor(secs / 3600), m = Math.floor(secs % 3600 / 60);
    return h ? h + ' h ' + m + ' min' : m ? m + ' min' : secs + ' s';
  }
  // viewer.js, once a file is on the canvas: its own measured numbers.
  function loaded(name, d, generated) {
    const height = (d.maxz - d.minz).toFixed(1) + ' mm', filament = d.fil > 0 ? (d.fil / 1000).toFixed(2) + ' m' : '';
    if (generated && made) {
      if (back.style.display !== 'none') { drawMade(); show(dl, true); }
      const s = made.j.stats || {};
      figures({ time: fmt(s.est_time_s || d.segT[d.segT.length - 1]), filament, height });
      toTop();
      return;
    }
    card.classList.remove('is-danger');
    title.textContent = 'Opened file';
    fileName.textContent = name;
    figures({ time: d.estTime, filament, height });
    show(card, true); show(issues, false); show(stale, false); show(dl, false); show(preBtn, false); show(pre, false);
    show(back, !!made);
    toTop();
    if (made) back.textContent = 'Back to ' + made.j.filename;
    say('Opened ' + name);
  }
  // The panel is shared with Design and may be scrolled far down.
  function toTop() { const p = $('panel-scroll'); if (p && card.offsetParent) p.scrollTop = 0; }
  back.addEventListener('click', () => {
    if (made && window.loadGcode) window.loadGcode(made.j.filename, made.j.gcode, { bed: made.bed, generated: true, estTime: (made.j.stats || {}).est_time_s });
  });

  // ---- out of date ----------------------------------------------------------
  let staleTold = false, staleNow = false;
  function outdated(on) {
    staleNow = on;
    show(stale, on && !!made && back.style.display === 'none');
    if (!on) staleTold = false;
    else if (!staleTold && made) {
      staleTold = true;                            // once per file, not once per edit
      UX.toast('The G-code no longer matches your design', { action: 'Generate again', onAction: generate });
    }
  }

  // ---- before you print -----------------------------------------------------
  const PRE_KEY = 'ux-preprint';
  // What the file itself tells the printer to do, up to the first plastic.
  function readStart(gcode) {
    const out = { printer: null, nozzle: null, bed: null, material: null };
    const lines = String(gcode || '').slice(0, 40000).split('\n');
    const name = (lines[0] || '').match(/^;\s*(.+?) (?:continuous non-planar|.*G-code)/);
    if (name) out.printer = name[1];
    for (const raw of lines) {
      const code = raw.split(';')[0].trim().toUpperCase();
      if (/^G1 .*X.*E\d/.test(code) && out.nozzle != null) break;
      let m;
      if ((m = code.match(/^M10[49]\b.*S([\d.]+)/)) && +m[1] > 0) out.nozzle = +m[1];
      else if ((m = code.match(/^M1[49]0\b.*S([\d.]+)/)) && +m[1] > 0) out.bed = +m[1];
      else if (/^(PRINT_START|START_PRINT)\b/.test(code)) {
        if ((m = code.match(/EXTRUDER\w*=([\d.]+)/))) out.nozzle = +m[1];
        if ((m = code.match(/BED\w*=([\d.]+)/))) out.bed = +m[1];
        if ((m = code.match(/MATERIAL=(\S+)/))) out.material = m[1];
      }
    }
    return out;
  }
  function drawPre() {
    const f = readStart(made.j.gcode);
    const temps = [f.nozzle != null ? 'nozzle ' + f.nozzle + ' \u00b0C' : '', f.bed != null ? 'bed ' + f.bed + ' \u00b0C' : ''].filter(Boolean).join(', ');
    const items = [
      ['Dry run first', 'Run the file once with the heaters off, no filament and the Z offset raised, and watch the whole path.'],
      ['Right printer', (made.printer || f.printer) ? 'This file is only for: ' + (made.printer || f.printer) + '.' : 'Use only the printer you selected for this design.'],
      ['Right filament', (made.filament ? 'Made for ' + made.filament + '. ' : f.material ? 'Made for ' + f.material + '. ' : '') +
        (temps ? 'The file sets ' + temps + '.' : 'No temperatures were found at the start of the file. Set them yourself.')],
      ['Stay for the first layers', 'Keep a hand near the power switch or emergency stop.']
    ];
    pre.replaceChildren(el('h3', '', 'Before you print'));
    const ol = el('ol');
    items.forEach(i => { const li = el('li'); li.append(el('b', '', i[0]), el('span', '', i[1])); ol.append(li); });
    const row = el('label', 'uxc-pre-keep');
    const box = el('input');
    box.type = 'checkbox'; box.id = 'ux-preprint-auto';
    box.checked = stored(PRE_KEY) !== 'off';
    box.addEventListener('change', () => store(PRE_KEY, box.checked ? 'on' : 'off'));
    row.append(box, 'Show this after every download');
    pre.append(ol, row);
  }
  function openPre(on) {
    show(pre, on);
    preBtn.setAttribute('aria-expanded', String(on));
    if (on) pre.scrollIntoView({ block: 'nearest' });
  }
  preBtn.setAttribute('aria-expanded', 'false');
  preBtn.addEventListener('click', () => openPre(pre.style.display === 'none'));
  // After designer.js's own handler: the download has already started.
  window.addEventListener('click', e => {
    if (!dl || !dl.contains(e.target) || !made || stored(PRE_KEY) === 'off') return;
    openPre(true);
    say('Download started. The list "Before you print" is open below the button.');
  });

  // ---- for viewer.js and designer.js ------------------------------------------
  UX.canvas = {
    attach(v) { view = v; },
    tween, drop, finish,
    busy: () => jobs.size > 0,
    pressed: () => pressed,
    canMove, takeApplied, stats,
    slowAt: () => slowAt,
    progress(name, frac) { stage(STAGES[name] || 'Working'); setBar(frac); },
    reading, readDone,
    result, loaded, outdated, readStart
  };
})();
