#!/usr/bin/env python3
"""Machine, files and Generate, used the way a person uses them.

    python tools/test_ui_flow.py                  everything, group by group
    python tools/test_ui_flow.py --only printer   one group (repeatable)
    python tools/test_ui_flow.py --only walk --seed 7 --steps 300
    python tools/test_ui_flow.py --root DIR       the same checks on another copy

A real serve.py behind a small proxy (which can delay an answer or play dead),
and a real Chrome moved with real mouse, key and touch events. The page's own
functions are only used to READ state, never to do the thing under test.

After every action three things must agree: what is on the screen, the design
kept in this browser, and the request that Generate would send.

The walk presses things at random (seeded). When a rule breaks it prints the
seed and the shortest list of actions that still breaks it.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import random
import re
import socket
import sys
import tempfile
import threading
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from web_harness import (ROOT, Checks, Chrome, Gcode, Server, Stl, UiError,  # noqa: E402
                         WebSocket, find_chrome, http_json)

T = Checks()
OPT = None
FIX = os.path.join(ROOT, "tools", "fixtures")
PORT, PROXY = 8820, 8821
CTRL, SHIFT = 2, 8

SMALL_CFG = """[stepper_x]
position_max: 180
position_min: 0
[stepper_y]
position_max: 180
position_min: 0
[stepper_z]
position_max: 90
[extruder]
nozzle_diameter: 0.4
max_temp: 240
[heater_bed]
max_temp: 75
[printer]
kinematics: corexy
max_velocity: 150
max_accel: 3000
max_z_velocity: 4
[gcode_macro PRINT_START]
gcode:
  G28
  M140 S{params.BED|default(60)|float}
  M190 S{params.BED|default(60)|float}
  M109 S{params.EXTRUDER|default(200)|float}
