#!/usr/bin/env python3
"""End-to-end test of the website, used the way a visitor uses it.

    python tools/test_website.py                 everything, about two minutes
    python tools/test_website.py --only gcode    one group (repeatable)
    python tools/test_website.py --headed        visible window, slowed down
    python tools/test_website.py --shots DIR     a screenshot of each step
    python tools/test_website.py --with-browser-suite   also dev_smoke.html
    python tools/test_website.py --base-url URL  the static and landing
                                                 groups on a running site

It starts the real serve.py on a free port and drives a real Chrome (throwaway
profile) with mouse and keyboard events. Files are DOWNLOADED through the page
and read by the independent parser in web_harness.py.

Where the expected numbers come from:
  * the values typed into the page (radius, height, layer height, ...), put
    through the formulas documented in viewer/param_help.js and README;
  * PRINTERS and FILAMENTS below: the declared limits of the machine and the
    documented built-in materials, written out here so that a silent change of
    a profile turns this test red;
  * physics: extruded volume = bead width x bead height x length.
Nothing is copied from what the generator printed.

SKIP is not a pass: no Chrome skips the browser groups (the G-code is then
checked over plain HTTP), no OrcaSlicer skips the solid-base cases, and both
are counted in the last line.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from web_harness import (ROOT, Checks, Chrome, Gcode, HeightMap, Server, Stl,  # noqa: E402
                         UiError, find_chrome, http, http_json)

T = Checks()
OPT = None                       # command line options, set in main()
FIX = os.path.join(ROOT, "tools", "fixtures")

# Limits of each machine: bed, printable area, top, and the ceilings the page
# promises never to exceed. (z speed and feed in mm/s, amplitude in mm.)
PRINTERS = {
    "trident": dict(name="Voron Trident", bed=(235, 235), area=(30, 30, 208, 185),
                    z=160, zvel=25, vel=400, amp=0.95, start="PRINT_START", end="PRINT_END"),
    "bambu_a1": dict(name="Bambu Lab A1", bed=(256, 256), area=(5, 5, 251, 251),
                     z=256, zvel=30, vel=500, amp=4.0, start="G28", end="M104"),
    "creality_k1": dict(name="Creality K1 / K1C", bed=(220, 220), area=(5, 5, 215, 215),
                        z=250, zvel=15, vel=500, amp=1.0, start="START_PRINT", end="END_PRINT"),
    "creality_ender3": dict(name="Creality Ender 3 / Pro", bed=(220, 220),
                            area=(5, 5, 215, 215), z=250, zvel=5, vel=200, amp=1.0,
                            start="G28", end="M104"),
}
# Built-in materials: nozzle C, bed C, flow ratio, melt limit mm3/s.
FILAMENTS = {
    "pla": dict(label="PLA", nozzle=210, bed=60, flow=1.0, melt=15),
    "petg": dict(label="PETG", nozzle=240, bed=70, flow=0.95, melt=12),
    "abs": dict(label="ABS", nozzle=255, bed=100, flow=0.95, melt=18),
    "tpu": dict(label="TPU", nozzle=230, bed=50, flow=1.05, melt=4),
}
FILAMENT_AREA = math.pi * (1.75 / 2) ** 2
BEAD = 0.4 * 1.125               # default bead: nozzle diameter x 1.125
SQUISH = 0.75                    # first layer is 75% of the layer height
DEFAULT_AMP = [(0, 0), (.2, .3), (.4, .6), (.6, .8), (.8, .8), (1, .5)]


def lerp(points, t):
    for (a, u), (b, v) in zip(points, points[1:]):
        if t <= b:
            return u + (v - u) * (max(t, a) - a) / (b - a) if b > a else v
    return points[-1][1]


# ---- the design, computed from its own inputs --------------------------------
class Design:
    """What a set of typed values must produce. Angles run counter-clockwise
    seen from above, t is the height fraction of the wall."""

    def __init__(self, printer="trident", filament="pla", shape="circle", R=32.0,
                 H=60.0, lh=0.3, points=5, depth=0.35, twist=0.0, waves=5, ztwist=0.0,
                 amp=None, base=2, brim=0, skirt=0, speed=40.0, tex=None, tex_amp=1.0,
                 tex_waves=12, tex_bands=6, tex_twist=0.0, fade_in=0.1, spine=0.0,
                 spine_deg=0.0, oval=0.0, zone=None, width=BEAD):
        self.__dict__.update({k: v for k, v in locals().items() if k != "self"})
        self.amp = amp or DEFAULT_AMP
        self.P, self.F = PRINTERS.get(printer), FILAMENTS.get(filament)

    def outline(self, th):
        if self.shape == "star":          # tips at R, valleys at R*(1-depth)
            return self.R * (1 - self.depth * (1 - math.cos(self.points * th)) / 2)
        if self.shape == "square":        # |x|^4 + |y|^4 = R^4
            return self.R / (math.cos(th) ** 4 + math.sin(th) ** 4) ** 0.25
        return self.R

    def texture(self, th, t):
        def pattern(name, tw):
            a = self.tex_waves * th + 2 * math.pi * tw * t
            b = 2 * math.pi * self.tex_bands * t
            return {"vwave": math.sin(a), "hwave": math.sin(b),
                    "ripple": math.sin(a + b)}[name]
        fade = min(1.0, t / self.fade_in) if self.fade_in else 1.0
        d = self.tex_amp * pattern(self.tex, self.tex_twist) if self.tex else 0.0
        if self.zone:                     # (from mm, to mm, name, depth, blend mm)
            lo, hi, name, amp, blend = self.zone
            z = t * self.H
            w = max(0.0, min(1.0, (z - lo) / blend, (hi - z) / blend))
            d = d * (1 - w) + w * amp * pattern(name, 0.0)
        return fade * d

    def radius(self, th, t):
        return self.outline(th - 2 * math.pi * self.twist * t) + self.texture(th, t)

    @property
    def wall0(self):
        """Height at which the wall starts: top of the last solid layer."""
        return SQUISH * self.lh + max(0, self.base - 1) * self.lh

    def z(self, th, t):
        return (self.wall0 + t * self.H + (lerp(self.amp, t) if self.waves else 0)
                * math.sin(self.waves * th + 2 * math.pi * self.ztwist * t))

    def area(self):
        n = 2000
        return (sum(self.outline(2 * math.pi * i / n) ** 2 for i in range(n)) * math.pi / n
                * (1 + self.oval) * (1 - self.oval))


def unwind(d, wall, cx, cy):
    """[(theta, t, r, z, move)] along the wall. Lean and ovality are undone
    with the design's own numbers; theta is accumulated from the points."""
    out, th, last, t = [], 0.0, None, 0.0
    turns = d.H / d.lh
    for m in wall:
        s = d.spine * t
        x = (m.x - cx - s * math.cos(math.radians(d.spine_deg))) / (1 + d.oval)
        y = (m.y - cy - s * math.sin(math.radians(d.spine_deg))) / (1 - d.oval)
        a = math.atan2(y, x)
        if last is not None:
            th += (a - last + math.pi) % (2 * math.pi) - math.pi
        elif abs(a) > 0.1:
            th = a % (2 * math.pi)
        else:
            th = a
        last = a
        t = th / (2 * math.pi * turns)
        out.append((th, t, math.hypot(x, y), m.z, m))
    return out


# ---- checks that hold for every file -----------------------------------------
def check_machine(gc, d, label):
    """Safety, whatever the design: nothing here depends on the shape."""
    P, F = d.P, d.F
    T.check(not gc.bad and gc.moves, label + ": every move is plain finite G-code",
            gc.bad[:3])
    cmds = [c for _n, c, _a, _l in gc.cmds]
    first_e = next((m.line for m in gc.moves if m.e > 0), 0)
    rel = [n for n, c, _a, _l in gc.cmds if c == "M83"]
    T.check("M82" not in cmds and rel and rel[0] < first_e and gc.moves_e_absolute == 0,
            label + ": relative extrusion (M83 before the first extrusion, never M82)",
            "M82 at %r, M83 at %r" % ("M82" in cmds, rel[:1]))
    start = [n for n, c, _a, _l in gc.cmds if c == P["start"]]
    T.check(start and start[0] < gc.moves[0].line,
            label + ": %s homes before the first move" % P["start"], cmds[:5])

    # temperatures: Marlin commands or the arguments of the start macro
    if P["start"] == "G28":
        noz, bed = gc.heats("M104", "M109"), gc.heats("M140", "M190")
        waited = [n for n, c, _a, _l in gc.cmds if c == "M109"]
        T.check(waited and waited[0] < first_e, label + ": waits for the nozzle to heat",
                waited)
        off = [(c, a.get("S")) for _n, c, a, _l in gc.cmds if a.get("S") == 0]
        T.check(("M104", 0) in off and ("M140", 0) in off,
                label + ": heaters off at the end", off)
    else:
        line = next(l for _n, c, _a, l in gc.cmds if c == P["start"])
        noz = [float(v) for v in re.findall(r"EXTRUDER=([\d.]+)", line)]
        bed = [float(v) for v in re.findall(r"BED=([\d.]+)", line)]
        T.check(cmds[-1] == P["end"] or P["end"] in cmds[-5:],
                label + ": %s at the end" % P["end"], cmds[-3:])
    T.check(set(noz) == {float(F["nozzle"])} and set(bed) == {float(F["bed"])},
            label + ": %s temperatures %d / %d C" % (F["label"], F["nozzle"], F["bed"]),
            "nozzle %s bed %s" % (noz, bed))

    # where the head goes
    ours = [m for m in gc.moves if m.sec and ("spiral" in m.sec or "base" in m.sec
                                              or "skirt" in m.sec or "priming" in m.sec)]
    printed = [m for m in ours if m.e > 0 and m.xy > 0]
    x0, y0, x1, y1 = P["area"]
    out = [m.line for m in printed if not (x0 <= m.x <= x1 and y0 <= m.y <= y1)]
    T.check(printed and not out, label + ": all printing inside the safe area", out[:3])
    out = [m.line for m in gc.moves
           if not (0 <= m.x <= P["bed"][0] and 0 <= m.y <= P["bed"][1] and 0 <= m.z <= P["z"])]
    T.check(not out, label + ": every move is over the bed and under Z max", out[:3])
    zmin = min(m.z for m in printed)
    T.check(zmin >= 0.5 * d.lh, label + ": never lower than half a layer above the bed",
            "lowest %.3f" % zmin)

    # first own move: straight up, and no low travel across the bed
    first = ours[0]
    T.check(first.xy == 0 and first.z >= 5,
            label + ": first move is straight up, at least 5 mm",
            "xy %.2f z %.2f" % (first.xy, first.z))
    low = [m.line for m in ours if m.e <= 0 and m.xy > 2 and min(m.z, m.z0) < 5]
    T.check(not low, label + ": no low travel across the bed", low[:3])
    depth, line = HeightMap().deepest_hit(ours, 0.4 * d.lh)
    T.check(depth == 0, label + ": nozzle never enters plastic already printed",
            "%.3f mm deep at line %d" % (depth, line))

    # speeds
    zr = max((m.f / 60 * abs(m.z - m.z0) / m.length, m.line)
             for m in gc.moves if m.length > 1e-6 and m.f)
    T.check(zr[0] <= P["zvel"] * 1.0001, label + ": Z speed <= %g mm/s" % P["zvel"], zr)
    fast = max((m.f / 60, m.line) for m in gc.moves if m.f)
    T.check(fast[0] <= P["vel"], label + ": feedrate <= %g mm/s" % P["vel"], fast)
    fast = max((m.f / 60, m.line) for m in printed)
    T.check(fast[0] <= d.speed + 0.01, label + ": prints at most at the set %g mm/s" % d.speed,
            fast)
    melt = max((m.e * FILAMENT_AREA * m.f / 60 / m.length, m.line)
               for m in printed if m.length > 0.05)
    T.check(melt[0] <= F["melt"] * 1.01, label + ": flow <= %g mm3/s" % F["melt"], melt)
    return printed


