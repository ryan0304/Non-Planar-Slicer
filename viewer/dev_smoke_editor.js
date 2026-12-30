/* dev_smoke_editor.js - tests of the design panel: printers, import form, curves,
   filaments, files, undo, presets, issue rows, guide, layout.
   Expected limits are the numbers each printer profile documents. */
(function () {
  'use strict';
  const near = (a, b, tol) => Math.abs(a - b) <= tol;
  const J = JSON.stringify;

  // name: bed mm, Z max, wave ceiling, nozzle max, bed max (trident_gcode/profile.py).
  // Loop height is min(ceiling, 1.6 support reach); rows are 0.3 less.
  const PRINTERS = {
    trident: [235, 160, 0.95, 300, 120], bambu_a1: [256, 256, 4, 300, 100], bambu_a1_mini: [180, 180, 4, 300, 100],
    bambu_p1s: [256, 256, 4, 300, 110], bambu_p2s: [256, 256, 4, 300, 110], bambu_x1c: [256, 256, 4, 300, 110],
    creality_ender3: [220, 250, 1, 260, 100], creality_ender3_v2: [220, 250, 1, 260, 100],
    creality_ender3_s1: [220, 270, 1, 300, 110], creality_ender3_v3_se: [220, 250, 1, 260, 100],
    creality_ender3_v3_ke: [220, 240, 1, 300, 100], creality_ender5_plus: [350, 400, 1, 260, 110],
    creality_cr10: [300, 400, 1, 260, 100], creality_k1: [220, 250, 1, 300, 100], creality_k1_max: [300, 300, 1, 300, 100]
  };

  // ---------------------------------------------------------------- printers
  Smoke.group('printers', 'Printers and limits', 37, async t => {
    const w = t.w, zc = w.__zAmpCapFor, amp = w.__previewAmpMax, ceil = w.__testAmpCeilings;
    const txt = id => t.$(id).textContent;
    t.eq("z_amp_max of 0 stays 0 (not another printer's ceiling)", zc(0), 0);
    t.eq('absent z_amp_max falls back to the conservative 0.4, never 0.95', [zc(undefined), zc(NaN), zc(Infinity), zc(null)], [0.4, 0.4, 0.4, 0.4]);
    t.eq('preview exposes its amplitude clamp for inspection', typeof amp, 'function');

    // Every printer, picked in the list like a user does.
    const list = (await (await w.fetch('/api/printers')).json()).printers;
    const keys = Object.keys(PRINTERS);
    t.eq('printer registry loop actually has printers to iterate (fetch did not silently return empty)', list.map(p => p.key).sort(), keys.slice().sort());
    const bad = [], bands = [];
    const cv = t.$('amp-curve');
    const onCanvas = r => !!r && r.x >= 0 && r.y >= 0 && r.x + r.w <= cv.width && r.y + r.h <= cv.height;
    // Radius 32, 5 waves, slope limit 0.25: the slope allows 0.25 * 32 / 5 = 1.60 mm.
    t.set('d-radius', 32); t.set('d-waves', 5);
    for (const k of keys.slice(1).concat(keys[0])) {
      const [bed, z, cap, nozzle, bedT] = PRINTERS[k], up = Math.min(cap, 1.6), row = +(up - 0.3).toFixed(2);
      t.click('printer-combo-btn');
      t.click('printer-combo-opt-' + k);
      const name = list.find(p => p.key === k).name;
      const got = [t.body().printer, txt('printer-combo-label'), amp(), +t.$('d-loop-up').max, +t.$('d-loop-row').max, +t.$('d-nozzletemp').max, +t.$('d-bedtemp').max];
      const want = [k, name, cap, up, row, nozzle, bedT];
      if (J(got) !== J(want)) bad.push(k + ' got ' + J(got) + ' want ' + J(want));
      const sum = txt('mb-summary');
      if (!sum.includes(bed + 'x' + bed) || !sum.includes('Z' + z) || !new RegExp('<= ' + cap + '(\\.0+)?mm').test(sum)) bad.push(k + ' summary ' + sum);
      const c = ceil();
      if (!near(c.wall.val, cap, 0.01) || !onCanvas(c.wall.rect)) bands.push(k + ' wall ' + J(c.wall));
      if ((c.soft !== null) !== (1.6 < cap)) bands.push(k + ' band ' + J(c.soft));
      if (c.soft && !(near(c.soft.val, 1.6, 0.01) && onCanvas(c.soft.rect) && near(c.soft.bandTop, 8, 0.01) && c.soft.bandBottom > 8)) bands.push(k + ' band ' + J(c.soft));
    }
    t.ok('every printer: request, label, summary, wave, loop and temperature limits are its own', bad.length === 0, bad.join('; '));
    t.ok('every printer in /api/printers: hard wall matches z_amp_max, on-canvas, band shown iff the fixed 1.60 slope cap is below it', bands.length === 0, bands.join('; '));

    // The draft's own clamp. 5 waves of 2.34 mm on a 0.3 mm spiral: crest to trough is
    // twice the allowed amplitude, plus up to one layer of climb.
    const wave = key => {
      t.printer(key);
      const p = w.generatePreview(Object.assign(t.body(), { amp_profile: [[0, 2.34], [1, 2.34]], z_waves: 5, radius: 32, height: 60 }), { base_layers: 0, brim: 0, skirt: 0, base_style_applies: true });
      const n = p.length / 3, ys = [];
      for (let i = n >> 1; i < (n >> 1) + 240; i++) ys.push(p[i * 3 + 1]);
      return Math.max(...ys) - Math.min(...ys);
    };
    for (const [k, v] of [['trident', 0.95], ['bambu_a1', 4], ['creality_ender3', 1]]) {
      t.printer(k);
      t.eq('draft amplitude clamp follows ' + k + ' (' + v + '), not a hardcoded 0.95', amp(), v);
    }
    const wide = wave('bambu_a1'), narrow = wave('trident');
    t.ok('a 2.34mm amplitude draws a bigger draft wave on a 4.0mm machine than on a 0.95mm one', wide >= 4.67 && wide <= 5.0, 'bambu_a1 ' + wide + ', want 4.68 to 4.98');
    t.ok('the 0.95mm machine still clamps its draft at its own ceiling', narrow >= 1.89 && narrow <= 2.21, 'trident ' + narrow + ', want 1.90 to 2.20');

    // Loading a design moves every ceiling with its printer, both ways.
    const steep = [[0, 0], [0.3, 2.34], [0.6, 3.5], [1, 1]];
    t.printer('trident');
    await t.load(Object.assign(t.body(), { printer: 'bambu_a1', amp_profile: steep }));
    t.ok('loading a 4.0mm design while on a 0.95mm printer raises every ceiling with it',
      t.body().printer === 'bambu_a1' && ceil().hi === 4 && amp() === 4 && J(t.body().amp_profile) === J(steep), J([ceil().hi, amp(), t.body().amp_profile]));
    await t.load(Object.assign(t.body(), { printer: 'trident', amp_profile: steep }));
    t.eq('THE GUARD -- loading that design onto the 0.95mm printer clamps the points, so the panel never sends an amplitude the server would clamp away',
      [ceil().hi, amp(), t.body().amp_profile.map(p => p[1])], [0.95, 0.95, [0, 0.95, 0.95, 0.95]]);
    t.click('printer-combo-btn'); t.click('printer-combo-opt-bambu_a1');
    t.set('d-nozzletemp', 300);
    t.click('printer-combo-btn'); t.click('printer-combo-opt-creality_ender3');
    t.eq('a 300 C override comes down to 260 C on an Ender 3', [t.$('d-nozzletemp').value, t.body().nozzle_temp], ['260', 260]);
    t.ok('...and the panel says values were clamped', t.shown('mb-notice') && /clamped to fit/.test(txt('mb-notice')), txt('mb-notice'));
    t.click('fm-reset-nozzle');

    // Slope readout and curve ceilings, on made-up printers. Default wave curve peaks at
    // 0.8 mm: 0.8 * 5 waves / 32 mm = slope 0.125.
    const flat = [0, 0.2, 0.4, 0.6, 0.8, 1].map(x => [x, 1]);
    const curve = [[0, 0], [0.2, 0.3], [0.4, 0.6], [0.6, 0.8], [0.8, 0.8], [1, 0.5]];
    const fake = (key, o) => { w.__testInjectPrinter(Object.assign({ key, name: 'Test ' + key, bed: [235, 235], z_amp_max: 4, quality_slope_max: 0.25, has_probe: false }, o)); t.printer(key); };
    w.__testSetCurves(curve, flat);
    fake('t_loose', {});
    t.ok('printer declaring quality_slope_max 0.25: peak slope 0.125 reads ok', /0\.1[23]\d* *\/ 0\.25 {2}ok\s*$/.test(txt('slope-read')), txt('slope-read'));
    fake('t_tight', { quality_slope_max: 0.1 });
    t.ok('THE GUARD -- same design, a printer declaring quality_slope_max 0.10, now reads TOO STEEP (this is what catches a re-hardcoded SLOPE_LIMIT)', /\/ 0\.10 {2}TOO STEEP/.test(txt('slope-read')), txt('slope-read'));
    fake('t_probeless', { z_amp_max: 0.5 });
    t.ok('has_probe:false: amp hint never says "probe keep-out"', !/probe keep-out/.test(txt('amp-limit-hint')), txt('amp-limit-hint'));
    t.ok('has_probe:false: loop-height note never says "probe keep-out"', !/probe keep-out/.test(txt('loop-zcap')), txt('loop-zcap'));
    t.ok('...and the amp hint still explains the low ceiling as "z-amp ceiling"', /z-amp ceiling/.test(txt('amp-limit-hint')), txt('amp-limit-hint'));
    fake('t_probed', { z_amp_max: 0.5, has_probe: true });
    t.ok('positive control: has_probe:true with the same low ceiling DOES say probe keep-out', /probe keep-out/.test(txt('amp-limit-hint')) && /probe keep-out/.test(txt('loop-zcap')), txt('amp-limit-hint') + ' | ' + txt('loop-zcap'));
    fake('t_wide', {});
    let c = ceil();
    t.ok('wide printer (z_amp_max 4.0): hard wall is at hi and its label stays on-canvas', near(c.wall.val, 4, 0.01) && /^amp limit 4/.test(c.wall.label) && onCanvas(c.wall.rect), J(c.wall));
    t.ok('wide printer: slope cap (1.60) binds inside the wall -- band shown, on-canvas label',
      !!c.soft && near(c.soft.val, 1.6, 0.01) && /^slope cap 1\.60/.test(c.soft.label) && near(c.soft.bandTop, 8, 0.01) && c.soft.bandBottom > 8 && onCanvas(c.soft.rect), J(c.soft));
    w.__testSetCurves([[0, 0], [0.2, 0.3], [0.4, 0.6], [0.6, 2.34], [0.8, 0.8], [1, 0.5]], null);
    t.ok('a control point above the slope cap is never clamped to it', t.body().amp_profile.some(p => near(p[1], 2.34, 1e-6)), J(t.body().amp_profile));
    t.ok('...and the slope readout flags it red (over), not silently accepted', t.$('slope-read').classList.contains('err') && /TOO STEEP/.test(txt('slope-read')), txt('slope-read'));
    w.__testSetCurves(curve, null);
    fake('t_narrow', { z_amp_max: 0.95 });
    c = ceil();
    t.ok('narrow printer (z_amp_max 0.95): hard wall label stays on-canvas (THE CLIPPING REGRESSION -- the old code drew this at py(hi)-2, above y=0)',
      near(c.wall.val, 0.95, 0.01) && /^amp limit 0\.95/.test(c.wall.label) && onCanvas(c.wall.rect), J(c.wall));
    t.eq('narrow printer: slope cap (1.60) does NOT bind above the wall (0.95) -- no band', c.soft, null);
    t.set('d-waves', 0);
    t.ok('0 waves: readout reports ok (no slope to violate)', /ok\s*$/.test(txt('slope-read')) && !/TOO STEEP/.test(txt('slope-read')), txt('slope-read'));
    c = ceil();
    t.ok('0 waves: no soft limit band, hard wall still marks the plain amp limit', c.soft === null && near(c.wall.val, 0.95, 0.01) && /^amp limit 0\.95/.test(c.wall.label), J(c));
    t.set('d-waves', 12);                         // 0.05 * 32 / 12 = 0.133 mm on a 4 mm axis
    fake('t_sliver', { quality_slope_max: 0.05 });
    c = ceil();
    t.ok('tiny slope cap (0.16 on a 4.0 axis): band present, finite, on-canvas, not inverted',
      !!c.soft && near(c.soft.val, 0.1333, 0.001) && c.soft.bandTop < c.soft.bandBottom && isFinite(c.soft.bandBottom) && onCanvas(c.soft.rect) && onCanvas(c.wall.rect), J(c));
    fake('t_zero', { quality_slope_max: 0 });
    c = ceil();
    t.ok('quality_slope_max 0: every amplitude is over -- band covers the whole axis, no NaN', !!c.soft && near(c.soft.val, 0, 1e-6) && isFinite(c.soft.bandTop) && near(c.soft.bandBottom, cv.height - 12, 0.5) && onCanvas(c.soft.rect), J(c.soft));
    t.set('d-waves', 5);                          // 0.125 * 32 / 5 = 0.80, exactly the ceiling
    fake('t_exact', { z_amp_max: 0.8, quality_slope_max: 0.125 });
    t.eq('slope cap exactly equal to z_amp_max: treated as not binding -- no band', ceil().soft, null);
    t.printer('trident');
    t.eq('back on the Trident the wave ceiling is 0.95 again', [amp(), ceil().hi], [0.95, 0.95]);
    // Loop styles on a machine with more room are covered in the loops group.
    t.click('printer-combo-btn'); t.click('printer-combo-opt-bambu_a1');
    t.click('printer-combo-btn'); t.click('printer-combo-opt-trident');
    // The A1 mini plate is 180 mm, so a part in its middle is at X90 Y90. The scene has the
    // plate in the middle too, so the wall (above the prime line) must be centred on 0, 0.
    t.set('d-height', 12);
    for (const k of ['trident', 'bambu_a1_mini']) {
      t.click('printer-combo-btn'); t.click('printer-combo-opt-' + k);
      await t.generate();
      const e = w.__lastData.ext, x = [1e9, -1e9], z = [1e9, -1e9];
      for (let i = 0; i < e.length; i += 3) if (e[i + 1] > 5) { x[0] = Math.min(x[0], e[i]); x[1] = Math.max(x[1], e[i]); z[0] = Math.min(z[0], e[i + 2]); z[1] = Math.max(z[1], e[i + 2]); }
      const at = [(x[0] + x[1]) / 2, (z[0] + z[1]) / 2];
      t.ok('G-code for the ' + k + ' is drawn in the middle of the plate', near(at[0], 0, 0.5) && near(at[1], 0, 0.5), 'drawn at ' + at.map(v => v.toFixed(1)));
      w.setAppMode('design');
    }
    t.click('printer-combo-btn'); t.click('printer-combo-opt-trident');
    t.ok('the printer list is closed after picking', !t.$('printer-combo-list').classList.contains('open'), 'open');
    t.eq('the picked printer is what gets saved', t.stored().printer, 'trident');
  });

  // ---------------------------------------------------------------- printer import
  const INI = ['printer_model = Smoke Ender', 'bed_shape = 0x0,220x0,220x220,0x220', 'max_print_height = 250',
    'machine_max_feedrate_x = 200,100', 'machine_max_feedrate_z = 8,4', 'machine_max_acceleration_x = 1000,960',
    'machine_max_acceleration_z = 100,100', 'nozzle_diameter = 0.4', 'gcode_flavor = marlin',
    'start_gcode = G28 ; home all axes\\nM140 S[first_layer_bed_temperature]\\nM104 S[first_layer_temperature]\\nM190 S[first_layer_bed_temperature]\\nM109 S[first_layer_temperature]\\nM83\\nG92 E0',
    'end_gcode = M104 S0\\nM140 S0\\nM84'].join('\n');

  Smoke.group('import', 'Printer import form', 32, async t => {
    const w = t.w, txt = id => t.$(id).textContent;
    const field = n => t.q('#printer-modal [data-field="' + n + '"]');
    const review = () => t.need('the review page', () => t.shown('pm-stage-review'));
    const idle = async () => { await t.sleep(360); await t.need('validation', () => pending === 0); };   // 350 ms typing pause in the form
    let pending = 0;
    t.onFetch((u, o) => { if (/printer\/validate/.test(u)) { pending++; const p = w.__realFetch(u, o); p.finally(() => { setTimeout(() => pending--, 30); }); return p; } });
    t.ok('Add-printer modal starts closed', !t.shown('printer-modal'), 'open');
    t.click('printer-add-btn');
    t.ok('the + icon opens the add-printer modal', t.shown('printer-modal'), 'closed');
    t.click('pm-cancel-btn');
    t.ok('Cancel closes the add-printer modal', !t.shown('printer-modal'), 'open');
    t.click('printer-add-btn');

    t.give('pm-file', 'notes.txt', 'hello, this is not a printer');
    await t.need('the parse error', () => t.shown('pm-parse-error'));
    t.ok('a file that is no printer config is refused with a reason', txt('pm-parse-error').length > 5 && t.shown('pm-stage-drop'), txt('pm-parse-error'));

    // A good file: every number on the form is the one in the file.
    t.give('pm-file', 'smoke.ini', INI);
    await review();
    t.ok('a good config opens the review page and clears the error', !t.shown('pm-parse-error') && !t.shown('pm-stage-drop'), 'error still up');
    t.eq('bed, height, speeds and nozzle are read from the file',
      ['bed_size_x', 'bed_size_y', 'z_max', 'max_velocity', 'max_z_velocity', 'max_accel', 'nozzle_diameter'].map(n => +field(n).value), [220, 220, 250, 200, 8, 1000, 0.4]);
    t.eq('the name is read from the file', t.$('pm-name').value, 'Smoke Ender');
    t.ok('the start G-code keeps its G28 and M83', /^G28/m.test(t.$('pm-start-gcode').value) && /^M83/m.test(t.$('pm-start-gcode').value), t.$('pm-start-gcode').value);
    t.eq('a clean file can go on to the next page', t.$('pm-save-btn').disabled, false);
    t.eq('...and shows no blocking error', t.d.querySelectorAll('.pm-issue-error').length, 0);

    // Edit: M82 makes the printer over-extrude from the first move.
    const start = t.$('pm-start-gcode').value;
    t.type('pm-start-gcode', start.replace('M83', 'M82'));
    await idle();
    t.ok('M82 (absolute extrusion) blocks saving', t.$('pm-save-btn').disabled && /M82|absolute/i.test(txt('pm-report')), txt('pm-report'));
    t.type('pm-start-gcode', start.replace(/^G28.*$/m, '; G28 is done elsewhere'));
    await idle();
    t.ok('a G28 only in a comment does not count as homing', t.$('pm-save-btn').disabled && /G28/.test(txt('pm-report')), txt('pm-report'));
    const fix = [...t.d.querySelectorAll('.pm-quickfix')].find(b => /G28/.test(b.textContent));
    t.ok('the homing error offers Insert G28', !!fix, 'no button');
    if (fix) fix.click();
    await idle();
    t.ok('Insert G28 puts a real G28 first and clears the block', /^G28/.test(t.$('pm-start-gcode').value) && !t.$('pm-save-btn').disabled, txt('pm-report'));
    t.type('pm-start-gcode', start.replace('M83\n', 'M83\nM502\n'));
    await idle();
    t.ok('M502 (factory reset) is taken out and listed', t.shown('pm-stripped') && /M502/.test(txt('pm-stripped-list')), txt('pm-stripped'));
    t.type('pm-start-gcode', start);
    const vel = field('max_z_velocity');
    vel.value = '9999'; t.fire(vel, 'input');
    await idle();
    t.ok('a 9999 mm/s Z speed is not accepted as it is', +field('max_z_velocity').value < 9999 || t.$('pm-save-btn').disabled || /max_z_velocity|Z (speed|velocity)/i.test(txt('pm-report')), field('max_z_velocity').value + ' ' + txt('pm-report'));
    vel.value = '8'; t.fire(vel, 'input');
    await idle();

    // Clearance page, then save.
    t.click('pm-save-btn');
    t.ok('Next goes to the clearance page', t.shown('pm-stage-clearance') && !t.shown('pm-stage-review'), 'not shown');
    const guess = parseFloat(t.$('pm-clearance-input').value);
    t.ok('an unknown clearance starts conservative, never at another printer\'s 0.95', guess >= 0 && guess <= 0.5, guess);
    t.click('pm-back-btn');
    t.ok('Back returns to the review page', t.shown('pm-stage-review'), 'not shown');
    t.click('pm-save-btn');
    t.type('pm-clearance-input', '0.7');
    await idle();
    t.click('pm-save-btn');
    await t.need('the form to close after saving', () => !t.shown('printer-modal'));
    const key = t.body().printer;
    t.ok('the saved printer is selected', !(key in PRINTERS) && txt('printer-combo-label') === 'Smoke Ender', key + ' ' + txt('printer-combo-label'));
    t.eq('its clearance is the wave ceiling now', [w.__previewAmpMax(), w.__testAmpCeilings().hi], [0.7, 0.7]);
    t.ok('its bed and height are in the summary', /220x220/.test(txt('mb-summary')) && /Z250/.test(txt('mb-summary')), txt('mb-summary'));
    t.eq('it is kept in this browser', JSON.parse(w.localStorage.getItem(Object.keys(w.localStorage).find(k => /printer/i.test(k) && /Smoke Ender/.test(w.localStorage.getItem(k))) || '') || '[]').length, 1);
    const g = await t.generate();
    const gcode = w.__lastData;
    t.ok('the server generates for it', !!gcode && gcode.extrudeCount > 1000 && !t.$('gen-status').classList.contains('err'), g);

    // Edit and delete.
    w.setAppMode('design');
    t.click('printer-edit-btn');
    await review();
    t.eq('Edit opens it with its own values', [t.$('pm-name').value, +field('max_z_velocity').value], ['Smoke Ender', 8]);
    t.type('pm-name', 'Smoke Ender 2');
    await idle();
    t.click('pm-save-btn');
    t.eq('...including the clearance', +t.$('pm-clearance-input').value, 0.7);
    t.click('pm-save-btn');
    await t.need('the edit to be saved', () => !t.shown('printer-modal'));
    t.eq('saving an edit renames it instead of adding a second', [t.body().printer === key, txt('printer-combo-label'), [...t.d.querySelectorAll('.mb-combo-option')].filter(o => /Smoke/.test(o.textContent)).length], [true, 'Smoke Ender 2', 1]);
    t.click('printer-edit-btn');
    await review();
    t.click('printer-delete-btn');
    t.ok('Delete asks first', /confirm/i.test(txt('printer-delete-btn')) && t.body().printer === key, txt('printer-delete-btn'));
    t.click('printer-delete-btn');
    await t.need('the deletion', () => t.body().printer !== key);
    t.eq('after deleting, the Trident and its own limit are back', [t.body().printer, w.__previewAmpMax()], ['trident', 0.95]);
    t.eq('...and it is gone from the list', [...t.d.querySelectorAll('.mb-combo-option')].filter(o => /Smoke/.test(o.textContent)).length, 0);
    t.click('printer-edit-btn');
    await review();
    t.ok('editing a built-in printer makes a copy and cannot delete it', /-custom$/.test(t.$('pm-name').value) && !t.shown('printer-delete-btn'), t.$('pm-name').value);
    t.key('Escape');
    t.ok('Escape closes the form', !t.shown('printer-modal'), 'open');
  });

  // ---------------------------------------------------------------- curves
  Smoke.group('curves', 'Curve editors', 17, async t => {
    const w = t.w;
    // The three editors share one drawing area: 4 px left and right, 8 above, 12 below.
    const editor = (id, lo, hi, prof) => {
      const cv = t.$(id);
      const at = (x, v) => {
        const r = cv.getBoundingClientRect();
        return [r.left + (4 + x * (cv.width - 8)) * r.width / cv.width, r.top + (8 + (1 - (v - lo) / (hi - lo)) * (cv.height - 20)) * r.height / cv.height];
      };
      const ev = (type, target, p, o) => target.dispatchEvent(new w.MouseEvent(type, Object.assign({ clientX: p[0], clientY: p[1], button: 0, bubbles: true, cancelable: true }, o)));
      return { get: () => t.body()[prof], ev, at,
        drag(from, to, o) { ev('mousedown', cv, at(...from)); ev('mousemove', w, at(...to), o); ev('mouseup', w, at(...to)); },
        dbl(p) { ev('dblclick', cv, at(...p)); }, right(p) { ev('contextmenu', cv, at(...p), { button: 2 }); } };
    };
    const round = p => p.map(q => q.map(v => +v.toFixed(2)));
    w.__revealControl('amp-curve');
    await t.need('the wave curve to be on screen', () => t.onScreen(t.$('amp-curve')));
    const amp = editor('amp-curve', 0, 0.95, 'amp_profile');
    w.__histEndRun();
    const undo0 = w.__hist().undo;
    await t.drawn(() => amp.drag([0.4, 0.6], [0.5, 0.3]));
    // A pixel is 0.95 / 100-odd, so 0.02 is about two pixels.
    let p = amp.get()[2];
    t.ok('dragging a wave point sets height 0.5 and 0.30 mm', near(p[0], 0.5, 0.01) && near(p[1], 0.3, 0.02), J(p));
    t.eq('...as one undo step', w.__hist().undo, undo0 + 1);
    amp.drag([0.5, p[1]], [0.95, 0.3]);
    t.ok('a point cannot pass its neighbour', amp.get()[2][0] < amp.get()[3][0] && near(amp.get()[2][0], 0.6, 0.01), J(round(amp.get())));
    amp.drag([1, 0.5], [0.5, 5]);
    t.ok('the last point stays at the top and stops at the 0.95 ceiling', near(amp.get()[5][0], 1, 1e-9) && near(amp.get()[5][1], 0.95, 1e-9), J(amp.get()[5]));
    t.click('amp-reset');
    t.eq('Reset brings the default curve back', round(amp.get()), [[0, 0], [0.2, 0.3], [0.4, 0.6], [0.6, 0.8], [0.8, 0.8], [1, 0.5]]);
    amp.ev('mousedown', t.$('amp-curve'), amp.at(0.4, 0.6));
    const grabbed = amp.get()[2][1];
    amp.ev('mousemove', w, amp.at(0.4, 0.1), { shiftKey: true });
    amp.ev('mouseup', w, amp.at(0.4, 0.1));
    t.near('Shift moves a point a fifth of the way', amp.get()[2][1], grabbed + (0.1 - grabbed) * 0.2, 0.02);
    amp.dbl([0.9, 0.1]);
    t.ok('double click adds a point there', amp.get().length === 7 && amp.get().some(q => near(q[0], 0.9, 0.01) && near(q[1], 0.1, 0.02)), J(round(amp.get())));
    amp.right([0.9, 0.1]);
    t.eq('right click removes it', amp.get().length, 6);
    amp.right([0, 0]);
    t.eq('an end point cannot be removed', amp.get().length, 6);

    w.__revealControl('sil-curve');
    await t.need('the silhouette curve to be on screen', () => t.onScreen(t.$('sil-curve')));
    const sil = editor('sil-curve', 0.5, 1.3, 'radius_profile');
    await t.drawn(() => sil.drag([0.4, 1], [0.4, 0.7]));
    p = sil.get()[2];
    t.ok('dragging a silhouette point sets 0.7 of the radius', near(p[0], 0.4, 0.01) && near(p[1], 0.7, 0.02), J(p));
    // Radius 32: the wall at 0.4 of the height is 32 * that value.
    const wallR = () => {
      const pts = w.generatePreview(Object.assign(t.body(), { bed_center: [117.5, 117.5], z_waves: 0 }), { base_layers: 0, brim: 0 });
      const i = 3 * Math.round(pts.length / 3 * 0.4);
      return Math.hypot(pts[i], pts[i + 2]);
    };
    t.near('...and the draft wall follows', wallR(), 32 * p[1], 0.3);
    const sharp = t.body().radius_profile_smooth;
    t.tick('sil-smooth', true);
    t.eq('Smooth is sent with the request', [sharp, t.body().radius_profile_smooth], [false, true]);
    t.click('sil-reset');
    t.eq('Reset makes the silhouette straight', sil.get().map(q => q[1]), [1, 1, 1, 1, 1, 1]);

    w.__revealControl('width-curve');
    await t.need('the width curve to be on screen', () => t.onScreen(t.$('width-curve')));
    const width = editor('width-curve', 0.6, 1.8, 'width_profile');
    const w0 = width.get();
    width.drag([w0[0][0], w0[0][1]], [0, 1.5]);
    t.near('dragging the first width point sets 1.5 times the line', width.get()[0][1], 1.5, 0.03);
    t.near('...and it stays at the bottom', width.get()[0][0], 0, 1e-9);
    t.click('width-reset');
    t.ok('Reset makes the width even', width.get().every(q => near(q[1], 1, 1e-9)), J(width.get()));
    t.ok('every curve sent is in order from 0 to 1', ['amp_profile', 'radius_profile', 'width_profile'].every(k => {
      const c = t.body()[k]; return c[0][0] === 0 && c[c.length - 1][0] === 1 && c.every((q, i) => !i || q[0] > c[i - 1][0]);
    }), J(t.body().amp_profile));
  });

  // ---------------------------------------------------------------- filaments
  const CUSTOMS = 'trident_custom_filaments';
  Smoke.group('filaments', 'Filaments', 40, async t => {
    const w = t.w, sel = t.$('d-filament'), list = t.$('filament-combo-list');
    const label = () => t.$('filament-combo-label').textContent;
    const undef = v => v === undefined ? 'absent' : v;
    t.ok('filament dropdown fetched real profiles (more than just the generic fallback)', sel.options.length > 1, sel.options.length);
    t.click('filament-combo-btn');
    t.ok('clicking the filament combo opens its list', list.classList.contains('open'), list.className);
    t.eq('the open list is populated from the real <select>, not left empty', list.children.length, sel.options.length);
    const target = sel.options[1];
    list.children[1].click();
    t.eq('picking a filament from the list updates the real <select>', sel.value, target.value);
    t.eq('...and updates design.filament to match', t.body().filament, target.value);
    t.eq('...and updates the combo label text', label(), target.textContent);
    t.ok('picking a filament closes the list', !list.classList.contains('open'), 'open');
    // Nozzle and bed temperatures each built-in material documents.
    const temps = ['pla', 'petg', 'abs', 'tpu'].map(k => { t.set('d-filament', k); return [k, +t.$('d-nozzletemp').value, +t.$('d-bedtemp').value, t.body().filament]; });
    t.eq('each material shows its own temperatures and is sent', temps, [['pla', 210, 60, 'pla'], ['petg', 240, 70, 'petg'], ['abs', 255, 100, 'abs'], ['tpu', 230, 50, 'tpu']]);

    t.ok('filament settings modal starts closed', !t.shown('filament-modal'), 'open');
    t.click('filament-edit-btn');
    t.ok('the Edit icon opens the filament settings modal', t.shown('filament-modal'), 'closed');
    t.ok('the "Save as custom filament" row is visible (B1: custom filaments work now)', t.shown('fm-custom-row'), 'hidden');
    // A custom made from PETG with its own 233 C.
    t.set('d-filament', 'petg');
    t.set('d-nozzletemp', 233);
    t.type('fm-custom-name', 'devsmoke test filament');
    t.click('fm-save-custom-btn');
    t.eq('saving a custom filament selects it in the dropdown', sel.value, 'custom_devsmoke_test_filament');
    const b = t.body();
    t.ok('...and the request never carries a custom_* filament key', !/^custom_/.test(b.filament), b.filament);
    t.eq('...and the request resolves to the material the custom was derived from', b.filament, 'petg');
    t.eq("...and the request carries the custom's own nozzle_temp as an override", b.nozzle_temp, 233);
    t.set('d-filament', 'pla');
    t.set('d-filament', 'custom_devsmoke_test_filament');
    t.eq('picking it again later still sends petg at 233 C', [t.body().filament, t.body().nozzle_temp], ['petg', 233]);
    t.click('fm-delete-custom-btn');
    if (/confirm/i.test(t.$('fm-delete-custom-btn').textContent)) t.click('fm-delete-custom-btn');
    t.ok('Delete takes it out of the list and of this browser', ![...sel.options].some(o => /devsmoke/.test(o.value)) && !/devsmoke/.test(w.localStorage.getItem(CUSTOMS) || ''), w.localStorage.getItem(CUSTOMS));
    t.ok('...and what is sent next is a real material', ['pla', 'petg', 'abs', 'tpu'].includes(t.body().filament), t.body().filament);
    t.click('fm-modal-done');
    t.ok('Done closes the filament settings modal', !t.shown('filament-modal'), 'open');
    t.click('filament-add-btn');
    t.ok('the Add icon also opens the same filament settings modal', t.shown('filament-modal'), 'closed');

    const info = t.q('#filament-modal .fm-info-btn'), tip = t.$('fm-tooltip');
    t.ok('an info button exists inside the filament modal to hover', !!info.getAttribute('data-tip'), 'no text');
    info.dispatchEvent(new w.Event('mouseenter'));
    t.ok('hovering an info button shows the shared tooltip with its own text', t.shown('fm-tooltip') && tip.textContent === info.getAttribute('data-tip'), tip.textContent);
    info.dispatchEvent(new w.Event('mouseleave'));
    t.ok('leaving the info button hides the tooltip again', !t.shown('fm-tooltip'), 'shown');

    t.set('d-filament', 'pla');
    const temp = t.$('d-nozzletemp');
    t.ok('the reset button is hidden while there is no override', !t.shown('fm-reset-nozzle'), 'shown');
    t.set('d-nozzletemp', 215);
    t.ok('entering an override value shows the reset button', t.shown('fm-reset-nozzle'), 'hidden');
    t.ok('...and marks the field as overridden', temp.classList.contains('fm-overridden'), temp.className);
    t.eq('...and it is sent', t.body().nozzle_temp, 215);
    t.set('d-nozzletemp', 900);
    t.eq("an override stops at the printer's 300 C", [temp.value, t.body().nozzle_temp], ['300', 300]);
    t.click('fm-reset-nozzle');
    t.eq('clicking reset refills the field with the filament default (not blank)', temp.value, '210');
    t.ok('...and clears the overridden marker', !temp.classList.contains('fm-overridden'), temp.className);
    t.eq('...and the request no longer carries a nozzle_temp override (auto)', undef(t.body().nozzle_temp), 'absent');
    t.ok('...and the reset button hides itself again', !t.shown('fm-reset-nozzle'), 'shown');
    t.click('fm-modal-done');

    // Customs saved by an old version have no base material: the name decides, else PLA.
    for (const [key, name, base] of [['custom_petg_old', 'PETG-R3D devsmoke', 'petg'], ['custom_mystery_old', 'Mystery spool', 'pla']]) {
      await t.fresh({ [CUSTOMS]: J([{ key, label: name, nozzle: 260, bed: 70 }]) });
      t.set('d-filament', key);
      const s = t.body();
      t.eq('legacy custom "' + name + '" (no base) is sent as ' + base + ' with its own 260C', [s.filament, s.nozzle_temp], [base, 260]);
    }

    // The label follows the design, not the last click.
    const text = () => t.$('filament-combo-label').textContent;
    await t.load({ filament: 'abs' });
    t.eq('loading an ABS design shows ABS and sends ABS', [text(), t.body().filament], ['ABS', 'abs']);
    t.click('undo-btn');
    t.ok('undo moves the filament label with the request', text() !== 'ABS' && t.body().filament !== 'abs', text() + ' / ' + t.body().filament);
    await t.load({ filament: 'custom_devsmoke_missing' });
    t.ok('a custom filament this browser lacks is announced, never sent as PLA', t.shown('filament-notice') && /devsmoke_missing/.test(text()) && /not saved/.test(t.bodyError() || ''), text() + ' / ' + t.bodyError());
    let posts = 0;
    t.onFetch(u => { if (/api\/(generate|export_stl)/.test(u)) posts++; return undefined; });
    const msg = await t.generate();
    await t.sleep(100);
    t.ok('Generate says why it cannot build a request, and sends none', posts === 0 && /not saved/.test(msg), posts + ' posts: ' + msg);
    t.onFetch(null);
    await t.load({ filament: 'pla' });
    t.ok('(must not fire) a built-in filament shows no notice and builds', !t.shown('filament-notice') && t.body().filament === 'pla', t.bodyError());
    await t.load({ filament: 'My "PLA"' });
    t.ok('a quote inside a filament name does not throw', text().includes('My "PLA"'), text());
  });

  // ---------------------------------------------------------------- panels
  Smoke.group('panels', 'What the design panel shows and sends', 42, async t => {
    const w = t.w;
    t.ok('the top bar shows the full app name next to the icon', /Trident Non-Planar Designer/i.test(t.q('.top-bar-title').textContent), t.q('.top-bar-title').textContent);
    t.ok('the document title matches', /Trident Non-Planar Designer/i.test(t.d.title), t.d.title);
    const top = ['undo-btn', 'redo-btn', 'load-design', 'history-btn'].map(id => t.d.getElementById(id));
    t.ok('the top bar carries undo/redo/load/history buttons', top.every(b => !!b && t.onScreen(b)), 'missing');
    t.ok('undo/redo and load/history sit in the same .top-bar-actions cluster (not floating separately)', top.every(b => b.closest('.top-bar-actions') === t.q('.top-bar-actions')), 'apart');
    t.ok('Point Edit Modifiers modal starts closed', !t.shown('point-edit-modal'), 'open');
    t.click('point-edit-btn');
    t.ok('Point Edit Modifiers button opens its modal', t.shown('point-edit-modal'), 'closed');
    t.click('pe-modal-done');
    t.ok('Done closes the Point Edit Modifiers modal', !t.shown('point-edit-modal'), 'open');

    const pick = v => { const r = t.q('input[name="d-bottom"][value="' + v + '"]'); r.checked = true; t.fire(r, 'change'); };
    t.set('d-base', 2);
    pick('open');
    t.eq('Open sends no base layers', t.body().base_layers, 0);
    t.ok('...and hides the Base layers row', !t.shown('row-base'), 'shown');
    pick('solid');
    t.eq('switching back to Solid restores the base layers the panel shows', [t.body().base_layers, t.$('d-base').value], [2, '2']);

    t.set('d-brim', 1); t.set('d-skirt', 1);
    t.set('d-pattern', 'loops');
    const rows = { 'row-base': 'Base layers', 'row-brim': 'Brim loops', 'row-skirt': 'Skirt loops' };
    for (const id in rows) t.ok('loops hides the ' + rows[id] + ' row', !t.shown(id), 'shown');
    t.ok('loops hides the Bottom (Open/Solid) row', !t.shown('d-bottom'), 'shown');
    t.ok('loops shows the loop-fabric solid-cuff hint', t.shown('loop-base-hint'), 'hidden');
    t.ok('loops shows its own settings', t.shown('loop-rows'), 'hidden');
    const b = t.body();
    t.eq('loops sends base_layers/brim/skirt all 0 in the request', [b.base_layers, b.brim, b.skirt], [0, 0, 0]);
    const jitter = t.q('#d-loop-align option[value="jitter"]');
    t.ok('Jitter cannot be chosen in loop fabric', jitter.disabled, 'enabled');
    t.set('d-pattern', '');
    t.ok('(must not fire) Jitter is available otherwise', !jitter.disabled, 'disabled');
    for (const id in rows) t.ok('leaving loops brings the ' + rows[id] + ' row back', t.shown(id), 'hidden');
    t.eq('leaving loops restores the stored (non-zero) base_layers in the request', [t.body().base_layers, t.body().brim, t.body().skirt], [2, 1, 1]);
    t.ok('...and takes the loop settings and hint away', !t.shown('loop-rows') && !t.shown('loop-base-hint'), 'shown');

    t.ok('star settings are hidden for a circle', !t.shown('star-rows'), 'shown');
    t.set('d-shape', 'star');
    t.set('d-starpoints', 7);
    t.ok('...and shown and sent for a star', t.shown('star-rows') && t.body().star_points === 7 && t.body().shape === 'star', J([t.body().star_points]));
    t.set('d-shape', 'circle');
    t.ok('texture settings are hidden with no texture', !t.shown('pattern-rows'), 'shown');
    t.set('d-pattern', 'ripple');
    t.set('d-pamp', 1.5); t.set('d-pwaves', 9); t.set('d-pbands', 4);
    t.eq('...and shown and sent with one', [t.shown('pattern-rows'), t.body().pattern && (t.body().pattern.name || t.body().pattern.type || t.body().pattern)], [true, 'ripple']);
    t.ok('the depth, waves and bands typed are in the request', ['1.5', '9', '4'].every(v => J(t.body()).includes(':' + v)), J(t.body().pattern));
    t.set('d-pattern', '');

    // Each number field, typed past both ends, stops at its own limit and that is what is sent.
    const limits = { 'd-radius': ['radius', 10, 80], 'd-height': ['height', 10, 140], 'd-lh': ['layer_height', 0.2, 0.6], 'd-waves': ['z_waves', 0, 12],
      'd-xytwist': ['xy_twist', -3, 3], 'd-ztwist': ['z_twist', 0, 2], 'd-speed': ['print_speed', 20, 90], 'd-ovality': ['ovality', -0.4, 0.4], 'd-spine': ['spine_mm', 0, 20] };
    const wrong = [];
    for (const id in limits) {
      const [f, lo, hi] = limits[id], keep = t.$(id).value;
      t.set(id, 1000); if (t.body()[f] !== hi || +t.$(id).value !== hi) wrong.push(id + ' high: ' + t.body()[f]);
      t.set(id, -1000); if (t.body()[f] !== lo || +t.$(id).value !== lo) wrong.push(id + ' low: ' + t.body()[f]);
      t.set(id, keep);
    }
    t.ok('nine size and speed fields stop at their limits and send the value they show', wrong.length === 0, wrong.join('; '));
    t.type('d-radius', '');
    t.ok('an emptied field never sends a non-number', typeof t.body().radius === 'number' && isFinite(t.body().radius), J(t.body().radius));
    t.set('d-radius', 32);
    t.set('d-height', 20); t.set('d-lwoverride', 5); t.set('d-flh', 5);
    t.eq("line width and first layer height stop at the server's limits", [t.body().line_width, t.body().first_layer_height, t.$('d-lwoverride').value], [1.2, t.body().layer_height, '1.2']);
    t.set('d-lwoverride', 0.5); t.set('d-flh', 0.2);
    t.eq('(must not fire) values inside them are kept', [t.body().line_width, t.body().first_layer_height], [0.5, 0.2]);
    t.ok('fades are limited to 0.5 like the server', t.$('d-pfadein').max === '0.5' && t.$('d-pfadeout').max === '0.5', t.$('d-pfadein').max);
    t.set('d-lwoverride', ''); t.set('d-flh', '');
    t.ok('the file picker accepts .json', t.$('load-design-file').accept.includes('.json'), t.$('load-design-file').accept);
    t.ok('the Z-wave help says waves are per turn', /each turn/.test(w.PARAM_HELP['d-waves'].desc), w.PARAM_HELP['d-waves'].desc);
    t.set('d-hybrid-height', 5);
    await t.sleep(20);                           // the panel refreshes these rows in a timer of 0 ms
    t.ok('a hybrid base the draft cannot draw is stated in the panel', t.$('hybrid-preview-note').style.display !== 'none' && /5 mm/.test(t.$('hybrid-preview-note').textContent), 'hidden');
    t.set('d-hybrid-height', 0);
    await t.sleep(20);
    t.ok('(must not fire) no note without a hybrid base', !t.shown('hybrid-preview-note'), 'shown');

    // Steps, sections, search.
    const open = ['model', 'texture', 'print', 'generate'].map(s => {
      t.q('.step-item[data-step="' + s + '"]').click();
      return ['model', 'texture', 'print', 'generate'].filter(x => t.onScreen(t.$('step-' + x))).join();
    });
    t.eq('each step button shows its own page only', open, ['model', 'texture', 'print', 'generate']);
    t.q('.step-item[data-step="model"]').click();
    const was = t.shown('sec-body-shape');
    t.click('sec-head-shape');
    t.ok('a section heading folds and unfolds', was && !t.shown('sec-body-shape'), 'did not fold');
    t.click('sec-head-shape');
    t.type('param-search-input', 'ovality');
    const hit = t.d.querySelector('.param-search-item');
    t.ok('search finds a control by name', !!hit && /ovality/i.test(hit.textContent), hit && hit.textContent);
    hit.dispatchEvent(new w.MouseEvent('mousedown', { bubbles: true, cancelable: true }));
    t.ok('...and picking it opens its section', !!await t.until(() => t.onScreen(t.$('d-ovality')), 2000), 'still hidden');
  });

  // ---------------------------------------------------------------- design files and restart
  Smoke.group('files', 'Design files and restart', 28, async t => {
    let w = t.w;
    const text = id => t.$(id).textContent;
    await t.load({ zone_overrides: [null], cage: 'x', amp_profile: Array(300).fill([0.5, 0.1]) });
    t.ok('bad zones, cage and an over-long curve are replaced and reported, not crashed on',
      !t.bodyError() && !t.body().cage && t.body().amp_profile.length <= 256 && t.shown('design-notice'), t.bodyError() + ' ' + text('design-notice'));
    await t.load({ zone_overrides: [{ enabled: true, t_lo: 0.2, t_hi: 0.6, blend: 0.02, pattern: '', pattern_amp: null, pattern_twist: 500, xy_twist: -500, color_idx: 0 }] });
    const z = (t.body().zone_overrides || [{}])[0];
    t.eq('zone twists are limited to what the server accepts', [z.pattern_twist, z.xy_twist], [6, -6]);
    t.eq('good and repaired files raise no alert', t.alerts.splice(0), []);
    await t.load('[]');
    await t.load({ format: 'trident-design', format_version: 1, design: [] });
    t.eq('"[]" and design:[] are errors, not silent no-ops', t.alerts.splice(0).length, 2);
    const before = J(t.stored());
    for (const bad of ['{"radius": 1e999}', '{"radius": NaN}', '{"radius": 20', '']) await t.load(bad);
    t.eq('infinite, NaN, cut-off and empty files are refused with a message', t.alerts.splice(0).length, 4);
    t.eq('...and change nothing', J(t.stored()), before);
    await t.load({ shape: 'dodecahedron', radius: 'big', height: 9999, pattern: 'nope' });
    t.eq('unknown words and wild numbers become usable values', [['circle', 'star', 'square'].includes(t.body().shape), t.body().height <= 140, typeof t.body().radius], [true, true, 'number']);

    // Save, change everything, load again.
    await t.load({ shape: 'star', star_points: 6, star_depth: 0.25, radius: 27, height: 44, z_waves: 3, xy_twist: 1.25, pattern: 'diamond', pattern_amp: 0.7,
      amp_profile: [[0, 0], [0.5, 0.42], [1, 0.1]], radius_profile: [[0, 1], [1, 0.8]], zone_overrides: [], base_layers: 1, printer: 'trident', filament: 'petg' });
    let blob = null, name = '';
    const make = w.URL.createObjectURL, click = w.HTMLAnchorElement.prototype.click;
    w.URL.createObjectURL = b => { blob = b; return make.call(w.URL, b); };
    w.HTMLAnchorElement.prototype.click = function () { name = this.download; };
    t.click('save-design');
    w.HTMLAnchorElement.prototype.click = click; w.URL.createObjectURL = make;
    const file = await blob.text(), sent = J(t.body()), kept = J(t.stored());
    t.ok('Save makes a .trident file named after the design', /star_44mm\.trident$/.test(name), name);
    t.eq('the file holds the design', [JSON.parse(file).design.radius, JSON.parse(file).design.shape, JSON.parse(file).design.amp_profile], [27, 'star', [[0, 0], [0.5, 0.42], [1, 0.1]]]);
    await t.load({ shape: 'circle', radius: 50, height: 90, z_waves: 7, pattern: '', filament: 'abs', star_points: 5 });
    t.ok('fixture: the design was really changed in between', J(t.body()) !== sent, 'same');
    await t.load(file);
    t.eq('loading the saved file gives the same request back', J(t.body()), sent);
    await t.load(JSON.parse(kept));
    t.ok('(must not fire) a valid design round-trips unchanged and without a notice', J(t.stored()) === kept && !t.shown('design-notice'), text('design-notice'));
    t.eq('the fields show the loaded design', [t.$('d-radius').value, t.$('d-shape').value, t.$('d-pattern').value, t.$('d-starpoints').value], ['27', 'star', 'diamond', '6']);

    // Limits come from the printer in the file, before its values are checked.
    t.set('d-height', 60);
    await t.load({ printer: 'bambu_a1', loop_up: 1.6, loop_row: 1.3, height: 120, mesh_base_blend_height: 100 });
    const s = t.stored();
    t.eq('values valid on the loaded printer and height survive the load', [s.loop_up, s.loop_row, s.mesh_base_blend_height], [1.6, 1.3, 100]);
    t.ok('the machine summary follows the loaded printer', /256x256/.test(text('mb-summary')), text('mb-summary'));
    await t.load({ printer: 'custom_devsmoke_nowhere' });
    t.ok("an unknown printer is announced and never shown with another's limits", t.body().printer === 'bambu_a1' && /Bambu/.test(text('printer-combo-label')) && t.shown('design-notice'), t.body().printer + ' / ' + text('printer-combo-label'));
    await t.load({ printer: 'trident', loop_up: 0.9, loop_row: 0.6, height: 60, mesh_base_blend_height: 0 });
    t.ok('(must not fire) values inside the limits are not changed and nothing is announced', t.stored().loop_up === 0.9 && !t.shown('design-notice'), text('design-notice'));

    // Start again with something saved.
    const start = async state => { await t.fresh({ 'design-state': typeof state === 'string' ? state : J(state) }); w = t.w; };
    await start({ zone_overrides: [null], cage: 'x', radius: 'big' });
    t.eq('an already-stored bad design recovers on reload', [t.bodyError(), !t.bodyError() && t.body().radius], [null, 32]);
    await start({ radius: 25 });
    t.eq('(must not fire) a good stored design is resumed as it is', t.body().radius, 25);
    await start('{broken');
    t.eq('unreadable storage starts a fresh design', t.body().radius, 32);
    const mine = { shape: 'star', radius: 32, height: 60, z_waves: 5, xy_twist: 1 };
    await start(mine);
    t.ok('the session-restore prompt appears when a stored design differs from a fresh one', !!await t.until(() => t.shown('session-modal'), 3000), 'no prompt');
    await t.sleep(300);
    t.eq('nothing is drawn while the prompt is still up', w.__previewState().draftSegments, 0);
    await t.drawn(() => t.click('sr-continue'));
    t.ok('Continue draws the restored design instead of leaving the bed empty', w.__previewState().draftSegments > 0, 'empty');
    t.ok('...and the drop-a-gcode overlay gets out of the way', !t.shown('overlay'), 'shown');
    t.ok('the prompt closes', !t.shown('session-modal'), 'still up');
    t.eq('...and the design is the stored one', [t.body().shape, t.body().xy_twist], ['star', 1]);
    await start(mine);
    await t.need('the prompt', () => t.shown('session-modal'));
    t.click('sr-new');
    await t.until(() => !t.shown('session-modal') && t.body().shape === 'circle', 3000);
    t.eq('Start new gives the default design', [t.body().shape, t.body().radius, t.body().height, t.body().xy_twist], ['circle', 32, 60, 0]);
    await t.fresh();
    await t.sleep(300);
    t.ok('(must not fire) a first visit has no prompt', !t.shown('session-modal'), 'shown');
  });

  // ---------------------------------------------------------------- undo
  Smoke.group('history', 'Undo, edit log and the outdated badge', 27, async t => {
    const w = t.w, hist = () => w.__hist(), radius = () => t.body().radius;
    w.__histEndRun();
    const n0 = hist().undo;
    for (let v = 21; v <= 28; v++) t.type('d-radius', v);
    t.eq('a run of 8 edits from one control adds exactly 1 undo entry', hist().undo, n0 + 1);
    t.eq('the run is still open before the control commits', hist().run, 'num:d-radius');
    t.fire(t.$('d-radius'), 'change');
    t.eq('committing the control closes the run', hist().run, null);
    t.eq('committing does not add a second entry for the same edit', hist().undo, n0 + 1);
    t.click('undo-btn');
    t.eq('one undo returns to the value held BEFORE the run, not the previous step', radius(), 32);
    t.eq('...and the field shows it', t.$('d-radius').value, '32');
    t.click('redo-btn');
    t.eq('redo restores the settled end of the run', radius(), 28);
    const n1 = hist().undo;
    t.type('d-height', 41); t.type('d-height', 42);
    t.eq('a second control starts its own undo entry', hist().undo, n1 + 1);
    t.fire(t.$('d-height'), 'change');
    t.key('z', t.d.body, { ctrlKey: true });
    t.eq('Ctrl+Z undoes the height only', [t.body().height, radius()], [60, 28]);
    t.key('y', t.d.body, { ctrlKey: true });
    t.eq('Ctrl+Y brings it back', t.body().height, 42);
    t.key('z', t.$('param-search-input'), { ctrlKey: true });
    t.eq('Ctrl+Z inside a text field is left to the field', t.body().height, 42);
    t.key('z', t.$('d-height'), { ctrlKey: true });
    t.eq('...but a number that is finished has only the one undo', t.body().height, 60);
    t.key('y', t.$('d-height'), { ctrlKey: true });
    t.click('undo-btn');
    t.set('d-lh', 0.25);
    t.ok('a new edit after undo drops the redo', t.$('redo-btn').disabled && hist().redo === 0, hist().redo);
    while (!t.$('undo-btn').disabled) t.click('undo-btn');
    t.eq('undoing everything ends at the first design', [radius(), t.body().height, t.body().layer_height], [32, 60, 0.3]);
    t.eq('...and is what is saved', [t.stored().radius, t.stored().height], [32, 60]);
    t.ok('a run ends by itself after a pause', !!(t.type('d-radius', 40), await t.until(() => hist().run === null, 3000)), 'still open: ' + hist().run);

    t.ok('the edit-history modal starts closed', !t.shown('history-modal'), 'open');
    t.click('history-btn');
    t.ok('the history button opens the edit-history modal', t.shown('history-modal'), 'closed');
    t.ok('the log names the last change', /radius.*40/i.test(t.$('eh-list').textContent), t.$('eh-list').textContent.slice(0, 200));
    t.click('eh-modal-done');
    t.ok('Done closes the edit-history modal', !t.shown('history-modal'), 'open');

    // Outdated badge, after a real generate. No time limit is involved: each edit is
    // closed with a commit, so undo always means that edit.
    const badge = () => t.$('stale-badge').style.display === 'block';
    t.set('d-height', 20);
    t.ok('no badge before the first generate', !badge(), 'shown');
    await t.generate();
    t.ok('no badge right after generating', !badge(), 'shown');
    w.setAppMode('design');
    t.set('d-height', 25);
    t.ok('(must not fire) an edit after generating marks the G-code outdated', !!await t.until(badge, 2000), 'hidden');
    t.click('undo-btn');
    t.eq('fixture: undo went back to the generated height', t.body().height, 20);
    t.ok('undoing back to the generated design clears the badge', !!await t.until(() => !badge(), 2000), 'still shown');
    t.click('redo-btn');
    t.ok('redo brings the badge back', !!await t.until(badge, 2000), 'hidden');
    await t.generate();
    t.ok('generating again clears it', !!await t.until(() => !badge(), 2000), 'still shown');
  });

  // ---------------------------------------------------------------- presets
  // What each preset is: shape, radius, height, layer, waves, twist, texture, speed,
  // and the widest radius its geometry gives. A squircle of radius R is |x|^4 + |y|^4 = R^4,
  // so its corners are at 2^(1/4) R. A texture stands out by its depth, loops by loop_out.
  const PRESETS = [
    ['Gentle Wave Vase', 'circle', 32, 45, 0.3, 5, 0, '', 40, 32],
    ['Twisted Star', 'star', 30, 50, 0.3, 5, 1.5, '', 45, 30],
    ['Twisted Squircle', 'square', 30, 55, 0.32, 4, 1, '', 45, 30 * Math.pow(2, 0.25)],
    ['Ripple Vase', 'circle', 34, 60, 0.3, 6, 0, 'ripple', 40, 35.2],
    ['Flared Vase', 'circle', 28, 65, 0.3, 5, 0, '', 40, 35],
    ['Aggressive Twist Star', 'star', 28, 55, 0.3, 8, 3, '', 90, 28],
    ['Diamond Mesh Basket', 'circle', 32, 50, 0.3, 0, 0, 'vwave', 25, 34.5],
    ['Loop Fabric Vase', 'circle', 32, 45, 0.3, 0, 0, 'loops', 25, 32.5]
  ];
  Smoke.group('presets', 'Presets', 1 + 8 * 3 + 4, async t => {
    const w = t.w, sel = t.$('preset-select');
    t.eq('the menu lists the 8 presets', [...sel.options].slice(1).map(o => o.textContent), PRESETS.map(p => p[0]));
    const first = t.stored(), alone = [];
    const jobs = [];
    for (let i = 0; i < PRESETS.length; i++) {
      const [name, shape, r, h, lh, waves, twist, pattern, speed, widest] = PRESETS[i];
      await t.load(first);
      await t.drawn(() => t.set('preset-select', i));
      const b = t.body(); alone[i] = J(b);
      t.eq(name + ': the request and the fields have its values',
        [b.shape, b.radius, b.height, b.layer_height, b.z_waves, b.xy_twist, t.stored().pattern, b.print_speed, t.$('d-shape').value, +t.$('d-radius').value, +t.$('d-height').value, t.$('d-pattern').value],
        [shape, r, h, lh, waves, twist, pattern, speed, shape, r, h, pattern]);
      const pts = w.generatePreview(Object.assign({}, t.stored(), b, { pattern, bed_center: [117.5, 117.5] }), { base_layers: 0, brim: 0, loop_fabric: pattern === 'loops' });
      let mr = 0, mz = 0;
      for (let k = 0; k < pts.length; k += 3) { mr = Math.max(mr, Math.hypot(pts[k], pts[k + 2])); mz = Math.max(mz, pts[k + 1]); }
      t.ok(name + ': the draft is as wide and as tall as its numbers say', near(mr, widest, 0.15) && near(mz, h, 1.4), 'radius ' + mr + ' want ' + widest + ', top ' + mz + ' want ' + h);
      jobs.push([name, b, widest, h]);
    }
    // The server makes each one: right size, on the plate, nothing dangerous. Two at a time.
    const out = [];
    const worker = async () => {
      while (jobs.length) {
        const [name, b, widest, h] = jobs.shift();
        const j = await (await w.fetch('/api/generate', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: J(b) })).json();
        out.push([name, j, widest, h]);
      }
    };
    await Promise.all([worker(), worker()]);
    PRESETS.forEach(p => {
      const [name, j, widest, h] = out.find(o => o[0] === p[0]);
      const g = j.gcode && w.__parseGcode(j.gcode), danger = (j.issues_detail || []).filter(d => d.severity === 'danger');
      const wide = g && (g.maxx - g.minx) / 2;
      // Width across X; a star or twisted squircle may not point along X, so it is only an upper limit there.
      t.ok(name + ': the printed part has that size and no danger', !!g && danger.length === 0 && near(g.maxz, h, 1.6) && wide <= widest + 0.2 && wide > widest * 0.8 && (p[1] !== 'circle' || near(wide, widest, 0.25)),
        g ? 'half width ' + wide + ' want ' + widest + ', top ' + g.maxz + ' want ' + h + ', ' + J(danger) : j.error);
    });

    // A preset must mean the same whatever was on the panel before it.
    const differ = [];
    for (const prev of [6, 7, 5]) {
      for (let i = 0; i < PRESETS.length; i++) {
        t.set('preset-select', prev); t.set('preset-select', i);
        const a = JSON.parse(alone[i]), b = t.body();
        const keys = Object.keys(Object.assign({}, a, b)).filter(k => J(a[k]) !== J(b[k]));
        if (keys.length) differ.push(PRESETS[i][0] + ' after ' + PRESETS[prev][0] + ': ' + keys.map(k => k + ' ' + J(b[k]) + ' want ' + J(a[k])).join(', '));
      }
    }
    t.ok('a preset gives the same request whichever preset came before', differ.length === 0, differ.join(' | '));
    await t.load(first);
    w.__openPresetMenu(300, 300);
    const items = [...t.d.querySelectorAll('#preset-ctx-items button')];
    t.eq('the right-click menu lists the same presets', items.map(b => b.textContent.trim()), PRESETS.map(p => p[0]));
    items[4].click();
    t.ok('picking there loads it and closes the menu', t.body().radius === 28 && t.body().height === 65 && !t.shown('preset-context-menu'), J([t.body().radius, t.body().height]));
    t.click('undo-btn');
    t.eq('one undo takes a preset back', [t.body().radius, t.body().height], [32, 60]);
  });

  // ---------------------------------------------------------------- result rows
  // Message openings and their control, as serve.py's _ISSUE_RULES documents them.
  const RULES = [
    ['PROBE COLLISION RISK: test', 'danger', 'amp-curve'], ['Part falls outside the safe area', 'danger', 'd-radius'],
    ['Part exceeds Z max', 'danger', 'd-height'], ['1 move(s) with F <= 0', 'danger', 'd-speed'],
    ['2 unsupported extrusion moves', 'warn', 'd-base'], ['The mesh-to-wall blend is short', 'warn', 'd-meshbase-blend'],
    ['a hybrid planar base only applies here', 'note', 'd-hybrid-height'], ['only applies to the parametric wall', 'note', 'd-pattern']
  ];
  Smoke.group('issues', 'Warnings and their Show setting buttons', 32, async t => {
    const w = t.w, worst = w.__worstSeverity, goes = w.__shouldSwitchToViewer;
    const D = (...s) => ({ issues_detail: s.map(x => ({ text: x, severity: x })) });
    t.eq('a danger issue outranks warnings and notes', worst(D('note', 'danger', 'warn')), 'danger');
    t.eq('a result with no danger reports its worst as warn', worst(D('note', 'warn')), 'warn');
    t.eq('an all-clear result has no worst severity', worst(D()), null);
    t.eq('flat string issues still count as warnings', worst({ issues: ['something went wrong'] }), 'warn');
    t.eq('a DANGER result keeps the user on Design, where the risk row is', goes(D('danger')), false);
    t.eq("a warning-only result still auto-switches to the viewer (today's flow is untouched for non-danger results)", goes(D('warn')), true);
    t.eq('a notes-only result still auto-switches to the viewer', goes(D('note')), true);
    t.eq('a clean result still auto-switches to the viewer', goes({ issues: [], issues_detail: [] }), true);
    t.eq('a danger hiding among lesser issues still holds the user', goes(D('note', 'warn', 'danger')), false);

    t.q('.step-item[data-step="print"]').click();
    t.ok('fixture: the amplitude curve starts off-screen for this check', !t.onScreen(t.$('amp-curve')), 'visible');
    t.eq('__revealControl reaches a CURVE EDITOR (not in the search index)', w.__revealControl('amp-curve'), true);
    t.ok('...and the curve editor is actually on screen afterwards', t.onScreen(t.$('amp-curve')), 'hidden');
    t.eq('__revealControl still reaches an ordinary indexed row', w.__revealControl('d-base'), true);
    t.eq('__revealControl reports failure for an unknown id rather than scrolling somewhere arbitrary', w.__revealControl('no-such-control-id'), false);

    // A made-up result with one row for each rule.
    const result = { gcode: 'M83\nG1 X10 Y10 Z0.3 F1200\nG1 X20 Y10 E1\n', filename: 'x.gcode', report: 'r', stats: { filament_m: 1 },
      issues: RULES.map(r => r[0]), issues_detail: RULES.map(r => ({ text: r[0], severity: r[1], control: r[2] })).concat([{ text: 'no control', severity: 'warn', control: null }, { text: 'gone', severity: 'warn', control: 'no-such-id' }]) };
    t.onFetch(u => /generate_stream/.test(u) ? t.json(J({ type: 'progress', frac: 0.5, stage: 'x' }) + '\n' + J({ type: 'done', result }) + '\n') : undefined);
    await t.generate();
    const rows = () => [...t.d.querySelectorAll('#gen-issues .gen-issue')];
    t.eq('every issue gets a row', rows().length, RULES.length + 2);
    t.eq('dangers come first, notes last', rows().map(r => r.querySelector('.gen-issue-tag').textContent).join(), 'RISK,RISK,RISK,RISK,WARNING,WARNING,WARNING,WARNING,NOTE,NOTE');
    t.eq('the status line counts them', t.$('gen-status').textContent, '4 risks, 4 warnings, 2 notes');
    t.ok('a dangerous result stays in Design, also once its G-code has loaded', t.onScreen(t.$('mode-design')), 'switched to the viewer');
    t.eq('rows without a reachable control have no button', rows().filter(r => /^(no control|gone)/.test(r.querySelector('.gen-issue-text').textContent) && r.querySelector('.gen-issue-jump')).length, 0);
    const scrolls = el => { let p = el.parentElement; while (p && !(p.scrollHeight > p.clientHeight + 1 && /auto|scroll/.test(w.getComputedStyle(p).overflowY))) p = p.parentElement; return p || t.d.documentElement; };
    for (const [text, , id] of RULES) {
      if (id === 'd-meshbase-blend') {           // this field exists with an STL loaded only
        t.give('load-design-file', 'cube.stl', Smoke.boxStl(20, 20, 10));
        await t.need('the STL to be accepted', () => t.shown('mesh-info'));
      }
      w.setAppMode('design');
      t.q('.step-item[data-step="generate"]').click();
      const row = rows().find(r => r.querySelector('.gen-issue-text').textContent === text);
      // only this press may count, not a highlight left over from an earlier one
      t.d.querySelectorAll('.param-search-hit').forEach(h => h.classList.remove('param-search-hit'));
      row.querySelector('.gen-issue-jump').click();
      const el = t.$(id);
      const lit = await t.until(() => { return [...t.d.querySelectorAll('.param-search-hit')].some(h => h === el || h.contains(el)); }, 1500);
      const r = el.getBoundingClientRect(), s = scrolls(el).getBoundingClientRect();
      t.ok('Show setting for "' + text + '" lights #' + id + ' and scrolls to it', !!lit && r.height > 0 && r.top >= s.top - 1 && r.top < s.bottom, 'lit ' + !!lit + ', hidden by ' + (() => { let p = el; while (p && w.getComputedStyle(p).display !== 'none') p = p.parentElement; return p && (p.id || p.className); })() + ', top ' + r.top + ' in ' + s.top + '..' + s.bottom);
      if (id === 'd-meshbase-blend') t.click('mesh-clear');
    }
    t.onFetch(null);

    // Real server: 12 waves of 0.95 mm on radius 15 is slope 0.76, three times the 0.25 limit.
    await t.load({ radius: 15, height: 20, z_waves: 12, printer: 'trident', amp_profile: [[0, 0], [0.5, 0.95], [1, 0.95]] });
    await t.generate();
    const steep = rows().find(r => /^.*Peak wave slope/.test(r.textContent));
    t.ok('a really too steep wave is reported by the server', !!steep, rows().map(r => r.textContent).join(' | '));
    w.setAppMode('design');
    t.q('.step-item[data-step="print"]').click();
    const jump = steep && steep.querySelector('.gen-issue-jump');
    if (jump) jump.click();
    t.ok('...and its button opens the wave curve', !!jump && !!await t.until(() => t.onScreen(t.$('amp-curve')), 1500), 'hidden');
    // Server says no: the reason is shown and no G-code is offered.
    t.onFetch(u => /generate_stream/.test(u) ? t.json(J({ type: 'error', error: 'made-up refusal' }) + '\n') : undefined);
    t.eq('a refusal from the server is shown as it is', await t.generate(), 'made-up refusal');
    t.ok('...in red, with no download', t.$('gen-status').classList.contains('err') && !t.shown('dl-btn'), t.$('gen-status').className);
    t.onFetch(u => /generate_stream/.test(u) ? t.json(J({ type: 'progress', frac: 0.2 }) + '\n') : undefined);
    t.ok('a stream that breaks off is an error, not a success', /unexpectedly/.test(await t.generate()) && !t.$('gen-btn').disabled, t.$('gen-status').textContent);
  });

  // ---------------------------------------------------------------- guide
  Smoke.group('guide', 'How-to guide', 16, async t => {
    const w = t.w, open = () => t.shown('guide-modal');
    const slides = [...t.d.querySelectorAll('#guide-modal .guide-slide')];
    const now = () => slides.filter(s => s.style.display !== 'none').map(s => slides.indexOf(s)).join();
    t.ok('guide did not auto-open inside the dev_smoke iframe', !open(), 'open');
    t.click('guide-btn');
    t.ok('clicking the trigger opens the guide', open(), 'closed');
    t.click('guide-next');
    t.eq('Next advances from slide 1 to slide 2', now(), '1');
    t.click('guide-back');
    t.eq('Back returns from slide 2 to slide 1', now(), '0');
    t.key('Escape', t.d);
    t.ok('Esc closes the guide', !open(), 'open');
    t.eq('closing the guide sets trident-guide-seen', w.localStorage.getItem('trident-guide-seen'), '1');
    t.click('guide-btn');
    const seen = [now()];
    for (let i = 1; i < slides.length; i++) { t.click('guide-next'); seen.push(now()); }
    t.eq('Next walks through every slide in order', seen, slides.map((s, i) => String(i)));
    t.eq('the last slide says Done', t.$('guide-next').textContent.trim(), 'Done');
    t.click('guide-next');
    t.ok('...and Done closes it', !open(), 'open');
    // The recorded screenshots are gone; each page points at the real control instead.
    const bad = [];
    for (let i = 0; i < slides.length; i++) {
      t.click('guide-btn');
      for (let k = 0; k < i; k++) t.click('guide-next');
      const b = slides[i].querySelector('.guide-show');
      const step = b && w.UX.tourSteps().find(s => s.id === b.dataset.tour);
      if (!step || !step.el || !t.onScreen(b)) { bad.push(i); continue; }
      b.click();
      if (open() || !t.d.getElementById('ux-tour') || w.localStorage.getItem('trident-tour-step') !== step.id) bad.push(i + ' did not start there');
      t.key('Escape', t.d.activeElement);
    }
    t.ok('every guide page can show its subject on the real interface', slides.length > 0 && bad.length === 0, bad.join('; '));
    t.eq('the guide holds no recorded screenshots that can go out of date', t.d.querySelectorAll('#guide-modal img').length, 0);
    t.ok('the first page still says: real printer, dry-run first', /real printer.*dry-run first/i.test(slides[0].textContent), slides[0].textContent);
    const b = t.$('guide-btn');
    t.ok('the guide trigger reads as words and keeps an accessible name', /how to use/i.test(b.textContent) && !!(b.getAttribute('aria-label') || '').trim(), b.textContent.trim());
    // Rule: welcome (ux_start.js) a first visit, or one reloaded before it was closed.
    const auto = w.__guideShouldAutoOpen;        // (seen, has design, pending, top level)
    t.eq('the welcome opens on a true first visit', auto(false, false, false, true), true);
    t.eq('the welcome reopens after a first visit reloaded before closing it', auto(false, true, true, true), true);
    t.eq('(must not fire) not for a returning user, a seen guide, or a framed page', [auto(false, true, false, true), auto(true, false, true, true), auto(false, false, false, false)], [false, false, false]);
  });

  // ---------------------------------------------------------------- layout
  Smoke.group('layout', 'Phone and desktop layout', 9, async t => {
    const box = id => t.$(id).getBoundingClientRect();
    const size = async (x, y) => {
      t.frame.style.width = x + 'px'; t.frame.style.height = y + 'px';
      await t.need('the new size', () => t.w.innerWidth === x && t.$('canvas-wrap').clientWidth === t.canvas.clientWidth);
      await t.sleep(120);                        // the app re-places the rail on a resize timer
    };
    const overlap = (a, b) => a.width > 0 && b.width > 0 && a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom;
    await t.w.loadGcode('line.gcode', 'M83\nG1 X60 Y100 Z0.3 F1200\nG1 X90 Y140 E2\n');
    t.w.setAppMode('viewer');
    await size(1366, 768);
    t.ok('(must not fire) on a desktop width the rail stays at the left edge', box('tool-rail').width > 0 && box('tool-rail').left - t.$('tool-rail').parentNode.getBoundingClientRect().left < 20, box('tool-rail').left);
    t.ok('desktop: the panel and the canvas stand side by side', box('panel').right <= box('canvas-wrap').left + 12, box('panel').right + ' / ' + box('canvas-wrap').left);
    t.ok('desktop: nothing is wider than the window', t.d.documentElement.scrollWidth <= 1366, t.d.documentElement.scrollWidth);
    await size(390, 844);
    t.ok('at 390 px the Measure button does not cover the navigation cube', box('tool-rail').width > 0 && !overlap(box('tool-rail'), box('navcube')), J([box('tool-rail'), box('navcube')]));
    t.ok('phone: nothing is wider than the window', t.d.documentElement.scrollWidth <= 390, t.d.documentElement.scrollWidth);
    t.ok('phone: the canvas is still usable', box('canvas-wrap').width >= 300 && box('canvas-wrap').height >= 150, J(box('canvas-wrap')));
    t.w.setAppMode('design');
    const btn = t.$('gen-btn');
    t.q('.step-item[data-step="generate"]').click();
    btn.scrollIntoView({ block: 'center' });
    const r = btn.getBoundingClientRect(), hit = t.d.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
    t.ok('phone: Generate can be reached and tapped', r.width > 40 && r.left >= 0 && r.right <= 390 && !!hit && (hit === btn || btn.contains(hit)), J(r) + ' ' + (hit && hit.id));
    t.click('printer-add-btn');
    const card = t.q('#printer-modal > :not([class*="backdrop"])').getBoundingClientRect();
    t.ok('phone: the import form fits the screen', card.left >= 0 && card.right <= 390, card.left + '..' + card.right);
    t.click('pm-cancel-btn');
    await size(1280, 800);
    t.ok('back at desktop size the canvas fills its place again', near(box('canvas-wrap').right, 1280, 1) || t.shown('planar-panel'), box('canvas-wrap').right);
  });
})();
