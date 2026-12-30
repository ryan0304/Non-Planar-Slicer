/* ux_start.js - from opening the page to a design you like.
   Welcome (first visit), preset gallery, tour, picture in the session dialog.

   Pictures are drawn from generatePreview() (preview_math.js), the same points
   the 3D draft shows, on small 2D canvases: no WebGL context, no image file.
   Works with designer.js through window.__uxStartHooks and never edits the
   design itself: a card calls the same applyPreset() as the preset <select>. */
window.UX = window.UX || {};
(function(){
  'use strict';
  var hooks = window.__uxStartHooks;
  if(!hooks) return;
  var UX = window.UX;
  var $ = function(id){ return document.getElementById(id); };

  // One plain line each, and what the server's report is known to say about it
  // (measured with /api/generate, PLA, on the Trident, A1 and Ender 3 profiles).
  var ABOUT = {
    'Gentle Wave Vase':      { line: 'Round, with soft waves in the wall.' },
    'Twisted Star':          { line: 'Five-point star that turns as it rises.',
                               warn: 'Known to give a warning: some moves print in mid-air.',
                               brief: 'Gives a warning: mid-air moves' },
    'Twisted Squircle':      { line: 'Rounded square with one full turn.' },
    'Ripple Vase':           { line: 'Round, with ripples running around it.' },
    'Flared Vase':           { line: 'Narrow waist, wide open top.' },
    'Aggressive Twist Star': { line: 'Six-point star with three full turns.',
                               warn: 'Known to give warnings: some moves print in mid-air, and the waves are too steep.',
                               brief: 'Gives warnings: mid-air moves, steep waves' },
    'Diamond Mesh Basket':   { line: 'Woven look, flat layers, no height waves.' },
    'Loop Fabric Vase':      { line: 'Knitted loops instead of a solid wall.' }
  };

  function reduced(){
    return !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
  }
  function el(tag, cls, text){
    var e = document.createElement(tag);
    if(cls) e.className = cls;
    if(text != null) e.textContent = text;
    if(tag === 'button') e.type = 'button';
    return e;
  }
  function visible(e){ return !!e && e.getClientRects().length > 0 && getComputedStyle(e).visibility !== 'hidden'; }
  // Focus somewhere sensible: the first of the given elements that is on screen.
  function focusFirst(list){
    for(var i = 0; i < list.length; i++){
      if(visible(list[i]) && !list[i].closest('[inert]')){ list[i].focus({ preventScroll: true }); return; }
    }
  }
  function trapTab(e, box){
    var f = Array.prototype.filter.call(box.querySelectorAll('button, select, input, a[href]'), function(x){
      return !x.disabled && visible(x);
    });
    if(!f.length) return;
    var at = f.indexOf(document.activeElement);
    if(e.shiftKey && at <= 0){ e.preventDefault(); f[f.length - 1].focus(); }
    else if(!e.shiftKey && (at === f.length - 1 || at < 0)){ e.preventDefault(); f[0].focus(); }
  }

  // ---- pictures ---------------------------------------------------------------
  // generatePreview() also publishes facts about the LIVE draft on window. Drawing
  // a card must leave every one of them as it was.
  var LIVE = ['__previewFloored', '__previewBelowBed', '__previewWallMeta', '__sitePreviewSites',
              '__zonePreviewBands', '__zoneInertBands', '__loopFabricPreview'];
  var MAX_RINGS = 46, MAX_PER_RING = 160;

  // The wall as a list of rings (one turn each), thinned out for a small picture.
  function sample(design, spec){
    if(typeof window.generatePreview !== 'function') return null;
    var keep = LIVE.map(function(k){ return window[k]; }), pts, from;
    try {
      pts = window.generatePreview(design, spec);
      from = window.__previewWallMeta ? window.__previewWallMeta.baseFloatCount : 0;
    } catch(e){ return null; }
    finally { LIVE.forEach(function(k, i){ window[k] = keep[i]; }); }
    if(!pts || pts.length - from < 12) return null;

    var turns = [], ring = [], turned = 0, last = null, maxR = 0, minY = Infinity, maxY = -Infinity;
    for(var i = from; i + 5 < pts.length; i += 6){
      var x = pts[i], y = pts[i + 1], z = pts[i + 2], a = Math.atan2(z, x);
      if(last !== null){
        var d = a - last;
        if(d > Math.PI) d -= 2 * Math.PI; else if(d < -Math.PI) d += 2 * Math.PI;
        turned += d;
      }
      last = a;
      ring.push(x, y, z);
      var r = x * x + z * z;
      if(r > maxR) maxR = r;
      if(y < minY) minY = y;
      if(y > maxY) maxY = y;
      if(Math.abs(turned) >= 2 * Math.PI){ turns.push(ring); ring = []; turned = 0; }
    }
    if(!turns.length) return null;
    var out = [], n = Math.min(MAX_RINGS, turns.length);
    for(var k = 0; k < n; k++){
      var src = turns[n === 1 ? 0 : Math.round(k * (turns.length - 1) / (n - 1))], len = src.length / 3;
      var step = Math.max(1, Math.ceil(len / MAX_PER_RING)), thin = [];
      for(var j = 0; j < len; j += step) thin.push(src[j * 3], src[j * 3 + 1], src[j * 3 + 2]);
      out.push(new Float32Array(thin));
    }
    return { rings: out, r: Math.sqrt(maxR), y0: minY, y1: maxY };
  }

  var SHADES = ['#1c4a66', '#24648a', '#2f80ae', '#3d9dd3', '#4dbbf5', '#8ad6ff'];   // the draft's own blue, dark to light
  var TILT = 24 * Math.PI / 180;

  // Seen from a little above. Each ring is filled before it is outlined, from the
  // bottom up, so nearer walls hide what is behind them.
  function draw(canvas, s, angle){
    var w = canvas.clientWidth, h = canvas.clientHeight;
    if(!s || !w || !h) return;
    var dpr = Math.min(2, window.devicePixelRatio || 1), W = Math.round(w * dpr), H = Math.round(h * dpr);
    if(canvas.width !== W || canvas.height !== H){ canvas.width = W; canvas.height = H; }
    var g = canvas.getContext('2d'), ca = Math.cos(angle), sa = Math.sin(angle);
    var ct = Math.cos(TILT), st = Math.sin(TILT), tall = (s.y1 - s.y0) * ct + 2 * s.r * st;
    var k = Math.min(W * 0.84 / (2 * s.r), H * 0.86 / tall), mid = (s.y0 + s.y1) / 2;
    g.clearRect(0, 0, W, H);
    g.lineWidth = Math.max(1, 0.9 * dpr);
    g.lineJoin = 'round';
    g.fillStyle = '#10202c';
    // Lines closer than about 3 px run together into a blob: leave some out.
    var skip = Math.max(1, Math.ceil(s.rings.length * 3.2 * dpr / (tall * k)));
    s.rings.forEach(function(p, ri){
      if((s.rings.length - 1 - ri) % skip) return;
      var n = p.length / 3, X = new Float32Array(n), Y = new Float32Array(n), i;
      g.beginPath();
      for(i = 0; i < n; i++){
        var x = p[i * 3] * ca - p[i * 3 + 2] * sa, z = p[i * 3] * sa + p[i * 3 + 2] * ca;
        X[i] = W / 2 + x * k;
        Y[i] = H / 2 - ((p[i * 3 + 1] - mid) * ct - z * st) * k;
        if(i) g.lineTo(X[i], Y[i]); else g.moveTo(X[i], Y[i]);
      }
      g.closePath();
      g.fill();
      // Light from the upper left, by the direction each piece of wall faces.
      var paths = [];
      for(i = 0; i < n; i++){
        var j = (i + 1) % n, ax = p[i * 3], az = p[i * 3 + 2];
        var nx = p[j * 3 + 2] - az, nz = -(p[j * 3] - ax);
        if(nx * ax + nz * az < 0){ nx = -nx; nz = -nz; }
        var len = Math.hypot(nx, nz) || 1, rx = (nx * ca - nz * sa) / len, rz = (nx * sa + nz * ca) / len;
        var lit = Math.max(0, -0.62 * rx + 0.78 * rz), b = Math.min(SHADES.length - 1, Math.floor(0.6 + lit * 5));
        var path = paths[b] || (paths[b] = new Path2D());
        path.moveTo(X[i], Y[i]); path.lineTo(X[j], Y[j]);
      }
      paths.forEach(function(path, b){ g.strokeStyle = SHADES[b]; g.stroke(path); });
    });
    canvas.__drawn = (canvas.__drawn || 0) + 1;      // tests: did the picture change?
  }

  function presetSpec(d){
    var fabric = d.pattern === 'loops';
    return { base_layers: 0, brim: 0, skirt: 0, base_style_applies: true, loop_fabric: fabric };
  }
  // The wall height, off the design; the widest point, off the picture.
  function sizeText(d, s){
    return s ? Math.round(2 * s.r) + ' mm wide, ' + Math.round(d.height) + ' mm tall' : Math.round(d.height) + ' mm tall';
  }

  // One turning picture at a time, and no frame is asked for when none turns.
  var spin = null, START = 0.5;
  function stopSpin(){
    if(spin){ cancelAnimationFrame(spin.raf); spin = null; }
  }
  function startSpin(card){
    if(spin && spin.card === card) return;
    stopSpin();
    if(!card.__sample || reduced() || document.hidden) return;
    var me = spin = { card: card, raf: 0 }, prev = 0;
    function tick(now){
      if(spin !== me) return;
      if(!visible(card)){ stopSpin(); return; }
      if(prev) card.__angle += Math.min(60, now - prev) * 0.0007;      // about 40 degrees a second
      prev = now;
      draw(card.__canvas, card.__sample, card.__angle);
      me.raf = requestAnimationFrame(tick);
    }
    me.raf = requestAnimationFrame(tick);
  }
  document.addEventListener('visibilitychange', function(){ if(document.hidden) stopSpin(); });
  UX.startDebug = function(){ return { spinning: !!spin, waiting: queue.length }; };

  // Pictures wait their turn: one per idle moment, and only when scrolled into view.
  var queue = [], queued = 0;
  var later = window.requestIdleCallback ? function(f){ window.requestIdleCallback(f, { timeout: 300 }); }
                                         : function(f){ setTimeout(f, 16); };
  function pump(){
    var c = queue.shift();
    queued = 0;
    if(c) picture(c);
    if(queue.length) ask();
  }
  function ask(){ if(!queued){ queued = 1; later(pump); } }
  function picture(card){
    card.__stale = false;
    var d = card.__design();
    card.__sample = sample(d, presetSpec(d));
    card.__size.textContent = sizeText(d, card.__sample);
    draw(card.__canvas, card.__sample, card.__angle);
  }
  var seer = ('IntersectionObserver' in window) ? new IntersectionObserver(function(list){
    list.forEach(function(x){
      var c = x.target;
      c.__inView = x.isIntersecting;
      if(c.__inView && c.__stale && queue.indexOf(c) < 0){ queue.push(c); ask(); }
    });
  }, { rootMargin: '80px' }) : null;
  var cards = [];
  function refreshCards(){
    cards.forEach(function(c){
      c.__stale = true;
      if((!seer || c.__inView) && queue.indexOf(c) < 0){ queue.push(c); ask(); }
    });
  }

  function makeCard(name, about, brief, design, onPick){
    var b = el('button', 'uxs-card');
    var cv = el('canvas', 'uxs-pic');
    cv.setAttribute('aria-hidden', 'true');
    b.__canvas = cv; b.__design = design; b.__angle = START; b.__stale = true;
    b.appendChild(cv);
    b.appendChild(el('span', 'uxs-name', name));
    b.appendChild(el('span', 'uxs-line', about.line));
    b.__size = b.appendChild(el('span', 'uxs-size', ''));
    if(about.warn){
      var w = b.appendChild(el('span', 'uxs-warn'));
      w.appendChild(el('span', 'uxs-warn-mark', '!')).setAttribute('aria-hidden', 'true');
      w.appendChild(el('span', '', brief ? about.brief : about.warn));
    }
    b.addEventListener('pointerenter', function(e){ if(e.pointerType !== 'touch') startSpin(b); });
    b.addEventListener('pointerleave', function(){ if(document.activeElement !== b) stopSpin(); });
    b.addEventListener('focus', function(){ if(b.matches(':focus-visible')) startSpin(b); });
    b.addEventListener('blur', stopSpin);
    b.addEventListener('click', function(){ onPick(b); });
    cards.push(b);
    if(seer) seer.observe(b); else { queue.push(b); ask(); }
    return b;
  }
  function presetCards(host, source, before){
    // Designs known to warn go last: the first picks should be the easy ones.
    var order = hooks.presetNames.map(function(_n, i){ return i; });
    function warns(i){ return (ABOUT[hooks.presetNames[i]] || {}).warn ? 1 : 0; }
    order.sort(function(a, b){ return warns(a) - warns(b) || a - b; });
    order.forEach(function(i){
      var name = hooks.presetNames[i];
      var c = makeCard(name, ABOUT[name] || { line: '' }, source === 'welcome', function(){ return hooks.presetDesign(i); }, function(card){
        flyToPlate(card.__canvas);
        before();
        hooks.applyPreset(i, source);
      });
      c.setAttribute('data-preset', i);
      host.appendChild(c);
    });
  }

  // The chosen picture moves to the plate, so it is clear where it went. It never
  // takes a click, and any click or key ends it.
  function flyToPlate(cv){
    var plate = $('canvas-wrap');
    if(reduced() || document.hidden || !plate || !cv.animate) return;
    var a = cv.getBoundingClientRect(), b = plate.getBoundingClientRect();
    if(!a.width || !b.width) return;
    var ghost = el('canvas', 'uxs-ghost');
    ghost.width = cv.width; ghost.height = cv.height;
    ghost.getContext('2d').drawImage(cv, 0, 0);
    ghost.style.cssText = 'left:' + a.left + 'px;top:' + a.top + 'px;width:' + a.width + 'px;height:' + a.height + 'px';
    document.body.appendChild(ghost);
    var dx = b.left + b.width / 2 - (a.left + a.width / 2), dy = b.top + b.height / 2 - (a.top + a.height / 2);
    var run = ghost.animate([{ transform: 'none', opacity: 1 },
      { transform: 'translate(' + dx + 'px,' + dy + 'px) scale(1.25)', opacity: 0 }], { duration: 380, easing: 'ease-out' });
    function end(){
      ghost.remove();
      document.removeEventListener('pointerdown', stop, true);
      document.removeEventListener('keydown', stop, true);
    }
    function stop(){ run.cancel(); end(); }
    run.onfinish = end;
    document.addEventListener('pointerdown', stop, true);
    document.addEventListener('keydown', stop, true);
  }

  // ---- printer facts -----------------------------------------------------------
  function mm(v){ return typeof v === 'number' ? String(Math.round(v * 100) / 100) : '?'; }
  function limitsText(p){
    if(!p) return 'Loading printers...';
    return 'Bed ' + (p.bed ? mm(p.bed[0]) + ' x ' + mm(p.bed[1]) : '?') + ' mm, up to ' + mm(p.z_max) +
      ' mm tall, waves up to ' + mm(p.amp) + ' mm.';
  }
  function sourceText(p){
    if(!p) return '';
    return p.custom ? 'These limits come from the printer profile you added.'
      : 'These limits come from the built-in profile, not from your own machine.';
  }
  var printerWatchers = [];
  // The machine bar's summary line is rewritten whenever the printer or its limits change.
  if($('mb-summary')) new MutationObserver(function(){
    printerWatchers.forEach(function(f){ f(); });
    refreshCards();
  }).observe($('mb-summary'), { childList: true, characterData: true, subtree: true });

  // ---- note after a preset is loaded -------------------------------------------
  var note = el('div', 'uxs-note');
  note.setAttribute('role', 'status');
  document.body.appendChild(note);
  var noteTimer = 0;
  function say(text, action, onAction){
    if(typeof UX.toast === 'function'){ UX.toast(text, action ? { action: action, onAction: onAction } : {}); return; }
    clearTimeout(noteTimer);
    note.textContent = '';
    note.appendChild(el('span', '', text));
    if(action){
      var b = note.appendChild(el('button', 'btn', action));
      b.addEventListener('click', function(){ hideNote(); onAction(); });
    }
    var x = note.appendChild(el('button', 'btn btn-icon', 'x'));
    x.setAttribute('aria-label', 'Dismiss');
    x.addEventListener('click', hideNote);
    note.classList.add('on');
    noteTimer = setTimeout(function wait(){
      if(note.matches(':hover, :focus-within')){ noteTimer = setTimeout(wait, 2000); return; }
      hideNote();
    }, 10000);
  }
  function hideNote(){ clearTimeout(noteTimer); note.classList.remove('on'); note.textContent = ''; }

  window.addEventListener('ux:design-applied', function(e){
    var d = e.detail || {};
    if(!d.name) return;
    var warn = (ABOUT[d.name] || {}).warn;
    var text = d.name + ' is on the plate.' + (warn ? ' ' + warn + ' Read the report after Generate.' : '');
    if(!d.changed){ say(text); return; }
    var now = JSON.stringify(hooks.currentDesign());
    say(text, 'Undo', function(){
      // Only ever takes back the preset, never something done after it.
      if(JSON.stringify(hooks.currentDesign()) === now){ $('undo-btn').click(); return; }
      say('You have changed the design since. Use Undo in the top bar to go back step by step.');
    });
  });

  // ---- gallery -------------------------------------------------------------------
  var gallery = null, galleryOpener = null;
  function buildGallery(){
    gallery = el('div', 'uxs-modal');
    gallery.id = 'ux-gallery';
    gallery.style.display = 'none';
    var back = gallery.appendChild(el('div', 'uxs-backdrop'));
    var box = gallery.appendChild(el('div', 'uxs-gallery'));
    box.setAttribute('role', 'dialog');
    box.setAttribute('aria-modal', 'true');
    box.setAttribute('aria-labelledby', 'ux-gallery-title');
    box.setAttribute('aria-describedby', 'ux-gallery-lead');
    var head = box.appendChild(el('div', 'uxs-head'));
    var h = head.appendChild(el('h2', '', 'Choose a design'));
    h.id = 'ux-gallery-title';
    var x = head.appendChild(el('button', 'btn btn-icon', '\u00d7'));
    x.id = 'ux-gallery-close';
    x.setAttribute('aria-label', 'Close');
    x.addEventListener('click', closeGallery);
    back.addEventListener('click', closeGallery);
    var lead = box.appendChild(el('p', 'uxs-lead', 'It replaces the shape and texture on the plate. Your printer, filament and any STL stay, and Undo brings the old design back.'));
    lead.id = 'ux-gallery-lead';
    var grid = box.appendChild(el('div', 'uxs-grid'));
    presetCards(grid, 'gallery', closeGallery);
    var foot = box.appendChild(el('p', 'uxs-foot'));
    function facts(){
      var p = hooks.printer();
      foot.textContent = 'Drawn with the limits of ' + (p ? p.name : 'your printer') +
        '. Any design can still give a warning on your printer: the report after Generate is what counts.';
    }
    facts();
    printerWatchers.push(facts);
    document.body.appendChild(gallery);
  }
  function openGallery(){
    if(!gallery) buildGallery();
    if(isGalleryOpen()) return;
    galleryOpener = document.activeElement;
    gallery.style.display = '';
    refreshCards();
    gallery.querySelector('.uxs-card').focus();
  }
  function isGalleryOpen(){ return !!gallery && gallery.style.display !== 'none'; }
  function closeGallery(){
    if(!isGalleryOpen()) return;
    stopSpin();
    gallery.style.display = 'none';
    focusFirst([galleryOpener, $('ux-browse'), $('preset-select')]);
    galleryOpener = null;
  }
  UX.openGallery = openGallery;

  // ---- welcome ---------------------------------------------------------------------
  // Lies over the settings panel, so the vase on the plate stays in view and can
  // be turned. The panel under it is inert until a starting point is chosen.
  var welcome = null;
  function isWelcomeOpen(){ return !!welcome; }
  function openWelcome(){
    if(welcome) return;
    var panel = $('panel');
    welcome = el('section', 'uxs-welcome');
    welcome.id = 'ux-welcome';
    welcome.setAttribute('aria-labelledby', 'ux-welcome-title');
    var head = welcome.appendChild(el('div', 'uxs-whead'));
    var h = head.appendChild(el('h2', '', 'Pick a vase to start with'));
    h.id = 'ux-welcome-title';
    h.tabIndex = -1;
    head.appendChild(el('p', 'uxs-lead', 'Trident makes vases whose walls rise and fall in waves while they print. Every setting can be changed later.'));
    head.appendChild(el('p', 'uxs-safety', 'This drives a real printer. Do a dry run first: cold nozzle, raised Z offset, and watch the whole path.')).id = 'ux-safety';

    var body = welcome.appendChild(el('div', 'uxs-wbody'));
    var pr = body.appendChild(el('div', 'uxs-printer'));
    var lab = pr.appendChild(el('label', '', 'Your printer'));
    lab.htmlFor = 'ux-printer';
    var row = pr.appendChild(el('div', 'uxs-prow'));
    var sel = row.appendChild(el('select'));
    sel.id = 'ux-printer';
    sel.setAttribute('aria-describedby', 'ux-printer-limits');
    var add = row.appendChild(el('button', 'btn', 'Mine is not listed'));
    add.id = 'ux-printer-add';
    add.title = 'Import your printer.cfg or slicer profile';
    var lim = pr.appendChild(el('p', 'uxs-limits'));
    lim.id = 'ux-printer-limits';
    lim.setAttribute('role', 'status');
    var msgs = pr.appendChild(el('div', 'uxs-msgs'));
    msgs.setAttribute('role', 'alert');

    function fill(){
      var p = hooks.printer(), groups = {};
      sel.textContent = '';
      hooks.printers().forEach(function(o){
        var g = groups[o.group];
        if(!g){ g = groups[o.group] = sel.appendChild(document.createElement('optgroup')); g.label = o.group || 'Printers'; }
        var opt = g.appendChild(el('option', '', o.name));
        opt.value = o.key;
      });
      if(p) sel.value = p.key;
      sel.disabled = !p;
      var text = limitsText(p) + ' ' + sourceText(p);
      if(lim.textContent !== text) lim.textContent = text;
    }
    // Warnings the panel shows are under this one, so they are repeated here.
    function mirror(){
      var said = Array.prototype.filter.call(panel.querySelectorAll('.mb-notice'), function(n){
        return n.style.display !== 'none' && n.textContent.trim();
      }).map(function(n){
        var m = n.querySelector('span');
        return { text: (m || n).textContent.trim(), warn: n.classList.contains('mb-notice-warn') };
      });
      var key = JSON.stringify(said);
      if(msgs.__key === key) return;
      msgs.__key = key;
      msgs.textContent = '';
      said.forEach(function(s){ msgs.appendChild(el('p', s.warn ? 'uxs-msg uxs-msg-warn' : 'uxs-msg', s.text)); });
    }
    sel.addEventListener('change', function(){ hooks.selectPrinter(sel.value); });
    add.addEventListener('click', function(){ $('printer-add-btn').click(); });
    printerWatchers.push(fill);
    var eyes = [new MutationObserver(mirror), new MutationObserver(fill), new MutationObserver(function(){
      // The import form puts focus back on a button that is covered now.
      if($('printer-modal').style.display === 'none') setTimeout(function(){
        if(welcome && (document.activeElement === document.body || !visible(document.activeElement))) add.focus();
      }, 0);
    }), new MutationObserver(function(){
      if(!$('mode-design').classList.contains('active')) closeWelcome(true);     // a G-code file was opened
    })];
    eyes[0].observe(panel, { attributes: true, attributeFilter: ['style', 'class'], childList: true, subtree: true });
    eyes[1].observe($('printer-combo-list'), { childList: true });
    eyes[2].observe($('printer-modal'), { attributes: true, attributeFilter: ['style'] });
    eyes[3].observe($('mode-design'), { attributes: true, attributeFilter: ['class'] });

    var grid = body.appendChild(el('div', 'uxs-grid uxs-grid-small'));
    presetCards(grid, 'welcome', function(){ closeWelcome(); });

    var foot = welcome.appendChild(el('div', 'uxs-wfoot'));
    var file = $('load-design-file');
    [['ux-scratch', 'Start from scratch', function(){ closeWelcome(); }],
     ['ux-stl', 'Use my own STL', function(){ $('load-design').click(); }],
     ['ux-open', 'Open a design', function(){ $('load-design').click(); }],
     ['ux-tour', 'Show me around', function(){ closeWelcome(); UX.startTour(null); }]].forEach(function(f){
      var b = foot.appendChild(el('button', 'btn', f[1]));
      b.id = f[0];
      b.addEventListener('click', f[2]);
    });

    // On a narrow window the plate is above or below the panel: take the other part.
    function place(){
      var r = $('canvas-wrap').getBoundingClientRect(), H = window.innerHeight, least = H * 0.55, top = 44;
      welcome.style.top = welcome.style.bottom = '';
      if(!window.matchMedia('(max-width: 900px)').matches) return;
      if(H <= 620){ welcome.style.top = top + 'px'; welcome.style.bottom = '0'; return; }   // no room for both
      if(r.top > H / 2) welcome.style.bottom = Math.max(0, Math.min(H - r.top, H - top - least)) + 'px';
      else { welcome.style.top = Math.max(top, Math.min(r.bottom, H - least)) + 'px'; welcome.style.bottom = '0'; }
    }
    window.addEventListener('resize', place);

    function picked(){ closeWelcome(); }         // a file was chosen: its messages are in the panel
    function key(e){
      // Capture phase: a dialog on top closes itself on the same key, so look before it does.
      if(e.key === 'Escape' && !e.defaultPrevented && !dialogUp()){ e.preventDefault(); closeWelcome(); }
    }
    file.addEventListener('change', picked);
    window.addEventListener('ux:design-applied', picked);      // e.g. the right-click menu on the plate
    document.addEventListener('keydown', key, true);
    welcome.__end = function(){
      eyes.forEach(function(o){ o.disconnect(); });
      printerWatchers.splice(printerWatchers.indexOf(fill), 1);
      window.removeEventListener('resize', place);
      file.removeEventListener('change', picked);
      window.removeEventListener('ux:design-applied', picked);
      document.removeEventListener('keydown', key, true);
    };

    panel.inert = true;
    document.body.appendChild(welcome);
    fill(); mirror(); place();
    h.focus({ preventScroll: true });
  }
  function closeWelcome(quiet){
    if(!welcome) return;
    var w = welcome;
    welcome = null;
    stopSpin();
    w.__end();
    cards = cards.filter(function(c){
      if(!w.contains(c)) return true;
      if(seer) seer.unobserve(c);
      return false;
    });
    queue = queue.filter(function(c){ return !w.contains(c); });
    w.remove();
    $('panel').inert = false;
    if(window.__firstVisit) window.__firstVisit.markSeen();
    if(!quiet) focusFirst([$('ux-browse'), $('preset-select')]);
  }
  UX.openWelcome = openWelcome;
  function dialogUp(){
    return Array.prototype.some.call(document.querySelectorAll('[role=dialog]'), visible);
  }

  // ---- tour ----------------------------------------------------------------------
  // Points at the real controls. `at` lists selectors, best first: the first one on
  // screen is used, and a step with none is left out.
  var TOUR_KEY = 'trident-tour-step';
  var TOUR = [
    { id: 'start', at: ['#preset-bar', '#preset-select'], title: 'Start from a picture',
      text: 'Pick a finished design here. It replaces the one on the plate, and Undo brings yours back.' },
    { id: 'printer', at: ['#machine-bar'], title: 'Your printer sets the limits',
      text: 'Bed size, height and wave height follow the printer chosen here. Import your own printer.cfg: the built-in numbers were not measured on your machine.' },
    { id: 'steps', at: ['#step-bar'], title: 'Four steps',
      text: 'Model is the shape and size. Texture is the waves and patterns. Print is speed and heat. Generate makes the file.' },
    { id: 'texture', at: ['.step-item[data-step=texture]'], title: 'Waves and patterns',
      text: 'Draw how strong the waves are from bottom to top, bend the outline, and add a surface pattern.' },
    { id: 'view', at: ['#canvas-wrap'], title: 'The draft',
      text: 'Drag to turn it and scroll to zoom. It is a sketch of the path, not the finished file.' },
    { id: 'generate', at: ['#gen-btn', '.step-item[data-step=generate]'], title: 'Make the file',
      text: 'Generate checks the design and shows a report. Read it before you print, then do a dry run: cold nozzle, raised Z offset.' },
    { id: 'undo', at: ['.top-bar-actions'], title: 'Nothing is lost',
      text: 'Undo, redo, open a file and see the history here. Help brings back this tour. Your design is saved in this browser as you work.' }
  ];
  var tour = null;
  function target(step){
    for(var i = 0; i < step.at.length; i++){
      var e = document.querySelector(step.at[i]);
      if(visible(e)) return e;
    }
    return null;
  }
  function savedStep(){
    var id = null;
    try { id = localStorage.getItem(TOUR_KEY); } catch(e){}
    for(var i = 0; i < TOUR.length; i++) if(TOUR[i].id === id) return i;
    return -1;
  }
  UX.tourLabel = function(){
    var i = savedStep();
    return i > 0 ? 'Continue the tour (' + (i + 1) + ' of ' + TOUR.length + ')' : 'Show me around';
  };
  function startTour(id){
    if(tour) return;
    closeWelcome(true);
    closeGallery();
    var wasViewer = !$('mode-design').classList.contains('active');
    if(wasViewer && window.setAppMode) window.setAppMode('design');
    var at = Math.max(0, savedStep());
    TOUR.forEach(function(s, i){ if(s.id === id) at = i; });

    var root = el('div', 'uxs-tour');
    root.id = 'ux-tour';
    var hole = root.appendChild(el('div', 'uxs-hole'));
    var box = root.appendChild(el('div', 'uxs-tcard'));
    box.setAttribute('role', 'dialog');
    box.setAttribute('aria-modal', 'true');
    box.setAttribute('aria-labelledby', 'ux-tour-title');
    box.setAttribute('aria-describedby', 'ux-tour-text');
    var count = box.appendChild(el('p', 'uxs-count'));
    var h = box.appendChild(el('h2'));
    h.id = 'ux-tour-title';
    var p = box.appendChild(el('p'));
    p.id = 'ux-tour-text';
    p.setAttribute('aria-live', 'polite');
    var row = box.appendChild(el('div', 'uxs-trow'));
    var leave = row.appendChild(el('button', 'btn', 'Leave the tour'));
    var prev = row.appendChild(el('button', 'btn', 'Back'));
    var next = row.appendChild(el('button', 'btn btn-primary', 'Next'));
    leave.id = 'ux-tour-leave'; prev.id = 'ux-tour-back'; next.id = 'ux-tour-next';

    function place(){
      var t = target(TOUR[at]);
      if(!t) return;
      var r = t.getBoundingClientRect(), W = window.innerWidth, H = window.innerHeight, pad = 6;
      var L = Math.max(2, r.left - pad), T = Math.max(2, r.top - pad);
      var R = Math.min(W - 2, r.right + pad), B = Math.min(H - 2, r.bottom + pad);
      hole.style.cssText = 'left:' + L + 'px;top:' + T + 'px;width:' + (R - L) + 'px;height:' + (B - T) + 'px';
      var w = box.offsetWidth, hh = box.offsetHeight, gap = 12, x, y;
      if(W - R >= w + 2 * gap){ x = R + gap; y = T; }
      else if(H - B >= hh + 2 * gap){ x = L; y = B + gap; }
      else if(T >= hh + 2 * gap){ x = L; y = T - hh - gap; }
      else if(L >= w + 2 * gap){ x = L - w - gap; y = T; }
      else { x = R - w - gap; y = B - hh - gap; }        // as large as the window: inside it
      box.style.left = Math.max(gap, Math.min(W - w - gap, x)) + 'px';
      box.style.top = Math.max(gap, Math.min(H - hh - gap, y)) + 'px';
    }
    function show(i, dir){
      while(i >= 0 && i < TOUR.length && !target(TOUR[i])) i += dir;
      if(i < 0) return;
      if(i >= TOUR.length){ end(true); return; }
      at = i;
      try { localStorage.setItem(TOUR_KEY, TOUR[at].id); } catch(e){}
      count.textContent = 'Step ' + (at + 1) + ' of ' + TOUR.length;
      h.textContent = TOUR[at].title;
      p.textContent = TOUR[at].text;
      prev.disabled = at === 0;
      next.textContent = at === TOUR.length - 1 ? 'Done' : 'Next';
      target(TOUR[at]).scrollIntoView({ block: 'nearest' });
      place();
      if(prev.disabled && document.activeElement === document.body) next.focus();
    }
    function end(finished){
      if(!tour) return;
      tour = null;
      root.remove();
      window.removeEventListener('resize', place);
      document.removeEventListener('scroll', place, true);
      document.removeEventListener('keydown', key, true);
      if(finished){ try { localStorage.removeItem(TOUR_KEY); } catch(e){} }
      if(wasViewer && window.setAppMode) window.setAppMode('viewer');
      focusFirst([$('ux-help-btn')]);
    }
    function key(e){
      if(e.key === 'Tab'){ trapTab(e, box); return; }
      if(e.key === 'Escape') end(false);
      else if(e.key === 'ArrowRight') show(at + 1, 1);
      else if(e.key === 'ArrowLeft') show(at - 1, -1);
      else if(e.key === 'Enter' || e.key === ' ') return;     // the focused button's own
      else if(!(e.ctrlKey || e.metaKey || e.altKey)) return;
      // Ctrl+Z too: Chrome would undo the last typing in a field under the tour.
      if(e.key === 'Escape' || e.key.indexOf('Arrow') === 0 || /^[zy]$/i.test(e.key)) e.preventDefault();
      e.stopPropagation();
    }
    leave.addEventListener('click', function(){ end(false); });
    prev.addEventListener('click', function(){ show(at - 1, -1); });
    next.addEventListener('click', function(){ show(at + 1, 1); });
    window.addEventListener('resize', place);
    document.addEventListener('scroll', place, true);
    document.addEventListener('keydown', key, true);
    tour = { step: function(){ return TOUR[at].id; }, end: end };
    document.body.appendChild(root);
    show(at, 1);
    if(tour) next.focus({ preventScroll: true });
  }
  UX.startTour = startTour;
  UX.tourSteps = function(){ return TOUR.map(function(s){ return { id: s.id, el: target(s) }; }); };
  UX.overlayOpen = function(){ return !!tour || isGalleryOpen(); };

  document.addEventListener('keydown', function(e){
    if(!isGalleryOpen()) return;
    if(e.key === 'Escape'){ e.preventDefault(); e.stopPropagation(); closeGallery(); }
    else if(e.key === 'Tab') trapTab(e, gallery);
  }, true);

  // ---- entry points --------------------------------------------------------------
  (function(){
    var bar = $('preset-bar');
    if(bar){
      var b = el('button', 'btn', 'Browse designs');
      b.id = 'ux-browse';
      b.setAttribute('aria-haspopup', 'dialog');
      b.addEventListener('click', openGallery);
      bar.insertBefore(b, bar.firstChild);
    }
    var acts = document.querySelector('.top-bar-actions');
    if(acts){
      var help = el('button', 'btn', 'Help');
      help.id = 'ux-help-btn';
      help.title = 'How to use Trident, and a short tour (?)';
      help.setAttribute('aria-haspopup', 'dialog');
      help.addEventListener('click', function(){ if(window.__openGuide) window.__openGuide(help); });
      acts.appendChild(help);
    }
  })();

  // ---- "Continue where you left off?": show which design ------------------------------
  (function(){
    var modal = $('session-modal'), cv = $('sr-picture');
    if(!modal || !cv || modal.style.display === 'none') return;
    function paint(){
      if(modal.style.display === 'none') return;
      var s = sample(hooks.currentDesign(), hooks.currentBaseSpec());
      cv.hidden = !s;                  // no picture rather than a wrong one
      if(s) draw(cv, s, START);
    }
    paint();
    printerWatchers.push(paint);       // the printer's limits arrive a moment later
    // So may the STL the design was made for: then the picture is redrawn with it.
    if($('mesh-info')) new MutationObserver(paint).observe($('mesh-info'), { attributes: true, attributeFilter: ['style'] });
  })();

  // ---- first paint ------------------------------------------------------------------
  // Something on the plate straight away, except while the session dialog asks, and
  // never while framed (see guide.js).
  var asking = $('session-modal') && $('session-modal').style.display !== 'none';
  if(window.top === window.self && !asking){
    if(document.readyState === 'complete') hooks.showDraft();
    else window.addEventListener('load', hooks.showDraft);      // viewer.js, a module, has run by then
    if(window.__firstVisit && window.__firstVisit.yes) openWelcome();
  }
})();
