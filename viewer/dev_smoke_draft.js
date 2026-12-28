/* dev_smoke_draft.js - tests of the draft maths: wall, loops, hybrid base, point edits, STL.
   Expected values are worked out from the design in the test (radius, height, layer,
   squish), not from what the draft returned. */
(function () {
  'use strict';
  const near = (a, b, tol) => Math.abs(a - b) <= tol;
  const J = JSON.stringify;
  const PPT = 120;                               // the draft's points per turn

  // A plain tube: radius 30, height 12, 0.3 mm layers, on the plate centre.
  const PLAIN = { shape: 'circle', radius: 30, height: 12, layer_height: 0.3, z_waves: 0, xy_twist: 0, z_twist: 0, squish: 0.75,
    spacing_factor: 1.25, amp_profile: [[0, 0], [1, 0]], radius_profile: [[0, 1], [1, 1]], width_profile: [[0, 1], [1, 1]], base_style: 'spiral',
    nozzle: 0.4, pattern: '', cage: null, bed_center: [117.5, 117.5], zone_overrides: [], hybrid_base_height: 0, spine_mm: 0, ovality: 0 };
  const NONE = { base_layers: 0, brim: 0 };

  // Points as [x, y, z] in printer directions, origin at the plate centre.
  const points = (t, patch, spec) => {
    const p = t.w.generatePreview(Object.assign({}, PLAIN, patch), spec || NONE), out = [];
    for (let i = 0; i < p.length; i += 3) out.push([p[i], -p[i + 2], p[i + 1]]);
    return out;
  };
  // The wall only, one point per step.
  const wall = (t, patch, spec) => {
    const all = points(t, patch, spec), meta = t.w.__previewWallMeta, out = [];
    for (let i = (meta ? meta.baseFloatCount : 0) / 3; i < all.length; i += 2) out.push(all[i]);
    out.push(all[all.length - 1]);
    return out;
  };
  const rad = p => Math.hypot(p[0], p[1]);
  const span = (pts, f) => { let lo = Infinity, hi = -Infinity; for (const p of pts) { const v = f(p); if (v < lo) lo = v; if (v > hi) hi = v; } return [lo, hi]; };

  // ---------------------------------------------------------------- draft maths
  Smoke.group('draft', 'Draft wall maths', 50, async t => {
    const w = t.w;
    w.setPreviewAmpMax(4);
    const r = (patch, spec) => span(points(t, patch, spec), rad);
    // Base layers. Radius 20, height 20.
    const small = { radius: 20, height: 20 };
    const bare = points(t, small), based = points(t, small, { base_layers: 2, brim: 0 });
    t.ok('no base: nothing sits near the axis (old behaviour)', span(bare, rad)[0] > 19.9, span(bare, rad)[0]);
    t.ok('2 base layers: points reach the axis', span(based, rad)[0] < 1, span(based, rad)[0]);
    t.near('2 base layers: lowest Z is squish*layer_height', span(based, p => p[2])[0], 0.75 * 0.3, 1e-3);
    const disk = pts => span(pts.filter(p => near(p[2], 0.225, 0.01)), rad)[1];
    t.near('2 base layers: base disk max radius is the nominal 20mm outline', disk(based), 20, 0.1);
    const wallLow = span(wall(t, small, { base_layers: 2, brim: 0 }), p => p[2])[0];
    t.near('2 base layers: the wall is lifted -- no wall point sits below base_z', wallLow, 0.225 + 0.3, 1e-3);
    t.near("narrowing radius_profile: base disk max radius follows the wall's t=0 radius (~10, not 20)", disk(points(t, Object.assign({ radius_profile: [[0, 0.5], [1, 1]] }, small), { base_layers: 2, brim: 0 })), 10, 0.3);
    t.eq('getMeshContourStack is exposed for the texture-mode preview', typeof w.getMeshContourStack, 'function');
    t.eq('getMeshContourStack returns null when no mesh is loaded', w.getMeshContourStack(0.3, 120), null);
    let fall = null, threw = null;
    try { fall = points(t, small, { base_layers: 2, brim: 0, mesh_texture_active: true }); } catch (e) { threw = String(e); }
    t.eq('a mesh-texture preview with no mesh loaded does not throw', threw, null);
    t.eq('...and falls back to the parametric design rather than drawing nothing', fall && fall.length, based.length);

    // Shape and size.
    const plain = wall(t);
    t.ok('a plain tube is radius 30 everywhere', near(span(plain, rad)[0], 30, 0.01) && near(span(plain, rad)[1], 30, 0.01), J(span(plain, rad)));
    t.ok('it starts on the plate and ends at its height', near(plain[0][2], 0, 0.31) && near(plain[plain.length - 1][2], 12, 0.31), plain[0][2] + '..' + plain[plain.length - 1][2]);
    t.near('one turn climbs one layer', plain[5 * PPT][2] - plain[4 * PPT][2], 0.3, 0.005);
    t.near('star depth 0 draws a circle', r({ shape: 'star', star_points: 5, star_depth: 0 })[0], 30, 0.01);
    // Valleys at R * (1 - depth): 5 points and 120 samples meet them exactly.
    const star = r({ shape: 'star', star_points: 5, star_depth: 0.3 });
    t.ok('(must not fire) star depth 0.3 still draws a star', near(star[0], 21, 0.05) && near(star[1], 30, 0.05), J(star));
    const sq = r({ shape: 'square' });
    t.ok('a square is a squircle: 30 at the sides, 30 * 2^(1/4) at the corners', near(sq[0], 30, 0.02) && near(sq[1], 30 * Math.pow(2, 0.25), 0.02), J(sq));
    // Half a turn of twist over the height moves the tip that starts at 0 deg to 180 deg.
    const tw = wall(t, { shape: 'star', star_points: 1, star_depth: 0.5, xy_twist: 0.5 });
    const tip = turn => { const s = tw.slice(turn, turn + PPT); return s.reduce((a, b) => rad(a) > rad(b) ? a : b); };
    const deg = p => Math.abs(Math.atan2(p[1], p[0]) * 180 / Math.PI);
    t.ok('half a turn of twist moves the star tip from 0 to 180 degrees', deg(tip(0)) < 8 && deg(tip(tw.length - PPT - 1)) > 172, deg(tip(0)) + ' to ' + deg(tip(tw.length - PPT - 1)));
    const oval = wall(t, { ovality: 0.2 });
    t.ok('ovality 0.2 makes X 36 and Y 24', near(span(oval, p => p[0])[1], 36, 0.05) && near(span(oval, p => p[1])[1], 24, 0.05), J([span(oval, p => p[0])[1], span(oval, p => p[1])[1]]));

    // Texture.
    t.near('texture depth 0 draws no texture', r({ pattern: 'ripple', pattern_amp: 0 })[1], 30, 0.01);
    const flat = r({ pattern: 'hwave', pattern_amp: 2, pattern_bands: 0 });
    t.ok('0 texture bands draws no bands', near(flat[0], 30, 0.01) && near(flat[1], 30, 0.01), J(flat));
    t.ok('(must not fire) 6 bands still draws them', near(r({ pattern: 'hwave', pattern_amp: 2, pattern_bands: 6, pattern_fade_in: 0 })[1], 32, 0.05), J(r({ pattern: 'hwave', pattern_amp: 2, pattern_bands: 6, pattern_fade_in: 0 })));
    const off = [];
    for (const name of ['vwave', 'hwave', 'ripple', 'diamond', 'bubbles', 'pleats']) {
      const [lo, hi] = r({ pattern: name, pattern_amp: 1.5, pattern_waves: 10, pattern_bands: 6, pattern_fade_in: 0, pattern_fade_out: 0 });
      if (!(hi <= 31.51 && lo >= 28.49 && hi - lo > 0.7)) off.push(name + ' ' + lo.toFixed(2) + '..' + hi.toFixed(2));
    }
    t.ok('six textures move the wall, never by more than their depth', off.length === 0, off.join('; '));
    // The zone code in paths.py relies on every texture staying within its depth.
    const ham = r({ pattern: 'hammered', pattern_amp: 1.5, pattern_waves: 10, pattern_bands: 6, pattern_fade_in: 0 });
    t.ok('the hammered texture never goes deeper than its depth either', ham[1] <= 30.01 && ham[0] >= 28.49 && ham[1] - ham[0] > 0.7, 'radius 30, depth 1.5, wall ' + ham[0].toFixed(2) + '..' + ham[1].toFixed(2));
    const fade = f => { const p = wall(t, { pattern: 'vwave', pattern_amp: 2, pattern_waves: 12, pattern_fade_in: f }); return span(p.slice(PPT, 2 * PPT), rad)[1]; };
    t.ok('fade in 0 differs from the 0.10 default', fade(0) > 31.9 && fade(0.1) < 31.5, fade(0) + ' / ' + fade(0.1));
    t.near('the draft cage is clamped to 1.5 like the server', r({ cage: [[9, 9, 9], [9, 9, 9]] })[1], 45, 0.01);
    // One column of 8 at 1.4: 42 mm at 0 deg, halfway to the next column (22.5 deg) 36, there 30.
    const bump = wall(t, { cage: [0, 1].map(() => [1.4, 1, 1, 1, 1, 1, 1, 1]) }).slice(0, PPT);
    const nearDeg = a => { const q = Math.round(a / 3); return (rad(bump[q]) + rad(bump[Math.ceil(a / 3 - 1e-9)]) + rad(bump[Math.floor(a / 3 + 1e-9)])) / 3; };
    t.ok('a cage column bulges its side and eases into the next one', near(rad(bump[0]), 42, 0.01) && near(nearDeg(22.5), 36, 0.9) && near(rad(bump[15]), 30, 0.01), [rad(bump[0]), nearDeg(22.5), rad(bump[15])].join());
    const zoned = { zone_overrides: [{ enabled: true, t_lo: 0.1, t_hi: 0.9, blend: 0, pattern: 'hwave', pattern_amp: 4 }] };
    const stack = w.getMeshContourStack;
    const ringOf = f => Array.from({ length: PPT }, (_, k) => f(k * 2 * Math.PI / PPT));
    w.getMeshContourStack = () => ({ heightMm: 12, rings: [ringOf(a => [30 * Math.cos(a), 30 * Math.sin(a)])] });
    t.near('no zone overrides drawn in Wrap around mode', r(zoned, { mesh_texture_active: true })[1], 30, 0.05);
    t.ok('(must not fire) zones are still drawn on the parametric wall', r(zoned)[1] > 33, r(zoned)[1]);
    // Ring points are a perimeter step apart. On an ellipse 30 x 10 an eighth of the
    // perimeter from the long end is not at 45 degrees; on a circle it is.
    const eighth = (rx, ry) => {
      const ring = ringOf(a => { const k = 1 / Math.hypot(Math.cos(a) / rx, Math.sin(a) / ry); return [k * Math.cos(a), k * Math.sin(a)]; });
      w.getMeshContourStack = () => ({ heightMm: 12, rings: [ring, ring] });
      const q = wall(t, {}, { mesh_texture_active: true })[15];
      return Math.atan2(q[1], q[0]) * 180 / Math.PI;
    };
    // Independent answer for the ellipse: walk its true outline to an eighth of its length.
    let len = 0, at = 0; const path = [];
    for (let k = 1; k <= 36000; k++) { const a = k * Math.PI / 18000, b = a - Math.PI / 18000; len += Math.hypot(30 * (Math.cos(a) - Math.cos(b)), 10 * (Math.sin(a) - Math.sin(b))); path.push([len, a]); }
    const e = path.find(p => p[0] >= len / 8)[1]; at = Math.atan2(10 * Math.sin(e), 30 * Math.cos(e)) * 180 / Math.PI;
    t.near('Wrap around: ring points are spaced by perimeter, as the server spaces them', eighth(30, 10), at, 1);
    t.near('Wrap around (must not fire): on a round mesh that is the same as by angle', eighth(20, 20), 45, 0.1);
    w.getMeshContourStack = stack;

    // Waves and the floor under them.
    const waved = wall(t, { z_waves: 5, amp_profile: [[0, 0], [0.5, 0.5], [1, 0.5]] });
    const turn = waved.slice(30 * PPT, 31 * PPT).map((p, k) => p[2] - 0.3 * k / PPT);
    t.near('5 waves of 0.5 mm swing the turn by 1.0 mm', Math.max(...turn) - Math.min(...turn), 1, 0.05);
    let crests = 0;
    for (let k = 0; k < PPT; k++) if (turn[k] > turn[(k + PPT - 1) % PPT] && turn[k] >= turn[(k + 1) % PPT]) crests++;
    t.eq('...with 5 crests a turn', crests, 5);
    const gap = pts => { let g = 1e9; for (let i = PPT; i < pts.length; i++) g = Math.min(g, pts[i][2] - pts[i - PPT][2]); return g; };
    const two = { base_layers: 2, brim: 0 };
    let pts = wall(t, { z_waves: 5, amp_profile: [[0, 0.5], [1, 0.5]] }, two);
    t.ok('floor: no draft turn sinks into the one below', gap(pts) > 0.119 && w.__previewFloored > 0, 'gap ' + gap(pts) + ', raised ' + w.__previewFloored);
    wall(t, { z_waves: 5, amp_profile: [[0, 0], [0.3, 0.05], [1, 0.05]] }, two);
    t.eq('floor (must not fire): a gentle wave is left alone', w.__previewFloored, 0);
    pts = wall(t, { z_waves: 5, amp_profile: [[0, 4], [1, 4]] });
    t.ok('floor: a point below the bed is reported and not lifted', w.__previewBelowBed > 0 && span(pts, p => p[2])[0] < -1, w.__previewBelowBed);
    t.near('slope readout uses the narrowest radius of the shape', w.wallMinFactor({ shape: 'star', star_points: 5, star_depth: 0.5 }, 0), 0.5, 0.01);
    t.eq('slope (must not fire): a plain circle keeps the nominal radius', w.wallMinFactor({ shape: 'circle' }, 0), 1);

    // The notice in the panel, through the real controls.
    await t.load({ printer: 'bambu_a1', amp_profile: [[0, 4], [1, 4]], base_layers: 0, z_waves: 5 });
    await t.drawn(() => t.set('d-radius', 31));
    t.ok('a draft that dips below the bed says so', !!await t.until(() => t.shown('draft-bed-notice'), 2000), 'no notice');
    await t.load({ amp_profile: [[0, 0], [1, 0.5]], base_layers: 2 });
    await t.drawn(() => t.set('d-radius', 30));
    t.ok('below-bed notice (must not fire) on a printable design', !!await t.until(() => !t.shown('draft-bed-notice'), 2000), 'shown');

    // The draft and the server's G-code are the same wall. Each sampled G-code point
    // must lie on the draft line (chord error of 120 points on radius 34 is 0.01 mm).
    const compare = async (name, patch) => {
      await t.load(Object.assign({ printer: 'trident', base_layers: 2, brim: 0, skirt: 0, cage: null, zone_overrides: [], spine_mm: 0, ovality: 0, xy_twist: 0, z_waves: 0, pattern: '', pattern_waves: 12, pattern_bands: 6, pattern_twist: 0, pattern_phase: 0, pattern_fade_in: 0.1, pattern_fade_out: 0, height: 15, layer_height: 0.3, radius: 28, shape: 'circle',
        amp_profile: [[0, 0], [1, 0]], radius_profile: [[0, 1], [1, 1]] }, patch));
      const j = await (await w.fetch('/api/generate', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: J(t.body()) })).json();
      if (!j.gcode) return t.ok(name, false, j.error);
      const d = w.generatePreview(Object.assign({}, t.stored(), { bed_center: [117.5, 117.5] }), { base_layers: 2, brim: 0, skirt: 0, base_style_applies: true });
      const g = w.__parseGcode(j.gcode).ext, from = w.__previewWallMeta.baseFloatCount;
      let worst = 0, n = 0, sum = 0;
      for (let i = 0; i < g.length; i += 6 * 97) {
        const x = g[i + 3], y = g[i + 4], z = g[i + 5];
        if (y < 3 || y > 13) continue;
        let best = 1e9;
        for (let k = from; k < d.length; k += 6) {
          if (Math.abs(d[k + 1] - y) > 1.5) continue;
          const ux = d[k + 3] - d[k], uy = d[k + 4] - d[k + 1], uz = d[k + 5] - d[k + 2], q = ux * ux + uy * uy + uz * uz || 1;
          const s = Math.max(0, Math.min(1, ((x - d[k]) * ux + (y - d[k + 1]) * uy + (z - d[k + 2]) * uz) / q));
          best = Math.min(best, Math.hypot(x - d[k] - s * ux, y - d[k + 1] - s * uy, z - d[k + 2] - s * uz));
        }
        worst = Math.max(worst, best); sum += best; n++;
      }
      t.ok(name, n > 40 && worst < 0.12, n + ' points, worst ' + worst.toFixed(3) + ' mm, mean ' + (sum / n).toFixed(3));
    };
    await compare('draft = print: plain tube', {});
    await compare('draft = print: twisted star with waves', { shape: 'star', star_points: 5, star_depth: 0.3, xy_twist: 0.5, z_waves: 5, amp_profile: [[0, 0], [0.4, 0.4], [1, 0.4]] });
    await compare('draft = print: ripple texture on a waisted wall', { pattern: 'ripple', pattern_amp: 1.2, pattern_waves: 10, pattern_bands: 5, pattern_twist: 0.5, radius_profile: [[0, 1], [0.5, 0.8], [1, 1.1]] });
    await compare('draft = print: leaning oval with a cage', { ovality: 0.15, spine_mm: 6, spine_deg: 30, cage: Array.from({ length: 5 }, (_, i) => Array.from({ length: 8 }, (_, k) => i === 2 && k === 1 ? 1.2 : 1)) });
    const zone = { enabled: true, t_lo: 0.4, t_hi: 0.7, blend: 0.05, pattern: 'vwave', pattern_amp: 1, pattern_twist: null, xy_twist: null, color_idx: 0 };
    await compare('draft = print: a zone texture on a wall without one, 12 waves', { zone_overrides: [zone] });
    await compare('draft = print: the same zone with 10 waves', { pattern_waves: 10, zone_overrides: [zone] });
    await compare('draft = print: a textured, twisted zone', { shape: 'star', star_points: 5, star_depth: 0.2, zone_overrides: [{ enabled: true, t_lo: 0.4, t_hi: 0.7, blend: 0.05, pattern: 'vwave', pattern_amp: 1, pattern_twist: null, xy_twist: 0.5, color_idx: 0 }] });

    // Curve helpers: exact at the points, straight or smooth in between.
    const line = w.makeInterp([[0, 0], [0.5, 1], [1, 0]], 0, 1), smooth = w.makeSmoothInterp([[0, 0], [0.5, 1], [1, 0]], -9, 9);
    t.eq('a straight curve is halfway between its points', [line(0), line(0.25), line(0.5), line(1)], [0, 0.5, 1, 0]);
    t.ok('a smooth curve passes its points and never overshoots them', near(smooth(0), 0, 1e-9) && near(smooth(0.5), 1, 1e-9) && Array.from({ length: 101 }, (_, i) => smooth(i / 100)).every(v => v >= -1e-9 && v <= 1 + 1e-9), J([smooth(0.25), smooth(0.5)]));
    // Smooth is used on the silhouette when ticked: between the same points the wall differs.
    const waist = { radius_profile: [[0, 1], [0.5, 0.6], [1, 1]] };
    const mid = s => rad(wall(t, Object.assign({ radius_profile_smooth: s }, waist))[10 * PPT]);   // a quarter of the way up
    t.near('a straight silhouette is 0.8 of the radius a quarter of the way up', mid(false), 24, 0.05);
    t.ok('...and a smoothed one is not', Math.abs(mid(true) - 24) > 0.2, mid(true));
  });

  // ---------------------------------------------------------------- loop fabric
  // The shipped styles: spacing, how far a stitch stands out, stitch mode, alignment, wave.
  const STYLES = { tiedspikes: [4, 0, 'spike', 'stagger', 0], chainmail: [4, 0.5, 'dip', 'stagger', 0], fineknit: [2.2, 0.3, 'dip', 'stagger', 0], opennet: [10, 0.8, 'dip', 'stagger', 0],
    ribs: [5, 0.5, 'dip', 'column', 0], zigzag: [5, 0.6, 'dip', 'stagger', 1.2], scallops: [8, 1, 'dip', 'stagger', 0] };
  Smoke.group('loops', 'Loop fabric', 59, async t => {
    const w = t.w, caps = () => w.__previewLoopCaps();
    const FAB = Object.assign({}, PLAIN, { height: 60, pattern: 'loops', loop_per_turn: 0, loop_spacing_mm: 4, loop_align: 'stagger', loop_row: 2.5, loop_up: 3.5, loop_out: 0.5, loop_cuff: 3, loop_mode: 'dip', loop_wave_amp: 0, loop_waves: 12, loop_lean: 20 });
    const draw = patch => {
      const p = w.generatePreview(Object.assign({}, FAB, patch), { base_layers: 0, brim: 0, skirt: 0, loop_fabric: true }), pts = [];
      for (let i = 0; i < p.length; i += 3) pts.push([p[i], -p[i + 2], p[i + 1]]);
      return { pts, info: w.__loopFabricPreview };
    };
    t.eq('the Trident allows rows of 0.65 and loops of 0.95', [caps().row, caps().up], [0.65, 0.95]);
    const { pts, info } = draw({});
    t.ok('a loops design produces a fabric report, not site dots', !!info && w.__sitePreviewSites === null, J(info));
    t.eq('stitch count comes from the spacing, like _parse_loop_spec', info.stitches, Math.round(2 * Math.PI * 30 / 4));
    t.near('the draft clamps the row height to this printer, not the panel value', info.row_mm, 0.65, 1e-6);
    t.ok('the draft clamps the loop height to this printer, not the panel value', info.loop_mm > 0 && info.loop_mm <= 0.95 + 1e-9, info.loop_mm);
    const z = span(pts, p => p[2]);
    t.near("the fabric starts on the cuff's flat first ring (squish * layer height)", z[0], 0.225, 1e-3);
    t.near("the fabric reaches radius + loop_out at the stitch's widest point", span(pts, rad)[1], 30.5, 0.02);
    t.ok('the fabric tops out at the closing rim, inside the requested height', z[1] > 59 && z[1] < 61, z[1]);
    // About (60 - cuff) / 0.65 = 90 rows; at the 0.3 mm layer it would be 196.
    t.ok('rows are counted at the row pitch, not the layer height', near(info.rows, (60 - 0.225 - 0.9) / 0.65, 2), info.rows);
    const looks = new Set();
    for (const s in STYLES) {
      const [spacing, out, mode, align, wave] = STYLES[s];
      const d = draw({ loop_spacing_mm: spacing, loop_out: out, loop_mode: mode, loop_align: align, loop_wave_amp: wave });
      const mr = span(d.pts, rad)[1];
      t.near(s + ': the draft reaches radius + its own loop_out', mr, 30 + out, 0.02);
      t.eq(s + ": the draft uses the style's own stitch mode", d.info.mode, mode);
      t.ok(s + ': the draft draws a real fabric (>1000 segments)', d.pts.length / 2 > 1000, d.pts.length / 2);
      looks.add(J([d.info.stitches, mode, mr.toFixed(2), d.pts.length]));
    }
    t.eq('no two loop styles draw an identical fabric', looks.size, 7);
    const none = draw({ loop_spacing_mm: 0, loop_per_turn: 0 });
    t.ok('loops with no resolvable sites falls back to the ordinary wall draft', none.pts.length > 0 && none.info === null, J(none.info));

    // The styles through the panel, on three machines.
    t.set('d-pattern', 'loops');
    t.ok('loop-style assertions are running with the loops pattern selected', typeof t.body().loop_row === 'number', J(t.body().loop_row));
    const sel = t.$('d-loop-style');
    t.eq('the loop-style dropdown offers every shipped style', [...sel.options].map(o => o.value).filter(v => v !== 'custom').sort(), Object.keys(STYLES).sort());
    const resolve = key => {
      t.printer(key);
      const out = {};
      for (const s in STYLES) {
        t.set('d-loop-style', s);
        const b = t.body(), row = Math.max(0.5, b.loop_row);
        let h = Math.max(row + 0.3, b.loop_up);
        if (b.loop_mode !== 'spike') h = Math.min(h, caps().up);
        out[s] = { row: b.loop_row, up: b.loop_up, h: +h.toFixed(3), spacing: b.loop_spacing_mm, mode: b.loop_mode };
      }
      return out;
    };
    const LIMIT = { trident: [0.65, 0.95], creality_ender3: [0.7, 1], bambu_a1: [1.3, 1.6] }, got = {};
    for (const k of ['trident', 'creality_ender3', 'bambu_a1']) got[k] = resolve(k);
    for (const k of ['trident', 'creality_ender3']) {
      const v = Object.values(got[k]), rows = v.map(x => x.row), [row, up] = LIMIT[k];
      t.ok(k + ': no style exceeds the row ceiling', rows.every(x => x <= row + 1e-9), rows.join());
      t.ok(k + ': no style exceeds the loop ceiling', v.every(x => x.up <= up + 1e-9 && x.h <= up + 1e-9), v.map(x => x.h).join());
      t.ok(k + ': no style falls below the generator floor', rows.every(x => x >= 0.5 - 1e-9), rows.join());
      t.ok(k + ': loop styles resolve to more than one row height', new Set(rows.map(x => x.toFixed(3))).size >= 4, rows.join());
      t.ok(k + ': loop styles resolve to more than one loop height', new Set(v.map(x => x.h.toFixed(3))).size >= 4, v.map(x => x.h).join());
      t.eq(k + ': no two loop styles resolve to the same fabric', new Set(v.map(J)).size, 7);
      t.eq(k + ': the finest style (fineknit) keeps the smallest row', got[k].fineknit.row, Math.min(...rows));
      t.eq(k + ': the coarsest style (scallops) keeps the largest row', got[k].scallops.row, Math.max(...rows));
    }
    const styles = Object.keys(STYLES), A = got.bambu_a1, T = got.trident;
    t.ok('every style scales up on the roomier machine (or sits on the shared floor)', styles.every(s => A[s].row > T[s].row || T[s].row <= 0.5 + 1e-9), J([A, T]));
    t.ok('at least one style does scale up between the two machines', styles.some(s => A[s].row > T[s].row), 'none');
    t.ok('bambu_a1 still respects its own (support-bounded) ceiling', styles.every(s => A[s].row <= 1.3 + 1e-9 && A[s].up <= 1.6 + 1e-9), J(A));
    t.printer('trident');
    t.set('d-loop-style', 'chainmail');
    t.eq('the row input shows exactly what the request carries', +t.$('d-loop-row').value, t.body().loop_row);
    t.eq('the loop input shows exactly what the request carries', +t.$('d-loop-up').value, t.body().loop_up);
    t.ok('picking a scaled preset says so in the ceiling note', /scaled down to fit/.test(t.$('loop-zcap').textContent), t.$('loop-zcap').textContent);

    // Wave on top of the loop must fit under the ceiling: loop + 2 * wave.
    const fab = { loop_per_turn: 20, loop_mode: 'dip', loop_row: 0.6, loop_up: 0.9, loop_wave_amp: 2 };
    w.setPreviewLoopCaps(0.95, 0.65, false, 0.5);
    let lf = w.__resolveLoopFabric(fab, 30);
    t.ok('loop wave is clamped on a printer without a probe too', lf.loopH + 2 * lf.waveAmp <= 0.95 + 1e-9 && lf.zClamped === true, J(lf));
    w.setPreviewLoopCaps(10, 10, false, 0.5);
    lf = w.__resolveLoopFabric(fab, 30);
    t.ok('loop wave (must not fire): room to spare leaves it alone', lf.waveAmp === 2 && !lf.zClamped, J(lf));
    const top = n => span(draw({ nozzle: n, height: 12, loop_row: 0.6, loop_up: 0.9, loop_per_turn: 20 }).pts, p => p[2])[1];
    t.ok("the draft reads the nozzle menu's string as a number", top('0.6') === top(0.6) && top('0.6') !== top(0.4), [top('0.4'), top('0.6'), top(0.6)].join());
  });

  // ---------------------------------------------------------------- hybrid base
  Smoke.group('hybrid', 'Hybrid solid base', 11, async t => {
    const w = t.w;
    w.setPreviewAmpMax(4);
    // Base 3 mm = 10 layers of 0.3, wall to 12 mm, 1 mm waves and 2 mm rings above it.
    const tex = { pattern: 'hwave', pattern_amp: 2, pattern_bands: 40, pattern_fade_in: 0, z_waves: 5, amp_profile: [[0, 1], [1, 1]], hybrid_base_height: 3 };
    const swing = p => { const s = span(p, rad); return s[1] - s[0]; };
    let pts = wall(t, tex, { hybrid_base: true });
    t.ok('hybrid: the base is a plain outline, and the print ends at Height',
      swing(pts.filter(p => p[2] < 2.9)) < 0.01 && near(pts[pts.length - 1][2], 12, 0.35) && near(pts[0][2], 0.3, 0.001), swing(pts.filter(p => p[2] < 2.9)) + ', ' + pts[0][2] + '..' + pts[pts.length - 1][2]);
    // The wave may grow by 0.6 of a layer a turn: 0.18 mm.
    const seam = pts.slice(9 * PPT, 10 * PPT);
    t.ok('hybrid: the wave starts from zero at the seam', near(seam[0][2], 3, 0.001) && seam.every((q, k) => Math.abs(q[2] - (3 + k * 0.3 / PPT)) <= 0.18 * k / PPT + 0.001), J(seam[30]));
    t.ok('...and is there higher up', swing(pts.filter(p => p[2] > 8)) > 2, swing(pts.filter(p => p[2] > 8)));
    pts = wall(t, tex, NONE);
    t.ok('hybrid (must not fire): without a base the texture and wave start at the bed', swing(pts.filter(p => p[2] > 0 && p[2] < 2.9)) > 1, swing(pts.filter(p => p[2] < 2.9)));

    t.set('d-hybrid-height', 3); t.set('d-hybrid-walls', 4); t.set('d-hybrid-infill', 0.25); t.set('d-hybrid-pattern', 'gyroid');
    let b = t.body();
    t.eq('the request carries the base settings', [b.hybrid_base_height, b.hybrid_wall_count, b.hybrid_infill_density, b.hybrid_infill_pattern], [3, 4, 0.25, 'gyroid']);
    t.set('d-hybrid-walls', 99); t.set('d-hybrid-infill', 7);
    b = t.body();
    t.eq('walls stop at 8 and infill at 1', [b.hybrid_wall_count, b.hybrid_infill_density], [8, 1]);
    t.set('d-pattern', 'loops');
    await t.sleep(20);
    t.ok('under loop fabric the note says the base is not drawn', /does not draw the solid base/.test(t.$('hybrid-preview-note').textContent) && t.shown('hybrid-preview-note'), t.$('hybrid-preview-note').textContent);
    t.set('d-pattern', '');
    t.set('d-hybrid-height', 0);
    t.eq('height 0 sends no base', 'hybrid_base_height' in t.body(), false);

    const orca = await (await w.fetch('/api/orca_status')).json();
    const have = !!(orca.available || orca.ok || orca.found);
    t.eq('the panel warns exactly when OrcaSlicer is missing', !!await t.until(() => t.shown('hybrid-orca-hint') === !have, 3000), true);
    await t.load({ printer: 'trident', filament: 'pla', radius: 20, height: 12, hybrid_base_height: 3, z_waves: 0, amp_profile: [[0, 0], [1, 0]] });
    const msg = await t.generate();
    const names = ['with OrcaSlicer: base and wall are generated, wall from 3 mm up', 'without OrcaSlicer: Generate says so and gives no G-code'];
    const d = w.__lastData;
    if (have) {
      t.ok(names[0], !!d && near(d.meta.hybridSeamZ, 3, 0.31) && near(d.maxz, 12, 0.6), msg);
      t.skip(names[1], 'OrcaSlicer is installed here');
    } else {
      t.skip(names[0], 'OrcaSlicer is not installed here');
      t.ok(names[1], /orca/i.test(msg) && t.$('gen-status').classList.contains('err') && !d, msg);
    }
  });

  // ---------------------------------------------------------------- point edits
  Smoke.group('points', 'Point edit modifiers', 27, async t => {
    const w = t.w, r = (patch, spec) => span(points(t, patch, spec), rad);
    const push = { point_radial_push_enable: true, point_radial_push_amp: 5, point_radial_push_strength: 1 };
    t.near('(must not fire) point edits are still drawn without a base', r(push)[1], 35, 0.05);
    t.near('push strength 0.5 halves it', r(Object.assign({}, push, { point_radial_push_strength: 0.5 }))[1], 32.5, 0.05);
    t.near('a negative push goes in', r(Object.assign({}, push, { point_radial_push_amp: -3 }))[0], 27, 0.05);
    const contour = w.getMeshTopContour;
    w.getMeshTopContour = () => ({ achievedBaseHeightMm: 3, ring: null });
    t.ok('no point edits drawn over a planar base', near(r(push, { mesh_base_active: true })[1], 30, 0.01) && near(r(push, { hybrid_base: true })[1], 30, 0.01), J(r(push, { hybrid_base: true })));
    w.getMeshTopContour = contour;
    const kept = wall(t, Object.assign({ point_protection_enable: true, point_protection_bottom: 0.4, point_protection_top: 0, point_protection_falloff: 0.05 }, push));
    const low = span(kept.filter(p => p[2] < 0.3 * 12), rad), high = span(kept.filter(p => p[2] > 0.5 * 12), rad);
    t.ok('protecting the bottom 40% leaves it at radius 30 and pushes the rest', near(low[1], 30, 0.05) && near(high[0], 35, 0.05), J([low, high]));
    const masked = r(Object.assign({ point_mask_enable: true, point_mask_channel: 'stripes_v', point_mask_scale_u: 8, point_mask_scale_v: 6 }, push));
    t.ok('a stripe mask pushes some of the wall and not the rest', near(masked[0], 30, 0.1) && masked[1] > 33, J(masked));
    const grid = Array.from({ length: 3 }, () => Array(6).fill(0));
    grid[1][0] = 4;                               // middle height, bed angle 0
    const ffd = wall(t, { point_ffd_enable: true, point_ffd_grid: grid, point_ffd_strength: 1 });
    const side = (lo, hi) => span(ffd.filter(p => { const a = Math.atan2(p[1], p[0]) * 180 / Math.PI; return a > lo && a < hi && p[2] > 4 && p[2] < 8; }), rad)[1];
    t.ok('one FFD cell bulges its own side of the wall only', side(-20, 20) > 31 && side(-20, 20) <= 34.01 && side(170, 180) < 30.05, side(-20, 20) + ' / ' + side(170, 180));

    // The same functions on a bare ramp: 5 turns, 0.3 mm a turn.
    const ramp = () => {
      const a = new w.Float32Array(5 * PPT * 3);
      for (let i = 0; i < 5 * PPT; i++) { const th = 2 * Math.PI * (i % PPT) / PPT; a[i * 3] = 30 * Math.cos(th); a[i * 3 + 1] = 1 + i * 0.3 / PPT; a[i * 3 + 2] = -30 * Math.sin(th); }
      return a;
    };
    const dz = a => { const b = ramp(); let m = 0; for (let i = 1; i < a.length; i += 3) m = Math.max(m, Math.abs(a[i] - b[i])); return m; };
    const lift = [0, 1].map(() => [0, 1, 2].map(() => [0, 0, 3]));      // every cell 3 mm up
    const lifted = cap => { w.setPreviewAmpMax(cap); const a = ramp(); w.applyPointEditsPreview({ point_ffd_enable: true, point_ffd_grid: [[0, 0, 0], [0, 0, 0]], point_ffd_strength: 1 }, a, 5 * PPT, PPT, { ffdCage: lift }); return dz(a); };
    t.near("FFD Z is capped at the printer's z_amp_max", lifted(0.95), 0.95, 0.001);
    t.near('FFD Z (must not fire): inside the cap it is not changed', lifted(4), 3, 0.001);
    const smoothed = closed => { const a = ramp(); w.applyPointEditsPreview({ point_smooth_enable: true, point_smooth_iterations: 1 }, a, 5 * PPT, PPT, { closedRings: closed }); return dz(a); };
    t.ok('Smooth on a spiral averages path neighbours (an even ramp stays put)', smoothed(false) < 0.001, smoothed(false));
    t.ok('Smooth (must not fire): a contour stack still wraps within its ring', smoothed(true) > 0.05, smoothed(true));

    // The window.
    t.click('point-edit-btn');
    const tabs = [...t.d.querySelectorAll('.pe-rail-item')], opened = tabs.map(b => { b.click(); return [...t.d.querySelectorAll('.pe-panel')].filter(t.onScreen).map(p => p.dataset.pePanel).join(); });
    t.eq('each tab shows its own page', opened, tabs.map(b => b.dataset.peTab));
    const none = () => ['point_mask', 'point_protection', 'point_ffd', 'point_smooth', 'point_radial_push'].filter(k => k in t.body());
    t.eq('nothing is sent while nothing is switched on', none(), []);
    t.ok('...and the button dot is off', !t.$('pe-active-dot').classList.contains('active'), 'on');
    await t.drawn(() => { t.tick('pe-push-enable', true); t.set('pe-push-amp', 2.5); });
    t.eq('Radial push is sent as typed', t.body().point_radial_push, { amp_mm: 2.5, strength: 1 });
    t.ok('...and the dot is on', t.$('pe-active-dot').classList.contains('active'), 'off');
    t.tick('pe-prot-enable', true); t.set('pe-prot-bottom', 0.25);
    t.eq('Protection is sent', [t.body().point_protection.protect_bottom, t.body().point_protection.protect_top], [0.25, 0]);
    t.tick('pe-mask-enable', true); t.set('pe-mask-channel', 'rings'); t.set('pe-mask-scaleu', 5);
    t.eq('Mask is sent', [t.body().point_mask.channel, t.body().point_mask.scale_u, t.body().point_mask.invert], ['rings', 5, false]);
    t.tick('pe-smooth-enable', true); t.set('pe-smooth-iter', 3);
    t.eq('Smooth is sent', t.body().point_smooth.iterations, 3);
    t.tick('pe-ffd-enable', true);
    const cells = () => [...t.d.querySelectorAll('#pe-ffd-grid input')];
    t.eq('the FFD grid is 3 rows of 6', cells().length, 18);
    t.eq('an all-zero grid is not sent', 'point_ffd' in t.body(), false);
    const first = cells()[0];                     // top row, bed angle 0
    first.value = '9'; t.fire(first, 'input'); t.fire(first, 'change');
    t.ok('a cell stops at 4 mm and goes to the top row', t.stored().point_ffd_grid[2][0] === 4 && 'point_ffd' in t.body(), J(t.stored().point_ffd_grid));
    t.click('pe-ffd-reset');
    t.eq('Reset grid empties it', cells().every(c => +c.value === 0) && !('point_ffd' in t.body()), true);
    t.click('pe-reset-all');
    t.eq('Reset all sends nothing again', none(), []);
    t.ok('...and unticks every box', ['pe-mask-enable', 'pe-prot-enable', 'pe-ffd-enable', 'pe-smooth-enable', 'pe-push-enable'].every(id => !t.$(id).checked), 'ticked');
    t.key('Escape', t.d);
    t.ok('Escape closes the window', !t.shown('point-edit-modal'), 'open');
    t.set('d-pattern', 'loops');
    t.ok('in loop fabric the panel says point edits do not apply', t.shown('pe-scope-note'), 'hidden');
  });

  // ---------------------------------------------------------------- STL
  Smoke.group('stl', 'STL upload', 30, async t => {
    const w = t.w, text = id => t.$(id).textContent;
    const box = Smoke.boxStl(20, 30, 10);
    const sent = () => { const b = t.body(); return b.mesh_id || b.mesh_base_id || null; };
    const give = (bytes, name) => t.give('load-design-file', name || 'box.stl', bytes);

    // For real, through the server.
    give(box);
    await t.need('the mesh to be accepted', () => t.shown('mesh-info'));
    t.eq('the panel shows the box: 20 x 30 x 10 mm, 12 triangles', [text('mesh-size'), text('mesh-height'), text('mesh-tris'), text('mesh-name')], ['20.0 x 30.0', '10.0', '12', 'box.stl']);
    t.ok('it starts as a solid base', t.$('mesh-mode-planar').checked && !!t.body().mesh_base_id && !t.body().mesh_id && t.shown('planar-panel'), J([t.body().mesh_base_id, t.body().mesh_id]));
    // Its outline at the top: a ray at 0 deg meets x = 10, at 90 deg y = 15.
    const top = w.getMeshTopContour(0.3, PPT);
    t.near('its height is measured from the file', top.achievedBaseHeightMm, 10, 1e-3);
    t.ok('its outline is the box, centred', near(top.ring[0][0], 10, 1e-3) && near(top.ring[30][1], 15, 1e-3) && near(top.ring[60][0], -10, 1e-3), J([top.ring[0], top.ring[30]]));
    t.set('mesh-scale', 2);
    t.near('scale 2 doubles it', w.getMeshTopContour(0.3, PPT).achievedBaseHeightMm, 20, 1e-3);
    t.eq('...and is sent', J(t.body()).includes('_scale":2'), true);
    t.set('mesh-scale', 99);
    t.eq('scale stops at 10', t.$('mesh-scale').value, '10');
    t.set('mesh-scale', 1);
    t.click('mesh-mode-texture');
    t.ok('the zone scope note appears on switching to Wrap around', t.shown('zo-scope-note'), 'hidden');
    t.ok('Wrap around sends the mesh as the wall', !!t.body().mesh_id && !t.body().mesh_base_id && !t.shown('planar-panel'), J([t.body().mesh_base_id, t.body().mesh_id]));
    if (t.$('mesh-mode-planar').disabled) t.skip('(must not fire) and goes away on switching back', 'solid base is not available here (no OrcaSlicer)');
    else { t.click('mesh-mode-planar'); t.ok('(must not fire) and goes away on switching back', !t.shown('zo-scope-note'), 'shown'); t.click('mesh-mode-texture'); }
    t.set('d-waves', 0);
    t.set('d-height', 25);                       // the server stretches the mesh to the Height field
    const msg = await t.generate(), d = w.__lastData;
    t.ok('Wrap around prints a 20 x 30 wall as high as the Height field, 25 mm', !!d && near(d.maxx - d.minx, 20, 0.6) && near(d.maxy - d.miny, 30, 0.6) && near(d.maxz, 25, 0.7), msg + ' ' + (d && [d.maxx - d.minx, d.maxy - d.miny, d.maxz]));
    w.setAppMode('design');
    w.__clearMeshEverywhere(false);
    t.ok('clearMeshEverywhere hides the mesh-info panel', !t.shown('mesh-info'), 'shown');
    t.eq('...and nothing of the mesh is sent', sent(), null);

    // Files the server must refuse.
    const status = () => text('stl-status');
    give(new Uint8Array([1, 2, 3]).buffer, 'short.stl');
    await t.need('an answer', () => /failed/i.test(status()));
    t.ok('a file that is not an STL is refused with a reason', !t.shown('mesh-info') && sent() === null && status().length > 15, status());
    const nan = box.slice(0); new DataView(nan).setFloat32(84 + 12, NaN, true);
    t.$('stl-status').textContent = '';
    give(nan, 'nan.stl');
    await t.need('an answer', () => /failed/i.test(status()));
    t.ok('an STL with a NaN in it is refused', !t.shown('mesh-info') && sent() === null, status());
    const huge = new w.File([box], 'huge.stl'), input = t.$('load-design-file');
    Object.defineProperty(huge, 'size', { value: 50 * 1024 * 1024 + 1 });
    Object.defineProperty(input, 'files', { value: [huge], configurable: true });
    t.fire(input, 'change');
    delete input.files;
    t.ok('more than 50 MB is refused before sending', t.alerts.splice(0).join().includes('50 MB') && !t.shown('mesh-info'), 'no message');
    give(box, 'again.stl');
    await t.need('the good file', () => t.shown('mesh-info'));
    t.eq('a good file after a refused one is accepted', text('mesh-name'), 'again.stl');
    t.click('mesh-clear');
    t.eq('Clear mesh takes it out', [t.shown('mesh-info'), sent()], [false, null]);

    // Races, with a stand-in for the server.
    let release = [], hold = false, expire = false, gens = [], id = 0;
    const up = name => t.json({ mesh_id: name, triangles: 12, height: 10, vase_check: null, bounds: { min: [0, 0, 0], max: [20, 30, 10] } });
    t.onFetch((u, o) => {
      if (/upload_mesh/.test(u)) { const name = 'mesh' + (++id); return hold ? new Promise(go => release.push(() => go(up(name)))) : up(name); }
      if (/api\/generate/.test(u)) {
        gens.push(JSON.parse(o.body));
        const error = expire ? 'mesh_id not found' : 'stopped by dev_smoke';
        expire = false;
        return t.json(J({ type: 'error', error }) + '\n');
      }
      return undefined;
    });
    hold = true; give(box);
    await t.need('the upload', () => release.length === 1);
    w.__clearMeshEverywhere(false);
    release.shift()(); await t.sleep(200);
    t.ok('a mesh cleared during its upload is not adopted', sent() === null && !t.shown('mesh-info') && !t.shown('stl-status'), sent() + ' / ' + status());
    give(box); await t.need('upload one', () => release.length === 1);
    give(box); await t.need('upload two', () => release.length === 2);
    release[1](); await t.need('the second mesh', () => sent() !== null);
    const second = sent();
    release[0](); await t.sleep(200);
    t.eq('an older upload answering late does not replace the newer one', sent(), second);
    w.__clearMeshEverywhere(false);
    release = []; hold = false;
    give(box);
    t.ok('(must not fire) an upload left alone is adopted', !!await t.until(() => sent() !== null, 3000), sent());
    t.click('mesh-mode-texture');
    const old = t.body().mesh_id;
    gens = []; expire = true;
    t.click('gen-btn');
    await t.until(() => gens.length === 2 && !t.$('gen-btn').disabled, 4000);
    t.ok('(must not fire) an expired mesh is re-sent and generated once more', gens.length === 2 && gens[0].mesh_id === old && gens[1].mesh_id === 'mesh' + id && gens[1].mesh_id !== old, J(gens.map(g => g.mesh_id)));
    t.eq('...and the second refusal is shown, not tried again', text('gen-status'), 'stopped by dev_smoke');
    gens = []; expire = true; hold = true; release = [];
    t.click('gen-btn');
    await t.need('the re-send', () => release.length === 1);
    w.__clearMeshEverywhere(false);
    release.shift()(); await t.sleep(300);
    t.ok('a mesh cleared during the expired-mesh re-send is neither sent nor restored', gens.length === 1 && sent() === null, gens.length + ' requests, mesh ' + sent());
    t.ok('...and Generate can be pressed again', !t.$('gen-btn').disabled, 'disabled');

    // What the server says about the shape is shown.
    const say = async chk => {
      t.onFetch(u => /upload_mesh/.test(u) ? t.json({ mesh_id: 'x', triangles: 1, height: 10, vase_check: chk, bounds: { min: [0, 0, 0], max: [20, 30, 10] } }) : undefined);
      t.$('mesh-name').textContent = ''; give(box); await t.need('the mesh', () => text('mesh-name') === 'box.stl');
      return [t.shown('mesh-check'), t.$('mesh-check').className, text('mesh-check-title')];
    };
    let s = await say({ compatible: false, notes: ['two islands'], discarded_area_pct: 12, worst_height_mm: 3 });
    t.ok('a shape that cannot be a vase says so, with the lost area', s[0] && /bad/.test(s[1]) && /two islands/.test(text('mesh-check-notes')) && /12%/.test(text('mesh-check-notes')), J(s));
    s = await say({ compatible: true, notes: ['thin'] });
    t.ok('a caveat is a warning, not an error', s[0] && /warn/.test(s[1]), J(s));
    s = await say({ compatible: true, notes: [] });
    t.eq('a clean shape has no message', s[0], false);
    t.click('mesh-clear');
    t.onFetch(null);
    t.eq('after all that the default design is still sent whole', [t.body().shape, t.body().radius, sent()], ['circle', 32, null]);
    t.click('undo-btn');
    t.eq('undo never brings a cleared mesh back', sent(), null);
  });
})();