def check_wall(gc, d, label):
    """The wall against the design's own formula, point by point."""
    cx, cy = d.P["bed"][0] / 2, d.P["bed"][1] / 2
    pts = unwind(d, gc.wall(), cx, cy)
    if not T.check(len(pts) > 1000, label + ": has a wall", len(pts)):
        return pts
    T.near(pts[-1][0] / (2 * math.pi), d.H / d.lh, 0.03,
           label + ": turns = height / layer height")
    r_err = max((abs(r - d.radius(th, t)), m.line) for th, t, r, _z, m in pts)
    T.check(r_err[0] <= 0.03, label + ": every wall point is on the designed outline",
            "off by %.3f mm at line %d" % r_err)
    # The first turn is laid on a flat surface and may not dip into it.
    body = [p for p in pts if p[0] > 2 * math.pi]
    z_err = max((abs(z - d.z(th, t)), m.line) for th, t, _r, z, m in body)
    T.check(z_err[0] <= 0.03, label + ": every wall point is at the designed height",
            "off by %.3f mm at line %d" % z_err)
    # Extrusion: bead width x gap to the turn below x length x flow.
    per = 2 * math.pi
    k, worst, vol, want = 0, (0.0, 0), 0.0, 0.0
    for i in range(1, len(pts)):
        th, _t, _r, z, m = pts[i]
        if th < per:
            continue
        while pts[k + 1][0] <= th - per + 1e-9:
            k += 1
        (a, _, _, za, _), (b, _, _, zb, _) = pts[k][:5], pts[k + 1][:5]
        gap = z - (za + (zb - za) * (th - per - a) / (b - a))
        gap = min(max(gap, 0.25 * d.lh), 1.5 * d.lh)
        e = d.width * gap * m.length * d.F["flow"] / FILAMENT_AREA
        vol, want = vol + m.e, want + e
        err = abs(m.e - e) / e
        if err > worst[0]:
            worst = (err, m.line)
    T.check(worst[0] <= 0.03, label + ": E of every wall move = width x gap x length x flow",
            "off by %.1f%% at line %d" % (100 * worst[0], worst[1]))
    T.near(vol / want, 1.0, 0.002, label + ": wall filament total / computed")
    return pts


def check_base(gc, d, label):
    """Solid disks: right number, right heights, right amount of plastic."""
    base = [m for m in gc.section("solid base") if m.e > 0 and m.xy > 0]
    if not d.base:
        T.check(not base, label + ": open bottom has no solid base", len(base))
        first = [m for m in gc.moves if m.e > 0 and m.xy > 0 and "p" in m.sec
                 and ("priming" in m.sec or "wall" in m.sec)]
        T.near(first[0].z, SQUISH * d.lh, 0.002, label + ": first bead height")
        return
    cx, cy = d.P["bed"][0] / 2, d.P["bed"][1] / 2
    vol = {}
    for m in base:
        x, y = (m.x - cx) / (1 + d.oval), (m.y - cy) / (1 - d.oval)
        k = (m.z - SQUISH * d.lh) / d.lh
        if math.hypot(x, y) <= d.outline(math.atan2(y, x)) + 0.05:
            if abs(k - round(k)) < 0.02:
                vol[round(k)] = vol.get(round(k), 0) + m.e * FILAMENT_AREA
        elif d.brim == 0:
            T.check(False, label + ": base stays inside the outline", "line %d" % m.line)
            return
    T.check(sorted(vol) == list(range(d.base)),
            label + ": %d solid layers, one layer height apart" % d.base, sorted(vol))
    full = d.area() * d.lh * d.F["flow"]
    for k in range(1, d.base):
        T.near(vol.get(k, 0) / full, 1.0, 0.05,
               label + ": solid layer %d plastic / (area x layer height)" % (k + 1))
    # First layer: lines 1.25x further apart but pressed flat over the gap.
    T.near(vol.get(0, 0) / (full * SQUISH / 1.25), 1.0, 0.06,
           label + ": first layer plastic / (area x layer x 0.75 / 1.25)")


# ---- the page ----------------------------------------------------------------
class App:
    """The designer page, operated by a visitor."""

    def __init__(self, c, base):
        self.c, self.base = c, base

    def open(self, fresh=True):
        if fresh:
            self.c.call("Storage.clearDataForOrigin", origin=self.base, storageTypes="all")
        self.c.reset_logs()
        self.c.goto(self.base + "/viewer/index.html", "!!window.__zoneDebug")
        self.c.wait("document.getElementById('printer-combo-label').textContent.length > 2",
                    20, "the printer list")
        if fresh:
            self.c.wait("document.getElementById('guide-modal').style.display !== 'none'",
                        10, "the first-visit guide")
            self.c.click("#guide-modal-close")
        return self

    def mode(self, name):
        """The Design / G-code Viewer switch; each side has its own copy."""
        here = "design" if name == "viewer" else "viewer"
        self.c.click("#mode-%s .mode-btn[data-mode=%s]" % (here, name))

    def step(self, name):
        if not self.c.visible(".step-item[data-step=%s]" % name):
            self.mode("design")
        self.c.click(".step-item[data-step=%s]" % name)
        self.c.wait("document.getElementById('step-%s').offsetHeight > 0" % name, 5,
                    "the %s step to open" % name)

    def show(self, id_):
        """Goes to the step holding a control and opens its section."""
        step = self.c.js("(document.getElementById(%s).closest('.step-panel') || {}).id"
                         % json.dumps(id_))
        if step:
            self.step(step.replace("step-", ""))
        if not self.c.visible("#" + id_):
            head = self.c.js("""(function(e){
              var h = [].filter.call(document.querySelectorAll('.sec-toggle[aria-controls]'), function(h){
                var b = document.getElementById(h.getAttribute('aria-controls'));
                return b && b.contains(e) && !b.offsetHeight; })[0];
              return h && h.id; })(document.getElementById(%s))""" % json.dumps(id_))
            if head:
                self.c.click("#" + head)

    def set(self, **values):
        """set(d_radius=30) types 30 into #d-radius, and so on."""
        for name, v in values.items():
            id_ = name.replace("_", "-")
            self.show(id_)
            kind = self.c.js("document.getElementById(%s).type" % json.dumps(id_))
            if kind == "select-one":
                self.c.choose("#" + id_, v)
            elif kind == "checkbox":
                self.c.tick("#" + id_, v)
            else:
                self.c.type("#" + id_, v)

    def printer(self, key):
        if not self.c.visible("#printer-combo-btn"):
            self.mode("design")
        self.c.click("#printer-combo-btn")
        self.c.click("#printer-combo-opt-" + key)

    def filament(self, key):
        if not self.c.visible("#filament-combo-btn"):
            self.mode("design")
        self.c.click("#filament-combo-btn")
        self.c.click("#filament-combo-list .mb-combo-option[data-key=%s]" % key)

    def generate(self, timeout=180):
        """Presses Generate and returns (status class, status text)."""
        self.step("generate")
        self.c.reset_logs()
        self.c.js("(document.getElementById('gcode-title') || {}).textContent = ''")
        self.c.click("#gen-btn")
        self.c.wait("""(function(){ var s = document.getElementById('gen-status');
          return !document.getElementById('gen-btn').disabled && s.textContent
                 && !/^(Starting|Mesh expired)/.test(s.textContent); })()""",
                    timeout, "Generate to finish")
        # The 3D view reads the file a moment later and may still change mode.
        self.c.wait("""!/^(safe|\\d+ (risk|warning|note))/.test(document.getElementById('gen-status').textContent)
          || !window.loadGcode || (document.getElementById('gcode-title') || {}).textContent""",
                    60, "the 3D view to load the file")
        self.c.pump(0.1)
        return (self.c.js("document.getElementById('gen-status').className"),
                self.c.js("document.getElementById('gen-status').textContent"))

    def request(self):
        return self.c.posted("/api/generate_stream")

    def save_gcode(self):
        """Downloads the G-code. Returns (file name, text)."""
        try:                       # the page moves to the viewer by itself ...
            self.c.wait("document.getElementById('dl-btn').offsetWidth", 5)
        except UiError:            # ... unless there is a risk to read first
            self.mode("viewer")
        path = self.c.download(lambda: self.c.click("#dl-btn"))
        with open(path, encoding="utf-8", newline="") as f:
            return os.path.basename(path), f.read()

    def snapshot(self):
        return self.c.js("window.__designSnapshot()")

    def issues(self):
        return self.c.js("[].map.call(document.querySelectorAll('#gen-issues .gen-issue'),"
                         " function(e){ return e.textContent; })")


