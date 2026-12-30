#!/usr/bin/env python3
"""The 3D view and STL, used by hand: real mouse, wheel, keys and touch.

    python tools/test_ui_view.py                    every group, some minutes
    python tools/test_ui_view.py --only zones       one group (repeatable)
    python tools/test_ui_view.py --only walk --seed 7 --steps 200
    python tools/test_ui_view.py --root DIR         test another checkout

Nothing under test is done by calling the app: every action is a mouse move,
press, wheel turn, key or finger sent through the browser. The page's own debug
hooks are only READ, to learn where a handle is and what is on screen. After an
action three things must agree: the picture (rings, dots, labels), the stored
design (what a reload would restore) and the request Generate would send.

The `walk` group does random things from a seed and checks the same rules after
every step. A failure prints the seed and a shortened list of steps.
SKIP is not a pass.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from web_harness import (ROOT, Checks, Chrome, Server, UiError, find_chrome)  # noqa: E402

T = Checks()
OPT = None
CYL = os.path.join(ROOT, "examples", "cylinder.stl")        # r 25, 40 high
STAR = os.path.join(ROOT, "examples", "star_prism.stl")     # tips 28, 45 high
CTRL, SHIFT = 2, 8
MAX_ZONES = 8


def js(v):
    return json.dumps(v)


# ---- the page ----------------------------------------------------------------
class View:
    """The designer page and its 3D view, operated by hand."""

    def __init__(self, c, base):
        self.c, self.base = c, base
        self.at = (700, 400)
        self.held = None

    # -- opening --
    def open(self, fresh=True, draft=True):
        c = self.c
        if fresh:
            c.call("Storage.clearDataForOrigin", origin=self.base, storageTypes="all")
        c.reset_logs()
        c.goto(self.base + "/viewer/index.html", "!!window.__zoneDebug")
        self.ready()
        if fresh:
            c.wait("!!document.getElementById('ux-scratch')", 10, "the first-visit welcome")
            c.click("#ux-scratch")
            self.still()
        elif c.visible("#sr-continue"):
            c.click("#sr-continue")
        if draft:
            c.wait("__previewState().draftSegments > 0", 10, "a draft on the plate")
        self.still()
        return self

    def ready(self):
        self.c.wait("document.getElementById('printer-combo-label').textContent.length > 2",
                    20, "the printer list")

    def still(self, more=0.0):
        """Waits until the picture and the camera stopped changing."""
        c, was, same = self.c, None, 0
        end = time.time() + 8
        c.pump(0.16 + more)          # longer than the 100 ms draft delay
        while time.time() < end:
            now = c.js("__drawCount() + '|' + __camera.position.toArray().join()")
            same = same + 1 if now == was else 0
            if same >= 2:
                return
            was = now
            c.pump(0.06)

    # -- pointer --
    def rect(self):
        return self.c.js("(function(){ var r = __cageDebug().canvas.getBoundingClientRect();"
                         " return [r.left, r.top, r.width, r.height]; })()")

    def spot(self, fx, fy):
        x, y, w, h = self.rect()
        return x + w * fx, y + h * fy

    def _mouse(self, kind, x, y, button="none", buttons=0, clicks=0, mods=0, **k):
        self.c.call("Input.dispatchMouseEvent", type=kind, x=x, y=y, button=button,
                    buttons=buttons, clickCount=clicks, modifiers=mods, **k)

    BIT = {"left": 1, "right": 2, "middle": 4}

    def move(self, x, y, steps=4, mods=0):
        """Moves as a hand does: over everything on the way."""
        x0, y0 = self.at
        b = self.held
        for i in range(1, steps + 1):
            self._mouse("mouseMoved", x0 + (x - x0) * i / steps, y0 + (y - y0) * i / steps,
                        b or "none", self.BIT[b] if b else 0, 0, mods)
        self.at = (x, y)

    def down(self, button="left", mods=0, clicks=1):
        self._mouse("mousePressed", self.at[0], self.at[1], button, self.BIT[button], clicks, mods)
        self.held = button

    def up(self, mods=0, clicks=1):
        self._mouse("mouseReleased", self.at[0], self.at[1], self.held, 0, clicks, mods)
        self.held = None

    def press(self, x, y, button="left", mods=0):
        self.move(x, y, mods=mods)
        self.down(button, mods)
        self.up(mods)

    def double(self, x, y):
        self.press(x, y)
        self.down(clicks=2)
        self.up(clicks=2)

    def drag(self, a, b, button="left", mods=0, steps=8):
        self.move(*a, mods=mods)
        self.down(button, mods)
        self.move(*b, steps=steps, mods=mods)
        self.up(mods)

    def wheel(self, x, y, dy):
        self.move(x, y)
        self._mouse("mouseWheel", x, y, deltaX=0, deltaY=dy)
        self.c.pump(0.05)

    def click(self, sel):
        x, y = self.c.point(sel)
        self.press(x, y)

    def key(self, name, code, mods=0, text=None):
        k = dict(key=name, code=name if len(name) > 1 else "Key" + name.upper(),
                 windowsVirtualKeyCode=code, modifiers=mods)
        self.c.call("Input.dispatchKeyEvent", type="keyDown",
                    **dict(k, **({"text": text} if text else {})))
        self.c.call("Input.dispatchKeyEvent", type="keyUp", **k)

    def esc(self):
        self.key("Escape", 27)

    def undo(self):
        self.key("z", 90, CTRL)
        self.still()

    def redo(self):
        self.key("z", 90, CTRL | SHIFT)
        self.still()

    # -- panel --
    def step(self, name):
        c = self.c
        if not c.visible(".step-item[data-step=%s]" % name):
            self.mode("design")
        self.click(".step-item[data-step=%s]" % name)

    def show(self, id_):
        """Opens the step and the section that hold a control."""
        c = self.c
        step = c.js("(document.getElementById(%s).closest('.step-panel') || {}).id" % js(id_))
        if step:
            self.step(step.replace("step-", ""))
        for _ in range(3):
            if c.visible("#" + id_):
                return
            head = c.js("""(function(e){
              var h = [].filter.call(document.querySelectorAll('.sec-toggle[aria-controls]'), function(h){
                var b = document.getElementById(h.getAttribute('aria-controls'));
                return h.offsetHeight && b && b.contains(e) && !b.offsetHeight; })[0];
              return h && h.id; })(document.getElementById(%s))""" % js(id_))
            if not head:
                return
            self.click("#" + head)

    def open_zones(self):
        self.show("zone-btn")
        self.click("#zone-btn")

    def mode(self, name):
        here = "design" if name == "viewer" else "viewer"
        self.click("#mode-%s .mode-btn[data-mode=%s]" % (here, name))
        self.still()

    # -- state --
    def stored(self):
        return self.c.js("JSON.parse(localStorage.getItem('design-state'))")

    def request(self):
        return self.c.js("window.__designSnapshot()")

    def undos(self):
        return self.c.js("__hist().undo")

    def zones(self):
        return self.c.js("__zoneDebug()")

    def cage(self):
        return self.c.js("(function(){ var d = __cageDebug(); delete d.canvas; return d; })()")

    def camera(self):
        return self.c.js("[__camera.position.toArray(), __controls.target.toArray()]")

    def dist(self):
        p, t = self.camera()
        return math.dist(p, t)

    def orbits(self):
        """Can the view be turned with the left button from an empty spot?"""
        a = self.spot(0.5, 0.06)
        before = self.camera()[0]
        self.drag(a, (a[0] + 60, a[1]))
        self.still()
        moved = math.dist(before, self.camera()[0]) > 1
        self.drag((a[0] + 60, a[1]), a)
        self.still()
        return moved


def errors_free(c, label):
    T.check(not c.errors and not c.dialogs, label + ": no console errors, no alerts",
            c.errors[:3] + c.dialogs[:2])


def same(a, b):
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def near(a, b, tol=1e-6):
    return a is not None and b is not None and abs(a - b) <= tol


# ---- camera ------------------------------------------------------------------
def group_camera(v):
    """Orbit, pan, zoom, fit, cube."""
    v.open()
    c = v.c
    d0 = v.dist()
    mid = v.spot(0.5, 0.5)
    for _ in range(4):
        v.wheel(mid[0], mid[1], -120)
    v.still()
    d1 = v.dist()
    for _ in range(4):
        v.wheel(mid[0], mid[1], 120)
    v.still()
    T.check(d1 < d0 * 0.9 and abs(v.dist() - d0) < 0.02 * d0,
            "wheel in then out comes back to the same distance", (d0, d1, v.dist()))
    for _ in range(60):
        v.wheel(mid[0], mid[1], -240)
    v.still()
    p = v.camera()
    T.check(all(math.isfinite(x) for x in p[0]) and v.dist() > 1.9, "zoom has a nearest point", v.dist())
    for _ in range(90):
        v.wheel(mid[0], mid[1], 240)
    v.still()
    T.check(v.dist() < 3500, "zoom has a farthest point", v.dist())
    v.key("f", 70)
    v.still(0.4)
    fit = v.camera()
    T.check(abs(v.dist() - d0) < 0.25 * d0, "F brings the model back", (v.dist(), d0))

    v.drag(v.spot(0.5, 0.06), v.spot(0.7, 0.06))
    v.still()
    turned = v.camera()
    T.check(math.dist(fit[0], turned[0]) > 5 and math.dist(fit[1], turned[1]) < 1e-3,
            "left drag turns round the same centre")
    v.drag(v.spot(0.5, 0.5), v.spot(0.6, 0.6), "right")
    v.still()
    panned = v.camera()
    T.check(math.dist(turned[1], panned[1]) > 5 and not c.visible("#canvas-ctx-menu"),
            "right drag shifts the view and opens no menu")
    v.click(".step-item[data-step=model]")
    v.double(*v.spot(0.5, 0.06))
    v.still(0.4)
    T.check(math.dist(v.camera()[1], fit[1]) < 0.5, "double-click fits the model again",
            (v.camera(), fit))

    # a changed value never moves the camera; a view the user chose survives
    v.drag(v.spot(0.5, 0.06), v.spot(0.62, 0.06))
    v.still()
    was = v.camera()
    c.type("#d-radius", 41)
    v.still(0.4)
    T.check(math.dist(was[0], v.camera()[0]) < 1e-6, "a changed radius leaves the view alone")

    x, y, w, h = c.js("(function(){ var r = document.getElementById('navcube')"
                      ".getBoundingClientRect(); return [r.left, r.top, r.width, r.height]; })()")
    want = {"top": (0, 1, 0), "front": (0, 0, 1), "right": (1, 0, 0)}
    bad = []
    v.key("f", 70)
    v.still(0.4)
    v.click(".step-item[data-step=model]")
    for _ in range(3):
        # hover until the cube names a face, then click it
        for fx, fy in ((.5, .3), (.35, .6), (.65, .6), (.5, .5), (.5, .7)):
            v.move(x + w * fx, y + h * fy)
            name = c.js("__navCubeState().hovered")
            if not name:
                continue
            v.down()
            v.up()
            v.still(0.45)
            p, t = v.camera()
            n = [a - b for a, b in zip(p, t)]
            k = max(range(3), key=lambda i: abs(n[i]))
            axis = {"right": (0, 1), "left": (0, -1), "top": (1, 1), "bottom": (1, -1),
                    "front": (2, 1), "back": (2, -1)}[name]
            if k != axis[0] or n[k] * axis[1] < 0 or abs(n[k]) < 0.99 * math.dist(p, t):
                bad.append((name, n))
            v.drag((x + w * .5, y + h * .5), (x + w * .5 + 45, y + h * .5 - 35))
            v.still()
    T.check(not bad, "a click on a cube face looks from that side", bad)
    v.click(".step-item[data-step=model]")
    v.mode("viewer")
    v.mode("design")
    v.drag((x + w * .5, y + h * .5), (x + w * .5, y + h * .5 - 90))
    v.drag((x + w * .5, y + h * .5), (x + w * .5, y + h * .5 + 40))
    v.still()
    was = v.camera()
    v.drag((x + w * .5, y + h * .5), (x + w * .5 + 40, y + h * .5))
    v.still()
    there = v.camera()
    v.drag((x + w * .5 + 40, y + h * .5), (x + w * .5, y + h * .5))
    v.still()
    T.check(math.dist(was[0], there[0]) > 5 and math.dist(was[0], v.camera()[0]) < 0.5,
            "a cube drag turns the view, the same drag back returns it",
            (was, there, v.camera()))
    v.move(*v.spot(0.5, 0.06))
    T.check(c.js("__navCubeState().hovered") is None, "leaving the cube takes its highlight off")

    # printer/bed switches and spin live in the viewer panel
    v.mode("viewer")
    before = c.js("__drawCount()")
    v.click("#t-spin")
    c.pump(0.4)
    T.check(c.js("__drawCount()") > before + 3 and c.js("__controls.autoRotate"),
            "Spin turns the view")
    v.click("#t-spin")
    c.pump(0.2)
    a = v.camera()
    c.pump(0.3)
    T.check(math.dist(a[0], v.camera()[0]) < 1e-9 and not c.js("__controls.autoRotate"),
            "Spin off stops it")
    v.click("#t-spin")
    c.pump(0.2)
    v.move(x + w * .5, y + h * .5)
    v.down()
    v.up()
    T.check(not c.js("document.getElementById('t-spin').checked")
            and not c.js("__controls.autoRotate"), "a cube click ends Spin and unticks it")
    errors_free(c, "camera")


# ---- zones -------------------------------------------------------------------
def zone_mm(v, z):
    h = v.stored()["height"]
    return z["t_lo"] * h, z["t_hi"] * h


def zones_agree(v):
    """Rings, chips, stored design and request say the same. Returns a complaint."""
    d, z, req = v.stored(), v.zones(), v.request()
    zs = d.get("zone_overrides") or []
    live = [(i, k) for i, k in enumerate(zs) if k["enabled"]]
    in_scope = d.get("pattern") != "loops" and req.get("mode") != "mesh_texture"
    if v.c.js("document.getElementById('mode-viewer').classList.contains('active')"):
        live = []
    want = 2 * len(live) if in_scope else 0
    if z["ringCount"] != want:
        return "%d rings for %d zones that are on" % (z["ringCount"], len(live))
    if want:
        for r in z["rings"]:
            t = zs[r["zoneIdx"]]["t_" + r["edge"]]
            if abs(t - r["t"]) > 1e-9:
                return "ring %s of zone %d is at %.4f, the design says %.4f" % (
                    r["edge"], r["zoneIdx"] + 1, r["t"], t)
        for (i, k), n in zip(live, range(0, 2 * len(live), 2)):
            for edge, lab in (("t_lo", z["labels"][n]), ("t_hi", z["labels"][n + 1])):
                mm = "%.2f mm" % (k[edge] * d["height"])
                if not lab["text"].startswith(mm) and abs(
                        float(lab["text"].split(" ")[0]) - k[edge] * d["height"]) > 0.0051:
                    return "chip of zone %d says %r, the design %s" % (i + 1, lab["text"], mm)
    real = [k for k in zs if k["enabled"] and (k["pattern"] or k["pattern_amp"] is not None
            or k["pattern_twist"] is not None or k["xy_twist"] is not None)]
    sent = req.get("zone_overrides") or []
    if len(sent) != len(real) or any(a["t_lo"] != b["t_lo"] or a["t_hi"] != b["t_hi"]
                                     for a, b in zip(sent, real)):
        return "the request has %d zones, the design %d that do something" % (len(sent), len(real))
    for k in zs:
        if not (0 <= k["t_lo"] < k["t_hi"] <= 1 and 0 <= k["blend"] <= 0.25 + 1e-9):
            return "zone out of its limits: %r" % k
    return None


def add_zone_at(v, fx, fy):
    v.press(*v.spot(fx, fy), button="right")
    v.click("#canvas-ctx-menu .ctx-item:not([disabled]):nth-last-child(2)")
    v.still()


def ring_xy(v, idx, edge):
    for r in v.zones()["rings"]:
        if r["zoneIdx"] == idx and r["edge"] == edge:
            return r["screen"]
    return None


def band_xy(v, idx):
    """A spot in the middle of a band, away from its rings."""
    x, y, w, h = v.rect()
    return v.c.js("""(function(){ var d = __zoneDebug(), x0 = %f, y0 = %f, w = %f, h = %f, all = [];
      for(var x = x0 + w * .2; x < x0 + w * .8; x += 12) for(var y = y0 + 20; y < y0 + h - 20; y += 4)
        if(d.bandPickAt(x, y) === %d && document.elementFromPoint(x, y) === __cageDebug().canvas) all.push([x, y]);
      return all[all.length >> 1] || null; })()""" % (x, y, w, h, idx))


def group_zones(v):
    """Zones on the model: menu, rings, bands, chips."""
    v.open()
    c = v.c
    wall = (0.5, 0.66)
    n0 = v.undos()
    add_zone_at(v, *wall)
    d = v.stored()
    T.check(len(d["zone_overrides"]) == 1 and v.zones()["ringCount"] == 2
            and v.undos() == n0 + 1 and not c.visible("#canvas-ctx-menu"),
            "right-click, Add zone here: one zone, two rings, one undo step")
    T.check(zones_agree(v) is None, "after adding: picture = design = request", zones_agree(v))

    # hi ring: up, and undo / redo
    before = v.stored()
    x, y = ring_xy(v, 0, "hi")
    v.drag((x, y), (x, y - 40))
    v.still()
    after = v.stored()
    T.check(after["zone_overrides"][0]["t_hi"] > before["zone_overrides"][0]["t_hi"] + 0.03
            and after["zone_overrides"][0]["t_lo"] == before["zone_overrides"][0]["t_lo"],
            "dragging the top ring moves the top edge only")
    T.check(v.undos() == n0 + 2, "one drag is one undo step", (n0, v.undos()))
    T.check(zones_agree(v) is None, "after the drag: picture = design = request", zones_agree(v))
    v.undo()
    T.check(same(v.stored(), before) and zones_agree(v) is None,
            "undo returns the exact previous zone", zones_agree(v))
    v.redo()
    T.check(same(v.stored(), after) and zones_agree(v) is None, "redo brings it back",
            zones_agree(v))

    # the whole band, with the mouse passing over other things first
    v.move(*v.spot(0.5, 0.06))
    p = band_xy(v, 0)
    if T.check(p is not None, "the band has a middle to take hold of"):
        z = v.stored()["zone_overrides"][0]
        v.move(p[0], p[1])
        T.check(c.js("getComputedStyle(__cageDebug().canvas).cursor") == "grab",
                "over a band the pointer is a hand")
        cam = v.camera()
        v.drag(p, (p[0], p[1] - 40))
        v.still()
        w = v.stored()["zone_overrides"][0]
        T.check(w["t_lo"] > z["t_lo"] + 0.03 and near(w["t_hi"] - w["t_lo"], z["t_hi"] - z["t_lo"], 1e-9)
                and math.dist(cam[0], v.camera()[0]) < 1e-9,
                "dragging the middle slides the band and keeps its height", (z, w))

    # Escape in the middle of each kind of drag puts everything back
    for what, edge, dy in (("top ring down", "hi", 60), ("bottom ring down", "lo", 60),
                           ("band far up", None, -170), ("band far down", None, 150)):
        was, n = v.stored(), v.undos()
        p = ring_xy(v, 0, edge) if edge else band_xy(v, 0)
        v.move(*p)
        v.down()
        v.move(p[0], p[1] + dy, steps=10)
        moved = v.c.js("__zoneDebug().rings.map(function(r){ return r.t; })")
        v.esc()
        v.up()
        v.still()
        now = v.stored()
        T.check(same(now, was) and moved[0:2] != [was["zone_overrides"][0]["t_lo"],
                                                   was["zone_overrides"][0]["t_hi"]],
                "Escape while dragging (%s) restores the zone" % what,
                (was["zone_overrides"], now["zone_overrides"]))
        T.check(v.undos() == n, "Escape while dragging (%s) leaves no empty undo step" % what,
                (n, v.undos()))
        if not same(now, was):
            v.undo()

    # to the smallest band and back in one drag
    was = v.stored()["zone_overrides"][0]
    hi, lo = ring_xy(v, 0, "hi"), ring_xy(v, 0, "lo")
    v.move(*hi)
    v.down()
    v.move(hi[0], lo[1] + 60, steps=8)
    v.move(hi[0], hi[1], steps=8)
    v.up()
    v.still()
    now = v.stored()["zone_overrides"][0]
    T.check(abs(now["t_hi"] - was["t_hi"]) < 0.01 and near(now["blend"], was["blend"], 1e-9),
            "a drag to the smallest band and back keeps the blend", (was, now))

    # a hand that rests in the middle of a drag has still made one drag
    was, n = v.stored(), v.undos()
    x, y = ring_xy(v, 0, "hi")
    v.move(x, y)
    v.down()
    v.move(x, y - 12, steps=4)
    c.pump(1.0)
    v.move(x, y - 24, steps=4)
    v.up()
    v.still()
    T.check(v.undos() == n + 1, "a ring drag with a rest in it is one undo step", (n, v.undos()))
    v.undo()
    T.check(same(v.stored(), was), "...and one undo takes it back", (was, v.stored()))

    # chips
    labs = v.zones()["labels"]
    r = v.rect()
    chip = labs[1]
    was, n = v.stored(), v.undos()
    v.double(r[0] + chip["screen"][0] + 12, r[1] + chip["screen"][1])
    c.wait("!!document.querySelector('.zone-tag-input')", 5, "the chip's box")
    v.press(*v.spot(0.5, 0.06))
    v.still()
    T.check(same(v.stored(), was) and v.undos() == n,
            "opening a chip and clicking away changes nothing",
            (was["zone_overrides"], v.stored()["zone_overrides"], n, v.undos()))
    for how, keys, want in (("Enter", ("Enter", 13), 50.0), ("Escape", ("Escape", 27), 50.0)):
        chip = v.zones()["labels"][1]
        v.double(r[0] + chip["screen"][0] + 12, r[1] + chip["screen"][1])
        c.call("Input.insertText", text="50" if how == "Enter" else "44")
        v.key(*keys)
        v.still()
        T.check(near(zone_mm(v, v.stored()["zone_overrides"][0])[1], want, 0.01)
                and zones_agree(v) is None,
                "a typed chip height, %s: %.0f mm" % (how, want),
                (zone_mm(v, v.stored()["zone_overrides"][0]), zones_agree(v)))
    chip = v.zones()["labels"][1]
    v.double(r[0] + chip["screen"][0] + 12, r[1] + chip["screen"][1])
    c.call("Input.insertText", text="900")
    v.key("Enter", 13)
    v.still()
    T.check(v.stored()["zone_overrides"][0]["t_hi"] == 1 and zones_agree(v) is None,
            "a chip height above the part stops at its top", zones_agree(v))

    # remove from the menu, with the pointer still over where the band was
    p = band_xy(v, 0)
    v.press(p[0], p[1], button="right")
    T.check("Remove zone 1" in c.text("#canvas-ctx-menu"), "the menu on a band names its zone")
    v.click("#canvas-ctx-menu .ctx-item:nth-child(2)")
    v.still()
    v.move(*v.spot(0.5, 0.06))
    v.still()
    T.check(not v.stored()["zone_overrides"] and zones_agree(v) is None
            and c.js("__cageDebug().canvas.style.cursor") == "", "Remove zone leaves nothing behind",
            (zones_agree(v), c.js("__cageDebug().canvas.style.cursor")))
    T.check(v.orbits(), "the view still turns after the band is gone")
    v.undo()
    T.check(len(v.stored()["zone_overrides"]) == 1 and zones_agree(v) is None,
            "undo brings the removed zone back", zones_agree(v))

    p = band_xy(v, 0)
    v.redo()                                  # gone again, the pointer still over it
    v.move(p[0] + 3, p[1] + 3)
    v.still()
    v.undo()
    v.move(p[0], p[1])
    v.redo()
    v.move(p[0] + 3, p[1])
    T.check(c.js("__cageDebug().canvas.style.cursor") == "" and v.orbits(),
            "a zone that goes away under the pointer takes its hand cursor with it",
            c.js("__cageDebug().canvas.style.cursor"))
    v.undo()

    # beside the model the menu offers presets instead; choosing one is one undo step
    was = v.stored()
    v.press(*v.spot(0.12, 0.5), button="right")
    if T.check(c.visible("#preset-context-menu") and not c.visible("#canvas-ctx-menu"),
               "a right-click beside the model opens the preset menu"):
        v.esc()
        shut = not c.visible("#preset-context-menu")
        if not shut:
            v.press(*v.spot(0.5, 0.05))
        T.check(shut, "Escape closes the preset menu")
        v.press(*v.spot(0.25, 0.93), button="right")
        r = c.js("(function(){ var r = document.getElementById('preset-context-menu').getBoundingClientRect();"
                 " return [r.top, r.bottom, innerHeight]; })()")
        T.check(0 < r[0] and 0 < r[1] <= r[2], "opened low, the preset menu is still wholly on the screen", r)
        v.esc()
        v.press(*v.spot(0.5, 0.05))
        v.press(*v.spot(0.12, 0.5), button="right")
        v.click("#preset-ctx-items :is(button, [role=menuitem])")
        v.still(0.3)
        T.check(not same(was, v.stored()) and zones_agree(v) is None, "a preset from the menu", zones_agree(v))
        v.undo()
        T.check(same(was, v.stored()) and zones_agree(v) is None, "undo after the preset", zones_agree(v))

    # menu closes in every usual way
    for how, act in (("Escape", v.esc), ("a click elsewhere", lambda: v.press(*v.spot(0.5, 0.05))),
                     ("the wheel", lambda: v.wheel(*v.spot(0.3, 0.3), 30))):
        v.press(*v.spot(*wall), button="right")
        ok = c.visible("#canvas-ctx-menu")
        act()
        T.check(ok and not c.visible("#canvas-ctx-menu"), "the plate menu closes with " + how)

    # up to the limit, overlapping, and down again
    while len(v.stored()["zone_overrides"]) < MAX_ZONES:
        n = len(v.stored()["zone_overrides"])
        add_zone_at(v, 0.5, 0.40 + 0.03 * n)
        if len(v.stored()["zone_overrides"]) != n + 1:
            break
    T.check(len(v.stored()["zone_overrides"]) == MAX_ZONES and zones_agree(v) is None,
            "eight zones can be placed", (len(v.stored()["zone_overrides"]), zones_agree(v)))
    v.press(*v.spot(*wall), button="right")
    T.check(c.js("[].some.call(document.querySelectorAll('#canvas-ctx-menu .ctx-item'),"
                 " function(b){ return b.disabled && /max 8/.test(b.textContent); })"),
            "at eight the menu says so", c.text("#canvas-ctx-menu"))
    v.esc()
    cols = c.js("__zoneDebug().labels.slice(0,16).map(function(l){ return l.color; })")
    T.check(len(set(cols[:10])) == 5, "the first five zones have five colours", cols)
    v.open_zones()
    T.check(c.js("document.getElementById('zo-add-zone').disabled"),
            "at eight, Add zone in the dialog is off")
    for k in range(MAX_ZONES):
        v.click("#zo-rows .zo-row:last-child .zo-row-remove")
        c.pump(0.02)
    T.check(not v.stored()["zone_overrides"] and c.visible("#zo-empty-hint")
            and not c.js("document.getElementById('zo-add-zone').disabled"),
            "all eight can be removed in the dialog, then Add zone is on again")
    v.click("#zo-modal-done")
    v.still()
    T.check(zones_agree(v) is None and v.orbits(), "nothing of the zones is left on the model",
            zones_agree(v))
    errors_free(c, "zones")


ROW = "#zo-rows .zo-row:nth-child(%d) "


def zone_box(help_id, n=1):
    return ROW % n + "[data-help-id=%s] input" % help_id


def rows_agree(v):
    """Every box of the zone dialog shows what the design holds."""
    d = v.stored()
    zs = d.get("zone_overrides") or []
    if v.c.js("document.querySelectorAll('#zo-rows .zo-row').length") != len(zs):
        return "rows"
    for i, z in enumerate(zs, 1):
        for help_id, want in (("zo-from", z["t_lo"] * d["height"]), ("zo-to", z["t_hi"] * d["height"]),
                              ("zo-blend", z["blend"] * d["height"]), ("zo-depth", z["pattern_amp"]),
                              ("zo-ptwist", z["pattern_twist"]), ("zo-twist", z["xy_twist"])):
            got = v.c.value(zone_box(help_id, i))
            if (got == "") != (want is None) or (want is not None and abs(float(got) - want) > 0.0051):
                return "zone %d %s shows %r, the design holds %r" % (i, help_id, got, want)
    dot = v.c.js("document.getElementById('zo-active-dot').classList.contains('active')")
    if dot != bool(v.request().get("zone_overrides")):
        return "the dot on Zone Overrides is %s" % ("on" if dot else "off")
    return None


def group_zonedlg(v):
    """The zone dialog."""
    v.open()
    c = v.c
    v.open_zones()
    v.click("#zo-add-zone")
    v.still()
    T.check(rows_agree(v) is None and zones_agree(v) is None, "Add zone in the dialog",
            (rows_agree(v), zones_agree(v)))
    for what, box, val in (("From above To", "zo-from", 55), ("To below From", "zo-to", 1),
                           ("From below the bed", "zo-from", -5), ("To above the top", "zo-to", 999),
                           ("Blend wider than the wall", "zo-blend", 500),
                           ("Blend below zero", "zo-blend", -3),
                           ("Pattern twist 50", "zo-ptwist", 50), ("XY twist -50", "zo-twist", -50)):
        c.type(zone_box(box), val)
        v.still()
        T.check(rows_agree(v) is None and zones_agree(v) is None,
                "%s: the box ends on the value in use" % what, (rows_agree(v), zones_agree(v)))
    for box in ("zo-from", "zo-to", "zo-blend"):
        was = v.stored()["zone_overrides"]
        c.type(zone_box(box), "")
        T.check(rows_agree(v) is None and same(was, v.stored()["zone_overrides"]),
                "emptied %s: the box shows the value in use again" % box, rows_agree(v))
    for box in ("zo-ptwist", "zo-twist"):
        c.type(zone_box(box), "")
        T.check(rows_agree(v) is None, "emptied %s means inherit" % box, rows_agree(v))

    c.choose(ROW % 1 + "[data-help-id=zo-pattern] select", "ripple")
    c.type(zone_box("zo-depth"), 9)
    v.still()
    z = v.stored()["zone_overrides"][0]
    T.check(z["pattern"] == "ripple" and z["pattern_amp"] == 4 and rows_agree(v) is None,
            "a depth of 9 stops at 4 and the box says so", rows_agree(v))
    c.type(zone_box("zo-depth"), "")
    c.choose(ROW % 1 + "[data-help-id=zo-pattern] select", "")
    v.still()
    T.check(c.js("document.querySelector(%s).disabled" % js(zone_box("zo-depth")))
            and rows_agree(v) is None and not v.request().get("zone_overrides"),
            "back to (use global): nothing is sent and the dot is off", rows_agree(v))

    # off and on
    was = v.stored()
    v.click(ROW % 1 + "input[type=checkbox]")
    v.still()
    off = zones_agree(v)
    v.click(ROW % 1 + "input[type=checkbox]")
    v.still()
    T.check(off is None and zones_agree(v) is None and same(was, v.stored()),
            "a zone switched off and on is the same zone", (off, zones_agree(v)))

    # the height strip in the dialog
    def strip(sel):
        return c.js("(function(){ var r = document.querySelector(%s).getBoundingClientRect();"
                    " return [r.left + r.width/2, r.top + r.height/2]; })()" % js(sel))
    c.type(zone_box("zo-from"), 20)
    c.type(zone_box("zo-to"), 40)
    v.still()
    was, n = v.stored(), v.undos()
    p = strip("#zo-axis .zo-axis-handle[data-edge=hi]")
    v.drag(p, (p[0], p[1] - 30))
    v.still()
    z = v.stored()["zone_overrides"][0]
    T.check(z["t_hi"] > was["zone_overrides"][0]["t_hi"] + .05 and rows_agree(v) is None
            and zones_agree(v) is None and v.undos() == n + 1,
            "the strip's top handle: boxes, rings and design follow, one undo step",
            (rows_agree(v), zones_agree(v), v.undos() - n))
    p = strip("#zo-axis .zo-axis-band")
    v.drag(p, (p[0], p[1] + 300))
    v.still()
    z2 = v.stored()["zone_overrides"][0]
    T.check(z2["t_lo"] == 0 and near(z2["t_hi"], z["t_hi"] - z["t_lo"], 1e-9)
            and rows_agree(v) is None and zones_agree(v) is None,
            "the strip's band slides to the bottom and keeps its height", (z, z2, rows_agree(v)))
    # Escape while dragging in the dialog
    was, n = v.stored(), v.undos()
    p = strip("#zo-axis .zo-axis-band")
    v.move(*p)
    v.down()
    v.move(p[0], p[1] - 100)
    v.esc()
    v.up()
    v.still()
    T.check(zones_agree(v) is None and (same(was, v.stored()) or v.undos() == n + 1),
            "Escape during a strip drag leaves a consistent zone", zones_agree(v))
    if c.visible("#zone-modal"):
        v.esc()
    T.check(not c.visible("#zone-modal"), "Escape closes the dialog")
    v.click("#zone-btn")
    T.check(rows_agree(v) is None, "reopened, the dialog shows the design", rows_agree(v))
    v.click("#zo-add-zone")
    v.click("#zo-add-zone")
    v.click(ROW % 1 + ".zo-row-remove")
    v.still()
    T.check(len(v.stored()["zone_overrides"]) == 2 and rows_agree(v) is None
            and zones_agree(v) is None, "add two, remove the first: the others stay",
            (rows_agree(v), zones_agree(v)))
    was = v.stored()
    v.click("#zo-reset-all")
    v.still()
    T.check(not v.stored()["zone_overrides"] and zones_agree(v) is None, "Reset all")
    v.click("#zo-modal-close")
    v.undo()
    T.check(same(was, v.stored()) and zones_agree(v) is None, "undo after Reset all",
            zones_agree(v))

    # another height, another layer height: the fractions stay, the labels follow
    v.step("model")
    c.type("#d-height", 90)
    v.still()
    T.check(zones_agree(v) is None, "a new height: chips, rings and request follow", zones_agree(v))
    v.step("texture")
    c.choose("#d-pattern", "loops")
    v.still()
    T.check(v.zones()["ringCount"] == 0 and c.visible("#zo-scope-note"),
            "loop fabric: no rings, and the page says why")
    c.choose("#d-pattern", "")
    v.still()
    T.check(zones_agree(v) is None and not c.visible("#zo-scope-note"), "back again: rings return",
            zones_agree(v))
    v.mode("viewer")
    T.check(zones_agree(v) is None, "no rings in the G-code viewer", zones_agree(v))
    v.mode("design")
    T.check(zones_agree(v) is None, "and they return in Design", zones_agree(v))
    was = v.stored()["zone_overrides"]
    c.reload("!!window.__zoneDebug")
    v.open(fresh=False)
    v.still()
    T.check(same(was, v.stored()["zone_overrides"]) and zones_agree(v) is None,
            "a reload keeps the zones", zones_agree(v))
    errors_free(c, "zone dialog")


# ---- shape cage ---------------------------------------------------------------
def cage_agree(v):
    d, k, req = v.stored(), v.cage(), v.request()
    asym = d.get("sil_mode") == "asym"
    if v.c.js("document.getElementById('mode-viewer').classList.contains('active')"):
        asym = False
    if (k["count"] > 0) != asym:
        return "%d handles in %s" % (k["count"], d.get("sil_mode"))
    grid = d.get("cage") or [[1.0]]
    flat = [x for row in grid for x in row]
    if asym and k["scaleValues"] != flat:
        return "the handles differ from the design"
    if not all(0.5 <= x <= 1.5 for x in flat):
        return "a handle is out of its limits"
    moved = any(abs(x - 1) > 1e-6 for x in flat)
    if (req.get("cage") or None) != (grid if moved else None):
        return "the request differs from the design"
    n = len(k["selection"])
    if asym:
        if [i for i, on in enumerate(k["ringsVisible"]) if on] != k["selection"]:
            return "white rings and selection differ"
        want = "No points selected" if not n else "1 point selected" if n == 1 else "%d points selected" % n
        got = v.c.js("""[document.getElementById('cage-selcount').textContent,
          document.getElementById('cage-clear-sel').disabled, document.getElementById('cage-reset-sel').disabled,
          document.getElementById('cage-reset').disabled]""")
        if got != [want, not n, not n, not moved]:
            return "the panel says %r for %d selected, moved: %s" % (got, n, moved)
    return None


def front(v, row=2, n=2):
    """Handles of a row that can be seen and reached, those seen most from the side first."""
    r = v.rect()
    hs = [h for h in v.cage()["handles"] if h["i"] == row]
    mid = sum(h["screen"][0] for h in hs) / len(hs)
    hs.sort(key=lambda h: -abs(h["screen"][0] - mid))
    return hs[:n]


def handle(v, i, j):
    return [h for h in v.cage()["handles"] if h["i"] == i and h["j"] == j][0]


def outward(v, h, px=45):
    hs = [k["screen"] for k in v.cage()["handles"] if k["i"] == h["i"]]
    mx, my = sum(p[0] for p in hs) / len(hs), sum(p[1] for p in hs) / len(hs)
    dx, dy = h["screen"][0] - mx, h["screen"][1] - my
    n = math.hypot(dx, dy) or 1
    return dx / n * px, dy / n * px


def group_cage(v):
    """Freeform handles."""
    v.open()
    c = v.c
    c.type("#d-radius", 30)
    v.show("sil-asym-panel")
    v.click(".sil-mode-btn[data-silmode=asym]")
    v.still()
    T.check(v.cage()["count"] == 40 and cage_agree(v) is None, "Freeform shows 40 handles", cage_agree(v))
    a, b = front(v)
    ia, ib = a["i"] * 8 + a["j"], b["i"] * 8 + b["j"]

    # a click selects and moves nothing, even off-centre with a trembling hand
    was, n = v.stored(), v.undos()
    x, y = a["screen"]
    v.move(x + 6, y + 5)
    T.check(v.cage()["hover"] == ia and v.cage()["tag"]["visible"], "over a handle: readout shown")
    v.down()
    v.move(x + 7, y + 5, steps=1)
    v.up()
    v.still()
    T.check(same(was, v.stored()) and v.undos() == n and v.cage()["selection"] == [ia],
            "a click beside a handle's centre selects it and does not move it",
            (v.stored()["cage"][a["i"]][a["j"]] if v.stored().get("cage") else None, v.undos() - n))
    if not same(was, v.stored()):
        v.undo()

    # drag out
    n = v.undos()
    x, y = handle(v, a["i"], a["j"])["screen"]
    dx, dy = outward(v, a)
    v.drag((x, y), (x + dx, y + dy))
    v.still()
    g = v.stored()["cage"]
    moved = [(i, j) for i in range(5) for j in range(8) if g[i][j] != 1]
    T.check(moved == [(a["i"], a["j"])] and g[a["i"]][a["j"]] > 1.05 and v.undos() == n + 1
            and cage_agree(v) is None, "a drag moves that handle only, one undo step",
            (moved, v.undos() - n, cage_agree(v)))
    now = handle(v, a["i"], a["j"])["screen"]
    T.check(math.dist(now, (x + dx, y + dy)) < 25, "the handle ends near the pointer",
            (now, (x + dx, y + dy)))
    v.move(*now)
    c.pump(0.5)
    v.still()
    k = v.cage()
    T.check(k["hover"] == ia and k["tag"]["visible"] and k["hoverLocked"],
            "the readout stays while the pointer rests on the handle", (k["hover"], k["tag"]))
    after = v.stored()
    v.undo()
    T.check(same(was, v.stored()) and cage_agree(v) is None, "undo returns the exact shape",
            cage_agree(v))
    v.redo()
    T.check(same(after, v.stored()) and cage_agree(v) is None, "redo", cage_agree(v))

    # readout survives the redraw after a drag, with the pointer at rest
    x, y = handle(v, a["i"], a["j"])["screen"]
    v.drag((x, y), (x - dx * .4, y - dy * .4))
    v.still(0.3)
    k = v.cage()
    if math.dist(handle(v, a["i"], a["j"])["screen"], v.at) < 10:
        T.check(k["hover"] == ia and k["tag"]["visible"],
                "after a drag the readout stays under the resting pointer", (k["hover"], k["tag"]))

    # limits, and back
    x, y = handle(v, a["i"], a["j"])["screen"]
    dx, dy = outward(v, a, 400)
    v.drag((x, y), (x + dx, y + dy), steps=12)
    v.still()
    hi = v.stored()["cage"][a["i"]][a["j"]]
    x, y = handle(v, a["i"], a["j"])["screen"]
    dx, dy = outward(v, a, 500)
    v.drag((x, y), (x - dx, y - dy), steps=12)
    v.still()
    lo = v.stored()["cage"][a["i"]][a["j"]]
    T.check(near(hi, 1.5) and near(lo, 0.5) and cage_agree(v) is None,
            "a handle stops at 1.5 and at 0.5", (hi, lo, cage_agree(v)))

    # Escape in a drag
    was, n = v.stored(), v.undos()
    v.move(*handle(v, a["i"], a["j"])["screen"])
    v.down()
    dx, dy = outward(v, a, 60)
    v.move(v.at[0] + dx, v.at[1] + dy)
    v.esc()
    v.up()
    v.still()
    T.check(same(was, v.stored()) and v.undos() == n and cage_agree(v) is None,
            "Escape in a drag puts the handle back, no undo step", (v.undos() - n, cage_agree(v)))

    # several at once
    v.click("#cage-reset")
    v.still()
    T.check(not v.request().get("cage") and cage_agree(v) is None, "Reset all points", cage_agree(v))
    v.press(*handle(v, a["i"], a["j"])["screen"])
    v.press(*handle(v, b["i"], b["j"])["screen"], mods=SHIFT)
    T.check(v.cage()["selection"] == sorted([ia, ib]) and cage_agree(v) is None,
            "Shift+click adds a second handle", (v.cage()["selection"], cage_agree(v)))
    p = v.spot(0.5, 0.06)
    v.drag(p, (p[0] + 25, p[1]))
    v.still()
    T.check(v.cage()["selection"] == sorted([ia, ib]),
            "turning the view keeps the selection", v.cage()["selection"])
    if len(v.cage()["selection"]) != 2:
        v.press(*handle(v, a["i"], a["j"])["screen"])
        v.press(*handle(v, b["i"], b["j"])["screen"], mods=SHIFT)
    n = v.undos()
    x, y = handle(v, a["i"], a["j"])["screen"]
    dx, dy = outward(v, a, 40)
    v.drag((x, y), (x + dx, y + dy))
    v.still()
    g = v.stored()["cage"]
    T.check(g[a["i"]][a["j"]] > 1.03 and near(g[a["i"]][a["j"]], g[b["i"]][b["j"]], 1e-9)
            and v.undos() == n + 1 and cage_agree(v) is None, "both move together, one undo step",
            (g[a["i"]], cage_agree(v)))
    v.press(*handle(v, b["i"], b["j"])["screen"], mods=CTRL)
    T.check(v.cage()["selection"] == [ia], "Ctrl+click takes one out again")
    v.click("#cage-reset-sel")
    v.still()
    g = v.stored()["cage"]
    T.check(g[a["i"]][a["j"]] == 1 and g[b["i"]][b["j"]] > 1.03 and cage_agree(v) is None,
            "Reset selected touches the selected one only", cage_agree(v))
    v.click("#cage-clear-sel")
    T.check(v.cage()["selection"] == [] and cage_agree(v) is None, "Clear selection", cage_agree(v))
    v.press(*handle(v, a["i"], a["j"])["screen"])
    v.press(*v.spot(0.5, 0.05))
    T.check(v.cage()["selection"] == [] and cage_agree(v) is None, "a click beside the model clears it")
    v.press(*handle(v, a["i"], a["j"])["screen"])
    v.esc()
    T.check(v.cage()["selection"] == [] and cage_agree(v) is None, "Escape clears it")

    # measure and cage do not get in each other's way
    v.move(*handle(v, a["i"], a["j"])["screen"])
    v.key("m", 77)
    c.pump(0.1)
    T.check(c.js("__measureState().on") and not v.cage()["hoverLocked"] and v.cage()["hover"] == -1,
            "M over a handle: the measure tool takes the pointer", v.cage()["hoverLocked"])
    T.check(v.orbits(), "the view turns while measuring")
    v.key("m", 77)
    T.check(not c.js("__measureState().on") and v.orbits(), "M again, and the view still turns")

    # modes and reload
    was = v.stored()
    v.click(".sil-mode-btn[data-silmode=sym]")
    v.still()
    T.check(v.cage()["count"] == 0, "Symmetrical takes the handles away")
    v.click(".sil-mode-btn[data-silmode=asym]")
    v.still()
    T.check(same(was["cage"], v.stored()["cage"]) and cage_agree(v) is None, "and back", cage_agree(v))
    v.mode("viewer")
    T.check(v.cage()["count"] == 0, "no handles in the G-code viewer")
    v.mode("design")
    T.check(cage_agree(v) is None, "they return in Design", cage_agree(v))
    v.click(".sil-mode-btn[data-silmode=sym]")
    v.still()
    v.mode("viewer")
    v.undo()
    T.check(v.stored()["sil_mode"] == "asym" and v.cage()["count"] == 0,
            "an undo in the viewer that brings Freeform back draws no handles there", v.cage()["count"])
    v.mode("design")
    T.check(cage_agree(v) is None, "... but they are there in Design", cage_agree(v))
    v.open(fresh=False)
    T.check(same(was["cage"], v.stored()["cage"]) and cage_agree(v) is None, "a reload keeps the shape",
            cage_agree(v))
    errors_free(c, "cage")

    # from a handle straight onto a zone band and back
    add_zone_at(v, 0.5, 0.6)
    hs = v.cage()["handles"]
    spot = None
    for h in hs:
        q = h["screen"]
        for ddx, ddy in ((22, 0), (-22, 0), (0, 22), (0, -22)):
            if c.js("__zoneDebug().bandPickAt(%f,%f) >= 0" % (q[0] + ddx, q[1] + ddy)) and all(
                    math.dist(k["screen"], (q[0] + ddx, q[1] + ddy)) > 18 for k in hs):
                spot = (q, (q[0] + ddx, q[1] + ddy))
                break
        if spot:
            break
    if T.check(spot is not None, "a handle beside a zone band was found"):
        v.move(*spot[0])
        v.move(*spot[1], steps=1)
        z = v.zones()
        cur = c.js("__cageDebug().canvas.style.cursor")
        T.check(z["hoverLocked"] and cur in ("grab", "ns-resize"),
                "from a handle onto a band: the band can be taken hold of", (z["hoverLocked"], cur))
        v.move(*spot[0], steps=1)
        T.check(v.cage()["hoverLocked"] and c.js("__cageDebug().canvas.style.cursor") == "pointer",
                "and back onto the handle")


# ---- point edit ---------------------------------------------------------------
PE_NUM = {  # id: (tab, design field, request block, key, min, max)
    "pe-mask-scaleu": ("mask", "point_mask_scale_u", "point_mask", "scale_u", 0.5, 40),
    "pe-mask-scalev": ("mask", "point_mask_scale_v", "point_mask", "scale_v", 0.5, 40),
    "pe-prot-bottom": ("protection", "point_protection_bottom", "point_protection", "protect_bottom", 0, 1),
    "pe-prot-top": ("protection", "point_protection_top", "point_protection", "protect_top", 0, 1),
    "pe-prot-falloff": ("protection", "point_protection_falloff", "point_protection", "falloff", .005, .5),
    "pe-ffd-strength": ("ffd", "point_ffd_strength", "point_ffd", "strength", 0, 2),
    "pe-smooth-iter": ("smooth", "point_smooth_iterations", "point_smooth", "iterations", 1, 12),
    "pe-smooth-theta": ("smooth", "point_smooth_theta", "point_smooth", "theta_amount", 0, 1),
    "pe-smooth-t": ("smooth", "point_smooth_t", "point_smooth", "t_amount", 0, 1),
    "pe-smooth-strength": ("smooth", "point_smooth_strength", "point_smooth", "strength", 0, 2),
    "pe-push-amp": ("radial", "point_radial_push_amp", "point_radial_push", "amp_mm", -5, 5),
    "pe-push-strength": ("radial", "point_radial_push_strength", "point_radial_push", "strength", 0, 2),
}


def points_agree(v):
    c, d, req = v.c, v.stored(), v.request()
    for id_, (_tab, field, block, key, lo, hi) in PE_NUM.items():
        got, want = c.value("#" + id_), d.get(field)
        if got == "" or abs(float(got) - want) > 1e-9:
            return "%s shows %r, the design holds %r" % (id_, got, want)
        if not lo <= want <= hi:
            return "%s is out of its limits: %r" % (id_, want)
        if block in req and req[block][key] != want:
            return "%s: request %r, design %r" % (id_, req[block][key], want)
    grid = d.get("point_ffd_grid")
    if grid:
        cells = c.js("[].map.call(document.querySelectorAll('#pe-ffd-grid input'), function(e){ return e.value; })")
        want = [x for row in reversed(grid) for x in row]
        if len(cells) != len(want) or any(a == "" or abs(float(a) - b) > 1e-9 for a, b in zip(cells, want)):
            return "the grid shows other numbers than the design holds"
    dots = c.js("""[document.getElementById('pe-active-dot').classList.contains('active')].concat(
      ['mask', 'protection', 'ffd', 'smooth', 'radial'].map(function(t){
        return document.querySelector('.pe-rail-item[data-pe-tab=' + t + ']').classList.contains('enabled'); }))""")
    on = [b in req for b in ("point_mask", "point_protection", "point_ffd", "point_smooth",
                             "point_radial_push")]
    if dots != [any(on)] + on:
        return "dots %r, sent %r" % (dots, on)
    return None


def group_points(v):
    """Point Edit dialog."""
    v.open()
    c = v.c
    v.show("point-edit-btn")
    start = v.stored()
    v.click("#point-edit-btn")
    T.check(points_agree(v) is None and same(v.stored(), start), "the dialog opens on the design",
            points_agree(v))
    tick = {"mask": "pe-mask-enable", "protection": "pe-prot-enable", "ffd": "pe-ffd-enable",
            "smooth": "pe-smooth-enable", "radial": "pe-push-enable"}
    for tab in ("mask", "protection", "ffd", "smooth", "radial"):
        v.click(".pe-rail-item[data-pe-tab=%s]" % tab)
        T.check(c.visible("[data-pe-panel=%s]" % tab) and
                c.js("document.querySelectorAll('.pe-panel.active').length") == 1, "tab %s opens" % tab)
        v.click("#" + tick[tab])
        for id_, (t, field, block, key, lo, hi) in PE_NUM.items():
            if t != tab:
                continue
            bad = []
            for typed, want in ((hi + 7, hi), (lo - 7, lo), ((lo + hi) / 2, (lo + hi) / 2)):
                if id_ == "pe-smooth-iter":
                    want = round(want + 1e-9)
                c.type("#" + id_, typed)
                if abs(v.stored()[field] - want) > 0.51 or points_agree(v):
                    bad.append((typed, v.stored()[field], points_agree(v)))
            c.type("#" + id_, "")
            if points_agree(v):
                bad.append(("empty", points_agree(v)))
            T.check(not bad, "%s: above, below, middle, empty" % id_, bad[:2])
            v.click("#" + tick[tab])
            v.click("#" + tick[tab])
    v.click(".pe-rail-item[data-pe-tab=mask]")
    bad = []
    for ch in ("stripes_v", "stripes_h", "rings", "diamond", "gradient_v", "gradient_h", "radial", "checker"):
        c.choose("#pe-mask-channel", ch)
        if v.request()["point_mask"]["channel"] != ch or points_agree(v):
            bad.append((ch, points_agree(v)))
    T.check(not bad, "every mask channel is sent", bad)
    v.click("#pe-mask-invert")
    T.check(v.request()["point_mask"]["invert"] is True, "Invert is sent")
    v.click("#pe-mask-invert")
    T.check(v.request()["point_mask"]["invert"] is False, "Invert off again")

    v.click(".pe-rail-item[data-pe-tab=ffd]")
    cell = "#pe-ffd-grid input:nth-child(3)"
    before = v.stored()
    bad = []
    for typed, want in ((2, 2), (9, 4), (-9, -4), ("", 0), (1.5, 1.5)):
        c.type(cell, typed)
        g = v.stored()["point_ffd_grid"]
        if g[-1][2] != want or points_agree(v):
            bad.append((typed, g[-1][2], points_agree(v)))
    T.check(not bad, "a grid cell: 2, 9, -9, empty, 1.5", bad)
    T.check("point_ffd" in v.request(), "the grid is sent")
    v.still()
    v.click("#pe-ffd-reset")
    v.still()
    T.check(points_agree(v) is None and "point_ffd" not in v.request(),
            "Reset FFD cage: zeros, not sent, dot off", points_agree(v))
    v.undo()
    T.check(v.stored()["point_ffd_grid"][-1][2] == 1.5 and points_agree(v) is None,
            "undo brings the grid back", points_agree(v))
    was = v.stored()
    v.click("#pe-reset-all")
    v.still()
    T.check(points_agree(v) is None and not any(k.startswith("point_") for k in v.request()),
            "Reset all: nothing is sent", points_agree(v))
    v.undo()
    T.check(same(was, v.stored()) and points_agree(v) is None, "undo after Reset all", points_agree(v))
    for how, act in (("Done", lambda: v.click("#pe-modal-done")), ("x", lambda: v.click("#pe-modal-close")),
                     ("Escape", v.esc)):
        if not c.visible("#point-edit-modal .pe-modal-header"):
            v.click("#point-edit-btn")
        act()
        T.check(not c.visible("#point-edit-modal .pe-modal-header"), "%s closes the dialog" % how)
    v.open(fresh=False)
    T.check(same(was, v.stored()) and points_agree(v) is None, "a reload keeps every setting",
            points_agree(v))

    errors_free(c, "points")


# ---- measure -------------------------------------------------------------------
def group_measure(v):
    """Measure tool."""
    v.open()
    c = v.c
    c.type("#d-radius", 30)
    c.type("#d-height", 60)
    v.still()
    v.key("f", 70)
    v.still(0.4)
    m = lambda: c.js("__measureState()")
    v.click("#tool-measure")
    T.check(m()["on"] and c.visible("#measure-card")
            and c.js("document.getElementById('tool-measure').getAttribute('aria-pressed')") == "true",
            "the button opens the tool")
    cam = v.camera()
    v.press(*v.spot(0.5, 0.45))
    v.press(*v.spot(0.5, 0.6))
    pts = m()["points"]
    if T.check(len(pts) == 2, "two clicks set two points", pts):
        dist = math.dist(pts[0], pts[1])
        shown = [float(x) for x in __import__("re").findall(r"\d+\.\d+", c.text("#measure-read"))]
        T.check(any(abs(x - dist) < 0.011 for x in shown) and all(
            26 < math.hypot(p[0] - 117.5, p[1] - 117.5) < 34 for p in pts),
            "the number shown is the distance between them, both on the wall", (dist, shown, pts))
    T.check(math.dist(cam[0], v.camera()[0]) < 1e-9, "clicks do not turn the view")
    v.press(*v.spot(0.45, 0.5))
    T.check(len(m()["points"]) == 1, "a third click starts again", m()["points"])
    v.click("#measure-clear")
    T.check(len(m()["points"]) == 0, "Clear")
    T.check(v.orbits() and len(m()["points"]) == 0, "a drag turns the view and sets no point")
    v.click(".measure-mode[data-mmode=ring]")
    v.press(*v.spot(0.5, 0.5))
    r = m()["ring"]
    T.check(r and abs(r["diameter"] - 60) < 6 and c.js(
        "document.querySelector('.measure-mode.is-on').dataset.mmode") == "ring",
        "Diameter reads about 60 on a 30 mm radius", r)
    v.click(".measure-mode[data-mmode=span]")
    T.check(not m()["ring"] and m()["mode"] == "span", "back to Distance")
    v.press(*v.spot(0.5, 0.45))
    c.type("#d-radius", 35)
    v.still()
    T.check(m()["points"] == [], "a changed shape drops the old points", m()["points"])
    c.js("document.activeElement.blur()")
    v.esc()
    T.check(not m()["on"] and not c.visible("#measure-card") and v.orbits(), "Escape closes it")
    v.key("m", 77)
    v.click("#measure-close")
    T.check(not m()["on"] and c.js("__cageDebug().canvas.style.cursor") == "", "x closes it")
    v.key("m", 77)
    v.mode("viewer")
    a = m()["on"], c.visible("#measure-card")
    v.mode("design")
    T.check(a[0] == a[1] and m()["on"] == c.visible("#measure-card") and v.orbits(),
            "switching modes with the tool open leaves tool and card in step", (a, m()["on"]))
    errors_free(c, "measure")


# ---- G-code viewer ---------------------------------------------------------------
def make_gcode(layers=20, lh=0.3, r=20, n=60, cx=117.5, cy=117.5, base=1):
    """Flat rings, then a tall straight tower on fewer moves: moves and height do
    not run at the same pace, which is what the Z readout has to survive."""
    out = ["; test", "G21", "G90", "M83", "G28", "M104 S210", "G1 F1800"]
    z = 0
    for k in range(layers):
        z = round(z + lh, 4)
        m = n if k < layers // 2 else 12
        out.append("G0 X%.3f Y%.3f Z%.3f" % (cx + r, cy, z))
        for i in range(1, m + 1):
            a = 2 * math.pi * i / m
            out.append("G1 X%.3f Y%.3f E0.05" % (cx + r * math.cos(a), cy + r * math.sin(a)))
    return "\n".join(out) + "\n"


def drop_file(v, x, y, path):
    data = {"items": [], "files": [os.path.abspath(path)], "dragOperationsMask": 1}
    for kind in ("dragEnter", "dragOver", "drop"):
        v.c.call("Input.dispatchDragEvent", type=kind, x=x, y=y, data=data)


def loaded(v, name, timeout=20):
    v.c.wait("(document.getElementById('s-name').textContent || '').indexOf(%s) >= 0"
             " && !(document.getElementById('load-overlay') || {}).offsetHeight" % js(name), timeout,
             "the file " + name)
    v.still(0.2)


def play_agree(v):
    """Picture, slider, readouts at one moment."""
    s = v.c.js("""(function(){ var p = __previewState(), d = __lastData, k = p.drawnSegs;
      return { k: k, n: p.animSeg, z: k ? d.ext[(k-1)*6+4] : d.minz, nz: p.nozzlePos,
        read: document.getElementById('tl-read').textContent, tm: document.getElementById('tm-z').textContent,
        scrub: +document.getElementById('scrub').value, minz: d.minz,
        t: k ? d.segT[Math.min(k, d.segT.length - 1)] / d.segT[d.segT.length - 1] : 0,
        layer: __cuts.filter(function(c){ return c <= k; }).length }; })()""")
    if s["z"] is not None and abs(float(s["tm"].split()[0]) - s["z"]) > 0.0051:
        return "Height (Z) says %s, the nozzle is at %.2f (move %d of %d)" % (s["tm"], s["z"], s["k"], s["n"])
    if abs(s["scrub"] / 1000 - s["t"]) > 0.02:
        return "the slider is at %d, the time at %.3f" % (s["scrub"], s["t"])
    return None


def group_viewer(v):
    """G-code viewer: open, drop, play, step, looks."""
    v.open()
    c = v.c
    tmp = tempfile.mkdtemp(prefix="uiview_")
    try:
        one, two = os.path.join(tmp, "one.gcode"), os.path.join(tmp, "two.gcode")
        text1 = make_gcode()
        with open(one, "w") as f:
            f.write(text1)
        with open(two, "w") as f:
            f.write(make_gcode(layers=6, r=12))
        v.mode("viewer")
        c.files("#file", one)
        loaded(v, "one.gcode")
        T.check(c.js("__lastData.extrudeCount") == 10 * 60 + 10 * 12 and c.visible("#tl-wrap"),
                "a file opens with all its moves", c.js("__lastData.extrudeCount"))
        T.check("5.7" in c.text("#s-height") and c.text("#s-foot").count("40") >= 1, "Details",
                (c.text("#s-height"), c.text("#s-foot")))
        # the same name again, changed on disk
        with open(one, "w") as f:
            f.write(make_gcode(layers=10))
        c.files("#file", one)
        c.pump(1.2)
        T.check(c.js("__lastData.extrudeCount") == 5 * 60 + 5 * 12,
                "opening the same file again reads it again", c.js("__lastData.extrudeCount"))
        with open(one, "w") as f:
            f.write(text1)
        drop_file(v, *v.spot(0.5, 0.5), two)
        loaded(v, "two.gcode")
        T.check(c.js("__lastData.maxz") < 2.5, "a file dropped on the page opens")
        drop_file(v, *v.spot(0.5, 0.5), one)
        loaded(v, "one.gcode")

        # play
        k = lambda: c.js("__previewState().drawnSegs")
        total = c.js("__previewState().animSeg")
        T.check(k() == total and play_agree(v) is None, "a file opens fully drawn", play_agree(v))
        v.click("#play")
        c.pump(0.5)
        a = k()
        v.click("#play")
        b = k()
        c.pump(0.3)
        T.check(0 < a < total and k() == b and play_agree(v) is None,
                "Play starts from the bottom, Pause holds", (a, b, k(), play_agree(v)))
        c.js("document.activeElement.blur()")
        v.key(" ", 32, text=" ")
        c.pump(0.4)
        T.check(k() > b and c.js("document.getElementById('play').title").startswith("Pause"),
                "Space plays on")
        v.key(" ", 32, text=" ")
        T.check(c.js("document.getElementById('play').title").startswith("Play"), "Space pauses")
        speeds = {}
        for s in ("1", "64"):
            c.choose("#speed", s)
            v.key("Home", 36)
            c.js("document.activeElement.blur()")
            v.key("Home", 36)
            v.key(" ", 32, text=" ")
            c.pump(0.4)
            speeds[s] = k()
            v.key(" ", 32, text=" ")
        T.check(speeds["64"] > 5 * max(1, speeds["1"]), "64x is faster than 1x", speeds)
        c.choose("#speed", "8")
        c.js("document.activeElement.blur()")

        # step: every layer, both ways, from any place
        v.key("Home", 36)
        T.check(k() == 0 and play_agree(v) is None, "Home", play_agree(v))
        cuts = c.js("__cuts")
        seen, bad = [], []
        for _ in range(len(cuts) + 2):
            v.key("ArrowRight", 39)
            seen.append(k())
            bad.append(play_agree(v))
        T.check(seen == cuts[1:] + [total] * 3, "Right visits every layer once", (seen, cuts))
        T.check(not any(bad), "at every layer the readouts are the nozzle's own", [b for b in bad if b][:2])
        seen = []
        for _ in range(len(cuts)):
            v.key("ArrowLeft", 37)
            seen.append(k())
        T.check(seen == cuts[:-1][::-1] + [0], "Left visits every layer once", (seen, cuts))
        r = c.js("(function(){ var r = document.getElementById('scrub').getBoundingClientRect();"
                 " return [r.left, r.top + r.height/2, r.width]; })()")
        bad = []
        for f in (0.13, 0.31, 0.48, 0.66, 0.83, 0.92):
            v.press(r[0] + r[2] * f, r[1])
            at = k()
            if play_agree(v):
                bad.append(play_agree(v))
            c.js("document.activeElement.blur()")
            v.key("ArrowRight", 39)
            up = k()
            v.press(r[0] + r[2] * f, r[1])
            c.js("document.activeElement.blur()")
            v.key("ArrowLeft", 37)
            down = k()
            if up != min([x for x in cuts if x > at] or [total]) or down != max([x for x in cuts if x < at] or [0]):
                bad.append((at, up, down))
        T.check(not bad, "from anywhere: Right is the next layer, Left the start of this one", bad[:3])
        v.key("End", 35)
        T.check(k() == total and play_agree(v) is None, "End")

        # readouts over the picture
        a = c.visible("#telemetry-group")
        v.click("#telemetry-toggle")
        b = c.visible("#telemetry-group")
        v.click("#telemetry-toggle")
        T.check(a != b and c.visible("#telemetry-group") == a, "the live readout folds and unfolds")
        p = c.js("(function(){ var r = document.getElementById('spark').getBoundingClientRect();"
                 " return [r.left, r.top + r.height/2, r.width]; })()")
        v.move(p[0] + p[2] * .5, p[1])
        c.pump(0.2)
        tip = c.text("#tl-hover") if c.visible("#tl-hover") else ""
        v.move(*v.spot(0.5, 0.05))
        c.pump(0.2)
        T.check("mm" in tip and not c.visible("#tl-hover"), "the flow strip tells the layer under the mouse", tip)
        r1 = v.rect()
        q = c.js("(function(){ var r = document.getElementById('splitter').getBoundingClientRect();"
                 " return [r.left + r.width/2, r.top + r.height/2]; })()")
        v.drag(q, (q[0] + 60, q[1]))
        v.still()
        r2 = v.rect()
        v.drag((q[0] + 60, q[1]), q)
        v.still()
        T.check(abs(r1[2] - r2[2] - 60) < 4 and abs(v.rect()[2] - r1[2]) < 2,
                "a wider side panel leaves a narrower picture, and back", (r1[2], r2[2], v.rect()[2]))

        # looks: on, off, and what the tick says is what is drawn
        look = lambda: c.js("[__segColor(5), __segColor(700)]")
        plain = look()
        for mode in ("height", "overhang", "plain"):
            c.choose("#t-colormode", mode)
            v.still()
            T.check(c.visible("#legend") == (mode != "plain") or mode == "overhang",
                    "colour %s: legend" % mode)
        T.check(look() == plain, "Plain again is the first picture")
        for id_ in ("t-xray", "t-bands", "t-risk", "t-travel", "t-printer", "t-bed"):
            n = c.js("__drawCount()")
            on = c.js("document.getElementById(%s).checked" % js(id_))
            v.click("#" + id_)
            v.still()
            redrawn = c.js("__drawCount()") > n
            v.click("#" + id_)
            v.still()
            T.check(redrawn and c.js("document.getElementById(%s).checked" % js(id_)) == on
                    and look() == plain, "%s on and off" % id_, (redrawn, look(), plain))
        v.click("#t-xray")
        v.click("#t-printer")
        v.click("#t-spin")
        c.choose("#speed", "32")
        c.choose("#t-colormode", "height")
        c.reload("!!window.__zoneDebug")
        v.ready()
        if c.visible("#sr-continue"):
            c.click("#sr-continue")
        v.mode("viewer")
        c.files("#file", one)
        loaded(v, "one.gcode")
        st = c.js("""[document.getElementById('t-spin').checked, __controls.autoRotate,
                      document.getElementById('speed').value]""")
        T.check(st[0] == st[1], "after a reload Spin and its tick agree", st)
        c.js("document.activeElement.blur()")
        v.key("Home", 36)
        v.key(" ", 32, text=" ")
        t0 = time.time()
        c.pump(0.6)
        v.key(" ", 32, text=" ")
        dt = time.time() - t0
        read = c.text("#tl-read")
        done = c.js("__lastData.segT[__previewState().drawnSegs]")
        T.check(0.5 < done / (dt * float(st[2])) < 1.5 or done >= c.js("__lastData.segT.slice(-1)[0]"),
                "after a reload the speed shown is the speed played", (st[2], done, dt, read))

        # a design file on the page is a design, not G-code
        drop_file(v, *v.spot(0.5, 0.5), CYL)
        try:
            c.wait("/cylinder/.test(document.getElementById('mesh-name').textContent)", 6)
            ok = True
        except UiError:
            ok = False
        T.check(ok, "an STL dropped on the page is imported",
                c.js("document.getElementById('s-name').textContent"))
        junk = os.path.join(tmp, "notes.gcode")
        with open(junk, "w") as f:
            f.write("hello\n" * 30)
        if c.visible("#mode-design .mode-btn"):
            v.mode("viewer")
        c.files("#file", junk)
        c.pump(1.2)
        finite = c.js("""['s-height','s-foot','tm-z','tl-read','z-hi'].map(function(i){
          return document.getElementById(i).textContent; }).join(' ')""")
        T.check("NaN" not in finite and "Infinity" not in finite, "a file without moves shows no nonsense",
                finite)
        T.check("one.gcode" in c.text("#s-name") and "notes.gcode" in c.js("document.body.innerText"),
                "... is named as unusable, and the open file stays")
        errors_free(c, "viewer")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---- STL -------------------------------------------------------------------------
def generate(v, timeout=180):
    c = v.c
    v.show("gen-btn")
    c.js("document.getElementById('gen-status').textContent = ''")
    v.click("#gen-btn")
    c.wait("""(function(){ var s = document.getElementById('gen-status');
      return !document.getElementById('gen-btn').disabled && s.textContent
        && !/^(Starting|Mesh expired)/.test(s.textContent); })()""", timeout, "Generate to finish")
    c.pump(1.0)
    v.still(0.2)
    return c.js("document.getElementById('gen-status').className")


def import_stl(v, path):
    v.c.files("#load-design-file", path)
    name = os.path.basename(path)
    v.c.wait("document.getElementById('mesh-name').textContent === %s && document.getElementById('mesh-info')"
             ".style.display !== 'none' && !document.getElementById('stl-status').offsetHeight"
             " && !!__designSnapshot().mesh_base_id" % js(name), 20, "the mesh " + name)
    v.still(0.1)


def mesh_agree(v):
    c, req = v.c, v.request()
    st = c.js("""[document.getElementById('mesh-info').offsetHeight > 0, document.getElementById('mesh-scale').value,
      document.getElementById('mesh-lh').value, document.getElementById('mesh-mode-texture').checked,
      document.getElementById('planar-panel').offsetWidth > 0]""")
    has = bool(req.get("mesh_id") or req.get("mesh_base_id"))
    if has != st[0] and c.visible("#step-model"):
        return "panel %s, request has a mesh: %s" % (st[0], has)
    if not has:
        return "the planar panel is open without a mesh" if st[4] and not req.get("hybrid_base_height") else None
    tex = req.get("mode") == "mesh_texture"
    if tex != st[3] or tex == st[4]:
        return "texture sent %s, ticked %s, planar panel open %s" % (tex, st[3], st[4])
    scale = req.get("scale") if tex else req.get("mesh_base_scale")
    if st[1] == "" or abs(float(st[1]) - (1 if scale is None else scale)) > 1e-9:
        return "Scale shows %r, sent %r" % (st[1], scale)
    if tex and (st[2] == "" or abs(float(st[2]) - req["layer_height"]) > 1e-9):
        return "Layer height shows %r, sent %r" % (st[2], req["layer_height"])
    return None


def group_stl(v):
    """STL in: scale, modes, replace, clear, outdated mark."""
    v.open()
    c = v.c
    v.step("model")
    import_stl(v, CYL)
    T.check(mesh_agree(v) is None, "an imported STL: panel = request", mesh_agree(v))
    for typed, want in ((2, 2), (99, 10), (0, 0.1), ("", 1), (1.5, 1.5), (1, 1)):
        n = c.js("__drawCount()")
        c.type("#mesh-scale", typed)
        v.still()
        T.check(mesh_agree(v) is None and float(c.value("#mesh-scale") or -1) == want
                and (typed == 0 or c.js("__drawCount()") > n), "Scale %r ends as %s" % (typed, want),
                (c.value("#mesh-scale"), mesh_agree(v)))
        if c.value("#mesh-scale") == "":
            c.type("#mesh-scale", 1)
    v.click("#mesh-mode-texture")
    for typed, want in ((0.2, .2), (9, .6), (0.01, .1), ("", .3)):
        c.type("#mesh-lh", typed)
        T.check(mesh_agree(v) is None and float(c.value("#mesh-lh") or -1) == want,
                "Layer height %r ends as %s" % (typed, want), (c.value("#mesh-lh"), mesh_agree(v)))
    c.type("#mesh-lh", 0.3)
    v.click("#mesh-mode-planar")
    T.check(not c.visible("#mesh-lh"), "Print as base offers no Layer height that would not be used")
    for _ in range(2):
        v.click("#mesh-mode-texture")
        v.still()
        a = mesh_agree(v)
        v.click("#mesh-mode-planar")
        v.still()
        T.check(a is None and mesh_agree(v) is None, "both uses, to and fro", (a, mesh_agree(v)))
    v.click("#mesh-mode-texture")
    v.still()
    v.undo()
    T.check(mesh_agree(v) is None and v.request().get("mode") != "mesh_texture", "undo of the use",
            mesh_agree(v))
    v.redo()
    T.check(mesh_agree(v) is None and v.request().get("mode") == "mesh_texture", "redo of the use",
            mesh_agree(v))

    # G-code made, then the scale changes: it is outdated and must say so
    c.type("#d-height", 12)
    generate(v)
    T.check(c.js("!!__lastData && __lastData.extrudeCount > 1000"), "Wrap around generates",
            c.js("document.getElementById('gen-status').textContent"))
    badge = lambda: c.js("getComputedStyle(document.getElementById('stale-badge')).display") != "none"
    T.check(not badge(), "fresh G-code is not marked outdated")
    if c.visible("#mode-viewer .mode-btn"):
        v.mode("design")
    v.step("model")
    for id_, new, old in (("mesh-scale", 1.4, 1), ("mesh-lh", 0.2, 0.3)):
        c.type("#" + id_, new)
        a = badge()
        c.type("#" + id_, old)
        T.check(a and not badge(), "%s changed after Generate: marked outdated, put back: not" % id_,
                (a, badge()))

    # replace, twice at once: the later one wins, everywhere
    v.click("#mesh-mode-planar")
    c.type("#mesh-scale", 2)
    import_stl(v, STAR)
    T.check(c.value("#mesh-scale") and mesh_agree(v) is None, "a second STL replaces the first",
            mesh_agree(v))
    c.files("#load-design-file", CYL)
    c.files("#load-design-file", STAR)
    c.pump(1.5)
    T.check("star" in c.text("#mesh-name") and mesh_agree(v) is None and not c.visible("#stl-status"),
            "two at once: the later one stays", (c.text("#mesh-name"), mesh_agree(v)))
    # a changed value while uploading
    c.files("#load-design-file", CYL)
    c.type("#d-radius", 25)
    c.pump(1.2)
    T.check("cylinder" in c.text("#mesh-name") and v.request()["radius"] == 25 and mesh_agree(v) is None,
            "a value typed during the upload is kept", mesh_agree(v))

    # clear
    v.still()
    v.click("#mesh-clear")
    v.still(0.2)
    T.check(c.value("#mesh-scale") == "1.0", "the next model starts at its own size", c.value("#mesh-scale"))
    T.check(mesh_agree(v) is None and not c.visible("#mesh-info") and not c.visible("#planar-panel"),
            "Clear mesh", mesh_agree(v))
    c.js("document.activeElement.blur()")
    v.key("f", 70)
    v.still(0.4)
    mid = v.camera()[1][1]                  # Fit aims at the middle of what is drawn
    T.check(abs(mid - v.stored()["height"] / 2) < 3, "after Clear the wall stands on the bed again",
            (mid, v.stored()["height"]))
    import_stl(v, CYL)
    c.type("#mesh-scale", 1.5)
    v.still()
    before = v.request()
    v.open(fresh=False)
    c.pump(1.0)
    v.step("model")
    after = v.request()
    T.check(mesh_agree(v) is None and bool(after.get("mesh_base_id")), "a reload brings the mesh back",
            mesh_agree(v))
    T.check(after.get("mesh_base_scale") == before.get("mesh_base_scale")
            and after["layer_height"] == before["layer_height"], "... at the scale it had",
            (before.get("mesh_base_scale"), after.get("mesh_base_scale")))
    errors_free(c, "stl")


# ---- planar side panel -------------------------------------------------------------
def flat_request(v):
    out = {}
    for k, val in v.request().items():
        out[k] = json.dumps(val, sort_keys=True)
    return out


def group_planar(v):
    """Every setting of the planar base panel."""
    v.open()
    c = v.c
    v.step("model")
    import_stl(v, CYL)
    T.check(c.visible("#planar-panel"), "the panel opens with the mesh")
    # open every section, tick the switches that hide others
    for _ in range(3):
        for h in c.js("""[].filter.call(document.querySelectorAll('#planar-panel .sec-toggle[aria-expanded=false]'),
                         function(h){ return h.offsetHeight; }).map(function(h){ return h.id; })"""):
            v.click("#" + h)
        for h in c.js("""[].filter.call(document.querySelectorAll('#planar-panel input[type=checkbox]'),
                         function(e){ return e.offsetHeight && !e.checked && !e.disabled; }).map(function(e){ return e.id; })"""):
            v.click("#" + h)
    v.still()
    ids = c.js("""[].filter.call(document.querySelectorAll('#planar-panel input, #planar-panel select'),
      function(e){ return e.offsetHeight && !e.disabled && !e.readOnly && e.id; }).map(function(e){
        return { id: e.id, tag: e.tagName, type: e.type, min: e.min, max: e.max, step: e.step,
                 opts: e.options ? [].map.call(e.options, function(o){ return o.value; }) : null }; })""")
    T.check(len(ids) >= 45, "the panel's controls were found", len(ids))
    silent, wrong, sticky = [], [], []
    c.type("#d-meshbase-blend", 3)          # or its switch would have nothing to switch
    for e in ids:
        id_ = "#" + e["id"]
        a = flat_request(v)
        diff = lambda: {k: x for k, x in flat_request(v).items() if a.get(k) != x}
        gone = lambda: [k for k in a if k not in v.request()]
        if e["type"] == "checkbox":
            v.click(id_)
            d = diff() or gone()
            v.click(id_)
            if not d:
                silent.append(e["id"])
            if flat_request(v) != a:
                sticky.append((e["id"], "off and on"))
        elif e["tag"] == "SELECT":
            was = c.value(id_)
            for o in e["opts"]:
                if o == was:
                    continue
                c.choose(id_, o)
                d = diff()
                if o and not any(json.dumps(o) == x for x in d.values()) and not gone():
                    silent.append((e["id"], o, d))
            c.choose(id_, was)
            if flat_request(v) != a:
                sticky.append((e["id"], diff(), gone()))
        elif e["type"] == "number":
            was = c.value(id_)
            lo, hi = float(e["min"] or -1e9), float(e["max"] or 1e9)
            whole = float(e["step"] or 1) >= 1
            mid = round((lo + hi) / 2) if whole else round((lo + hi) / 2, 2)
            tries = [(mid, mid)]
            if e["max"]:
                tries.append((hi + 5, hi))
            if e["min"]:
                tries.append((lo - 5, lo))
            for typed, want in tries:
                c.type(id_, typed)
                shown = c.value(id_)
                if shown == "" or abs(float(shown) - want) > 1e-6:
                    if not (float(shown or -1e9) >= lo and float(shown or 1e9) <= want):
                        wrong.append((e["id"], typed, shown))
                if typed == mid and str(mid) != was:
                    vals = [json.loads(x) for x in diff().values()]
                    if not any(isinstance(x, (int, float)) and (abs(x - float(shown)) < 1e-6
                               or abs(x * 100 - float(shown)) < 1e-6) for x in vals):
                        silent.append((e["id"], shown, diff()))
            c.type(id_, was)
            if flat_request(v) != a:
                sticky.append((e["id"], was, c.value(id_), diff(), gone()))
        elif e["type"] == "range":
            r = c.js("(function(){ var e = document.querySelector(%s); e.scrollIntoView({block:'center'});"
                     " var r = e.getBoundingClientRect(); return [r.left, r.top + r.height/2, r.width]; })()" % js(id_))
            was = c.value(id_)
            v.press(r[0] + r[2] * .3, r[1])
            if not diff():
                silent.append((e["id"], c.value(id_)))
            c.js("document.activeElement.blur()")
            v.undo()
            if c.value(id_) != was or flat_request(v) != a:
                sticky.append((e["id"], was, c.value(id_)))
        elif e["type"] == "text":
            c.type(id_, "50%")
            if not diff():
                silent.append(e["id"])
            c.type(id_, "junk")
            if "junk" in json.dumps(diff()):
                wrong.append((e["id"], "junk is sent"))
            c.type(id_, "")
            if flat_request(v) != a:
                sticky.append((e["id"], diff()))
    T.check(not silent, "every setting reaches the request", silent[:6])
    T.check(not wrong, "no box shows a number beyond its limits", wrong[:6])
    T.check(not sticky, "every setting can be put back exactly", sticky[:6])
    was = v.request()
    v.open(fresh=False)
    c.pump(1.0)
    now = v.request()
    keys = [k for k in was if k not in ("mesh_base_id", "mesh_id") and was[k] != now.get(k)]
    T.check(not keys, "a reload keeps the panel's settings", keys)
    errors_free(c, "planar")


# ---- phone --------------------------------------------------------------------------
def touch(v, kind, pts):
    v.c.call("Input.dispatchTouchEvent", type=kind, touchPoints=[
        {"x": x, "y": y, "id": i} for i, (x, y) in enumerate(pts)])


def swipe(v, a, b, steps=8):
    touch(v, "touchStart", [a])
    for i in range(1, steps + 1):
        touch(v, "touchMove", [(a[0] + (b[0] - a[0]) * i / steps, a[1] + (b[1] - a[1]) * i / steps)])
    touch(v, "touchEnd", [])


def group_phone(v):
    """Fingers, upright and on its side."""
    c = v.c
    try:
        for name, w, h in (("upright", 390, 844), ("on its side", 844, 390)):
            c.size(w, h, mobile=True)
            c.call("Emulation.setTouchEmulationEnabled", enabled=True, maxTouchPoints=2)
            v.open()
            r = v.rect()
            T.check(r[2] > 150 and r[3] > 100, "%s: the 3D view has room" % name, r)
            T.check(c.js("document.documentElement.scrollWidth <= innerWidth + 1"),
                    "%s: nothing sticks out sideways" % name)
            free = c.js("""(function(){ var cv = __cageDebug().canvas, r = cv.getBoundingClientRect(), out = [];
              for(var y = r.top + 12; y < r.bottom - 12; y += 12) for(var x = r.left + 20; x < r.right - 80; x += 12)
                if(document.elementFromPoint(x, y) === cv && document.elementFromPoint(x + 60, y) === cv
                   && __zoneDebug().bandPickAt(x, y) < 0) out.push([x, y]);
              return out[Math.floor(out.length / 3)] || null; })()""")
            if not T.check(free is not None, "%s: the model can be reached" % name):
                continue
            a = v.camera()
            swipe(v, free, (free[0] + 55, free[1]))
            v.still()
            b = v.camera()
            T.check(math.dist(a[0], b[0]) > 5 and math.dist(a[1], b[1]) < 1e-3, "%s: one finger turns" % name)
            d = v.dist()
            touch(v, "touchStart", [free, (free[0] + 40, free[1])])
            for i in range(1, 7):
                touch(v, "touchMove", [(free[0] - 2 * i, free[1]), (free[0] + 40 + 4 * i, free[1])])
            touch(v, "touchEnd", [])
            v.still()
            T.check(v.dist() < d * 0.9, "%s: two fingers zoom" % name, (d, v.dist()))
            a = v.camera()
            swipe(v, free, (free[0] + 55, free[1]))
            v.still()
            T.check(math.dist(a[0], v.camera()[0]) > 5, "%s: and one finger still turns" % name)
            # a zone by finger
            small = c.js("""['navcube', 'tool-measure'].filter(function(i){ var e = document.getElementById(i);
              if(!e || !e.offsetHeight) return false; var r = e.getBoundingClientRect();
              return r.left < 0 || r.top < 0 || r.right > innerWidth + 1 || r.bottom > innerHeight + 1; })""")
            T.check(not small, "%s: cube and Measure are on the screen" % name, small)
            errors_free(c, name)
    finally:
        c.call("Emulation.setTouchEmulationEnabled", enabled=False)
        c.size(1400, 900)


# ---- no WebGL ----------------------------------------------------------------------
def group_nowebgl(base):
    """The designer without a 3D view."""
    with Chrome(headed=OPT.headed, webgl=False) as c:
        if c.js("!!document.createElement('canvas').getContext('webgl')"):
            T.skip("no WebGL", "this Chrome still offers it")
            return
        c.goto(base + "/viewer/index.html", "!!document.getElementById('ux-scratch')")
        c.wait("document.getElementById('printer-combo-label').textContent.length > 2", 20, "the printer list")
        c.click("#ux-scratch")
        v = View(c, base)
        T.check("WebGL" in c.js("document.body.innerText") or "3D" in c.js("document.body.innerText"),
                "the page says why there is no picture")
        c.reset_logs()
        v.open_zones()
        v.click("#zo-add-zone")
        c.choose(ROW % 1 + "[data-help-id=zo-pattern] select", "ripple")
        T.check(rows_agree(v) is None and len(v.request().get("zone_overrides") or []) == 1,
                "zones work in the dialog", rows_agree(v))
        v.click("#zo-modal-done")
        v.show("point-edit-btn")
        v.click("#point-edit-btn")
        v.click(".pe-rail-item[data-pe-tab=radial]")
        v.click("#pe-push-enable")
        T.check(points_agree(v) is None and "point_radial_push" in v.request(), "Point Edit works")
        v.click("#pe-modal-done")
        v.step("model")
        c.files("#load-design-file", CYL)
        c.wait("document.getElementById('mesh-info').offsetHeight > 0", 20, "the mesh panel")
        T.check(bool(v.request().get("mesh_base_id")), "an STL can be imported")
        v.click("#mesh-clear")
        v.show("sil-asym-panel")
        v.click(".sil-mode-btn[data-silmode=asym]")
        v.click(".sil-mode-btn[data-silmode=sym]")
        errors_free(c, "no WebGL")



# ---- undo -----------------------------------------------------------------------------
def group_undo(v):
    """Ctrl+Z from wherever the focus is, and what it leaves behind."""
    v.open()
    c = v.c
    v.show("sil-asym-panel")
    v.click(".sil-mode-btn[data-silmode=asym]")
    v.show("d-shape")
    was = v.stored()
    c.choose("#d-shape", "star")
    c.js("document.getElementById('d-shape').focus()")
    v.undo()
    T.check(same(was, v.stored()), "Ctrl+Z works with the focus on a list")
    v.redo()
    T.check(v.stored()["shape"] == "star", "and Ctrl+Shift+Z")
    c.js("document.activeElement.blur()")
    for _ in range(8):
        v.undo()
    h = c.js("__hist()")
    c.type("#d-radius", v.stored()["radius"])
    v.still()
    n = c.js("__hist()")
    T.check(h["undo"] == 0 and h["redo"] >= 2 and (n["undo"], n["redo"]) == (0, h["redo"]),
            "after undo, typing the value that is there is no edit: Redo stays", (h, n))
    errors_free(c, "undo")


# ---- while G-code is being made -----------------------------------------------------
def group_during(v):
    """A result that arrives in the middle of something."""
    v.open()
    c = v.c
    add_zone_at(v, 0.5, 0.62)
    for what in ("a zone ring is held", "a handle is held", "the menu is open"):
        if what == "a handle is held":
            v.show("sil-asym-panel")
            v.click(".sil-mode-btn[data-silmode=asym]")
            v.still()
        v.show("gen-btn")
        c.js("window.__lastData = null")
        v.click("#gen-btn")
        if what == "the menu is open":
            v.press(*v.spot(0.5, 0.6), button="right")
        else:
            p = ring_xy(v, 0, "hi") if "ring" in what else front(v)[0]["screen"]
            v.move(*p, steps=2)
            v.down()
            v.move(p[0] + 12, p[1] - 25, steps=3)
        c.wait("!!window.__lastData", 60, "the G-code")
        c.pump(0.4)
        if v.held:
            v.move(v.at[0], v.at[1] - 5)
            v.up()
        else:
            v.esc()
        v.still(0.3)
        for _ in range(2):
            ok = v.orbits()
            T.check(ok and c.js("__controls.enabled") and not v.zones()["dragActive"],
                    "result arrives while %s: the view still turns" % what)
            if c.visible("#mode-viewer .mode-btn"):
                v.mode("design")
            else:
                break
        T.check(zones_agree(v) is None and cage_agree(v) is None,
                "result arrives while %s: picture = design = request" % what,
                (zones_agree(v), cage_agree(v)))
    errors_free(c, "during")


# ---- random walk ----------------------------------------------------------------------
class Skip(Exception):
    """This step is not possible in the present state."""


def need(x):
    if not x:
        raise Skip
    return x


def in_design(v):
    if v.c.visible("#mode-viewer .mode-btn"):
        v.mode("design")


def a_zone_add(v, fx, fy):
    in_design(v)
    need(len(v.stored().get("zone_overrides") or []) < MAX_ZONES)
    v.press(*v.spot(fx, fy), button="right")
    if v.c.visible("#preset-context-menu") or "Add zone here" not in v.c.text("#canvas-ctx-menu"):
        v.esc()
        raise Skip
    v.click("#canvas-ctx-menu .ctx-item:nth-last-child(2)")


def ring_grab(v, pick):
    in_design(v)
    r = v.rect()
    rs = [k for k in v.zones()["rings"] if k["screen"] and r[0] + 70 < k["screen"][0] < r[0] + r[2] - 70
          and r[1] + 20 < k["screen"][1] < r[1] + r[3] - 20
          and v.c.js("document.elementFromPoint(%f,%f) === __cageDebug().canvas" % tuple(k["screen"]))]
    return need(rs)[int(pick * len(rs))]["screen"]


def a_ring(v, pick, dy):
    p = ring_grab(v, pick)
    v.drag(p, (p[0], p[1] + dy))


def a_ring_esc(v, pick, dy):
    p = ring_grab(v, pick)
    was = v.stored()
    v.move(*p)
    v.down()
    v.move(p[0], p[1] + dy)
    v.esc()
    v.up()
    v.still()
    if not same(was, v.stored()) and not v.cage()["count"]:
        raise AssertionError("Escape did not restore the drag: %r -> %r" % (
            was["zone_overrides"], v.stored()["zone_overrides"]))


def a_band(v, pick, dy):
    in_design(v)
    n = need(v.zones()["ringCount"] // 2)
    p = need(band_xy(v, need(v.zones()["rings"])[2 * int(pick * n)]["zoneIdx"]))
    v.drag(p, (p[0], p[1] + dy))


def a_zone_remove(v, pick):
    in_design(v)
    n = need(v.zones()["ringCount"] // 2)
    p = need(band_xy(v, v.zones()["rings"][2 * int(pick * n)]["zoneIdx"]))
    v.press(*p, button="right")
    need("Remove zone" in v.c.text("#canvas-ctx-menu"))
    v.c.js("0")
    x, y = v.c.js("""(function(){ var b = [].filter.call(document.querySelectorAll('#canvas-ctx-menu .ctx-item'),
      function(b){ return /Remove zone/.test(b.textContent); })[0].getBoundingClientRect();
      return [b.left + b.width / 2, b.top + b.height / 2]; })()""")
    v.press(x, y)


def a_zone_rows(v, box, val):
    in_design(v)
    v.open_zones()
    try:
        need(v.c.visible("#zo-rows .zo-row"))
        n = v.c.js("document.querySelectorAll('#zo-rows .zo-row').length")
        k = 1 + int(abs(val) * 7) % n
        need(not v.c.js("document.querySelector(%s).disabled" % js(zone_box(box, k))))
        v.c.type(zone_box(box, k), val)
        bad = rows_agree(v)
        if bad:
            raise AssertionError(bad)
    finally:
        v.click("#zo-modal-done")


def a_cage_mode(v, name):
    in_design(v)
    v.show("sil-asym-panel" if v.cage()["count"] else "sil-sym-panel")
    v.click(".sil-mode-btn[data-silmode=%s]" % name)


def a_cage(v, row, side, px, mods):
    in_design(v)
    need(v.cage()["count"])
    h = front(v, row)[side]
    r = v.rect()
    x, y = h["screen"]
    need(r[0] + 60 < x < r[0] + r[2] - 60 and r[1] + 10 < y < r[1] + r[3] - 10
         and v.c.js("document.elementFromPoint(%f,%f) === __cageDebug().canvas" % (x, y)))
    dx, dy = outward(v, h, px)
    if mods or not px:
        v.press(x, y, mods=mods)
    else:
        v.drag((x, y), (x + dx, y + dy))


def a_orbit(v, dx, dy):
    p = v.spot(0.5, 0.06)
    v.move(*p)
    need(not v.zones()["hoverLocked"])       # a tall model can reach up there
    was = v.stored()
    v.drag(p, (p[0] + dx, p[1] + dy))
    v.still()
    if not same(was, v.stored()):
        raise AssertionError("turning the view changed the design")


def a_wheel(v, dy):
    v.wheel(*v.spot(0.5, 0.5), dy)


def a_key(v, name, code, mods):
    v.c.js("document.activeElement.blur()")
    v.key(name, code, mods)


def a_measure(v, fx, fy):
    v.c.js("document.activeElement.blur()")
    was = v.stored()
    v.key("m", 77)
    if v.c.js("__measureState().on"):
        v.press(*v.spot(fx, fy))
        v.press(*v.spot(fx, fy + .05))
        if len(v.c.js("__measureState().points")) > 2:
            raise AssertionError("more than two measuring points")
        v.key("m", 77)
    if v.c.visible("#measure-card") or not same(was, v.stored()):
        raise AssertionError("measuring left something behind")


def a_type(v, id_, val):
    in_design(v)
    v.show(id_)
    v.c.type("#" + id_, val)


def a_choose(v, id_, val):
    in_design(v)
    v.show(id_)
    v.c.choose("#" + id_, val)


def a_mode(v):
    v.mode("design" if v.c.visible("#mode-viewer .mode-btn") else "viewer")


def a_points(v, tab, tick, id_, val):
    in_design(v)
    v.show("point-edit-btn")
    v.click("#point-edit-btn")
    v.click(".pe-rail-item[data-pe-tab=%s]" % tab)
    v.click("#" + tick)
    v.c.type("#" + id_, val)
    bad = points_agree(v)
    v.click("#pe-modal-done")
    if bad:
        raise AssertionError(bad)


def a_stl(v, on):
    in_design(v)
    v.step("model")
    if on:
        import_stl(v, STAR if v.c.visible("#mesh-info") else CYL)
    else:
        need(v.c.visible("#mesh-clear"))
        v.click("#mesh-clear")


def a_stl_use(v, name):
    in_design(v)
    v.step("model")
    need(v.c.visible("#mesh-info"))
    v.click("#mesh-mode-" + name)


def a_reload(v):
    in_design(v)
    was = v.stored()
    had = bool(v.request().get("mesh_base_id") or v.request().get("mesh_id"))
    v.open(fresh=False, draft=False)
    if had:
        v.c.wait("document.getElementById('mesh-info').style.display !== 'none'", 15, "the mesh to return")
    v.still(0.2)
    now = v.stored()
    if had:
        was.pop("mesh_base_mode", None)       # goes back to its default on purpose
        now.pop("mesh_base_mode", None)
    # The page writes its lowest allowed value over the 0 a new design ships with
    # (designer.js, RESTORE_IGNORED_KEYS); undoing that first step brings 0 back.
    was["loop_per_turn"], now["loop_per_turn"] = was["loop_per_turn"] or 1, now["loop_per_turn"] or 1
    if not same(was, now):
        raise AssertionError("a reload changed the design: %s" % [k for k in was if was[k] != now.get(k)])


def random_step(rnd):
    r = rnd.random
    f = lambda a, b: round(a + (b - a) * r(), 3)
    table = [
        (6, lambda: (a_zone_add, f(.42, .58), f(.4, .75))),
        (7, lambda: (a_ring, f(0, .99), f(-160, 160))),
        (3, lambda: (a_ring_esc, f(0, .99), f(-160, 160))),
        (5, lambda: (a_band, f(0, .99), f(-200, 200))),
        (4, lambda: (a_zone_remove, f(0, .99))),
        (4, lambda: (a_zone_rows, rnd.choice(["zo-from", "zo-to", "zo-blend", "zo-ptwist", "zo-twist"]),
                     rnd.choice([-3, 0, 7.5, 22, 48, 900]))),
        (4, lambda: (a_cage_mode, rnd.choice(["asym", "asym", "sym"]))),
        (9, lambda: (a_cage, rnd.randrange(5), rnd.randrange(2), rnd.choice([0, -30, 25, 60, 300]),
                     rnd.choice([0, 0, 0, SHIFT, CTRL]))),
        (6, lambda: (a_orbit, f(-150, 150), f(0, 60))),
        (3, lambda: (a_wheel, rnd.choice([-240, -120, 120, 240]))),
        (4, lambda: (a_key, "f", 70, 0)),
        (6, lambda: (a_key, "z", 90, CTRL)),
        (4, lambda: (a_key, "z", 90, CTRL | SHIFT)),
        (2, lambda: (a_key, "Escape", 27, 0)),
        (3, lambda: (a_measure, f(.45, .55), f(.45, .65))),
        (3, lambda: (a_type, "d-radius", rnd.choice([12, 20, 32, 45, 60]))),
        (3, lambda: (a_type, "d-height", rnd.choice([10, 24, 60, 110]))),
        (2, lambda: (a_choose, "d-shape", rnd.choice(["circle", "star", "square"]))),
        (2, lambda: (a_choose, "d-pattern", rnd.choice(["", "ripple", "loops", "vwave"]))),
        (3, lambda: (a_mode,)),
        (3, lambda: (a_points,) + rnd.choice([
            ("mask", "pe-mask-enable", "pe-mask-scaleu", 99), ("radial", "pe-push-enable", "pe-push-amp", -2),
            ("smooth", "pe-smooth-enable", "pe-smooth-iter", 0), ("protection", "pe-prot-enable", "pe-prot-top", "")])),
        (2, lambda: (a_stl, rnd.random() < .6)),
        (2, lambda: (a_stl_use, rnd.choice(["texture", "planar"]))),
        (1, lambda: (a_reload,)),
    ]
    x = r() * sum(w for w, _ in table)
    for w, make in table:
        x -= w
        if x < 0:
            return make()
    return table[-1][1]()


def view_ok(v):
    """The rules that hold after every step. Returns a complaint or None."""
    c = v.c
    if c.errors or c.dialogs:
        return "console: %r" % (c.errors[:2] + c.dialogs[:1])
    design = c.visible("#mode-design .mode-btn")
    k = v.cage()
    if not k["controlsEnabled"] or k["dragActive"] or v.zones()["dragActive"]:
        return "the view is still locked by a drag"
    if k["hover"] >= 0 and k["tag"]["idx"] != k["hover"]:
        return "handle %d is lit without its readout" % k["hover"]
    st = v.camera()
    if not all(math.isfinite(x) for x in st[0] + st[1]) or not 1.9 < v.dist() < 3001:
        return "the camera is lost: %r" % (st,)
    if c.js("[].some.call(document.querySelectorAll('#panel input, #canvas-wrap'), function(e){"
            " return /NaN|Infinity|undefined/.test(e.value || e.textContent); })"):
        return "NaN on the page"
    h = c.js("[__hist().undo, __hist().redo, document.getElementById('undo-btn').disabled,"
             " document.getElementById('redo-btn').disabled]")
    if h[2] == bool(h[0]) or h[3] == bool(h[1]):
        return "undo/redo buttons do not match the history: %r" % h
    return zones_agree(v) or cage_agree(v) or (mesh_agree(v) if design else None)


def run_steps(v, steps, stats=None):
    """Does the steps on a fresh page. Returns (number of the bad step, complaint) or None."""
    v.open()
    for n, (act, *args) in enumerate(steps):
        before, u0 = v.stored(), v.undos()
        try:
            act(v, *args)
            done = True
        except Skip:
            done = False
        except (AssertionError, UiError) as e:
            return n, "%s: %s" % (type(e).__name__, e)
        if v.c.visible("#canvas-ctx-menu") or v.c.visible("#preset-context-menu"):
            v.esc()
        v.move(*v.spot(0.5, 0.05), steps=2)
        v.still()
        if stats is not None:
            stats[act.__name__] = stats.get(act.__name__, 0) + done
        bad = view_ok(v)
        if bad:
            return n, bad
        after, u1 = v.stored(), v.undos()
        if act not in (a_key, a_reload, a_stl) and u1 == u0 + 1 and not same(before, after):
            v.c.js("document.activeElement.blur()")
            v.undo()
            if not same(before, v.stored()):
                return n, "undo did not return the exact design: %s" % [
                    k for k in before if before[k] != v.stored().get(k)]
            bad = view_ok(v)
            if bad:
                return n, "after undo: " + bad
            v.redo()
            if not same(after, v.stored()):
                return n, "redo did not return the exact design"
            bad = view_ok(v)
            if bad:
                return n, "after redo: " + bad
        elif act not in (a_key, a_reload, a_stl) and u1 == u0 and not same(before, after) and u0 < 40:
            return n, "the design changed without an undo step: %s" % [
                k for k in before if before[k] != after.get(k)]
        elif u1 > u0 and same(before, after):
            return n, "an undo step for nothing"
    return None


def step_text(step):
    return "%s(%s)" % (step[0].__name__[2:], ", ".join(str(a) for a in step[1:]))


def group_walk(v):
    """Random real actions, the same rules after each."""
    left, seed, stats = OPT.steps, OPT.seed, {}
    while left > 0:
        rnd = random.Random(seed)
        steps = [random_step(rnd) for _ in range(min(left, 50))]
        steps[:0] = [[], [(a_cage_mode, "asym")], [(a_stl, True)]][seed % 3]   # three places to start from
        got = run_steps(v, steps, stats)
        if got:
            steps, complaint = steps[:got[0] + 1], got[1]
            end = time.time() + OPT.shrink
            size = max(1, len(steps) // 2)
            while size and time.time() < end:
                i, cut = 0, False
                while i < len(steps) - 1 and time.time() < end:
                    less = steps[:i] + steps[min(i + size, len(steps) - 1):]
                    again = run_steps(v, less)
                    if again and again[1][:24] == complaint[:24]:
                        steps, complaint, cut = less[:again[0] + 1], again[1], True
                    else:
                        i += size
                size = size // 2 if not cut or size > 1 else size
            T.check(False, "random walk, seed %d" % seed, "%s   after: %s" % (
                complaint, "; ".join(step_text(s) for s in steps)))
            v.c.reset_logs()
        else:
            T.check(True, "random walk, seed %d: %d steps" % (seed, len(steps)))
        left -= len(steps) if not got else 50
        seed += 1
    print("      steps done: " + ", ".join("%s %d" % (k[2:], n) for k, n in sorted(stats.items())))



GROUPS = ["camera", "zones", "zonedlg", "cage", "points", "measure", "viewer", "stl", "planar",
          "phone", "nowebgl", "undo", "during", "walk"]


def main():
    global OPT
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--only", action="append", choices=GROUPS)
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--steps", type=int, default=150)
    ap.add_argument("--shrink", type=int, default=60, help="seconds to shorten a failing walk")
    ap.add_argument("--root", default=ROOT, help="the checkout to serve")
    ap.add_argument("--shots", metavar="DIR", help="a picture when a group stops")
    OPT = ap.parse_args()
    if not find_chrome():
        T.skip("everything", "Chrome not found")
        print("0 passed, 0 failed, 1 skipped")
        return 0
    t0 = time.time()
    srv, c = None, None
    try:
        srv = Server(root=OPT.root).start()
        for g in OPT.only or GROUPS:
            T.group, t = g, time.time()
            try:
                if g in ("nowebgl",):
                    if c:
                        c.close()
                        c = None
                    globals()["group_" + g](srv.base)
                else:
                    c = c or Chrome(headed=OPT.headed)
                    globals()["group_" + g](View(c, srv.base))
            except Exception as e:
                tb, at = e.__traceback__, []
                while tb:
                    if tb.tb_frame.f_code.co_filename.endswith("test_ui_view.py"):
                        at.append(tb.tb_lineno)
                    tb = tb.tb_next
                T.check(False, "group ran to its end",
                        "%s: %s (lines %s)" % (type(e).__name__, e, at))
                if c and OPT.shots:
                    os.makedirs(OPT.shots, exist_ok=True)
                    c.shot(os.path.join(OPT.shots, g + ".png"))
            print("      (%s: %.0f s)" % (g, time.time() - t), flush=True)
        T.group = "server"
        out = srv.output()
        T.check("Traceback" not in out, "no server error behind any page",
                out[max(0, out.find("Traceback")):][:600])
    finally:
        if c:
            c.close()
        if srv:
            srv.stop()
    return T.summary(time.time() - t0)


if __name__ == "__main__":
    sys.exit(main())
