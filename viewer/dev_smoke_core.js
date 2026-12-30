/* dev_smoke_core.js - runner and helpers for the viewer tests (see dev_smoke.html).

   Smoke.group(name, title, plan, fn): one named group. `plan` is the exact
   number of checks (skips included) the group must report: a check that
   silently stops running is a failure, not a smaller green number.
   Each group gets a fresh app frame; an exception fails that group only. */
(function () {
  'use strict';
  const params = new URLSearchParams(location.search);
  const BACKUP = '__dev_smoke_backup__';
  const FRAME_W = 1280, FRAME_H = 800;
  const DRAW_MS = 400;             // see installThrottle
  const POINTER_ID = 77;           // our synthetic pointer
  const GROUP_TIMEOUT_MS = 90000;
  const groups = [];
  const $ = id => document.getElementById(id);
  const sleep = ms => new Promise(r => setTimeout(r, ms));

  // ---- the visitor's own saved data ------------------------------------------
  // A backup left by a run that was closed half way is the real data; what is
  // in storage then is test leftovers.
  function storageBackup() {
    if (localStorage.getItem(BACKUP) !== null) return;
    const all = {};
    for (let i = 0; i < localStorage.length; i++) all[localStorage.key(i)] = localStorage.getItem(localStorage.key(i));
    localStorage.setItem(BACKUP, JSON.stringify(all));
  }
  function storageClear() {
    Object.keys(localStorage).forEach(k => { if (k !== BACKUP) localStorage.removeItem(k); });
  }
  function storageRestore() {
    const raw = localStorage.getItem(BACKUP);
    if (raw === null) return;
    storageClear();
    const all = JSON.parse(raw);
    Object.keys(all).forEach(k => localStorage.setItem(k, all[k]));
    localStorage.removeItem(BACKUP);
  }

  // ---- app frame ---------------------------------------------------------------
  // With software GL one draw of a sliced part takes seconds, the app asks for
  // about 40 per loaded file, and the queue then blocks the page: that, not
  // the waits, is what made the old suite take three minutes. Skip whole
  // frames (from one clear to the next) that come within DRAW_MS of the last
  // drawn one, and draw once more when things go quiet. The app's own code
  // runs unchanged; the "render" group runs without this and reads pixels.
  function installThrottle(w) {
    const P = w.WebGL2RenderingContext && w.WebGL2RenderingContext.prototype;
    if (!P) return;
    const clear = P.clear;
    P.clear = function () {
      const now = w.performance.now();
      if (this.__last && now - this.__last < DRAW_MS) {
        this.__skip = true;
        if (!w.__trailing) {
          w.__trailing = w.setTimeout(() => {
            w.__trailing = 0;
            if (w.__viewerResize) w.__viewerResize();
          }, DRAW_MS + 50);
        }
        return;
      }
      this.__skip = false;
      this.__last = now;
      return clear.apply(this, arguments);
    };
    ['drawArrays', 'drawElements', 'drawArraysInstanced', 'drawElementsInstanced'].forEach(n => {
      const real = P[n];
      P[n] = function () { if (!this.__skip) return real.apply(this, arguments); };
    });
  }

  // Runs as soon as the new document exists, before the app's scripts.
  function hookWindow(w, t, opts) {
    w.addEventListener('error', e => t.errors.push(e.message || String(e.error)));
    w.addEventListener('unhandledrejection', e => t.errors.push('unhandled: ' + (e.reason && e.reason.message || e.reason)));
    w.alert = m => { t.alerts.push(String(m)); };
    // The app keeps the last STL in IndexedDB; never touch the visitor's.
    w.indexedDB.open = () => { throw new Error('IndexedDB is off in dev_smoke'); };
    // A made-up pointer has no real pointer to capture, and the browser throws
    // NotFoundError. Answer for our own id only.
    const E = w.Element.prototype;
    ['setPointerCapture', 'releasePointerCapture', 'hasPointerCapture'].forEach(n => {
      const real = E[n];
      E[n] = function (id) { return id === POINTER_ID ? n === 'hasPointerCapture' : real.call(this, id); };
    });
    const read = w.FileReader.prototype.readAsText;
    w.__reads = 0;
    w.FileReader.prototype.readAsText = function () {
      this.addEventListener('loadend', () => { w.__reads++; });   // fires after the app's onload
      return read.apply(this, arguments);
    };
    if (opts.throttle) installThrottle(w);
  }

  async function openFrame(t, opts) {
    const f = document.createElement('iframe');
    f.style.width = FRAME_W + 'px';
    f.style.height = FRAME_H + 'px';
    $('stage').appendChild(f);
    t.frame = f;
    fitStage();
    const first = f.contentWindow.document;
    let loaded = false;
    f.addEventListener('load', () => { loaded = true; });
    f.src = 'index.html';
    await new Promise((res, rej) => {
      const t0 = performance.now();
      (function poll() {
        const w = f.contentWindow;
        if (w && w.document !== first && /index\.html/.test(w.location.href)) { hookWindow(w, t, opts); return res(); }
        if (performance.now() - t0 > 15000) return rej(new Error('index.html did not open'));
        setTimeout(poll, 0);
      })();
    });
    const w = f.contentWindow;
    const ready = () => loaded && w.loadGcode && w.__designSnapshot && w.__hist && w.__printerLimits &&
      w.document.getElementById('d-filament').options.length > 1 &&
      w.document.querySelectorAll('#printer-combo-list .mb-combo-option').length > 0;
    if (!await until(ready, 20000)) throw new Error('the app did not finish starting (scripts, printers or filaments missing)');
    return f;
  }

  function fitStage() {
    const s = $('stage');
    [...s.children].forEach(f => {
      const k = Math.min(s.clientWidth / f.offsetWidth, s.clientHeight / f.offsetHeight, 1);
      f.style.transform = 'scale(' + (k || 1) + ')';     // layout inside stays FRAME_W x FRAME_H
    });
  }

  async function until(fn, ms) {
    const end = performance.now() + (ms || 8000);
    for (;;) {
      const v = fn();
      if (v) return v;
      if (performance.now() > end) return false;
      await sleep(15);
    }
  }

  // ---- what a test sees ----------------------------------------------------------
  class T {
    constructor(name) { this.group = name; this.results = []; this.skips = []; this.errors = []; this.alerts = []; }
    get w() { return this.frame.contentWindow; }
    get d() { return this.w.document; }
    $(id) { const e = this.d.getElementById(id); if (!e) throw new Error('no element #' + id); return e; }
    q(sel) { const e = this.d.querySelector(sel); if (!e) throw new Error('no element ' + sel); return e; }

    ok(name, cond, detail) {
      const r = { group: this.group, name, ok: cond === true, detail: cond === true ? '' : String(detail === undefined ? 'false' : detail) };
      if (cond !== true && cond !== false) r.detail = 'check returned ' + String(cond) + '; ' + r.detail;
      this.results.push(r);
      onCheck(this, r);
      return r.ok;
    }
    eq(name, got, want) {
      const a = JSON.stringify(got), b = JSON.stringify(want);
      return this.ok(name, a === b, 'got ' + a + ', want ' + b);
    }
    near(name, got, want, tol) {
      return this.ok(name, typeof got === 'number' && Math.abs(got - want) <= tol, 'got ' + got + ', want ' + want + ' +/- ' + tol);
    }
    skip(name, why) { const r = { group: this.group, name, detail: why }; this.skips.push(r); onCheck(this, r); }

    until(fn, ms) { return until(fn, ms); }
    async need(what, fn, ms) { const v = await until(fn, ms); if (!v) throw new Error('timed out waiting for ' + what); return v; }
    sleep(ms) { return sleep(ms); }          // only to show that something does NOT happen

    // Fresh app. storage: {key: value} put in localStorage before it starts.
    async fresh(storage, opts) {
      if (this.frame) { this.frame.remove(); this.frame = null; }
      storageClear();
      Object.keys(storage || {}).forEach(k => localStorage.setItem(k, storage[k]));
      await openFrame(this, Object.assign({ throttle: params.get('throttle') !== '0' }, opts));
    }

    shown(id) { return this.$(id).style.display !== 'none'; }
    onScreen(el) { return !!el && el.offsetParent !== null; }
    click(id) { this.$(id).click(); }
    fire(el, type, init) { el.dispatchEvent(new this.w.Event(type, Object.assign({ bubbles: true }, init))); }
    type(id, v) { const e = this.$(id); e.value = String(v); this.fire(e, 'input'); }      // typing, not committed
    set(id, v) { this.type(id, v); this.fire(this.$(id), 'change'); }
    tick(id, on) { const e = this.$(id); if (e.checked !== on) e.click(); }
    key(key, target, init) {
      (target || this.d.body).dispatchEvent(new this.w.KeyboardEvent('keydown', Object.assign({ key, bubbles: true, cancelable: true }, init)));
    }
    body() { return this.w.__designSnapshot(); }
    bodyError() { try { this.body(); return null; } catch (e) { return e.message; } }
    stored() { return JSON.parse(this.w.localStorage.getItem('design-state') || 'null'); }

    // Put a file in a file input, like the picker does.
    give(inputId, name, content) {
      const dt = new this.w.DataTransfer();
      dt.items.add(new this.w.File([content], name));
      const i = this.$(inputId);
      i.files = dt.files;
      this.fire(i, 'change');
    }
    async load(doc, name) {
      const before = this.w.__reads;
      this.give('load-design-file', name || 'test.trident', typeof doc === 'string' ? doc : JSON.stringify(doc));
      await this.need('the design file to be read', () => this.w.__reads > before);
    }
    // Run fn, then wait until the app has redrawn its draft because of it.
    async drawn(fn) {
      const w = this.w, real = w.showPreview;
      let n = 0;
      w.showPreview = function () { n++; return real.apply(this, arguments); };
      try { fn(); await this.need('the draft to be redrawn', () => n > 0); }
      finally { w.showPreview = real; }
    }
    async gcode(path) {
      const r = await fetch(path);
      if (!r.ok) throw new Error(path + ': HTTP ' + r.status);
      await this.w.loadGcode(path.split('/').pop(), await r.text());
    }
    // Press Generate and wait for the server's real answer to be on screen.
    async generate() {
      const w = this.w, st = this.$('gen-status');
      st.textContent = '';
      const real = w.loadGcode;
      let loading = null;
      w.loadGcode = function () { return (loading = real.apply(this, arguments)); };
      try {
        this.click('gen-btn');
        if (this.$('gen-btn').disabled) await this.need('Generate to finish', () => !this.$('gen-btn').disabled, 45000);
        await loading;                           // the viewer goes on reading the G-code after the button is back
      } finally { w.loadGcode = real; }
      return st.textContent;
    }
    // fetch hook: fn(url, init) returns a Response/promise to answer itself, or undefined to pass through.
    onFetch(fn) {
      const w = this.w;
      if (!w.__realFetch) w.__realFetch = w.fetch;
      w.fetch = fn ? function (u, o) { const r = fn(String(u), o); return r === undefined ? w.__realFetch.apply(w, arguments) : Promise.resolve(r); }
        : w.__realFetch;
    }
    json(o) { return new this.w.Response(typeof o === 'string' ? o : JSON.stringify(o)); }

    pointer(type, target, x, y, init) {
      target.dispatchEvent(new this.w.PointerEvent(type, Object.assign({ clientX: x, clientY: y, pointerId: POINTER_ID,
        pointerType: 'mouse', isPrimary: true, button: type === 'pointermove' ? -1 : 0, buttons: type === 'pointerup' ? 0 : 1,
        bubbles: true, cancelable: true }, init)));
    }
    // World point -> client pixel, from the camera matrices alone.
    project(p) {
      const cam = this.w.__camera;
      cam.updateMatrixWorld();
      const mul = (m, v) => [0, 1, 2, 3].map(r => m[r] * v[0] + m[r + 4] * v[1] + m[r + 8] * v[2] + m[r + 12] * v[3]);
      const c = mul(cam.projectionMatrix.elements, mul(cam.matrixWorldInverse.elements, [p[0], p[1], p[2], 1]));
      const r = this.canvas.getBoundingClientRect();
      return [r.left + (c[0] / c[3] + 1) / 2 * r.width, r.top + (1 - c[1] / c[3]) / 2 * r.height];
    }
    get canvas() { return this.w.__cageDebug().canvas; }
    printer(key) { this.w.__testSelectPrinter(key); }
  }

  // ---- results page ----------------------------------------------------------------
  const state = { pass: 0, fail: 0, skip: 0, t0: 0, done: 0, total: 0 };
  function onCheck(t, r) {
    const skipped = !('ok' in r);
    state[skipped ? 'skip' : r.ok ? 'pass' : 'fail']++;
    window.__smokeProgress = { group: t.group, pass: state.pass, fail: state.fail, skip: state.skip };
    console.log((skipped ? 'SKIP  ' : r.ok ? 'PASS  ' : 'FAIL  ') + '[' + t.group + '] ' + r.name + (r.detail ? '  (' + r.detail + ')' : ''));
    const li = document.createElement('li');
    const b = document.createElement('b');
    b.className = skipped ? 'skip' : r.ok ? 'ok' : 'bad';
    b.textContent = skipped ? 'SKIP' : r.ok ? 'PASS' : 'FAIL';
    li.append(b, r.name);
    if (r.detail) { const s = document.createElement('small'); s.textContent = r.detail; li.append(s); }
    t.ui.list.append(li);
    if (!skipped && !r.ok) t.ui.box.open = true;
    $('now').textContent = t.title + ': ' + r.name;
    paintCounts();
  }
  function paintCounts() {
    $('c-pass').textContent = state.pass + ' passed';
    $('c-fail').textContent = state.fail + ' failed';
    $('c-fail').className = state.fail ? 'bad' : 'skip';
    $('c-skip').textContent = state.skip + ' skipped';
    if (state.t0) $('c-time').textContent = Math.round((performance.now() - state.t0) / 1000) + ' s';
  }
  function makeRow(g) {
    const box = document.createElement('details'); box.className = 'waiting';
    const s = document.createElement('summary');
    s.innerHTML = '<span></span><span></span><span class="t"></span><span class="t"></span>';
    s.children[0].textContent = '-'; s.children[1].textContent = g.title;
    const list = document.createElement('ul');
    box.append(s, list); $('groups').append(box);
    return { box, list, mark: s.children[0], count: s.children[2], time: s.children[3] };
  }

  async function runGroup(g) {
    const t = new T(g.name);
    t.ui = g.ui; t.title = g.title;
    g.ui.box.className = 'running'; g.ui.mark.textContent = '>';
    g.ui.box.scrollIntoView({ block: 'nearest' });
    const t0 = performance.now();
    let timer;
    try {
      await Promise.race([
        (async () => { await t.fresh(null, g.opts); await g.fn(t); })(),
        new Promise((_, rej) => { timer = setTimeout(() => rej(new Error('group timed out after ' + GROUP_TIMEOUT_MS / 1000 + ' s')), GROUP_TIMEOUT_MS); })
      ]);
      const ran = t.results.length + t.skips.length;
      if (ran !== g.plan) t.ok('the group ran every planned check', false, 'ran ' + ran + ', planned ' + g.plan);
    } catch (e) {
      const at = String(e.stack || '').split('\n').filter(l => /dev_smoke_(view|editor|draft|ux_\w+)/.test(l))[0] || '';
      t.ok('the group ran to its end', false, e.message + ' ' + at.trim());
    }
    clearTimeout(timer);
    const names = t.results.concat(t.skips).map(r => r.name);
    const twice = names.filter((n, i) => names.indexOf(n) !== i);
    if (twice.length) t.ok('check names are unique', false, twice.join(' | '));
    t.ok('no uncaught error and no unexpected alert in the app', t.errors.length === 0 && t.alerts.length === 0,
      t.errors.concat(t.alerts.map(a => 'alert: ' + a)).join(' | '));
    if (t.frame) t.frame.remove();
    $('stage').replaceChildren();
    const bad = t.results.filter(r => !r.ok).length;
    g.ui.box.className = '';
    g.ui.mark.textContent = bad ? 'x' : 'v';
    g.ui.mark.className = bad ? 'bad' : 'ok';
    g.ui.count.textContent = (t.results.length - bad) + '/' + t.results.length + (t.skips.length ? ' +' + t.skips.length + ' skipped' : '');
    g.ui.time.textContent = ((performance.now() - t0) / 1000).toFixed(1) + ' s';
    return t;
  }

  // mulberry32: a small seeded generator, so a shuffled order can be repeated.
  function shuffled(list, seed) {
    const a = list.slice();
    const rnd = () => { seed = (seed + 0x6D2B79F5) | 0; let x = Math.imul(seed ^ seed >>> 15, 1 | seed);
      x = x + Math.imul(x ^ x >>> 7, 61 | x) ^ x; return ((x ^ x >>> 14) >>> 0) / 4294967296; };
    for (let i = a.length - 1; i > 0; i--) { const j = Math.floor(rnd() * (i + 1)); [a[i], a[j]] = [a[j], a[i]]; }
    return a;
  }

  async function runSuite() {
    document.body.className = 'suite';
    window.addEventListener('resize', fitStage);
    let list = groups;
    const results = [], skipped = [];
    const wanted = (params.get('group') || '').split(',').filter(Boolean);
    const unknown = wanted.filter(n => !groups.some(g => g.name === n));
    if (wanted.length) list = groups.filter(g => wanted.includes(g.name));
    if (params.has('shuffle')) list = shuffled(list, parseInt(params.get('shuffle'), 10) || 1);
    if (unknown.length || !list.length) {
      results.push({ group: 'runner', name: 'every requested group exists', ok: false,
        detail: 'unknown: ' + unknown.join(', ') + '; known: ' + groups.map(g => g.name).join(', ') });
      state.fail++;
    }
    list.forEach(g => { g.ui = makeRow(g); });
    state.t0 = performance.now();
    const clock = setInterval(paintCounts, 500);
    storageBackup();
    window.addEventListener('pagehide', storageRestore);
    try {
      for (let i = 0; i < list.length; i++) {
        $('verdict').textContent = 'Running ' + (i + 1) + ' of ' + list.length;
        const t = await runGroup(list[i]);
        results.push(...t.results); skipped.push(...t.skips);
        $('fill').style.width = 100 * (i + 1) / list.length + '%';
      }
    } finally { storageRestore(); clearInterval(clock); }
    const seconds = Math.round((performance.now() - state.t0) / 100) / 10;
    const failed = results.filter(r => !r.ok).length;
    paintCounts();
    const cls = failed ? 'fail' : 'pass';
    $('verdict').className = cls; $('fill').className = cls;
    $('verdict').textContent = failed ? failed + ' FAILED' : 'ALL PASS';
    const red = list.find(g => results.some(r => r.group === g.name && !r.ok));
    if (red) red.ui.box.scrollIntoView({ block: 'start' });
    $('now').textContent = results.length - failed + ' of ' + results.length + ' checks passed in ' + seconds + ' s' +
      (skipped.length ? '; ' + skipped.length + ' SKIPPED, not counted as passed' : '') +
      (wanted.length ? '; only ' + list.length + ' of ' + groups.length + ' groups were run' : '');
    document.title = $('verdict').textContent + ' - Trident viewer tests';
    console.log((failed ? 'BROWSER SUITE FAILED: ' + failed + ' failed, ' : 'BROWSER SUITE ALL PASS: ') +
      (results.length - failed) + ' passed, ' + skipped.length + ' skipped, ' + seconds + ' s');
    window.__measureSelfTest = { results, failed, done: true, skipped, seconds, order: list.map(g => g.name) };
  }

  async function plainView() {
    const file = params.get('file') || '../examples/01b_probe_safe_vase.gcode';
    const f = document.createElement('iframe');
    f.id = 'viewer-frame'; f.src = 'index.html';
    document.body.append(f);
    $('stage').remove();
    try {
      await new Promise(res => f.addEventListener('load', res));
      const r = await fetch(file);
      if (!r.ok) throw new Error('fetch failed: ' + r.status + ' ' + r.statusText);
      const text = await r.text();
      await f.contentWindow.loadGcode(file.split('/').pop(), text);
      $('status').textContent = 'loaded ' + file.split('/').pop() + ' (' + text.length + ' bytes)';
    } catch (e) { $('status').textContent = 'ERROR: ' + e.message; $('status').style.color = 'var(--danger)'; }
  }

  // A closed box of x by y by z mm as a binary STL, one corner at the origin.
  function boxStl(x, y, z) {
    const v = [[0, 0, 0], [x, 0, 0], [x, y, 0], [0, y, 0], [0, 0, z], [x, 0, z], [x, y, z], [0, y, z]];
    const f = [[0, 2, 1], [0, 3, 2], [4, 5, 6], [4, 6, 7], [0, 1, 5], [0, 5, 4], [1, 2, 6], [1, 6, 5], [2, 3, 7], [2, 7, 6], [3, 0, 4], [3, 4, 7]];
    const buf = new ArrayBuffer(84 + 50 * f.length), dv = new DataView(buf);
    dv.setUint32(80, f.length, true);
    f.forEach((tri, i) => tri.forEach((k, j) => v[k].forEach((c, n) => dv.setFloat32(84 + 50 * i + 12 + 12 * j + 4 * n, c, true))));
    return buf;
  }

  window.Smoke = {
    boxStl,
    group(name, title, plan, fn, opts) { groups.push({ name, title, plan, fn, opts }); },
    main() { (params.get('selftest') === '1' ? runSuite() : plainView()); }
  };
})();