def shot(c, name):
    if OPT.shots:
        os.makedirs(OPT.shots, exist_ok=True)
        c.shot(os.path.join(OPT.shots, name + ".png"))


def became(c, expr, label, timeout=5):
    """PASS as soon as `expr` is true on the page, FAIL when it never is."""
    try:
        return T.check(c.wait(expr, timeout), label)
    except UiError as e:
        return T.check(False, label, e)


def no_errors(c, label):
    T.check(not c.errors and not c.dialogs, label + ": no console errors, no alerts",
            c.errors[:3] + c.dialogs[:2])


# ---- groups ------------------------------------------------------------------
def group_static(base):
    """2. Static files."""
    types = {"/": "text/html", "/viewer/index.html": "text/html",
             "/viewer/designer.js": "javascript", "/viewer/viewer.js": "javascript",
             "/viewer/style.css": "text/css", "/css/style.css": "text/css",
             "/js/hero.js": "javascript", "/assets/brand/trident-favicon.svg": "image/svg+xml",
             "/assets/shots/02-wave-vase.webp": "image/webp",
             "/api/printers": "application/json"}
    for path, want in types.items():
        s, h, raw = http(base + path)
        T.check(s == 200 and want in h.get("Content-Type", "") and raw,
                "%s is served as %s" % (path, want), "%s %s" % (s, h.get("Content-Type")))
    s, h, _ = http(base + "/viewer")
    T.check(s in (301, 302, 308) and h.get("Location", "").endswith("/viewer/"),
            "/viewer redirects to /viewer/", "%s %s" % (s, h.get("Location")))
    hidden = ["/serve.py", "/CLAUDE.md", "/README.md", "/TEST_PLAN.md", "/render.yaml",
              "/.git/config", "/.git/HEAD", "/.gitignore", "/.claude/settings.json",
              "/trident_gcode/profile.py", "/tools/test_website.py", "/landing/index.html",
              "/regression_ref/", "/viewer/../serve.py", "/viewer/%2e%2e/serve.py",
              "/viewer/..%5cserve.py", "/assets/../../serve.py", "/examples/dome_fc.py",
              "/tools/fixtures/printers/hostile.cfg", "/viewer/.hidden", "/nothing-here"]
    leaked = []
    for path in hidden:
        s, _h, raw = http(base + path)
        if s != 404 or b"def " in raw or b"[core]" in raw:
            leaked.append("%s -> %d" % (path, s))
    T.check(not leaked, "source, docs, tests and hidden files are 404 (%d paths)" % len(hidden),
            leaked)


LANDING_JS_PIXELS = """(function(){
  var c = document.getElementById('hero-canvas');
  var d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data, n = 0;
  for(var i = 3; i < d.length; i += 4) if(d[i] > 0) n++;
  return {w: c.width, ink: n / (d.length / 4)}; })()"""
MORPH = "[].map.call(document.querySelectorAll('#morph-figure path'), function(p){ return p.getAttribute('d'); }).join('|')"


def scroll_through(c):
    """Scrolls the whole page the way a wheel would, so lazy parts load."""
    h = c.js("document.documentElement.scrollHeight")
    for y in range(0, h, 400):
        c.js("window.scrollTo({top:%d, behavior:'instant'})" % y)
        c.pump(0.08)


def group_landing(base, c):
    """1. The landing page."""
    c.media(False)
    c.size(1366, 800)
    c.reset_logs()
    c.goto(base + "/")
    c.pump(0.3)
    early = c.js(LANDING_JS_PIXELS)
    c.pump(3)
    shot(c, "landing_1366")
    hero = c.js(LANDING_JS_PIXELS)
    # It prints itself: a line that grows. Three seconds of it are plenty.
    T.check(hero["w"] > 300 and hero["ink"] > 2 * early["ink"] and hero["ink"] > 0.005,
            "the hero vase draws itself", (early, hero))

    # every link
    links = c.js("[].map.call(document.querySelectorAll('a[href]'), function(a){"
                 " return [a.id, a.getAttribute('href'), a.textContent.trim()]; })")
    T.check(len(links) >= 10, "the page has its links", len(links))
    for id_, href, text in links:
        if href.startswith("#"):
            ok = c.js("!!document.getElementById(%s)" % json.dumps(href[1:]))
            T.check(ok, "link '%s' has its target %s" % (text or id_, href))
        else:
            s, _h, raw = http(base + href) if href.startswith("/") else (0, 0, b"")
            T.check(s == 200 and b'id="gen-btn"' in raw,
                    "link '%s' opens the designer" % (id_ or text), "%s %s" % (href, s))
    c.click(".hero #hero-cta-secondary, #hero-cta-secondary")
    became(c, "Math.abs(document.getElementById('why').getBoundingClientRect().top) < 160",
           "clicking 'See how it works' scrolls to that section")

    # scroll-driven figure, reveals, counters, images
    c.js("window.scrollTo({top:0, behavior:'instant'})")
    before = c.js(MORPH)
    scroll_through(c)
    after = c.js(MORPH)
    T.check(before.count("|") >= 8 and "undefined" not in after and "NaN" not in after
            and before != after, "the flat-to-continuous figure is drawn and follows the scroll",
            after[:80])
    c.pump(1.6)
    c.js("""(async function(){ var all = document.querySelectorAll('.reveal');
      for(var i = 0; i < all.length; i++) if(+getComputedStyle(all[i]).opacity < 0.99){
        all[i].scrollIntoView({block:'center', behavior:'instant'});
        await new Promise(function(f){ setTimeout(f, 300); }); } })()""")
    c.pump(1.2)
    hiddenr = c.js("[].filter.call(document.querySelectorAll('.reveal'), function(e){"
                   " return +getComputedStyle(e).opacity < 0.99; }).length")
    T.check(hiddenr == 0, "every section appears once it was in view", hiddenr)
    bad = c.js("[].filter.call(document.images, function(i){ return !(i.complete &&"
               " i.naturalWidth > 0 && i.alt); }).map(function(i){ return i.src; })")
    T.check(not bad and c.js("document.images.length") >= 7,
            "every image loads and has a description", bad)
    c.js("document.querySelector('.count-up').scrollIntoView({block:'center'})")
    c.pump(1.6)
    counts = c.js("[].map.call(document.querySelectorAll('.count-up'), function(e){"
                  " return e.textContent.trim() === e.dataset.count; })")
    T.check(counts and all(counts), "the counters end on their number", counts)

    fails = [(q["url"], q["status"], q["failed"]) for q in c.requests.values()
             if q["failed"] or (q["status"] or 200) >= 400]
    T.check(not fails, "every file the page asks for loads", fails)
    no_errors(c, "landing")

    for w in (390, 768, 1366):
        c.size(w, 844, mobile=w < 500)
        c.goto(base + "/")
        scroll_through(c)
        over = c.js("""(function(){ var w = document.documentElement.clientWidth;
          return {page: document.documentElement.scrollWidth - w, wide: innerWidth - %d,
            out: [].filter.call(document.querySelectorAll('main p, main h1, main h2, main h3, main a, main img, header a'),
              function(e){ var r = e.getBoundingClientRect(), p = e.parentElement;
                if(!r.width) return false;
                for(; p && p !== document.body; p = p.parentElement)
                  if(/auto|scroll/.test(getComputedStyle(p).overflowX)) return false;
                return r.right > w + 1 || r.left < -1; })
              .map(function(e){ return e.tagName + ' ' + e.textContent.trim().slice(0, 30); })}; })()""" % w)
        T.check(over["page"] <= 0 and over["wide"] <= 0 and not over["out"],
                "no horizontal overflow and nothing cut off at %d px" % w, over)
        if w != 1366:
            shot(c, "landing_%d" % w)
    c.size(1366, 800)

    # claims about the app, compared with the app itself
    text = c.js("document.body.innerText").lower()
    app = App(c, base).open()
    have = c.js("""({presets: document.getElementById('preset-select').options.length - 1,
      patterns: [].filter.call(document.getElementById('d-pattern').options, function(o){
        return o.value && o.value !== 'loops'; }).map(function(o){ return o.value; }),
      loops: [].filter.call(document.getElementById('d-loop-style').options, function(o){
        return o.value !== 'custom'; }).map(function(o){ return o.value; })})""")
    T.check(have["presets"] == 8 and "one of eight presets" in text,
            "the promised eight presets exist", have["presets"])
    T.check(len(have["patterns"]) == 7 and all(p in text for p in have["patterns"]),
            "the seven named wall patterns exist", have["patterns"])
    T.check(len(have["loops"]) == 7 and all(p in text for p in have["loops"]),
            "the seven named loop styles exist", have["loops"])

    # reduced motion: the finished figure at once, nothing hidden
    c.media(True)
    c.goto(base + "/")
    c.pump(0.4)
    still = c.js(MORPH)
    a = c.js("document.getElementById('hero-canvas').toDataURL()")
    c.pump(0.6)
    T.check(a == c.js("document.getElementById('hero-canvas').toDataURL()")
            and c.js(LANDING_JS_PIXELS)["ink"] > 0.005,
            "reduced motion: the vase is drawn but does not move")
    T.check(still.count("|") >= 8 and still != before and c.js(
        "[].every.call(document.querySelectorAll('.reveal'), function(e){"
        " return +getComputedStyle(e).opacity > 0.99; })"),
        "reduced motion: finished figure and all text shown at once")
    c.media(False)

    # no JavaScript: all text readable, links work
    c.call("Emulation.setScriptExecutionDisabled", value=True)
    try:
        c.call("Page.navigate", url=base + "/")
        c.pump(1.0)
        ok = c.js("[].every.call(document.querySelectorAll('.reveal'), function(e){"
                  " return +getComputedStyle(e).opacity > 0.99; })"
                  " && document.getElementById('hero-cta-primary').offsetWidth > 0"
                  " && !document.documentElement.classList.contains('js')")
        T.check(ok, "without JavaScript all text and the main link are visible")
        # site.js rewrites these links, so the ones in the HTML are only seen here.
        dead = [h for h in c.js("[].map.call(document.querySelectorAll('a[href^=\"/\"]'),"
                                " function(a){ return a.getAttribute('href'); })")
                if http(base + h)[0] != 200]
        T.check(not dead, "without JavaScript the links to the designer work", dead)
    finally:
        c.call("Emulation.setScriptExecutionDisabled", value=False)

    # the way in, clicked
    c.goto(base + "/")
    c.click("#hero-cta-primary")
    became(c, "location.pathname === '/viewer/index.html' && !!window.__zoneDebug",
           "clicking 'Open the designer' opens the working designer", 30)


