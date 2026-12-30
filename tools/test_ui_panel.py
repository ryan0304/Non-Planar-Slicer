"""The left panel used the way a person uses it (standard library only).

A real Chrome moves a real mouse, keyboard and finger over the settings of the
steps Model, Texture and Print. Nothing under test is called as a function and
nothing is clicked from script: a check may only LOOK at the page through its
read hooks. After every action the screen, the stored design and the request
body are compared (see audit()).

    python tools/test_ui_panel.py                    every group
    python tools/test_ui_panel.py --only curves      one group (repeatable)
    python tools/test_ui_panel.py --only walk --seed 7 --steps 300
    python tools/test_ui_panel.py --root DIR         test another copy of the app

Exit code 0 only when nothing failed.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from web_harness import (ROOT, Checks, Chrome, JsError, Server, UiError,  # noqa: E402
                         find_chrome)

T = Checks()
PORTS = range(8810, 8820)
KEYS = {"Tab": 9, "Enter": 13, "Escape": 27, "Home": 36, "End": 35, "PageUp": 33,
        "PageDown": 34, "ArrowLeft": 37, "ArrowUp": 38, "ArrowRight": 39,
        "ArrowDown": 40, "Delete": 46, "Backspace": 8, "Insert": 45, "+": 187,
        "z": 90, "y": 89, "a": 65, "v": 86, "?": 191}

# Every setting of the three steps: control, design field, the name it has in
# the request ("" = not sent as it stands), what has to be chosen to see it.
STAR = ("d-shape", "star")
WAVE = ("d-pattern", "ripple")
LOOPS = ("d-pattern", "loops")
NUMBERS = [
    ("d-radius", "radius", "radius", None), ("d-height", "height", "height", None),
    ("d-xytwist", "xy_twist", "xy_twist", None),
    ("d-starpoints", "star_points", "star_points", STAR),
    ("d-stardepth", "star_depth", "star_depth", STAR),
    ("d-spine", "spine_mm", "spine_mm", None), ("d-spinedeg", "spine_deg", "spine_deg", None),
    ("d-ovality", "ovality", "ovality", None), ("d-lh", "layer_height", "layer_height", None),
    ("d-base", "base_layers", "base_layers", None), ("d-brim", "brim", "brim", None),
    ("d-skirt", "skirt", "skirt", None),
    ("d-hybrid-height", "hybrid_base_height", "", None),
    ("d-hybrid-walls", "hybrid_wall_count", "", None),
    ("d-hybrid-infill", "hybrid_infill_density", "", None),
    ("d-flh", "first_layer_height", "", None),
    ("d-spacing", "spacing_factor", "first_layer_spacing_factor", None),
    ("d-waves", "z_waves", "z_waves", None),
    ("d-pamp", "pattern_amp", "pattern_amp", WAVE), ("d-pwaves", "pattern_waves", "pattern_waves", WAVE),
    ("d-pbands", "pattern_bands", "pattern_bands", WAVE), ("d-ptwist", "pattern_twist", "pattern_twist", WAVE),
    ("d-pfadein", "pattern_fade_in", "pattern_fade_in", WAVE),
    ("d-pfadeout", "pattern_fade_out", "pattern_fade_out", WAVE),
    ("d-ztwist", "z_twist", "z_twist", None),
    ("d-loop-spacing", "loop_spacing_mm", "", LOOPS), ("d-loop-per-turn", "loop_per_turn", "", LOOPS),
    ("d-loop-row", "loop_row", "loop_row", LOOPS), ("d-loop-up", "loop_up", "loop_up", LOOPS),
    ("d-loop-out", "loop_out", "loop_out", LOOPS), ("d-loop-waveamp", "loop_wave_amp", "loop_wave_amp", LOOPS),
    ("d-loop-waves", "loop_waves", "loop_waves", LOOPS), ("d-loop-flow", "loop_flow", "loop_flow", LOOPS),
    ("d-loop-speed", "loop_speed", "loop_speed", LOOPS), ("d-loop-cuff", "loop_cuff", "loop_cuff", LOOPS),
    ("d-loop-dwell", "loop_dwell", "loop_dwell", LOOPS), ("d-loop-lean", "loop_lean", "loop_lean", LOOPS),
    ("d-loop-coast", "loop_coast", "loop_coast", LOOPS), ("d-loop-retract", "loop_retract", "loop_retract", LOOPS),
    ("d-speed", "print_speed", "print_speed", None), ("d-lwoverride", "line_width", "line_width", None),
]
SELECTS = [
    ("d-shape", "shape", "shape"), ("d-pattern", "pattern", ""), ("d-basestyle", "base_style", "base_style"),
    ("d-hybrid-pattern", "hybrid_infill_pattern", ""), ("d-nozzle", "nozzle", "nozzle"),
    ("d-loop-style", "loop_style", ""), ("d-loop-align", "loop_align", "loop_align"),
    ("d-loop-mode", "loop_mode", "loop_mode"),
]
TICKS = [("d-palternate", "pattern_alternate", "pattern_alternate"), ("sil-smooth", "radius_profile_smooth", "radius_profile_smooth"),
         ("d-radius-speed", "radius_speed_comp", "radius_speed_comp")]
CURVES = {"amp": ("amp-curve", "amp_profile", 0.0, None), "sil": ("sil-curve", "radius_profile", 0.5, 1.3),
          "width": ("width-curve", "width_profile", 0.6, 1.8)}

# What must hold after every action. Returns a list of complaints.
AUDIT = """(function(NUM, SEL, TICK, CUR){
  var bad = [], $ = function(i){ return document.getElementById(i); };
  var d = JSON.parse(localStorage.getItem('design-state') || '{}'), body;
  function live(f){ return window.__designPeek(f).value; }
  function J(x){ return JSON.stringify(x === undefined ? null : x); }
  try { body = window.__designSnapshot(); } catch(e){ return ['no request can be built: ' + e.message]; }
  var act = document.activeElement;
  NUM.forEach(function(n){
    var b = $(n[0]), v = live(n[1]);
    if(J(v) !== J(d[n[1]])) bad.push(n[1] + ': stored ' + J(d[n[1]]) + ', in use ' + J(v));
    var num = b.value === '' ? null : parseFloat(b.value);
    if(b !== act || !b.__typing){
      if(!(num === null && v === null) && !(typeof v === 'number' && num !== null && Math.abs(num - v) < 1e-9))
        bad.push(n[0] + ' shows "' + b.value + '" for ' + J(v));
      if(b.classList.contains('out-of-range')) bad.push(n[0] + ' is still marked out of range');
    }
    if(typeof v === 'number'){
      var lo = parseFloat(b.min), hi = parseFloat(b.max);
      if(!(n[1] === 'loop_per_turn' && v === 0) && (v < lo - 1e-9 || v > hi + 1e-9)) bad.push(n[1] + ' = ' + v + ' outside ' + lo + '..' + hi);
    }
    if(n[2] && n[2] in body && !(d.pattern === 'loops' && /^(base_layers|brim|skirt)$/.test(n[1])) && !(d.bottom === 'open' && n[1] === 'base_layers')
       && J(body[n[2]]) !== J(v)) bad.push('request ' + n[2] + ' = ' + J(body[n[2]]) + ', design ' + J(v));
    var row = b.closest('.drow'), s = row.querySelector('.ux-slider'), r = row.querySelector('.ux-reset');
    if(s && !s.hidden){
      if(parseFloat(s.min) !== parseFloat(b.min) || parseFloat(s.max) !== parseFloat(b.max)) bad.push(n[0] + ' slider ends differ from the box');
      if(typeof v === 'number' && Math.abs(parseFloat(s.value) - Math.min(s.max, Math.max(s.min, v))) > 1e-6) bad.push(n[0] + ' slider at ' + s.value + ' for ' + v);
    }
    if(r && r.disabled === row.classList.contains('is-changed')) bad.push(n[0] + ' reset and changed mark disagree');
  });
  SEL.forEach(function(n){
    if(String($(n[0]).value) !== String(live(n[1]) || '')) bad.push(n[0] + ' shows "' + $(n[0]).value + '" for ' + J(live(n[1])));
    if(J(live(n[1])) !== J(d[n[1]])) bad.push(n[1] + ' stored differently');
    if(n[2] && n[2] in body && String(body[n[2]] || '') !== String(live(n[1]) || '')) bad.push('request ' + n[2] + ' = ' + body[n[2]]);
  });
  TICK.forEach(function(n){
    if($(n[0]).checked !== !!live(n[1])) bad.push(n[0] + ' tick is wrong');
    if(n[2] in body && !!body[n[2]] !== !!live(n[1])) bad.push('request ' + n[2] + ' is wrong');
  });
  var on = document.querySelector('input[name=d-bottom]:checked');
  if(!on || on.value !== live('bottom')) bad.push('Bottom radio is wrong');
  Object.keys(CUR).forEach(function(k){
    var c = CUR[k], ed = window.__curveEditors[k], p = ed.profile(), v = live(c[1]);
    if(J(p) !== J(v)) bad.push(k + ' curve: picture ' + J(p) + ', design ' + J(v));
    if(J(p) !== J(d[c[1]])) bad.push(k + ' curve stored differently');
    if(J(p) !== J(body[c[1]])) bad.push(k + ' curve sent differently');
    var hi = c[3] === null ? window.__testAmpCeilings().hi : c[3];
    p.forEach(function(q, i){
      if(!isFinite(q[0]) || !isFinite(q[1]) || q[1] < c[2] - 1e-9 || q[1] > hi + 1e-9) bad.push(k + ' curve point outside its limits: ' + J(q));
      if(i && q[0] <= p[i-1][0]) bad.push(k + ' curve points not in order: ' + J(p));
    });
    if(p[0][0] !== 0 || p[p.length-1][0] !== 1) bad.push(k + ' curve ends moved');
    var bar = ed.canvas.parentNode.querySelector('.ux-curve-bar'), say = bar.querySelector('.ux-curve-say').textContent;
    var s = ed.selected(), want = s ? 'Point ' + (s.index + 1) + ' of ' + p.length : p.length + ' points';
    if(say.indexOf(want) !== 0) bad.push(k + ' label "' + say + '", expected "' + want + '"');
    if(bar.children[0].disabled !== (p.length >= 24)) bad.push(k + ' + button is ' + (bar.children[0].disabled ? 'off' : 'on') + ' with ' + p.length + ' points');
    if(bar.children[1].disabled !== (p.length <= 2)) bad.push(k + ' - button is ' + (bar.children[1].disabled ? 'off' : 'on') + ' with ' + p.length + ' points');
  });
  function shown(e){ return e.style.display !== 'none'; }
  if(shown($('star-rows')) !== (d.shape === 'star')) bad.push('star rows');
  if(shown($('pattern-rows')) !== (!!d.pattern && d.pattern !== 'loops')) bad.push('texture rows');
  if(shown($('loop-rows')) !== (d.pattern === 'loops')) bad.push('loop rows');
  if(shown($('row-loop-dwell')) !== (d.loop_mode === 'spike')) bad.push('spike rows');
  if(shown($('sil-asym-panel')) !== (d.sil_mode === 'asym')) bad.push('silhouette panel');
  var h = window.__hist();
  if($('undo-btn').disabled !== (h.undo === 0)) bad.push('Undo button does not match the history');
  if($('redo-btn').disabled !== (h.redo === 0)) bad.push('Redo button does not match the history');
  var opt = document.querySelector('#d-loop-align option:checked');
  if(!opt) bad.push('loop alignment shows nothing');
  return bad;
})(%s, %s, %s, %s)""" % tuple(json.dumps(x) for x in (NUMBERS, SELECTS, TICKS, CURVES))


class Panel:
    """The panel, operated by a visitor."""

    def __init__(self, c, base):
        self.c, self.base = c, base

    # -- opening --
    def open(self, fresh=True):
        c = self.c
        if fresh:
            c.goto("about:blank")                # or the old page saves once more
            c.call("Storage.clearDataForOrigin", origin=self.base, storageTypes="all")
        c.reset_logs()
        # Web fonts from the internet are not under test and can hold a page up.
        c.call("Network.setBlockedURLs", urls=["*fonts.googleapis.com*", "*fonts.gstatic.com*"])
        c.goto(self.base + "/viewer/index.html", "!!window.__zoneDebug && !!window.__curveEditors")
        self.ready()
        if fresh:
            c.wait("!!document.getElementById('ux-scratch')", 10, "the first-visit welcome")
            c.click("#ux-scratch")
            c.wait("!document.querySelector('#ux-scratch') || !document.querySelector('#ux-scratch').offsetWidth", 10)
        self.tidy()
        return self

    def ready(self):
        self.c.wait("document.getElementById('printer-combo-label').textContent.length > 2",
                    20, "the printer list")
        # A person is "typing" from the first input to the change that ends it.
        self.c.js("""['input','change'].forEach(function(t){ document.addEventListener(t, function(e){
            if(e.isTrusted) e.target.__typing = t === 'input'; else if(t === 'change') e.target.__typing = false; }, true); })""")

    def reload(self):
        """Presses F5 and, when asked, carries on with the last design."""
        self.c.reload("!!window.__zoneDebug && !!window.__curveEditors")
        self.ready()
        self.c.pump(0.3)
        b = self.c.js("""(function(){ var b = [].filter.call(document.querySelectorAll('button'), function(b){
             return b.offsetWidth && /continue|restore|keep|resume/i.test(b.textContent) && b.closest('[aria-modal=true], .modal, [role=dialog]'); })[0];
             if(b && !b.id) b.id = 'test-continue'; return b && b.id; })()""")
        if b:
            self.c.click("#" + b)
        self.tidy()

    def tidy(self):
        """A visitor's mouse is somewhere over the model, not on the panel."""
        self.c.mouse("mouseMoved", 900, 500)
        self.c.pump(0.05)

    # -- looking --
    def design(self):
        return self.c.js("JSON.parse(localStorage.getItem('design-state'))")

    def field(self, name):
        return self.c.js("window.__designPeek(%s).value" % json.dumps(name))

    def body(self):
        return self.c.js("window.__designSnapshot()")

    def hist(self):
        return self.c.js("window.__hist()")

    def audit(self):
        # The panel repaints on the next tick: wait for one, however busy the page is.
        self.c.js("new Promise(function(r){ setTimeout(r, 10); })")
        return self.c.js(AUDIT) + [e for e in self.c.errors if "//fonts." not in e]

    def ok(self, label):
        bad = self.audit()
        self.c.errors = []
        return T.check(not bad, label, "; ".join(bad[:4]))

    # -- going places --
    def show(self, id_):
        c = self.c
        step = c.js("(document.getElementById(%s).closest('.step-panel') || {}).id" % json.dumps(id_))
        if step and not c.visible("#" + step):
            c.click(".step-item[data-step=%s]" % step.replace("step-", ""))
            c.wait("document.getElementById('%s').offsetHeight > 0" % step, 5)
        for _ in range(3):
            head = c.js("""(function(e){ var h = [].filter.call(document.querySelectorAll('.sec-toggle[aria-controls]'), function(h){
                var b = document.getElementById(h.getAttribute('aria-controls'));
                return b && b.contains(e) && b.style.display === 'none' && h.offsetHeight; })[0];
                return h && h.id; })(document.getElementById(%s))""" % json.dumps(id_))
            if not head:
                return
            c.click("#" + head)

    # -- hands --
    def key(self, name, ctrl=False, shift=False):
        mods = (2 if ctrl else 0) | (8 if shift else 0)
        text = {"Enter": "\r"}.get(name, name if len(name) == 1 and not ctrl else None)
        for t in ("keyDown", "keyUp"):
            p = {"type": t, "key": name.upper() if shift and len(name) == 1 else name,
                 "code": name if len(name) > 1 else "Key" + name.upper(),
                 "windowsVirtualKeyCode": KEYS.get(name, ord(name.upper()[0])), "modifiers": mods}
            if text and t == "keyDown":
                p["text"] = text
            self.c.call("Input.dispatchKeyEvent", **p)

    def write(self, sel, text, end="Tab"):
        """Clicks into a box, replaces what is there key by key, leaves it."""
        self.c.click(sel)
        self.key("a", ctrl=True)
        if text == "":
            self.key("Delete")
        for ch in text:
            code = {".": 190, ",": 188, "-": 189}.get(ch, ord(ch.upper()))
            self.c.call("Input.dispatchKeyEvent", type="keyDown", key=ch, text=ch,
                        windowsVirtualKeyCode=code)
            self.c.call("Input.dispatchKeyEvent", type="keyUp", key=ch,
                        windowsVirtualKeyCode=code)
        if end:
            self.key(end)

    def pick(self, id_, value):
        """Chooses an option with the arrow keys, as from a focused list."""
        self.show(id_)
        c = self.c
        c.point("#" + id_)
        c.js("document.getElementById(%s).focus()" % json.dumps(id_))
        for _ in range(40):
            i, j = c.js("""(function(s){ var o = [].filter.call(s.options, function(x){ return !x.disabled; });
               return [o.indexOf(s.selectedOptions[0]), o.map(function(x){ return x.value; }).indexOf(%s)]; })(document.getElementById(%s))"""
                        % (json.dumps(value), json.dumps(id_)))
            if j < 0:
                raise UiError("%s has no option %r" % (id_, value))
            if i == j:
                return
            self.key("ArrowDown" if j > i else "ArrowUp")
        raise UiError("%s: could not reach %r" % (id_, value))

    def need(self, what):
        if what and self.field({"d-shape": "shape", "d-pattern": "pattern"}[what[0]]) != what[1]:
            self.pick(*what)

    def slider(self, id_):
        """Marks the slider of a box so that it can be pointed at."""
        self.c.js("(function(s){ if(s) s.id = '%s-slider'; })(document.getElementById('%s').closest('.drow').querySelector('.ux-slider'))"
                  % (id_, id_))
        return "#%s-slider" % id_

    def reset(self, id_):
        self.c.js("(function(s){ s.id = '%s-reset'; })(document.getElementById('%s').closest('.drow').querySelector('.ux-reset'))"
                  % (id_, id_))
        return "#%s-reset" % id_

    def box(self, sel):
        self.c.point(sel)
        return self.c.js("(function(r){ return [r.left, r.top, r.width, r.height]; })"
                         "(document.querySelector(%s).getBoundingClientRect())" % json.dumps(sel))

    def slide(self, id_, a, b, steps=6):
        """Drags the slider from fraction a to fraction b of its track."""
        x, y, w, h = self.box(self.slider(id_))
        self.c.drag(x + 8 + (w - 16) * a, y + h / 2, x + 8 + (w - 16) * b, y + h / 2, steps)

    # -- curves --
    def curve(self, k):
        cid, field, lo, hi = CURVES[k]
        self.show(cid)
        return "#" + cid

    def points(self, k):
        return self.c.js("window.__curveEditors.%s.profile()" % k)

    def selected(self, k):
        s = self.c.js("window.__curveEditors.%s.selected()" % k)
        return s and s["index"]

    def at(self, k, t, v):
        """Where a value of a curve is on the screen."""
        cid, _f, lo, hi = CURVES[k]
        if hi is None:
            hi = self.c.js("window.__testAmpCeilings().hi")
        x, y, w, h = self.box("#" + cid)
        return (x + (4 + t * 352) * w / 360, y + (8 + (1 - (v - lo) / (hi - lo)) * 80) * h / 100)

    def curve_button(self, k, which):
        n = {"+": 1, "-": 2}[which]
        return "#%s ~ .ux-curve-bar button:nth-child(%d)" % (CURVES[k][0], n)

    def undo(self):
        self.c.click("#undo-btn")

    def redo(self):
        self.c.click("#redo-btn")


