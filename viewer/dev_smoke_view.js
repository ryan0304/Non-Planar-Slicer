/* dev_smoke_view.js - tests of the 3D view: measure, playback, cage, zones, pixels.
   Expected values come from the G-code or design written in the test itself.
   World axes: x = printer X - 117.5, y = printer Z, z = 117.5 - printer Y. */
(function () {
  'use strict';
  const HALF = 235 / 2;                         // the viewer draws on a 235 x 235 plate
  const near = (a, b, tol) => Math.abs(a - b) <= tol;
  const fx = (v, n) => typeof v === 'number' ? v.toFixed(n === undefined ? 3 : n) : String(v);

  // A round one-wall tube: centre (cx, cy), radius r, `layers` flat rings.
  function tube(cx, cy, r, layers, header) {
    const out = [header || '', 'M83', 'G1 F1200'];
    for (let l = 0; l < layers; l++) {
      const z = (0.3 + l * 0.35).toFixed(3);
      out.push('G1 X' + (cx + r) + ' Y' + cy + ' Z' + z);
      for (let k = 1; k <= 360; k++) {
        const a = k * Math.PI / 180;
        out.push('G1 X' + (cx + r * Math.cos(a)).toFixed(4) + ' Y' + (cy + r * Math.sin(a)).toFixed(4) + ' E0.02');
      }
    }
    return out.join('\n') + '\n';
  }
  // 10 mm squares, 4 moves each, stacked; 20 mm/s and 1 mm of filament a move.
  function squares(zs, header) {
    const out = [header || '', 'M83', 'G1 F1200'];
    zs.forEach(z => {
      out.push('G1 X10 Y10 Z' + z);
      [[20, 10], [20, 20], [10, 20], [10, 10]].forEach(p => out.push('G1 X' + p[0] + ' Y' + p[1] + ' E1.0'));
    });
    return out.join('\n') + '\n';
  }

  // ---------------------------------------------------------------- measure
  Smoke.group('measure', 'Measure tool', 29, async t => {
    const mode = m => t.q('.measure-mode[data-mmode="' + m + '"]').click();
    const at = (x, y, z) => t.w.__measureAt(x, y, z);
    const card = label => {
      const row = [...t.d.querySelectorAll('#measure-read .mrow')].find(r => r.firstElementChild.textContent === label);
      return row ? row.lastElementChild.textContent : 'no row ' + label;
    };

    // Shipped example: radius 32, height 45, wall 64 mm across, solid base.
    await t.gcode('../examples/01_gentle_wave_vase.gcode');
    mode('ring');
    const base = at(149.5, 117.5, 0.35).ring;
    t.near('base radius is 32.0 mm', base.radius, 32.0, 0.05);
    t.ok('base diameter spans the part, not its infill', base.diameter > 60, base.diameter);
    t.near('hollow-wall diameter is 64.0 mm', at(149.5, 117.5, 20).ring.diameter, 64.0, 0.1);
    const infill = at(127.5, 117.5, 0.35).ring;     // 10 mm from the centre; infill lines are not exactly there
    t.ok('pick inside the infill still reports the full width',
      infill.diameter > 60 && near(infill.radius, 10, 0.75), 'd ' + infill.diameter + ' r ' + infill.radius);
    const gaps = [0.35, 10, 20, 30, 45].map(z => at(149.5, 117.5, z).ring.gapDeg);
    t.ok('angular gaps are never negative', gaps.every(g => g >= 0), gaps.join(', '));
    // The start point is on the 5-wave wall, 40.3 - 0.4 above the first ring.
    mode('span');
    at(149.5, 117.5, 0.3);
    const pts = at(149.5, 117.5, 40.3).points;
    t.near('vertical span reads its true height', pts[1][2] - pts[0][2], 40.0, 0.2);

    // Known geometry: a tube of radius 25 round (100, 130), off the plate centre on both axes.
    await t.w.loadGcode('tube.gcode', tube(100, 130, 25, 12, '; line_width=0.50\n; layer_height=0.35'));
    mode('ring');
    const r = at(125, 130, 2.05).ring;
    t.near('known tube: radius 25.00', r.radius, 25, 0.02);
    t.near('known tube: diameter 50.00', r.diameter, 50, 0.04);
    t.eq('known tube: the card shows the section centre', card('Section centre'), '100.0, 130.0');
    t.eq('known tube: the card shows the diameter', card('Diameter'), '50.00 mm');
    t.eq('known tube: outer / inner add and remove one 0.50 line', card('Outer / inner'), '50.50 / 49.50 mm');
    t.ok('known tube: the section is called round', /round to within the reading/.test(t.$('measure-read').textContent),
      t.$('measure-read').textContent.slice(-200));

    // Known span: (60,100,0.3) to (90,140,0.3) is a 30-40-50 triangle; up to Z 12.3 adds 12.
    await t.w.loadGcode('span.gcode', 'M83\nG1 X60 Y100 Z0.3 F1200\nG1 X90 Y140 E2\nG1 Z12.3 E1\nG1 X60 Y100 E2\n');
    mode('span');
    at(60, 100, 0.3); at(90, 140, 0.3);
    t.eq('known span: distance is 50.00', card('Distance'), '50.00 mm');
    t.eq('known span: Delta X is +30.00', card('Delta X'), '30.00 mm');
    t.eq('known span: Delta Y is +40.00, the way printer Y runs', card('Delta Y'), '40.00 mm');
    at(90, 140, 0.3); at(90, 140, 12.3);
    t.eq('known span: Delta Z is 12.00', card('Delta Z (height)'), '12.00 mm');
    at(60, 100, 0.3); at(90, 140, 12.3);         // sqrt(50^2 + 12^2)
    t.eq('known span: a sloping distance counts the height too', card('Distance'), '51.42 mm');
    // Same 50 mm line, but the head travels away at its end, as after every infill line.
    await t.w.loadGcode('line.gcode', 'M83\nG1 X60 Y100 Z0.3 F1200\nG1 X90 Y140 E2\nG1 X150 Y50\nG1 X160 Y50 E1\n');
    mode('span');
    at(60, 100, 0.3); at(90, 140, 0.3);
    t.eq('known span: a 50 mm line that ends in a travel still measures 50.00', card('Distance'), '50.00 mm');

    // A line from the centre to Y160: the mirror check.
    await t.w.loadGcode('spur.gcode', 'M83\nG1 Z0.3 F600\nG1 X117.5 Y117.5 F3000\nG1 X117.5 Y160.0 E1.0 F1200\n');
    mode('span');
    const tip = at(117.5, 160.0, 0.3).points[0];
    t.near('measure reports printer Y on the side the toolpath is really on', tip[1], 160.0, 0.6);
    t.ok('...without disturbing printer X or Z', near(tip[0], 117.5, 0.6) && near(tip[2], 0.3, 0.05), tip.join(', '));

    // The tool itself. The app is in viewer mode after a load.
    const rail = t.$('tool-rail').getBoundingClientRect();
    t.ok('the tool rail renders on the LEFT half of the canvas, not the right', rail.width > 0 && rail.left < t.w.innerWidth / 2, rail.left);
    t.ok('the measure card starts closed', !t.shown('measure-card'), 'open');
    t.click('tool-measure');
    t.ok('clicking Measure opens its readout card', t.shown('measure-card'), 'closed');
    t.ok("the readout card actually sits near the rail (follows it), not stranded at the canvas's old right-side spot",
      t.$('measure-card').getBoundingClientRect().left < t.w.innerWidth * 0.6, t.$('measure-card').getBoundingClientRect().left);
    // A real click on the drawn end of the line: same code path as a user.
    t.click('measure-clear');
    const px = t.project([0, 0.3, HALF - 160]);
    t.pointer('pointerdown', t.canvas, px[0], px[1]);
    t.pointer('pointerup', t.canvas, px[0], px[1]);
    t.fire(t.canvas, 'click');
    const st = await t.until(() => t.w.__measureState().points[0], 2000);
    t.ok('clicking the toolpath picks the point under the mouse', !!st && near(st[0], 117.5, 1) && near(st[1], 160, 1), JSON.stringify(st));
    t.click('measure-clear');
    t.eq('Clear drops the picked points', t.w.__measureState().points.length, 0);
    t.click('tool-measure');
    t.ok('clicking Measure again closes the card', !t.shown('measure-card'), 'still open');
    t.eq('closing the tool turns picking off', t.w.__measureState().on, false);
    t.ok('the rail is usable with a mouse at desktop size', rail.height >= 20 && rail.width >= 20, rail.width + 'x' + rail.height);
  });

  // ---------------------------------------------------------------- playback
  Smoke.group('playback', 'G-code reading, playback and mode switch', 41, async t => {
    const w = t.w, parse = w.__parseGcode;
    t.eq('window.__parseGcode is exposed for automation', typeof parse, 'function');
    // A Bambu-style end: retract, relative lift by 10, absolute park.
    const top = 45.525;
    const end = parse('M83\nG1 Z0.3 F600\nG1 X100 Y110 Z' + top + ' E0.047 F2400\nG1 E-1 F1800\nG1 E-2 F1800\nG91\nG1 Z10 F1800\nG90\nG1 X5 Y200 F6000\n');
    t.ok('the end sequence produced travel segments to check', end.trv.length > 0, end.trv.length);
    let low = Infinity;
    for (let i = 0; i < end.trv.length; i += 6) low = Math.min(low, end.trv[i + 1], end.trv[i + 4]);
    t.ok('the G91 end lift + G90 park travel never dips below the last extrusion height', low >= top - 1e-3, low);
    t.near('the relative Z lift actually reaches lastExtrudeZ + 10, not a literal Z=10', end.trv[end.trv.length - 2], top + 10, 1e-3);
    t.near('extrude-only maxz is unaffected by the (correctly, now-relative) end lift', end.maxz, top, 1e-3);
    const m82 = parse('M82\nG1 X100 Y100 Z0.3 F1200\nG1 X110 Y100 E1\nG92 E0\nG1 X120 Y100 E1\nG1 X130 Y100 E2\n');
    t.eq('an M82 file keeps extruding after a G92 E0 reset', m82.extrudeCount, 3);
    t.near('...and its filament is 1 + 1 + 1 mm', m82.fil, 3, 1e-6);
    const m83 = parse('M83\nG1 X100 Y100 Z0.3 F1200\nG1 X110 Y100 E1\nG1 X120 Y100 E1\nG1 X130 Y100 E2\n');
    t.near('an M83 file adds every E up: 1 + 1 + 2 mm', m83.fil, 4, 1e-6);

    // Navigation cube.
    w.__navCubeClick('front');
    const cam = w.__camera, tgt = w.__controls.target;
    const camY = HALF - cam.position.z, tgtY = HALF - tgt.z;
    t.ok('Front view stands at the low printer-Y edge of the bed', camY < tgtY, camY + ' vs ' + tgtY);
    w.__navCubeClick('top');
    // The bed-back point must be higher on screen than the bed-front point.
    t.ok('Top view puts the bed back (printer +Y) at the top of the screen',
      t.project([0, 0, -50])[1] < t.project([0, 0, 50])[1], 'back ' + t.project([0, 0, -50])[1]);
    w.__navCubeClick('right');
    t.ok('Right view stands on the high printer-X side', cam.position.x > tgt.x + 1, cam.position.x);

    // One square on the bed (supported), one 4.7 mm above nothing, elsewhere: its 4 moves hang.
    await w.loadGcode('hang.gcode', squares([0.3]) + 'G1 Z5.0 F600\nG1 X100 Y100 F3000\nG1 X110 Y100 E1 F1200\nG1 X110 Y110 E1\nG1 X100 Y110 E1\nG1 X100 Y100 E1\n');
    t.eq('viewer unsupported-move count matches analyze.py (4, from an actual analyze.py run on this G-code)', w.__previewState().riskyCount, 4);
    await w.loadGcode('stack.gcode', squares([0.3, 0.65, 1.0]));
    t.eq('three stacked squares have no unsupported move', w.__previewState().riskyCount, 0);

    // Playback on that stack: 12 equal moves, 3 layers of 4.
    const st = () => w.__previewState();
    await w.loadGcode('stack.gcode', squares([0.3, 0.65, 1.0], '; layer_height=0.3\n; line_width=0.45\n; nozzle=0.4'));
    t.eq('a loaded file is drawn complete', st().drawnSegs, 12);
    t.type('scrub', 500);
    t.eq('scrubbing to half the time draws half the equal moves', st().drawnSegs, 6);
    // Move 6 ends at printer (20, 20) on layer 2 (Z 0.65).
    const n = st().nozzlePos || Object.values(st()).find(v => Array.isArray(v) && v.length === 3);
    t.ok('the nozzle marker stands at the end of the last drawn move',
      !!n && near(n[0], 20 - HALF, 0.06) && near(n[1], 0.65, 0.06) && near(n[2], HALF - 20, 0.06), JSON.stringify(n));
    t.eq('telemetry speed is F1200 = 20 mm/s', t.$('tm-speed').textContent, '20 mm/s');
    // 1 mm of 1.75 filament (2.405 mm3) over 10 mm at 20 mm/s = 4.8 mm3/s.
    t.eq('telemetry flow is 4.8 mm\u00b3/s', t.$('tm-flow').textContent, '4.8 mm\u00b3/s');
    t.eq('telemetry reads line width and layer height from the header',
      [t.$('tm-lw').textContent, t.$('tm-lh').textContent, t.$('tm-nz').textContent], ['0.45 mm', '0.30 mm', '0.40 mm']);
    t.key('Home');
    t.eq('Home goes to the start', st().drawnSegs, 0);
    t.key('ArrowRight');
    t.eq('Right arrow steps one layer (4 moves)', st().drawnSegs, 4);
    t.key('ArrowRight');
    t.key('ArrowLeft');
    t.eq('Right then Left comes back to the same layer', st().drawnSegs, 4);
    t.key('End');
    t.eq('End goes to the finished print', st().drawnSegs, 12);

    // Mode switch, with playback running and the nozzle marker up.
    const chrome = ['tl-wrap', 'telemetry-card', 'tool-rail', 'gcode-title'];
    const mode = m => t.q('.mode-btn[data-mode="' + m + '"]').click();
    const wrap = t.$('canvas-wrap');
    t.type('scrub', 500);
    t.ok('fixture: the marker is up before the switch', st().nozzleVisible === true, 'down');
    t.click('play');
    t.eq('fixture: playback is running', t.$('play').getAttribute('aria-label'), 'Pause');
    mode('design');
    t.ok('switching back to Design hides every piece of G-code viewer canvas chrome',
      chrome.every(id => !t.shown(id)) && !wrap.classList.contains('has-timeline'), chrome.filter(t.shown, t).join(', '));
    t.ok('...and takes the generated toolpath and nozzle marker off the canvas with it',
      w.__viewFlags().pathVisible === false && st().nozzleVisible === false, JSON.stringify(w.__viewFlags()));
    t.eq('...and stops playback, which would otherwise redraw both next frame', t.$('play').getAttribute('aria-label'), 'Play');
    const parked = st().drawnSegs;
    t.key('ArrowRight');
    t.eq('playback keys do nothing in Design mode', st().drawnSegs, parked);
    mode('viewer');
    t.ok('returning to the G-code Viewer brings that chrome back',
      chrome.every(id => t.shown(id)) && wrap.classList.contains('has-timeline'), chrome.filter(id => !t.shown(id)).join(', '));
    t.eq('...and puts the toolpath back with it', w.__viewFlags().pathVisible, true);

    // Two copies of the mode bar must agree.
    const btns = [...t.d.querySelectorAll('.mode-btn')];
    const on = b => b.classList.contains('active') && b.getAttribute('aria-pressed') === 'true';
    const off = b => !b.classList.contains('active') && b.getAttribute('aria-pressed') === 'false';
    t.eq('there are two mode-bar copies (4 buttons total: 2x Design, 2x Viewer)', btns.map(b => b.dataset.mode).sort(), ['design', 'design', 'viewer', 'viewer']);
    t.ok('the Design panel has its own mode-bar copy (below the Filament bar)', !!t.d.querySelector('#mode-design .mode-bar'), 'missing');
    t.ok('the Viewer panel has its own mode-bar copy (at the top)', !!t.d.querySelector('#mode-viewer .mode-bar'), 'missing');
    t.ok('while in Viewer mode, EVERY G-code Viewer button reads active, not just one', btns.filter(b => b.dataset.mode === 'viewer').every(on), 'no');
    t.ok('...and every Design button reads inactive', btns.filter(b => b.dataset.mode === 'design').every(off), 'no');
    t.q('#mode-viewer .mode-btn[data-mode="design"]').click();
    t.ok("clicking Design from the viewer panel's OWN copy switches modes",
      t.$('mode-design').classList.contains('active') && !t.$('mode-viewer').classList.contains('active'), 'not switched');

    // Unsupported highlight and overhang colours are drawn on the right moves.
    mode('viewer');
    await w.loadGcode('hang.gcode', squares([0.3]) + 'G1 Z5.0 F600\nG1 X100 Y100 F3000\nG1 X110 Y100 E1 F1200\nG1 X110 Y110 E1\nG1 X100 Y110 E1\nG1 X100 Y100 E1\n');
    t.tick('t-risk', true);
    // __segColor is r + g + b. Risk red is 1.0 + 0.15 + 0.1; the cream default is 2.4 or more.
    const red = s => near(w.__segColor(s), 1.25, 0.01);
    t.ok('Highlight unsupported paints the 4 hanging moves red and the 4 on the bed not',
      [4, 5, 6, 7].every(red) && ![0, 1, 2, 3].some(red), JSON.stringify([0, 4].map(s => w.__segColor(s))));
    t.tick('t-risk', false);
    t.ok('...and unticking it removes the red', ![4, 5, 6, 7].some(red), JSON.stringify(w.__segColor(4)));
    t.eq('the stats panel counts the 4 unsupported moves', parseInt(t.$('s-risk').textContent, 10), 4);
    t.eq('the stats panel counts 8 extruding moves', parseInt(t.$('s-moves').textContent.replace(/\D/g, ''), 10), 8);
  });

  // ---------------------------------------------------------------- cage
  Smoke.group('cage', 'Freeform shape cage', 32, async t => {
    const w = t.w, dbg = () => w.__cageDebug(), tag = () => dbg().tag;
    const R = 20;
    w.showShapeCage({ rows: 2, cols: 4, height: 10, base: [[R, R, R, R], [R, R, R, R]], scales: [[1, 1, 1, 1], [1, 1, 1, 1]] }, () => {});
    const pos = j => dbg().handles.find(h => h.i === 0 && h.j === j).pos;
    t.ok('cage column 1 (90deg = printer +Y, bed back) sits at negative world Z', near(pos(1)[0], 0, 0.01) && near(pos(1)[2], -R, 0.01), pos(1).join());
    t.near('cage column 3 (270deg = printer -Y, bed front) sits at positive world Z', pos(3)[2], R, 0.01);
    t.ok('cage column 0 (0deg = printer +X) is untouched by the negation', near(pos(0)[0], R, 0.01) && near(pos(0)[2], 0, 0.01), pos(0).join());
    t.near('cageScale agrees column 1 owns bed angle 90deg', w.cageScale([[1, 1, 1, 1], [1, 1.4, 1, 1]], Math.PI / 2, 1), 1.4, 1e-9);
    const grab = dbg().handles.find(h => h.i === 0 && h.j === 0).screen;
    t.pointer('pointerdown', t.canvas, grab[0], grab[1]);
    t.eq('pressing a cage handle starts a drag', dbg().dragActive, true);
    w.showPreview(new w.Float32Array([0, 0, 0, 10, 0, 0, 10, 0, 0, 10, 10, 0]));
    t.eq('a draft-preview refresh mid-press does not cancel the cage drag', dbg().dragActive, true);
    t.ok('pressing a handle shows its offset readout', tag().visible === true && tag().idx >= 0, JSON.stringify(tag()));
    t.ok('an untouched handle reads as 0.00 mm at 1.00x', tag().text.indexOf('0.00 mm') === 0 && tag().text.indexOf('1.00x') > 0, tag().text);
    w.__cageSetScaleForTest(0, 0, 1.5);
    t.ok('a handle pushed out to 1.5x on a 20mm radius reads +10.00 mm', tag().text.indexOf('+10.00 mm') === 0, tag().text);
    t.ok('...and names the end of the range, so a clamped handle does not read as broken', /1\.50x, max/.test(tag().text), tag().text);
    w.__cageSetScaleForTest(0, 0, 0.5);
    t.ok('pulled in to 0.5x it reads -10.00 mm, sign and all', tag().text.indexOf('-10.00 mm') === 0 && /0\.50x, min/.test(tag().text), tag().text);
    w.__cageSetScaleForTest(0, 0, 1.0);
    // Let go over empty canvas, far from any handle.
    t.pointer('pointermove', t.canvas, 640, 60);
    t.pointer('pointerup', t.canvas, 640, 60);
    t.pointer('pointerleave', t.canvas, 640, 60, { bubbles: false });
    t.eq('releasing away from the handle drops the readout', tag().visible, false);
    t.ok('releasing ends the cage drag and gives the orbit controls back', dbg().dragActive === false && dbg().controlsEnabled === true, JSON.stringify([dbg().dragActive, dbg().controlsEnabled]));
    w.clearPreview();
    t.eq('tearing the draft down does hide the cage', dbg().count, 0);
    w.hideShapeCage();

    // Through the panel, on the real design: circle radius 32, 5 rows of 8 columns.
    w.__revealControl('sil-mode-bar');
    await t.drawn(() => t.q('.sil-mode-btn[data-silmode="asym"]').click());
    t.eq('Freeform mode shows 5 rows of 8 handles', dbg().handles.length, 40);
    t.eq('an untouched cage is not sent', 'cage' in t.body(), false);
    w.__controls.update();
    const world = (h, k) => { const a = h.j * Math.PI / 4; return [32 * k * Math.cos(a), h.pos[1], -32 * k * Math.sin(a)]; };
    // The middle-row handle whose outward move is longest on screen.
    const seen = (h, k) => { const a = t.project(world(h, 1)), b = t.project(world(h, k)); return Math.hypot(b[0] - a[0], b[1] - a[1]); };
    const mid = dbg().handles.filter(h => h.i === 2).sort((a, b) => seen(b, 1.25) - seen(a, 1.25))[0];
    const drag = (h, k, init) => {
      const a = h.screen, b = t.project(world(h, k));
      t.pointer('pointermove', t.canvas, a[0], a[1], { buttons: 0 });
      t.pointer('pointerdown', t.canvas, a[0], a[1], init);
      t.pointer('pointermove', t.canvas, (a[0] + b[0]) / 2, (a[1] + b[1]) / 2);
      t.pointer('pointermove', t.canvas, b[0], b[1]);
    };
    const drop = () => { t.pointer('pointerup', t.canvas, 640, 60); };
    const cage = () => t.body().cage || null;
    const undo0 = w.__hist().undo;
    drag(mid, 1.25);
    await t.drawn(drop);
    t.near('dragging a handle out to 40 mm sends 40/32 = 1.25 for that handle', cage() && cage()[2][mid.j], 1.25, 0.01);
    t.ok('...and moves no other handle', !!cage() && cage().every((r, i) => r.every((v, j) => (i === 2 && j === mid.j) || near(v, 1, 1e-6))), JSON.stringify(cage()));
    t.eq('...as one undo step', w.__hist().undo, undo0 + 1);
    // The wall near that handle follows: radius 40 at mid height there.
    const wall = w.generatePreview(Object.assign(t.body(), { bed_center: [HALF, HALF] }), { base_layers: 0, brim: 0 });
    let far = 0;
    for (let i = 0; i < wall.length; i += 3) far = Math.max(far, Math.hypot(wall[i], wall[i + 2]));
    t.near('the draft wall bulges to 40 mm there', far, 40, 0.3);
    const h2 = dbg().handles.find(h => h.i === 2 && h.j === mid.j);
    w.__histEndRun();
    drag(h2, 3);
    await t.drawn(drop);
    t.near('a handle stops at 1.5x', cage()[2][mid.j], 1.5, 1e-6);
    const h3 = dbg().handles.find(h => h.i === 2 && h.j === mid.j);
    w.__histEndRun();
    const undo1 = w.__hist().undo;
    drag(h3, 1.1);
    t.key('Escape');
    t.pointer('pointerup', t.canvas, 640, 60);
    t.near('Escape during a drag puts the handle back', cage()[2][mid.j], 1.5, 1e-6);
    t.eq('...and a drag that was called off leaves no undo step', w.__hist().undo, undo1);
    while (w.__hist().undo > undo1 - 1) { t.click('undo-btn'); }
    await t.until(() => near(Math.hypot(dbg().handles[2 * 8 + mid.j].pos[0], dbg().handles[2 * 8 + mid.j].pos[2]), 40, 0.35), 2000);
    t.near('undo goes back to 1.25', cage() && cage()[2][mid.j], 1.25, 0.01);
    t.near('...and the handle on the canvas goes back with it', Math.hypot(dbg().handles.find(h => h.i === 2 && h.j === mid.j).pos[0], dbg().handles.find(h => h.i === 2 && h.j === mid.j).pos[2]), 40, 0.35);
    // Two handles moved together: ctrl+click selects, a drag moves both by the same amount.
    await t.drawn(() => t.click('cage-reset'));
    t.eq('Reset cage puts every handle back to 1 (nothing to send)', cage(), null);
    w.clearCageSelection();
    const row = dbg().handles.filter(h => h.i === 2);
    const a = row.find(h => h.j === mid.j), b = row.find(h => h.j === (mid.j + 4) % 8);
    [a, b].forEach(h => { t.pointer('pointerdown', t.canvas, h.screen[0], h.screen[1], { ctrlKey: true }); t.pointer('pointerup', t.canvas, h.screen[0], h.screen[1], { ctrlKey: true }); });
    t.eq('ctrl+click selects two handles', w.getCageSelection().length, 2);
    t.ok('...and the panel says so', /2/.test(t.$('cage-selcount').textContent), t.$('cage-selcount').textContent);
    drag(a, 1.2);
    await t.drawn(drop);
    t.ok('dragging one of the selection moves both to 1.2', near(cage()[2][a.j], 1.2, 0.01) && near(cage()[2][b.j], 1.2, 0.01), JSON.stringify(cage()[2]));
    await t.drawn(() => t.click('cage-reset-sel'));
    t.eq('Reset selected puts just those back', cage(), null);
    t.click('cage-clear-sel');
    t.eq('Clear selection empties the selection', w.getCageSelection().length, 0);
    await t.drawn(() => t.q('.sil-mode-btn[data-silmode="sym"]').click());
    t.eq('leaving Freeform takes the handles off the canvas', dbg().count, 0);
  });

  // ---------------------------------------------------------------- zones
  Smoke.group('zones', 'Zone overrides', 31, async t => {
    const w = t.w, dbg = () => w.__zoneDebug();
    // Height 60 and a 0.525 mm base (0.75 * 0.3 + 0.3): zone height t sits at Z 0.525 + 60 t.
    const BASE = 0.525, H = 60, AXIS = 260;
    await t.load({ height: H, radius: 32, base_layers: 2, layer_height: 0.3, squish: 0.75, z_waves: 0, zone_overrides: [] });
    const zones = () => t.stored().zone_overrides;
    t.ok('Zone Overrides modal starts closed', !t.shown('zone-modal'), 'open');
    t.click('zone-btn');
    t.ok('Zone Overrides button opens its modal', t.shown('zone-modal'), 'closed');
    t.ok('with no zone the panel says so', t.shown('zo-empty-hint'), 'hidden');
    await t.drawn(() => t.click('zo-add-zone'));
    t.ok('Add zone makes a band centred on mid height', zones().length === 1 && near((zones()[0].t_lo + zones()[0].t_hi) / 2, 0.5, 1e-9), JSON.stringify(zones()));
    t.eq('a zone that overrides nothing is not sent', 'zone_overrides' in t.body(), false);
    const field = (id, i) => t.q('.zo-row[data-zone-row-idx="' + (i || 0) + '"] [data-help-id="' + id + '"] ' + (id === 'zo-pattern' ? 'select' : 'input'));
    const put = (id, v, i) => { const e = field(id, i); e.value = String(v); t.fire(e, 'input'); t.fire(e, 'change'); };
    put('zo-from', 12); put('zo-to', 36);
    t.ok('From 12 mm / To 36 mm of 60 is 0.2 to 0.6', near(zones()[0].t_lo, 0.2, 1e-9) && near(zones()[0].t_hi, 0.6, 1e-9), JSON.stringify(zones()[0]));
    put('zo-blend', 3);
    t.near('Blend 3 mm of 60 is 0.05', zones()[0].blend, 0.05, 1e-9);
    put('zo-pattern', 'hwave'); put('zo-depth', 2); put('zo-ptwist', 99); put('zo-twist', -99);
    t.eq('the request carries the zone, twists held to 6 turns', t.body().zone_overrides,
      [{ t_lo: 0.2, t_hi: 0.6, blend: 0.05, pattern: 'hwave', pattern_amp: 2, pattern_twist: 6, xy_twist: -6 }]);
    t.ok('the button dot shows a zone is active', t.$('zo-active-dot').classList.contains('active'), 'off');
    put('zo-ptwist', ''); put('zo-twist', '');
    put('zo-depth', 9);
    t.eq('zone depth stops at 4 mm, the server limit', t.body().zone_overrides[0].pattern_amp, 4);

    // Drag on the height axis: 260 px for the full height.
    const handle = edge => t.q('#zo-axis .zo-axis-handle[data-zone-idx="0"][data-edge="' + edge + '"]');
    const axis = () => t.$('zo-axis').getBoundingClientRect();
    t.near('the axis is 260 px tall', axis().height, AXIS, 1);
    const yOf = v => axis().top + (1 - v) * axis().height;
    const axisDrag = (el, from, to, init) => {
      const x = axis().left + 5;
      t.pointer('pointerdown', el, x, yOf(from));
      t.pointer('pointermove', el, x, yOf((from + to) / 2), init);
      t.pointer('pointermove', el, x, yOf(to), init);
      t.pointer('pointerup', el, x, yOf(to), init);
    };
    w.__histEndRun();
    const undo0 = w.__hist().undo;
    axisDrag(handle('hi'), 0.6, 0.8);
    t.near('dragging the top handle to 0.8 of the axis sets To = 48 mm', zones()[0].t_hi * H, 48, 0.3);
    t.near('...and the To field follows', parseFloat(field('zo-to').value), 48, 0.3);
    t.eq('...as one undo step', w.__hist().undo, undo0 + 1);
    axisDrag(handle('lo'), 0.2, 0.95);
    t.ok('the bottom handle cannot cross the top one (two layers apart at least)',
      zones()[0].t_lo < zones()[0].t_hi && near((zones()[0].t_hi - zones()[0].t_lo) * H, 0.6, 1e-6), JSON.stringify(zones()[0]));
    put('zo-from', 12); put('zo-to', 24);
    axisDrag(t.q('#zo-axis .zo-axis-band[data-zone-idx="0"]'), 0.3, 0.5);
    t.ok('dragging the band slides it: 12-24 mm becomes 24-36 mm', near(zones()[0].t_lo * H, 24, 0.3) && near(zones()[0].t_hi * H, 36, 0.3), JSON.stringify(zones()[0]));
    t.click('zo-modal-done');
    t.ok('Done closes the Zone Overrides modal', !t.shown('zone-modal'), 'open');

    // Rings on the model. Put exact limits first: 24 and 42 mm.
    await t.drawn(() => { put('zo-from', 24); put('zo-to', 42); });
    w.__controls.update();
    const ring = edge => dbg().rings.find(r => r.zoneIdx === 0 && r.edge === edge);
    // A ring starts at bed angle 0, so its handle is at printer +X: world (32, y, 0).
    const spot = r => [32, BASE + r.t * H, 0];
    t.eq('one zone has a ring at each limit', dbg().rings.map(r => r.edge).sort(), ['hi', 'lo']);
    const want = t.project([32, BASE + 42, 0]), have = ring('hi').screen;
    t.ok('the top ring is drawn on the wall at Z 0.525 + 42', Math.hypot(want[0] - have[0], want[1] - have[1]) < 3, 'at ' + have.map(v => fx(v, 0)) + ', want ' + want.map(v => fx(v, 0)));
    const ringDrag = (edge, mm, init) => {
      const r = ring(edge), s = r.screen, p = spot(r);
      const q = t.project([p[0], p[1] + mm, p[2]]), o = t.project(p);
      const to = [s[0] + q[0] - o[0], s[1] + q[1] - o[1]];
      t.pointer('pointermove', t.canvas, s[0], s[1], { buttons: 0 });
      t.pointer('pointerdown', t.canvas, s[0], s[1], init);
      t.pointer('pointermove', t.canvas, (s[0] + to[0]) / 2, (s[1] + to[1]) / 2, init);
      t.pointer('pointermove', t.canvas, to[0], to[1], init);
      return to;
    };
    const release = p => t.pointer('pointerup', t.canvas, p[0], p[1]);
    let p = ringDrag('hi', 6);
    t.ok('pressing a ring starts a drag and stops the camera orbiting', dbg().controlsEnabled === false, 'orbit still on');
    release(p);
    t.near('dragging the top ring up 6 mm moves To from 42 to 48 mm', zones()[0].t_hi * H, 48, 0.6);
    t.near('...and leaves From at 24 mm', zones()[0].t_lo * H, 24, 1e-6);
    t.eq('releasing gives the orbit back', dbg().controlsEnabled, true);
    w.__histEndRun();
    await t.drawn(() => t.click('undo-btn'));
    t.near('one undo takes the whole ring drag back to 42 mm', zones()[0].t_hi * H, 42, 1e-6);
    p = ringDrag('lo', 9);
    t.key('Escape');
    release(p);
    t.near('Escape during a ring drag puts it back at 24 mm', zones()[0].t_lo * H, 24, 1e-3);
    p = ringDrag('lo', -6, { shiftKey: true });
    release(p);
    t.ok('shift+drag slides the whole band down and keeps it 18 mm tall', zones()[0].t_lo * H < 21 && near((zones()[0].t_hi - zones()[0].t_lo) * H, 18, 1e-3), JSON.stringify(zones()[0]));

    // What the zone does to the wall: 4 mm rings between 24 and 42 mm, nothing below.
    const pts = w.generatePreview(Object.assign(t.body(), { bed_center: [HALF, HALF], pattern: '', height: H,
      zone_overrides: [{ enabled: true, t_lo: 0.4, t_hi: 0.7, blend: 0.02, pattern: 'hwave', pattern_amp: 4 }] }), { base_layers: 0, brim: 0 });
    let inside = 0, outside = 0;
    for (let i = 0; i < pts.length; i += 3) {
      const d = Math.abs(Math.hypot(pts[i], pts[i + 2]) - 32), k = pts[i + 1] / H;
      if (k > 0.45 && k < 0.65) inside = Math.max(inside, d);
      if (k < 0.35 || k > 0.75) outside = Math.max(outside, d);
    }
    t.ok('the draft textures the wall inside the zone only', inside > 3 && outside < 0.01, 'inside ' + inside + ', outside ' + outside);

    const enable = t.q('.zo-row[data-zone-row-idx="0"] input[type="checkbox"]');
    enable.click();
    t.ok('a zone switched off is not sent and has no rings', !('zone_overrides' in t.body()) && dbg().rings.length === 0, dbg().rings.length + ' rings');
    enable.click();
    t.eq('switched on again it is back', dbg().rings.length, 2);
    for (let i = 0; i < 10; i++) w.__zoneAddAt(0.5);
    t.eq('no more than 8 zones can be added, the server limit', zones().length, 8);
    t.click('zo-reset-all');
    t.ok('Reset removes every zone and ring', zones().length === 0 && dbg().rings.length === 0, zones().length + ' zones');
  });

  // ---------------------------------------------------------------- pixels
  // The one group that draws every frame. It reads the canvas itself.
  Smoke.group('render', 'The canvas really shows the part', 8, async t => {
    const w = t.w;
    const shot = () => {
      w.__viewerResize();                         // draws now; the buffer is readable until this task ends
      const c = t.canvas, k = document.createElement('canvas');
      k.width = 320; k.height = Math.round(320 * c.height / c.width);
      const g = k.getContext('2d', { willReadFrequently: true });
      g.drawImage(c, 0, 0, k.width, k.height);
      return g.getImageData(0, 0, k.width, k.height);
    };
    // Changed pixels inside / outside the box round the projected cylinder.
    const compare = (a, b, r, h) => {
      const rect = t.canvas.getBoundingClientRect(), k = a.width / rect.width;
      let x0 = 1e9, x1 = -1e9, y0 = 1e9, y1 = -1e9;
      for (let i = 0; i < 64; i++) for (const y of [0, h]) {
        const p = t.project([r * Math.cos(i * Math.PI / 32), y, r * Math.sin(i * Math.PI / 32)]);
        x0 = Math.min(x0, (p[0] - rect.left) * k); x1 = Math.max(x1, (p[0] - rect.left) * k);
        y0 = Math.min(y0, (p[1] - rect.top) * k); y1 = Math.max(y1, (p[1] - rect.top) * k);
      }
      let inside = 0, outside = 0;
      for (let y = 0; y < a.height; y++) for (let x = 0; x < a.width; x++) {
        const o = (y * a.width + x) * 4;
        if (Math.abs(a.data[o] - b.data[o]) + Math.abs(a.data[o + 1] - b.data[o + 1]) + Math.abs(a.data[o + 2] - b.data[o + 2]) < 40) continue;
        if (x >= x0 - 3 && x <= x1 + 3 && y >= y0 - 3 && y <= y1 + 3) inside++; else outside++;
      }
      return { inside, outside, box: Math.max(1, (x1 - x0) * (y1 - y0)) };
    };
    await w.loadGcode('tube.gcode', tube(HALF, HALF, 30, 60, '; line_width=0.50\n; layer_height=0.35'));
    const full = shot();
    t.key('Home');
    const empty = shot();
    let c = compare(full, empty, 30, 21);
    t.ok('a loaded print covers its place on the canvas', c.inside > 0.4 * c.box, JSON.stringify(c));
    const back = new ImageData(new Uint8ClampedArray(full.data), full.width, full.height);
    for (let i = 4; i < back.data.length; i++) back.data[i] = back.data[i - 4];   // all one colour: the empty corner
    const solid = compare(full, back, 30, 21);
    t.ok('...with visible lines, not a hole in the plate', solid.inside > 0.4 * c.box, JSON.stringify(solid));
    t.ok('...and nothing changes outside it', c.outside < 0.02 * c.box, JSON.stringify(c));
    t.type('scrub', 500);
    const half = shot();
    const part = compare(half, empty, 30, 21);
    t.ok('half way through, part of it is drawn', part.inside > 0.1 * c.inside && part.inside < 0.9 * c.inside, part.inside + ' of ' + c.inside);
    w.setAppMode('design');
    w.clearPreview();
    const bare = shot();
    t.ok('switching to Design clears the print from the canvas', compare(bare, full, 30, 21).inside > 0.4 * c.box, JSON.stringify(compare(bare, full, 30, 21)));
    t.set('d-waves', 0);
    await t.drawn(() => t.set('d-radius', 30));
    const draft = shot();
    c = compare(draft, bare, 30, 60);
    t.ok('the design draft is drawn where a radius 30, height 60 part belongs', c.inside > 0.15 * c.box, JSON.stringify(c));
    const cube = t.$('navcube'), k = document.createElement('canvas');
    k.width = k.height = 64;
    const g = k.getContext('2d');
    w.__navCubeClick('front');
    g.drawImage(cube, 0, 0, 64, 64);
    t.ok('the navigation cube is drawn', g.getImageData(0, 0, 64, 64).data.filter((v, i) => i % 4 === 3 && v > 0).length > 400, 'blank');
    t.eq('the main canvas fills its area', [t.canvas.clientWidth, t.canvas.clientHeight], [t.$('canvas-wrap').clientWidth, t.$('canvas-wrap').clientHeight]);
  }, { throttle: false });
})();