def group_nowebgl(base):
    """1 and 7. A browser that has no WebGL."""
    with Chrome(headed=OPT.headed, webgl=False) as c:
        if c.js("!!document.createElement('canvas').getContext('webgl')"):
            T.skip("no-WebGL browser", "this Chrome still offers WebGL")
            return
        c.goto(base + "/")
        c.pump(3)
        T.check(c.js(LANDING_JS_PIXELS)["ink"] > 0.005 and not c.errors,
                "landing works without WebGL", c.errors[:2])
        c.reset_logs()
        c.goto(base + "/viewer/index.html")
        c.pump(1.5)
        shot(c, "app_no_webgl")
        if any("three" in e and "ERR_" in e for e in c.errors):
            T.skip("designer without WebGL", "three.js could not be fetched: no internet")
            return
        text = c.js("document.body.innerText")
        T.check(re.search(r"webgl|3d (view|preview)[^.]*(not|unavailable|cannot)", text, re.I),
                "designer without WebGL tells the visitor what is wrong",
                "nothing on the page mentions it; errors: %s" % c.errors[:2])
        c.click("#guide-modal-close")
        app = App(c, base)
        app.set(d_height=12)
        cls, status = app.generate()
        T.check(cls == "ok", "designer without WebGL still generates", status)
        try:
            _n, text = app.save_gcode()
            T.check(Gcode(text).wall(), "... and still downloads the file")
        except UiError as e:
            T.check(False, "... and still downloads the file", e)


# The designs a visitor types in, one per printer. Together they cover every
# outline, both bottoms, all four materials, a texture, a zone, lean, ovality.
def cases():
    return [
        ("trident star", Design("trident", "pla", "star", R=30, H=24, lh=0.3, points=6,
                                depth=0.3, twist=0.25, waves=5),
         dict(d_shape="star", d_radius=30, d_height=24, d_starpoints=6, d_stardepth=0.3,
              d_xytwist=0.25)),
        ("bambu_a1 square", Design("bambu_a1", "petg", "square", R=40, H=20, lh=0.25, base=3,
                                   brim=2, skirt=1, waves=0, tex="ripple", tex_amp=1.2,
                                   tex_waves=10, tex_bands=4, speed=60),
         dict(d_shape="square", d_radius=40, d_height=20, d_lh=0.25, d_base=3, d_brim=2,
              d_skirt=1, d_waves=0, d_pattern="ripple", d_pamp=1.2, d_pwaves=10, d_pbands=4,
              d_speed=60)),
        ("creality_k1 open zone", Design("creality_k1", "tpu", "circle", R=25, H=20, lh=0.4,
                                         base=0, waves=0, fade_in=0.1, tex_waves=12,
                                         zone=(8.0, 14.0, "vwave", 1.5, 0.4)),
         dict(d_radius=25, d_height=20, d_lh=0.4, d_waves=0)),
        ("creality_ender3 leaning", Design("creality_ender3", "abs", "circle", R=30, H=30,
                                           waves=4, ztwist=1.0, spine=6, spine_deg=90,
                                           oval=0.1, speed=50),
         dict(d_radius=30, d_height=30, d_waves=4, d_ztwist=1, d_spine=6, d_spinedeg=90,
              d_ovality=0.1, d_speed=50)),
    ]


def add_zone(c, lo, hi, name, amp):
    app = App(c, "")
    app.show("zone-btn")
    c.click("#zone-btn")
    c.click("#zo-add-zone")
    row = "#zo-rows .zo-row "
    c.type(row + "[data-help-id=zo-to] input", hi)
    c.type(row + "[data-help-id=zo-from] input", lo)
    c.choose(row + "[data-help-id=zo-pattern] select", name)
    c.type(row + "[data-help-id=zo-depth] input", amp)
    c.click("#zo-modal-done")


def group_gcode(base, c):
    """3, 4 and 8. Type a design, generate, download, check the file."""
    app = App(c, base)
    for case in cases():
        try:
            one_design(app, c, *case)
        except (UiError, ValueError, TypeError, IndexError, StopIteration, KeyError) as e:
            T.check(False, case[0] + ": the whole visit worked",      # next case still runs
                    "%s: %s" % (type(e).__name__, e))


def one_design(app, c, label, d, typed):
    app.open()
    if d.printer != "trident":
        app.printer(d.printer)
    if d.filament != "pla":
        app.filament(d.filament)
    if not d.base:
        app.step("model")
        c.click("input[name=d-bottom][value=open]")
    app.set(**typed)
    if d.zone:
        add_zone(c, *d.zone[:4])
    shot(c, "design_" + d.printer)
    cls, status = app.generate()
    shot(c, "gcode_" + d.printer)
    if not T.check(cls != "err" or "warning" in status, label + ": generates", status):
        return
    name, text = app.save_gcode()
    T.check(name == "design_%s_%gmm.gcode" % (d.shape, d.H), label + ": file name", name)
    gc = Gcode(text)
    printed = check_machine(gc, d, label)
    pts = check_wall(gc, d, label)
    check_base(gc, d, label)
    check_features(gc, d, pts, label)
    check_screen(c, app, d, gc, printed, name, label)
    no_errors(c, label)


def request_for(d):
    """The same design as a plain API request, for a machine without Chrome."""
    body = {"printer": d.printer, "filament": d.filament, "shape": d.shape, "radius": d.R,
            "height": d.H, "layer_height": d.lh, "star_points": d.points,
            "star_depth": d.depth, "xy_twist": d.twist, "z_waves": d.waves,
            "z_twist": d.ztwist, "amp_profile": [list(p) for p in d.amp],
            "base_layers": d.base, "brim": d.brim, "skirt": d.skirt, "squish": SQUISH,
            "first_layer_spacing_factor": 1.25, "print_speed": d.speed, "ovality": d.oval,
            "spine_mm": d.spine, "spine_deg": d.spine_deg, "pattern": d.tex,
            "pattern_amp": d.tex_amp, "pattern_waves": d.tex_waves,
            "pattern_bands": d.tex_bands, "pattern_fade_in": d.fade_in}
    if d.zone:
        lo, hi, name, amp, blend = d.zone
        body["zone_overrides"] = [{"t_lo": lo / d.H, "t_hi": hi / d.H, "blend": blend / d.H,
                                   "pattern": name, "pattern_amp": amp}]
    return body


def group_gcode_http(base):
    """4 without a browser: the same files, asked for over HTTP."""
    for label, d, _typed in cases():
        s, j = http_json(base + "/api/generate", request_for(d))
        if T.check(s == 200 and j.get("gcode"), label + ": generates", j.get("error")):
            gc = Gcode(j["gcode"])
            check_machine(gc, d, label)
            check_features(gc, d, check_wall(gc, d, label), label)
            check_base(gc, d, label)