"""


# ---- between the page and the server -------------------------------------------
class Proxy:
    """Passes everything on. `slow` = {path prefix: seconds before the answer};
    `down` closes every connection, as a stopped server does."""

    def __init__(self, port, target):
        self.port, self.target = port, target
        self.slow, self.down, self.seen = {}, False, []
        self.sock = socket.socket()
        if os.name != "nt":
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", port))
        self.sock.listen(50)
        self.base = "http://127.0.0.1:%d" % port
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                a, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._one, args=(a,), daemon=True).start()

    def _one(self, a):
        try:
            with a:
                if self.down:
                    return
                buf = b""
                while b"\r\n\r\n" not in buf:
                    d = a.recv(65536)
                    if not d:
                        return
                    buf += d
                head, body = buf.split(b"\r\n\r\n", 1)
                lines = [x for x in head.split(b"\r\n")
                         if not x.lower().startswith(b"connection:")]
                need = sum(int(x.split(b":")[1]) for x in lines
                           if x.lower().startswith(b"content-length:"))
                while len(body) < need:
                    body += a.recv(65536)
                path = lines[0].split()[1].decode()
                self.seen.append(path)
                wait = max([v for k, v in list(self.slow.items()) if path.startswith(k)] or [0])
                with socket.create_connection(("127.0.0.1", self.target)) as b:
                    b.sendall(b"\r\n".join(lines) + b"\r\nConnection: close\r\n\r\n" + body)
                    while True:
                        d = b.recv(65536)
                        if not d:
                            return
                        time.sleep(wait)
                        wait = 0
                        a.sendall(d)
        except OSError:
            pass

    def close(self):
        self.sock.close()


# ---- the page --------------------------------------------------------------------
class Page:
    def __init__(self, c, base):
        self.c, self.base = c, base

    def open(self, fresh=True, start="scratch"):
        c = self.c
        if fresh:
            c.call("Storage.clearDataForOrigin", origin=self.base, storageTypes="all")
        c.reset_logs()
        c.goto(self.base + "/viewer/index.html", "!!window.__zoneDebug")
        self.ready()
        if fresh and start:
            c.wait("!!document.getElementById('ux-%s')" % start, 10, "the welcome")
            c.click("#ux-" + start)
        return self

    def ready(self):
        self.c.wait("document.querySelectorAll('#printer-combo-list .mb-combo-option').length > 5",
                    20, "the printer list")
        self.c.pump(0.15)

    def reload(self, answer="#sr-continue"):
        self.c.reload("!!window.__zoneDebug")
        self.ready()
        if answer and self.c.visible("#session-modal"):
            self.c.click(answer)

    # -- reading --
    def design(self):
        return self.c.js("window.__uxStartHooks.currentDesign()")

    def stored(self):
        return self.c.js("JSON.parse(localStorage.getItem('design-state') || 'null')")

    def body(self):
        return self.c.js("(function(){ try { return window.__designSnapshot(); }"
                         " catch(e){ return {error: e.message}; } })()")

    def raw(self, id_):
        return self.c.js("(document.getElementById(%s) || {}).textContent || ''" % json.dumps(id_))

    def toasts(self):
        return self.c.js("[].map.call(document.querySelectorAll('.uxc-toast-text'),"
                         " function(e){ return e.textContent; })")

    def focus(self):
        return self.c.js("document.activeElement.id || document.activeElement.className"
                         " || document.activeElement.tagName")

    def printers(self):
        return self.c.js("JSON.parse(localStorage.getItem('trident_printers') || '[]')")

    def filaments(self):
        return self.c.js("JSON.parse(localStorage.getItem('trident_custom_filaments') || '[]')")

    # -- doing --
    def key(self, name, code, mod=0):
        for t in ("keyDown", "keyUp"):
            self.c.call("Input.dispatchKeyEvent", type=t, key=name, code=name,
                        windowsVirtualKeyCode=code, modifiers=mod)

    def esc(self):
        self.key("Escape", 27)

    def undo(self, by="key"):
        if by == "key":
            self.key("z", 90, CTRL)
        else:
            self.c.click("#undo-btn")

    def redo(self, by="key"):
        if by == "key":
            self.key("y", 89, CTRL)
        else:
            self.c.click("#redo-btn")

    def tap(self, sel):
        x, y = self.c.point(sel)
        self.c.call("Input.dispatchTouchEvent", type="touchStart", touchPoints=[{"x": x, "y": y}])
        self.c.call("Input.dispatchTouchEvent", type="touchEnd", touchPoints=[])
        self.c.pump(0.05)

    def to_design(self):
        if self.c.visible("#mode-viewer .mode-btn[data-mode=design]"):
            self.c.click("#mode-viewer .mode-btn[data-mode=design]")

    def to_viewer(self):
        if self.c.visible("#mode-design .mode-btn[data-mode=viewer]"):
            self.c.click("#mode-design .mode-btn[data-mode=viewer]")

    def step(self, name):
        self.to_design()
        self.c.click(".step-item[data-step=%s]" % name)

    def size(self, **v):
        self.step("model")
        for k, x in v.items():
            self.c.type("#d-" + k, x)

    def printer(self, key):
        self.to_design()
        self.c.click("#printer-combo-btn")
        self.c.click("#printer-combo-opt-" + key)

    def filament(self, key):
        self.to_design()
        self.c.click("#filament-combo-btn")
        self.c.click("#filament-combo-list .mb-combo-option[data-key='%s']" % key)

    def file(self, name, data):
        p = os.path.join(self.c.profile, name)
        with open(p, "wb") as f:
            f.write(data if isinstance(data, bytes) else data.encode())
        return p

    def give_printer_file(self, path):
        self.c.click("#printer-add-btn")
        self.c.files("#pm-file", path)
        self.c.wait("document.getElementById('pm-stage-review').offsetHeight > 0 || "
                    "document.getElementById('pm-parse-error').offsetHeight > 0", 20,
                    "the answer to " + path)

    def finish_printer(self, amp=None):
        c = self.c
        c.pump(0.6)
        c.wait("!document.getElementById('pm-save-btn').disabled", 10, "Next to be possible")
        c.click("#pm-save-btn")
        if amp is not None:
            c.type("#pm-clearance-input", amp)
        c.click("#pm-save-btn")
        c.wait("document.getElementById('printer-modal').style.display === 'none'", 15,
               "the printer to be saved")
        c.pump(0.2)

    def add_printer(self, name, cfg=SMALL_CFG, amp=0.5):
        self.give_printer_file(self.file("small.cfg", cfg))
        self.c.type("#pm-name", name)
        self.finish_printer(amp)
        return self.design()["printer"]

    def edit_printer(self):
        self.to_design()
        self.c.click("#printer-edit-btn")
        self.c.wait("document.getElementById('pm-stage-review').offsetHeight > 0", 15, "the review")

    def generate(self, how="button", timeout=120):
        c = self.c
        if how == "button":
            self.step("generate")
            c.click("#gen-btn")
        elif how == "footer":
            c.click("#footer-generate")
        else:
            self.key("Enter", 13, CTRL)
        self.settled(timeout)
        return self.raw("gen-status")

    def foot(self):
        self.step("print")                      # the last step has its own big button
        self.c.click("#footer-generate")

    def settled(self, timeout=120):
        self.c.wait("""(function(){ var s = document.getElementById('gen-status').textContent;
          return !document.getElementById('gen-btn').disabled && s && !/^(Starting|Mesh expired)/.test(s); })()""",
                    timeout, "Generate to finish")
        self.c.wait("document.getElementById('ux-progress').style.display === 'none' || "
                    "document.getElementById('ux-progress').classList.contains('is-error')", 30,
                    "the 3D view to read the file")
        self.c.pump(0.1)

    def close_history(self):
        self.c.pump(0.2)
        if self.c.visible("#eh-modal-done"):
            self.c.click("#eh-modal-done")

    def load(self, path, expect):
        self.c.files("#load-design-file", path)
        self.c.wait(expect, 10, "the file to load")
        self.close_history()

    # -- the three views of one design --
    def disagreement(self):
        """What the screen, the kept design and the request disagree about."""
        r = self.c.js("""(function(){
          var $ = function(id){ return document.getElementById(id); }, bad = [];
          var H = window.__uxStartHooks, d = H.currentDesign(), p = H.printer(), h = window.__hist();
          function is(what, a, b){ if(JSON.stringify(a) !== JSON.stringify(b))
            bad.push(what + ': ' + JSON.stringify(a) + ' / ' + JSON.stringify(b)); }
          is('kept design', JSON.parse(localStorage.getItem('design-state')), d);
          is('printer known', !!p, true);
          if(p){
            is('printer name', $('printer-combo-label').textContent, p.name);
            var on = [].filter.call(document.querySelectorAll('#printer-combo-list [aria-selected=true]'), Boolean);
            is('marked printer', on.map(function(o){ return o.dataset.key; }), [d.printer]);
            is('limits line has the bed', $('mb-summary').textContent.indexOf(p.bed[0] + 'x' + p.bed[1]) >= 0, true);
            is('bed centre', d.bed_center, [p.bed[0] / 2, p.bed[1] / 2]);
            is('waves inside the limit', d.amp_profile.every(function(q){ return q[1] <= p.amp + 1e-9; }), true);
          }
          var f = $('d-filament');
          is('filament', f.value, d.filament || 'pla');
          is('filament name', $('filament-combo-label').textContent, f.options[f.selectedIndex].textContent);
          is('undo button', !$('undo-btn').disabled, h.undo > 0);
          is('redo button', !$('redo-btn').disabled, h.redo > 0);
          var b = null;
          try { b = window.__designSnapshot(); } catch(e){}
          is('missing filament is said', !b, $('filament-notice').style.display !== 'none');
          if(b){
            is('request printer', b.printer, d.printer);
            is('request radius', b.radius, d.radius);
            is('request height', b.height, d.height);
          }
          [['d-nozzletemp', 'nozzle_temp'], ['d-bedtemp', 'bed_temp'], ['d-retract-length', 'retraction_length'],
           ['d-zhop', 'travel_clearance'], ['d-retract-speed', 'retraction_speed'],
           ['d-unretract-speed', 'unretract_speed']].forEach(function(x){
            var e = $(x[0]), v = d[x[1]];
            if(!e.getClientRects().length || document.activeElement === e) return;   // on screen only
            is(x[0] + ' has a value', e.value !== '', true);
            if(v !== null) is(x[0], +e.value, v);
            is(x[0] + ' marked as changed', e.classList.contains('fm-overridden'), v !== null);
          });
          is('fan-off layers', +$('d-fan-off-layers').value, d.fan_off_layers);
          is('wipe distance', +$('d-wipe-distance').value, d.wipe_distance);
          is('wipe', $('d-wipe-enable').checked, d.wipe_enabled);
          var stale = $('stale-badge').style.display === 'block', busy = $('gen-btn').disabled;
          if(!busy) is('Generate says', $('footer-generate').textContent, stale ? 'Generate again' : 'Generate');
          return bad;
        })()""")
        return r

    def agree(self, label):
        bad = self.disagreement()
        return T.check(not bad, label + ": screen, kept design and request agree", bad)

    def clean(self, label, expected=()):
        """No console error and no alert, except the ones the test asked for."""
        errs = [e for e in self.c.errors if not any(x in e for x in expected)]
        T.check(not errs and not self.c.dialogs, label + ": no console errors, no alerts",
                errs[:3] + self.c.dialogs[:2])
        self.c.errors, self.c.dialogs = [], []


@contextlib.contextmanager
def part(p, name):
    """One thing that cannot be done must not hide the checks after it."""
    try:
        yield
    except (UiError, OSError, KeyError, TypeError, ValueError, IndexError) as e:
        T.check(False, name + ": can be done to the end", "%s: %s (line %d)"
                % (type(e).__name__, e, e.__traceback__.tb_next.tb_lineno))
        p.open()


def second_tab(c, base):
    """Another tab of the same browser: same storage, same session."""
    t = Chrome.__new__(Chrome)
    t.headed, t.profile, t.downloads, t.proc = c.headed, c.profile, c.downloads, c.proc
    t.next_id, t.replies = 0, {}
    t.reset_logs()
    t.target = c.call("Target.createTarget", url="about:blank")["targetId"]
    with open(os.path.join(c.profile, "DevToolsActivePort")) as f:
        port = f.read().split("\n")[0]
    pages = json.loads(urllib.request.urlopen("http://127.0.0.1:%s/json" % port, timeout=5).read())
    t.ws = WebSocket(next(p for p in pages if p["id"] == t.target)["webSocketDebuggerUrl"])
    for d in ("Page", "Runtime", "Log", "Network", "DOM"):
        t.call(d + ".enable")
    t.size(1400, 900)
    p = Page(t, base)
    t.goto(base + "/viewer/index.html", "!!window.__zoneDebug")
    p.ready()
    return p


# ---- 1. welcome, gallery, tour, guide -----------------------------------------------
def group_start(env):
    c, p = env.c, Page(env.c, env.base).open(start=None)
    c.wait("!!document.getElementById('ux-scratch')", 10, "the welcome")
    T.check(c.js("document.getElementById('panel').inert"), "the panel waits under the welcome")
    c.choose("#ux-printer", "bambu_a1")
    T.check(p.design()["printer"] == "bambu_a1" and "256 x 256" in c.text("#ux-printer-limits"),
            "a printer chosen in the welcome is the selected one", c.text("#ux-printer-limits"))
    for how in ("Escape", "x", "Cancel"):
        c.click("#ux-printer-add")
        T.check(c.visible("#printer-modal"), "welcome: the import dialog opens")
        p.esc() if how == "Escape" else c.click("#pm-modal-close" if how == "x" else "#pm-cancel-btn")
        c.pump(0.15)
        T.check(c.visible("#ux-welcome") and not c.visible("#printer-modal")
                and p.focus() == "ux-printer-add",
                "...and closes with %s, back in the welcome" % how, p.focus())
    p.reload(None)
    T.check(c.visible("#ux-welcome") and not c.visible("#session-modal")
            and c.value("#ux-printer") == "bambu_a1",
            "a first visit that was reloaded goes on with its printer")
    c.click("#ux-welcome .uxs-card[data-preset='4']")
    c.pump(0.4)
    T.check(not c.visible("#ux-welcome") and p.design()["radius"] == 28 and p.design()["height"] == 65,
            "a card in the welcome puts that design on the plate", p.design()["height"])
    p.agree("after the welcome")

    # gallery: every card, each undone, with the mouse passing over others
    first = p.design()
    for i in range(8):
        c.click("#ux-browse")
        for j in (0, 3, 5):                     # on the way there
            x, y = c.point("#ux-gallery .uxs-card[data-preset='%d']" % j)
            c.mouse("mouseMoved", x, y)
        c.click("#ux-gallery .uxs-card[data-preset='%d']" % i)
        c.pump(0.1)
        d, want = p.design(), c.js("window.__uxStartHooks.presetDesign(%d)" % i)
        same = all(d[k] == want[k] for k in ("shape", "radius", "height", "pattern", "xy_twist"))
        ok = same and not c.visible("#ux-gallery") and not p.disagreement()
        if d != first:
            if i % 2:
                c.click(".uxc-toast-act")
            else:
                p.undo("button")
        T.check(ok and p.design() == first, "design %d from the gallery, and back" % (i + 1),
                p.disagreement())
    c.click("#ux-browse")
    p.key("Tab", 9, SHIFT)
    last = p.focus()
    p.key("Tab", 9)
    T.check(last == "ux-gallery-close" or "uxs-card" in last, "Tab stays inside the gallery", last)
    p.esc()
    T.check(not c.visible("#ux-gallery") and p.focus() == "ux-browse", "Escape closes the gallery")
    c.click("#ux-browse")
    c.mouse("mousePressed", 5, 450)
    c.mouse("mouseReleased", 5, 450)
    T.check(not c.visible("#ux-gallery"), "a click beside the gallery closes it")

    # a preset's own Undo never takes back a later edit
    c.click("#ux-browse")
    c.click("#ux-gallery .uxs-card[data-preset='1']")
    c.type("#d-radius", 41)
    c.click(".uxc-toast-act")
    T.check(p.design()["radius"] == 41 and p.design()["shape"] == "star",
            "Undo of a preset leaves a later edit alone", p.design()["radius"])

    # tour: there and back, by mouse and keys, left and continued
    c.click("#ux-help-btn")
    pages = 0
    while c.visible("#guide-modal") and pages < 12:
        c.click("#guide-next")
        pages += 1
    T.check(pages == 6, "the guide has 6 pages and Done closes it", pages)
    c.click("#ux-help-btn")
    c.click("#guide-next")
    c.click("#guide-back")
    T.check(c.text("#guide-back") == "Skip", "the guide goes back to page 1")
    c.click("#guide-tour")
    seen = []
    while c.visible("#ux-tour") and len(seen) < 12:
        seen.append(c.text("#ux-tour-title"))
        if len(seen) == 3:
            p.key("ArrowLeft", 37)
            T.check(c.text("#ux-tour-title") == seen[1], "tour: back is the step before")
            p.key("ArrowRight", 39)
            p.key("z", 90, CTRL)
            T.check(p.design()["radius"] == 41, "tour: Ctrl+Z does not reach the design")
            p.esc()
            T.check(not c.visible("#ux-tour"), "tour: Escape leaves it")
            c.click("#ux-help-btn")
            T.check("3 of 7" in c.text("#guide-tour"), "tour: it can be continued", c.text("#guide-tour"))
            c.click("#guide-tour")
        c.click("#ux-tour-next")
    T.check(len(set(seen)) == 7 and p.focus() == "ux-help-btn", "the tour has 7 steps and an end", seen)
    n = c.js("document.querySelectorAll('.guide-slide').length")
    for i in range(n):
        c.click("#ux-help-btn")
        for _ in range(i):
            c.click("#guide-next")
        c.click(".guide-slide:nth-child(%d) .guide-show"
                % (1 + c.js("[].indexOf.call(document.querySelector('.guide-slide').parentNode.children,"
                            " document.querySelectorAll('.guide-slide')[%d])" % i)))
        ok = c.visible("#ux-tour") and not c.visible("#guide-modal")
        c.click("#ux-tour-leave")
        T.check(ok and not c.visible("#ux-tour"), "guide page %d: Show me where, and leave" % (i + 1))
    p.clean("welcome, gallery, guide, tour")

    # the same on a phone, with a finger
    c.size(390, 844, mobile=True)
    c.call("Emulation.setTouchEmulationEnabled", enabled=True)
    try:
        p.open(start=None)
        c.wait("!!document.getElementById('ux-scratch')", 10, "the welcome")
        p.tap("#ux-printer-add")
        p.tap("#pm-cancel-btn")
        T.check(c.visible("#ux-welcome"), "phone: import can be cancelled")
        p.tap("#ux-welcome .uxs-card[data-preset='1']")
        c.pump(0.5)
        T.check(p.design()["shape"] == "star", "phone: a card is on the plate")
        p.tap(".uxc-toast-act")
        T.check(p.design()["shape"] == "circle", "phone: and taken back")
        p.tap(".ux-setup")
        p.tap("#printer-combo-btn")
        T.check(c.js("""(function(){ var l = document.getElementById('printer-combo-list').getBoundingClientRect(),
          p = document.getElementById('panel-scroll').getBoundingClientRect();
          return l.top >= p.top && l.bottom <= p.bottom; })()"""), "phone: the open printer list is not cut off")
        p.tap("#printer-combo-opt-bambu_a1")
        p.tap("#filament-combo-btn")
        p.tap("#filament-combo-list [data-key=petg]")
        p.agree("phone: printer and filament by touch")
        T.check(p.design()["printer"] == "bambu_a1" and p.design()["filament"] == "petg",
                "phone: both were taken")
        p.tap("#filament-edit-btn")
        p.tap("#d-wipe-enable")
        p.tap("#fm-modal-done")
        T.check(p.design()["wipe_enabled"], "phone: the filament dialog works")
        p.clean("phone")
    finally:
        c.call("Emulation.setTouchEmulationEnabled", enabled=False)
        c.size(1400, 900)


# ---- 2. coming back -------------------------------------------------------------------
def group_session(env):
    c, p = env.c, Page(env.c, env.base).open()
    T.check(c.js("document.getElementById('undo-btn').disabled"),
            "a page nobody has touched has nothing to undo", c.js("window.__hist()"))
    p.size(radius=44, height=71)
    p.filament("petg")
    d = p.design()
    p.reload(None)
    T.check(c.visible("#session-modal") and "88 x 71" in c.text("#sr-summary"),
            "coming back: the question describes the design", c.text("#sr-summary"))
    p.undo()
    p.redo()
    T.check(p.design() == d, "Ctrl+Z behind the question changes nothing")
    p.esc()
    T.check(not c.visible("#session-modal") and p.design() == d, "Escape keeps the design")
    T.check(c.js("document.getElementById('undo-btn').disabled"),
            "coming back is not an edit to undo", c.js("window.__hist()"))
    p.agree("after coming back")
    p.printer("bambu_a1")
    p.reload("#sr-new")
    c.pump(0.2)
    n = p.design()
    T.check(n["radius"] == 32 and n["height"] == 60 and n["printer"] == "bambu_a1",
            "Start new: default design, same printer", (n["radius"], n["printer"]))
    p.agree("after Start new")
    p.undo()
    T.check(p.design()["radius"] == 44 and p.design()["height"] == 71 and p.stored() == p.design(),
            "Undo brings the old design back")
    p.redo("button")
    T.check(p.design() == n, "Redo starts new again")
    p.undo("button")
    p.reload()
    T.check(p.design()["radius"] == 44, "the undone state is what a reload keeps")
    # fine stitches are finer than the page allows before it knows the printer
    p.printer("trident")
    c.click("#ux-browse")
    c.click("#ux-gallery .uxs-card[data-preset='7']")
    p.step("texture")
    styles = c.js("[].map.call(document.getElementById('d-loop-style').options, function(o){ return o.value; })")
    for style in styles:
        if style == "custom":
            continue
        c.choose("#d-loop-style", style)
        a = p.body()
        p.reload()
        b = p.body()
        T.check((a["loop_row"], a["loop_up"]) == (b["loop_row"], b["loop_up"]),
                "loop style %s is the same after a reload" % style,
                (a["loop_row"], a["loop_up"], b["loop_row"], b["loop_up"]))
        p.step("texture")
    p.clean("coming back")


# ---- 3. printers ------------------------------------------------------------------------
def group_printer(env):
    c, p = env.c, Page(env.c, env.base).open()
    keys = c.js("[].map.call(document.querySelectorAll('#printer-combo-list .mb-combo-option'),"
                " function(o){ return o.dataset.key; })")
    # every one, there and back, by mouse; the design must come back by undo
    bad = []
    for k in keys:
        if k == "trident":
            continue
        d = p.design()
        p.printer(k)
        bad += [k + ": " + x for x in p.disagreement()]
        if p.design()["printer"] != k:
            bad.append(k + " not taken")
        after = p.design()
        p.undo()
        if p.design() != d:
            bad.append(k + ": undo is not exact")
        p.redo()
        if p.design() != after:
            bad.append(k + ": redo is not exact")
        p.undo()
    T.check(not bad, "%d printers: each selected, undone, redone, undone" % (len(keys) - 1), bad[:4])
    c.click("#printer-combo-btn")
    for k in (40, 40, 38):
        p.key("ArrowDown" if k == 40 else "ArrowUp", k)
    c.call("Input.dispatchMouseEvent", type="mouseMoved", x=700, y=500)
    p.key("Enter", 13)
    T.check(p.design()["printer"] == keys[keys.index("trident") + 1]
            and not c.visible("#printer-combo-list"), "the list works by keyboard", p.design()["printer"])
    p.key("ArrowDown", 40)
    p.esc()
    T.check(not c.visible("#printer-combo-list"), "Escape closes the list")
    p.agree("after the keyboard")
    p.printer("trident")

    # every supported file: read, reviewed, cancelled or saved
    here = os.path.join(FIX, "printers")
    for f in sorted(os.listdir(here)):
        p.give_printer_file(os.path.join(here, f))
        c.pump(0.5)
        ok = c.visible("#pm-stage-review")
        errs = c.js("document.querySelectorAll('#pm-report .pm-issue-error').length")
        off = c.js("document.getElementById('pm-save-btn').disabled")
        T.check(not ok or (errs > 0) == off, "%s: Next is off exactly while there are errors" % f,
                (ok, errs, off))
        if ok and not off:
            c.type("#pm-name", "From " + f.split(".")[0])
            p.finish_printer()
            p.agree(f + " saved")
            k = p.design()["printer"]
            path = c.download(lambda: c.click("#printer-export-btn"))
            with open(path) as h:
                out = json.load(h)
            kept = [x["profile"] for x in p.printers() if x["key"] == k][0]
            T.check(out["profile"] == kept and os.path.basename(path) == k + ".json",
                    "%s: Export gives what was saved" % f)
        else:
            c.click("#pm-cancel-btn")
            T.check(p.design()["printer"] != "custom_" + f, "%s: refused or cancelled" % f)
    p.clean("import", expected=("api/printer/parse",))
    n = len(p.printers())
    d = p.design()
    p.reload()
    T.check(p.design()["printer"] == d["printer"] and len(p.printers()) == n and n >= 4,
            "imported printers are back after a reload", n)
    p.agree("after the reload")


def group_printerdialog(env):
    c, p = env.c, Page(env.c, env.base).open()
    hostile = os.path.join(FIX, "printers", "hostile.cfg")
    with part(p, "removed lines"):
        # removed lines stay on record
        p.give_printer_file(hostile)
        said = c.text("#pm-stripped")
        c.type("#pm-name", "Renamed")
        c.pump(0.9)
        T.check(re.match(r"\d+ dangerous", said) and c.text("#pm-stripped") == said,
                "what was taken out of the file is still said after an edit", c.text("#pm-stripped"))
        c.click("#pm-stripped-toggle")
        T.check("SAVE_CONFIG" in c.text("#pm-stripped-list"), "the list opens")
        c.click("#pm-stripped-toggle")
        T.check(not c.visible("#pm-stripped-list"), "and closes")
        c.click("#pm-cancel-btn")

    with part(p, "keep them anyway"):
        # "Keep them anyway": on, off, on, off
        p.give_printer_file(p.file("small.cfg", SMALL_CFG))
        T.check(not c.visible("#pm-stripped"), "a clean file: nothing about removed lines")
        good = c.value("#pm-start-gcode")
        c.click("#pm-start-gcode")
        p.key("End", 35, CTRL)
        c.call("Input.insertText", text="\nM502")
        c.click("#pm-name")
        c.pump(0.9)
        T.check(c.visible("#pm-allow-raw") and "M502" not in c.value("#pm-start-gcode"),
                "a typed factory reset is taken out, with a way to keep it", c.value("#pm-start-gcode")[-60:])
        for on in (True, False, True, False):
            try:
                c.click("#pm-allow-raw")
            except UiError as e:
                T.check(False, "Keep them anyway: %s" % ("on" if on else "off"), e)
                break
            c.pump(0.9)
            T.check(("M502" in c.value("#pm-start-gcode")) == on
                    and c.js("document.getElementById('pm-allow-raw').checked") == on,
                    "Keep them anyway: %s" % ("on" if on else "off"), c.value("#pm-start-gcode")[-60:])
        T.check(c.value("#pm-start-gcode").strip() == good.strip(), "...and off is the text as it was")

        # Next and Back, twice; then a rejected value never costs what was typed
        for _ in range(2):
            c.click("#pm-save-btn")
            T.check(c.visible("#pm-stage-clearance") and c.text("#pm-save-btn") == "Save printer", "Next")
            c.click("#pm-back-btn")
            T.check(c.visible("#pm-stage-review") and c.text("#pm-save-btn") == "Next", "Back")
        c.click("#pm-cancel-btn")

    with part(p, "late answers"):
        # an answer that comes late
        px = env.proxy
        px.slow = {"/api/printer/parse": 0.8}
        c.click("#printer-add-btn")
        c.files("#pm-file", hostile)
        c.pump(0.2)
        p.esc()
        c.click("#printer-add-btn")
        T.check(not c.visible("#pm-drop-status"), "a new dialog does not show the old file's progress")
        c.pump(1.2)
        T.check(c.visible("#pm-stage-drop") and not c.visible("#pm-stage-review"),
                "a cancelled file does not open itself later")
        p.esc()
        px.slow = {"/api/printer?key": 0.8}
        c.click("#printer-edit-btn")
        c.pump(0.2)
        p.esc()
        c.click("#printer-add-btn")
        c.pump(1.6)
        T.check(c.text("#pm-modal-title") == "Add custom printer" and c.visible("#pm-stage-drop"),
                "Add does not turn into the Edit that was closed", c.text("#pm-modal-title"))
        p.esc()
        px.slow = {}
    with part(p, "late check"):
        # a check of the older text lands while the next field was just filled in
        p.edit_printer()
        c.pump(0.6)
        px.slow = {"/api/printer/validate": 0.9}
        n = len(px.seen)
        c.type("[data-field=max_velocity]", 111)
        end = time.time() + 5
        while time.time() < end and not any("validate" in s for s in px.seen[n:]):
            c.pump(0.02)
        c.pump(0.55)
        # one round trip each, so that both edits and the late answer fit in 350 ms
        x, y = c.point("[data-field=max_accel]")
        for kind in ("mousePressed", "mouseReleased"):
            c.mouse(kind, x, y, clicks=2)
        c.js("document.activeElement.select()")
        c.call("Input.insertText", text="2222")
        c.key("Tab", 9)
        c.pump(2.6)
        px.slow = {}
        T.check(c.value("[data-field=max_velocity]") == "111" and c.value("[data-field=max_accel]") == "2222",
                "a late check does not undo the next field",
                [c.value("[data-field=%s]" % f) for f in ("max_velocity", "max_accel")])
    with part(p, "add after edit"):
        c.type("[data-field=max_velocity]", 50)
        c.pump(0.4)
        p.esc()
        c.click("#printer-add-btn")
        c.pump(0.5)
        T.check(c.js("document.getElementById('pm-save-btn').disabled"),
                "Add with no file yet has no Next")
        p.esc()

    with part(p, "edit and delete"):
        # copy, edit, delete: the printer in the dialog, whatever is behind it
        p.printer("bambu_a1")
        k = p.add_printer("Mine")
        p.edit_printer()
        T.check(c.text("#pm-modal-title") == "Edit printer" and c.visible("#printer-delete-btn"),
                "a custom printer can be edited and deleted")
        c.click("#pm-modal-title")
        p.undo()
        T.check(p.design()["printer"] == k, "Ctrl+Z behind the dialog changes nothing", p.design()["printer"])
        if p.design()["printer"] != k:
            p.redo()                            # so that the checks below still mean something
        c.click("#printer-delete-btn")
        T.check(c.text("#printer-delete-btn") == "Confirm?" and len(p.printers()) == 1, "Delete asks first")
        c.pump(3.2)
        T.check(c.text("#printer-delete-btn") == "Delete", "...and forgets the question after 3 s")
        c.click("#printer-delete-btn")
        c.click("#printer-delete-btn")
        c.wait("document.getElementById('printer-modal').style.display === 'none'", 5, "the delete")
        c.pump(0.3)
        T.check(not p.printers() and p.design()["printer"] == "trident" and "Mine" not in p.raw("printer-combo-list"),
                "deleted: from the list, from this browser, and another printer is selected")
        p.agree("after the delete")
        p.undo()
        T.check(p.design()["printer"] in ("trident", "bambu_a1"),
                "Undo does not bring back a printer that no longer exists", p.design()["printer"])
        p.agree("Undo after the delete")
        said = p.generate()
        T.check("unknown printer" not in said, "...and Generate still works", said)

    with part(p, "a full list"):
        # a full list says so
        p.to_design()
        k = p.add_printer("Mine")
        c.js("""(function(){ var a = JSON.parse(localStorage.trident_printers), q = a[0]; a = [];
          for(var i = 0; i < 32; i++) a.push({key: 'custom_p' + i, meta: {},
            profile: Object.assign({}, q.profile, {name: 'P' + i})});
          localStorage.trident_printers = JSON.stringify(a); })()""")
        env.restart()
        p.reload()
        c.dialogs = []
        p.give_printer_file(p.file("small.cfg", SMALL_CFG))
        c.type("#pm-name", "One too many")
        c.pump(0.6)
        c.click("#pm-save-btn")
        c.type("#pm-clearance-input", 0.4)
        c.click("#pm-save-btn")
        c.pump(1.2)
        T.check("maximum" in c.text("#pm-report") and c.visible("#pm-stage-review"),
                "a refused save says why, and keeps saying it", c.text("#pm-report")[:120])
        c.click("#pm-cancel-btn")
    p.clean("printer dialog", expected=("api/printer/save", "api/printer/parse"))


def group_restart(env):
    """The server forgets custom printers when it restarts; the page does not."""
    c, p = env.c, Page(env.c, env.base).open()
    p.size(radius=25, height=12)
    k = p.add_printer("Shop One")
    T.check("unknown" not in p.generate(), "a custom printer generates")
    p.to_design()
    env.restart()
    said = p.generate()
    T.check("unknown printer" not in said and not c.visible("#ux-progress"), "server restarted: Generate still works", said)
    body = c.posted("/api/generate_stream")
    T.check(body["printer"] == k, "...for the same printer", body["printer"])
    p.to_design()
    env.restart()
    c.click("#printer-edit-btn")
    c.pump(1)
    T.check(c.visible("#pm-stage-review") and not c.dialogs, "...Edit opens", c.dialogs)
    if c.visible("#printer-modal"):
        c.click("#pm-cancel-btn")
    c.dialogs = []
    env.restart()
    try:
        path = c.download(lambda: c.click("#printer-export-btn"), 5)
        T.check(os.path.basename(path) == k + ".json", "...Export works")
    except UiError as e:
        T.check(False, "...Export works", (e, c.dialogs))
    c.dialogs = []
    env.restart()
    p.add_printer("Shop One", SMALL_CFG.replace("180", "150"))
    names = [(x["key"], x["profile"]["name"]) for x in p.printers()]
    T.check(len(names) == 2 and len(set(names)) == 2 and names[0][0] == k,
            "...another printer of the same name does not replace the first", names)
    with part(p, "STL"):
        # the shape as an STL
        env.restart()
        p.step("generate")
        path = c.download(lambda: c.click("#export-stl-btn"), 30)
        T.check(os.path.getsize(path) > 1000, "...Export STL works")
        p.to_design()
    with part(p, "delete"):
        # deleting
        env.restart()
        p.edit_printer()
        c.click("#printer-delete-btn")
        c.click("#printer-delete-btn")
        c.pump(1)
        T.check(len(p.printers()) == 1 and not c.dialogs, "...Delete works", c.dialogs)

    with part(p, "imported STL"):
        # an STL, too
        p.step("model")
        p.load(os.path.join(FIX, "meshes", "hex_mount.stl"),
               "document.getElementById('mesh-info').offsetHeight > 0")
        p.step("model")
        c.click("#mesh-mode-texture")
        env.restart()
        p.step("generate")
        try:
            path = c.download(lambda: c.click("#export-stl-btn"), 30)
            T.check(os.path.getsize(path) > 1000, "server restarted: an imported STL is exported")
        except UiError as e:
            T.check(False, "server restarted: an imported STL is exported", (e, p.raw("gen-status")))
    p.clean("server restarted", expected=("400 (Bad Request)", "404 (Not Found)"))


# ---- 4. filaments -----------------------------------------------------------------------
def group_filament(env):
    c, p = env.c, Page(env.c, env.base).open()
    p.size(radius=25, height=12)
    first = p.design()
    for k in ("petg", "abs", "tpu", "pla", "abs", "pla"):
        p.filament(k)
        p.agree("filament " + k)
        T.check(p.body()["filament"] == k and "nozzle_temp" not in p.body(), k + " is what is sent")
    for _ in range(6):
        p.undo()
    T.check(p.design() == first, "six filaments undone")
    c.click("#filament-combo-btn")
    c.key("ArrowDown", 40)
    c.key("Tab", 9)
    T.check(not c.visible("#filament-combo-list") and p.design() == first, "Tab closes the list")
    c.click("#filament-combo-btn")
    c.key("ArrowDown", 40)
    c.key("Enter", 13)
    T.check(p.design()["filament"] == "petg", "the list works by keyboard")
    p.filament("pla")

    with part(p, "overrides"):
        # every override: typed, over the limit, emptied, reset
        lim = {"d-nozzletemp": ("nozzle_temp", 215, 210), "d-bedtemp": ("bed_temp", 0, 60),
               "d-retract-length": ("retraction_length", 0, 1), "d-zhop": ("travel_clearance", 0, 5),
               "d-retract-speed": ("retraction_speed", 33, 60), "d-unretract-speed": ("unretract_speed", 22, 40)}
        c.click("#filament-edit-btn")
        for id_, (field, value, default) in lim.items():
            c.type("#" + id_, value)
            T.check(p.design()[field] == value and p.body()[field] == value, "%s = %g is sent" % (field, value))
            p.agree(field)
            c.type("#" + id_, 9999)
            hi = float(c.js("document.getElementById('%s').max" % id_))
            T.check(p.design()[field] == hi and float(c.value("#" + id_)) == hi,
                    "%s: too much becomes the limit, on screen too" % field, c.value("#" + id_))
            c.click("#" + id_)
            c.js("document.activeElement.select()")
            c.call("Input.dispatchKeyEvent", type="keyDown", key="Delete", code="Delete",
                   windowsVirtualKeyCode=46)
            c.key("Tab", 9)
            T.check(p.design()[field] is None and c.value("#" + id_) == str(default),
                    "%s: emptied means the filament's own, and shows it" % field, c.value("#" + id_))
            c.type("#" + id_, value)
            c.click("#%s ~ .fm-reset-btn" % id_)
            T.check(p.design()[field] is None and field not in p.body(), field + ": reset")
        for id_, field, hi in (("d-wipe-distance", "wipe_distance", 20), ("d-fan-off-layers", "fan_off_layers", 50)):
            if not c.js("document.getElementById('d-wipe-enable').checked"):
                c.click("#d-wipe-enable")
            c.type("#" + id_, 99)
            T.check(p.design()[field] == hi and c.value("#" + id_) == str(hi),
                    field + ": the limit is on screen", c.value("#" + id_))
            c.type("#" + id_, 0)
        for box, field in (("d-wipe-enable", "wipe_enabled"), ("d-base-fan-curve", "base_fan_curve_enabled"),
                           ("d-base-fan-always-on", "base_fan_always_on")):
            a = p.design()[field]
            for want in (not a, a, not a, a):
                c.click("#" + box)
                if p.design()[field] != want:
                    T.check(False, field + " on and off", want)
            T.check(p.design()[field] == a, field + ": on, off, on, off")
        for id_, field in (("d-fan-min", "fan_overhang_min"), ("d-fan-max", "fan_overhang_max"),
                           ("d-overhang-k", "overhang_flow_k"), ("d-wipe-before", "retract_before_wipe")):
            before, box = p.design(), c.js("""(function(e){ e.scrollIntoView({block:'center'});
                var r = e.getBoundingClientRect(); return [r.left, r.top + r.height / 2, r.width]; })
                (document.getElementById('%s'))""" % id_)
            at = 0.98 if before[field] == 0 else 0.02
            for a, b in ((1 - at, at), (at, 1 - at), (1 - at, at)):
                c.drag(box[0] + box[2] * a, box[1], box[0] + box[2] * b, box[1])
            T.check(p.design()[field] != before[field], field + ": dragged to the other end", p.design()[field])
            for _ in range(3):                      # with the slider still in hand
                p.undo()
            T.check(p.design() == before, field + ": and undone")

    with part(p, "undo in the dialog"):
        # Undo while the dialog is open: its fields follow
        c.type("#d-nozzletemp", 219)
        c.click("#fm-modal-title")
        p.undo()
        T.check(p.design()["nozzle_temp"] is None, "Undo works with the dialog open")
        p.agree("Undo with the dialog open")

    with part(p, "own filaments"):
        # own filaments: names that look alike stay apart
        p.esc()
        for name in ("***", "###", "My PLA", "my-pla"):
            c.click("#filament-add-btn")
            c.type("#fm-custom-name", name)
            c.click("#fm-save-custom-btn")
            c.click("#fm-modal-done")
            p.agree("saved " + name)
        T.check([x["label"] for x in p.filaments()] == ["***", "###", "My PLA", "my-pla"],
                "four names, four filaments", [x["label"] for x in p.filaments()])
    with part(p, "saved again"):
        # saved again under its own name: changed, not doubled; the old G-code is outdated
        p.filament("custom_my_pla")
        p.generate()
        p.to_design()
        T.check(not c.visible("#stale-badge"), "fresh G-code is not outdated")
        c.click("#filament-edit-btn")
        c.type("#d-nozzletemp", 199)
        c.click("#fm-save-custom-btn")
        c.click("#fm-modal-done")
        T.check(len(p.filaments()) == 4 and p.body()["nozzle_temp"] == 199, "saved again under its own name")
        T.check(c.visible("#stale-badge") and c.js("document.getElementById('footer-generate').textContent")
                == "Generate again", "the G-code of the filament before that is outdated")

    with part(p, "delete"):
        # delete, with a value typed on top
        c.click("#filament-edit-btn")
        c.type("#d-nozzletemp", 223)
        c.click("#fm-delete-custom-btn")
        T.check(len(p.filaments()) == 4, "Delete asks first")
        c.click("#fm-delete-custom-btn")
        T.check(len(p.filaments()) == 3 and p.design()["filament"] == "pla"
                and p.design()["nozzle_temp"] is None, "deleted: back to PLA and its own temperature")
        T.check(p.focus() not in ("BODY", "fm-delete-custom-btn"), "the keyboard is still in the dialog", p.focus())
        p.agree("after the delete")
        p.reload()
        T.check(p.design()["nozzle_temp"] is None, "...also after a reload", p.design()["nozzle_temp"])
        p.agree("after the reload")
        p.filament("custom_filament")
        d = p.design()
        c.click("#filament-edit-btn")
        c.click("#fm-delete-custom-btn")
        c.click("#fm-delete-custom-btn")
        p.esc()
        p.undo()
        T.check(p.design() == d and c.visible("#filament-notice"),
                "Undo after a delete names the missing filament", p.raw("filament-notice"))
        T.check("not saved in this browser" in p.generate(), "...and nothing is generated with another one")
        p.filament("pla")
        T.check(not c.visible("#filament-notice"), "choosing one settles it")

    with part(p, "hot and cold"):
        # a hot material on a cold printer must not leave its limit behind
        p.filament("abs")
        k = p.add_printer("Cold")
        T.check(p.design()["nozzle_temp"] is None and p.design()["bed_temp"] is None,
                "the printer's temperature limit is not taken for a wish",
                (p.design()["nozzle_temp"], p.design()["bed_temp"]))
        p.generate()
        g = Gcode(c.js("(function(){ var t; return fetch('/api/generate', {method:'POST', headers:"
                       "{'Content-Type':'application/json','X-Trident-Session':localStorage.trident_session},"
                       "body: JSON.stringify(window.__designSnapshot())}).then(function(r){ return r.json(); })"
                       ".then(function(j){ return j.gcode; }); })()"))
        start = " ".join(x[3] for x in g.cmds if "PRINT_START" in x[3])
        T.check("EXTRUDER=240" in start and "BED=75" in start, "...the file still keeps it", start)
        p.printer("trident")
        p.filament("pla")
        T.check("nozzle_temp" not in p.body() and "bed_temp" not in p.body(),
                "PLA on the next printer is not heated like ABS",
                (p.body().get("nozzle_temp"), p.body().get("bed_temp")))
        T.check(k != "trident", "the cold printer was a printer of its own")
    p.clean("filaments")


# ---- 5. files ---------------------------------------------------------------------------
def group_files(env):
    c, p = env.c, Page(env.c, env.base).open()
    p.size(radius=40, height=22)
    p.printer("bambu_a1")
    p.filament("petg")
    saved = p.design()
    p.step("generate")
    path = c.download(lambda: c.click("#save-design"))
    with open(path) as f:
        env_ = json.load(f)
    T.check(env_["design"] == saved and path.endswith("circle_22mm.trident"), "Save design: all of it",
            os.path.basename(path))
    a = p.file("mine.trident", json.dumps(env_))
    p.printer("trident")
    p.filament("pla")
    p.size(radius=30)
    before = p.design()
    p.load(a, "document.getElementById('d-radius').value === '40'")
    T.check(p.design() == saved, "opened again: the same design",
            [k for k in saved if saved[k] != p.design()[k]])
    p.agree("opened")
    c.click(".uxc-toast-act")
    T.check(p.design() == before, "Undo in the message closes it again")
    p.redo()
    T.check(p.design() == saved, "Redo opens it again")
    p.undo()
    p.load(a, "document.getElementById('d-radius').value === '40'")
    p.size(height=33)
    c.click(".uxc-toast-act")
    T.check(p.design()["height"] == 33 and p.design()["radius"] == 40,
            "Undo in the message never takes back something else", (p.design()["radius"], p.design()["height"]))
    p.size(height=22)
    c.pump(5.5)
    for x in range(3):
        if c.visible(".uxc-x"):
            c.click(".uxc-x")
    p.load(a, "document.querySelectorAll('.uxc-toast').length > 0")
    T.check(not c.visible(".uxc-toast-act"), "opening what is already there offers no Undo", p.toasts())

    d = p.design()
    for name, data in (("a.trident", "{"), ("b.trident", "[]"), ("c.json", '{"height": 1e999}'),
                       ("d.trident", '{"format":"trident-design","design":7}'), ("e.json", "")):
        c.files("#load-design-file", p.file(name, data))
        c.pump(0.3)
        T.check(len(c.dialogs) == 1 and p.design() == d, "bad file %s: said, nothing changed" % data[:20],
                c.dialogs)
        c.dialogs = []
    p.load(p.file("odd.json", json.dumps({"radius": 9999, "height": "tall", "printer": "custom_x",
                                          "nozzle_temp": 900})),
           "document.getElementById('d-radius').value !== '40'")
    T.check(c.visible("#design-notice") and "custom_x" in p.raw("design-notice"),
            "odd values are said", p.raw("design-notice"))
    p.agree("odd values")
    p.undo()
    T.check(p.design() == d, "and undone")

    # the edit history opens, is read, closes three ways
    for how in ("#eh-modal-close", "#eh-modal-done", "Escape"):
        c.click("#history-btn")
        T.check("odd.json" in c.text("#eh-list"), "the history lists what was done")
        p.esc() if how == "Escape" else c.click(how)
        T.check(not c.visible("#history-modal"), "history closed with " + how)

    # STL: named after the design it is of
    p.size(radius=25, height=12)
    p.generate()
    p.step("generate")
    same = os.path.basename(c.download(lambda: c.click("#export-stl-btn"), 60))
    p.step("model")
    c.choose("#d-shape", "star")
    p.step("generate")
    path = c.download(lambda: c.click("#export-stl-btn"), 60)
    T.check("circle" in same and "star" in os.path.basename(path),
            "an STL has the name of its own design", (same, os.path.basename(path)))
    with open(path, "rb") as f:
        stl = Stl(f.read())
    T.check(stl.tris and not stl.open_edges() and abs(stl.hi[2] - stl.lo[2] - 12) < 1.5,
            "and is that design, watertight", (stl.lo, stl.hi))
    c.pump(0.2)
    T.check(not c.js("document.getElementById('export-stl-btn').disabled"), "Export STL can be pressed again")
    env.proxy.down = True
    c.click("#export-stl-btn")
    c.pump(0.5)
    T.check("server could not be reached" in p.raw("gen-status")
            and not c.js("document.getElementById('export-stl-btn').disabled"),
            "STL with the server down: said in plain words", p.raw("gen-status"))
    env.proxy.down = False
    p.clean("files", expected=("ERR_",))


# ---- 6. generate --------------------------------------------------------------------------
GCODE = "G28\nG90\nM83\n" + "".join("G1 X%d Y%d Z0.3 E0.5 F1200\n" % (50 + i % 20, 50 + i // 2)
                                    for i in range(200))


def group_generate(env):
    c, px, p = env.c, env.proxy, Page(env.c, env.base).open()
    p.size(radius=25, height=12)
    # from every step, three ways
    for step in ("model", "texture", "print", "generate"):
        for how in ("footer", "keys"):
            p.step(step)
            if how == "footer" and step == "generate":
                how = "button"                  # it makes way for the big one there
            c.reset_logs()
            said = p.generate(how)
            n = sum(q["url"].endswith("generate_stream") for q in c.requests.values())
            T.check(n == 1 and said.startswith("safe") and c.text("#ux-result-title") == "Your G-code is ready",
                    "Generate from %s by %s" % (step, how), (n, said))
            p.to_design()
    body = p.body()
    p.to_viewer()
    path = c.download(lambda: c.click("#dl-btn"))
    s, j = http_json(env.srv.base + "/api/generate", body)
    with open(path, encoding="utf-8", newline="") as f:
        T.check(f.read() == j["gcode"], "Download is the file of this design")
    T.check(c.visible("#ux-preprint"), "Before you print opens after the download")
    for want in (False, True):
        c.click("#ux-preprint-btn")
        T.check(c.visible("#ux-preprint") == want, "Before you print: %s" % ("open" if want else "closed"))
    c.click("#ux-preprint-auto")
    c.click("#ux-preprint-btn")
    c.download(lambda: c.click("#dl-btn"))
    c.pump(0.1)
    T.check(not c.visible("#ux-preprint"), "...and stays closed when that was asked")
    c.click("#ux-preprint-btn")
    c.click("#ux-preprint-auto")
    c.click("#ux-change-design")

    # outdated and back
    p.size(radius=26)
    T.check(c.visible("#stale-badge") and p.toasts(), "an edit makes it outdated, and says so")
    p.agree("outdated")
    p.undo()
    T.check(not c.visible("#stale-badge"), "Undo makes it current again")
    p.redo()
    T.check(c.visible("#stale-badge"), "Redo outdated again")
    c.click(".uxc-toast-act")
    p.settled()
    T.check(not c.visible("#stale-badge") and c.posted("/api/generate_stream")["radius"] == 26,
            "Generate again in the message does that")
    p.to_design()

    # a custom printer changed under the same name
    k = p.add_printer("Mine")
    p.generate()
    p.to_design()
    p.edit_printer()
    c.type("[data-field=max_z_velocity]", 2)
    p.finish_printer()
    T.check(p.design()["printer"] == k and c.visible("#stale-badge"),
            "after an edit of the printer the G-code is outdated")
    p.printer("trident")

    # stopping: early, late, three times, and what is left
    p.size(radius=25, height=12)
    p.generate()
    name = c.text(".uxc-result-file")
    p.to_design()
    px.slow = {"/api/generate_stream": 2}
    for i in range(3):
        p.foot()
        c.pump(0.15 * i)
        T.check(p.raw("footer-generate").startswith("Generating"), "busy is said")
        c.click("#ux-stop")
        c.pump(0.15)
        T.check(p.raw("gen-status").startswith("Stopped") and not c.visible("#ux-progress")
                and p.raw("footer-generate") == "Generate", "Stop %d" % (i + 1), p.raw("gen-status"))
    px.slow = {}
    p.to_viewer()
    T.check(c.visible("#dl-btn") and c.text(".uxc-result-file") == name, "the file from before is still there")
    c.files("#file", p.file("other.gcode", GCODE))
    c.wait("document.querySelector('.uxc-result-file').textContent === 'other.gcode'", 10, "the opened file")
    p.to_design()
    px.slow = {"/api/generate_stream": 2}
    p.foot()
    c.pump(0.2)
    c.click("#ux-stop")
    px.slow = {}
    p.to_viewer()
    T.check(c.text(".uxc-result-file") == "other.gcode" and not c.visible("#dl-btn"),
            "Stop does not put a Download of another file under the opened one", c.text("#ux-result"))
    c.click(".uxc-actions button:nth-child(2)")
    c.wait("document.querySelector('.uxc-result-file').textContent !== 'other.gcode'", 10, "the way back")
    T.check(c.visible("#dl-btn"), "Back to the generated file, with its Download")
    p.to_design()

    # editing while it works: the result belongs to the click
    px.slow = {"/api/generate_stream": 1}
    p.foot()
    p.size(radius=27)
    p.settled()
    px.slow = {}
    T.check(c.posted("/api/generate_stream")["radius"] == 25, "the request is that of the click")
    p.to_design()
    T.check(c.visible("#stale-badge"), "an edit during Generate leaves the result outdated")
    p.foot()
    c.reload("!!window.__zoneDebug")
    p.ready()
    c.click("#sr-continue")
    T.check(p.raw("footer-generate") == "Generate" and p.design()["radius"] == 27,
            "a reload in the middle: ready again, design kept")
    p.agree("after a reload in the middle")
    p.clean("generate", expected=("ERR_",))


def group_warnings(env):
    c, px, p = env.c, env.proxy, Page(env.c, env.base).open()
    # a design that warns, read, then an error: nothing old may stand under it
    c.click("#ux-browse")
    c.click("#ux-gallery .uxs-card[data-preset='5']")
    p.size(height=20)
    p.generate("keys")
    p.step("generate")
    rows = c.js("document.querySelectorAll('#gen-issues .gen-issue').length")
    T.check(rows >= 1 and c.text("#gen-report"), "warnings are listed on the Generate step", rows)
    for i in range(c.js("document.querySelectorAll('#gen-issues .gen-issue-jump').length")):
        p.step("generate")
        c.click("#gen-issues .gen-issue:nth-child(%d) .gen-issue-jump"
                % (1 + c.js("[].indexOf.call(document.querySelectorAll('#gen-issues .gen-issue'),"
                            "document.querySelectorAll('#gen-issues .gen-issue-jump')[%d].closest('.gen-issue'))" % i)))
        c.pump(0.4)
        T.check(not c.visible("#step-generate") or c.visible(".pm-modal-card, #zone-modal"),
                "Show setting %d goes there" % (i + 1))
        p.esc()
    p.size(radius=80)
    said = p.generate("footer")
    T.check("safe print area" in said and c.visible("#step-generate"),
            "too wide: refused, and the reason is on screen", said)
    T.check(not c.visible("#gen-issues") and not c.visible("#gen-report"),
            "the warnings of the file before are not shown under the refusal",
            c.text("#gen-issues")[:100])
    p.to_viewer()
    T.check(not c.visible("#dl-btn") and not c.visible("#ux-result"), "and there is nothing to download")
    p.to_design()
    p.size(radius=25)

    # the server is away, then back
    px.down = True
    said = p.generate("footer")
    T.check("could not be reached" in said and c.visible("#ux-progress"), "server away: said", said)
    c.click("#ux-progress .uxc-prog-foot button:last-child")
    T.check(not c.visible("#ux-progress"), "the message can be closed")
    px.down = False
    said = p.generate()
    T.check("could not" not in said and "warning" in said, "server back: works", said)

    # DANGER: stays in Design with the risk on screen, both times
    orig = """(function(){ var f = window.fetch; window.fetch = function(u, o){
      if(String(u).indexOf('generate_stream') < 0) return f.apply(this, arguments);
      return f.apply(this, arguments).then(function(r){ return r.text(); }).then(function(t){
        var a = t.trim().split('\\n'), j = JSON.parse(a.pop());
        j.result.issues.unshift('Probe may hit the wall.');
        j.result.issues_detail = [{text: 'Probe may hit the wall.', severity: 'danger', control: null}]
          .concat(j.result.issues_detail || []);
        return new Response(a.concat(JSON.stringify(j)).join('\\n') + '\\n', {status: 200}); }); }; })()"""
    p.to_design()
    c.js(orig)                 # no shipped design has a risk: the server's answer gets one
    for how in ("footer", "keys"):
        p.step("texture")
        p.generate(how)
        T.check(c.visible("#step-generate") and "RISK" in c.text("#gen-issues .gen-issue")
                and "Probe" in c.text("#gen-issues .gen-issue"), "a risk: shown first, in Design (%s)" % how)
        p.to_viewer()
        T.check("1 risk" in c.text("#ux-result-title") and "RISK" in c.text("#ux-result-issues")
                and not c.js("document.getElementById('dl-btn').classList.contains('btn-primary')"),
                "...and on the result card")
        c.click("#ux-change-design")
    p.clean("warnings", expected=("ERR_",))

    # a server without OrcaSlicer: an STL must not end up on the choice it cannot do
    env.restart(run="import serve; serve.orca_binary_path = lambda *a, **k: None; raise SystemExit(serve.main())")
    p.open()
    c.wait("document.getElementById('mesh-mode-planar').disabled", 5, "the page to know")
    T.check(c.js("document.getElementById('undo-btn').disabled"), "no OrcaSlicer: nothing to undo at the start",
            c.js("window.__hist()"))
    p.load(os.path.join(FIX, "meshes", "hex_mount.stl"),
           "document.getElementById('mesh-info').offsetHeight > 0")
    c.pump(0.2)
    T.check(c.js("document.getElementById('mesh-mode-texture').checked") and p.body().get("mode") == "mesh_texture",
            "no OrcaSlicer: a new STL uses the choice that works", p.design()["mesh_base_mode"])
    said = p.generate()
    T.check("OrcaSlicer install" not in said, "...and generates", said)
    env.restart()
    p.clean("no OrcaSlicer", expected=("ERR_",))


# ---- 7. two tabs -------------------------------------------------------------------------
def group_tabs(env):
    c, p = env.c, Page(env.c, env.base).open()
    p.size(radius=25, height=12)
    p.add_printer("Shared")
    q = second_tab(c, env.base)
    t = q.c
    try:
        T.check(t.visible("#session-modal") and q.raw("printer-combo-label") == "Shared",
                "a second tab has the printer and asks about the design")
        t.click("#sr-continue")
        q.agree("second tab")
        t.click("#filament-add-btn")
        t.type("#fm-custom-name", "From two")
        t.click("#fm-save-custom-btn")
        t.click("#fm-modal-done")
        c.call("Page.bringToFront")
        c.click("#filament-add-btn")
        c.type("#fm-custom-name", "From one")
        c.click("#fm-save-custom-btn")
        c.click("#fm-modal-done")
        T.check({x["label"] for x in p.filaments()} == {"From one", "From two"},
                "filaments saved in both tabs are both kept", p.filaments())
        p.agree("first tab")
        # each tab goes on with its own design, whatever the other one keeps
        p.size(radius=29)
        t.call("Page.bringToFront")
        q.size(height=14)
        T.check(q.design()["radius"] == 25 and p.design()["radius"] == 29, "the tabs do not mix designs")
        said = q.generate()
        T.check("unknown" not in said and t.posted("/api/generate_stream")["radius"] == 25,
                "each generates its own", said)
        q.to_design()
        # the printer is deleted in the first tab
        c.call("Page.bringToFront")
        p.edit_printer()
        c.click("#printer-delete-btn")
        c.click("#printer-delete-btn")
        c.pump(0.6)
        t.call("Page.bringToFront")
        said = q.generate()
        T.check("unknown printer" in said and not t.visible("#dl-btn"),
                "a printer deleted elsewhere is refused by name, never replaced", said)
        q.printer("bambu_a1")
        T.check("unknown" not in q.generate(), "choosing another one settles it")
        q.clean("second tab")
        p.clean("first tab")
    finally:
        t.ws.close()
        c.call("Target.closeTarget", targetId=t.target)
        c.call("Page.bringToFront")


# ---- 8. the walk ---------------------------------------------------------------------------
class Broken(Exception):
    pass


class Walk:
    """Every action is (name, argument), so a list of them can be played again."""

    def __init__(self, env):
        self.p = Page(env.c, env.base)
        self.c = env.c

    def begin(self):
        self.p.open()
        self.p.size(radius=25, height=12)
        self.made = self.shown = None         # the design, and what it is made of, at the click
        self.file = None

    def pick(self, r):
        names = [n[3:] for n in dir(self) if n.startswith("do_")]
        few = {"generate": 1, "reload": 1, "stop": 1, "newprinter": 1, "delprinter": 1, "savefile": 1}
        name = r.choice([n for n in names for _ in range(few.get(n, 3))])
        arg = {"printer": lambda: r.choice(["trident", "bambu_a1", "creality_ender3", "bambu_x1c", "first"]),
               "filament": lambda: r.choice(["pla", "petg", "abs", "tpu", "last"]),
               "preset": lambda: r.randrange(8), "size": lambda: (r.choice(["radius", "height"]), r.choice([12, 20, 25, 33])),
               "override": lambda: (r.choice(["d-nozzletemp", "d-bedtemp", "d-retract-length", "d-zhop"]),
                                    r.choice([0, 5, 65, 205, 290, 9999])),
               "resetover": lambda: r.choice(["fm-reset-nozzle", "fm-reset-bed", "fm-reset-retract", "fm-reset-zhop"]),
               "box": lambda: r.choice(["d-wipe-enable", "d-base-fan-curve", "d-base-fan-always-on"]),
               "number": lambda: (r.choice(["d-wipe-distance", "d-fan-off-layers"]), r.choice([0, 3, 70])),
               "undo": lambda: (r.randint(1, 3), r.choice(["key", "button"])),
               "redo": lambda: (r.randint(1, 3), r.choice(["key", "button"])),
               "step": lambda: r.choice(["model", "texture", "print", "generate"]),
               "glance": lambda: r.choice(["#printer-edit-btn", "#printer-add-btn", "#history-btn",
                                           "#ux-help-btn", "#ux-browse", "#filament-edit-btn"]),
               "hover": lambda: (r.randrange(5, 1390), r.randrange(45, 890)),
               "newfilament": lambda: r.choice(["Red", "red!", "Blue"]),
               "generate": lambda: r.choice(["button", "keys"])}.get(name, lambda: None)()
        return name, arg

    # -- actions --
    def do_printer(self, k):
        if k == "first":
            own = self.p.printers()
            k = own[0]["key"] if own else "trident"
        self.p.printer(k)

    def do_filament(self, k):
        if k == "last":
            own = self.p.filaments()
            k = own[-1]["key"] if own else "pla"
        self.p.filament(k)

    def do_preset(self, i):
        self.c.click("#ux-browse")
        self.c.click("#ux-gallery .uxs-card[data-preset='%d']" % i)

    def do_size(self, a):
        self.p.size(**{a[0]: a[1]})

    def _inside(self, f):
        self.c.click("#filament-edit-btn")
        try:
            f()
            self.c.click("#fm-modal-title")
            bad = self.p.disagreement()
            if bad:
                raise Broken("in the filament dialog: %s" % bad)
        finally:
            self.c.click("#fm-modal-done")

    def do_override(self, a):
        self._inside(lambda: self.c.type("#" + a[0], a[1]))

    def do_resetover(self, id_):
        self._inside(lambda: self.c.visible("#" + id_) and self.c.click("#" + id_))

    def do_box(self, id_):
        self._inside(lambda: self.c.click("#" + id_))

    def do_number(self, a):
        self._inside(lambda: self.c.type("#" + a[0], a[1]))

    def do_newfilament(self, name):
        def save():
            self.c.type("#fm-custom-name", name)
            self.c.click("#fm-save-custom-btn")
        self._inside(save)

    def do_delfilament(self, _):
        def drop():
            if self.c.visible("#fm-delete-custom-btn"):
                self.c.click("#fm-delete-custom-btn")
                self.c.click("#fm-delete-custom-btn")
        self._inside(drop)

    def do_newprinter(self, _):
        if len(self.p.printers()) < 3:
            self.p.add_printer("Mine")

    def do_delprinter(self, _):
        if not self.p.design()["printer"].startswith("custom_"):
            return
        self.p.edit_printer()
        self.c.click("#printer-delete-btn")
        self.c.click("#printer-delete-btn")
        self.c.wait("document.getElementById('printer-modal').style.display === 'none'", 10, "the delete")
        self.c.pump(0.4)

    def do_undo(self, a):
        for _ in range(a[0]):
            if a[1] == "key" or not self.c.js("document.getElementById('undo-btn').disabled"):
                self.p.undo(a[1])

    def do_redo(self, a):
        for _ in range(a[0]):
            if a[1] == "key" or not self.c.js("document.getElementById('redo-btn').disabled"):
                self.p.redo(a[1])

    def do_step(self, s):
        self.p.step(s)

    def do_glance(self, sel):
        self.c.click(sel)
        self.c.pump(0.3)
        self.p.esc()

    def do_hover(self, a):
        self.c.mouse("mouseMoved", *a)

    def do_savefile(self, _):
        self.p.step("generate")
        with open(self.c.download(lambda: self.c.click("#save-design")), "rb") as f:
            self.file = f.read()

    def do_openfile(self, _):
        if self.file:
            self.c.files("#load-design-file", self.p.file("walk.trident", self.file))
            self.c.pump(0.4)
            self.p.close_history()

    def do_reload(self, _):
        d = self.p.design()
        self.p.reload()
        now = self.p.design()
        d["loop_per_turn"] = now["loop_per_turn"]    # 0 becomes 1; the server uses the spacing, not this
        if now != d:
            raise Broken("a reload changed the design: %s" % [(k, d[k], now.get(k)) for k in d if d[k] != now.get(k)])
        self.made = None

    def _stuff(self):
        d = self.p.design()
        return json.dumps([d, [x["profile"] for x in self.p.printers() if x["key"] == d["printer"]],
                           [x for x in self.p.filaments() if x["key"] == d["filament"]]], sort_keys=True)

    def do_generate(self, how):
        self.p.step("generate")
        what = self._stuff()
        said = self.p.generate(how)
        if re.match(r"safe|\d+ (risk|warning|note)", said):
            self.made, self.file_ok = what, True
        elif not re.search(r"not saved in this browser|print area|bed|tall|height|thin|speed|loop", said, re.I):
            raise Broken("Generate said: " + said)
        else:
            self.file_ok = False
        self.p.to_viewer()
        if self.c.visible("#dl-btn") != self.file_ok:
            raise Broken("Download visible: %s after: %s" % (not self.file_ok, said))
        self.p.to_design()

    def do_stop(self, _):
        self.p.step("model")
        self.c.click("#footer-generate")
        if self.c.visible("#ux-stop"):
            try:
                self.c.click("#ux-stop")
            except UiError:
                pass                             # it was faster
        self.p.settled()
        self.p.to_design()
        if not self.p.raw("gen-status").startswith("Stopped"):
            self.made = "?"                      # finished before the click

    # -- rules --
    def rules(self):
        self.p.to_design()
        bad = self.p.disagreement()
        if self.c.errors or self.c.dialogs:
            bad += self.c.errors[:2] + self.c.dialogs[:2]
        up = self.c.js("[].filter.call(document.querySelectorAll('[role=dialog]'), function(e){"
                       " return e.getClientRects().length; }).map(function(e){ return e.className; })")
        if up:
            bad.append("a dialog is still open: %s" % up)
        if self.made and self.made != "?":
            want = self.made != self._stuff()
            if self.c.visible("#stale-badge") != want:
                bad.append("outdated is %s, should be %s" % (not want, want))
        lim = self.c.js("(function(){ var n = document.getElementById('d-nozzletemp'),"
                        " b = document.getElementById('d-bedtemp'); return [+n.max, +b.max]; })()")
        d = self.p.design()
        if (d["nozzle_temp"] or 0) > lim[0] or (d["bed_temp"] or 0) > lim[1]:
            bad.append("temperature over the printer's limit")
        if bad:
            raise Broken("; ".join(map(str, bad)))

    def play(self, action, check_undo=False):
        name, arg = action
        before, n0 = self.p.design(), self.c.js("window.__hist().undo")
        try:
            getattr(self, "do_" + name)(arg)
            self.rules()
            # one entry more and nothing deleted: one Undo is exactly the way back
            if check_undo and name in ("printer", "filament", "preset", "size", "override", "resetover",
                                       "box", "number", "openfile"):
                after, n1 = self.p.design(), self.c.js("window.__hist().undo")
                if after != before and (n1 == n0 + 1 or n0 == 50):
                    self.p.undo()
                    if self.p.design() != before:
                        now = self.p.design()
                        raise Broken("Undo is not exact: %s" % [
                            (k, before[k], now[k]) for k in before if before[k] != now[k]])
                    self.p.redo()
                    if self.p.design() != after:
                        raise Broken("Redo is not exact")
                    self.rules()
                elif after != before:
                    raise Broken("%s made %d undo entries" % (name, n1 - n0))
        except UiError as e:
            raise Broken("could not do it: %s" % e)

    def fails(self, actions):
        """The first broken rule while playing `actions` from a fresh page."""
        self.begin()
        for i, a in enumerate(actions):
            try:
                self.play(a, True)
            except Broken as e:
                return i, str(e)
        return None

    def shorten(self, actions, seconds=90):
        """Leaves out ever smaller pieces for as long as something still breaks."""
        end = time.time() + seconds
        size = max(1, len(actions) // 2)
        while time.time() < end:
            i = 0
            while i < len(actions) - 1 and time.time() < end:
                less = actions[:i] + actions[i + size:]
                got = self.fails(less) if less else None
                if got:
                    actions = less[:got[0] + 1]
                else:
                    i += size
            if size == 1:
                break
            size = max(1, size // 2)
        return actions


def group_walk(env):
    r = random.Random(OPT.seed)
    w = Walk(env)
    done, kinds = 0, set()
    end = time.time() + OPT.minutes * 60
    while done < OPT.steps and time.time() < end:
        w.begin()                                # a new visitor every 60 actions
        past = []
        while len(past) < 60 and done < OPT.steps and time.time() < end:
            a = w.pick(r)
            past.append(a)
            done += 1
            kinds.add(a[0])
            try:
                w.play(a, True)
            except Broken as e:
                print("      action %d: %s\n      shortening %d actions ..." % (done, e, len(past)), flush=True)
                short = w.shorten(past)
                T.check(False, "walk, seed %d, action %d" % (OPT.seed, done),
                        "%s\n      shortest: %r\n      which gives: %s" % (e, short, w.fails(short)))
                return
    T.check(done >= min(OPT.steps, 20), "walk, seed %d: %d actions of %d kinds, every rule held"
            % (OPT.seed, done, len(kinds)))


GROUPS = [("start", group_start), ("session", group_session), ("printer", group_printer),
          ("printerdialog", group_printerdialog), ("restart", group_restart),
          ("filament", group_filament), ("files", group_files), ("generate", group_generate),
          ("warnings", group_warnings), ("tabs", group_tabs), ("walk", group_walk)]


class Env:
    def __init__(self):
        self.proxy = Proxy(PROXY, PORT)         # first: it fails if this script already runs
        self.srv = Server(root=OPT.root, port=PORT).start()
        self.base = self.proxy.base
        self.c = Chrome(headed=OPT.headed)

    def restart(self, run=None):
        self.srv.stop()
        self.srv = Server(root=OPT.root, port=PORT, run=run).start()

    def close(self):
        for f in (self.c.close, self.srv.stop, self.proxy.close):
            f()


def main():
    global OPT
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", action="append", choices=[g for g, _ in GROUPS])
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--steps", type=int, default=60, help="actions in the walk")
    ap.add_argument("--minutes", type=float, default=30, help="the walk stops after this")
    ap.add_argument("--root", default=ROOT, help="serve this copy of the repository")
    ap.add_argument("--headed", action="store_true")
    OPT = ap.parse_args()
    began = time.time()
    if not find_chrome():
        T.skip("machine, files, generate", "Chrome not found")
        return T.summary(0) if T.failed else 0
    env = Env()
    try:
        for name, fn in GROUPS:
            if OPT.only and name not in OPT.only:
                continue
            T.group = name
            t = time.time()
            env.proxy.slow, env.proxy.down = {}, False
            try:
                fn(env)
            except (UiError, OSError, RuntimeError, KeyError, TypeError, ValueError, IndexError) as e:
                tb = e.__traceback__
                while tb.tb_next and tb.tb_next.tb_frame.f_code.co_filename == main.__code__.co_filename:
                    tb = tb.tb_next
                T.check(False, "the group runs to its end", "%s: %s (line %d)"
                        % (type(e).__name__, e, tb.tb_lineno))
                env.restart()
            print("      %s: %.0f s" % (name, time.time() - t), flush=True)
    finally:
        env.close()
    return T.summary(time.time() - began)


if __name__ == "__main__":
    raise SystemExit(main())