def quiet(p):
    """Ends whatever gesture is open, so that the next one stands alone."""
    p.c.pump(0.75)


# ---- settings ----------------------------------------------------------------
def try_number(p, id_, field):
    """Everything a person does to one number. Returns a list of complaints."""
    c, bad, sel = p.c, [], "#" + id_

    def see(want, what):
        got = p.field(field)
        same = got == want if want is None or got is None else abs(got - want) < 1e-6
        if not same:
            bad.append("%s: %r, expected %r" % (what, got, want))
        problems = p.audit()
        if problems:
            bad.append("%s: %s" % (what, problems[0]))
            c.errors = []

    p.show(id_)
    lo, hi, step = c.js("(function(e){ return [+e.min, e.max === '' ? null : +e.max, +e.step || 1]; })"
                        "(document.getElementById('%s'))" % id_)
    top = hi if hi is not None else lo + 20
    whole = id_ in ("d-starpoints", "d-base", "d-brim", "d-skirt", "d-waves", "d-pwaves", "d-loop-per-turn",
                    "d-loop-waves", "d-loop-speed", "d-loop-cuff", "d-loop-dwell", "d-loop-lean", "d-hybrid-walls")
    mid = lo + (top - lo) / 2
    mid = float(round(mid)) if whole else round(mid, 2)
    start = p.field(field)
    has_slider = c.js("(function(s){ return !!s && !s.hidden; })"
                      "(document.getElementById('%s').closest('.drow').querySelector('.ux-slider'))" % id_)
    if has_slider:
        for a, b, want in ((.5, 1.2, hi), (1, -.2, lo), (0, 1.2, hi)):
            p.slide(id_, a, b)
            see(want, "slider to %s" % want)
        for want in (lo, hi):
            p.key("z", ctrl=True)               # straight after the drag, hand on the mouse
            see(want, "Ctrl+Z after a slider drag")
        for want in (lo, hi):
            p.redo()
            see(want, "Redo after a slider drag")
    p.write(sel, "%g" % mid)
    see(mid, "typed %g" % mid)
    p.write(sel, "", "Enter")
    see(None if id_ in ("d-flh", "d-lwoverride") else mid, "emptied")
    if hi is not None:
        p.write(sel, "%g" % (hi * 3 + 7))
        see(hi, "typed too much")
    p.write(sel, "%g" % (lo - 5), "Enter")
    see(lo, "typed too little")
    if not whole:
        p.write(sel, ("%.2f" % mid).replace(".", ","))
        see(mid, "typed with a comma")
    p.write(sel, "%g" % mid)
    c.click(sel)
    now = p.field(field)
    p.key("ArrowUp")
    if not abs((p.field(field) or 0) - now) > 1e-9:
        bad.append("arrow up did nothing")
    p.key("ArrowDown")
    if abs(p.field(field) - now) > step + 1e-9:
        bad.append("arrow up then down: %r, was %r" % (p.field(field), now))
    if has_slider:
        p.write(sel, "%g" % mid, "Enter")
        p.key("ArrowUp", shift=True)
        p.key("ArrowDown", shift=True)
        see(mid, "Shift+Up then Shift+Down")
        x, y = c.point(sel)
        for dy in (-120, 120):                   # one step up, one step down
            c.call("Input.dispatchMouseEvent", type="mouseWheel", x=x, y=y, deltaX=0, deltaY=dy)
            c.pump(.05)
        see(mid, "wheel up then down")
        c.pump(.45)                              # the wheel is let go
    p.write(sel, "%g" % mid)
    before = p.design()
    if c.js("(function(b){ return !b.disabled; })(document.getElementById('%s').closest('.drow').querySelector('.ux-reset'))" % id_):
        c.click(p.reset(id_))
        after = p.design()
        if p.audit():
            bad.append("reset: " + p.audit()[0])
        if after == before:
            bad.append("reset did nothing")
        if c.js("getComputedStyle(document.getElementById('%s').closest('.drow').querySelector('.ux-reset')).visibility" % id_) == "visible" \
                and not c.js("document.getElementById('%s').closest('.drow').querySelector('.ux-reset').disabled" % id_):
            bad.append("reset is still offered after a reset")
        p.key("z", ctrl=True)                    # the focus is in the box now
        if p.design() != before:
            bad.append("Ctrl+Z after reset did not bring the design back")
        see(before[field], "Ctrl+Z after reset")
    return bad, start