def check_features(gc, d, pts, label):
    """The same facts again, measured the way a person would with a ruler, so
    a mistake in the point-by-point model cannot hide."""
    turn = lambda t0: [p for p in pts if t0 <= p[1] < t0 + d.lh / d.H]
    if d.shape == "star" and not d.tex:
        for t0 in (0.0, 0.5, 0.95):
            ring = turn(t0)
            rs = [p[2] for p in ring]
            T.near(max(rs), d.R, 0.02, label + ": tip radius at %d%% height" % (100 * t0))
            T.near(min(rs), d.R * (1 - d.depth), 0.02, label + ": valley radius")
            n = len(rs)
            tips = [ring[i] for i in range(n) if rs[i] > rs[i - 1] and rs[i] >= rs[(i + 1) % n]]
            T.check(len(tips) == d.points, label + ": %d star points" % d.points, len(tips))
            # Tips turn counter-clockwise by twist x 360 degrees over the height.
            err = max(abs((math.degrees(p[0]) - 360 * d.twist * p[1] + 180 / d.points)
                          % (360 / d.points) - 180 / d.points) for p in tips)
            T.check(err < 1.6, label + ": tips turned by +%g deg at %d%% height"
                    % (360 * d.twist * t0, 100 * t0), "off by %.1f deg" % err)
    if d.shape == "square":
        # Below the texture: flat sides at R, corners at R x 2^(1/4).
        r0 = [p for p in pts if p[1] < 0.004]
        T.near(max(p[2] for p in r0), d.R * 2 ** 0.25, 0.1, label + ": corner radius")
        T.near(min(p[2] for p in r0), d.R, 0.1, label + ": side distance")
    if d.waves:
        t0 = 0.7
        ring = turn(t0)
        lift = [p[3] - d.wall0 - p[1] * d.H for p in ring]
        T.near((max(lift) - min(lift)) / 2, lerp(d.amp, t0), 0.02,
               label + ": wave height at 70%")
        T.check((max(lift) - min(lift)) / 2 <= d.P["amp"],
                label + ": wave under the printer's %g mm" % d.P["amp"])
        ups = sum(1 for i in range(len(lift)) if lift[i - 1] < 0 <= lift[i])
        T.check(ups == d.waves, label + ": %d waves around" % d.waves, ups)
    if d.tex or d.zone:
        rs = [p for p in pts if (d.zone[0] + 1 < p[1] * d.H < d.zone[1] - 1 if d.zone
                                 else p[1] > d.fade_in)]
        off = [p[2] - d.outline(p[0]) for p in rs]
        want = d.zone[3] if d.zone else d.tex_amp
        T.near(max(off), want, 0.03, label + ": texture depth outwards")
        T.near(min(off), -want, 0.03, label + ": texture depth inwards")
    if d.zone:
        rest = [abs(p[2] - d.R) for p in pts
                if not d.zone[0] - 0.02 <= p[1] * d.H <= d.zone[1] + 0.02]
        T.check(rest and max(rest) < 0.01,
                label + ": smooth outside the zone %g-%g mm" % d.zone[:2], max(rest))
    top = max(p[3] for p in pts)
    peak = max(d.z(p[0], p[1]) for p in pts)
    T.near(top, peak, 0.03, label + ": top of the print")
    skirt = [m for m in gc.section("skirt") if m.e > 0 and m.xy > 0]
    T.check(bool(skirt) == bool(d.skirt), label + ": skirt %s" % ("on" if d.skirt else "off"),
            len(skirt))
    if skirt or d.brim:
        cx, cy = d.P["bed"][0] / 2, d.P["bed"][1] / 2
        def gap(ms):
            return [math.hypot(m.x - cx, m.y - cy)
                    - d.outline(math.atan2(m.y - cy, m.x - cx)) for m in ms]
        brim = [m for m in gc.section("solid base") if m.e > 0 and m.xy > 0
                and abs(m.z - SQUISH * d.lh) < 0.001]
        reach = max(gap(brim))
        # Loops are 1.25 beads of the pressed-flat width apart.
        T.near(reach, d.brim * 1.25 * BEAD / SQUISH, 0.35, label + ": brim reach")
        if skirt:
            T.check(min(gap(skirt)) > reach + 1, label + ": skirt clear of the part",
                    "%.2f vs brim %.2f" % (min(gap(skirt)), reach))


def check_screen(c, app, d, gc, printed, name, label):
    """8. What is shown equals the request sent and the file downloaded."""
    req, snap = app.request(), app.snapshot()
    T.check(req == snap, label + ": request sent = design on screen",
            [k for k in snap if (req or {}).get(k) != snap[k]])
    T.check(c.text("#s-name").rstrip(".") in name and c.text("#gcode-title") == name,
            label + ": file name on screen", c.text("#s-name"))
    fil = sum(m.e for m in printed) / 1000
    shown = float(re.match(r"[\d.]+", c.text("#s-fil"))[0])
    T.near(shown, fil, 0.02 + 0.01 * fil + 0.025 * (d.P["start"] == "G28"),
           label + ": filament shown (m) = filament in the file")
    zs = [m.z for m in printed]
    T.near(float(re.match(r"[\d.]+", c.text("#s-height"))[0]), max(zs) - min(zs), 0.11,
           label + ": height shown = height in the file")
    T.check("ok" in c.text("#s-zrate"), label + ": Z speed shown as ok", c.text("#s-zrate"))
    app.step("generate")
    T.check(c.text("#printer-combo-label") == d.P["name"] and req["printer"] == d.printer,
            label + ": printer shown = printer used", c.text("#printer-combo-label"))
    T.check(d.F["label"] in c.text("#filament-combo-label") and req["filament"] == d.filament,
            label + ": filament shown = filament used", c.text("#filament-combo-label"))
    head = "\n".join(gc.text.splitlines()[:40])
    T.check(d.P["name"] in head, label + ": the file names the printer", head[:120])
    line = c.text("#mb-summary")
    T.check("%dx%d" % d.P["bed"] in line and "Z%d" % d.P["z"] in line
            and ("%g" % d.P["amp"]) in line, label + ": limits shown under the printer", line)
    prints = c.js("document.getElementById('stale-badge').offsetWidth > 0")
    T.check(not prints, label + ": result not marked out of date")
    app.set(d_radius=d.R + 1)
    became(c, "getComputedStyle(document.getElementById('stale-badge')).display !== 'none'",
           label + ": after a change the result is marked out of date")


def group_app(base, c):
    """3. Steps, keyboard, curve editor, save and load, reload."""
    app = App(c, base).open()
    heads = {}
    for s in ("model", "texture", "print", "generate"):
        app.step(s)
        heads[s] = c.js("[].filter.call(document.querySelectorAll('.step-panel'), function(p){"
                        " return p.offsetHeight > 0; }).map(function(p){ return p.id; })")
    T.check(all(heads[s] == ["step-" + s] for s in heads), "each step shows its own panel only",
            heads)
    app.step("model")
    seen = []
    for _ in range(3):
        c.click("#step-next")
        seen.append(c.js("document.querySelector('.step-panel[id]:not([style*=none])') && "
                         "[].filter.call(document.querySelectorAll('.step-panel'),"
                         "function(p){return p.offsetHeight>0})[0].id"))
    T.check(seen == ["step-texture", "step-print", "step-generate"], "Next walks the steps", seen)
    c.click("#step-back")
    T.check(c.visible("#step-print"), "Back goes one step back")

    # drag the 60% point of the wave curve from 0.8 down to 0.3 mm
    app.set(d_height=20, d_radius=28, d_waves=6, d_pattern="vwave", d_pamp=0.8, d_pwaves=9)
    app.show("amp-curve")
    c.point("#amp-curve")
    r = c.js("(function(e){ var r = e.getBoundingClientRect();"
             " return [r.left, r.top, r.width / e.width, r.height / e.height]; })"
             "(document.getElementById('amp-curve'))")
    at = lambda t, v: (r[0] + (4 + t * 352) * r[2], r[1] + (8 + (1 - v / 0.95) * 80) * r[3])
    c.drag(*at(0.6, 0.8), *at(0.6, 0.3))
    prof = app.snapshot()["amp_profile"]
    T.check(len(prof) == 6 and abs(prof[3][1] - 0.3) < 0.02 and abs(prof[3][0] - 0.6) < 0.01,
            "dragging a curve point sets the wave height there", prof)
    shot(c, "app_curve")
    app.generate()
    name, first = app.save_gcode()
    d = Design(R=28, H=20, waves=6, tex="vwave", tex_amp=0.8, tex_waves=9,
               amp=[tuple(p) for p in prof])
    pts = check_wall(Gcode(first), d, "dragged curve")
    ring = [p[3] - d.wall0 - p[1] * d.H for p in pts if 0.59 <= p[1] <= 0.61]
    T.near((max(ring) - min(ring)) / 2, 0.3, 0.05, "dragged curve: wave height at 60%")

    # undo / redo
    before = app.snapshot()
    app.set(d_radius=40)
    c.click("#undo-btn")
    T.check(app.snapshot() == before, "Undo restores the design",
            app.snapshot().get("radius"))
    c.click("#redo-btn")
    T.check(app.snapshot()["radius"] == 40, "Redo applies it again")
    c.click("#undo-btn")

    # save, wipe the browser, load: same request, same bytes
    app.step("generate")
    path = c.download(lambda: c.click("#save-design"))
    T.check(os.path.basename(path) == "trident_design_circle_20mm.trident",
            "Save design: file name", os.path.basename(path))
    with open(path, "rb") as f:
        saved = f.read()
    with tempfile.TemporaryDirectory(prefix="webtest_") as tmp:
        keep = os.path.join(tmp, "mine.trident")
        with open(keep, "wb") as f:
            f.write(saved)
        app.open()
        T.check(app.snapshot() != before, "a wiped browser starts with the default design")
        c.files("#load-design-file", keep)
        c.wait("window.__designSnapshot().radius === 28", 10, "the loaded design")
        if c.visible("#eh-modal-done"):
            c.click("#eh-modal-done")
    T.check(app.snapshot() == before, "Load design: the same request",
            [k for k in before if app.snapshot().get(k) != before[k]])
    app.generate()
    name2, second = app.save_gcode()
    T.check(name2 == name and second == first, "Load design: byte-identical G-code",
            diff(first, second))
    no_errors(c, "save and load")

    # reload: the page offers the last session
    c.reload("!!window.__zoneDebug")
    c.wait("document.getElementById('sr-continue').offsetWidth > 0", 10, "the session question")
    shot(c, "app_session")
    c.click("#sr-continue")
    T.check(app.snapshot() == before, "Reload and continue: the same request")
    c.reload("!!window.__zoneDebug")
    c.wait("document.getElementById('sr-new').offsetWidth > 0", 10, "the session question")
    c.click("#sr-new")
    T.check(app.snapshot()["radius"] == 32 and app.snapshot()["height"] == 60,
            "Reload and start new: the default design", app.snapshot()["radius"])

    # every preset generates a file that is safe for the printer
    names = c.js("[].map.call(document.getElementById('preset-select').options,"
                 " function(o){ return [o.value, o.textContent]; }).slice(1)")
    for value, title in names:
        c.choose("#preset-select", value)
        s, j = http_json(base + "/api/generate", app.snapshot())
        if T.check(s == 200 and j.get("gcode"), "preset %s generates" % title,
                   j.get("error")):
            gc = Gcode(j["gcode"])
            P = PRINTERS["trident"]
            printed = [m for m in gc.moves if m.e > 0 and m.xy > 0]
            zr = max(m.f / 60 * abs(m.z - m.z0) / m.length for m in gc.moves
                     if m.length > 1e-6 and m.f)
            x0, y0, x1, y1 = P["area"]
            T.check(not gc.bad and gc.rel_e and gc.moves_e_absolute == 0
                    and all(x0 <= m.x <= x1 and y0 <= m.y <= y1 and 0.1 < m.z <= P["z"]
                            for m in printed) and zr <= P["zvel"] * 1.0001,
                    "preset %s: relative E, in the safe area, Z speed ok" % title,
                    "z speed %.2f" % zr)
    no_errors(c, "presets")


