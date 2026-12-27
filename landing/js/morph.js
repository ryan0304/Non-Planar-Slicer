/* ==========================================================================
   morph.js -- S3 explainer figure: flat, stair-stepped layers relaxing into
   a continuous non-planar wave. Scroll-scrubbed against the explainer
   section's position in the viewport.

   Technique: two point arrays of EQUAL length are built once -- one for the
   stair-stepped state (A), one for the smooth continuous state (B) -- and
   every scroll tick just lerps point-by-point between them and rewrites the
   path "d" strings. No SVG path-interpolation library needed.

   prefers-reduced-motion: reduce freezes the figure at the fully-continuous
   end state (the informative one) with no scroll-scrub and no oscillation.
   ========================================================================== */
(function () {
  'use strict';

  var svg = document.getElementById('morph-figure');
  if (!svg) return;
  /* Scrub against the figure's own wrapper, not the whole (much taller)
     section -- otherwise the section's copy and screenshot push the scroll
     range past "done" before the figure itself is even on screen. */
  var section = svg.closest('.morph-wrap') || document.getElementById('explainer');
  var labelA = document.getElementById('morph-label-a');
  var labelB = document.getElementById('morph-label-b');

  var reduceMQ = window.matchMedia('(prefers-reduced-motion: reduce)');

  var SVG_NS = 'http://www.w3.org/2000/svg';
  function el(tag, attrs) {
    var e = document.createElementNS(SVG_NS, tag);
    for (var k in attrs) { e.setAttribute(k, attrs[k]); }
    return e;
  }

  function readColor(name, fallback) {
    var v = getComputedStyle(document.documentElement).getPropertyValue(name);
    v = (v || '').trim();
    return v || fallback;
  }
  var COL_MUTED = readColor('--ink-muted', '#AC9793');
  var COL_ACCENT = readColor('--accent', '#DD0200');
  var COL_LINE = readColor('--line', '#55302A');

  function hexToRgb(hex) {
    hex = hex.replace('#', '');
    if (hex.length === 3) { hex = hex[0] + hex[0] + hex[1] + hex[1] + hex[2] + hex[2]; }
    var num = parseInt(hex, 16);
    return { r: (num >> 16) & 255, g: (num >> 8) & 255, b: num & 255 };
  }
  var RGB_MUTED = hexToRgb(COL_MUTED);
  var RGB_ACCENT = hexToRgb(COL_ACCENT);
  function lerp(a, b, t) { return a + (b - a) * t; }
  function mixRgb(a, b, t) {
    return 'rgb(' + Math.round(lerp(a.r, b.r, t)) + ',' + Math.round(lerp(a.g, b.g, t)) + ',' + Math.round(lerp(a.b, b.b, t)) + ')';
  }

  /* ---------------------------------------------------------------------
     Geometry, fixed in the SVG's own viewBox units (0 0 400 320).
     --------------------------------------------------------------------- */
  var VB_W = 400, VB_H = 320;
  var AXIS_X = 66;
  var Y_TOP = 34, Y_BOTTOM = 286;
  var MAX_R = 250;
  var N = 8; /* number of layers */

  function silhouetteR(yFrac) {
    /* Waisted profile: flared top and bottom, narrow middle -- gives a
       visibly staggered stairstep when quantised into N flat bands. */
    return MAX_R * (0.30 + 0.70 * Math.sin(Math.PI * yFrac));
  }

  var layerY = [];
  var layerR = [];
  for (var i = 0; i < N; i++) {
    var yFrac = i / (N - 1);
    layerY.push(Y_TOP + yFrac * (Y_BOTTOM - Y_TOP));
    layerR.push(silhouetteR(yFrac));
  }

  /* Outline: state A is a literal staircase through the N layer corners
     (tread, riser, tread, riser...). State B samples the same continuous
     silhouette at the same point count, so the two arrays line up 1:1. */
  var OUTLINE_COUNT = 2 * N - 1;
  var outlineA = [];
  var outlineB = [];
  for (var i2 = 0; i2 < N; i2++) {
    outlineA.push({ x: AXIS_X + layerR[i2], y: layerY[i2] });
    if (i2 < N - 1) {
      outlineA.push({ x: AXIS_X + layerR[i2], y: layerY[i2 + 1] });
    }
  }
  for (var k = 0; k < OUTLINE_COUNT; k++) {
    var yf = k / (OUTLINE_COUNT - 1);
    var y = Y_TOP + yf * (Y_BOTTOM - Y_TOP);
    outlineB.push({ x: AXIS_X + silhouetteR(yf), y: y });
  }

  /* Per-layer lines: same x-extent in both states, but state B adds a
     gentle continuous ripple in Y (the "Z now moves" idea). */
  var LAYER_SAMPLES = 14;
  var WAVE_AMP = 5.5;
  var WAVE_FREQ = 0.045;

  function buildLayerPoints(progress) {
    var lines = [];
    for (var li = 0; li < N; li++) {
      var pts = [];
      var y0 = layerY[li];
      var r = layerR[li];
      for (var s = 0; s < LAYER_SAMPLES; s++) {
        var frac = s / (LAYER_SAMPLES - 1);
        var x = AXIS_X + frac * r;
        var waveY = y0 + WAVE_AMP * Math.sin(WAVE_FREQ * (x - AXIS_X) * 6.283 / 40 + li * 0.85);
        var y = lerp(y0, waveY, progress);
        pts.push({ x: x, y: y });
      }
      lines.push(pts);
    }
    return lines;
  }

  function pointsToPath(pts) {
    var d = '';
    for (var i = 0; i < pts.length; i++) {
      d += (i === 0 ? 'M ' : 'L ') + pts[i].x.toFixed(2) + ',' + pts[i].y.toFixed(2) + ' ';
    }
    return d;
  }

  /* ---------------------------------------------------------------------
     Build the static SVG scaffold once.
     --------------------------------------------------------------------- */
  svg.setAttribute('viewBox', '0 0 ' + VB_W + ' ' + VB_H);

  var axisLine = el('line', {
    x1: AXIS_X - 34, y1: Y_TOP - 10, x2: AXIS_X - 34, y2: Y_BOTTOM + 10,
    stroke: COL_LINE, 'stroke-width': 1
  });
  var axisTickTop = el('line', { x1: AXIS_X - 40, y1: Y_TOP - 10, x2: AXIS_X - 28, y2: Y_TOP - 10, stroke: COL_LINE, 'stroke-width': 1 });
  var axisTickBottom = el('line', { x1: AXIS_X - 40, y1: Y_BOTTOM + 10, x2: AXIS_X - 28, y2: Y_BOTTOM + 10, stroke: COL_LINE, 'stroke-width': 1 });
  var axisLabel = el('text', {
    x: AXIS_X - 34, y: Y_TOP - 18, 'text-anchor': 'middle',
    'font-family': 'JetBrains Mono, ui-monospace, monospace', 'font-size': '11',
    fill: COL_MUTED
  });
  axisLabel.textContent = 'Z';

  var axisDot = el('circle', { cx: AXIS_X - 34, cy: (Y_TOP + Y_BOTTOM) / 2, r: 3.4, fill: COL_ACCENT });

  var layerGroup = el('g', {});
  var layerPaths = [];
  for (var lg = 0; lg < N; lg++) {
    var lp = el('path', {
      fill: 'none',
      stroke: COL_MUTED,
      'stroke-width': 1.6,
      'stroke-linecap': 'round',
      opacity: '0.55'
    });
    layerPaths.push(lp);
    layerGroup.appendChild(lp);
  }

  var outlinePath = el('path', {
    fill: 'none',
    stroke: COL_MUTED,
    'stroke-width': 2.4,
    'stroke-linecap': 'round',
    'stroke-linejoin': 'round'
  });

  svg.appendChild(axisLine);
  svg.appendChild(axisTickTop);
  svg.appendChild(axisTickBottom);
  svg.appendChild(axisLabel);
  svg.appendChild(layerGroup);
  svg.appendChild(outlinePath);
  svg.appendChild(axisDot);

  /* ---------------------------------------------------------------------
     Render at a given progress in [0, 1].
     --------------------------------------------------------------------- */
  function render(progress, dotOffset) {
    var lines = buildLayerPoints(progress);
    for (var i = 0; i < N; i++) {
      layerPaths[i].setAttribute('d', pointsToPath(lines[i]));
    }

    var outlinePts = [];
    for (var k2 = 0; k2 < OUTLINE_COUNT; k2++) {
      outlinePts.push({
        x: lerp(outlineA[k2].x, outlineB[k2].x, progress),
        y: lerp(outlineA[k2].y, outlineB[k2].y, progress)
      });
    }
    outlinePath.setAttribute('d', pointsToPath(outlinePts));
    outlinePath.setAttribute('stroke', mixRgb(RGB_MUTED, RGB_ACCENT, progress));

    var centerY = (Y_TOP + Y_BOTTOM) / 2;
    axisDot.setAttribute('cy', String(centerY + (dotOffset || 0) * progress));

    /* State is signalled by COLOUR, not by fading out. The old opacity ramp
       bottomed at 0.15, which put a 12px label at roughly 1.5:1 against
       --surface -- unreadable, and permanently so once the reader scrolled
       past. Every value below clears 4.5:1 on --surface. */
    if (labelA) labelA.style.color = progress > 0.5 ? 'var(--ink-muted)' : 'var(--ink)';
    if (labelB) labelB.style.color = progress > 0.5 ? 'var(--accent-text)' : 'var(--ink-muted)';
  }

  /* ---------------------------------------------------------------------
     Scroll-scrub, or a frozen end-state under reduced motion.
     --------------------------------------------------------------------- */
  function computeScrollProgress() {
    if (!section) return 1;
    var rect = section.getBoundingClientRect();
    var vh = window.innerHeight || document.documentElement.clientHeight;
    var start = vh * 0.88;
    var end = vh * 0.22;
    var raw = (start - rect.top) / (start - end);
    return Math.min(1, Math.max(0, raw));
  }

  var ticking = false;
  var currentProgress = 0;

  function onScrollOrResize() {
    if (ticking) return;
    ticking = true;
    requestAnimationFrame(function () {
      currentProgress = computeScrollProgress();
      render(currentProgress, 0);
      ticking = false;
    });
  }

  if (reduceMQ.matches) {
    render(1, 0);
  } else {
    window.addEventListener('scroll', onScrollOrResize, { passive: true });
    window.addEventListener('resize', onScrollOrResize);
    onScrollOrResize();

    /* Small continuous oscillation of the Z dot once the figure is mostly in
       the continuous-Z state -- the only piece of the figure on a clock rather
       than scroll position. Same battery discipline as hero.js: capped at 30fps
       and stopped outright whenever the figure is off screen. It used to
       re-schedule itself unconditionally from page load, so it ran a 60fps loop
       for the whole session including on phones. */
    var oscStart = null;
    var oscRaf = null;
    var oscVisible = true;
    var oscLast = 0;
    var OSC_FRAME_MS = 1000 / 30;
    var oscCenterY = (Y_TOP + Y_BOTTOM) / 2;

    function oscTick(now) {
      if (reduceMQ.matches || !oscVisible) { oscRaf = null; return; }
      oscRaf = requestAnimationFrame(oscTick);
      if (now - oscLast < OSC_FRAME_MS) return;
      oscLast = now;
      if (oscStart === null) oscStart = now;
      var t = (now - oscStart) / 1000;
      if (currentProgress > 0.05) {
        var offset = 26 * currentProgress * Math.sin(t * 1.6);
        axisDot.setAttribute('cy', String(oscCenterY + offset));
      }
    }
    function startOsc() { if (oscRaf === null) oscRaf = requestAnimationFrame(oscTick); }
    function stopOsc() { if (oscRaf !== null) { cancelAnimationFrame(oscRaf); oscRaf = null; } }

    if ('IntersectionObserver' in window && section) {
      new IntersectionObserver(function (entries) {
        oscVisible = entries[0].isIntersecting;
        if (oscVisible) startOsc(); else stopOsc();
      }, { threshold: 0 }).observe(section);
    }
    startOsc();
  }

  reduceMQ.addEventListener ? reduceMQ.addEventListener('change', function () {
    if (reduceMQ.matches) {
      window.removeEventListener('scroll', onScrollOrResize);
      render(1, 0);
    }
  }) : (reduceMQ.addListener && reduceMQ.addListener(function () {
    if (reduceMQ.matches) {
      window.removeEventListener('scroll', onScrollOrResize);
      render(1, 0);
    }
  }));
}());