def group_numbers(p, setups=(None,)):
    for setup in setups:
        p.open()
        if setup:
            p.pick(*setup)
        for id_, field, _b, need in NUMBERS:
            if need == setup:
                if id_ == "d-loop-dwell":
                    p.pick("d-loop-mode", "spike")
                try:
                    bad, _s = try_number(p, id_, field)
                    T.check(not bad, "%s: slider, typing, limits, arrows, wheel, reset, undo" % id_, " | ".join(bad[:5]))
                except (UiError, JsError) as e:
                    T.check(False, id_ + " can be used", e)
    if None not in setups:
        return
    p.open()
    for text, want in (("0,45", .45), (" 0.35 ", .35), ("abc", .35)):
        p.show("d-lh")
        p.c.click("#d-lh")
        p.key("a", ctrl=True)
        p.c.call("Input.insertText", text=text)      # in one piece, as a paste gives it
        p.key("Tab")
        T.check(p.field("layer_height") == want, "pasting %r gives %g" % (text, want), p.field("layer_height"))
        p.ok("...and the box says so")


def group_numbers_more(p):
    """The settings that a star, a texture or loop fabric adds."""
    group_numbers(p, (STAR, WAVE, LOOPS))


def group_choices(p):
    c = p.c
    for id_, field, _b in SELECTS:
        p.open()
        if id_.startswith("d-loop"):
            p.pick(*LOOPS)
        p.show(id_)
        opts = c.js("[].filter.call(document.getElementById('%s').options, function(o){ return !o.disabled; }).map(function(o){ return o.value; })" % id_)
        bad, seen = [], []
        for v in opts + opts[::-1]:
            before = p.design()
            p.pick(id_, v)
            if (p.field(field) or "") != v:
                bad.append("%r not taken" % v)
            bad += p.audit()[:1]
            if p.design() != before:
                seen.append((before, p.design()))
        for before, after in seen[::-1][:6]:      # all the way back, focus still in the list
            p.key("z", ctrl=True)
            if p.design() != before:
                bad.append("undo from %r is not the design before it" % after[field])
                break
            bad += p.audit()[:1]
        for before, after in seen[-6:][:2]:
            p.key("y", ctrl=True)
            if p.design() != after:
                bad.append("redo to %r is not the design it was" % after[field])
                break
        T.check(not bad, "%s: every option there and back, undo and redo from the list" % id_, " | ".join(bad[:4]))
    p.open()
    p.pick(*WAVE)
    for id_, field, _b in TICKS + [("d-bottom", "bottom", "")]:
        bad, marks = [], []
        p.show(id_)
        for turn in range(4):
            marks.append(p.design())
            if id_ == "d-bottom":
                c.click("input[name=d-bottom][value=%s]" % ("open" if turn % 2 == 0 else "solid"))
            else:
                c.click("#" + id_)
            if p.design() == marks[-1]:
                bad.append("press %d did nothing" % (turn + 1))
            bad += p.audit()[:1]
        if p.field(field) != marks[0][field]:
            bad.append("off again is not what it was")
        for m in marks[::-1]:
            p.key("z", ctrl=True)
            if p.design() != m:
                bad.append("undo from the control itself does not go back one press")
                break
        T.check(not bad, "%s: on and off twice, undone from where the focus is" % id_, " | ".join(bad[:4]))
    # the reset arrow of a list, a tick and Bottom
    for id_, field, value in (("d-shape", "shape", "star"), ("d-pattern", "pattern", "bubbles"), ("d-nozzle", "nozzle", "0.6"),
                              ("d-basestyle", "base_style", "concentric"), ("d-palternate", "pattern_alternate", None),
                              ("d-radius-speed", "radius_speed_comp", None), ("d-bottom", "bottom", None)):
        p.open()
        if id_ == "d-palternate":
            p.pick(*WAVE)
        p.show(id_)
        d0 = p.design()
        if value:
            p.pick(id_, value)
        else:
            c.click("input[name=d-bottom][value=open]" if id_ == "d-bottom" else "#" + id_)
        d1 = p.design()
        c.pump(.05)
        c.click(p.reset(id_))
        bad = p.audit()[:2]
        if p.design() != d0:
            bad.append("reset gives %r" % p.field(field))
        p.key("z", ctrl=True)
        if p.design() != d1:
            bad.append("Ctrl+Z after it gives %r" % p.field(field))
        bad += p.audit()[:2]
        T.check(not bad and d1 != d0, "%s: reset and Ctrl+Z" % id_, " | ".join(bad))