def diff(a, b):
    for i, (x, y) in enumerate(zip(a.splitlines(), b.splitlines()), 1):
        if x != y:
            return "line %d: %r / %r" % (i, x, y)
    return "lengths %d / %d" % (len(a), len(b))


def mesh_info(c):
    return {k: c.text("#mesh-" + k) for k in ("name", "tris", "size", "height")}


def group_stl(base, c):
    """5. STL in, STL out."""
    app = App(c, base).open()
    cyl = os.path.join(ROOT, "examples", "cylinder.stl")       # r 25, 40 high
    star = os.path.join(ROOT, "examples", "star_prism.stl")    # tips 28, 45 high
    with open(cyl, "rb") as f:
        src = Stl(f.read())
    app.step("model")
    c.files("#load-design-file", cyl)
    c.wait("document.getElementById('mesh-info').offsetHeight > 0", 20, "the mesh panel")
    info = mesh_info(c)
    size = [src.hi[k] - src.lo[k] for k in range(3)]
    nums = [float(v) for v in re.findall(r"[\d.]+", info["size"])]
    T.check("cylinder" in info["name"] and int(re.sub(r"\D", "", info["tris"])) == len(src.tris)
            and all(abs(a - b) < 0.1 for a, b in zip(nums, size))
            and abs(float(re.match(r"[\d.]+", info["height"])[0]) - 40) < 0.05,
            "the page shows the model's own size", info)
    T.check(c.js("document.getElementById('mesh-mode-planar').checked"),
            "an upload starts as 'Print as base'")
    c.click("#mesh-mode-texture")
    app.set(mesh_lh=0.4, d_height=30)       # Height stretches the model in Z
    shot(c, "stl_wrap")
    cls, status = app.generate()
    if T.check(cls != "err" or "warning" in status, "STL wrap around: generates", status):
        name, text = app.save_gcode()
        gc = Gcode(text)
        req = app.request()
        T.check(req.get("mode") == "mesh_texture" and req["layer_height"] == 0.4,
                "STL wrap around: request sent", (req.get("mode"), req.get("layer_height")))
        d = Design(R=25, H=30, lh=0.4, waves=0)
        check_machine(gc, d, "STL wrap around")
        cx, cy = 117.5, 117.5
        rs = [math.hypot(m.x - cx, m.y - cy) for m in gc.wall()]
        # A 100-sided cylinder: between the inscribed and the true radius.
        T.check(rs and 24.9 < min(rs) and max(rs) < 25.02,
                "STL wrap around: the wall follows the 25 mm outline",
                "%.3f..%.3f" % (min(rs), max(rs)) if rs else "no wall")
        wall = gc.wall()
        T.near(max(m.z for m in wall) - min(m.z for m in wall), 30, 0.4 + 0.5,
               "STL wrap around: the wall is as high as the Height typed")

    # replace, then clear
    app.step("model")
    c.files("#load-design-file", star)
    c.wait("/star/.test(document.getElementById('mesh-name').textContent)", 20,
           "the second model")
    T.near(float(re.match(r"[\d.]+", c.text("#mesh-height"))[0]), 45, 0.05,
           "a second STL replaces the first: height")
    c.click("#mesh-mode-texture")
    cls, status = app.generate()
    _n, text = app.save_gcode()
    with open(star, "rb") as f:             # printed with its box centred on the bed
        src = Stl(f.read())
    ox, oy = ((src.lo[k] + src.hi[k]) / 2 for k in (0, 1))
    rs = [math.hypot(m.x - 117.5 + ox, m.y - 117.5 + oy) for m in Gcode(text).wall()]
    T.check(rs and 27.5 < max(rs) < 28.05 and 13.9 < min(rs) < 14.6,
            "the replaced STL is the one printed: tips 28, valleys 14",
            "%.2f..%.2f" % (min(rs), max(rs)) if rs else status)

    # bad files leave the good one in place
    bad = os.path.join(FIX, "meshes", "nan_binary.stl")
    with tempfile.TemporaryDirectory(prefix="webtest_") as tmp:
        junk = os.path.join(tmp, "holiday.stl")
        with open(junk, "wb") as f:
            f.write(b"this is not a model\n" * 20)
        for path, what in ((junk, "a text file"), (bad, "a model with NaN points")):
            app.step("model")
            c.files("#load-design-file", path)
            c.wait("/fail|not|invalid|error/i.test(document.getElementById('stl-status').textContent)",
                   20, "a message about " + what)
            T.check(c.visible("#stl-status") and len(c.text("#stl-status")) > 15,
                    "%s named .stl is refused with a message" % what, c.text("#stl-status"))
            T.check("Traceback" not in c.text("#stl-status"), "the message is readable")
    snap = app.snapshot()
    T.check(("star" in c.text("#mesh-name")) == bool(snap.get("mesh_id")),
            "after a refused file, the screen and the request still agree",
            (c.text("#mesh-name"), snap.get("mesh_id")))
    if c.visible("#mesh-clear"):
        c.click("#mesh-clear")
    snap = app.snapshot()
    T.check(not c.visible("#mesh-info") and not snap.get("mesh_id")
            and not snap.get("mesh_base_id") and snap.get("mode") != "mesh_texture",
            "Clear returns to the plain design", snap.get("mode"))

    # export: a closed solid of the designed size
    app.open()
    app.set(d_shape="star", d_radius=30, d_height=24, d_starpoints=5, d_stardepth=0.35,
            d_xytwist=0.5)
    app.step("generate")
    path = c.download(lambda: c.click("#export-stl-btn"))
    with open(path, "rb") as f:
        stl = Stl(f.read())
    T.check(path.endswith(".stl") and len(stl.tris) > 1000, "Export STL downloads a model",
            os.path.basename(path))
    T.check(stl.open_edges() == 0, "Export STL is watertight", stl.open_edges())
    # Twist by half a turn: some tip passes every side, so the box is 2R.
    T.check(all(abs(abs(v) - 30) < 0.1 for v in
                (stl.hi[0] - (stl.hi[0] + stl.lo[0]) / 2, (stl.hi[1] - stl.lo[1]) / 2)),
            "Export STL is 60 mm wide", (stl.lo, stl.hi))
    T.near(stl.hi[2] - stl.lo[2], 24, 0.31, "Export STL height")
    d = Design(shape="star", R=30, H=24, points=5, depth=0.35)
    T.near(stl.volume() / (d.area() * (stl.hi[2] - stl.lo[2])), 1.0, 0.01,
           "Export STL volume / (outline area x height), facing out")


GOOD_CFG = """[stepper_x]
position_min: 0
position_max: 180
[stepper_y]
position_min: 0
position_max: 180
[stepper_z]
position_min: 0
position_max: 90
[extruder]
nozzle_diameter: 0.4
filament_diameter: 1.75
max_temp: 250
[heater_bed]
max_temp: 80
[printer]
kinematics: cartesian
max_velocity: 150
max_accel: 1000
max_z_velocity: 4
max_z_accel: 50
[gcode_macro START_PRINT]
gcode:
    M140 S{bed_temp:.0f}
    G28
    M190 S{bed_temp:.0f}
    M104 S{nozzle_temp:.0f}
    M109 S{nozzle_temp:.0f}
    M83
    G92 E0
    G1 Z5 F200
[gcode_macro END_PRINT]
gcode:
    M104 S0
    M140 S0
    M84
"""


