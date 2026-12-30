/* =========================================================================
   ux_controls.js -- the left panel in Design mode: sliders, "changed" marks,
   More settings, step bar, footer, shortcuts and the phone layout.

   Nothing here stores a setting or talks to the server. A slider or a reset
   writes into the number box that was always there and fires that box's own
   events, so limits, undo, preview and the request are the one path in
   designer.js. Slider ends are read from the box's min/max every time (the
   selected printer rewrites those); no limit is written down in this file.
   Without this file the panel still works, with number boxes only.
   ========================================================================= */
window.UX = window.UX || {};
(function(){
  'use strict';
  var UX = window.UX;
  var $ = function(id){ return document.getElementById(id); };
  var panel = $('panel'), scroll = $('panel-scroll'), genBtn = $('gen-btn');
  if(!panel || !scroll || !genBtn || !window.__designPeek) return;

  function make(tag, cls, text){
    var e = document.createElement(tag);
    if(cls) e.className = cls;
    if(text != null) e.textContent = text;
    if(tag === 'button') e.type = 'button';
    return e;
  }
  function fire(el, type){ el.dispatchEvent(new Event(type, { bubbles: true })); }
  function ownText(el){
    var out = '';
    for(var n = el.firstChild; n; n = n.nextSibling) if(n.nodeType === 3) out += n.nodeValue;
    return out.replace(/\s+/g, ' ').trim();
  }
  function visible(el){ return !!el && el.getClientRects().length > 0; }
  function store(key, val){
    try {
      if(val === undefined) return localStorage.getItem(key);
      localStorage.setItem(key, val);
    } catch(e){}
    return null;
  }

  // ---- motion --------------------------------------------------------------
  // One short movement at a time. Any key, click or scroll ends it at once;
  // reduced motion and a hidden tab get the final state straight away.
  var calm = window.matchMedia('(prefers-reduced-motion: reduce)');
  var moving = null;
  function settle(){ if(moving){ var m = moving; moving = null; m.finish(); } }
  function move(el, from, ms){
    settle();
    if(calm.matches || document.hidden || !el || !el.animate) return;
    var to = { transform: 'none' };
    if(from.opacity !== undefined) to.opacity = 1;
    var a = moving = el.animate([from, to], { duration: ms, easing: 'ease-out' });
    a.onfinish = function(){ if(moving === a) moving = null; };
  }
  ['pointerdown', 'keydown', 'wheel'].forEach(function(ev){
    window.addEventListener(ev, settle, { capture: true, passive: true });
  });
  document.addEventListener('visibilitychange', settle);

  // ---- the settings --------------------------------------------------------
  // id: [design field, slider?, whole numbers?]
  var FIELDS = {
    'd-shape': ['shape'], 'd-radius': ['radius', 1], 'd-height': ['height', 1],
    'd-xytwist': ['xy_twist', 1], 'd-starpoints': ['star_points', 1, 1], 'd-stardepth': ['star_depth', 1],
    'd-spine': ['spine_mm', 1], 'd-spinedeg': ['spine_deg', 1], 'd-ovality': ['ovality', 1],
    'd-lh': ['layer_height', 1], 'd-base': ['base_layers', 0, 1], 'd-brim': ['brim', 0, 1],
    'd-basestyle': ['base_style'], 'd-skirt': ['skirt', 0, 1],
    'd-hybrid-height': ['hybrid_base_height'], 'd-hybrid-walls': ['hybrid_wall_count', 0, 1],
    'd-hybrid-infill': ['hybrid_infill_density', 1], 'd-hybrid-pattern': ['hybrid_infill_pattern'],
    'd-flh': ['first_layer_height'], 'd-spacing': ['spacing_factor'],
    'd-pattern': ['pattern'], 'd-pamp': ['pattern_amp', 1], 'd-pwaves': ['pattern_waves', 1, 1],
    'd-pbands': ['pattern_bands', 1], 'd-ptwist': ['pattern_twist', 1],
    'd-pfadein': ['pattern_fade_in', 1], 'd-pfadeout': ['pattern_fade_out', 1],
    'd-palternate': ['pattern_alternate'],
    'd-waves': ['z_waves', 1, 1], 'd-ztwist': ['z_twist', 1],
    'd-loop-style': ['loop_style'], 'd-loop-spacing': ['loop_spacing_mm', 1],
    'd-loop-per-turn': ['loop_per_turn', 1, 1], 'd-loop-row': ['loop_row', 1], 'd-loop-up': ['loop_up', 1],
    'd-loop-out': ['loop_out', 1], 'd-loop-stride': ['loop_turn_stride', 0, 1], 'd-loop-align': ['loop_align'],
    'd-loop-jitter': ['loop_jitter'], 'd-loop-mode': ['loop_mode'], 'd-loop-dwell': ['loop_dwell', 0, 1],
    'd-loop-lean': ['loop_lean', 0, 1], 'd-loop-coast': ['loop_coast'], 'd-loop-retract': ['loop_retract'],
    'd-loop-waveamp': ['loop_wave_amp'], 'd-loop-waves': ['loop_waves', 0, 1], 'd-loop-flow': ['loop_flow'],
    'd-loop-speed': ['loop_speed', 0, 1], 'd-loop-cuff': ['loop_cuff', 0, 1],
    'd-nozzle': ['nozzle'], 'd-speed': ['print_speed', 1], 'd-radius-speed': ['radius_speed_comp'],
    'd-lwoverride': ['line_width'], 'd-bottom': ['bottom']
  };
  var items = [];
  // Values of the loop style last picked: what "unchanged" means for its rows.
  var loopStyle = {};

  function limits(it){
    var lo = parseFloat(it.box.min), hi = parseFloat(it.box.max);
    if(!(isFinite(lo) && isFinite(hi) && hi > lo)) return null;
    var step = parseFloat(it.box.step) || 1;
    // A ceiling can sit less than a few steps above the floor; keep it usable.
    if(!it.whole) while((hi - lo) / step < 4) step /= 10;
    return { lo: lo, hi: hi, step: step, fine: it.whole ? 1 : step / 10 };
  }
  function snap(l, v, step){
    v = l.lo + Math.round((v - l.lo) / step) * step;
    if(v > l.hi - 1e-9) v = l.hi;               // the exact end is always reachable
    return Math.round(Math.max(l.lo, v) * 1e4) / 1e4;
  }
  function put(it, v){                          // same as typing it
    if(parseFloat(it.box.value) === v) return;
    it.box.value = v;
    fire(it.box, 'input');
    show(it);
  }
  function commit(it){ fire(it.box, 'change'); }

  function show(it){
    var s = it.slider;
    if(!s) return;
    var l = limits(it), v = window.__designPeek(it.field).value;
    s.hidden = !l;
    if(!l) return;
    if(s.min !== String(l.lo)) s.min = l.lo;
    if(s.max !== String(l.hi)) s.max = l.hi;
    s.disabled = it.box.disabled;
    if(typeof v !== 'number') v = l.lo;
    s.value = v;
    s.style.setProperty('--at', ((Math.min(l.hi, Math.max(l.lo, v)) - l.lo) / (l.hi - l.lo) * 100) + '%');
  }

  // Keys and wheel for a slider or its box: `dir` steps, commit when it rests.
  function nudge(it, dir, fine){
    var l = limits(it), v = parseFloat(it.box.value);
    if(!l || it.box.disabled) return;
    if(!isFinite(v)) v = l.lo;
    var step = fine ? l.fine : l.step;
    put(it, Math.min(l.hi, Math.max(l.lo, Math.round((v + dir * step) * 1e4) / 1e4)));
    clearTimeout(it.rest);
    it.rest = setTimeout(function(){ commit(it); }, 400);
  }
  function onWheel(it){
    return function(e){
      var a = document.activeElement;
      if((a !== it.box && a !== it.slider) || !e.deltaY || e.ctrlKey) return;
      e.preventDefault();
      nudge(it, e.deltaY < 0 ? 1 : -1, e.shiftKey);
    };
  }

  function addSlider(it){
    var s = it.slider = make('input', 'ux-slider');
    s.type = 'range'; s.step = 'any';
    s.tabIndex = -1;       // the box beside it is the keyboard way in, one stop per setting
    s.setAttribute('aria-label', it.label + ' slider');
    var grab = null;       // the drag in progress
    s.addEventListener('focusin', function(e){ e.stopPropagation(); });   // no help bubble over the slider
    s.addEventListener('pointerdown', function(e){
      if(e.button) return;
      window.__histHold = true;                  // one drag is one undo step
      grab = { x: e.clientX, touch: e.pointerType === 'touch', live: e.pointerType !== 'touch', raw: null, from: null };
    });
    s.addEventListener('pointermove', function(e){
      // A finger may only be scrolling past: wait until it clearly moves sideways.
      if(grab && !grab.live && Math.abs(e.clientX - grab.x) > 6){ grab.live = true; apply(false); }
    });
    function apply(fine){
      var l = limits(it), raw = parseFloat(s.value);
      if(!l) return;
      if(fine && grab){
        if(grab.raw === null){ grab.raw = raw; grab.from = parseFloat(it.box.value); }
        put(it, Math.min(l.hi, snap(l, grab.from + (raw - grab.raw) / 10, l.fine)));
      } else {
        if(grab) grab.raw = null;
        put(it, snap(l, raw, l.step));
      }
      show(it);
    }
    s.addEventListener('input', function(e){
      e.stopPropagation();
      if(grab && !grab.live) return;
      apply(shiftDown);
    });
    s.addEventListener('change', function(e){
      e.stopPropagation();
      if(grab && !grab.live){ grab.live = true; apply(false); }   // a plain tap on the track
      drop(); commit(it);
    });
    function drop(){ grab = null; window.__histHold = false; }
    s.addEventListener('pointercancel', function(){
      var live = grab && grab.live;
      drop(); show(it);
      if(live) commit(it);
    });
    window.addEventListener('pointerup', function(){ if(grab) setTimeout(function(){ if(grab){ drop(); show(it); } }, 0); });
    s.addEventListener('keydown', function(e){
      var l = limits(it), d = { ArrowRight: 1, ArrowUp: 1, ArrowLeft: -1, ArrowDown: -1, PageUp: 10, PageDown: -10 }[e.key];
      if(!l) return;
      if(d) nudge(it, d, e.shiftKey);
      else if(e.key === 'Home' || e.key === 'End'){ put(it, e.key === 'Home' ? l.lo : l.hi); commit(it); }
      else return;
      e.preventDefault(); e.stopPropagation();
    });
    it.row.appendChild(s);
    it.row.classList.add('has-slider');
    s.addEventListener('wheel', onWheel(it), { passive: false });
    it.box.addEventListener('wheel', onWheel(it), { passive: false });
    it.box.addEventListener('keydown', function(e){
      if(!e.shiftKey || (e.key !== 'ArrowUp' && e.key !== 'ArrowDown')) return;
      e.preventDefault();
      nudge(it, e.key === 'ArrowUp' ? 1 : -1, true);
    });
    // The printer, or another setting, moved the ends.
    new MutationObserver(sync).observe(it.box, { attributes: true, attributeFilter: ['min', 'max', 'disabled'] });
  }
  // Chrome drops a comma typed into a number box, which made 0,3 a 3. Where the
  // browser itself writes numbers with a comma it understands it already.
  if((1.5).toLocaleString().indexOf(',') < 0) document.addEventListener('beforeinput', function(e){
    if(e.target.type !== 'number' || !/^[^,]*,[^,]*$/.test(e.data || '')) return;
    e.preventDefault();
    document.execCommand('insertText', false, e.data.replace(',', '.').trim());
  }, true);
  var shiftDown = false;
  ['pointerdown', 'pointermove', 'keydown', 'keyup'].forEach(function(ev){
    window.addEventListener(ev, function(e){ shiftDown = !!e.shiftKey; }, { capture: true, passive: true });
  });

  // ---- changed marks and reset ---------------------------------------------
  function home(it){                            // the default, as this printer allows it
    var d = window.__designPeek(it.field).def;
    if(it.id.indexOf('d-loop-') === 0 && it.id !== 'd-loop-style' && it.field in loopStyle) d = loopStyle[it.field];
    if(typeof d === 'number' && it.box){
      var lo = parseFloat(it.box.min), hi = parseFloat(it.box.max);
      if(isFinite(lo)) d = Math.max(lo, d);
      if(isFinite(hi)) d = Math.min(hi, d);
    }
    return d;
  }
  function same(a, b){
    if(typeof a === 'number' && typeof b === 'number') return Math.abs(a - b) < 1e-9;
    return (a == null || a === false ? '' : a) === (b == null || b === false ? '' : b);
  }
  function nameOf(it, v){
    if(it.box && it.box.tagName === 'SELECT'){
      var o = [].filter.call(it.box.options, function(x){ return x.value === (v == null ? '' : String(v)); })[0];
      return o ? o.textContent.trim() : String(v);
    }
    if(typeof v === 'boolean') return v ? 'on' : 'off';
    return v == null || v === '' ? 'automatic' : String(v);
  }
  function reset(it){
    var d = home(it), b = it.box;
    if(!b){                                     // Bottom: Solid / Open
      var r = it.row.querySelector('input[value="' + d + '"]');
      if(r){ r.click(); r.focus(); }
      return;
    }
    if(b.type === 'checkbox'){ if(b.checked !== !!d) b.click(); }
    else {
      b.value = d == null ? '' : d;
      if(b.tagName !== 'SELECT') fire(b, 'input');
      fire(b, 'change');
    }
    b.focus();
  }

  Object.keys(FIELDS).forEach(function(id){
    var el = $(id), f = FIELDS[id];
    var row = el && el.closest('.drow');
    var span = row && row.querySelector(':scope > span');
    if(!span) return;
    var it = { id: id, field: f[0], whole: !!f[2], row: row, label: ownText(span), box: el === row ? null : el };
    if(it.box && !it.box.hasAttribute('aria-label')) it.box.setAttribute('aria-label', it.label);
    if(!it.box){ row.setAttribute('role', 'radiogroup'); row.setAttribute('aria-label', it.label); }
    var b = it.reset = make('button', 'ux-reset');
    b.innerHTML = '&#8634;';
    b.addEventListener('click', function(){ reset(it); });
    row.insertBefore(b, span.nextSibling);
    if(f[1]) addSlider(it);
    items.push(it);
  });
  // Everything else in the panel that only had a caption beside it.
  document.querySelectorAll('#panel .drow, #planar-panel .drow').forEach(function(row){
    var span = row.querySelector(':scope > span'), c = row.querySelector(':scope > input, :scope > select');
    if(span && c && !c.hasAttribute('aria-label') && ownText(span)) c.setAttribute('aria-label', ownText(span));
  });

  // ---- More settings ---------------------------------------------------------
  var more = ['model', 'texture', 'print'].map(function(step){
    var head = $('sec-head-more-' + step), m = { key: 'more-' + step, head: head, body: $('sec-body-more-' + step) };
    m.count = make('span', 'ux-more-count');
    m.changed = make('span', 'ux-more-changed');
    head.insertBefore(m.count, head.firstChild.nextSibling);
    head.insertBefore(m.changed, m.count.nextSibling);
    // Tabbing onto the closed heading opens it, so Tab reaches every setting.
    head.addEventListener('focus', function(){
      if(tabbed && !m.shut && !isOpen(m)) window.__section(m.key, true);
    });
    head.addEventListener('keydown', function(e){
      if(e.key === 'Enter' || e.key === ' ') setTimeout(function(){ m.shut = !isOpen(m); }, 0);
    });
    return m;
  });
  function isOpen(m){ return m.body.style.display !== 'none'; }
  var tabbed = false;
  window.addEventListener('keydown', function(e){ tabbed = e.key === 'Tab'; }, true);
  window.addEventListener('pointerdown', function(){ tabbed = false; }, true);

  // Does this setting apply to the current design (its row is not hidden)?
  function applies(el, body){
    for(; el && el !== body; el = el.parentElement)
      if(el.style.display === 'none' && !/^sec-body/.test(el.id)) return false;
    return true;
  }
  function flat(field){
    var p = window.__designPeek(field);
    return JSON.stringify(p.value) === JSON.stringify(p.def);
  }
  function paintMore(m){
    var n = 0, changed = 0;
    m.body.querySelectorAll('.drow, .cv-editor').forEach(function(el){
      if(!el.querySelector('input, select, canvas') || !applies(el, m.body)) return;
      n++;
      if(el.classList.contains('is-changed') || (el.querySelector('#width-curve') && !flat('width_profile'))) changed++;
    });
    m.body.querySelectorAll('.pe-dot, .zo-dot').forEach(function(d){
      n++; if(d.classList.contains('active')) changed++;
    });
    m.count.textContent = '(' + n + ')';
    m.changed.textContent = changed ? changed + ' changed' : '';
  }

  var allBox = make('input'); allBox.type = 'checkbox';
  (function(){
    var l = make('label', 'ux-all');
    l.appendChild(make('span', null, 'Always show all settings'));
    l.appendChild(allBox);
    $('design-group').appendChild(l);
    function apply(first){
      document.body.classList.toggle('ux-show-all', allBox.checked);
      if(first && !allBox.checked) return;
      more.forEach(function(m){ window.__section(m.key, allBox.checked ? true : undefined); });
    }
    allBox.checked = store('ux-show-all') === '1';
    allBox.addEventListener('change', function(){ store('ux-show-all', allBox.checked ? '1' : '0'); apply(); });
    apply(true);
  })();

  // ---- repaint, once per tick ------------------------------------------------
  var pending = 0;
  function sync(){ if(!pending) pending = setTimeout(paint, 0); }
  function paint(){
    pending = 0;
    if(window.__designPeek('loop_style').value !== 'custom')
      items.forEach(function(it){ loopStyle[it.field] = window.__designPeek(it.field).value; });
    items.forEach(function(it){
      show(it);
      var d = home(it), on = !same(window.__designPeek(it.field).value, d);
      it.row.classList.toggle('is-changed', on);
      it.reset.disabled = !on;
      if(on){
        var t = 'Reset ' + it.label + ' to ' + nameOf(it, d);
        it.reset.title = t; it.reset.setAttribute('aria-label', t);
      }
    });
    more.forEach(paintMore);
    if(sheet) sheet.sync();
  }
  UX.syncControls = sync;
  window.addEventListener('ux:design-applied', sync);
  // Point Edit and Zone windows change their dots without a design field of ours.
  document.querySelectorAll('#sec-body-more-texture .pe-dot, #sec-body-more-texture .zo-dot').forEach(function(d){
    new MutationObserver(sync).observe(d, { attributes: true, attributeFilter: ['class'] });
  });

  // ---- curve editors: buttons and names ----------------------------------------
  var CURVES = { amp: 'Wave amplitude over height', sil: 'Silhouette radius over height', width: 'Line width over height' };
  Object.keys(CURVES).forEach(function(k){
    var ed = (window.__curveEditors || {})[k];
    if(!ed) return;
    var cv = ed.canvas, bar = make('div', 'ux-curve-bar');
    var add = make('button', 'btn btn-sm', '+'), del = make('button', 'btn btn-sm', '-');
    add.setAttribute('aria-label', 'Add a point to: ' + CURVES[k]); add.title = 'Add a point';
    del.setAttribute('aria-label', 'Remove the selected point from: ' + CURVES[k]); del.title = 'Remove the selected point (the ends always stay)';
    cv.tabIndex = 0;
    cv.setAttribute('role', 'application');
    cv.setAttribute('aria-label', CURVES[k] + '. Left and right choose a point, up and down move it, plus adds and Delete removes one.');
    var say = make('span', 'ux-curve-say'); say.setAttribute('aria-live', 'polite');
    add.addEventListener('click', ed.addPoint);
    del.addEventListener('click', ed.removePoint);
    function paintBar(){
      var s = ed.selected();
      del.disabled = !ed.canRemove();
      add.disabled = !ed.canAdd();
      var text = s ? 'Point ' + (s.index + 1) + ' of ' + s.count : ed.count() + ' points';
      if(!ed.canAdd()) text += ' (the most it can have)';
      if(say.textContent !== text) say.textContent = text;     // a live region: only real news
      if(s && s.text) say.title = s.text.mm;
    }
    ed.onSelect(paintBar);
    cv.addEventListener('pointerup', function(){ setTimeout(paintBar, 0); });
    [add, del, say].forEach(function(x){ bar.appendChild(x); });
    cv.parentNode.insertBefore(bar, cv.nextSibling);
    paintBar();
  });

  // ---- step bar -----------------------------------------------------------------
  var steps = [].slice.call(document.querySelectorAll('.step-item'));
  var stepBar = $('step-bar'), nav = $('step-nav'), step = 'model';
  stepBar.setAttribute('role', 'group');
  stepBar.setAttribute('aria-label', 'Steps');
  function goStep(name){
    var b = document.querySelector('.step-item[data-step="' + name + '"]');
    if(b) b.click();
  }
  stepBar.addEventListener('keydown', function(e){
    var i = steps.indexOf(e.target.closest('.step-item'));
    var to = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: steps.length - 1 }[e.key];
    if(i < 0 || to === undefined) return;
    e.preventDefault(); e.stopPropagation();
    if(steps[to]){ steps[to].click(); steps[to].focus(); }
  });
  // Scroll position that puts the step bar at the top of the panel.
  function stepTop(){
    var gap = $('step-' + step).getBoundingClientRect().top - scroll.getBoundingClientRect().top;
    return Math.max(0, scroll.scrollTop + gap - stepBar.offsetHeight);
  }
  UX.onStep = function(name, dir){
    step = name;
    nav.classList.toggle('on-generate', name === 'generate');
    var p = $('step-' + name);
    if(scroll.scrollTop > stepTop()) scroll.scrollTop = stepTop();   // start the step at its top
    if(dir) move(p, { transform: 'translateX(' + (dir > 0 ? 12 : -12) + 'px)', opacity: .3 }, 160);
    paintFooter();
  };

  // ---- Generate, always in reach ---------------------------------------------------
  var foot = $('footer-generate'), note = $('ux-footnote');
  var statusEl = $('gen-status'), bar = $('gen-progress'), issues = $('gen-issues');
  var watching = false;                // a run whose outcome still has to be shown
  note.setAttribute('role', 'status');
  UX.generate = function(){
    if(genBtn.disabled) return false;
    watching = true;
    genBtn.click();
    return true;
  };
  function inDesign(){ return nav.classList.contains('active'); }
  function text(el, t){ if(el.textContent !== t) el.textContent = t; }
  function paintFooter(){
    var busy = genBtn.disabled, stale = genBtn.classList.contains('stale');
    var err = statusEl.classList.contains('err');
    if(busy) watching = true;
    var pct = bar.style.display === 'block' ? ' ' + bar.getAttribute('aria-valuenow') + '%' : '...';
    text(foot, busy ? 'Generating' + pct : stale ? 'Generate again' : 'Generate');
    foot.setAttribute('aria-disabled', busy ? 'true' : 'false');
    foot.classList.toggle('is-busy', busy);
    foot.classList.toggle('stale', stale && !busy);
    // Step 4 has the full status itself; elsewhere one line above the buttons.
    text(note, step === 'generate' ? '' :
      busy ? statusEl.textContent.replace(/\.*\s*\d+%$/, '') :
      [err && statusEl.textContent, stale && 'The G-code was made before your last change.'].filter(Boolean).join(' - '));
    // An error or a finding is explained on step 4: take the user to it.
    if(watching && !busy && (err || issues.firstChild)){
      watching = false;
      if(step !== 'generate') goStep('generate');
      if(sheet) sheet.atLeastHalf();
    }
  }
  foot.addEventListener('click', UX.generate);
  var fw = new MutationObserver(paintFooter);
  fw.observe(genBtn, { attributes: true, attributeFilter: ['class', 'disabled'] });
  fw.observe(statusEl, { attributes: true, attributeFilter: ['class'], childList: true, characterData: true, subtree: true });
  fw.observe(bar, { attributes: true, attributeFilter: ['style', 'aria-valuenow'] });
  fw.observe(issues, { childList: true });
  fw.observe(nav, { attributes: true, attributeFilter: ['class'] });
  // On step 4 the big button is the primary one; the footer steps in only
  // when that button has been scrolled away.
  if(window.IntersectionObserver) new IntersectionObserver(function(es){
    nav.classList.toggle('gen-in-view', es[es.length - 1].isIntersecting);
  }, { root: scroll }).observe(genBtn);

  // ---- shortcuts --------------------------------------------------------------------
  function dialogOpen(){
    return [].some.call(document.querySelectorAll('[aria-modal="true"], #point-edit-modal'), visible);
  }
  var KEYS = [
    ['Designing', [['Ctrl + Enter', 'Generate the G-code'], ['Ctrl + Z / Ctrl + Y', 'Undo / redo'],
      ['Up / Down', 'Change the number you are in'], ['Shift + Up / Down', 'The same in fine steps'],
      ['Shift + drag', 'Move a slider in fine steps'], ['Left / Right', 'Previous or next step, on the step bar']]],
    ['Curves', [['Left / Right', 'Choose a point'], ['Up / Down', 'Move it (Shift: fine)'], ['+ / Delete', 'Add or remove a point']]],
    ['3D view', [['F', 'Fit the model in view'], ['M', 'Measure'], ['Space', 'Play or pause the print (G-code Viewer)'],
      ['Left / Right', 'One turn back or on (G-code Viewer)']]],
    ['Anywhere', [['?', 'This list'], ['Esc', 'Close a window']]]
  ];
  var sheetEl = null, back = null;
  function closeKeys(){
    if(!sheetEl || sheetEl.hidden) return;
    sheetEl.hidden = true;
    if(back && visible(back)) back.focus();
  }
  function openKeys(){
    if(!sheetEl){
      sheetEl = make('div', 'ux-keys');
      sheetEl.setAttribute('role', 'dialog');
      sheetEl.setAttribute('aria-modal', 'true');
      sheetEl.setAttribute('aria-label', 'Keyboard shortcuts');
      var card = make('div', 'ux-keys-card'), top = make('div', 'ux-keys-top');
      var x = make('button', 'btn btn-icon'); x.innerHTML = '&times;'; x.setAttribute('aria-label', 'Close');
      top.appendChild(make('h2', null, 'Keyboard shortcuts')); top.appendChild(x);
      card.appendChild(top);
      KEYS.forEach(function(g){
        card.appendChild(make('h3', null, g[0]));
        var dl = make('dl');
        g[1].forEach(function(k){ dl.appendChild(make('dt', null, k[0])); dl.appendChild(make('dd', null, k[1])); });
        card.appendChild(dl);
      });
      var guide = $('guide-btn');
      if(guide){
        var g = make('button', 'btn', 'Open the how-to guide');
        g.addEventListener('click', function(){ closeKeys(); guide.click(); });
        card.appendChild(g);
      }
      sheetEl.appendChild(card);
      x.addEventListener('click', closeKeys);
      sheetEl.addEventListener('click', function(e){ if(e.target === sheetEl) closeKeys(); });
      document.body.appendChild(sheetEl);
    }
    back = document.activeElement;
    sheetEl.hidden = false;
    sheetEl.querySelector('button').focus();
  }
  UX.openShortcuts = openKeys;
  window.addEventListener('keydown', function(e){
    function mine(){ e.preventDefault(); e.stopImmediatePropagation(); }
    if(sheetEl && !sheetEl.hidden){
      if(e.key === 'Escape' || e.key === '?'){ mine(); closeKeys(); }
      else if(e.key === 'Tab'){
        var f = sheetEl.querySelectorAll('button'), i = [].indexOf.call(f, document.activeElement);
        mine(); f[(i + (e.shiftKey ? -1 : 1) + f.length) % f.length].focus();
      }
      else if(e.key !== 'Enter' && e.key !== ' ') e.stopImmediatePropagation();
      return;
    }
    if(e.key === 'Enter' && (e.ctrlKey || e.metaKey) && !e.altKey){
      if(!inDesign() || dialogOpen()) return;
      mine();
      if(!e.repeat) UX.generate();
    } else if(e.key === '?' && !e.ctrlKey && !e.metaKey){
      if(/^(INPUT|SELECT|TEXTAREA)$/.test(e.target.tagName) && e.target.type !== 'checkbox' && e.target.type !== 'range') return;
      if(dialogOpen()) return;
      mine(); openKeys();
    }
  }, true);
  (function(){
    var b = make('button', 'btn btn-icon ux-help', '?');
    b.title = 'Keyboard shortcuts and help (?)';
    b.setAttribute('aria-label', 'Keyboard shortcuts and help');
    b.addEventListener('click', openKeys);
    $('param-search').appendChild(b);
  })();

  // ---- panel width from the keyboard ---------------------------------------------------
  (function(){
    var s = $('splitter');
    s.tabIndex = 0;
    s.setAttribute('role', 'separator');
    s.setAttribute('aria-orientation', 'vertical');
    s.setAttribute('aria-label', 'Panel width');
    s.setAttribute('aria-valuemin', 280); s.setAttribute('aria-valuemax', 500);
    function read(){ s.setAttribute('aria-valuenow', Math.round(panel.getBoundingClientRect().width)); }
    s.addEventListener('focus', read);
    s.addEventListener('keydown', function(e){
      var d = { ArrowRight: 20, ArrowLeft: -20 }[e.key];
      if(!d) return;
      e.preventDefault(); e.stopPropagation();
      var w = Math.min(500, Math.max(280, panel.getBoundingClientRect().width + d));
      panel.style.width = panel.style.flexBasis = w + 'px';
      store('panel-width', w);
      if(window.__viewerResize) window.__viewerResize();
      read();
    });
  })();

  // ---- phone and tablet: the panel is a sheet under the model ---------------------------
  // Same media query as the sheet block in ux_controls.css.
  var narrow = window.matchMedia('(max-width: 600px), (max-width: 900px) and (min-height: 561px)');
  var planar = $('planar-panel');
  var sheet = (function(){
    var SIZES = ['peek', 'half', 'full'], size = 'half', body = document.body;
    var row = make('div', 'ux-sheet-row');
    var setup = make('button', 'ux-setup'), grip = make('button', 'ux-grip');
    setup.setAttribute('aria-expanded', 'false');
    var setupText = make('span', 'ux-setup-text');
    setup.appendChild(setupText);
    grip.innerHTML = '<span class="ux-grip-bar" aria-hidden="true"></span>';
    row.appendChild(setup); row.appendChild(grip);
    panel.insertBefore(row, panel.firstChild);

    function el(){ return body.classList.contains('ux-planar') ? planar : panel; }
    function resize(){ if(window.__viewerResize) window.__viewerResize(); }
    function label(){
      grip.setAttribute('aria-label', 'Settings panel: ' + { peek: 'small', half: 'half', full: 'large' }[size] +
        '. Press to change its height, or use the up and down arrow keys.');
    }
    function set(to, quiet){
      var was = panel.getBoundingClientRect().height;
      size = to;
      body.setAttribute('data-sheet', to);
      panel.style.height = '';
      label();
      if(!narrow.matches) return;
      resize();
      var now = panel.getBoundingClientRect().height;
      if(!quiet && Math.abs(now - was) > 2) move(el(), { transform: 'translateY(' + (now - was) + 'px)' }, 200);
    }

    // drag anywhere on the top row; a press without movement is a tap
    var drag = null, moved = false, frame = 0;
    row.addEventListener('pointerdown', function(e){
      if(e.button) return;
      moved = false;
      drag = { y: e.clientY, h: panel.getBoundingClientRect().height, last: e.clientY, t: e.timeStamp, v: 0 };
    });
    window.addEventListener('pointermove', function(e){
      if(!drag) return;
      var dy = e.clientY - drag.y;
      if(!moved && Math.abs(dy) < 6) return;
      if(!moved){ moved = true; body.classList.add('ux-sheet-drag'); try { row.setPointerCapture(e.pointerId); } catch(err){} }
      var dt = e.timeStamp - drag.t;
      if(dt > 0) drag.v = (e.clientY - drag.last) / dt;
      drag.last = e.clientY; drag.t = e.timeStamp;
      var room = panel.parentNode.clientHeight;
      panel.style.height = Math.max(row.offsetHeight + nav.offsetHeight, Math.min(room - 160, drag.h - dy)) + 'px';
      if(!frame) frame = requestAnimationFrame(function(){ frame = 0; resize(); });
    });
    function end(){
      if(!drag) return;
      var d = drag; drag = null;
      if(!moved) return;
      body.classList.remove('ux-sheet-drag');
      var h = panel.getBoundingClientRect().height, room = panel.parentNode.clientHeight, i = SIZES.indexOf(size);
      var near = h < room * .33 ? 'peek' : h < room * .66 ? 'half' : 'full';
      if(Math.abs(d.v) > .5) near = SIZES[Math.min(2, Math.max(0, i + (d.v > 0 ? -1 : 1)))];   // a flick
      set(near);
      setTimeout(function(){ moved = false; }, 0);     // swallow the click that follows a drag
    }
    window.addEventListener('pointerup', end);
    window.addEventListener('pointercancel', end);
    row.addEventListener('click', function(e){ if(moved){ e.stopPropagation(); e.preventDefault(); } }, true);
    grip.addEventListener('click', function(){ set({ peek: 'half', half: 'full', full: 'peek' }[size]); });
    grip.addEventListener('keydown', function(e){
      var d = { ArrowUp: 1, ArrowDown: -1 }[e.key];
      if(!d) return;
      e.preventDefault(); e.stopPropagation();
      set(SIZES[Math.min(2, Math.max(0, SIZES.indexOf(size) + d))]);
    });

    // printer and filament, folded into the top row
    function openSetup(on){
      body.classList.toggle('ux-setup-open', on);
      setup.setAttribute('aria-expanded', on ? 'true' : 'false');
    }
    setup.addEventListener('click', function(){
      var on = !body.classList.contains('ux-setup-open') || size === 'peek';
      if(window.setAppMode && !inDesign()) window.setAppMode('design');
      openSetup(on);
      if(on){ api.atLeastHalf(); scroll.scrollTop = 0; $('printer-combo-btn').focus(); }
    });
    var names = [$('printer-combo-label'), $('filament-combo-label')];
    function paintNames(){
      var t = names.map(function(n){ return n ? n.textContent.trim() : ''; }).filter(Boolean).join(', ');
      text(setupText, t);
      setup.setAttribute('aria-label', 'Printer and filament: ' + t);
    }
    names.forEach(function(n){ if(n) new MutationObserver(paintNames).observe(n, { childList: true, characterData: true, subtree: true }); });
    paintNames();

    // settings of a solid base from an STL: their own panel takes the sheet's place
    var open = make('button', 'btn btn-block ux-planar-open', 'Solid base settings (walls, infill, support)');
    var close = make('button', 'btn btn-block ux-planar-close', 'Back to the design settings');
    function showPlanar(on){
      body.classList.toggle('ux-planar', on);
      if(narrow.matches) (on ? close : open).focus();
    }
    open.addEventListener('click', function(){ showPlanar(true); });
    close.addEventListener('click', function(){ showPlanar(false); });
    if(planar){
      $('import-panel').appendChild(open);
      planar.insertBefore(close, planar.firstChild);
    }

    // A phone starts at the settings themselves; search and presets are just above.
    function start(){ if(narrow.matches) scroll.scrollTop = stepTop(); }
    function layout(){ settle(); set(narrow.matches ? size : 'half', true); resize(); start(); }
    narrow.addEventListener('change', layout);
    var api = {
      atLeastHalf: function(){ if(narrow.matches && size === 'peek') set('half'); },
      sync: function(){
        var on = !!planar && planar.style.display !== 'none';
        open.hidden = !on;
        if(!on) body.classList.remove('ux-planar');
      },
      planar: function(on){ body.classList.toggle('ux-planar', on); }
    };
    body.setAttribute('data-sheet', size);
    label();
    if(narrow.matches){ resize(); setTimeout(start, 0); }
    return api;
  })();
  // Search and "Show setting" are about to scroll to this element.
  UX.beforeReveal = function(el){
    sheet.planar(!!planar && planar.contains(el));
    sheet.atLeastHalf();
  };

  // Both modes share one scroll position. The viewer opens at its top (stats,
  // Download, the way back); returning to Design finds the place it was left at.
  (function(){
    var design = inDesign(), left = 0;
    scroll.addEventListener('scroll', function(){ if(design && inDesign()) left = scroll.scrollTop; }, { passive: true });
    new MutationObserver(function(){
      if(design === inDesign()) return;
      design = !design;
      scroll.scrollTop = design ? left : 0;
    }).observe(nav, { attributes: true, attributeFilter: ['class'] });
  })();

  UX.onStep('model', 0);
  paint();
  paintFooter();
})();