# ---- curves ------------------------------------------------------------------
def group_curves(p):
    c = p.c
    for k in CURVES:
        T.group = "curves " + k
        cid = "#" + CURVES[k][0]
        p.open()
        p.curve(k)
        if k == "width":                        # it starts with its ends only
            T.check(c.js("document.querySelector(%s).disabled" % json.dumps(p.curve_button(k, "-"))), "- is off while there are only the ends")
            for _ in range(3):
                c.click(p.curve_button(k, "+"))
        d0 = p.design()
        first = p.points(k)
        n0 = len(first)

        # the bug the user found: + then - then + then -, by mouse, over the curve
        def go_over():                          # the way from the curve to a button
            x, y, w, h = p.box(cid)
            for i in range(9):
                c.mouse("mouseMoved", x + w * (i + .5) / 9, y + h * (.2 + .07 * i))
        bad = []
        for n in range(n0 + 1, 25):
            go_over()
            c.click(p.curve_button(k, "+"))
            if len(p.points(k)) != n:
                bad.append("+ gave %d points, expected %d" % (len(p.points(k)), n))
                break
            bad += p.audit()[:1]
        T.check(not bad and len(p.points(k)) == 24, "+ adds one point each time, up to 24", " | ".join(bad[:3]))
        T.check(c.js("document.querySelector(%s).disabled" % json.dumps(p.curve_button(k, "+"))), "+ is off at the most it can have")
        bad, trail = [], []
        for n in range(23, 1, -1):
            go_over()
            trail.append(p.points(k))
            c.click(p.curve_button(k, "-"))
            if len(p.points(k)) != n:
                bad.append("- gave %d points, expected %d" % (len(p.points(k)), n))
                break
            bad += p.audit()[:1]
        T.check(not bad and len(p.points(k)) == 2, "- takes them all away again, down to the ends", " | ".join(bad[:3]))
        bad = []
        for want in trail[::-1]:
            p.undo()
            if p.points(k) != want:
                bad.append("undo gave %d points, expected %d" % (len(p.points(k)), len(want)))
                break
        T.check(not bad, "every - is one undo step", " | ".join(bad))
        for _ in range(24 - n0):
            p.undo()
        T.check(p.design() == d0, "...and every + too: back at the first design")
        p.ok("the panel agrees with itself after that")

        for n in (3, 5):
            for b in "+" * n + "-" * n:
                c.click(p.curve_button(k, b))
            T.check(p.points(k) == first, "%d times + and then %d times - give the old curve" % (n, n), p.points(k))
        while p.design() != d0 and p.hist()["undo"]:
            p.undo()

        # fast: + and - within the same half second
        c.click(p.curve_button(k, "+"))
        mid = p.design()
        c.click(p.curve_button(k, "-"))
        p.undo()
        T.check(p.design() == mid, "undo after a quick + and - takes back the - only", len(p.points(k)))
        p.undo()
        T.check(p.design() == d0, "...and the next undo the +", len(p.points(k)))

        # a press selects, nothing else
        quiet(p)
        t, v = first[2]
        x, y = p.at(k, t, v)
        c.mouse("mouseMoved", x + 5, y + 6)
        c.mouse("mousePressed", x + 5, y + 6)
        c.mouse("mouseReleased", x + 5, y + 6)
        T.check(p.selected(k) == 2, "a press near a point selects it", p.selected(k))
        T.check(p.design() == d0, "...and does not move it", p.points(k)[2])
        go_over()
        c.click(p.curve_button(k, "-"))
        T.check(p.points(k) == first[:2] + first[3:], "- removes the point that was selected", p.points(k))
        p.undo()

        # drag out and back, past the neighbours and the edges
        lo, hi = CURVES[k][2], CURVES[k][3] or c.js("window.__testAmpCeilings().hi")
        for name, to in (("over the top", (t, hi + (hi - lo))), ("under the bottom", (t, lo - (hi - lo))),
                         ("past its neighbour", (1.2, v)), ("past the other neighbour", (-.2, v))):
            x, y = p.at(k, t, v)
            x1, y1 = p.at(k, *to)
            c.drag(x, y, x1, y1)
            p.ok("dragging a point %s stays inside the limits and in order" % name)
            T.check(p.design() != d0, "...and does move it")
            p.undo()
            T.check(p.design() == d0, "...and is one undo step", p.points(k))
        x, y = p.at(k, t, v)
        x1, y1 = p.at(k, t, lo + (hi - lo) * .5)
        c.mouse("mouseMoved", x, y)
        c.mouse("mousePressed", x, y)
        for yy in (y1, y1 + 3):
            c.call("Input.dispatchMouseEvent", type="mouseMoved", button="left", buttons=1, x=x1, y=yy)
        c.pump(.9)                              # the hand rests, button down
        c.call("Input.dispatchMouseEvent", type="mouseMoved", button="left", buttons=1, x=x1, y=y1)
        c.mouse("mouseReleased", x1, y1)
        p.undo()
        T.check(p.design() == d0, "a drag with a rest in it is still one undo step", p.points(k))

        # the ends
        for i in (0, len(first) - 1):
            x, y = p.at(k, *first[i])
            x1, y1 = p.at(k, .5, lo + (hi - lo) * .5)
            c.drag(x, y, x1, y1)
            T.check(p.points(k)[i][0] == first[i][0] and p.points(k)[i][1] != first[i][1], "an end moves up and down only", p.points(k)[i])
            p.undo()
            x, y = p.at(k, *first[i])
            c.mouse("mouseMoved", x, y)
            c.mouse("mousePressed", x, y, "right")
            c.mouse("mouseReleased", x, y, "right")
            T.check(p.design() == d0, "a right press on an end changes nothing", p.points(k))

        # double-click and right-click
        spot = {"amp": (.9, hi * .1), "sil": (.5, .6), "width": (.62, .7)}[k]
        x, y = p.at(k, *spot)

        def twice(x, y):
            for n in (1, 2):
                c.mouse("mousePressed", x, y, clicks=n)
                c.mouse("mouseReleased", x, y, clicks=n)
        c.mouse("mouseMoved", x, y)
        twice(x, y)
        q = p.points(k)
        T.check(len(q) == n0 + 1 and p.selected(k) is not None and abs(q[p.selected(k)][0] - spot[0]) < .01,
                "a double click adds a point there and selects it", q)
        c.mouse("mousePressed", x + 4, y + 3, "right")
        c.mouse("mouseReleased", x + 4, y + 3, "right")
        T.check(p.points(k) == first, "a right click removes it", p.points(k))
        p.undo()
        T.check(p.points(k) == q, "one undo brings the removed point back where it was", p.points(k))
        p.undo()
        T.check(p.design() == d0, "...and the next one takes the added point away")
        for edge in (0, 1):
            x, y, w, h = p.box(cid)
            far = lo + (hi - lo) * (.95 if abs(first[-edge][1] - hi) > (hi - lo) * .4 else .02)
            _x, yy = p.at(k, edge, far)
            xx = x + 1 if edge == 0 else x + w - 1
            c.mouse("mouseMoved", xx, yy)
            twice(xx, yy)
            p.ok("a double click at the very %s keeps the ends the ends" % ("top" if edge else "bottom"))
            q = p.points(k)
            T.check(q[0] == first[0] and q[-1] == first[-1], "...where they were", q)
            p.undo()

        # keyboard
        p.open()
        p.curve(k)
        if k == "width":
            for _ in range(3):
                c.click(p.curve_button(k, "+"))
        d0 = p.design()
        c.js("document.querySelector(%s).focus()" % json.dumps(cid))
        p.key("ArrowRight")
        for _ in range(9):
            p.key("ArrowRight")
        T.check(p.selected(k) == n0 - 1, "the right arrow stops at the last point", p.selected(k))
        for _ in range(9):
            p.key("ArrowLeft")
        T.check(p.selected(k) == 0, "the left arrow stops at the first", p.selected(k))
        p.key("ArrowRight")
        for _ in range(30):
            p.key("ArrowUp")
        T.check(abs(p.points(k)[1][1] - hi) < 1e-9, "arrow up stops at the limit", p.points(k)[1])
        for _ in range(45):
            p.key("ArrowDown")
        T.check(abs(p.points(k)[1][1] - lo) < 1e-9, "arrow down stops at the other", p.points(k)[1])
        p.ok("label, buttons, picture and request agree")
        p.key("z", ctrl=True)
        T.check(p.design() == d0, "Ctrl+Z on the curve takes the whole run back", p.points(k))
        p.key("+")
        T.check(len(p.points(k)) == n0 + 1, "+ on the keyboard adds", len(p.points(k)))
        p.key("Delete")
        T.check(p.points(k) == first, "Delete takes the same one away", p.points(k))
        for _ in range(9):
            p.key("Backspace")
        T.check(len(p.points(k)) == 2, "Backspace goes down to the ends and stops", len(p.points(k)))
        p.ok("...and says so")
        rid = "#%s-reset" % k
        x, y = p.at(k, *p.points(k)[0])
        c.drag(x, y, x, y - 9 if k == "amp" else y + 9)
        quiet(p)
        c.click(rid)
        T.check(p.points(k) == c.js("window.__designPeek('%s').def" % CURVES[k][1]), "reset gives the default curve", p.points(k))
        c.js("new Promise(function(r){ setTimeout(r, 10); })")      # the marks follow on the next tick
        T.check(k != "width" or c.text("#sec-head-more-print .ux-more-changed") == "", "...and nothing calls it changed")
        p.undo()
        T.check(len(p.points(k)) == 2, "...and can be undone", len(p.points(k)))

        # keys and the wrong button in the middle of a drag
        p.open()
        p.curve(k)
        if k == "width":
            for _ in range(3):
                c.click(p.curve_button(k, "+"))
        first = p.points(k)
        for name in ("Delete", "Ctrl+Z", "right button"):
            x, y = p.at(k, *first[-2])
            c.mouse("mouseMoved", x, y)
            c.mouse("mousePressed", x, y)
            c.call("Input.dispatchMouseEvent", type="mouseMoved", button="left", buttons=1, x=x - 6, y=y + 12)
            if name == "Delete":
                for _ in range(3):
                    p.key("Delete")
            elif name == "Ctrl+Z":
                p.key("z", ctrl=True)
            else:
                c.mouse("mousePressed", x - 6, y + 12, "right")
                c.mouse("mouseReleased", x - 6, y + 12, "right")
            for i in range(3):
                c.call("Input.dispatchMouseEvent", type="mouseMoved", button="left", buttons=1, x=x - 9 - i, y=y + 9)
            c.mouse("mouseReleased", x - 9, y + 9)
            p.ok("%s in the middle of a drag breaks nothing" % name)
            c.click(rid)
            while len(p.points(k)) < 5:
                c.click(p.curve_button(k, "+"))
            first = p.points(k)

    # the readouts follow the size of the model
    T.group = "curves"
    p.open()
    for k, id_ in (("amp", "d-height"), ("sil", "d-radius")):
        p.curve(k)
        x, y = p.at(k, *p.points(k)[2])
        c.mouse("mouseMoved", x, y)
        c.mouse("mousePressed", x, y)
        c.mouse("mouseReleased", x, y)
        p.tidy()
        was = c.text("#%s-readout" % k)
        p.show(id_)
        p.write("#" + id_, "50")
        p.curve(k)
        T.check(c.text("#%s-readout" % k) != was, "the %s readout follows %s" % (k, id_), was)


# ---- textures, printers, presets -----------------------------------------------
STYLES = ["tiedspikes", "chainmail", "fineknit", "opennet", "ribs", "zigzag", "scallops"]


def group_loops(p):
    c = p.c
    p.open()
    p.pick(*LOOPS)
    p.ok("loop fabric shows only the settings that apply")
    marks = {}
    for turn in range(2):
        for s in STYLES:
            p.pick("d-loop-style", s)
            bad = p.audit()
            d = p.design()
            if s in marks and marks[s] != d:
                bad.append("a second choice of the style gives other settings")
            marks[s] = d
            T.check(not bad, "style %s, time %d: settings, limits and request agree" % (s, turn + 1), "; ".join(bad[:3]))
    T.check(len(set((marks[s]["loop_row"], marks[s]["loop_up"], marks[s]["loop_spacing_mm"], marks[s]["loop_align"], marks[s]["loop_wave_amp"], marks[s]["loop_mode"]) for s in STYLES)) == len(STYLES),
            "no two styles come out the same")
    d = p.design()
    p.show("d-loop-spacing")
    p.write("#d-loop-spacing", "7.5")
    T.check(p.field("loop_style") == "custom", "one edit makes the style Custom")
    p.ok("...in the list too")
    p.undo()
    T.check(p.design() == d, "undo brings back the number and the style's name together", p.field("loop_style"))
    c.click(p.reset("d-loop-out")) if not c.js("document.getElementById('d-loop-out').closest('.drow').querySelector('.ux-reset').disabled") else None
    p.pick("d-loop-style", "chainmail")
    p.show("d-loop-out")
    p.write("#d-loop-out", "2")
    c.click(p.reset("d-loop-out"))
    T.check(p.field("loop_out") == .5, "reset in a changed style goes back to the style's own value", p.field("loop_out"))
    p.pick("d-pattern", "ripple")
    p.ok("another texture and back: ripple")
    p.pick("d-pattern", "loops")
    p.ok("another texture and back: loops")
    p.pick("d-loop-style", "chainmail")
    was = p.body()
    p.reload()
    now = p.body()
    now.pop("loop_per_turn", None)               # not used while there is a spacing
    was.pop("loop_per_turn", None)
    T.check(now == was, "a reload does not change what is sent", {k: (was.get(k), now.get(k)) for k in set(was) | set(now) if was.get(k) != now.get(k)})
    p.ok("...nor what is shown")


    # no spacing: the count takes over, and there must be one
    p.pick("d-loop-style", "ribs")
    d = p.design()
    p.show("d-loop-spacing")
    p.write("#d-loop-spacing", "0")
    b = p.body()
    T.check(b.get("loop_per_turn", 0) >= 1, "spacing 0 still asks for loops, by their number", (b.get("loop_spacing_mm"), b.get("loop_per_turn")))
    T.check(c.value("#d-loop-per-turn") == str(b.get("loop_per_turn")), "...and shows that number", c.value("#d-loop-per-turn"))
    p.ok("...and all agree")
    p.undo()
    T.check(p.design() == d, "...as one undo step")