def group_printers(base, c):
    """6. Import a printer; basic and custom filaments."""
    app = App(c, base).open()
    with tempfile.TemporaryDirectory(prefix="webtest_") as tmp:
        cfg = os.path.join(tmp, "small.cfg")
        with open(cfg, "w") as f:
            f.write(GOOD_CFG)
        c.click("#printer-add-btn")
        c.files("#pm-file", os.path.join(FIX, "printers", "hostile.cfg"))
        c.wait("document.getElementById('pm-stage-review').offsetHeight > 0 || "
               "document.getElementById('pm-parse-error').offsetHeight > 0", 20,
               "the answer to hostile.cfg")
        shot(c, "import_hostile")
        c.pump(0.6)
        T.check(c.js("document.getElementById('pm-save-btn').disabled") is True
                or not c.visible("#pm-save-btn"),
                "hostile.cfg cannot be saved",
                c.text("#pm-report")[:300])
        said = c.text("#pm-report") + c.text("#pm-parse-error")
        T.check(re.search(r"nozzle", said, re.I) and len(said) > 40,
                "hostile.cfg: the page says why", said[:200])
        c.click("#pm-cancel-btn")
        s, j = http_json(base + "/api/printers")
        T.check(c.text("#printer-combo-label") == "Voron Trident",
                "the refused printer is not selected", c.text("#printer-combo-label"))

        c.click("#printer-add-btn")
        c.files("#pm-file", cfg)
        c.wait("document.getElementById('pm-stage-review').offsetHeight > 0", 20, "the review")
        c.type("#pm-name", "Tiny Test")
        shot(c, "import_good")
        c.wait("!document.getElementById('pm-save-btn').disabled", 10,
               "Next to be possible; page says: ")
        c.click("#pm-save-btn")
        c.wait("document.getElementById('pm-stage-clearance').offsetHeight > 0", 10,
               "the clearance step")
        c.type("#pm-clearance-input", 0.5)
        c.click("#pm-save-btn")
        c.wait("document.getElementById('printer-modal').style.display === 'none'", 15,
               "the printer to be saved; page says: ")
    T.check("Tiny Test" in c.text("#printer-combo-label"), "the imported printer is selected",
            c.text("#printer-combo-label"))
    line = c.text("#mb-summary")
    T.check("180x180" in line and "Z90" in line and "0.5" in line,
            "its own limits are shown", line)
    app.set(d_height=20, d_radius=28)
    cls, status = app.generate()
    if T.check(cls != "err" or "warning" in status, "imported printer: generates", status):
        _n, text = app.save_gcode()
        gc = Gcode(text)
        lift = [(round(m.f / 60 * abs(m.z - m.z0) / m.length, 3), m.line, m.sec)
                for m in gc.moves if m.length > 1e-6 and m.f]
        end = gc.wall()[-1].line
        own = max(v for v in lift if "spiral" in v[2] and v[1] <= end)
        T.check(3 < own[0] <= 4.0004, "its 4 mm/s Z limit is reached and kept by the toolpath",
                own)
        T.check(max(lift)[0] <= 4.0004, "its 4 mm/s Z limit holds for every move in the file",
                "%g mm/s at line %d (%s)" % max(lift))
        T.check(max(m.f for m in gc.moves if m.f) <= 150 * 60, "its 150 mm/s feed limit is used")
        wall = gc.wall()
        cx = (max(m.x for m in wall) + min(m.x for m in wall)) / 2
        T.near(cx, 90, 0.05, "the part is in the middle of its 180 mm bed")
        d = Design(R=28, H=20, amp=[(t, min(v, 0.5)) for t, v in DEFAULT_AMP])
        d.P = dict(PRINTERS["trident"], bed=(180, 180))
        pts = unwind(d, wall, 90, 90)
        dev = max(abs(p[3] - d.wall0 - p[1] * d.H) for p in pts)
        T.check(0.4 < dev <= 0.501, "waves are cut to its 0.5 mm limit", "%.3f" % dev)
    app.set(d_height=100)
    cls, status = app.generate()
    T.check(cls == "err" and "90" in status, "taller than its 90 mm is refused, with the number",
            status)
    app.set(d_height=20)

    # filaments: custom, saved in this browser
    app.printer("trident")
    app.filament("petg")
    c.click("#filament-edit-btn")
    c.type("#d-nozzletemp", 251)
    c.type("#d-bedtemp", 83)
    c.type("#fm-custom-name", "Shop PETG")
    c.click("#fm-save-custom-btn")
    c.pump(0.3)
    c.click("#fm-modal-done")
    T.check("Shop PETG" in c.text("#filament-combo-label"), "a custom filament is selected",
            c.text("#filament-combo-label"))
    for when in ("after saving", "after a reload"):
        app.generate()
        _n, text = app.save_gcode()
        start = next((l for l in text.splitlines() if l.startswith("PRINT_START")), "")
        T.check("EXTRUDER=251" in start and "BED=83" in start,
                "custom filament temperatures in the file " + when, start)
        d = Design(filament="petg", R=28, H=20)
        d.F = dict(FILAMENTS["petg"])
        wall = Gcode(text).wall()
        e = sum(m.e for m in wall)
        want = sum(m.length for m in wall) * BEAD * 0.3 * 0.95 / FILAMENT_AREA
        T.near(e / want, 1.0, 0.02, "custom filament keeps PETG's flow 0.95 " + when)
        if when == "after saving":
            c.reload("!!window.__zoneDebug")
            c.wait("document.getElementById('sr-continue').offsetWidth > 0", 10,
                   "the session question")
            c.click("#sr-continue")
    # A value over the printer's limit is brought down to it, never sent on.
    s, j = http_json(base + "/api/generate", dict(app.snapshot(), nozzle_temp=400, bed_temp=200))
    start = next((l for l in j.get("gcode", "").splitlines() if l.startswith("PRINT_START")), "")
    T.check(s >= 400 or ("EXTRUDER=300" in start and "BED=120" in start),
            "temperatures over the printer's 300 / 120 C never reach the file", (s, start))


def group_errors(base, c):
    """7. Things go wrong: a clear message, and the page still works."""
    app = App(c, base).open()

    def works_again(label, **v):
        app.set(**v)
        cls, status = app.generate()
        T.check(cls != "err" or "warning" in status, label + ": works again afterwards", status)

    app.set(d_radius=80, d_height=12)
    cls, status = app.generate()
    shot(c, "error_too_wide")
    T.check(cls == "err" and "80" in status and "safe print area" in status,
            "too wide: the message has the size and the reason", status)
    T.check(not c.visible("#dl-btn"), "too wide: nothing to download")
    works_again("too wide", d_radius=28)

    # 0.8 mm waves, 12 around, on 20 mm: slope 0.8 x 12 / 20 = 0.48, over the
    # printer's 0.25. That is a warning: it generates, and it must be read.
    app.set(d_waves=12, d_radius=20, d_height=20)
    cls, status = app.generate()
    app.step("generate")
    s, j = http_json(base + "/api/generate", app.snapshot())
    rows = app.issues()
    T.check(cls == "err" and "warning" in status and any("slope" in i.lower() for i in j["issues"]),
            "too steep waves: a warning, not silence", (status, j.get("issues")))
    T.check(len(rows) == len(j["issues"]) and all(any(i[:60] in r for r in rows)
                                                  for i in j["issues"]),
            "every warning of the server is shown", (rows, j["issues"]))
    works_again("too steep waves", d_waves=5, d_radius=28, d_height=12)

    app.printer("creality_k1")
    s, j = http_json(base + "/api/generate", dict(app.snapshot(), printer="trident", height=300))
    T.check(j.get("error") and "160" in j["error"] and "gcode" not in j,
            "too tall: refused with the printer's 160 mm", j.get("error"))
    # 159.7 mm of wall fits on its own; the solid layers and the wave on top do not.
    s, j = http_json(base + "/api/generate",
                     dict(app.snapshot(), printer="trident", height=159.7))
    T.check("160" in j.get("error", "") and "gcode" not in j,
            "too tall only with base and wave: refused too", j.get("error"))
    app.printer("trident")

    # a wave deep enough to reach the bed: the file must stay above it
    body = dict(app.snapshot(), base_layers=0, amp_profile=[[0, .95], [1, .95]], z_waves=3)
    s, j = http_json(base + "/api/generate", body)
    T.check("bed" in j.get("error", "") and "gcode" not in j,
            "a wave deeper than the first layer is refused, naming the bed", j.get("error"))
    s, j = http_json(base + "/api/generate", dict(body, amp_profile=[[0, .2], [1, .2]]))
    low = min([m.z for m in Gcode(j.get("gcode", "")).moves if m.e > 0] or [0])
    T.check(low >= SQUISH * 0.3 - 1e-6, "a small wave on the first turn stays above the bed", low)
    for bad in (b'{"height": NaN}', b'{"radius": Infinity}', b'{"height": 1e999}', b"[1", b"[]"):
        s, _h, raw = http(base + "/api/generate", bad)
        T.check(400 <= s < 500 and b"error" in raw and b"Traceback" not in raw,
                "request %s is refused" % bad.decode(), (s, raw[:80]))

    # a filament this browser does not have (a design from a colleague)
    with tempfile.TemporaryDirectory(prefix="webtest_") as tmp:
        p = os.path.join(tmp, "theirs.json")
        with open(p, "w") as f:
            json.dump({"radius": 25, "height": 12, "filament": "custom_their_pla"}, f)
        c.files("#load-design-file", p)
        c.wait("window.__zoneDebug && document.getElementById('d-radius').value === '25'", 10,
               "the loaded design")
    c.pump(0.3)
    if c.visible("#eh-modal-done"):
        c.click("#eh-modal-done")
    cls, status = app.generate()
    said = status + " " + c.text("#filament-notice")
    T.check(cls == "err" and "filament" in said.lower() and "their" in said.lower()
            and not c.visible("#dl-btn"), "unknown filament: named, nothing generated", said)
    s, j = http_json(base + "/api/generate", {"filament": "nosuch", "height": 12})
    T.check("nosuch" in j.get("error", "") and "gcode" not in j,
            "unknown filament: the server refuses too", j.get("error"))
    app.filament("pla")
    works_again("unknown filament", d_height=12)

    # the server is stopped in the middle of a request, then comes back
    srv = Server().start()
    app = App(c, srv.base).open()
    app.set(d_height=140, d_lh=0.2)
    app.step("generate")
    c.click("#gen-btn")
    c.wait("document.getElementById('gen-btn').disabled", 5, "the request to start")
    c.pump(0.4)
    busy = c.js("document.getElementById('gen-btn').disabled")
    srv.stop()
    T.check(busy, "the server was stopped while it was working")
    c.wait("!document.getElementById('gen-btn').disabled", 20, "the page to notice")
    shot(c, "error_server_stopped")
    cls, status = (c.js("document.getElementById('gen-status').className"),
                   c.text("#gen-status"))
    T.check(cls == "err" and re.search(r"server|connection|network|stream|fetch", status, re.I)
            and not c.visible("#dl-btn"), "server stopped: the page says so", status)
    app.set(d_height=12, d_lh=0.3)
    cls, status = app.generate()
    T.check(cls == "err" and re.search(r"server|connection|network|fetch", status, re.I),
            "server still down: the page says so", status)
    T.check("TypeError" not in status, "server down: said in plain words", status)
    with Server(port=srv.port) as _again:
        cls, status = app.generate()
        T.check(cls != "err" or "warning" in status, "server back: the same page works", status)

    # the server is busy with somebody else's job
    # One job at a time and half a second of patience instead of five, so that
    # one long job is certain to outlast it.
    with Server(env={"TRIDENT_MAX_CONCURRENT_JOBS": "1"},
                run="import serve; serve.JOB_WAIT_S = 0.5; raise SystemExit(serve.main())") as one:
        app = App(c, one.base).open()
        app.set(d_height=12)
        other = threading.Thread(target=http_json, daemon=True, args=(
            one.base + "/api/generate",
            {"height": 140, "layer_height": 0.2, "pattern": "ripple"}))
        other.start()
        time.sleep(0.5)
        cls, status = app.generate()
        shot(c, "error_busy")
        T.check(cls == "err" and "busy" in status.lower() and "again" in status.lower(),
                "server busy: the page says to try again", (cls, status))
        other.join(90)
        cls, status = app.generate()
        T.check(cls != "err" or "warning" in status, "server free: works again", status)


