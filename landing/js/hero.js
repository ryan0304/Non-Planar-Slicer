/* ==========================================================================
   hero.js -- the hero canvas: a non-planar vase toolpath drawing itself.

   Geometry (matches the app's own preview maths):
     r(t) = base(t) * (1 + amp * sin(waves * theta))
     z(t) = t * height + zamp * sin(zwaves * theta)

   2D canvas, capped at 30fps via a frame-time accumulator, paused via
   IntersectionObserver when scrolled out of view, drag-to-orbit with
   decaying momentum. Under 640px or prefers-reduced-motion: reduce, draws
   one static completed frame and never starts the RAF loop; dragging stays
   available on desktop-width reduced-motion (user-initiated, not the kind
   of motion that setting governs) but is not wired up on narrow/touch
   viewports where a captured pointer would fight page scroll.
   ========================================================================== */
(function () {
  'use strict';

  var canvas = document.getElementById('hero-canvas');
  if (!canvas || !canvas.getContext) return;
  var ctx = canvas.getContext('2d');
  if (!ctx) return;

  var heroSection = canvas.closest('section') || canvas.parentElement;

  var reduceMQ = window.matchMedia('(prefers-reduced-motion: reduce)');
  var mobileMQ = window.matchMedia('(max-width: 639px)');

  function readColor(name, fallback) {
    var v = getComputedStyle(document.documentElement).getPropertyValue(name);
    v = (v || '').trim();
    return v || fallback;
  }
  var COL_MUTED = readColor('--ink-muted', '#AC9793');
  var COL_ACCENT = readColor('--accent', '#DD0200');

  function hexToRgb(hex) {
    hex = hex.replace('#', '');
    if (hex.length === 3) {
      hex = hex[0] + hex[0] + hex[1] + hex[1] + hex[2] + hex[2];
    }
    var num = parseInt(hex, 16);
    return { r: (num >> 16) & 255, g: (num >> 8) & 255, b: num & 255 };
  }
  var RGB_MUTED = hexToRgb(COL_MUTED);
  var RGB_ACCENT = hexToRgb(COL_ACCENT);

  function lerp(a, b, t) { return a + (b - a) * t; }
  function mixRgb(a, b, t) {
    return {
      r: Math.round(lerp(a.r, b.r, t)),
      g: Math.round(lerp(a.g, b.g, t)),
      b: Math.round(lerp(a.b, b.b, t))
    };
  }
  function rgba(c, a) { return 'rgba(' + c.r + ',' + c.g + ',' + c.b + ',' + a + ')'; }

  /* ---------------------------------------------------------------------
     Geometry: build the helix once in model space.
     --------------------------------------------------------------------- */
  var TURNS = 6.5;
  var POINT_COUNT = 620;
  var MODEL_HEIGHT = 190;
  var R_MAX = 78;

  function silhouette(t) {
    /* Vase-like profile: flared base, waisted middle, flared rim. */
    return R_MAX * (0.58
      + 0.24 * Math.sin(Math.PI * t)
      + 0.11 * Math.sin(Math.PI * t * 3 + 0.6));
  }

  /* waveAmp drives Z -- the axis that actually moves in a non-planar toolpath.
     The radial ripple (0.045, fixed) stays as surface texture; it is not what
     "wave" means here. (This was once wired to a hero slider; the slider was
     removed and the constant stayed.) */
  var waveAmp = 20;

  function buildPath(amp) {
    var pts = [];
    for (var i = 0; i <= POINT_COUNT; i++) {
      var t = i / POINT_COUNT;
      var theta = t * TURNS * Math.PI * 2;
      var base = silhouette(t);
      var r = base * (1 + 0.045 * Math.sin(8 * theta));
      var z = t * MODEL_HEIGHT + amp * Math.sin(3 * theta) - MODEL_HEIGHT / 2;
      pts.push({
        x: r * Math.cos(theta),
        y: r * Math.sin(theta),
        z: z
      });
    }
    return pts;
  }

  var PATH = buildPath(waveAmp);

  /* ---------------------------------------------------------------------
     Camera: rotation about the vertical axis, a slight tilt, iso-ish flatten.
     --------------------------------------------------------------------- */
  var IDLE_ANGULAR_SPEED = 0.06; /* rad/s, per spec */
  var BASE_TILT = 0.62;

  var rotation = 0.7;
  var angularVelocity = IDLE_ANGULAR_SPEED;
  var tilt = BASE_TILT;
  var tiltVelocity = 0;

  function project(p, rotY, tiltAngle, scale, cx, cy) {
    var cosR = Math.cos(rotY), sinR = Math.sin(rotY);
    var rx = p.x * cosR - p.y * sinR;
    var ry = p.x * sinR + p.y * cosR;

    var cosT = Math.cos(tiltAngle), sinT = Math.sin(tiltAngle);
    var ry2 = ry * cosT - p.z * sinT;
    var rz2 = ry * sinT + p.z * cosT;

    var sx = rx * scale;
    var sy = (rz2 * 0.92 - ry2 * 0.32) * scale;

    return { x: cx + sx, y: cy - sy };
  }

  /* ---------------------------------------------------------------------
     Sizing
     --------------------------------------------------------------------- */
  var dpr = 1, cw = 0, ch = 0;

  function resize() {
    /* Re-read the ratio each time rather than once at load: browser zoom and a
       drag to a different-density monitor both change it. */
    dpr = Math.max(1, Math.min(2, window.devicePixelRatio || 1));
    var rect = canvas.getBoundingClientRect();
    cw = Math.max(1, rect.width);
    ch = Math.max(1, rect.height);
    canvas.width = Math.round(cw * dpr);
    canvas.height = Math.round(ch * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    placement = window.innerWidth < NARROW_BELOW ? fitBesideText(rect) : null;
    canvas.style.opacity = placement && placement.faint ? String(FAINT_OPACITY) : '';
  }

  /* ---------------------------------------------------------------------
     Narrow layout. Below NARROW_BELOW the fixed composition in drawFrame
     runs through the headline and body copy, so instead the form is fitted
     into the largest rectangle of the first screen that holds no text.
     --------------------------------------------------------------------- */
  var NARROW_BELOW = 1280;   /* 1280 and up keep the composition below */
  var GAP = 12;              /* px between the drawing and any text */
  var MIN_DRAWING_PX = 80;   /* smaller than this is not worth showing */
  var FAINT_OPACITY = 0.12;  /* text stays above 4.5:1 over a line this faint */
  var placement = null;

  /* Screen-space extent of the whole path, at scale 1, over every rotation. */
  var EXTENT = (function () {
    var e = { x0: 0, x1: 0, y0: 0, y1: 0 };
    for (var r = 0; r < 36; r++) {
      for (var i = 0; i < PATH.length; i++) {
        var p = project(PATH[i], r * Math.PI / 18, BASE_TILT, 1, 0, 0);
        e.x0 = Math.min(e.x0, p.x); e.x1 = Math.max(e.x1, p.x);
        e.y0 = Math.min(e.y0, p.y); e.y1 = Math.max(e.y1, p.y);
      }
    }
    return e;
  }());

  function textBoxes(canvasRect) {
    var els = heroSection.querySelectorAll(
      '.pill, h1, .hero-sub, .hero-ctas a, .stat-chips li');
    var boxes = [];
    for (var i = 0; i < els.length; i++) {
      var range = document.createRange();
      range.selectNodeContents(els[i]);
      /* Buttons and the pill have borders wider than their text. */
      var rects = els[i].matches('a, .pill')
        ? [els[i].getBoundingClientRect()] : range.getClientRects();
      for (var k = 0; k < rects.length; k++) {
        boxes.push({
          right: rects[k].right - canvasRect.left,
          top: rects[k].top - canvasRect.top,
          bottom: rects[k].bottom - canvasRect.top
        });
      }
    }
    return boxes;
  }

  function fitBesideText(canvasRect) {
    var boxes = textBoxes(canvasRect);
    /* Only the part of the hero that is on screen before any scrolling. */
    var fold = Math.min(ch, window.innerHeight - (canvasRect.top + window.scrollY));
    var w = EXTENT.x1 - EXTENT.x0;
    var h = EXTENT.y1 - EXTENT.y0;
    var tops = [GAP], bottoms = [fold - GAP];
    boxes.forEach(function (b) {
      tops.push(b.bottom + GAP);
      bottoms.push(b.top - GAP);
    });

    var best = null;
    tops.forEach(function (top) {
      bottoms.forEach(function (bottom) {
        if (top < GAP || bottom > fold - GAP || bottom <= top) return;
        var left = GAP;
        boxes.forEach(function (b) {
          if (b.bottom + GAP > top && b.top - GAP < bottom) {
            left = Math.max(left, b.right + GAP);
          }
        });
        var scale = Math.min((cw - GAP - left) / w, (bottom - top) / h, fold * 0.0034);
        if (scale > 0 && (!best || scale > best.scale)) {
          best = {
            scale: scale,
            cx: (left + cw - GAP) / 2 - scale * (EXTENT.x0 + EXTENT.x1) / 2,
            cy: (top + bottom) / 2 - scale * (EXTENT.y0 + EXTENT.y1) / 2
          };
        }
      });
    });

    if (best && best.scale * h >= MIN_DRAWING_PX) return best;
    /* No room anywhere: draw it small in the corner, faint enough to read over. */
    return { scale: fold * 0.0018, cx: cw * 0.7, cy: fold * 0.5, faint: true };
  }

  /* ---------------------------------------------------------------------
     Draw-in-progress cycle: draw ~6s, hold ~1.5s, fade ~0.8s, restart.
     --------------------------------------------------------------------- */
  var DRAW_MS = 6000;
  var HOLD_MS = 1500;
  var FADE_MS = 800;
  var CYCLE_MS = DRAW_MS + HOLD_MS + FADE_MS;
  var COMET_LEN = 80;

  function cyclePhase(elapsedMs) {
    var t = elapsedMs % CYCLE_MS;
    if (t < DRAW_MS) {
      return { progress: t / DRAW_MS, alpha: 1 };
    }
    if (t < DRAW_MS + HOLD_MS) {
      return { progress: 1, alpha: 1 };
    }
    var fadeT = (t - DRAW_MS - HOLD_MS) / FADE_MS;
    return { progress: 1, alpha: 1 - fadeT };
  }

  function drawFrame(progress, alpha, rotY, tiltAngle) {
    ctx.clearRect(0, 0, cw, ch);
    if (alpha <= 0.001) return;

    /* Composition. The hero text is left-aligned, so on a wide viewport the
       form belongs in the right-hand third -- centred, it draws underneath the
       headline and the page reads as empty on the right. Below 900px the text
       spans the full width, so it recentres and sits behind the copy instead.
       Scale keys off height, not min(w,h): on a wide-and-short laptop the width
       is never the binding dimension and min() made the form small and lost. */
    /* Pushed further right and slightly smaller than before: the headline grew
       to ~103px, and its longest line ("Non-planar printing,") now reaches
       x~1115, which ran straight through the old form at cx 0.755. Text wins
       the collision, so the art moves. */
    var wide = cw >= 900;
    var scale = ch * (wide ? 0.0034 : 0.0040);
    var cx = cw * (wide ? 0.825 : 0.5);
    var cy = ch * (wide ? 0.54 : 0.52);
    if (placement) {
      scale = placement.scale;
      cx = placement.cx;
      cy = placement.cy;
    }

    var revealCount = Math.max(1, Math.floor(progress * PATH.length));
    var tailStart = Math.max(0, revealCount - COMET_LEN);

    /* Already-drawn body: muted, low alpha. */
    ctx.lineWidth = Math.max(1.1, scale * 1.1);
    ctx.lineJoin = 'round';
    ctx.lineCap = 'round';
    if (tailStart > 1) {
      ctx.beginPath();
      for (var i = 0; i <= tailStart; i++) {
        var p = project(PATH[i], rotY, tiltAngle, scale, cx, cy);
        if (i === 0) ctx.moveTo(p.x, p.y); else ctx.lineTo(p.x, p.y);
      }
      ctx.strokeStyle = rgba(RGB_MUTED, 0.35 * alpha);
      ctx.stroke();
    }

    /* Comet tail: fades from accent (at nozzle) down into muted. */
    for (var j = tailStart; j < revealCount; j++) {
      var a = project(PATH[j], rotY, tiltAngle, scale, cx, cy);
      var b = project(PATH[j + 1] || PATH[j], rotY, tiltAngle, scale, cx, cy);
      var localT = COMET_LEN > 0 ? (j - tailStart) / COMET_LEN : 1;
      var col = mixRgb(RGB_MUTED, RGB_ACCENT, localT);
      ctx.beginPath();
      ctx.moveTo(a.x, a.y);
      ctx.lineTo(b.x, b.y);
      ctx.strokeStyle = rgba(col, (0.35 + 0.65 * localT) * alpha);
      ctx.stroke();
    }

    /* Nozzle: bright accent dot with a soft glow, at the leading end. */
    var tip = project(PATH[Math.min(revealCount, PATH.length - 1)], rotY, tiltAngle, scale, cx, cy);
    var glowR = Math.max(10, scale * 9);
    var grad = ctx.createRadialGradient(tip.x, tip.y, 0, tip.x, tip.y, glowR);
    grad.addColorStop(0, rgba(RGB_ACCENT, 0.55 * alpha));
    grad.addColorStop(1, rgba(RGB_ACCENT, 0));
    ctx.fillStyle = grad;
    ctx.beginPath();
    ctx.arc(tip.x, tip.y, glowR, 0, Math.PI * 2);
    ctx.fill();

    ctx.beginPath();
    ctx.fillStyle = rgba(RGB_ACCENT, alpha);
    ctx.arc(tip.x, tip.y, Math.max(2.2, scale * 2.4), 0, Math.PI * 2);
    ctx.fill();
  }

  /* ---------------------------------------------------------------------
     Pointer drag-to-orbit with decaying momentum.
     --------------------------------------------------------------------- */
  var dragging = false;
  var lastPointer = null;
  var lastMoveTime = 0;
  var dragAngularVel = 0;
  var dragTiltVel = 0;
  var ROT_SENSITIVITY = 0.0055;
  var TILT_SENSITIVITY = 0.004;
  var TILT_MIN = 0.28, TILT_MAX = 1.05;

  function onPointerDown(e) {
    dragging = true;
    canvas.classList.add('is-grabbing');
    lastPointer = { x: e.clientX, y: e.clientY };
    lastMoveTime = performance.now();
    dragAngularVel = 0;
    dragTiltVel = 0;
    if (canvas.setPointerCapture) {
      try { canvas.setPointerCapture(e.pointerId); } catch (err) { /* noop */ }
    }
    if (!rafId) { requestStaticRedraw(); }
  }

  function onPointerMove(e) {
    if (!dragging || !lastPointer) return;
    var now = performance.now();
    var dt = Math.max(1, now - lastMoveTime) / 1000;
    var dx = e.clientX - lastPointer.x;
    var dy = e.clientY - lastPointer.y;

    var dRot = dx * ROT_SENSITIVITY;
    var dTilt = -dy * TILT_SENSITIVITY;

    rotation += dRot;
    tilt = Math.max(TILT_MIN, Math.min(TILT_MAX, tilt + dTilt));

    dragAngularVel = dRot / dt;
    dragTiltVel = dTilt / dt;

    lastPointer = { x: e.clientX, y: e.clientY };
    lastMoveTime = now;

    if (!rafId) requestStaticRedraw();
  }

  function onPointerUp() {
    if (!dragging) return;
    dragging = false;
    canvas.classList.remove('is-grabbing');
    /* Hand off drag velocity to momentum; capped so a flick can't fly off. */
    angularVelocity = Math.max(-4, Math.min(4, dragAngularVel));
    tiltVelocity = Math.max(-4, Math.min(4, dragTiltVel));
    lastPointer = null;
  }

  var dragEnabled = false;
  function setupDrag() {
    if (dragEnabled) return;
    dragEnabled = true;
    canvas.addEventListener('pointerdown', onPointerDown);
    canvas.addEventListener('pointermove', onPointerMove);
    window.addEventListener('pointerup', onPointerUp);
    window.addEventListener('pointercancel', onPointerUp);
  }

  /* ---------------------------------------------------------------------
     Static (reduced-motion / narrow-viewport) mode.
     --------------------------------------------------------------------- */
  function requestStaticRedraw() {
    resize();
    drawFrame(1, 1, rotation, tilt);
  }

  /* ---------------------------------------------------------------------
     Animated RAF loop, capped at 30fps via a frame-time accumulator.
     --------------------------------------------------------------------- */
  var TARGET_FRAME_MS = 1000 / 30;
  var rafId = null;
  var accumulatedMs = 0;
  var lastFrameTime = null;
  var startTime = null;
  var isVisible = true;

  function tick(now) {
    rafId = requestAnimationFrame(tick);
    if (lastFrameTime === null) lastFrameTime = now;
    var delta = now - lastFrameTime;
    lastFrameTime = now;
    accumulatedMs += delta;

    if (accumulatedMs < TARGET_FRAME_MS) return;
    var stepMs = accumulatedMs;
    accumulatedMs = 0;
    var dt = Math.min(0.1, stepMs / 1000);

    if (startTime === null) startTime = now;

    if (!dragging) {
      /* Momentum decays back toward the idle auto-rotate speed over ~2s. */
      var decay = Math.exp(-dt / 2);
      angularVelocity = IDLE_ANGULAR_SPEED + (angularVelocity - IDLE_ANGULAR_SPEED) * decay;
      tiltVelocity = tiltVelocity * decay;
      rotation += angularVelocity * dt;
      tilt = Math.max(TILT_MIN, Math.min(TILT_MAX, tilt + tiltVelocity * dt));
      tilt += (BASE_TILT - tilt) * Math.min(1, dt * 0.15);
    }

    var elapsed = now - startTime;
    var phase = cyclePhase(elapsed);
    drawFrame(phase.progress, phase.alpha, rotation, tilt);
  }

  function startLoop() {
    if (rafId || !isVisible) return;
    lastFrameTime = null;
    accumulatedMs = 0;
    rafId = requestAnimationFrame(tick);
  }
  function stopLoop() {
    if (rafId) {
      cancelAnimationFrame(rafId);
      rafId = null;
    }
  }

  /* ---------------------------------------------------------------------
     Mode switching
     --------------------------------------------------------------------- */
  function staticModeActive() {
    return reduceMQ.matches || mobileMQ.matches;
  }

  function enterStaticMode() {
    stopLoop();
    resize();
    drawFrame(1, 1, rotation, tilt);
    if (!mobileMQ.matches) {
      setupDrag();
    }
  }

  function enterAnimatedMode() {
    resize();
    startTime = null;
    startLoop();
  }

  function applyMode() {
    resize();
    if (staticModeActive()) {
      enterStaticMode();
    } else {
      setupDrag();
      enterAnimatedMode();
    }
  }

  /* ---------------------------------------------------------------------
     Visibility pause (battery discipline)
     --------------------------------------------------------------------- */
  if ('IntersectionObserver' in window) {
    var io = new IntersectionObserver(function (entries) {
      isVisible = entries[0].isIntersecting;
      if (isVisible) {
        if (!staticModeActive()) startLoop();
      } else {
        stopLoop();
      }
    }, { threshold: 0 });
    io.observe(heroSection);
  }

  window.addEventListener('resize', function () {
    resize();
    if (staticModeActive()) drawFrame(1, 1, rotation, tilt);
  });

  if (reduceMQ.addEventListener) {
    reduceMQ.addEventListener('change', applyMode);
  } else if (reduceMQ.addListener) {
    reduceMQ.addListener(applyMode);
  }
  if (mobileMQ.addEventListener) {
    mobileMQ.addEventListener('change', applyMode);
  } else if (mobileMQ.addListener) {
    mobileMQ.addListener(applyMode);
  }

  applyMode();
}());