def choose_printer(p, key):
    c = p.c
    c.click("#printer-combo-btn")
    c.click("#printer-combo-opt-" + key)


def group_printer(p):
    c = p.c
    p.open()
    keys = c.js("[].map.call(document.querySelectorAll('.mb-combo-option[data-key]'), function(e){ return e.dataset.key; })"
                ".filter(function(k){ return !!document.getElementById('printer-combo-opt-' + k); })")
    T.check(len(keys) > 5, "there are printers to change to", keys)
    p.pick(*LOOPS)
    p.curve("amp")
    x, y = p.at("amp", *p.points("amp")[2])
    c.drag(x, y, x, y - 60)
    p.show("d-loop-up")
    p.slide("d-loop-up", .5, 1.2)
    for key in keys + ["trident"]:
        if key == p.field("printer"):
            continue
        before = p.design()
        choose_printer(p, key)
        bad = p.audit()
        after = p.design()
        p.undo()
        if p.design() != before:
            bad.append("undo does not bring back the old printer and its numbers")
        bad += p.audit()[:2]
        p.redo()
        if p.design() != after:
            bad.append("redo is not the change")
        bad += p.audit()[:2]
        # everything to the most this machine allows, and to the least
        for id_, f in (("d-loop-up", "loop_up"), ("d-loop-row", "loop_row")):
            p.show(id_)
            p.slide(id_, .5, 1.2)
            top = p.field(f)
            p.slide(id_, 1, -.2)
            low = p.field(f)
            if not low <= top or top > c.js("+document.getElementById('%s').max" % id_) + 1e-9:
                bad.append("%s %r..%r" % (f, low, top))
            p.slide(id_, 0, 1.2)
        hi = c.js("window.__testAmpCeilings().hi")
        if hi > 0:
            p.curve("amp")
            for v in (hi * 2, -hi):
                x, y = p.at("amp", *p.points("amp")[3])
                x1, y1 = p.at("amp", .6, v)
                c.drag(x, y, x1, y1)
                if abs(p.points("amp")[3][1] - min(hi, max(0, v))) > 1e-9:
                    bad.append("curve goes to %r of %r" % (p.points("amp")[3][1], hi))
            p.undo()
        bad += p.audit()[:2]
        T.check(not bad, "%s: limits, undo, redo, sliders and curve to both ends" % key, "; ".join(bad[:4]))
    p.reload()
    p.ok("after a reload all still agree")


def group_presets(p):
    c = p.c
    p.open()
    names = c.js("[].map.call(document.getElementById('preset-select').options, function(o){ return o.value; }).filter(Boolean)")
    seen = {}
    for turn in range(2):
        for v in names:
            before = p.design()
            if turn:                             # something the preset does not mention
                p.show("d-spine")
                p.write("#d-spine", "9")
                before = p.design()
            c.choose("#preset-select", v)
            d = p.design()
            bad = p.audit()
            if v in seen and seen[v] != d:
                bad.append("the second time it is another design")
            seen[v] = d
            c.js("document.activeElement.blur()")
            p.key("z", ctrl=True)
            if p.design() != before:
                bad.append("one undo does not bring back the design before it")
            bad += p.audit()[:1]
            p.key("y", ctrl=True)
            if p.design() != d:
                bad.append("redo is not the preset")
            bad += p.audit()[:1]
            T.check(not bad, "preset %s, time %d" % (v, turn + 1), "; ".join(bad[:3]))
    # a preset brings its own layer height; the first layer has to follow
    p.open()
    p.show("d-lh")
    p.write("#d-lh", "0.2")
    p.write("#d-flh", "0.1")
    c.choose("#preset-select", names[0])
    p.ok("a preset with a thicker layer lifts the first layer into its limits")


def group_silhouette(p):
    c = p.c
    p.open()
    p.show("sil-mode-bar")
    d0 = p.design()
    for turn in (1, 2):
        for mode in ("asym", "sym"):
            c.click(".sil-mode-btn[data-silmode=%s]" % mode)
            c.pump(.3)
            bad = p.audit()
            if p.field("sil_mode") != mode or bool(p.field("sil3d")) != (mode == "asym"):
                bad.append("mode is %r" % p.field("sil_mode"))
            if c.js("document.querySelector('.sil-mode-btn[data-silmode=%s]').getAttribute('aria-pressed')" % mode) != "true":
                bad.append("the button is not marked")
            T.check(not bad, "silhouette mode %s, time %d" % (mode, turn), "; ".join(bad))
    n = p.hist()["undo"]
    c.click(".sil-mode-btn[data-silmode=sym]")
    T.check(p.hist()["undo"] == n, "the mode that is already on makes no undo step", p.hist())
    for _ in range(n):
        p.undo()
    T.check(p.design() == d0, "undo goes all the way back")
    p.ok("...with the right panel open")
    T.check(c.js("document.getElementById('cage-reset').disabled"), "Reset all points is off while there is nothing to reset")

    # the points on the model
    c.click(".sil-mode-btn[data-silmode=asym]")
    c.wait("window.__cageDebug().count > 0", 10, "the points on the model")
    c.pump(.6)
    d0 = p.design()

    def handle(n, side=True):                  # one that nothing lies in front of
        # side: left or right of the axis. The one exactly behind it points straight
        # away from the viewer, so a pull sideways says nothing about its distance.
        h = c.js("""window.__cageDebug().handles.filter(function(h, _, all){
            var mid = all.reduce(function(a, b){ return a + b.screen[0]; }, 0) / all.length;
            return h.i > 0 && h.i < 4 && (Math.abs(h.screen[0] - mid) > 40) === %s && document.elementFromPoint(h.screen[0], h.screen[1]) === window.__cageDebug().canvas; })[%d]""" % (("true" if side else "false"), n))
        return h["i"], h["j"], h["screen"][0], h["screen"][1]

    def drag_point(n, dx, dy, rest=0, side=True):
        _i, _j, x, y = handle(n, side)
        c.mouse("mouseMoved", x, y)
        c.pump(.05)
        c.mouse("mousePressed", x, y)
        for q in range(1, 7):
            c.call("Input.dispatchMouseEvent", type="mouseMoved", button="left", buttons=1, x=x + dx * q / 6, y=y + dy * q / 6)
            if q == 3 and rest:
                c.pump(rest)
        c.mouse("mouseReleased", x + dx, y + dy)
        c.mouse("mouseMoved", 400, 880)
        c.pump(.3)

    moved = lambda: sum(abs(v - 1) > 1e-6 for r in p.field("cage") or [] for v in r)
    drag_point(0, 50, 0, side=False)
    T.check(moved() == 0 and p.design() == d0, "a sideways pull on the point behind the axis does not throw it to a limit", p.field("cage"))
    drag_point(3, 50, 0)
    T.check(moved() == 1, "dragging a point on the model moves that point", moved())
    p.ok("...and the panel agrees")
    T.check(p.body().get("cage") == p.field("cage"), "...and it is sent")
    T.check(not c.js("document.getElementById('cage-reset').disabled"), "...and can be reset")
    p.undo()
    T.check(p.design() == d0, "one undo puts it back", moved())
    drag_point(3, 50, 0, rest=.9)
    p.undo()
    T.check(p.design() == d0, "...also when the hand rested in between", moved())
    drag_point(3, 900, 0)
    T.check(all(.5 <= v <= 1.5 for r in p.field("cage") for v in r), "a long pull stops at the limits", p.field("cage"))
    d1 = p.design()
    c.click("#cage-reset")
    T.check(p.design() == d0, "Reset all points gives the plain shape", moved())
    T.check(c.js("document.getElementById('cage-reset').disabled"), "...and is off afterwards")
    p.undo()
    T.check(p.design() == d1, "...and can be undone")
    p.undo()
    c.click("#cage-clear-sel")                 # the point dragged last is still selected
    for n in (1, 3):
        _i, _j, x, y = handle(n)
        c.mouse("mouseMoved", x, y)
        c.pump(.1)
        for kind in ("mousePressed", "mouseReleased"):
            c.call("Input.dispatchMouseEvent", type=kind, x=x, y=y, button="left", clickCount=1, modifiers=8)
    T.check(c.text("#cage-selcount") == "2 points selected", "Shift+click selects two points", c.js("JSON.stringify([window.__cageDebug().selection, window.__cageDebug().hover])"))
    T.check(p.design() == d0, "...without moving them", moved())
    drag_point(3, 40, 0)
    T.check(moved() == 2, "dragging one moves both", moved())
    c.click("#cage-reset-sel")
    T.check(p.design() == d0, "Reset selected puts both back", moved())
    c.click("#cage-clear-sel")
    T.check(c.text("#cage-selcount") == "No points selected" and c.js("document.getElementById('cage-clear-sel').disabled"), "Clear selection clears it")
    drag_point(3, 50, 0)
    d1 = p.design()
    p.reload()
    T.check(p.design() == d1 and c.js("document.querySelector('.sil-mode-btn[data-silmode=asym]').getAttribute('aria-pressed')") == "true",
            "a reload keeps the points and the mode")
    p.ok("...and all agree")


