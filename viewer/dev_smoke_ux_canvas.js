/* dev_smoke_ux_canvas.js - easing, generate progress, result card, the
   "before you print" list and toasts (ux_canvas.js and its hooks). */
(function () {
  'use strict';
  const J = JSON.stringify;
  const near = (a, b, tol) => Math.abs(a - b) <= tol;
  // What the untouched page sent before any of this existed (commit 8af88d5).
  const DEFAULT_BODY = { amp_profile: [[0, 0], [0.2, 0.3], [0.4, 0.6], [0.6, 0.8], [0.8, 0.8], [1, 0.5]], base_layers: 2, base_style: 'spiral', brim: 0,
    filament: 'pla', first_layer_height: 0, first_layer_spacing_factor: 1.25, height: 60, layer_height: 0.3, line_width: null, nozzle: null, ovality: 0,
    overhang_flow_k: 0, pattern: null, print_speed: 40, printer: 'trident', radius: 32, radius_profile: [[0, 1], [0.2, 1], [0.4, 1], [0.6, 1], [0.8, 1], [1, 1]],
    radius_profile_smooth: false, radius_speed_comp: false, shape: 'circle', skirt: 0, spine_deg: 0, spine_mm: 0, squish: 0.75, width_profile: [[0, 1], [1, 1]],
    xy_twist: 0, z_twist: 0, z_waves: 5 };
  const sorted = o => Object.keys(o).sort().map(k => [k, o[k]]);
  const cam = t => { const p = t.w.__camera.position, q = t.w.__controls.target; return [p.x, p.y, p.z, q.x, q.y, q.z].map(v => +v.toFixed(3)); };
  const farthest = t => { let r = 0; const a = t.w.generatePreview(Object.assign(t.body(), { bed_center: [117.5, 117.5] }), { base_layers: 0, brim: 0 });
    for (let i = 0; i < a.length; i += 3) r = Math.max(r, Math.hypot(a[i], a[i + 2])); return r; };
  const settled = t => t.need('the picture to settle', () => !t.w.UX.canvas.busy());
  // Count the frames the app asks for while fn's wait goes by.
  async function frames(t, ms) {
    const real = t.w.requestAnimationFrame;
    let n = 0;
    t.w.requestAnimationFrame = function (f) { n++; return real.call(t.w, f); };
    await t.sleep(ms);
    t.w.requestAnimationFrame = real;
    return n;
  }

  Smoke.group('uxease', 'Easing: draft and camera', 24, async t => {
    const w = t.w, ux = w.UX.canvas, shown = () => w.__draftShown();
    t.eq('an untouched page asks for exactly what it did before easing existed', sorted(t.body()), sorted(DEFAULT_BODY));
    t.eq('an empty plate requests no frame', await frames(t, 400), 0);
    await t.drawn(() => t.set('d-waves', 0));
    let s = shown();
    t.ok('the first draft starts at the plate, not complete', s.segs < s.all, J(s));
    t.eq('...while the data is complete at once', w.__previewState().draftSegments, s.all);
    await settled(t);
    s = shown();
    t.eq('...and ends complete', s.segs, s.all);

    // Same number of points: the wall moves from 32 to 40.
    const view = cam(t);
    await t.drawn(() => t.set('d-radius', 40));
    s = shown();
    t.ok('a new radius starts from the old wall', near(s.radius, 32, 1) && ux.busy(), J([s, ux.slowAt(), ux.stats.ms.map(Math.round)]));
    const at = w.__measureAt(117.5 + 40, 117.5, 30).points[0];
    t.near('measuring half way reads the final wall, X 157.5', at[0], 157.5, 0.1);
    t.eq('the request has the new radius straight away', t.body().radius, 40);
    await settled(t);
    t.near('the wall ends at exactly 40 mm', shown().radius, farthest(t), 1e-4);
    t.eq('a changed value leaves the camera alone', cam(t), view);
    t.eq('when it has settled no frame is requested', await frames(t, 400), 0);
    // Other number of points: one fades into the other.
    await t.drawn(() => t.set('d-height', 40));
    t.ok('another height cross-fades', shown().fading && shown().opacity < 0.65, J(shown()));
    t.key('Shift');
    t.ok('any key finishes it at once', !ux.busy() && !shown().fading && near(shown().opacity, 0.65, 1e-6), J(shown()));

    // Dragging: followed directly.
    t.pointer('pointerdown', t.d.body, 5, 5);
    await t.drawn(() => t.set('d-radius', 30));
    t.ok('while something is dragged the draft is not eased', !ux.busy() && near(shown().radius, 30, 0.1), J(shown()));
    t.pointer('pointerup', t.d.body, 5, 5);

    // Camera.
    w.__navCubeClick('front');
    const front = cam(t);
    t.key('f');
    t.eq('F starts from the present view', cam(t), front);
    t.ok('...and moves', ux.busy(), 'no move');
    await settled(t);
    const fit = cam(t);
    t.ok('...to the model: centred on it at half of its height', near(fit[3], 0, 0.5) && near(fit[4], 20, 1.5) && near(fit[5], 0, 0.5), J(fit));
    w.__navCubeClick('front');
    t.fire(t.canvas, 'dblclick');
    await settled(t);
    t.eq('a double-click on the canvas does the same', cam(t), fit);
    w.__navCubeClick('front');
    t.key('f');
    await t.sleep(90);
    const mid = cam(t);
    t.pointer('pointerdown', t.canvas, 640, 400);
    t.pointer('pointerup', t.canvas, 640, 400);
    await t.sleep(80);
    t.eq('taking hold of the view stops the move where it is', cam(t), mid);

    // Reduced motion: final state, no frames.
    const media = w.matchMedia;
    w.matchMedia = q => (/reduced-motion/.test(q) ? { matches: true, addEventListener() {} } : media.call(w, q));
    const before = ux.stats.frames;
    await t.drawn(() => t.set('d-radius', 36));
    t.ok('reduced motion: the new wall is there at once', near(shown().radius, 36, 0.1) && !ux.busy(), J(shown()));
    w.__navCubeClick('front'); t.key('f');
    t.eq('reduced motion: so is the view, and no frame was used', [near(cam(t)[1], fit[1], 12), ux.busy(), ux.stats.frames - before], [true, false, 0]);
    w.matchMedia = media;

    // A machine that needs 60 ms a frame.
    ux.attach({ hold: fn => fn(), flush() { const e = performance.now() + 60; while (performance.now() < e); } });
    await t.drawn(() => t.set('d-radius', 33));
    await settled(t);
    t.ok('slow frames switch the easing off by themselves', ux.slowAt() < Infinity && near(shown().radius, 33, 0.1), ux.slowAt() + ' ' + J(shown()));
    // Each redraw of a big draft costs such a machine a third of a second.
    let n = -w.__drawCount();
    await t.drawn(() => t.set('d-radius', 34));
    n += w.__drawCount();
    t.eq('with easing off a new value draws the draft once', n, 1);
    t.ok('...and it stays off for a model of that size', !ux.busy() && near(shown().radius, 34, 0.1), J(shown()));
  }, { throttle: false });

  // ------------------------------------------------------------------ result
  const GCODE = '; Voron Trident continuous non-planar G-code\nPRINT_START EXTRUDER=215 BED=55 MATERIAL=PLA\nM83\n; layer_height=0.3\n' +
    [0.3, 0.6, 0.9].map(z => 'G1 X100 Y100 Z' + z + ' F1200\nG1 X120 Y100 E1\nG1 X120 Y120 E1\nG1 X100 Y120 E1\nG1 X100 Y100 E1\n').join('');
  const made = issues => ({ gcode: GCODE, filename: 'made.gcode', report: 'r', stats: { filament_m: 0.01, est_time_s: 725 },
    issues: issues.map(i => i[1]), issues_detail: issues.map(i => ({ severity: i[0], text: i[1], control: 'd-radius' })) });

  Smoke.group('uxresult', 'Progress, result, before you print, toasts', 38, async t => {
    const w = t.w, ux = w.UX.canvas, $ = id => t.$(id), text = id => $(id).textContent;
    const seen = id => t.onScreen($(id));
    const toast = () => { const e = t.d.querySelector('.uxc-toast:last-child'); return e ? e.querySelector('.uxc-toast-text').textContent : ''; };
    const act = () => t.q('.uxc-toast:last-child .uxc-toast-act');
    const bar = () => +t.q('#ux-progress [role=progressbar]').getAttribute('aria-valuenow');

    // A server whose lines are sent one by one.
    let out, sent = null, posts = 0, aborted = false;
    const stream = () => t.onFetch((u, o) => {
      if (!/\/api\/generate/.test(u)) return undefined;
      posts++; sent = JSON.parse(o.body);
      if (o.signal) o.signal.addEventListener('abort', () => { aborted = true; });
      return new w.Response(new w.ReadableStream({ start(c) {
        out = l => c.enqueue(new w.TextEncoder().encode(J(l) + '\n'));
        if (o.signal) o.signal.addEventListener('abort', () => { try { c.error(new w.DOMException('x', 'AbortError')); } catch (e) { /* closed */ } });
      } }));
    });
    const start = async () => { t.click('gen-btn'); await t.need('the progress card', () => t.shown('ux-progress') && out); };
    stream();
    const design = t.body();
    await start();
    t.eq('Generate posts the design on screen, nothing else', sorted(sent), sorted(design));
    out({ type: 'progress', stage: 'toolpath', frac: 0.3 });
    await t.need('30%', () => bar() === 30);
    t.ok('the stage is named in plain words on the canvas', /Building the toolpath/.test(text('ux-progress')) && /30% \(estimate\)/.test(text('ux-progress')), text('ux-progress'));
    out({ type: 'progress', stage: 'verify', frac: 0.1 });
    await t.need('the second stage', () => /Checking the file/.test(text('ux-progress')));
    t.eq('a smaller number never moves the bar back', bar(), 30);
    out({ type: 'progress', stage: 'verify', frac: 1 });
    await t.need('more', () => bar() > 30);
    t.eq('it never says 100% before the file is there', bar(), 99);
    t.set('d-radius', 31); t.set('d-radius', 32);
    t.eq('the page stays usable meanwhile', t.body().radius, 32);
    t.click('ux-stop');
    await t.need('the button to come back', () => !$('gen-btn').disabled);
    await t.sleep(60);
    t.ok('Stop closes the connection, which is what stops the server', aborted, 'not aborted');
    t.eq('...asks for nothing else, says so and leaves no download', [posts, /^Stopped/.test(text('gen-status')), t.shown('dl-btn'), t.shown('ux-progress')], [1, true, false, false]);

    // A clean result.
    const finish = async j => {
      const real = w.loadGcode; let loading = null; 
      w.loadGcode = function () { return (loading = real.apply(w, arguments)); };
      out = null; await start(); out({ type: 'done', result: j });
      await t.need('the result; the status says ' + text('gen-status'), () => !!loading); await loading; w.loadGcode = real;
    };
    await finish(made([]));
    t.ok('a finished print builds itself up', ux.busy() && w.__previewState().drawnSegs < 12, w.__previewState().drawnSegs);
    t.key('Shift');
    t.eq('...and any key shows it whole', [ux.busy(), w.__previewState().drawnSegs], [false, 12]);
    t.ok('the result card says it plainly', seen('ux-result') && /Your G-code is ready/.test(text('ux-result-title')), text('ux-result-title'));
    // 725 s from the server; 12 mm of filament; 0.9 - 0.3 mm.
    t.eq('its figures are the server\'s time and the file\'s own plastic and height', [...t.d.querySelectorAll('.uxc-figs dd')].map(e => e.textContent), ['12 min', '0.01 m', '0.6 mm']);
    t.eq('the details agree about the time', text('s-time'), '12m 5s');
    t.ok('...and so does the playback clock', /12:05 \/ 12:05/.test(text('tl-read')), text('tl-read'));
    t.eq('the table is folded under Details', [seen('sec-head-printstats'), seen('s-moves')], [true, false]);
    t.click('sec-head-printstats');
    t.ok('...and opens', seen('s-moves'), 'closed');
    t.eq('no list before it is needed', t.shown('ux-preprint'), false);
    const real = w.HTMLAnchorElement.prototype.click; let saved = '';
    w.HTMLAnchorElement.prototype.click = function () { saved = this.download; };
    t.click('dl-btn');
    t.eq('Download downloads at once', saved, 'made.gcode');
    const list = text('ux-preprint');
    t.ok('...and opens the list "Before you print"', seen('ux-preprint') && /Dry run/.test(list) && /Z offset raised/.test(list) && /first layers/.test(list), list);
    t.ok('it names the printer and the filament', /Voron Trident/.test(list) && /PLA/.test(list), list);
    t.ok('its temperatures are the ones in the file', /nozzle 215 \u00b0C, bed 55 \u00b0C/.test(list), list);
    t.eq('temperatures are read from M104/M140 files too, not from the end of the file',
      [ux.readStart('; X G-code\nM140 S70\nM104 S240 ; go\nG1 X1 Y1 E1\nM104 S0\nM140 S0').nozzle, ux.readStart('; X G-code\nM140 S70\nM104 S240\nG1 X1 Y1 E1\nM140 S0').bed], [240, 70]);
    t.click('ux-preprint-auto');
    t.click('ux-preprint-btn');
    t.click('dl-btn');
    t.eq('switched off, it stays closed at the next download', t.shown('ux-preprint'), false);
    t.click('ux-preprint-btn');
    t.eq('...and can still be opened', [seen('ux-preprint'), $('ux-preprint-btn').getAttribute('aria-expanded')], [true, 'true']);
    w.HTMLAnchorElement.prototype.click = real;

    // Space belongs to a focused button, otherwise to playback.
    $('ux-change-design').focus();
    t.key(' ', $('ux-change-design'));
    t.eq('space on a focused button does not start playback', $('play').getAttribute('aria-label'), 'Play');
    t.key(' ');
    t.eq('space anywhere else does', $('play').getAttribute('aria-label'), 'Pause');
    t.key(' ');
    t.click('ux-change-design');
    t.ok('Change design goes back to Design', seen('mode-design'), 'still in the viewer');

    // Out of date.
    t.set('d-radius', 28);
    t.ok('the first change offers to generate again', /no longer matches/.test(toast()) && act().textContent === 'Generate again', toast());
    w.setAppMode('viewer');
    t.ok('the card says the file is out of date', /Out of date/.test($('ux-result').innerText), $('ux-result').innerText);
    out = null; act().click();
    await t.need('a new request', () => out);
    t.eq('Generate again sends the new design', sent.radius, 28);

    // A risk: no show, no praise, stay on the warning.
    const load = w.loadGcode; let loading = null;
    w.loadGcode = function () { return (loading = load.apply(w, arguments)); };
    out({ type: 'done', result: made([['warn', 'a small thing'], ['danger', 'the nozzle may hit the print']]) });
    await t.need('the risky result', () => !!loading); await loading; w.loadGcode = load;
    t.eq('a risk keeps the user on its warning in Design, without a build-up', [seen('gen-issues'), seen('mode-viewer'), ux.busy()], [true, false, false]);
    w.setAppMode('viewer');
    const rows = [...t.d.querySelectorAll('#ux-result-issues .gen-issue')];
    t.ok('in the viewer the card leads with the risk, not with "ready"', /^1 risk found/.test(text('ux-result-title')) && /nozzle may hit/.test(rows[0].textContent) && rows.length === 2, text('ux-result-title'));
    rows[0].querySelector('.gen-issue-jump').click();
    t.ok('"Show setting" works from the card', await t.until(() => seen('d-radius') && !!t.d.querySelector('.param-search-hit'), 1500) === true, 'hidden');

    // A refusal is not a toast: it stays until it is read.
    out = null; await start();
    out({ type: 'error', error: 'too wide for the bed' });
    await t.need('the refusal', () => /too wide/.test(text('ux-progress')));
    await t.sleep(300);
    t.ok('an error stays on the canvas with its reason', t.shown('ux-progress') && /No G-code was made/.test(text('ux-progress')) && !/too wide/.test(toast()), text('ux-progress'));
    t.onFetch(null);

    // Toasts.
    await t.drawn(() => t.set('d-radius', 28.5));
    const sel = $('preset-select');
    await t.drawn(() => { sel.value = '1'; t.fire(sel, 'change'); });
    await t.sleep(60);
    t.ok('a preset is announced by name, with Undo', /Twisted Star/.test(toast()) && act().textContent === 'Undo', toast());
    t.ok('...in a polite live region', await t.until(() => [...t.d.querySelectorAll('[aria-live=polite]')].some(e => /Twisted Star/.test(e.textContent)), 1000) === true, 'silent');
    await t.drawn(() => act().click());
    t.eq('Undo brings the old design back', [t.body().radius, t.body().shape], [28.5, 'circle']);
    // ux_start.js speaks for itself: with its event there is no second message here.
    const said = [], speak = w.UX.toast;
    w.UX.toast = function (m) { said.push(m); return speak.apply(this, arguments); };
    await t.drawn(() => { sel.value = '2'; t.fire(sel, 'change'); });
    await t.sleep(120);
    w.UX.toast = speak;
    t.ok('with the start screen present a preset is announced once, by it', said.length === 1 && /^Twisted Squircle is on the plate/.test(said[0]), said.join(' | '));
    await t.load({ radius: 21 }, 'mine.trident');
    t.eq('an opened design is named', toast(), 'Opened mine.trident');
  });
})();
