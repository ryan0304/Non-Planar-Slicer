/* dev_smoke_ux_controls.js - the left panel: sliders, More settings, footer,
   steps, shortcuts and the phone sheet (viewer/ux_controls.js).
   Runner and helpers: dev_smoke_core.js. */
(function () {
  'use strict';
  const J = JSON.stringify;
  // Request bodies recorded from the panel BEFORE ux_controls.js existed, for
  // the settings in STEPS typed into the same controls. They must never change:
  // this panel is only another way to turn the same knobs.
  const BEFORE = {
    default: {"amp_profile":[[0,0],[0.2,0.3],[0.4,0.6],[0.6,0.8],[0.8,0.8],[1,0.5]],"base_layers":2,"base_style":"spiral","brim":0,"filament":"pla","first_layer_height":0,"first_layer_spacing_factor":1.25,"height":60,"layer_height":0.3,"line_width":null,"nozzle":null,"ovality":0,"overhang_flow_k":0,"pattern":null,"print_speed":40,"printer":"trident","radius":32,"radius_profile":[[0,1],[0.2,1],[0.4,1],[0.6,1],[0.8,1],[1,1]],"radius_profile_smooth":false,"radius_speed_comp":false,"shape":"circle","skirt":0,"spine_deg":0,"spine_mm":0,"squish":0.75,"width_profile":[[0,1],[1,1]],"xy_twist":0,"z_twist":0,"z_waves":5},
    loops: {"amp_profile":[[0,0],[0.2,0.3],[0.4,0.6],[0.6,0.8],[0.8,0.8],[1,0.5]],"base_layers":0,"base_style":"spiral","brim":0,"filament":"pla","first_layer_height":0,"first_layer_spacing_factor":1.25,"height":60,"layer_height":0.3,"line_width":null,"loop_align":"column","loop_coast":1.2,"loop_cuff":4,"loop_dwell":200,"loop_fade_in":0.1,"loop_fade_out":0,"loop_flow":1.5,"loop_jitter":0.5,"loop_lean":15,"loop_mode":"spike","loop_out":1.25,"loop_rejoin":2,"loop_retract":0.4,"loop_row":0.6,"loop_spacing_mm":6.5,"loop_speed":12,"loop_turn_stride":1,"loop_up":0.8,"loop_wave_amp":0.5,"loop_waves":8,"nozzle":null,"ovality":0,"overhang_flow_k":0,"pattern":null,"print_speed":40,"printer":"trident","radius":32,"radius_profile":[[0,1],[0.2,1],[0.4,1],[0.6,1],[0.8,1],[1,1]],"radius_profile_smooth":false,"radius_speed_comp":false,"shape":"circle","skirt":0,"spine_deg":0,"spine_mm":0,"squish":0.75,"width_profile":[[0,1],[1,1]],"xy_twist":0,"z_twist":0,"z_waves":5},
    open_hybrid: {"amp_profile":[[0,0],[0.2,0.3],[0.4,0.6],[0.6,0.8],[0.8,0.8],[1,0.5]],"base_layers":0,"base_style":"spiral","brim":0,"filament":"pla","first_layer_height":0,"first_layer_spacing_factor":1.25,"height":10,"hybrid_base_height":12.5,"hybrid_infill_density":0.3,"hybrid_infill_pattern":"gyroid","hybrid_wall_count":4,"layer_height":0.3,"line_width":null,"nozzle":null,"ovality":0,"overhang_flow_k":0,"pattern":null,"print_speed":40,"printer":"trident","radius":80,"radius_profile":[[0,1],[0.2,1],[0.4,1],[0.6,1],[0.8,1],[1,1]],"radius_profile_smooth":false,"radius_speed_comp":true,"shape":"circle","skirt":0,"spine_deg":0,"spine_mm":0,"squish":0.75,"width_profile":[[0,1],[1,1]],"xy_twist":0,"z_hop_type":"auto","z_twist":0,"z_waves":5},
    star: {"amp_profile":[[0,0],[0.2,0.3],[0.4,0.6],[0.6,0.8],[0.8,0.8],[1,0.5]],"base_layers":3,"base_style":"concentric","brim":2,"filament":"pla","first_layer_height":0.2,"first_layer_spacing_factor":1.1,"height":73,"layer_height":0.25,"line_width":0.7,"nozzle":"0.6","ovality":0.15,"overhang_flow_k":0,"pattern":"ripple","pattern_alternate":true,"pattern_amp":1.7,"pattern_bands":4.5,"pattern_fade_in":0.2,"pattern_fade_out":0.15,"pattern_phase":0,"pattern_twist":-0.5,"pattern_waves":14,"print_speed":55,"printer":"trident","radius":41,"radius_profile":[[0,1],[0.2,1],[0.4,1],[0.6,1],[0.8,1],[1,1]],"radius_profile_smooth":false,"radius_speed_comp":false,"shape":"star","skirt":1,"spine_deg":120,"spine_mm":6,"squish":0.75,"star_depth":0.45,"star_points":7,"width_profile":[[0,1],[1,1]],"xy_twist":-1.25,"z_twist":0.75,"z_waves":7}
  };
  const STEPS = {
    star: [["d-shape","star"],["d-starpoints",7],["d-stardepth",0.45],["d-radius",41],["d-height",73],["d-lh",0.25],["d-xytwist",-1.25],["d-spine",6],["d-spinedeg",120],["d-ovality",0.15],["d-base",3],["d-brim",2],["d-skirt",1],["d-basestyle","concentric"],["d-flh",0.2],["d-spacing",1.1],["d-waves",7],["d-ztwist",0.75],["d-pattern","ripple"],["d-pamp",1.7],["d-pwaves",14],["d-pbands",4.5],["d-ptwist",-0.5],["d-pfadein",0.2],["d-pfadeout",0.15],["d-palternate",true],["d-speed",55],["d-nozzle","0.6"],["d-lwoverride",0.7]],
    loops: [["d-pattern","loops"],["d-loop-style","scallops"],["d-loop-spacing",6.5],["d-loop-row",0.6],["d-loop-up",0.8],["d-loop-out",1.25],["d-loop-flow",1.5],["d-loop-speed",12],["d-loop-mode","spike"],["d-loop-dwell",200],["d-loop-lean",15],["d-loop-coast",1.2],["d-loop-retract",0.4],["d-loop-waveamp",0.5],["d-loop-waves",8],["d-loop-cuff",4],["d-loop-align","column"]],
    open_hybrid: [["input[name=d-bottom][value=open]",true],["d-hybrid-height",12.5],["d-hybrid-walls",4],["d-hybrid-infill",0.3],["d-hybrid-pattern","gyroid"],["d-radius-speed",true],["d-radius",999],["d-height",5],["d-stardepth",0.9]]
  };
  const sorted = o => J(o, (k, v) => v && typeof v === 'object' && !Array.isArray(v)
    ? Object.keys(v).sort().reduce((r, x) => { r[x] = v[x]; return r; }, {}) : v);
  const rowOf = (t, id) => t.$(id).closest('.drow');
  const slider = (t, id) => rowOf(t, id).querySelector('input[type=range]');
  const resetOf = (t, id) => rowOf(t, id).querySelector('button.ux-reset');
  // The browser's own slider events, as a drag to `v` makes them.
  const slide = (t, id, v) => { const s = slider(t, id); s.value = v; t.fire(s, 'input'); };
  const letGo = (t, id) => t.fire(slider(t, id), 'change');
  const settle = t => t.sleep(30);          // the panel repaints on the next tick
  const step = (t, s) => t.q('.step-item[data-step="' + s + '"]').click();
  const now = t => t.q('.step-panel.active').id;
  const undoDepth = t => { let n = 0; while (!t.$('undo-btn').disabled && n < 60) { t.click('undo-btn'); n++; } return n; };
  const reduced = (t, on) => {
    const P = t.w.MediaQueryList.prototype;
    if (!t.w.__mqGet) t.w.__mqGet = Object.getOwnPropertyDescriptor(P, 'matches').get;
    const real = t.w.__mqGet;
    Object.defineProperty(P, 'matches', { configurable: true, get() { return /reduced-motion/.test(this.media) ? on : real.call(this); } });
  };

  // ---------------------------------------------------------------- request
  Smoke.group('ux-request', 'Panel: the request is the one it always was', 6, async t => {
    t.eq('untouched: same request body as before', sorted(t.body()), sorted(BEFORE.default));
    for (const name of Object.keys(STEPS)) {
      await t.fresh();
      STEPS[name].forEach(([id, v]) => {
        const e = t.d.getElementById(id) || t.q(id);
        if (e.type === 'checkbox' || e.type === 'radio') { if (e.checked !== v) e.click(); } else t.set(e.id, v);
      });
      t.eq('typed settings "' + name + '": same request body as before', sorted(t.body()), sorted(BEFORE[name]));
    }
    // The same design again, this time with the sliders wherever there is one.
    await t.fresh();
    let used = 0;
    STEPS.star.forEach(([id, v]) => {
      const e = t.$(id);
      if (e.type === 'checkbox') { if (e.checked !== v) e.click(); }
      else if (slider(t, id)) { used++; slide(t, id, v); letGo(t, id); }
      else t.set(id, v);
    });
    t.eq('the same design made with sliders: same request body', sorted(t.body()), sorted(BEFORE.star));
    t.ok('...and sliders really were used for it', used >= 12, used);
  });

  // ---------------------------------------------------------------- sliders
  Smoke.group('ux-sliders', 'Panel: sliders, limits, undo and reset', 25, async t => {
    const lim = id => [t.$(id).min, t.$(id).max].map(Number), ends = id => [slider(t, id).min, slider(t, id).max].map(Number);
    const IDS = ['d-radius', 'd-height', 'd-xytwist', 'd-starpoints', 'd-stardepth', 'd-pamp', 'd-pwaves', 'd-waves', 'd-speed', 'd-loop-row', 'd-loop-up', 'd-lh'];
    t.eq('every slider ends where its number box ends', IDS.map(ends), IDS.map(lim));
    slide(t, 'd-radius', 47.3);
    t.eq('a slider moves in the steps of its box', [t.$('d-radius').value, t.body().radius], ['47', 47]);
    slide(t, 'd-radius', 9999); letGo(t, 'd-radius');
    t.eq('...and stops at the limit', t.body().radius, lim('d-radius')[1]);
    t.type('d-radius', 25); await settle(t);
    t.eq('typing moves the slider', Number(slider(t, 'd-radius').value), 25);
    t.set('d-radius', 32);

    // another printer, other limits
    const loopMax = lim('d-loop-up')[1], keys = await fetch('/api/printers').then(r => r.json()).then(j => (j.printers || j).map(p => p.key || p.id));
    const own = J(IDS.map(lim));
    let other = null;
    for (const k of keys) { t.printer(k); await settle(t); if (J(IDS.map(lim)) !== own) { other = k; break; } }
    t.ok('(set-up) another printer has other limits', !!other, keys.join());
    t.eq('the slider ends follow the selected printer', IDS.map(ends), IDS.map(lim));
    slide(t, 'd-loop-up', 9999);
    t.ok('...so a slider cannot pass that printer\'s limit', Number(t.$('d-loop-up').value) <= lim('d-loop-up')[1], t.$('d-loop-up').value + ' > ' + lim('d-loop-up')[1]);
    letGo(t, 'd-loop-up');
    t.printer('trident'); await settle(t);
    t.eq('back on the first printer its limit is back', ends('d-loop-up')[1], loopMax);

    // one drag, one undo step -- also when the hand rests half way
    await t.fresh();
    const s = slider(t, 'd-height');
    undoDepth(t);                             // start-up itself may leave an entry
    t.pointer('pointerdown', s, 5, 5);
    [70, 80, 90].forEach(v => slide(t, 'd-height', v));
    await t.sleep(900);
    [95, 101].forEach(v => slide(t, 'd-height', v));
    t.pointer('pointerup', s, 5, 5); letGo(t, 'd-height');
    t.eq('the drag ended where it was let go', t.body().height, 101);
    t.eq('one drag is one undo step, even with a pause in it', undoDepth(t), 1);
    t.eq('...and undo brings back the value and the slider', await (async () => { await settle(t); return [t.body().height, Number(s.value)]; })(), [60, 60]);

    // a finger that only scrolls past
    t.pointer('pointerdown', s, 50, 5, { pointerType: 'touch' });
    slide(t, 'd-height', 130);
    t.pointer('pointercancel', s, 50, 40, { pointerType: 'touch' });
    t.eq('(must not fire) scrolling over a slider with a finger changes nothing', [t.body().height, Number(s.value)], [60, 60]);

    // wheel and fine steps
    const wheel = (el, dy, init) => { const e = new t.w.WheelEvent('wheel', Object.assign({ deltaY: dy, bubbles: true, cancelable: true }, init)); el.dispatchEvent(e); return e.defaultPrevented; };
    t.d.activeElement.blur();
    t.eq('(must not fire) the wheel scrolls the panel while the setting is not focused', [wheel(t.$('d-height'), -100), wheel(s, -100), t.body().height], [false, false, 60]);
    t.$('d-height').focus();
    wheel(t.$('d-height'), -100);
    t.eq('the wheel changes the focused setting by one step', t.body().height, 61);
    t.key('ArrowUp', t.$('d-height'), { shiftKey: true });
    t.near('Shift with an arrow key is a fine step', t.body().height, 61.1, 1e-9);
    const n = t.body().height;
    t.pointer('pointerdown', s, 5, 5, { shiftKey: true });
    slide(t, 'd-height', 70); slide(t, 'd-height', 100);
    t.near('Shift while dragging moves a tenth as far', t.body().height, n + 3, 0.06);
    t.pointer('pointerup', s, 5, 5); letGo(t, 'd-height');
    t.key('End', s);
    t.eq('End on a slider goes to the exact limit', t.body().height, lim('d-height')[1]);

    // changed mark and reset
    await t.fresh();
    await settle(t);
    t.eq('(must not fire) nothing is marked as changed in a new design', t.d.querySelectorAll('#design-group .is-changed').length, 0);
    t.set('d-xytwist', 1); t.set('d-lwoverride', 0.6); t.q('input[name="d-bottom"][value="open"]').click();
    await settle(t);
    t.eq('a changed setting gets a reset that names the setting and the default', resetOf(t, 'd-xytwist').getAttribute('aria-label'), 'Reset Twist (turns) to 0');
    const before = t.body();
    resetOf(t, 'd-xytwist').click();
    t.eq('reset puts back that one setting only', [t.body().xy_twist, sorted(Object.assign({}, before, { xy_twist: 0 })) === sorted(t.body())], [0, true]);
    t.click('undo-btn');
    t.eq('...as one undo step', t.body().xy_twist, 1);
    await settle(t);
    resetOf(t, 'd-lwoverride').click(); rowOf(t, 'd-bottom').querySelector('.ux-reset').click();
    t.eq('reset works for an optional value and for Bottom', [t.body().line_width, t.body().base_layers], [BEFORE.default.line_width, BEFORE.default.base_layers]);
    t.$('d-lwoverride').focus();
    t.click('mode-bar');
    t.eq('every slider has a name and stays out of the Tab order', [...t.d.querySelectorAll('.ux-slider')].filter(x => !x.getAttribute('aria-label') || x.tabIndex !== -1).length, 0);
    t.eq('every setting in the panel has a name for a screen reader', [...t.d.querySelectorAll('#design-group .drow > input, #design-group .drow > select')].filter(x => !(x.getAttribute('aria-label') || '').trim()).map(x => x.id), []);
    t.$('d-height').disabled = true; await settle(t);
    t.ok('a disabled setting has a disabled slider', slider(t, 'd-height').disabled, 'enabled');
  });

  // ---------------------------------------------------------------- panel
  Smoke.group('ux-panel', 'Panel: More settings, steps, keys and targets', 22, async t => {
    const more = s => t.$('sec-body-more-' + s), head = s => t.$('sec-head-more-' + s);
    const seen = id => t.onScreen(t.$(id));
    t.eq('the first step shows the settings most people need', ['d-shape', 'd-radius', 'd-height', 'd-xytwist'].map(seen), [true, true, true, true]);
    t.ok('...and keeps the rest closed', !seen('d-brim') && !seen('d-lh'), 'open');
    const count = () => Number(/\((\d+)\)/.exec(head('model').textContent)[1]);
    const rows = () => [...more('model').querySelectorAll('.drow')].filter(t.onScreen).length;
    head('model').click();
    t.eq('the count on More settings is the number of rows inside', count(), rows());
    t.q('input[name="d-bottom"][value="open"]').click(); await settle(t);
    t.eq('...also when some of them do not apply', count(), rows());
    t.ok('(must not fire) no change mark while the rows inside are at their defaults', !/changed/.test(head('model').textContent), head('model').textContent);
    t.set('d-brim', 3); await settle(t);
    t.ok('More settings says when something inside was changed', /1 changed/.test(head('model').textContent), head('model').textContent);
    await t.fresh({ trident_sections: t.w.localStorage.getItem('trident_sections') });
    t.ok('an opened More settings is still open after a reload', t.onScreen(t.$('d-brim')), 'closed');

    await t.fresh();
    const find = q => { t.type('param-search-input', q); return [...t.d.querySelectorAll('.param-search-item')].map(x => x.firstChild.textContent); };
    t.ok('the old technical name still finds a renamed setting', find('xy twist').includes('Twist (turns)') && find('hybrid wall').includes('Solid base walls'), J([find('xy twist'), find('hybrid wall')]));
    find('brim'); t.key('Enter', t.$('param-search-input')); await t.sleep(60);
    t.ok('choosing a search result opens More settings', seen('d-brim'), 'hidden');
    await t.fresh();
    t.ok('"Show setting" opens More settings on the right step', t.w.__revealControl('d-lwoverride') && now(t) === 'step-print' && seen('d-lwoverride'), now(t));
    await t.fresh();
    t.key('Tab'); head('model').focus(); head('model').dispatchEvent(new t.w.FocusEvent('focus'));   // a frame in the background gets no focus events
    t.ok('tabbing onto More settings opens it', seen('d-brim'), 'closed');
    t.ok('...without remembering that as a choice', !JSON.parse(t.w.localStorage.getItem('trident_sections') || '{}')['more-model'], 'stored');

    await t.fresh();
    t.q('.ux-all input').click();
    step(t, 'print');
    t.ok('"Always show all settings" opens it on every step', ['model', 'texture', 'print'].every(s => more(s).style.display !== 'none'), 'closed');
    await t.fresh({ 'ux-show-all': '1' });
    t.ok('...and is remembered', seen('d-brim'), 'closed');

    // step bar
    await t.fresh();
    const item = s => t.q('.step-item[data-step="' + s + '"]');
    item('model').focus();
    t.key('ArrowRight', item('model'));
    t.eq('the right arrow goes to the next step and takes the focus along', [now(t), t.d.activeElement.dataset.step], ['step-texture', 'texture']);
    t.key('End', item('texture')); t.key('ArrowLeft', item('generate'));
    t.eq('End and the left arrow work too', now(t), 'step-print');
    const A = t.w.Element.prototype, real = A.animate, runs = [];
    A.animate = function (k, o) { const a = real.call(this, k, o); runs.push({ el: this.id, k, o, a }); return a; };
    reduced(t, false);
    step(t, 'texture'); step(t, 'print');
    t.ok('a step slides in from the side it lies on, with transform and opacity only', runs.length === 2 && /-\d+px/.test(runs[0].k[0].transform) && /\(\d+px/.test(runs[1].k[0].transform) &&
      runs.every(r => r.o.duration <= 250 && Object.keys(r.k[0]).every(p => p === 'transform' || p === 'opacity')), J(runs.map(r => [r.k, r.o])));
    t.pointer('pointerdown', t.$('d-speed'), 5, 5);
    t.eq('any press finishes the movement at once', runs[1].a.playState, 'finished');
    reduced(t, true); runs.length = 0;
    step(t, 'model'); step(t, 'generate');
    t.eq('reduced motion: no movement, the step is simply there', [runs.length, now(t)], [0, 'step-generate']);
    A.animate = real;

    // curves without a mouse
    step(t, 'texture');
    const cv = t.$('amp-curve'), pts = () => t.body().amp_profile;
    cv.focus(); const p0 = pts();
    t.key('ArrowRight', cv); t.key('ArrowRight', cv); t.key('ArrowUp', cv);
    t.ok('the arrow keys move a point of the curve, inside the printer\'s limit', pts()[1][1] !== p0[1][1] && pts().every(p => p[1] <= t.w.__testAmpCeilings().hi + 1e-9), J(pts()));
    t.key('+', cv); const more1 = pts().length; t.key('Delete', cv);
    t.eq('+ adds a point and Delete removes it', [more1, pts().length], [p0.length + 1, p0.length]);

    // targets
    const small = [];
    ['model', 'texture', 'print', 'generate'].forEach(s => {
      step(t, s);
      t.d.querySelectorAll('#panel input, #panel select, #panel button, #panel [role=button]').forEach(e => {
        const r = e.getBoundingClientRect();
        if (t.onScreen(e) && r.width > 2 && (r.width < 23.9 || r.height < 23.9)) small.push(s + ':' + (e.id || e.className));
      });
    });
    t.eq('nothing to press in the panel is smaller than 24 px', small, []);
  });

  // ---------------------------------------------------------------- footer
  Smoke.group('ux-footer', 'Panel: Generate from anywhere and the shortcuts', 20, async t => {
    const foot = t.$('footer-generate'), gen = t.$('gen-btn');
    const line = o => new t.w.Response(J(o) + '\n');
    let sent = [], answer = null;
    t.onFetch((u, o) => {
      if (!/\/api\/generate/.test(u)) return undefined;
      sent.push([u, o.body]);
      return new Promise(r => { answer = r; });
    });
    const want = J(t.body());
    foot.click();
    t.ok('the footer sends the same request the Generate button does', sent.length === 1 && /generate_stream/.test(sent[0][0]) && sent[0][1] === want, J(sent).slice(0, 200));
    await settle(t);
    t.ok('while it runs the footer says so and does nothing', /^Generating/.test(foot.textContent) && foot.getAttribute('aria-disabled') === 'true' && gen.disabled, foot.textContent);
    foot.click(); t.key('Enter', t.d.body, { ctrlKey: true });
    t.eq('...a second press sends nothing', sent.length, 1);
    t.eq('...and the user stays on their step', now(t), 'step-model');
    answer(line({ type: 'error', error: 'the wall is too steep' }));
    await t.need('the button to come back', () => !gen.disabled);
    await settle(t);
    t.eq('an error takes the user to step 4, where it is explained', [now(t), t.$('gen-status').textContent], ['step-generate', 'the wall is too steep']);
    t.eq('...and the footer offers Generate again', [foot.textContent, foot.getAttribute('aria-disabled')], ['Generate', 'false']);

    const G = 'M83\nG1 X60 Y100 Z0.3 F1200\nG1 X90 Y140 E2\n';
    const result = (sev) => ({ type: 'done', result: { filename: 'x.gcode', gcode: G, report: '', stats: { filament_m: 1 },
      issues: sev ? ['probe may hit the wall'] : [], issues_detail: sev ? [{ text: 'probe may hit the wall', severity: sev, control: 'd-brim' }] : [] } });
    step(t, 'texture');
    t.key('Enter', t.$('d-waves'), { ctrlKey: true });
    t.eq('Ctrl+Enter generates, also from inside a number box', sent.length, 2);
    answer(line(result('danger')));
    await t.need('the finding to be listed', () => t.$('gen-issues').children.length > 0);
    await t.sleep(300);
    t.ok('a DANGER result keeps the user on its warning', t.$('mode-design').classList.contains('active') && now(t) === 'step-generate' && t.onScreen(t.$('gen-issues')), now(t));
    t.q('#gen-issues .gen-issue-jump').click(); await t.sleep(60);
    t.ok('...whose "Show setting" opens the closed part of the panel', now(t) === 'step-model' && t.onScreen(t.$('d-brim')), now(t));
    t.set('d-radius', 40); await settle(t);
    t.ok('after a change the footer says the G-code is outdated, in words', foot.textContent === 'Generate again' && /before your last change/.test(t.$('ux-footnote').textContent), foot.textContent + ' / ' + t.$('ux-footnote').textContent);
    foot.click(); answer(line(result(null)));
    await t.need('the viewer', () => t.$('mode-viewer').classList.contains('active'));
    t.ok('a clean result opens the G-code viewer as before', !t.$('step-nav').classList.contains('active'), 'footer still there');
    const n = sent.length;
    t.key('Enter', t.d.body, { ctrlKey: true });
    t.eq('(must not fire) Ctrl+Enter does nothing in the G-code viewer', sent.length, n);
    t.w.setAppMode('design'); t.click('zone-btn');
    t.key('Enter', t.d.body, { ctrlKey: true });
    t.eq('(must not fire) ...nor behind an open window', sent.length, n);
    t.click('zo-modal-close');

    step(t, 'generate');
    await t.need('one Generate button on step 4', () => !t.onScreen(foot));
    const prim = [...t.d.querySelectorAll('#panel .btn-primary')].filter(t.onScreen).map(b => b.id);
    t.eq('step 4 has one primary button', prim, ['gen-btn']);

    // shortcuts sheet
    const guide = () => t.$('guide-modal').getClientRects().length > 0;
    const dlg = () => t.d.querySelector('.ux-keys'), open = () => !!dlg() && !dlg().hidden;
    step(t, 'model');
    t.$('step-next').focus();
    t.key('?', t.$('step-next'));
    t.ok('? lists the shortcuts and puts the focus in the list', open() && dlg().contains(t.d.activeElement) && /Ctrl \+ Enter/.test(dlg().textContent), 'closed');
    t.ok('...in place of the guide, not on top of it', !guide(), 'guide open too');
    for (let i = 0; i < 5; i++) t.key('Tab', t.d.activeElement);
    t.ok('Tab stays inside it', dlg().contains(t.d.activeElement), t.d.activeElement.id);
    t.key('Escape', t.d.activeElement);
    t.eq('Esc closes it and gives the focus back', [open(), t.d.activeElement.id], [false, 'step-next']);
    t.key('?', t.$('param-search-input'));
    t.ok('(must not fire) a ? typed into the search box is just text', !open(), 'open');
    t.q('.ux-help').click(); [...dlg().querySelectorAll('button')].pop().click();
    t.ok('the how-to guide is one press away from it', !open() && guide(), 'closed');
  });

  // ---------------------------------------------------------------- phone
  Smoke.group('ux-phone', 'Panel on a phone: model on top, settings in a sheet', 18, async t => {
    const box = id => t.$(id).getBoundingClientRect();
    const size = async (x, y) => {
      t.frame.style.width = x + 'px'; t.frame.style.height = y + 'px';
      await t.need('the new size', () => t.w.innerWidth === x && Math.abs(t.$('canvas-wrap').clientHeight - t.canvas.clientHeight) < 2);
      await t.sleep(60);
    };
    await size(390, 844);
    const grip = t.q('.ux-grip'), half = box('panel').height;
    t.ok('the model is on top, the settings under it', box('canvas-wrap').bottom <= box('panel').top + 1 && box('canvas-wrap').height > 300, J([box('canvas-wrap'), box('panel')]));
    const reach = () => { const r = box('footer-generate'); const h = t.d.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2); return r.bottom <= 844 && r.bottom > 700 && !!h && h.id === 'footer-generate'; };
    const res = [];
    for (let i = 0; i < 3; i++) { grip.click(); await t.sleep(280); res.push([box('panel').height, box('canvas-wrap').height, reach(), t.d.documentElement.scrollWidth]); }
    t.ok('pressing the handle goes to large, small and back to half', res[0][0] > half + 100 && res[1][0] < 200 && Math.abs(res[2][0] - half) < 2, J(res));
    t.ok('the model stays in view at every size', res.every(r => r[1] >= 150), J(res));
    t.ok('Generate is in reach at every size', res.every(r => r[2]), J(res));
    t.ok('nothing scrolls sideways', res.every(r => r[3] <= 390), J(res));
    t.key('ArrowUp', grip); const up = box('panel').height; t.key('ArrowDown', grip); t.key('ArrowDown', grip);
    t.ok('the arrow keys do the same', up > half + 100 && box('panel').height < 200, up + ' ' + box('panel').height);
    t.w.__revealControl('d-brim'); await t.sleep(60);
    const r = box('d-brim');
    t.ok('"Show setting" raises a lowered sheet to the setting', box('panel').height > 300 && r.top > box('panel').top && r.bottom < box('step-nav').top + 1, J(r));
    const row = t.q('.ux-sheet-row'), y = box('panel').top + 20;
    t.pointer('pointerdown', row, 200, y); t.pointer('pointermove', row, 200, y - 60); t.pointer('pointermove', row, 200, y - 260);
    const mid = box('panel').height;
    await t.sleep(80);
    t.pointer('pointermove', row, 200, y - 261); t.pointer('pointerup', row, 200, y - 261);
    t.ok('the sheet follows a drag and settles at a size', mid > half + 150 && t.d.body.dataset.sheet === 'full', mid + ' ' + t.d.body.dataset.sheet);
    await t.sleep(20);
    reduced(t, true);
    const A = t.w.Element.prototype, real = A.animate; let n = 0;
    A.animate = function () { n++; return real.apply(this, arguments); };
    grip.click(); const quick = box('panel').height;
    A.animate = real;
    t.ok('reduced motion: the sheet is at its new size at once', n === 0 && quick < 200, n + ' ' + quick);
    t.q('.ux-setup').click(); await t.sleep(20);
    t.ok('printer and filament are one press away', t.onScreen(t.$('printer-combo-btn')) && t.onScreen(t.$('filament-combo-btn')) && t.d.activeElement.id === 'printer-combo-btn', t.d.activeElement.id);
    t.q('.ux-setup').click();
    t.$('mb-notice').style.display = ''; t.$('mb-notice').textContent = 'limit notice';
    t.ok('a printer notice shows even while they are folded away', !t.onScreen(t.$('printer-combo-btn')) && t.onScreen(t.$('mb-notice')), 'hidden');
    const thin = [];
    ['model', 'texture', 'print', 'generate'].forEach(s => {
      step(t, s);
      t.d.querySelectorAll('#panel button, #panel select, #panel input[type=number], #panel input[type=range], #panel [role=button]').forEach(e => {
        const b = e.getBoundingClientRect();
        if (t.onScreen(e) && b.width > 2 && b.height < 43.5) thin.push(s + ':' + (e.id || e.className) + ' ' + b.height);
      });
    });
    t.eq('buttons, boxes and sliders are 44 px high', thin, []);
    // a finger on a curve
    step(t, 'texture');
    const cv = t.$('sil-curve'); t.w.__revealControl('sil-curve'); await t.sleep(60);
    const c = cv.getBoundingClientRect(), before = J(t.body().radius_profile);
    const touch = (type, x, yy) => { const p = new t.w.Touch({ identifier: 1, target: cv, clientX: x, clientY: yy });
      const e = new t.w.TouchEvent(type, { touches: type === 'touchend' ? [] : [p], changedTouches: [p], bubbles: true, cancelable: true }); cv.dispatchEvent(e); return e.defaultPrevented; };
    let py = null;                                   // where the last point sits
    for (let i = 0; i < 40 && py === null; i++) { const q = c.top + c.height * i / 40; if (touch('touchstart', c.right - 5, q)) py = q; else touch('touchend', c.right - 5, q); }
    touch('touchmove', c.right - 5, py + 15); touch('touchend', c.right - 5, py + 15);
    t.ok('a finger can drag a curve point', py !== null && J(t.body().radius_profile) !== before, py);
    t.eq('(must not fire) a touch beside the points is left to scrolling', touch('touchstart', c.left + c.width * .3, c.bottom - 3), false);
    await size(360, 640);
    t.$('panel-scroll').scrollTop = 200; await t.sleep(60);
    const at = t.$('panel-scroll').scrollTop;
    t.w.setAppMode('viewer'); await t.sleep(60);
    const top = t.$('panel-scroll').scrollTop;
    t.w.setAppMode('design'); await t.sleep(60);
    t.eq('the G-code viewer opens at its top and Design comes back where it was', [at > 0, top, t.$('panel-scroll').scrollTop], [true, 0, at]);
    t.eq('no sideways scrolling at 360 px on any step', ['model', 'texture', 'print', 'generate'].map(s => { step(t, s); const p = t.$('panel-scroll'); return [t.d.documentElement.scrollWidth, p.scrollWidth - p.clientWidth]; }), [[360, 0], [360, 0], [360, 0], [360, 0]]);
    await size(1280, 800);
    t.ok('back at desktop width the panel is beside the model again', box('panel').right <= box('canvas-wrap').left + 12 && !t.onScreen(row) && t.onScreen(t.$('printer-combo-btn')), J(box('panel')));
    t.ok('(must not fire) the handle row is not there on a desktop', row.getClientRects().length === 0, 'shown');
  });
})();