# ---- getting around --------------------------------------------------------------
def group_history(p):
    c = p.c
    p.open()
    T.check(p.hist()["undo"] == 0, "a new design has nothing to undo", p.hist())
    d0 = p.design()
    edits = [("d-radius", "40"), ("d-height", "80"), ("d-xytwist", "1.5")]
    trail = [d0]
    for id_, v in edits:
        p.show(id_)
        p.write("#" + id_, v)
        trail.append(p.design())
    c.click("#history-btn")
    T.check(c.js("document.querySelectorAll('#eh-list li').length") == 3, "the edit history has one line for each change",
            c.text("#eh-list"))
    T.check("twist 0->1.5" in c.js("document.querySelector('#eh-list li').textContent"), "...the newest first, with what changed",
            c.text("#eh-list"))
    p.key("Escape")
    T.check(not c.visible("#history-modal"), "Esc closes it")
    for how in ("#eh-modal-close", "#eh-modal-done"):
        c.click("#history-btn")
        c.click(how)
        T.check(not c.visible("#history-modal"), "%s closes it" % how)
    for d in trail[-2::-1]:
        p.undo()
        T.check(p.design() == d, "Undo goes back one change", p.hist())
    T.check(c.js("document.getElementById('undo-btn').disabled"), "Undo is off at the beginning")
    for d in trail[1:]:
        p.redo()
        T.check(p.design() == d, "Redo goes forward one change", p.hist())
    T.check(c.js("document.getElementById('redo-btn').disabled"), "Redo is off at the end")
    p.undo()
    p.show("d-radius")
    p.write("#d-radius", "44")
    T.check(p.hist()["redo"] == 0, "a new change ends the redo", p.hist())

    # out and back in one movement is no change
    p.open()
    x, y, w, h = p.box(p.slider("d-radius"))
    at = c.js("(function(e){ return parseFloat(getComputedStyle(e).getPropertyValue('--at')) / 100; })(document.getElementById('d-radius-slider'))")
    x0 = x + 8 + (w - 16) * at
    c.mouse("mouseMoved", x0, y + h / 2)
    c.mouse("mousePressed", x0, y + h / 2)
    for dx in (30, 60, 30, 0):
        c.call("Input.dispatchMouseEvent", type="mouseMoved", button="left", buttons=1, x=x0 + dx, y=y + h / 2)
    c.mouse("mouseReleased", x0, y + h / 2)
    T.check(p.field("radius") == 32 and p.hist()["undo"] == 0, "a slider put back where it was leaves nothing to undo", (p.field("radius"), p.hist()))

    # text being typed keeps the browser's own undo; a word in the search box too
    p.show("d-height")
    c.click("#d-height")
    p.key("ArrowUp")
    p.write("#param-search-input", "bri", end=None)
    p.key("z", ctrl=True)
    T.check(p.field("height") == 61, "Ctrl+Z in the search box leaves the design alone", p.field("height"))
    p.key("Escape")
    # a slowly typed number is one change
    p.open()
    c.click("#d-height")
    p.key("a", ctrl=True)
    for ch in "125":
        c.call("Input.dispatchKeyEvent", type="keyDown", key=ch, text=ch, windowsVirtualKeyCode=ord(ch))
        c.call("Input.dispatchKeyEvent", type="keyUp", key=ch, windowsVirtualKeyCode=ord(ch))
        c.pump(.8)
    p.key("Tab")
    p.undo()
    T.check(p.field("height") == 60, "a number typed slowly is one undo step", p.field("height"))
    p.open()
    p.show("d-height")
    now = p.field("height")
    p.write("#d-height", "%g" % now, end="Enter")
    T.check(p.hist()["undo"] == 0, "the same number typed again and Enter leaves nothing to undo", p.hist())
    p.write("#d-height", "%g" % (now + 3), end="Enter")
    T.check(p.hist()["undo"] == 1, "...and another number with Enter is one step", p.hist())
    p.undo()
    T.check(p.field("height") == now, "...that undo takes back", p.field("height"))


def group_around(p):
    c = p.c
    p.open()
    now = lambda: c.js("document.querySelector('.step-panel.active').id.slice(5)")
    d0 = p.design()
    STEPS = ["model", "texture", "print", "generate"]
    for s in STEPS + STEPS[::-1]:
        c.click(".step-item[data-step=%s]" % s)
        if now() != s or c.js("document.querySelectorAll('.step-item[aria-current]').length") != 1:
            T.check(False, "step %s opens" % s, now())
    for s in STEPS[1:]:
        c.click("#step-next")
        T.check(now() == s, "Next goes to %s" % s, now())
    T.check(not c.visible("#step-next") or c.js("document.getElementById('step-next').disabled"), "there is no Next after the last")
    for s in STEPS[-2::-1]:
        c.click("#step-back")
        T.check(now() == s, "Back goes to %s" % s, now())
    T.check(c.js("document.getElementById('step-back').disabled"), "Back is off on the first")
    c.click(".step-item[data-step=model]")
    for key, s in (("ArrowRight", "texture"), ("End", "generate"), ("ArrowRight", "generate"), ("Home", "model"), ("ArrowLeft", "model")):
        p.key(key)
        T.check(now() == s and c.js("document.activeElement.dataset.step") == s, "%s on the step bar: %s" % (key, s), now())

    heads = c.js("[].map.call(document.querySelectorAll('#design-group .sec-toggle'), function(h){ return h.id; }).filter(Boolean)")
    bad = []
    for h in heads:
        step = c.js("(document.getElementById('%s').closest('.step-panel') || {}).id" % h)
        if not step:
            continue
        p.show(h)
        for how in ("mouse", "Enter", " "):
            for _ in range(2):
                was = c.js("document.getElementById('%s').getAttribute('aria-expanded')" % h)
                if how == "mouse":
                    c.click("#" + h)
                else:
                    c.js("document.getElementById('%s').focus()" % h)
                    p.key(how)
                got, shown = c.js("(function(e){ return [e.getAttribute('aria-expanded'), document.getElementById(e.getAttribute('aria-controls')).style.display !== 'none' ? 'true' : 'false']; })(document.getElementById('%s'))" % h)
                if got == was or got != shown:
                    bad.append("%s by %s: %s -> %s, body %s" % (h, how, was, got, shown))
    T.check(not bad and len(heads) > 6, "every section opens and closes, by mouse and keys", "; ".join(bad[:4]))

    # More settings
    p.open()
    for s in ("model", "texture", "print"):
        c.click(".step-item[data-step=%s]" % s)
        c.click("#sec-head-more-" + s)
        T.check(c.visible("#sec-body-more-" + s), "More settings opens on %s" % s)
    p.reload()
    c.click(".step-item[data-step=texture]")
    T.check(c.visible("#sec-body-more-texture"), "...and is still open after a reload")
    c.click("#sec-head-more-texture")
    for turn in (1, 2):
        c.click(".ux-all input")
        T.check(c.visible("#sec-body-more-texture"), "Always show all settings opens it, time %d" % turn)
        c.click(".ux-all input")
        T.check(not c.visible("#sec-body-more-texture"), "...and off again closes it, time %d" % turn)
    T.check(p.design() == d0, "looking around changes no setting")

    # search
    box = "#param-search-input"
    p.write(box, "brim", end="Enter")
    c.pump(.1)
    T.check(c.visible("#d-brim") and now() == "model", "searching brim and Enter shows it")
    p.write(box, "wall", end=None)
    n = c.js("document.querySelectorAll('.param-search-item').length")
    p.key("ArrowDown")
    picked = c.js("[].findIndex.call(document.querySelectorAll('.param-search-item'), function(e){ return e.classList.contains('active'); })")
    p.key("ArrowUp")
    p.key("ArrowUp")
    first = c.js("[].findIndex.call(document.querySelectorAll('.param-search-item'), function(e){ return e.classList.contains('active'); })")
    T.check(n > 1 and picked == 1 and first == 0, "arrows move in the list and stop at its ends", (n, picked, first))
    p.key("Escape")
    T.check(c.value(box) == "" and not c.visible("#param-search-results"), "Esc empties the search")
    p.write(box, "print speed", end=None)
    p.write(box, "", end=None)
    c.click(".step-item[data-step=texture]")
    c.click(box)
    p.write(box, "print speed", end=None)
    p.write(box, "", end="Enter")
    T.check(now() == "texture" and not c.visible("#param-search-results"), "Enter in an emptied search goes nowhere", now())
    T.check(c.js("document.querySelector('%s').getAttribute('aria-expanded')" % box) == "false", "...and the list is announced as closed")
    p.write(box, "line width", end=None)
    x, y = c.point(".param-search-item")
    c.mouse("mouseMoved", x, y)
    c.mouse("mousePressed", x, y)
    c.mouse("mouseReleased", x, y)
    c.pump(.1)
    T.check(now() == "print" and c.visible("#d-lwoverride"), "a result can be pressed with the mouse", now())
    p.write(box, "zzzz", end=None)
    T.check(not c.visible("#param-search-results"), "no match, no list")
    c.click(".step-item[data-step=model]")
    T.check(c.value(box) == "", "a press elsewhere empties it")

    # shortcuts
    dlg = "!!document.querySelector('.ux-keys') && !document.querySelector('.ux-keys').hidden"
    for how in ("Escape", "?", "x", "outside"):
        if how == "x":
            c.click(".ux-help")
        else:
            c.js("document.activeElement.blur()")
            p.key("?", shift=True)
        T.check(c.js(dlg), "the shortcuts open")
        if how in ("Escape", "?"):
            p.key(how, shift=how == "?")
        elif how == "x":
            c.click(".ux-keys-top button")
        else:
            c.mouse("mousePressed", 5, 450)
            c.mouse("mouseReleased", 5, 450)
        T.check(not c.js(dlg), "%s closes them" % how)
    # the edge of the panel
    width = lambda: c.js("Math.round(document.getElementById('panel').getBoundingClientRect().width)")
    w0 = width()
    x, y, w, h = p.box("#splitter")
    c.drag(x + w / 2, y + h / 2, x + 60, y + h / 2)
    w1 = width()
    c.drag(x + 60, y + h / 2, x + w / 2, y + h / 2)
    T.check(w1 > w0 + 40 and abs(width() - w0) <= 2, "the panel can be made wider and back", (w0, w1, width()))
    x, y, w, h = p.box("#splitter")
    c.drag(x + w / 2, y + 200, 5, y + 200)
    lo = width()
    x, y, w, h = p.box("#splitter")
    c.drag(x + w / 2, y + 200, 1300, y + 200)
    T.check((lo, width()) == (280, 500), "...between 280 and 500", (lo, width()))
    c.js("document.getElementById('splitter').focus()")
    p.key("ArrowLeft")
    T.check(width() == 480, "...also with the arrow keys", width())
    p.reload()
    T.check(width() == 480, "...and it is remembered", width())
    p.ok("the panel still agrees with itself")