def group_orca(base, c):
    """Solid base through the real OrcaSlicer."""
    s, j = http_json(base + "/api/orca_status")
    if not (j.get("available") or j.get("ok") or j.get("found")):
        T.skip("solid base, parametric", "OrcaSlicer not found: %s" % j)
        T.skip("solid base, STL", "OrcaSlicer not found")
        return
    app = App(c, base).open()
    app.set(d_radius=25, d_height=20, d_hybrid_height=6)
    cls, status = app.generate(300)
    shot(c, "orca_parametric")
    if T.check(cls != "err" or "warning" in status, "solid base: generates", status):
        _n, text = app.save_gcode()
        check_hybrid(Gcode(text), "solid base", 25.0, 6.0, 20.0)
    # an STL printed solid, then the wall on top
    app.open()
    c.files("#load-design-file", os.path.join(ROOT, "examples", "cylinder.stl"))
    c.wait("document.getElementById('mesh-info').offsetHeight > 0", 20, "the mesh panel")
    app.set(d_height=15, d_radius=25)
    cls, status = app.generate(300)
    shot(c, "orca_stl")
    if T.check(cls != "err" or "warning" in status, "STL as base: generates", status):
        _n, text = app.save_gcode()
        check_hybrid(Gcode(text), "STL as base", 25.0, 40.0, 40.0 + 15.0)


def check_hybrid(gc, label, R, base_h, total):
    P = PRINTERS["trident"]
    T.check(not gc.bad and gc.rel_e and gc.moves_e_absolute == 0,
            label + ": relative extrusion throughout", gc.bad[:3])
    printed = [m for m in gc.moves if m.e > 0 and m.xy > 0]
    x0, y0, x1, y1 = P["area"]
    T.check(all(x0 <= m.x <= x1 and y0 <= m.y <= y1 and 0.1 <= m.z <= P["z"] for m in printed),
            label + ": inside the safe area")
    zr = max(m.f / 60 * abs(m.z - m.z0) / m.length for m in gc.moves if m.length > 1e-6 and m.f)
    T.check(zr <= P["zvel"] * 1.0001, label + ": Z speed <= 25 mm/s", zr)
    solid = [m for m in printed if "wall spiral" not in m.sec and m.z <= base_h + 0.01]
    vol = sum(m.e for m in solid) * FILAMENT_AREA
    box = math.pi * R * R * base_h
    # Three walls and 15% infill: more than a hollow shell, less than solid.
    T.check(0.15 * box < vol < 1.0 * box, label + ": base has walls and infill",
            "%.0f%% of solid" % (100 * vol / box))
    r = max(math.hypot(m.x - 117.5, m.y - 117.5) for m in solid
            if math.hypot(m.x - 117.5, m.y - 117.5) < R + 0.4)
    T.near(r, R, 0.3, label + ": base outline radius")
    wall = gc.wall()
    if T.check(wall, label + ": the wall follows on the base"):
        T.near(min(m.z for m in wall), base_h, 0.5, label + ": wall starts on top of the base")
        T.near(max(m.z for m in wall), total, 1.3, label + ": total height")
        rs = [math.hypot(m.x - 117.5, m.y - 117.5) for m in wall]
        T.check(R - 0.5 < min(rs) and max(rs) < R + 0.5, label + ": wall on the same outline",
                "%.2f..%.2f" % (min(rs), max(rs)))
    # Travel moves must clear everything already printed.
    depth, line = HeightMap().deepest_hit(gc.moves, 0.15)
    T.check(depth == 0, label + ": nozzle never enters plastic already printed",
            "%.3f mm deep at line %d" % (depth, line))


def group_suite(base):
    """viewer/dev_smoke.html?selftest=1, result by result: its groups are split
    over two browsers, which is the most that ever run at once."""
    page = http(base + "/viewer/dev_smoke.html")[2].decode("utf-8", "replace")
    names = []
    for src in re.findall(r'<script[^>]+src="([\w.]+)"', page):
        js = http(base + "/viewer/" + src)[2].decode("utf-8", "replace")
        names += re.findall(r"^\s*Smoke\.group\('(\w+)'", js, re.M)
    if not T.check(len(names) >= 2 and len(set(names)) == len(names),
                   "dev_smoke.html lists its groups", names):
        return
    done = {}

    def half(k):
        try:
            with Chrome(headed=OPT.headed) as c:
                c.goto("%s/viewer/dev_smoke.html?selftest=1&group=%s"
                       % (base, ",".join(names[k::2])))
                c.wait("window.__measureSelfTest && window.__measureSelfTest.done", 400,
                       "the browser suite to finish")
                done[k] = c.js("window.__measureSelfTest")
        except Exception as e:
            done[k] = e
    runs = [threading.Thread(target=half, args=(k,)) for k in (0, 1)]
    for t in runs:
        t.start()
    for t in runs:
        t.join()
    ran = []
    for k in (0, 1):
        r = done[k]
        if not T.check(isinstance(r, dict), "half %d of the suite finished" % (k + 1), r):
            continue
        for x in r["results"]:
            T.check(x["ok"] is True, "%s: %s" % (x.get("group"), x["name"]), x.get("detail"))
        for x in r.get("skipped") or []:
            T.skip("%s: %s" % (x.get("group"), x["name"]), x.get("detail"))
        T.check(r["results"] and r["failed"] == sum(1 for x in r["results"] if not x["ok"]),
                "half %d: the suite's own count agrees" % (k + 1), r["failed"])
        ran += {x.get("group") for x in r["results"]}
    T.check(set(ran) >= set(names), "every group of the suite reported results",
            sorted(set(names) - set(ran)))


def main():
    global OPT
    groups = ["static", "landing", "app", "gcode", "stl", "printers", "errors", "orca",
              "nowebgl"]
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--shots", metavar="DIR")
    ap.add_argument("--only", action="append", choices=groups + ["suite"])
    ap.add_argument("--with-browser-suite", action="store_true")
    ap.add_argument("--base-url", metavar="URL")
    OPT = ap.parse_args()
    run = OPT.only or groups + (["suite"] if OPT.with_browser_suite else [])
    if OPT.base_url:
        # Somebody else's server: look, do not load it.
        run = [g for g in run if g in ("static", "landing")]
    t0 = time.time()
    srv = c = None
    try:
        if OPT.base_url:
            base = OPT.base_url.rstrip("/")
        else:
            srv = Server().start()
            base = srv.base
        for g in run:
            T.group = g
            t = time.time()
            if g != "static" and not find_chrome():
                if g == "gcode":
                    T.skip("typing, downloading and the screen", "Chrome not found")
                    group_gcode_http(base)
                else:
                    T.skip("whole group", "Chrome not found")
                continue
            try:
                if g == "static":
                    group_static(base)
                elif g in ("nowebgl", "suite"):    # these start their own browser
                    if c:
                        c.close()
                        c = None
                    globals()["group_" + g](base)
                else:
                    if c is None:
                        c = Chrome(headed=OPT.headed)
                    globals()["group_" + g](base, c)
            except Exception as e:           # the group stops, the run goes on
                T.check(False, "group ran to its end", "%s: %s (line %s)" % (
                    type(e).__name__, e, [f.lineno for f in tb(e)
                                          if f.filename.endswith("test_website.py")]))
                if c and OPT.shots:
                    try:
                        shot(c, "stopped_" + g)
                    except Exception:
                        pass
            print("      (%s: %.0f s)" % (g, time.time() - t), flush=True)
        T.group = "server"
        if srv:
            out = srv.output()
            T.check("Traceback" not in out, "no server error behind any page",
                    out[max(0, out.find("Traceback")):][:600])
    finally:
        if c:
            c.close()
        if srv:
            srv.stop()
    return T.summary(time.time() - t0)


def tb(e):
    import traceback
    return traceback.extract_tb(e.__traceback__)


if __name__ == "__main__":
    sys.exit(main())