def group_generating(p):
    c = p.c
    p.open()
    p.write("#d-radius", "30")
    p.write("#d-height", "40")
    want, d = p.body(), p.design()
    c.click("#footer-generate")
    c.wait("document.getElementById('gen-btn').disabled", 5, "a run to start")
    c.click(".step-item[data-step=texture]")
    c.click(p.curve_button("amp", "+"))
    c.click(p.curve_button("amp", "-"))
    p.show("d-radius")
    p.slide("d-radius", .3, .9)
    busy = c.js("document.getElementById('gen-btn').disabled")
    p.key("z", ctrl=True)
    if busy:
        p.ok("the panel keeps working while the G-code is made")
    c.wait("!document.getElementById('gen-btn').disabled", 120, "the G-code")
    c.pump(.5)
    T.check(c.posted("/api/generate_stream") == want, "the request is the design at the moment of the press")
    c.js("window.scrollTo(0, 0)")
    if not c.visible("#step-bar"):
        c.click("#mode-viewer .mode-btn[data-mode=design]")
    p.show("d-radius")
    p.write("#d-radius", "30")
    while p.design() != d and p.hist()["undo"]:
        p.undo()
    stale = "document.getElementById('gen-btn').classList.contains('stale')"
    T.check(p.design() == d and not c.js(stale), "back at that design the G-code is up to date")
    p.redo() if p.hist()["redo"] else p.write("#d-radius", "31")
    T.check(c.js(stale) and c.text("#footer-generate") == "Generate again", "after a change it is marked as old", c.text("#footer-generate"))
    p.undo()
    T.check(not c.js(stale), "...and undo takes the mark away")

    # "Show setting" on a finding
    p.open()
    p.show("d-waves")
    p.write("#d-waves", "12")
    T.check("TOO STEEP" in c.text("#slope-read") and "err" in c.js("document.getElementById('slope-read').className"),
            "12 waves: the note says too steep", c.text("#slope-read"))
    c.click(".step-item[data-step=print]")
    c.click("#footer-generate")
    c.wait("!!document.querySelector('#gen-issues .gen-issue-jump')", 120, "a finding with a way to its setting")
    c.pump(.5)
    if not c.visible("#step-generate"):
        c.click("#mode-viewer .mode-btn[data-mode=design]")
        c.click(".step-item[data-step=generate]")
    c.click("#gen-issues .gen-issue-jump")
    c.pump(.2)
    T.check(c.visible("#amp-curve") or c.visible("#step-texture"), "Show setting goes to the waves")
    p.show("d-waves")
    p.write("#d-waves", "1")
    T.check("ok" in c.text("#slope-read") and "err" not in c.js("document.getElementById('slope-read').className"),
            "one wave: the note says ok", c.text("#slope-read"))
    p.ok("the panel agrees with itself")


# ---- fingers ---------------------------------------------------------------------
def group_phone(p):
    c = p.c
    c.size(390, 844, mobile=True)
    c.call("Emulation.setTouchEmulationEnabled", enabled=True, maxTouchPoints=5)
    try:
        c.goto("about:blank")
        c.call("Storage.clearDataForOrigin", origin=p.base, storageTypes="all")
        c.goto(p.base + "/viewer/index.html", "!!window.__zoneDebug && !!window.__curveEditors")
        p.ready()
        c.wait("!!document.getElementById('ux-scratch')", 10, "the welcome")
        tap(c, "#ux-scratch")
        c.pump(.4)
        p.ok("the panel on a phone agrees with itself")
        d0 = p.design()
        c.js("document.getElementById('d-radius').closest('.drow').querySelector('.ux-slider').id = 'd-radius-slider'")
        x, y, w, h = p.box("#d-radius-slider")
        for a, b, want in ((.3, 1.3, 80), (.98, -.3, 10)):
            swipe(c, x + 11 + (w - 22) * a, y + h / 2, x + 11 + (w - 22) * b, y + h / 2)
            T.check(p.field("radius") == want, "a finger drags the slider to %d" % want, p.field("radius"))
            p.ok("...and box, design and request follow")
        tap(c, "#undo-btn")
        tap(c, "#undo-btn")
        T.check(p.design() == d0, "each drag is one undo step", p.field("radius"))
        x, y, w, h = p.box("#d-radius-slider")
        swipe(c, x + w * .8, y + h / 2, x + w * .8 + 2, y - 150)
        T.check(p.design() == d0, "scrolling across a slider changes nothing", p.field("radius"))
        # the sheet
        size = lambda: c.js("document.body.getAttribute('data-sheet')")
        seen = [size()]
        for _ in range(3):
            tap(c, ".ux-grip")
            c.pump(.3)
            seen.append(size())
        T.check(seen == ["half", "full", "peek", "half"], "a tap on the grip goes through the three sizes", seen)
        for dy, want in ((-400, "full"), (300, "half"), (400, "peek"), (-250, "half")):
            gx, gy = c.point(".ux-grip")
            swipe(c, gx, gy, gx, gy + dy, 20)
            c.pump(.4)
            T.check(size() == want, "the sheet can be dragged to %s" % want, size())
        tap(c, ".ux-setup")
        T.check(c.visible("#printer-combo-btn"), "the top row opens printer and filament")
        tap(c, ".ux-setup")
        T.check(not c.visible("#printer-combo-btn"), "...and closes them")
        # curves
        tap(c, ".step-item[data-step=texture]")
        first = p.points("amp")
        d0 = p.design()
        for i in range(3):
            tap(c, p.curve_button("amp", "+"))
        T.check(len(p.points("amp")) == 9, "+ by finger, three times", len(p.points("amp")))
        for i in range(3):
            tap(c, p.curve_button("amp", "-"))
        T.check(p.points("amp") == first, "- by finger, three times", p.points("amp"))
        x, y = p.at("amp", *first[2])
        touch(c, "touchStart", (x + 7, y + 8))
        touch(c, "touchEnd")
        T.check(p.selected("amp") == 2 and p.points("amp") == first, "a tap selects a point without moving it", (p.selected("amp"), p.points("amp")))
        x1, y1 = p.at("amp", .5, 3)
        swipe(c, x, y, x1, y1)
        q = p.points("amp")[2]
        T.check(abs(q[0] - .5) < .02 and abs(q[1] - .95) < 1e-9, "a finger drags it, up to the limit", q)
        p.ok("...and picture, label and request follow")
        tap(c, p.curve_button("amp", "-"))
        T.check(p.points("amp") == first[:2] + first[3:], "- then removes that point", p.points("amp"))
        while p.hist()["undo"]:
            tap(c, "#undo-btn")
        T.check(p.points("amp") == first, "undo by finger goes all the way back", p.points("amp"))
        x, y, w, h = p.box("#amp-curve")
        top = c.js("document.getElementById('panel-scroll').scrollTop")
        px, py = p.at("amp", .5, .1)
        swipe(c, px, py, px, py - 120)
        c.pump(.3)
        T.check(p.points("amp") == first and c.js("document.getElementById('panel-scroll').scrollTop") != top,
                "a swipe beside the points scrolls the panel", c.js("document.getElementById('panel-scroll').scrollTop"))
    finally:
        c.call("Emulation.setTouchEmulationEnabled", enabled=False)
        c.size(1400, 900)


# ---- a random visitor --------------------------------------------------------------
class Walk:
    """Seeded random actions. After each one the panel must agree with itself,
    and undo must bring back exactly the design before the last change."""

    def __init__(self, p, seed):
        self.p, self.r = p, random.Random(seed)

    def pick_action(self):
        """An action as plain data, so that a failing walk can be played again."""
        r, p = self.r, self.p
        d = p.design()
        nums = [n for n in NUMBERS if not n[3] or d[{"d-shape": "shape", "d-pattern": "pattern"}[n[3][0]]] == n[3][1]]
        nums = [n for n in nums if self.applies(n[0])]
        kind = r.choices(["slide", "type", "arrow", "wheel", "reset", "select", "tick", "add", "remove", "drag", "key", "dbl",
                          "right", "undo", "redo", "keyundo", "hover", "printer", "preset", "curve_reset", "reload", "sil", "empty"],
                         [8, 6, 5, 3, 5, 8, 4, 8, 9, 9, 8, 3, 3, 5, 3, 5, 4, 2, 1, 1, 1, 1, 2])[0]
        k = r.choice([x for x in CURVES if x != "sil" or d["sil_mode"] != "asym"])
        n = r.choice(nums)[0]
        if kind in ("slide", "wheel"):
            n = r.choice([x[0] for x in nums if p.c.js("!!document.getElementById('%s').closest('.drow').querySelector('.ux-slider')" % x[0])])
            return [kind, n, round(r.uniform(-.1, 1.1), 2), round(r.uniform(-.1, 1.1), 2)]
        if kind == "type":
            return [kind, n, r.choice(["0", "1", "2.5", "0,3", "-1", "17", "999", "0.35", "60", "3"]), r.choice(["Tab", "Enter"])]
        if kind in ("arrow", "empty"):
            return [kind, n, r.choice(["ArrowUp", "ArrowDown"]), r.random() < .3]
        if kind == "reset":
            return [kind, n]
        if kind == "select":
            s = r.choice([x for x in SELECTS if not x[0].startswith("d-loop") or d["pattern"] == "loops"])
            s = s[0] if self.applies(s[0]) else "d-pattern"
            return [kind, s, r.choice(p.c.js("[].filter.call(document.getElementById('%s').options, function(o){ return !o.disabled; }).map(function(o){ return o.value; })" % s))]
        if kind == "tick":
            return [kind, r.choice([t[0] for t in TICKS if self.applies(t[0]) and not p.c.js("document.getElementById('%s').disabled" % t[0])] or ["sil-smooth"])]
        if kind in ("add", "remove", "curve_reset"):
            return [kind, k]
        if kind == "drag":
            return [kind, k, r.random(), round(r.random(), 2), round(r.uniform(-.3, 1.3), 2)]
        if kind == "key":
            return [kind, k, [r.choice(["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Delete", "+"]) for _ in range(r.randint(1, 5))]]
        if kind in ("dbl", "right", "hover"):
            return [kind, k, round(r.random(), 2), round(r.random(), 2)]
        if kind == "printer":
            return [kind, r.choice(["trident", "bambu_a1", "ender3", "bambu_p1s"])]
        if kind == "preset":
            return [kind, str(r.randrange(8))]
        if kind == "sil":
            return [kind, r.choice(["sym", "asym"])]
        return [kind]

    def applies(self, id_):
        return self.p.c.js("""(function(e){ for(; e && !e.classList.contains('step-panel'); e = e.parentElement)
            if(e.style.display === 'none' && !/^sec-body/.test(e.id)) return false; return true; })(document.getElementById('%s').closest('.drow, label.row'))""" % id_)

    def do(self, a):
        p, c, kind = self.p, self.p.c, a[0]
        if kind == "slide":
            p.show(a[1])
            if c.js("document.getElementById('%s').closest('.drow').querySelector('.ux-slider').hidden" % a[1]):
                return
            p.slide(a[1], a[2], a[3], 4)
        elif kind == "type":
            p.show(a[1])
            p.write("#" + a[1], a[2], a[3])
        elif kind == "empty":
            p.show(a[1])
            p.write("#" + a[1], "")
        elif kind == "arrow":
            p.show(a[1])
            c.click("#" + a[1])
            p.key(a[2], shift=a[3])
            c.pump(.45)                    # a fine step is finished when the key rests
        elif kind == "wheel":
            p.show(a[1])
            x, y = c.point("#" + a[1])
            c.click("#" + a[1])
            c.call("Input.dispatchMouseEvent", type="mouseWheel", x=x, y=y, deltaX=0, deltaY=120 if a[2] > .5 else -120)
            c.pump(.5)
        elif kind == "reset":
            p.show(a[1])
            if not c.js("document.getElementById('%s').closest('.drow').querySelector('.ux-reset').disabled" % a[1]):
                c.click(p.reset(a[1]))
        elif kind == "select":
            p.show(a[1])
            c.point("#" + a[1])
            i, j = c.js("""(function(s){ var o = [].filter.call(s.options, function(x){ return !x.disabled; });
               s.focus(); return [o.indexOf(s.selectedOptions[0]), o.map(function(x){ return x.value; }).indexOf(%s)]; })(document.getElementById('%s'))"""
                        % (json.dumps(a[2]), a[1]))
            if i != j:
                c.choose("#" + a[1], a[2])
        elif kind == "tick":
            p.show(a[1])
            c.click("#" + a[1])
        elif kind in ("add", "remove"):
            p.curve(a[1])
            b = p.curve_button(a[1], "+" if kind == "add" else "-")
            c.point("#" + CURVES[a[1]][0])
            if not c.js("document.querySelector(%s).disabled" % json.dumps(b)):
                n = len(p.points(a[1]))
                c.click(b)
                if len(p.points(a[1])) != n + (1 if kind == "add" else -1):
                    raise UiError("the button is on but does nothing")
        elif kind == "curve_reset":
            p.curve(a[1])
            c.click("#%s-reset" % a[1])
        elif kind == "drag":
            p.curve(a[1])
            q = p.points(a[1])
            lo, hi = CURVES[a[1]][2], CURVES[a[1]][3] or c.js("window.__testAmpCeilings().hi")
            x, y = p.at(a[1], *q[int(a[2] * len(q))])
            x1, y1 = p.at(a[1], a[3], lo + (hi - lo) * a[4])
            c.drag(x, y, x1, y1, 4)
        elif kind == "key":
            p.curve(a[1])
            c.js("document.querySelector('#%s').focus()" % CURVES[a[1]][0])
            for name in a[2]:
                p.key(name)
            quiet(p)                       # a run of keys ends when they rest
        elif kind in ("dbl", "right", "hover"):
            p.curve(a[1])
            x, y, w, h = p.box("#" + CURVES[a[1]][0])
            x, y = x + 1 + (w - 2) * a[2], y + 1 + (h - 2) * a[3]
            c.mouse("mouseMoved", x, y)
            for n in ((1, 2) if kind == "dbl" else (1,) if kind == "right" else ()):
                c.mouse("mousePressed", x, y, "right" if kind == "right" else "left", n)
                c.mouse("mouseReleased", x, y, "right" if kind == "right" else "left", n)
        elif kind in ("undo", "redo"):
            if not c.js("document.getElementById('%s-btn').disabled" % kind):
                c.click("#%s-btn" % kind)
        elif kind == "keyundo":
            p.key("z", ctrl=True)
        elif kind == "printer":
            if c.js("!!document.getElementById('printer-combo-opt-%s')" % a[1]):
                choose_printer(p, a[1])
        elif kind == "preset":
            c.choose("#preset-select", a[1])
        elif kind == "sil":
            p.show("sil-mode-bar")
            c.click(".sil-mode-btn[data-silmode=%s]" % a[1])
        elif kind == "reload":
            p.reload()

    def step(self, a):
        """Does one action; returns what is wrong afterwards."""
        p = self.p
        before, h0 = p.design(), p.hist()
        try:
            self.do(a)
        except UiError as e:
            return ["%s" % e]
        bad = p.audit()
        p.c.errors = []
        after, h1 = p.design(), p.hist()
        if bad:
            return bad
        if a[0] == "reload":
            # Known and without effect: the box starts at 1, a style stores 0, and
            # the server ignores this number while there is a stitch spacing.
            if before["loop_per_turn"] == 0 and after["loop_per_turn"] == 1 and before["loop_spacing_mm"] > 0:
                before = dict(before, loop_per_turn=1)
            if after != before:
                bad.append("a reload changed " + ", ".join(k for k in after if after[k] != before.get(k)))
        elif a[0] in ("undo", "keyundo") and h0["undo"]:
            if after == before:
                bad.append("undo changed nothing")
        elif a[0] == "redo" and h0["redo"]:
            if after == before:
                bad.append("redo changed nothing")
        elif a[0] not in ("undo", "redo", "keyundo"):
            if a[0] == "key" and after == before:
                pass                         # + and then Delete: two steps, no difference
            elif (after != before) != (h1["undo"] > h0["undo"]) and h1["undo"] < 50 and not (h0["redo"] and after == before):
                bad.append("design %s, undo steps %d -> %d" % ("changed" if after != before else "same", h0["undo"], h1["undo"]))
            elif after != before and h1["undo"] < 50:      # all of it back, and forward again
                for _ in range(h1["undo"] - h0["undo"]):
                    p.key("z", ctrl=True) if a[0] in ("slide", "reset", "select", "tick", "add", "remove", "drag") else p.undo()
                back = p.design()
                if back != before:
                    bad.append("undo left " + ", ".join("%s %r not %r" % (k, back[k], before.get(k)) for k in back if back[k] != before.get(k)))
                bad += p.audit()[:2]
                for _ in range(h1["undo"] - h0["undo"]):
                    p.redo()
                if p.design() != after:
                    bad.append("redo is not the design that was undone")
        return bad


def play(p, actions):
    """Plays recorded actions from a new design; the first complaint, or None."""
    p.open()
    w = Walk(p, 0)
    for i, a in enumerate(actions):
        try:
            bad = w.step(a)
        except (UiError, JsError):
            return None                      # the shortened list makes no sense
        if bad:
            return i, bad
    return None


def group_walk(p):
    done = 0
    for seed in range(OPT.seed, OPT.seed + max(1, OPT.steps // 75)):
        p.open()
        w, trail, bad = Walk(p, seed), [], []
        for _ in range(min(75, OPT.steps)):
            a = w.pick_action()
            trail.append(a)
            bad = w.step(a)
            done += 1
            if bad:
                break
        if bad:                              # leave out what is not needed for it
            short, end = list(trail), time.time() + 60
            n = max(1, len(short) // 2)
            while n and time.time() < end:
                i, cut = 0, False
                while i < len(short) - 1 and time.time() < end:
                    test = short[:i] + short[min(i + n, len(short) - 1):]
                    got = play(p, test)
                    if got and got[1][0][:14] == bad[0][:14]:     # the same complaint
                        short, cut = test[:got[0] + 1], True
                    else:
                        i += n
                n = n // 2 if not cut else min(n, max(1, len(short) // 2))
            T.check(False, "seed %d: %d actions" % (seed, len(trail)), "%s  AFTER %s" % ("; ".join(bad[:3]), json.dumps(short)))
        else:
            T.check(True, "seed %d: %d random actions, all agreed and undoable" % (seed, len(trail)))
    print("      %d steps walked" % done)


def touch(c, kind, *pts):
    c.call("Input.dispatchTouchEvent", type=kind, touchPoints=[{"x": x, "y": y} for x, y in pts])


def swipe(c, x0, y0, x1, y1, steps=8):
    touch(c, "touchStart", (x0, y0))
    for i in range(1, steps + 1):
        touch(c, "touchMove", (x0 + (x1 - x0) * i / steps, y0 + (y1 - y0) * i / steps))
        c.pump(.016)
    touch(c, "touchEnd")
    c.pump(.4)


def tap(c, sel):
    x, y = c.point(sel)
    touch(c, "touchStart", (x, y))
    touch(c, "touchEnd")
    c.pump(.35)                    # two quick taps are one double tap


def main():
    groups = {k[6:]: v for k, v in globals().items() if k.startswith("group_")}
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--only", action="append", choices=list(groups))
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--steps", type=int, default=300)
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--root", default=ROOT, help="folder of the app to test")
    global OPT
    OPT = ap.parse_args()
    if not find_chrome():
        T.skip("the whole script", "Chrome not found")
        return T.summary(0)
    t0, srv, c = time.time(), None, None
    for port in PORTS:
        try:
            srv = Server(root=OPT.root, port=port).start()
            break
        except RuntimeError:
            continue
    if not srv:
        print("FAIL  no free port in 8810-8819")
        return 1
    try:
        c = Chrome(headed=OPT.headed)
        for name in OPT.only or groups:
            T.group, t = name, time.time()
            try:
                groups[name](Panel(c, srv.base))
            except Exception as e:             # the group stops, the run goes on
                import traceback
                T.check(False, "group ran to its end", "%s: %s (line %s)" % (type(e).__name__, e, [
                    f.lineno for f in traceback.extract_tb(e.__traceback__) if f.filename.endswith("test_ui_panel.py")]))
            print("      (%s: %.0f s)" % (name, time.time() - t), flush=True)
        T.group = "server"
        out = srv.output()
        T.check("Traceback" not in out, "no server error behind the page", out[max(0, out.find("Traceback")):][:600])
    finally:
        if c:
            c.close()
        srv.stop()
    return T.summary(time.time() - t0)


if __name__ == "__main__":
    sys.exit(main())
