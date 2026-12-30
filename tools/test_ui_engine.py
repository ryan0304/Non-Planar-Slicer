"""The engine, judged by its G-code (area "engine", no browser).

Sends random but valid design requests to a real server, reads every file it
answers with an independent reader (web_harness.Gcode, which shares nothing
with trident_gcode) and checks what must hold for ANY design: the machine's
limits, heat before motion, relative E, plastic only where it belongs, nothing
driven into printed plastic, and warnings / statistics that say what the file
really does. A second generator sends broken requests: those must be refused
in plain words, quickly, never with a traceback.

    python tools/test_ui_engine.py                    everything
    python tools/test_ui_engine.py --only fuzz --n 400 --seed 7
    python tools/test_ui_engine.py --body request.json   judge one request

A failing random request is reduced to the fields that matter and printed with
its seed. Needs no Chrome. Solid (OrcaSlicer) bases are skipped without one.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
import socket
import struct
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from web_harness import ROOT, Checks, Gcode, HeightMap, Server, http, http_json  # noqa: E402

T = Checks()
OPT = None
FIL_AREA = math.pi * 1.75 ** 2 / 4
SESSION = "enginetest0001"
PORTS = range(8840, 8850)

# What each machine may be asked to do, written down here on purpose: a limit
# that moves in trident_gcode/profile.py must be moved here by hand as well.
# printable area, z max, z speed, xy speed, wave height, nozzle C, bed C
LIMITS = {
    "trident": ((30, 30, 208, 185), 160, 25, 400, 0.95, 300, 120),
    "bambu_a1": ((5, 5, 251, 251), 256, 30, 500, 4.0, 300, 100),
    "bambu_a1_mini": ((5, 5, 175, 175), 180, 30, 500, 4.0, 300, 100),
    "bambu_p1s": ((5, 5, 251, 251), 256, 30, 500, 4.0, 300, 110),
    "bambu_p2s": ((5, 5, 251, 251), 256, 30, 500, 4.0, 300, 110),
    "bambu_x1c": ((5, 5, 251, 251), 256, 30, 500, 4.0, 300, 110),
    "creality_ender3": ((5, 5, 215, 215), 250, 5, 200, 1.0, 260, 100),
    "creality_ender3_v2": ((5, 5, 215, 215), 250, 5, 200, 1.0, 260, 100),
    "creality_ender3_s1": ((5, 5, 215, 215), 270, 5, 200, 1.0, 300, 110),
    "creality_ender3_v3_se": ((5, 5, 215, 215), 250, 10, 250, 1.0, 260, 100),
    "creality_ender3_v3_ke": ((5, 5, 215, 215), 240, 10, 500, 1.0, 300, 100),
    "creality_ender5_plus": ((5, 5, 345, 345), 400, 5, 200, 1.0, 260, 110),
    "creality_cr10": ((5, 5, 295, 295), 400, 5, 200, 1.0, 260, 100),
    "creality_k1": ((5, 5, 215, 215), 250, 15, 500, 1.0, 300, 100),
    "creality_k1_max": ((5, 5, 295, 295), 300, 15, 500, 1.0, 300, 100),
}
# nozzle C, bed C, flow ratio, melt limit mm3/s, retraction mm
FILAMENTS = {"PLA": (210, 60, 1.0, 15, 1.0), "PETG": (240, 70, 0.95, 12, 1.2),
             "ABS": (255, 100, 0.95, 18, 0.8), "TPU": (230, 50, 1.05, 4, 0.0),
             None: (210, 60, 1.0, None, 0.6)}


def machine(key, info):
    """Limits of a printer: the table above, or the import's own profile."""
    if key in LIMITS:
        area, z, zv, v, amp, noz, bed = LIMITS[key]
        cx, cy = info["bed"][0] / 2.0, info["bed"][1] / 2.0
        return dict(area=area, z=z, zv=zv, v=v, amp=amp, noz=noz, bed=bed, cx=cx, cy=cy,
                    size=info["bed"], probe=key == "trident")
    p = info
    return dict(area=(p["print_min_x"], p["print_min_y"], p["print_max_x"], p["print_max_y"]),
                z=p["z_max"], zv=p["max_z_velocity"], v=p["max_velocity"], amp=p["z_amp_max"],
                noz=p["max_nozzle_temp"], bed=p["max_bed_temp"], cx=p["bed_size_x"] / 2.0,
                cy=p["bed_size_y"] / 2.0, size=(p["bed_size_x"], p["bed_size_y"]),
                probe=p["has_probe"], own_start=True)


# Open bugs that change G-code or warnings, so they wait for a decision. The
# random runs step around exactly these; group "known" shows each one by itself
# and turns from SKIP to PASS when it is fixed (then drop the flag here).
KNOWN_STL_BASE = True      # STL wall: the base ignores ovality and the cage
KNOWN_DILUTED = True       # the mid-air warning counts the base's moves too


# ---- the judge ---------------------------------------------------------------
OURS = ("skirt", "move to", "solid base", "flat priming", "wall spiral", "anchor cuff",
        "loop fabric", "row ", "closing rim", "loop", "conformal", "surface", "shell")


def num(body, key, default):
    v = body.get(key)
    return default if v is None or v == "" else float(v)


def stitch_depth(moves, cell=0.1, age=3.0):
    """(depth, line): how far the nozzle goes below plastic laid at least `age`
    mm of path earlier. A stitch comes down steeply beside the strand it is
    still drawing, which a coarse map takes for a collision."""
    top, waiting, first, path, worst = {}, [], 0, 0.0, (0.0, 0)
    for m in moves:
        size = math.hypot(m.xy, m.z - m.z0)
        n = max(1, int(size / cell))
        for i in range(1, n + 1):
            path += size / n
            x, y, z = (a + (b - a) * i / n for a, b in ((m.x0, m.x), (m.y0, m.y), (m.z0, m.z)))
            while first < len(waiting) and waiting[first][0] < path - age:
                _p, c, h = waiting[first]
                top[c] = max(top.get(c, 0.0), h)
                first += 1
            c = (int(x / cell), int(y / cell))
            worst = max(worst, (top.get(c, 0.0) - z, m.line))
            if m.e > 0:
                waiting.append((path, c, z))
    return worst


def under_strand(moves, old, near=0.3, step=0.1):
    """(depth, line): how far `moves` pass below the strand `old`, within
    `near` mm of it (the flat of a nozzle tip is about that wide)."""
    def points(ms):
        for m in ms:
            n = max(1, int(math.hypot(m.xy, m.z - m.z0) / step))
            for i in range(n + 1):
                yield [a + (b - a) * i / n for a, b in
                       ((m.x0, m.x), (m.y0, m.y), (m.z0, m.z))] + [m.line]
    laid = list(points(old))
    return max([(h - z, line) for x, y, z, line in points(moves) for u, v, h, _l in laid
                if h > z and math.hypot(x - u, y - v) < near], default=(0.0, 0))


def ride(moves):
    """How the wall rides on itself: (deepest place under plastic laid before,
    its line, all gaps sorted). Each place is compared with the nearest one of
    the strand that passed there last, so neither the slope of that strand nor
    an older turn further down is taken for a fault."""
    cell = 0.1
    laid, waiting, first, path = {}, [], 0, 0.0
    deep, line, gaps = 0.0, 0, []
    near = [(math.hypot(i, j), i, j) for i in (-1, 0, 1) for j in (-1, 0, 1)]
    for m in moves:
        n = max(1, int(m.xy / cell))
        slope = abs(m.z - m.z0) / m.xy if m.xy else 0.0
        for i in range(1, n + 1):
            path += m.xy / n
            x, y, z = (a + (b - a) * i / n for a, b in ((m.x0, m.x), (m.y0, m.y), (m.z0, m.z)))
            while first < len(waiting) and waiting[first][0] < path - 5.0:
                p, c, *top = waiting[first]
                laid[c] = (p, *top)
                first += 1
            cx, cy = int(x // cell), int(y // cell)
            here = [(d, laid[cx + a, cy + b]) for d, a, b in near if (cx + a, cy + b) in laid]
            if here:
                last = max(q[1][0] for q in here)
                d, (_p, h, steep) = min(q for q in here if q[1][0] > last - 2.0)
                gaps.append(z - h)
                # The two samples are up to d + 1.4 cells apart on the slope.
                below = h - z - max(slope, steep) * cell * (d + 1.4)
                if below > deep:
                    deep, line = below, m.line
            waiting.append((path, (cx, cy), z, slope))
    return deep, line, sorted(gaps)


def stitch_hook(body, P):
    """How deep a loop stitch may reach into plastic: loop height less row
    height, or up to 0.8 mm into the cuff (a spike stands on the cuff instead).
    A wave on the rows adds nothing."""
    top = min(P["amp"], 1.6)                 # 1.6: what the row below can carry
    row = max(0.5, min(num(body, "loop_row", 2.5), top - 0.3))
    up = max(row + 0.3, min(num(body, "loop_up", 3.5), top))
    return up - row if body.get("loop_mode") == "spike" else max(0.8, up - row)


def judge(body, res, P):
    """[(what is wrong, detail)] for one answered request."""
    bad = []

    def want(ok, code, detail=""):
        if not ok:
            bad.append((code, detail))
        return ok

    # A wall that leans or twists so far that it hangs in the air crosses its
    # own turns; the answer has to say so (checked below), and does not print.
    floating = any("unsupported" in i for i in res["issues"])
    text = res["gcode"]
    gc = Gcode(text)
    loops = body.get("loop_per_turn", 0) or body.get("loop_spacing_mm", 0)
    mesh = body.get("mode") == "mesh_texture"
    lh = num(body, "layer_height", 0.3)
    noz, bed, flow, melt, _ret = FILAMENTS[body.get("filament")]
    want(not gc.bad, "every word is a finite number", gc.bad[:2])
    want("{" not in re.sub(r";.*", "", text), "no placeholder left in the file")
    if not want(gc.moves, "the file has moves"):
        return bad

    # Part the file: start block / ours / end block.
    first = next((m.line for m in gc.moves if m.sec.startswith(("skirt", "move to"))), None)
    if not want(first, "the print part is marked"):
        return bad
    printed = [m for m in gc.moves if m.line >= first and m.e > 0 and m.xy > 0]
    if not want(printed, "something is printed"):
        return bad
    last = printed[-1].line
    ours = [m for m in gc.moves if first <= m.line <= last]
    end = [m for m in gc.moves if m.line > last]

    # Modes, homing, heat.
    first_e = next(m.line for m in gc.moves if m.e > 0)
    names = [(n, c, l) for n, c, _a, l in gc.cmds]
    want(gc.moves_e_absolute == 0 and gc.rel_e and not any(c == "M82" for _n, c, _l in names),
         "extrusion is relative everywhere")
    want(any(c == "M83" and n < first_e for n, c, _l in names), "M83 before the first extrusion")
    want(not any(c == "G20" for _n, c, _l in names) and all(m.z >= -1e-6 for m in gc.moves),
         "millimetres, never below the bed")
    home = [n for n, c, _l in names if c == "G28" or "START" in c]
    want(home and home[0] < gc.moves[0].line, "homes before it moves")
    macro = next((l for _n, c, l in names if "START" in c), None)
    temp = body.get("nozzle_temp")
    noz = min(max(150.0, float(temp)), 320) if temp else noz
    noz = min(noz, P["noz"])
    temp = body.get("bed_temp")
    bed = min(float(temp) if temp not in (None, "") else bed, P["bed"])
    if macro and "=" in macro:
        got = [float(v) for v in re.findall(r"=([\d.]+)", macro)[:2]]
        want(got == [round(noz), round(bed)] or got == [noz, bed],
             "the start macro gets the asked temperatures", (got, noz, bed))
    elif not macro:
        heat = {c: (n, a.get("S")) for n, c, a, _l in reversed(gc.cmds)
                if c in ("M109", "M190")}
        want("M109" in heat and heat["M109"][0] < first_e and abs(heat["M109"][1] - noz) <= 0.5
             and "M190" in heat and heat["M190"][0] < first_e
             and abs(heat["M190"][1] - bed) <= 0.5,
             "waits for nozzle and bed at the asked temperature", (heat, noz, bed))
        off = [c for _n, c, a, _l in gc.cmds if a.get("S") == 0 and _n > last]
        want("M104" in off and "M140" in off
             or any("END" in c for _n, c, _l in names if _n > last), "heaters off at the end", off)
    want(max(gc.heats("M104", "M109") or [0]) <= P["noz"]
         and max(gc.heats("M140", "M190") or [0]) <= P["bed"], "heaters within their limits")

    # Where the nozzle goes.
    x0, y0, x1, y1 = P["area"]
    out = [m for m in ours[1:] if not (x0 - 1e-3 <= m.x <= x1 + 1e-3 and y0 - 1e-3 <= m.y <= y1 + 1e-3
                                       and m.z <= P["z"] + 1e-3)]
    want(not out, "stays inside the printable area", [(m.line, m.x, m.y, m.z) for m in out[:2]])
    out = [m.line for m in gc.moves if not (0 <= m.x <= P["size"][0] and 0 <= m.y <= P["size"][1]
                                            and m.z <= P["z"] + 1e-3)]
    want(not out, "never leaves the bed, start and end block included", out[:3])
    low = min(m.z for m in printed)
    want(low >= 0.49 * min(lh, 0.3), "never printed into the plate", low)

    # Speed: every move, by its own numbers.
    for m in gc.moves:
        if m.length < 1e-9 or not m.f:
            continue
        if P.get("own_start") and m.line < first:       # the user's own start code
            continue
        if m.f / 60 * abs(m.z - m.z0) / m.length > P["zv"] * 1.0005 + 1e-6:
            want(False, "Z speed within the limit", (m.line, m.f, m.z - m.z0, m.length))
            break
    fast = max(gc.moves, key=lambda m: m.f or 0)
    want(fast.f / 60 <= P["v"] + 0.01, "feed within the machine's limit", (fast.line, fast.f))
    speed = 40.0 if body.get("print_speed") is None else min(90, max(20, float(body["print_speed"])))
    if not loops:
        top = max(printed, key=lambda m: m.f)
        want(top.f / 60 <= max(speed, 18) + 0.01, "never prints faster than asked", (top.line, top.f))
    if melt:
        worst = max((m.e * FIL_AREA * m.f / 60 / m.length, m.line) for m in printed if m.length > 0.05)
        want(worst[0] <= melt * 1.01, "flow within the filament's melt limit", worst)

    # How much plastic: bead cross-section of every printed move.
    nominal = num(body, "line_width", 0.45) * lh * flow
    if not loops:
        xs = [(m.e * FIL_AREA / m.length / nominal, m.line) for m in printed if m.length > 0.05]
        want(max(xs)[0] <= 1.5 * 1.8 * 1.6 * 1.02, "no bead far over its size", max(xs))
        drag = [m for m in printed if m.xy > 6 and "wall" in m.sec]
        want(not drag or floating or (mesh and KNOWN_STL_BASE and (
            body.get("ovality") or body.get("cage"))), "no strand dragged across the part",
             [(m.line, round(m.xy, 1), m.e) for m in drag[:2]])

    # Height differences inside one turn: the wave, never over the ceiling.
    wall = gc.wall()
    if not loops and isinstance(lh, float) and lh < 1 and len(wall) > 600 and not body.get("point_ffd"):
        swing = max(max(m.z for m in wall[i:i + 240]) - min(m.z for m in wall[i:i + 240])
                    for i in range(0, len(wall) - 240, 120))
        want(swing <= 2 * P["amp"] + 1.2 * lh, "wave within the machine's ceiling",
             (round(swing, 2), P["amp"]))

    # The nozzle against the plastic already there.
    # On a steep wall the height changes inside one 0.25 mm cell of the map.
    steep = sorted(abs(m.z - m.z0) / m.xy for m in printed if m.xy > 0.05)
    steep = min(6.0, steep[int(0.995 * (len(steep) - 1))]) if steep else 0
    if loops:
        depth, line = stitch_depth(ours)
        depth = depth if depth > 0.5 * lh + stitch_hook(body, P) else 0
    else:
        depth, line = HeightMap().deepest_hit(ours, 0.5 * lh + 0.5 * steep)
    want(depth == 0 or floating, "never driven into printed plastic", "%.2f mm at line %d" % (depth, line))
    coasts = loops and body.get("loop_mode") == "spike"     # flow 0 up to the crown
    travels = [m for m in ours if m.e <= 0 and m.xy > 1.0]
    held, dirty = 0.0, []
    for m in gc.moves:
        if first <= m.line <= last:
            if m.e <= 0 and m.xy > 1.0 and held > -1e-6 and m.line > printed[0].line \
                    and FILAMENTS[body.get("filament")][4] and num(body, "retraction_length", 1) > 0 \
                    and not (m.e < 0):
                dirty.append(m.line)
            held += m.e if m.xy == 0 and m.z == m.z0 else (m.e if m.e < 0 else 0)
            if m.e > 0 and m.xy > 0:
                held = 0.0
    want(not dirty or coasts, "travels are retracted", dirty[:3])
    want(len(travels) < 12 or coasts, "one continuous bead", len(travels))

    # The end: up and away, never down through the part.
    z = max(m.z for m in printed)
    if end:
        down = [m.line for m in end if m.z < min(z, m.z0) - 1e-3 and m.z < m.z0 - 1e-3]
        want(not down, "the end block never moves down", down[:2])
        far = [m for m in end if m.xy > 5]
        want(all(min(m.z, m.z0) >= min(z + 0.5, P["z"] - 0.01) for m in far),
             "parks above the part", [(m.line, m.z, z) for m in far[:2]])

    # Fan: off for the first layer, then between the two sliders.
    fans = [(n, a.get("S")) for n, c, a, _l in gc.cmds if c == "M106"]
    lo = min(1, max(0, num(body, "fan_min", 1.0)))
    hi = max(lo, min(1, max(0, num(body, "fan_max", 1.0))))
    # A print that ends before the fan is due never switches it on.
    over = (body.get("base_layers", 2) + body.get("fan_off_layers", 0)) * lh >= num(body, "height", 60) \
        if body.get("fan_off_layers") and not isinstance(lh, str) else False
    want(body.get("mode") == "surface" or (fans or over) and all(lo * 255 - 1 <= s <= hi * 255 + 1 for _n, s in fans),
         "fan between its two sliders", (fans[:3], lo, hi))
    want(not fans or fans[0][0] > printed[0].line, "fan off while the first bead is laid")

    # What the answer says about the file.
    s = res["stats"]
    zz = [m.z for m in gc.moves]
    all_e = [m for m in gc.moves if m.e > 0]
    want(abs(s["filament_m"] - sum(m.e for m in all_e) / 1000) <= 0.02,
         "stats: filament", (s["filament_m"], sum(m.e for m in all_e) / 1000))
    want(abs(s["height_mm"] - (max(zz) - min(zz))) <= 0.11, "stats: height",
         (s["height_mm"], max(zz) - min(zz)))
    rate = max(m.f / 60 * abs(m.z - m.z0) / m.length for m in gc.moves if m.length > 1e-9 and m.f)
    want(abs(s["max_z_rate"] - rate) <= 0.11, "stats: Z speed", (s["max_z_rate"], rate))
    peak = max(m.e * FIL_AREA * m.f / 60 / m.length for m in all_e if m.length > 1e-9 and m.f)
    want(abs(s["max_flow"] - peak) <= 0.06 + 0.01 * peak, "stats: flow", (s["max_flow"], peak))
    want(s["top_z_mm"] >= z - 0.02 and s["top_z_mm"] <= P["z"] + 0.02
         and (s["top_z_mm"] - z < 0.05 + 2.2 * P["amp"] + 4 * lh),
         "stats: top of the print", (s["top_z_mm"], z))
    if fans and s.get("fan_max_pct") is not None:
        on = [v for n, v in fans if n < last]
        want(abs(s["fan_max_pct"] - max(on) / 2.55) <= 1, "stats: fan", (s["fan_max_pct"], max(on)))
    issues = res["issues"]
    want([d["text"] for d in res["issues_detail"]] == issues, "every issue has its severity")
    want(all(i in res["report"] for i in issues), "every issue is in the report")
    joined = " ".join(issues)
    for phrase in ("falls outside", "exceeds Z max", "below the bed", "non-finite", "F <= 0",
                   "inch units", "arc move", "is above this"):
        want(phrase not in joined, "no false alarm", phrase)
    want("exceeds max_z_velocity" not in joined, "no false alarm", "Z velocity")
    if not P["probe"]:
        want("PROBE" not in joined, "no probe alarm without a probe")
    air = unsupported(printed)
    if air > 0.06 and not (KNOWN_DILUTED and 0 < s["unsupported_moves"]):
        want("unsupported" in joined, "printing in the air is reported", "%.0f%%" % (100 * air))
    if not loops and "unsupported" in joined and unsupported(printed, 1, 1.5 * lh) == 0:
        want("unsupported" not in joined, "no false 'in the air' alarm", (air, issues))
    return bad


def unsupported(printed, reach=2, gap=2.2):
    """Share of printed length above 1 mm with nothing 0..``gap`` mm under it
    within ``reach`` cells sideways, counted on a 0.4 mm grid in print order."""
    c = 0.4
    top, air, total = {}, 0.0, 0.0
    for m in printed:
        x, y, z = (m.x + m.x0) / 2, (m.y + m.y0) / 2, (m.z + m.z0) / 2
        gx, gy = int(x // c), int(y // c)
        if z > 1.0:
            total += 1
            ok = False
            for i in range(-reach, reach + 1):
                for j in range(-reach, reach + 1):
                    for pz in top.get((gx + i, gy + j), ()):
                        if 0.15 <= z - pz <= gap:
                            ok = True
                            break
                    if ok:
                        break
                if ok:
                    break
            air += not ok
        n = max(1, int(m.xy / c))
        for k in range(n):
            f = (k + 0.5) / n
            key = (int((m.x0 + (m.x - m.x0) * f) // c), int((m.y0 + (m.y - m.y0) * f) // c))
            col = top.setdefault(key, [])
            if not col or abs(col[-1] - z) > 0.05:
                col.append(z)
                if len(col) > 12:
                    del col[0]
    return air / total if total > 50 else 0.0


# ---- random designs ----------------------------------------------------------
PATTERNS = ["vwave", "hwave", "ripple", "diamond", "bubbles", "pleats", "hammered"]


def r2(rng, a, b, d=2):
    return round(rng.uniform(a, b), d)


def curve(rng, lo, hi, n=None):
    n = n or rng.randint(2, 5)
    ts = [0.0] + sorted(r2(rng, 0.05, 0.95) for _ in range(n - 2)) + [1.0]
    return [[t, r2(rng, lo, hi)] for t in ts]


def any_design(rng, printers):
    """One valid request, the way the page would send it. Small on purpose."""
    key = rng.choice(printers)
    b = {"printer": key, "shape": rng.choice(["circle", "star", "square"]),
         "radius": r2(rng, 10, 30, 1), "height": r2(rng, 3, 14, 1),
         "layer_height": rng.choice([0.2, 0.24, 0.3, 0.4, 0.6]),
         "filament": rng.choice(["PLA", "PETG", "ABS", "TPU", None]),
         "base_layers": rng.randint(0, 3), "z_waves": rng.randint(0, 12)}
    amp = LIMITS[key][4] if key in LIMITS else 1.0

    def some(p):
        return rng.random() < p
    if b["shape"] == "star":
        b.update(star_points=rng.randint(3, 12), star_depth=r2(rng, 0, 0.8))
    if some(.6):
        b["amp_profile"] = [[0, 0]] + curve(rng, 0, amp * 1.2)[1:]
    if some(.2):
        b["amp_profile"] = curve(rng, 0, amp)
    if some(.3):
        b["z_twist"] = r2(rng, 0, 2)
    if some(.3):
        b["xy_twist"] = r2(rng, -1, 1)
    if some(.5):
        b["print_speed"] = rng.randint(20, 90)
    if some(.3):
        b["line_width"] = r2(rng, 0.3, 0.9)
    if some(.3):
        b["squish"] = r2(rng, 0.5, 1)
    if some(.2):
        b["first_layer_height"] = r2(rng, 0.1, 0.5)
    if some(.3):
        b["brim"] = rng.randint(1, 5)
    if some(.3):
        b["skirt"] = rng.randint(1, 3)
    if some(.3):
        b["base_style"] = "concentric"
    if some(.3):
        b["radius_profile"] = curve(rng, 0.6, 1.3)
        b["radius_profile_smooth"] = some(.5)
    if some(.3):
        b["width_profile"] = curve(rng, 0.6, 1.8)
    if some(.25):
        b.update(spine_mm=r2(rng, 0, 8), spine_deg=rng.randint(0, 360))
    if some(.25):
        b["ovality"] = r2(rng, -0.4, 0.4)
    if some(.2):
        b["cage"] = [[r2(rng, 0.7, 1.3) for _ in range(6)] for _ in range(rng.randint(2, 5))]
    if some(.4):
        b.update(pattern=rng.choice(PATTERNS), pattern_amp=r2(rng, 0, 2),
                 pattern_waves=rng.randint(1, 40), pattern_bands=r2(rng, 0, 12),
                 pattern_twist=r2(rng, -1, 1), pattern_phase=r2(rng, 0, 1),
                 pattern_fade_in=r2(rng, 0, .5), pattern_fade_out=r2(rng, 0, .5),
                 pattern_alternate=some(.2))
    if some(.25):
        b["zone_overrides"] = []
        for _ in range(rng.randint(1, 3)):
            lo = r2(rng, 0, .7)
            z = {"t_lo": lo, "t_hi": round(lo + r2(rng, .1, .3), 2), "blend": r2(rng, 0, .1),
                 "pattern": rng.choice(PATTERNS), "pattern_amp": r2(rng, 0, 1.5)}
            if some(.3):
                z["xy_twist"] = r2(rng, -.5, .5)
            b["zone_overrides"].append(z)
    if some(.3):
        b.update(fan_min=r2(rng, 0, .9), fan_max=r2(rng, .1, 1))
    if some(.2):
        b["fan_off_layers"] = rng.randint(1, 8)
    if some(.2):
        b["overhang_flow_k"] = r2(rng, 0, 1)
    if some(.2):
        b["radius_speed_comp"] = True
    if some(.2):
        b["nozzle_temp"] = rng.randint(180, 310)
    if some(.2):
        b["bed_temp"] = rng.randint(0, 120)
    if some(.25):
        b.update(retraction_length=r2(rng, 0, 3), retraction_speed=rng.randint(10, 80),
                 unretract_speed=rng.randint(10, 80))
    if some(.2):
        b["travel_clearance"] = r2(rng, 1, 15)
    if some(.25):
        b.update(wipe_enabled=True, wipe_distance=r2(rng, 0, 4),
                 retract_before_wipe=rng.randint(0, 100))
    if some(.12):
        b["point_ffd"] = {"strength": r2(rng, 0, 2), "cage": [
            [[r2(rng, -2, 2), r2(rng, -2, 2), r2(rng, -.8, .8)] for _ in range(6)]
            for _ in range(4)]}
    if some(.12):
        b["point_radial_push"] = {"amp_mm": r2(rng, -2, 2), "strength": r2(rng, 0, 2)}
        b["point_mask"] = {"channel": rng.choice(["checker", "stripes_v", "gradient_v"]),
                           "scale_u": rng.randint(1, 20), "scale_v": rng.randint(1, 20)}
    if some(.12):
        b["point_smooth"] = {"iterations": rng.randint(1, 6), "strength": r2(rng, 0, 2)}
    if some(.12):
        b["point_protection"] = {"protect_bottom": r2(rng, 0, .4), "protect_top": r2(rng, 0, .4)}
    return b


def any_fabric(rng, printers):
    b = {k: v for k, v in any_design(rng, printers).items()
         if k in ("printer", "shape", "radius", "height", "layer_height", "filament", "xy_twist",
                  "star_points", "star_depth", "radius_profile", "cage", "nozzle_temp", "bed_temp",
                  "fan_min", "fan_max", "wipe_enabled", "wipe_distance", "retraction_length")}
    b.update(base_layers=0, loop_per_turn=rng.randint(4, 48), loop_mode=rng.choice(["dip", "spike"]),
             loop_align=rng.choice(["column", "stagger"]), loop_row=r2(rng, .5, 4),
             loop_up=r2(rng, .5, 4), loop_out=r2(rng, 0, 2), loop_flow=r2(rng, .5, 2),
             loop_speed=rng.randint(5, 30), loop_cuff=rng.randint(1, 6),
             loop_wave_amp=rng.choice([0, 0, r2(rng, 0, 1)]), loop_waves=rng.randint(1, 20),
             loop_dwell=rng.choice([0, 200]), loop_retract=rng.choice([0, 1]),
             loop_lean=rng.randint(0, 45), loop_coast=r2(rng, 0, 2))
    return b


def any_stl(rng, printers):
    d = any_design(rng, printers)
    b = {k: v for k, v in d.items() if k not in (
        "shape", "star_points", "star_depth", "radius", "radius_profile", "radius_profile_smooth",
        "skirt", "base_style", "zone_overrides", "radius_speed_comp", "pattern_alternate")}
    b.update(mode="mesh_texture", mesh_id="cylinder", scale=r2(rng, 0.35, 0.9),
             height=r2(rng, 4, 14, 1))
    return b


def any_surface(rng, printers):
    d = any_design(rng, printers)
    b = {k: d[k] for k in ("printer", "layer_height", "filament", "base_layers", "print_speed",
                           "nozzle_temp", "bed_temp", "brim", "fan_min") if k in d}
    b.pop("fan_min", None)
    b.update(mode="surface", surface=rng.choice(["dome", "ripple", "saddle", "waves"]),
             surface_amp=r2(rng, 0, 3), radius=r2(rng, 8, 22, 1), surface_shells=rng.randint(1, 3),
             surface_wavelength=r2(rng, 12, 30), resolution=r2(rng, .4, 1))
    return b


# ---- running -----------------------------------------------------------------
BASE = None                      # each worker process has its own server
INFO = {}
MESH = {}


def start_servers(n):
    """Owned by the main process, which always stops them again. A port that
    already answers would be somebody's OLD server: never test that one."""
    servers = []
    for port in PORTS:
        with socket.socket() as probe:
            taken = probe.connect_ex(("127.0.0.1", port)) == 0
        if not taken and len(servers) < n:
            servers.append(Server(port=port))
    try:
        if not servers:
            raise RuntimeError("ports %d-%d are all taken" % (PORTS[0], PORTS[-1]))
        for srv in servers:
            srv.start()
    except Exception:
        stop_servers(servers)
        raise
    return servers


def stop_servers(servers):
    for srv in servers:
        srv.stop()


def worker_start(bases):
    global BASE
    BASE = bases.get()
    with open(os.path.join(ROOT, "examples", "cylinder.stl"), "rb") as f:
        MESH["cylinder"] = http_json(BASE + "/api/upload_mesh", f.read(), {
            "X-Trident-Session": SESSION, "X-Filename": "cylinder.stl",
            "Content-Type": "application/octet-stream"})[1]["mesh_id"]
    INFO.update({p["key"]: p for p in http_json(BASE + "/api/printers")[1]["printers"]})


def run_one(body):
    """(status, problems) for one request against this worker's server."""
    if "mesh_id" in body:
        body = dict(body, mesh_id=MESH.get(body["mesh_id"], body["mesh_id"]))
    s, j = http_json(BASE + "/api/generate", body, {"X-Trident-Session": SESSION})
    if s != 200:
        return s, [("generates", j.get("error"))]
    return s, judge(body, j, machine(body.get("printer", "trident"),
                                     INFO[body.get("printer", "trident")]))


# Refusals that are the right answer to an extreme but well-formed request.
RIGHT_REFUSAL = ("falls outside the safe print area", "exceeds Z max", "outside the safe print area",
                 "below the print floor", "Z clearance", "run into plastic already printed")


def shrink(body, code):
    """The smallest request that still shows problem `code`."""
    body = dict(body)
    for k in sorted(body, key=lambda k: -len(json.dumps(body[k]))):
        if k in ("printer",):
            continue
        less = {a: b for a, b in body.items() if a != k}
        if any(c == code for c, _d in run_one(less)[1]):
            body = less
    return body


KINDS = {"fuzz": any_design, "loops": any_fabric, "stl": any_stl, "surface": any_surface,
         "broken": None}              # see break_one()


def job(args):
    kind, seed = args
    if kind == "broken":
        s, bad, body = break_one(seed)
        return seed, "refused" if s != 200 else "judged", bad, body
    rng = random.Random("%s-%s" % (kind, seed))
    body = KINDS[kind](rng, sorted(LIMITS))
    s, bad = run_one(body)
    if s == 400 and any(p in str(bad[0][1]) for p in RIGHT_REFUSAL):
        return seed, "refused", [], body
    small = None
    if bad:
        small = shrink(body, bad[0][0])
        bad = [b for b in run_one(small)[1] if b[0] == bad[0][0]] + bad
    return seed, "judged", bad, small or body


# ---- groups that need one server ------------------------------------------------
H = {"X-Trident-Session": SESSION}
# What must hold even for a design nobody should print.
LIMIT_CODES = ("finite", "placeholder", "relative", "M83", "homes", "heaters", "never leaves",
               "printable area", "Z speed within", "feed within", "ceiling", "millimetres")
PYTHON_WORDS = re.compile(r"Traceback|object|could not convert|invalid literal|unhashable|NoneType|"
                          r"argument must|not iterable|unpack|subscript|Generation failed|division")


def gen(base, body, path="/api/generate"):
    if "mesh_id" in body:
        body = dict(body, mesh_id=MESH.get(str(body["mesh_id"]), body["mesh_id"]))
    return http_json(base + path, body, H)


def verdict(label, body, res, P, only=None):
    bad = judge(body, res, P)
    if only:
        bad = [b for b in bad if any(w in b[0] for w in only)]
    T.check(not bad, label, bad[:3])


def group_printers(base):
    """Every built-in machine, pushed past each of its limits."""
    T.check(set(INFO) == set(LIMITS), "the 15 machines of the table are the ones offered",
            set(INFO) ^ set(LIMITS))
    for key in sorted(LIMITS):
        i, (area, zmax, zv, v, amp, noz, bed) = INFO[key], LIMITS[key]
        T.check((i["z_max"], i["max_z_velocity"], i["max_velocity"], i["z_amp_max"],
                 i["max_nozzle_temp"], i["max_bed_temp"]) == (zmax, zv, v, amp, noz, bed)
                and i["has_probe"] == (key == "trident"), key + ": the limits it reports",
                {k: i[k] for k in ("z_max", "max_z_velocity", "max_velocity", "z_amp_max")})
        P = machine(key, i)
        b = {"printer": key, "shape": "circle", "radius": 25, "height": 10, "z_waves": 12,
             "amp_profile": [[0, 0], [0.3, 99], [1, 99]], "print_speed": 999, "nozzle_temp": 999,
             "bed_temp": 999, "travel_clearance": 999, "base_layers": 1}
        s, j = gen(base, b)
        if T.check(s == 200, key + ": everything at 999 is clamped", j.get("error")):
            verdict(key + ": and stays inside every limit", b, j, P, LIMIT_CODES + ("asked temp",))
        s, j = gen(base, {"printer": key, "loop_per_turn": 12, "loop_row": 99, "loop_up": 99,
                          "loop_wave_amp": 0, "radius": 25, "height": 14, "base_layers": 0})
        if T.check(s == 200, key + ": loop fabric at 99 is clamped", j.get("error")):
            w = [m for m in Gcode(j["gcode"]).moves if m.e > 0 and m.xy > 0 and m.z > 1.5 * amp + 1]
            drop = max(max(m.z for m in w[k:k + 40]) - w[k].z for k in range(len(w) - 40))
            T.check(0.5 * amp <= drop <= 2.2 * amp + 0.35, key + ": loop height follows the machine",
                    (round(drop, 2), amp))
        r = min(P["cx"] - area[0], area[2] - P["cx"], P["cy"] - area[1], area[3] - P["cy"])
        s, j = gen(base, {"printer": key, "radius": r + 0.5, "height": 3})
        T.check(s == 400 and "print area" in j["error"], key + ": too wide is refused",
                (s, j.get("error")))
        s, j = gen(base, {"printer": key, "radius": 10, "height": zmax + 5, "layer_height": 0.6})
        T.check(s == 400 and "Z max" in j["error"], key + ": too tall is refused",
                (s, j.get("error")))


def group_imported(base):
    """A printer config, imported, stored and used, by its own limits."""
    folder = os.path.join(ROOT, "tools", "fixtures", "printers")
    for name, ok in (("klipper_trident.cfg", 1), ("prusa_ender3.ini", 1), ("orca_machine.json", 1),
                     ("creality_print_machine.json", 1), ("klipper_inline_comments.cfg", 1),
                     ("cura_ender3.def.json", 0), ("hostile.cfg", 0)):
        with open(os.path.join(folder, name), "rb") as f:
            s, j = http_json(base + "/api/printer/parse", f.read(), dict(
                H, **{"X-Filename": name, "Content-Type": "application/octet-stream"}))
        if not T.check(s == 200 and j["ok"] == bool(ok), name + ": accepted or refused as it should",
                       (s, j.get("issues"))):
            continue
        s, k = http_json(base + "/api/printer/session", {"printers": [
            {"key": "custom_t", "profile": j["profile"], "meta": {}}]}, H)
        if not ok:
            T.check(k["restored"] == [], name + ": cannot be put in the session either", k)
            continue
        key = k["restored"][0]["key"]
        P = machine(key, j["profile"])
        for b in ({"printer": key, "radius": 20, "height": 6, "z_waves": 6, "filament": "PLA",
                   "amp_profile": [[0, 0], [1, 9]], "print_speed": 90, "nozzle_temp": 999},
                  {"printer": key, "radius": 20, "height": 6, "shape": "star", "star_depth": 0.3,
                   "base_layers": 0, "skirt": 2, "filament": "PETG"}):
            s, r = gen(base, b)
            if T.check(s == 200, name + ": generates", r.get("error")):
                verdict(name + ": file fits the imported machine", b, r, P, LIMIT_CODES)
        s, r = gen(base, {"printer": key, "radius": 200, "height": 5})
        T.check(s == 400, name + ": too wide is refused", s)


WRONG = [None, "abc", "", [], [1], {"a": 1}, -1, 1e308, 10 ** 400, "NaN", "Infinity", "1e999",
         True, [[None]], [[0, 0], [0, "x"]], "\x00"]


def break_one(seed):
    """A valid request with one or two values spoiled: it must be refused in
    plain words, or give a file inside the machine's limits. Never slowly."""
    rng = random.Random("broken-%s" % seed)
    make = rng.choice([any_design, any_design, any_fabric, any_stl, any_surface])
    good = make(rng, sorted(LIMITS))
    body = json.loads(json.dumps(good))
    spots = []

    def walk(o):
        for k in (o if isinstance(o, dict) else range(min(2, len(o)))):
            spots.append((o, k))
            if isinstance(o[k], (dict, list)):
                walk(o[k])
    walk(body)
    for o, k in rng.sample(spots, min(len(spots), rng.randint(1, 2))):
        o[k] = rng.choice(WRONG)
    t = time.time()
    s, j = gen(BASE, body)
    bad = []
    if time.time() - t > 60:
        bad.append(("answers within a minute", time.time() - t))
    if s == 200:
        key = body.get("printer") or "trident"
        pitch = float(re.search(r"layer_height=([\d.]+)", j["gcode"])[1])
        bad += [b for b in judge(dict(good, layer_height=pitch), j, machine(key, INFO[key]))
                if any(w in b[0] for w in LIMIT_CODES) and "temperature" not in b[0]]
    elif s != 400 or not j.get("error"):
        bad.append(("answers 200 or 400", s))
    elif PYTHON_WORDS.search(j["error"]):
        bad.append(("refused in plain words", j["error"]))
    return s, bad, body


def group_errors(base):
    """Fixed broken requests; the random ones are the "broken" kind."""
    # Each number field by itself, with the text that used to be Python's own.
    loops = {"loop_per_turn": 8, "base_layers": 0, "radius": 12, "height": 8}
    for extra, key in (
            [(loops, k) for k in ("loop_lean", "loop_coast", "loop_retract", "loop_row", "loop_up",
                                  "loop_out", "loop_flow", "loop_speed", "loop_cuff", "loop_dwell",
                                  "loop_waves", "loop_wave_amp", "loop_spacing_mm")]
            + [({}, "fan_off_layers"), ({}, "pattern"),
               ({"mode": "surface", "radius": 12}, "resolution"),
               ({"mode": "mesh_texture"}, "mesh_id")]):
        for v in ([1], {"a": 1}):
            s, j = gen(base, dict(extra, printer="bambu_a1", **{key: v}))
            T.check(s == 400 and not PYTHON_WORDS.search(j["error"]), "%s = %r: refused in plain "
                    "words" % (key, v), (s, j.get("error")))
    # Far too big is refused before any work that grows with the size: the map
    # of the laid wall once ate all memory first (radius 1e308, server error).
    for k in ({"radius": 1e5}, {"radius": 1e308}, {"height": 1e308}, {"spine_mm": 1e9},
              {"mode": "mesh_texture", "mesh_id": "cylinder", "scale": 1e6},
              {"mode": "surface", "radius": 1e9}):
        t = time.time()
        s, j = gen(base, dict({"printer": "bambu_x1c", "height": 10, "z_waves": 11, "xy_twist": 0.9,
                               "amp_profile": [[0, 0], [.7, 3], [1, 1]]}, **k))
        t = time.time() - t
        T.check((s == 400 or "spine_mm" in k and s == 200) and t < 8,
                "%s: answered at once" % k, (s, round(t, 1), str(j)[:80]))
    for block, key in (("point_smooth", "iterations"), ("point_radial_push", "amp_mm"),
                       ("point_protection", "protect_top"), ("point_mask", "scale_u")):
        s, j = gen(base, {"radius": 12, "height": 4, block: {"channel": "checker", key: "abc"}})
        T.check(s == 400 and key in j["error"] and not PYTHON_WORDS.search(j["error"]),
                "%s.%s = 'abc': refused, naming the field" % (block, key), (s, j.get("error")))
    for extra, size in (({"radius": 125}, "125.0"), ({"radius": 122, "brim": 10}, "125.8"),
                        ({"radius": 122, "skirt": 5}, "126.5")):
        s, j = gen(base, dict(extra, printer="bambu_a1", height=5, z_waves=0))
        T.check(s == 400 and "Footprint radius " + size in j["error"], "%s does not fit: refused, "
                "giving the size with brim and skirt" % extra, (s, j.get("error")))
    for raw in (b"", b"{", b"[]", b"null", b'{"radius": NaN}', b"\xff\xfe", b'{"a":' * 3000):
        s, _h, body = http(base + "/api/generate", raw, {"Content-Type": "application/json"})
        T.check(s == 400 and json.loads(body).get("error"), "body %r: refused" % raw[:16], (s, body[:80]))
    # Visitors who leave before the answer. main() then looks for a traceback.
    host, port = base[7:].split(":")
    design = json.dumps({"radius": 20, "height": 12}).encode()
    for path, data in (("/api/printers", None), ("/viewer/designer.js", None),
                       ("/api/generate", design), ("/api/generate", b"{")) * 3:
        c = socket.create_connection((host, int(port)), 5)
        c.sendall(("%s %s HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n" % (
            "POST" if data else "GET", path, len(data or b""))).encode() + (data or b""))
        c.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh", 1, 0))
        c.close()                # a reset, as when a tab is closed
    time.sleep(3)
    T.check(gen(base, {"radius": 20, "height": 5})[0] == 200, "visitors who left early: the next "
            "one is served")


def group_guards(base):
    """The writer's own limits: the last check before the machine, for a caller
    that forgot its own. The server stops these designs earlier."""
    replay_guards()
    from trident_gcode.gcode import GcodeWriter
    from trident_gcode.profile import PRINTER_PROFILES
    for key in ("trident", "bambu_a1_mini"):
        p = PRINTER_PROFILES[key]
        mid = ((p.print_min_x + p.print_max_x) / 2, (p.print_min_y + p.print_max_y) / 2, 5.0)

        def moved(axis, value):
            """Is a travel and a printed move to this place written?"""
            to = list(mid)
            to[axis] = value
            done = []
            for how in ("travel", "extrude_to"):
                w = GcodeWriter(p)
                w.travel(*mid)
                try:
                    getattr(w, how)(*to)
                    done.append(how)
                except ValueError:
                    pass
            return done
        for axis, lo, hi in ((0, p.print_min_x, p.print_max_x), (1, p.print_min_y, p.print_max_y),
                             (2, 0.2, p.z_max)):
            T.check(len(moved(axis, lo)) == len(moved(axis, hi)) == 2,
                    "%s: %s from %g to %g is allowed" % (key, "XYZ"[axis], lo, hi))
            for v in (-0.5 if axis == 2 else lo - 0.5, hi + 0.5, float("nan"), float("inf")):
                T.check(not moved(axis, v), "%s: %s %g is refused" % (key, "XYZ"[axis], v),
                        moved(axis, v))
        w = GcodeWriter(p, nozzle_temp=900, bed_temp=900)
        T.check(w.clamped_temps() == (p.max_nozzle_temp, p.max_bed_temp),
                "%s: 900 C becomes the printer's own maximum" % key, w.clamped_temps())
        w.header()
        hot = [float(x) for x in re.findall(r"(?:EXTRUDER|BED|S)=?(\d+)", "\n".join(
            l.split(";")[0] for l in w.text().splitlines()
            if re.match(r"(M1[0149]\d|PRINT_START)", l)))]
        T.check(hot and max(hot) <= p.max_nozzle_temp, "%s: no hotter command in the file" % key, hot)


def replay_guards():
    """Moves of a sliced base whose height is not stated yet."""
    from trident_gcode.gcode import GcodeWriter
    from trident_gcode.orca_gcode_parser import OrcaMove
    from trident_gcode.orca_replay import replay_moves_onto_writer
    from trident_gcode.profile import PRINTER_PROFILES
    p = PRINTER_PROFILES["bambu_a1"]

    def replay(*moves):
        w = GcodeWriter(p)
        w.header()
        replay_moves_onto_writer(w, [OrcaMove(*m) for m in moves], profile=p)
        return Gcode(w.text())
    start = (100, 100, None, None, 100)
    try:
        replay(start, (110, 100, None, 0.4, 20), (120, 100, 0.2, 0.4, 20))
        refused = False
    except ValueError:
        refused = True
    T.check(refused, "sliced base: plastic at an unknown height is refused")
    g = replay(start, (110, 100, 0.2, 0.4, 20), (120, 100, 0.2, 0.4, 20))
    laid = [m for m in g.moves if m.e > 0 and m.xy > 5 and m.y == 100]
    T.check(laid and all(abs(m.z - 0.2) < 1e-6 and abs(m.z0 - 0.2) < 1e-6 for m in laid),
            "sliced base: no plastic on the way down from the safe height",
            [(m.z0, m.z) for m in laid])


def group_report(base):
    """The safety report on small files written here: a good one gets no
    warning, and one defect at a time gets the warning about that defect."""
    from trident_gcode.analyze import analyze_gcode
    from trident_gcode.profile import PRINTER_PROFILES
    p = PRINTER_PROFILES["trident"]
    cx, cy = (p.print_min_x + p.print_max_x) / 2, (p.print_min_y + p.print_max_y) / 2

    def bead(length, area=0.45 * 0.3):
        return length * area / FIL_AREA

    def tower(x, y, z0, z1, side=8, f=1200, area=0.45 * 0.3):
        out, z = [], z0
        while z <= z1 + 1e-9:
            out.append("G1 X%.3f Y%.3f Z%.3f F1200" % (x, y, z))
            for dx, dy in ((side, 0), (side, side), (0, side), (0, 0)):
                out.append("G1 X%.3f Y%.3f Z%.3f E%.5f F%g" % (x + dx, y + dy, z, bead(side, area), f))
            z += 0.3
        return out

    def report(lines, heat=("M190 S60", "M109 S210")):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "a.gcode")
            with open(path, "w") as fh:
                fh.write("\n".join(["G28", "G90", "M83", *heat, *lines]) + "\n")
            return analyze_gcode(path, p)
    good = tower(cx, cy, 0.3, 6)
    a = report(good)
    T.check(not a.issues, "report: a good tower gets no warning", a.issues)
    T.near(a.max_flow, 0.45 * 0.3 * 20, 0.02, "report: peak flow is area x speed")
    T.near(a.filament_mm, sum(float(l.split("E")[1].split()[0]) for l in good if "E" in l), 0.01,
           "report: filament used")
    high = tower(cx, cy, 0.3, p.z_max + 1)
    limit = p.max_extrude_cross_section or 4.0 * p.nozzle_diameter ** 2
    for name, lines, heat, words in (
            ("left of the safe area", tower(p.print_min_x - 3, cy, 0.3, 3), None, "outside the safe area"),
            ("right of the safe area", tower(p.print_max_x - 5, cy, 0.3, 3), None, "outside the safe area"),
            ("in front of the safe area", tower(cx, p.print_min_y - 3, 0.3, 3), None, "outside the safe area"),
            ("behind the safe area", tower(cx, p.print_max_y - 5, 0.3, 3), None, "outside the safe area"),
            ("higher than the machine", high, None, "exceeds Z max"),
            ("a nozzle too hot", good, ("M190 S60", "M109 S%d" % (p.max_nozzle_temp + 5)),
             "Nozzle temperature"),
            ("a bed too hot", good, ("M190 S%d" % (p.max_bed_temp + 5), "M109 S210"), "Bed temperature"),
            ("F0", good + ["G1 X%.3f Y%.3f E0.1 F0" % (cx + 4, cy)], None, "F <= 0"),
            ("a bead thicker than the firmware takes", good + tower(cx, cy, 6.3, 6.3, area=limit * 1.1),
             None, "cross-section"),
            ("an arc", good + ["G2 X%.3f Y%.3f I4 J0 E0.1" % (cx + 8, cy)], None, "arc move"),
            ("under the bed", good + ["G1 Z-0.5 F600"], None, "below the bed"),
            ("a second tower that starts in the air", good + tower(cx + 25, cy, 4, 6), None, "mid-air"),
            ("Z too fast", good + ["G1 X%.3f Y%.3f Z%.3f F%d" % (cx + 1, cy, 16, 60 * (
                p.max_z_velocity + 10))], None, "Z-rate"),
            ("low print beside a tower under the probe",
             tower(cx + p.probe_dx, cy + p.probe_dy, 0.3, p.probe_clearance + 6)
             + ["G1 Z30 F1200"] + tower(cx, cy, 0.3, 0.9), None, "PROBE COLLISION")):
        got = report(lines, *([heat] if heat else [])).issues
        T.check(any(words in i for i in got), "report: %s: warned" % name, got)
        T.check(len(got) == 1, "report: %s: and about nothing else" % name, got)


def group_sessions(base):
    """An uploaded model belongs to the browser that sent it, on every route."""
    with open(os.path.join(ROOT, "examples", "star_prism.stl"), "rb") as f:
        raw = f.read()
    mine = {"X-Trident-Session": "enginemine0001"}
    other = {"X-Trident-Session": "engineother001"}
    mid = http_json(base + "/api/upload_mesh", raw, dict(mine, **{"X-Filename": "s.stl"}))[1]["mesh_id"]
    b = {"mode": "mesh_texture", "mesh_id": mid, "printer": "bambu_a1", "height": 6}
    for path in ("/api/generate", "/api/generate_stream", "/api/export_stl"):
        s, _h, out = http(base + path, b, mine)
        T.check(s == 200 and b'"error"' not in out[-400:], path + ": finds my own model", out[-200:])
        # The page may lie about the session in the body; the header decides.
        s, _h, out = http(base + path, dict(b, _session="enginemine0001"), other)
        T.check(b"error" in out[-400:] and b"M83" not in out, path + ": not another browser's",
                (s, out[-200:]))


def group_stream(base):
    """The page's streaming request gives the same file as the plain one."""
    b = {"printer": "bambu_a1", "radius": 20, "height": 6, "z_waves": 4, "pattern": "vwave"}
    _s, plain = gen(base, b)
    _s, _h, raw = http(base + "/api/generate_stream", b, H)
    lines = [json.loads(x) for x in raw.splitlines() if x.strip()]
    done = [x for x in lines if x.get("type") == "done"]
    T.check(len(done) == 1 and lines[-1] is done[0] and done[0]["result"]["gcode"] == plain["gcode"],
            "stream: same file, delivered last", [x.get("type") for x in lines[-3:]])
    T.check(gen(base, b)[1]["gcode"] == plain["gcode"], "the same request gives the same file")
    s, _h, raw = http(base + "/api/generate_stream", dict(b, radius=900), H)
    last = json.loads(raw.splitlines()[-1])
    T.check(last.get("type") == "error" or s == 400, "stream: a refusal arrives as an error", last)


def group_export(base):
    """Exported solid = printed wall, for random parametric designs."""
    from web_harness import Stl
    rng = random.Random("export-%d" % OPT.seed)
    for i in range(max(8, OPT.n // 12)):
        b = any_design(rng, ["bambu_a1", "creality_cr10"])
        for k in ("z_waves", "amp_profile", "point_ffd", "point_smooth", "point_radial_push",
                  "point_mask", "point_protection", "brim", "skirt", "first_layer_height"):
            b.pop(k, None)
        b["height"] = max(8, b["height"])
        s, j = gen(base, b)
        if s != 200:
            continue
        s, _h, raw = http(base + "/api/export_stl", b, H)
        if not T.check(s == 200, "export %d answers" % i, raw[:100]):
            continue
        m = Stl(raw)
        T.check(m.open_edges() == 0 and m.volume() > 0, "export %d is a closed solid" % i,
                (m.open_edges(), json.dumps(b)))
        wall = Gcode(j["gcode"]).wall()
        got = [m.hi[k] - m.lo[k] for k in (0, 1)]
        want = [max(p.x for p in wall) - min(p.x for p in wall),
                max(p.y for p in wall) - min(p.y for p in wall)]
        # A kink between two layers, and one layer's worth of the steepest slope.
        rp = b.get("radius_profile")
        tol = 0.6 if not rp else 4 + 2 * b["radius"] * b["layer_height"] / b["height"] * max(
            abs(q[1] - p[1]) / max(q[0] - p[0], 1e-6) for p, q in zip(rp, rp[1:]))
        T.check(all(abs(a - c) < tol for a, c in zip(got, want))
                and abs(m.hi[2] - m.lo[2] - b["height"]) <= 1.6 * b["layer_height"],
                "export %d has the size of the print" % i, (got, want, json.dumps(b)))


def cli(*argv):
    out = os.path.join(tempfile.mkdtemp(prefix="engine_cli_"), "o.gcode")
    r = subprocess.run([sys.executable, os.path.join(ROOT, "generate.py"), *argv, "--out", out],
                       cwd=ROOT, capture_output=True, text=True, timeout=200)
    text = None
    if os.path.exists(out):
        with open(out) as f:
            text = f.read()
        os.remove(out)
    os.rmdir(os.path.dirname(out))
    return r.returncode, text, r.stdout + r.stderr


def limits_only(label, text, P):
    """A file without server answer: the machine's limits, by the same reader."""
    g = Gcode(text)
    pr = [m for m in g.moves if m.e > 0 and m.xy > 0 and ("wall" in m.sec or "CAL" in m.sec)]
    rate = max(m.f / 60 * abs(m.z - m.z0) / m.length for m in g.moves if m.length > 1e-9 and m.f)
    x0, y0, x1, y1 = P["area"]
    T.check(not g.bad and g.rel_e and pr and rate <= P["zv"] * 1.0005
            and max(m.f for m in g.moves if m.f) / 60 <= P["v"] + 0.01
            and all(x0 <= m.x <= x1 and y0 <= m.y <= y1 and 0 < m.z <= P["z"] for m in pr)
            and max(g.heats("M104", "M109") or [0]) <= P["noz"]
            and max(g.heats("M140", "M190") or [0]) <= P["bed"], label + ": inside every limit",
            (g.bad[:2], g.rel_e, len(pr), rate))


def group_cli(base):
    """generate.py and calibrate.py."""
    for flag, v in [(f, v) for f, v in (
            ("--height", "nan"), ("--height", "inf"), ("--height", "0"), ("--height", "-5"),
            ("--radius", "0"), ("--radius", "-5"), ("--points-per-turn", "0"),
            ("--points-per-turn", "-3"), ("--print-speed", "0"), ("--print-speed", "nan"),
            ("--nozzle", "0"), ("--line-width", "-1"), ("--line-width", "0"),
            ("--first-layer-flow", "nan"), ("--first-layer-flow", "-1"),
            ("--first-layer-squish", "nan"), ("--first-layer-spacing-factor", "nan"),
            ("--xy-twist", "nan"), ("--xy-twist", "inf"), ("--z-twist", "nan"), ("--fan", "nan"),
            ("--pattern-amp", "nan"), ("--bed-temp", "-5"), ("--bed-temp", "nan"),
            ("--nozzle-temp", "0"), ("--z-amp", "5"), ("--base-layers", "-2"), ("--brim", "-1"),
            ("--stl-points", "0"), ("--surface-wavelength", "0"), ("--center-x", "nan"),
            ("--printer", "nope"), ("--filament", "no such filament"))]:
        code, text, said = cli(flag, v, *([] if flag == "--height" else ["--height", "4"]))
        T.check(code == 1 and text is None and "ERROR" in said and "Traceback" not in said
                and "\"Filament" not in said, "generate.py %s %s: refused, no file" % (flag, v),
                (code, said[-160:]))
    for key in ("trident", "bambu_a1", "creality_ender3"):
        code, text, said = cli("--printer", key, "--height", "8", "--nozzle-temp", "400",
                               "--bed-temp", "200", "--print-speed", "900", "--base-layers", "2")
        if T.check(code == 0 and text, "generate.py --printer %s" % key, said[-200:]):
            limits_only("generate.py --printer " + key, text, machine(key, INFO[key]))
    with tempfile.TemporaryDirectory(prefix="engine_cal_") as tmp:
        r = subprocess.run([sys.executable, os.path.join(ROOT, "calibrate.py")], cwd=tmp,
                           capture_output=True, text=True, timeout=300)
        folder = os.path.join(tmp, "examples", "cal")
        names = sorted(os.listdir(folder)) if os.path.isdir(folder) else []
        T.check(r.returncode == 0 and len(names) == 5, "calibrate.py writes its 5 files",
                (names, r.stderr[-200:]))
        P = machine("trident", INFO["trident"])
        for n in names:
            with open(os.path.join(folder, n)) as f:
                text = f.read()
            limits_only(n, text, P)
            depth, line = HeightMap().deepest_hit(
                [m for m in Gcode(text).moves if "wall" in m.sec or "CAL" in m.sec], 0.3)
            T.check(depth == 0, n + ": never into printed plastic", (depth, line))


def group_orca(base):
    """A solid base by the real OrcaSlicer, then the wall."""
    s, j = http_json(base + "/api/orca_status")
    if not (j.get("available") or j.get("ok") or j.get("found")):
        T.skip("solid bases", "OrcaSlicer not found")
        return
    for b in ({"printer": "trident", "radius": 15, "height": 12, "hybrid_base_height": 4},
              {"printer": "bambu_a1", "radius": 15, "height": 12, "hybrid_base_height": 4,
               "shape": "square", "z_waves": 4, "amp_profile": [[0, 0], [1, 1]]},
              {"printer": "creality_ender3", "radius": 15, "height": 12, "hybrid_base_height": 4,
               "shape": "star", "star_depth": 0.3, "filament": "PLA"}):
        s, j = gen(base, b)
        label = "solid base on " + b["printer"]
        if not T.check(s == 200, label + ": generates", j.get("error")):
            continue
        P = machine(b["printer"], INFO[b["printer"]])
        limits_only(label, j["gcode"], P)
        T.check(j["stats"]["probe_hits"] == 0 and not [
            i for i in j["issues_detail"] if i["severity"] == "danger"], label + ": no danger",
            j["issues"])
        g = Gcode(j["gcode"])
        depth, line = HeightMap().deepest_hit(g.moves, 0.3)
        T.check(depth == 0, label + ": never into printed plastic", (depth, line))
        low = min(m.z for m in g.wall())
        T.check(abs(low - 4) < 0.6, label + ": the wall starts on the base", low)


# Found by fuzz seed 7054.
FFD_WAVE = """{"printer": "creality_k1_max", "height": 10.4, "z_waves": 10, "amp_profile": [[0, 0],
[0.14, 0.98], [0.5, 1.02], [1.0, 0.51]], "pattern": "pleats", "pattern_waves": 36,
"point_ffd": {"strength": 1.82, "cage": [[[-1.65, 0.06, 0.24], [0.44, -0.22, -0.02],
[1.33, -1.65, 0.24], [1.0, -1.22, -0.32], [-0.7, 1.22, -0.24], [-1.64, -1.02, -0.79]],
[[-1.5, -0.63, 0.5], [-0.95, -2.0, -0.0], [-1.72, -1.45, -0.21], [-0.81, 0.77, 0.54],
[0.64, 0.38, 0.59], [1.44, -1.57, -0.4]], [[1.19, 0.32, 0.02], [0.85, 1.54, 0.25],
[1.74, -0.9, -0.15], [1.47, -1.8, 0.66], [-0.19, -0.11, 0.15], [-0.29, 0.14, 0.73]],
[[0.83, -1.74, -0.03], [0.71, -0.3, -0.65], [-0.84, 0.96, 0.25], [-1.75, -0.43, -0.68],
[0.44, 1.37, 0.15], [-0.99, 0.14, -0.56]]]}, "point_protection": {"protect_bottom":
0.33, "protect_top": 0.26}}"""


def sideways_cases():
    """Waved walls whose turns do not lie straight over one another: every
    control that moves them sideways, both ways, small and large."""
    ffd = json.loads(FFD_WAVE)["point_ffd"]["cage"]
    kinks = [[0, 1], [.3, 1.25], [.4, .85], [.6, 1.2], [1, .8]]
    cages = [[1.3, .7, 1.2, .8, 1.3, .7], [.7, 1.3, .8, 1.2, .7, 1.3], [1.2, .8, 1.3, .7, 1.0, 1.0]]
    for key, amp, lh in (("trident", .95, .3), ("bambu_a1", 3, .2), ("creality_ender3", 1, .4)):
        def wall(waves=9, a=amp, height=12, **k):
            return dict({"printer": key, "layer_height": lh, "radius": 18, "height": height, "z_waves": waves,
                         "amp_profile": [[0, 0], [.3, a], [1, a]], "points_per_turn": 240}, **k)

        def stl(**k):
            b = wall(**k)
            del b["radius"]
            return dict(b, mode="mesh_texture", mesh_id="cylinder", scale=.6)
        for tw in (-3, -1, -.1, .1, 1, 3):
            yield "STL twist %g" % tw, stl(xy_twist=tw)
        yield "STL twist 1, 2 waves", stl(xy_twist=1, waves=2)
        yield "STL twist 1, wave 0.2", stl(xy_twist=1, a=.2)
        yield "STL twist + wave twist", stl(xy_twist=-1, z_twist=2)
        yield "STL twist, texture, lean", stl(xy_twist=.5, pattern="pleats", pattern_waves=24, spine_mm=8)
        yield "STL twist, cage, oval", stl(xy_twist=.5, cage=cages, ovality=.3)
        for name, make in (("STL ", stl), ("", wall)):
            for g in (.3, .9):
                yield name + "cage of points x %g" % g, make(point_ffd={"cage": ffd, "strength": g})
            for mm in (-2, 2):
                yield name + "push %g mm in a pattern" % mm, make(
                    point_radial_push={"amp_mm": mm, "strength": 1},
                    point_mask={"channel": "checker", "scale_u": 9, "scale_v": 5})
            yield name + "smooth", make(point_smooth={"iterations": 6, "strength": 2}, pattern="vwave",
                                        pattern_twist=1)
            for mm in (3, 18):
                yield name + "lean %d mm" % mm, make(spine_mm=mm, spine_deg=37)
            yield name + "cage, oval", make(cage=cages, ovality=-.4)
            yield name + "turning pattern", make(pattern="ripple", pattern_amp=2, pattern_twist=1)
        yield "star twist 1", wall(shape="star", star_depth=.4, xy_twist=1)
        yield "star twist -3", wall(shape="star", star_depth=.4, xy_twist=-3)
        yield "silhouette kinks", wall(radius_profile=kinks, shape="square", xy_twist=.3)
        yield "zones that twist", wall(shape="star", zone_overrides=[
            {"t_lo": .2, "t_hi": .5, "blend": .05, "xy_twist": 1, "pattern": "pleats"},
            {"t_lo": .5, "t_hi": .9, "blend": .05, "xy_twist": -1, "pattern": "hammered"}])


PLAIN_TWIST = {"printer", "layer_height", "height", "z_waves", "amp_profile", "points_per_turn",
               "mode", "mesh_id", "scale", "xy_twist"}


def group_sideways(base):
    """Turns that moved sideways under waves: no turn sinks into the plastic
    really under it, none is laid in the air instead, and changes are told."""
    said, refused = 0, []
    body = json.loads(FFD_WAVE)
    for label, b in [("fuzz seed 7054", body)] + list(sideways_cases()):
        label = "sideways: %s: %s" % (b["printer"], label)
        s, j = gen(base, b)
        if s == 400 and "run into plastic already printed" in j["error"]:
            refused.append(label)       # the safe answer, but not the usual one
            continue
        if not T.check(s == 200 or "print floor" in j["error"], label + ": generates",
                       j.get("error")) or s != 200:
            continue
        lh = b.get("layer_height", 0.3)
        deep, line, gaps = ride(Gcode(j["gcode"]).wall())
        T.check(deep <= 0.03, label + ": never into the turn below",
                "%.2f mm at line %d" % (deep, line))
        told = [i for i in j["issues"] if "wall points" in i]
        said += any("run into the turn below" in i for i in told)
        # A plain twist turns the round model on the spot: every turn has one
        # right under it, so a tall gap there can only come from the repair.
        if set(b) == PLAIN_TWIST:
            high = gaps[int(.998 * len(gaps))]
            T.check(high <= 2.3 * lh, label + ": and no strand in the air", "%.2f mm" % high)
    T.check(len(refused) <= 3, "sideways: few walls have to be refused", refused)
    T.check(said >= 30, "sideways: the changed walls say so", said)
    sideways_by_hand()
    s, j = http_json(base + "/api/orca_status")
    if not (j.get("available") or j.get("ok") or j.get("found")):
        T.skip("sideways: walls on a solid base", "OrcaSlicer not found")
        return
    for key, amp in (("trident", .95), ("bambu_a1", 3)):
        for name, k in (("twist and lean", dict(xy_twist=2, spine_mm=12)),
                        ("oval cage", dict(ovality=.3, xy_twist=1, cage=[[1.3, .7] * 3, [.7, 1.3] * 3])),
                        ("wave twist", dict(z_twist=2, shape="star", star_depth=.3))):
            b = dict({"printer": key, "radius": 18, "height": 16, "hybrid_base_height": 4,
                      "z_waves": 9, "amp_profile": [[0, 0], [.3, amp], [1, amp]]}, **k)
            s, j = gen(base, b)
            label = "sideways: %s: %s on a solid base" % (key, name)
            if T.check(s == 200, label + ": generates", j.get("error")):
                deep, line, _g = ride(Gcode(j["gcode"]).wall())
                T.check(deep <= 0.03, label + ": never into the turn below",
                        "%.2f mm at line %d" % (deep, line))


def sideways_by_hand():
    """paths.settle_wall() on walls whose right answer is known."""
    from trident_gcode.paths import settle_wall
    ppt, lh, r = 240, 0.3, 20.0

    def wall(turn=0.0, hop=0.0, amp=1.0, waves=9, turns=30):
        """Rings that rotate ``turn`` points a turn and take the wave along,
        with every tenth stretch ``hop`` mm further out on odd turns."""
        xs, ys, zs = [], [], []
        for i in range(turns * ppt):
            a = 2 * math.pi * (i % ppt + turn * i / ppt) / ppt
            out = r + (hop if i // ppt % 2 and i % ppt // 24 % 2 else 0)
            xs.append(out * math.cos(a))
            ys.append(out * math.sin(a))
            zs.append(lh * i / ppt + min(1, i / ppt * .1) * amp * math.sin(
                waves * 2 * math.pi * (i % ppt) / ppt))
        return xs, ys, zs

    def settle(w):
        return settle_wall(*w, w[2], ppt, lh, 0.45, surface_z=min(w[2]))
    T.check(settle(wall()) is None, "settle: a wall that stays in place is left alone")
    T.check(settle(wall(turn=7, amp=0)) is None, "settle: so is one that turns without waves")
    T.check(settle(wall(turn=.05)) is None, "settle: so is one that turns too little to matter")
    for turn, hop in ((7, 0), (-7, 0), (7, .3), (2, 2.0), (-3, 1.0)):
        w = wall(turn, hop)
        got = settle(w)
        label = "settle: %+d points a turn, %g mm hops: " % (turn, hop)
        if not T.check(got is not None, label + "is laid out anew"):
            continue

        def steepest(zs):
            return max(abs(zs[i] - zs[i - 1]) / max(math.dist(
                (w[0][i], w[1][i]), (w[0][i - 1], w[1][i - 1])), 1e-9) for i in range(1, len(zs)))
        T.check(steepest(got.zs) <= 1.05 * steepest(w[2]), label + "no cliff in the strand",
                (steepest(got.zs), steepest(w[2])))
        T.check(settle((w[0], w[1], got.zs)) is None, label + "the result is safe itself")
        T.check(got.worst <= 2.5, label + "stays near the design", got.worst)


def group_known(base):
    """Confirmed bugs that wait for a decision, one reproduction each."""
    def still(bug, label, detail):
        if bug:
            T.skip(label, "KNOWN BUG, still there: %s" % (detail,))
        else:
            T.check(True, label)
    stl = {"mode": "mesh_texture", "mesh_id": "cylinder", "printer": "trident", "height": 15}
    g = Gcode(gen(base, dict(stl, ovality=0.3))[1]["gcode"])
    drag = max(m.xy for m in g.moves if m.e > 0 and "wall" in m.sec)
    still(drag > 3, "STL wall with ovality starts on its base", "%.1f mm strand" % drag)
    g = Gcode(gen(base, dict(stl, printer="bambu_a1", base_layers=0))[1]["gcode"])
    z = min(m.z for m in g.wall())
    still(z > 0.3, "STL wall without a base: first layer pressed on the plate", "Z %.3f" % z)
    a = {"printer": "bambu_a1", "radius": 20, "height": 10, "base_layers": 0, "loop_per_turn": 20}
    plain = gen(base, a)[1]["gcode"]
    quiet = [k for k, v in (("spine_mm", 15), ("ovality", 0.3), ("pattern", "vwave"),
                            ("fan_off_layers", 9), ("width_profile", [[0, 1], [1, 1.8]]))
             for j in [gen(base, dict(a, **{k: v}))[1]] if j["gcode"] == plain and not j["issues"]]
    still(quiet, "loop fabric says which settings it ignores", quiet)
    j = gen(base, {"printer": "bambu_a1", "radius": 20, "height": 5, "print_speed": 90,
                   "line_width": 1.2, "layer_height": 0.6})[1]
    still(j["stats"]["max_flow"] > 35 and not j["issues"], "no filament chosen: an impossible flow "
          "is reported", "%.0f mm3/s, no warning" % j["stats"]["max_flow"])
    b = any_design(random.Random("fuzz-1451"), sorted(LIMITS))
    j = gen(base, b)[1]
    air = unsupported([m for m in Gcode(j["gcode"]).moves if m.e > 0 and m.xy > 0])
    still(air > 0.06 and "unsupported" not in " ".join(j["issues"]), "a wall in mid-air is reported "
          "with a base under it too", "%.0f%% of the wall, no warning" % (100 * air))
    from web_harness import Stl
    _s, _h, raw = http(base + "/api/export_stl", dict(stl, mesh_id=MESH["cylinder"]), H)
    m = Stl(raw)
    still(abs(m.hi[2] - m.lo[2] - 15) > 1, "STL export has the height that is printed",
          "%.1f mm for a 15 mm print" % (m.hi[2] - m.lo[2]))


def group_stitches(base):
    """Loop fabric near the plate and with waved rows: a stitch goes no deeper
    than its own design needs, and still touches what it hangs on."""
    A = {"radius": 20, "height": 9, "base_layers": 0, "loop_per_turn": 20}

    def make(**k):
        s, j = gen(base, dict(A, **k))
        if s != 200:
            T.check(False, "stitches: %s generates" % k, j.get("error"))
            return None, []
        return j, Gcode(j["gcode"]).moves

    for key in ("trident", "bambu_a1", "creality_ender3", "creality_k1"):
        bad = []
        for lh in (0.2, 0.3, 0.6):
            for cuff in (1, 2, 4):
                for up in (0.8, 3.5):
                    j, moves = make(printer=key, layer_height=lh, loop_cuff=cuff, loop_up=up,
                                    loop_row=0.5)
                    if not j:
                        continue
                    start = next(m.line for m in moves if m.sec.startswith("anchor cuff"))
                    low = min(m.z for m in moves if m.e > 0 and m.line >= start)
                    row1 = min(m.z for m in moves if m.sec.startswith("loop fabric") and m.e > 0)
                    ring = min(m.z for m in moves if m.sec.startswith("anchor cuff"))
                    if low < ring - 1e-3 or row1 > ring + cuff * lh + 0.01:
                        bad.append((lh, cuff, up, low, row1))
        T.check(not bad, key + ": over any cuff the stitches stay above the first layer and reach "
                "the cuff", bad[:3])
    said = "rows follow each other's wave"
    for key in ("trident", "bambu_a1", "bambu_x1c", "creality_ender3_s1"):
        P = machine(key, INFO[key])
        for mode in ("dip", "spike"):
            deep, air, quiet = [], [], []
            for row, up in ((0.5, 0.9), (0.6, 1.0), (1.3, 1.6), (2.5, 3.5)):
                flat = None
                for wave, waves, turn in ((0, 9, 20), (0.05, 9, 20), (0.4, 12, 20), (1.2, 3, 40),
                                          (3, 12, 20), (3, 40, 9)):
                    b = dict(printer=key, loop_mode=mode, loop_row=row, loop_up=up, loop_waves=waves,
                             loop_wave_amp=wave, loop_per_turn=turn)
                    j, moves = make(**b)
                    if not j:
                        continue
                    note = [i for i in j["issues"] if said in i]
                    d, line = stitch_depth([m for m in moves if m.sec])
                    if not wave:
                        flat = d
                    # Rows that follow: as deep as without a wave. Crossing: harmless.
                    # A spike stands on the row below: no wave drives it in.
                    most = max(0.25, flat) + 0.15 if note else 0.15 + stitch_hook(b, P)
                    if mode == "spike":
                        most = flat + 0.2
                    if d > most:
                        deep.append((row, up, wave, waves, round(d, 2), line))
                    share = j["stats"]["unsupported_moves"] / len(moves)
                    if wave and note and share > 0.03:
                        air.append((row, up, wave, waves, round(share, 3)))
                    if wave > 1 and P["amp"] > 2 and not any("reduced from" in i for i in note):
                        if wave > 2:
                            quiet.append((row, up, wave, waves))
                    if P["amp"] <= 1 and note and mode == "dip":
                        quiet.append((row, up, wave, "changed without need"))
            T.check(not deep, "%s, %s: a waved row goes no deeper into the one below" % (key, mode),
                    deep[:4])
            T.check(not air, "%s, %s: waved rows rest on the row below" % (key, mode), air[:4])
            T.check(not quiet, "%s, %s: a reduced wave is reported" % (key, mode), quiet[:4])


def group_seams(base):
    """Where a turn closes on its own start: the last stitch of a row must not
    climb up through the row's first one, and a lifted STL wall has no step."""
    for key in ("bambu_a1", "bambu_p2s", "trident", "creality_k1"):
        P = machine(key, INFO[key])
        deep, loose = [], []
        for turn, radius, k in ((42, 32, {}), (48, 12, {}), (20, 20, {}), (9, 14, {}),
                                (39, 10.4, {"shape": "star", "star_points": 7, "star_depth": 0.43}),
                                (30, 18, {"shape": "square", "xy_twist": 0.3}),
                                (24, 20, {"loop_wave_amp": 3, "loop_waves": 5})):
            for align in ("column", "stagger"):
                for row, up in ((2.5, 3.5), (0.5, 1.4)):
                    b = dict(k, printer=key, radius=radius, height=8, base_layers=0, loop_mode="dip",
                             loop_per_turn=turn, loop_align=align, loop_row=row, loop_up=up)
                    s, j = gen(base, b)
                    tag = (turn, radius, align, row, up)
                    if s != 200:
                        deep.append(tag + (j.get("error"),))
                        continue
                    moves = [m for m in Gcode(j["gcode"]).moves if m.sec]
                    # Row 0 hooks into the solid cuff on purpose: look above it.
                    # Only the first and the last stitch, or the rows under
                    # them hide what the two do to each other. Short stitches
                    # (up to 1.1 mm) may cross as deep as row 0 hooks: 0.8 mm.
                    rows = [m for m in moves if m.sec.startswith("row ")]
                    for r in (1, 2, 3):
                        ring = [m for m in rows if m.sec.startswith("row %d/" % r) and m.e > 0]
                        if "loop_wave_amp" in k or not ring:
                            continue
                        n = len(ring) // turn
                        d, line = under_strand(ring[-n:], ring[:n])
                        # The strand up from the row below is part of that
                        # row, and hooking into it is what holds the fabric.
                        top = min(P["amp"], 1.6)
                        pitch = max(0.5, min(row, top - 0.3))
                        hook = max(pitch + 0.3, min(up, top)) - pitch
                        if d > (hook + 0.15 if P["amp"] > 1.2 else 0.8):
                            deep.append(tag + (r, round(d, 2), line))
                    # The last stitch still goes as low as the rest and closes the row.
                    if "loop_wave_amp" in k:
                        continue
                    first = [m for m in rows if m.sec.startswith("row 1/") and m.e > 0]
                    n = len(first) // turn
                    if abs(min(m.z for m in first[-n:]) - min(m.z for m in first)) > 0.02:
                        loose.append(tag)
        T.check(not deep, key + ": the last stitch of a row never climbs through the first", deep[:4])
        T.check(not loose, key + ": and it still hooks as deep as the others", loose[:4])
    for key in ("trident", "bambu_a1", "creality_ender3"):
        bad = []
        for what, cage in (("lift", [[[0, 0, 0]] * 6, [[0, 0, 2.5]] * 6]),
                           ("lift the middle", [[[0, 0, 0]] * 6, [[0, 0, 1]] * 6, [[0, 0, 0]] * 6]),
                           ("grow", [[[0, 0, 0]] * 6, [[4, 0, 1]] * 6])):
            for lh in (0.2, 0.4):
                s, j = gen(base, dict(printer=key, mode="mesh_texture", mesh_id="cylinder", scale=.6,
                                      height=8, waves=0, z_waves=0, layer_height=lh,
                                      point_ffd={"cage": cage, "strength": 1}))
                if s != 200:
                    bad.append((what, lh, j.get("error")))
                    continue
                wall = [m for m in Gcode(j["gcode"]).wall() if m.e > 0 and m.xy > 0]
                step = max((abs(m.z - m.z0), m.line) for m in wall[1:])
                if step[0] > 0.015:
                    bad.append((what, lh, round(step[0], 3), step[1]))
        T.check(not bad, key + ": an STL wall lifted by Point Edit climbs without a step", bad[:4])


def group_brim(base):
    """The brim lies flat on the plate at first-layer height, printed before
    the base beside it, and is reached and left without crossing anything low."""
    MODES = (("wall", {"radius": 20}), ("star", {"radius": 20, "shape": "star", "star_depth": 0.4}),
             ("square", {"radius": 20, "shape": "square"}),
             ("STL", {"mode": "mesh_texture", "mesh_id": "cylinder", "scale": 0.5}),
             ("surface", {"mode": "surface", "surface": "dome", "surface_amp": 2, "radius": 20}))
    for key in ("trident", "bambu_a1", "creality_ender3"):
        for name, body in MODES:
            bad = []
            for solid, loops, style, lh in ((1, 1, "spiral", 0.3), (2, 5, "concentric", 0.2),
                                            (5, 2, "spiral", 0.2)):
                b = dict(body, printer=key, height=3, z_waves=0, base_layers=solid,
                         brim=loops, base_style=style, layer_height=lh)
                s, j = gen(base, b)
                if s != 200:
                    bad.append((solid, loops, style, j.get("error")))
                    continue
                moves = Gcode(j["gcode"]).moves
                start = next(i for i, m in enumerate(moves) if m.sec.startswith("move to"))
                moves = moves[start:]
                laid = [m for m in moves if m.e > 0 and m.xy > 0 and "base" in m.sec]
                first = min(m.z for m in laid)
                n = next((i for i, m in enumerate(laid) if m.z > first + 1e-3), len(laid))
                tag = (solid, loops, style)
                if first > lh + 1e-3 or any(m.z < first + 1e-3 for m in laid[n:]):
                    bad.append(tag + ("goes back down to the plate", first))
                depth, line = HeightMap().deepest_hit(
                    moves[:moves.index(laid[-1]) + 300], 0.05 + 0.3 * lh)
                if depth:
                    bad.append(tag + ("%.2f mm deep" % depth, line))
                far = [m.line for m in laid if m.xy > 6]
                low = [m.line for m in moves if m.e <= 0 and m.xy > 2 and min(m.z, m.z0) < 4]
                if far or low:
                    bad.append(tag + ("strand or low travel", far[:2], low[:2]))
                if name == "wall":
                    out = [math.hypot(m.x - INFO[key]["bed"][0] / 2,
                                      m.y - INFO[key]["bed"][1] / 2) for m in laid[:n]]
                    if max(out) < 20 + 0.7 * loops * 0.45 / 0.75:
                        bad.append(tag + ("brim missing", max(out)))
            T.check(not bad, "%s, %s: the brim is flat on the plate" % (key, name), bad[:4])


def group_effects(base):
    """Each control does what it says, measured in the file, and taking the
    value back gives the first file again, byte for byte."""
    A = {"printer": "bambu_a1", "shape": "circle", "radius": 20, "height": 9, "layer_height": 0.3,
         "base_layers": 2, "z_waves": 0, "filament": "PLA"}
    cx = cy = 128.0

    def make(**k):
        j = gen(base, dict(A, **k))[1]
        if "gcode" not in j:
            raise AssertionError("%s: %s" % (k, j.get("error")))
        return Gcode(j["gcode"]), j

    def polar(m):
        return math.hypot(m.x - cx, m.y - cy), math.atan2(m.y - cy, m.x - cx)

    def part(g, lo, hi):
        """Wall moves between two heights (share of the design height)."""
        w = g.wall()
        z0 = w[0].z0
        top = max(m.z for m in w)
        return [m for m in w if m.xy > 0 and lo <= (m.z - z0) / (top - z0) <= hi]

    def rs(ms):
        return [polar(m)[0] for m in ms]

    def bead(ms):
        return sum(m.e for m in ms) * FIL_AREA / sum(m.length for m in ms)

    def peaks(values):
        """How often a closed curve goes up through its own middle."""
        mid = (max(values) + min(values)) / 2
        up = [v > mid for v in values]
        return sum(b and not a for a, b in zip(up, up[1:] + up[:1]))

    def turn(g, t):
        """One whole turn (240 points) of the wall at height share t."""
        w = g.wall()
        i = min(int(t * len(w)), len(w) - 241)
        return w[i:i + 240]

    def near(got, want, tol, label):
        T.near(got, want, tol, "effect: " + label)
    g0, j0 = make()
    near(max(rs(g0.wall())), 20, 0.05, "radius 20")
    near(max(m.z for m in g0.wall()) - g0.wall()[0].z0, 9, 0.35, "height 9")
    near(max(rs(make(radius=27)[0].wall())), 27, 0.05, "radius 27")
    g = make(height=15)[0]
    near(max(m.z for m in g.wall()) - g.wall()[0].z0, 15, 0.35, "height 15")
    w = turn(make(layer_height=0.2)[0], 0.5)
    near(w[-1].z - w[0].z0, 0.2, 0.005, "layer height 0.2: rise in one turn")
    near(bead(part(g0, .3, .9)), 0.45 * 0.3, 0.003, "bead cross-section")
    near(bead(part(make(line_width=0.7)[0], .3, .9)), 0.7 * 0.3, 0.004, "line width 0.7")
    near(max(m.f for m in part(make(print_speed=33)[0], .3, .9)) / 60, 33, 0.1, "speed 33")
    g = make(shape="star", star_points=7, star_depth=0.4)[0]
    w = turn(g, 0.5)
    T.check(peaks(rs(w)) == 7, "effect: 7 star points", peaks(rs(w)))
    T.check(min(rs(w)) < 0.75 * max(rs(w)), "effect: star depth")
    w = turn(make(shape="square")[0], 0.5)
    T.check(peaks(rs(w)) == 4, "effect: square has 4 corners", peaks(rs(w)))

    def tip(g, t):
        w = turn(g, t)
        z = complex(0)
        for m in w:
            r, a = polar(m)
            z += r * complex(math.cos(5 * a), math.sin(5 * a))
        return math.atan2(z.imag, z.real) / 5
    star = dict(shape="star", star_points=5, star_depth=0.3)
    for tw in (0.1, -0.1):
        g = make(xy_twist=tw, **star)[0]
        near(math.degrees(tip(g, 0.8) - tip(g, 0.2)), 360 * tw * 0.6, 1.5, "twist %g" % tw)
    g = make(radius_profile=[[0, 1], [1, 0.7]])[0]
    near(rs(g.wall())[-1], 14, 0.3, "silhouette 0.7 at the top")
    near(rs(g.wall())[0], 20, 0.3, "silhouette 1 at the bottom")
    g = make(width_profile=[[0, 1], [1, 1.6]])[0]
    near(bead(part(g, .95, 1)) / bead(part(g0, .95, 1)), 1.58, 0.05, "width curve 1.6 at the top")
    w = turn(make(ovality=0.2)[0], 0.5)
    near((max(m.x for m in w) - min(m.x for m in w)) / (max(m.y for m in w) - min(m.y for m in w)),
         1.2 / 0.8, 0.02, "oval 0.2")
    w = turn(make(spine_mm=4, spine_deg=90)[0], 0.96)
    near(sum(m.y for m in w) / len(w) - cy, 4, 0.5, "lean 4 mm to 90 degrees")
    near(sum(m.x for m in w) / len(w) - cx, 0, 0.1, "lean: nothing sideways")
    g = make(cage=[[1.0] * 6, [1.25] * 6])[0]
    near(rs(g.wall())[-1], 25, 0.3, "cage 1.25 at the top")
    for name in PATTERNS:
        w = turn(make(pattern=name, pattern_amp=1.5, pattern_waves=9, pattern_bands=3)[0], 0.63)
        T.check(0.3 < max(rs(w)) - min(rs(w)) <= 3.1 or name == "hwave"
                and max(abs(r - 20) for r in rs(w)) > 0.2, "effect: pattern " + name,
                (max(rs(w)), min(rs(w))))
    g = make(pattern="vwave", pattern_amp=1.5, pattern_waves=9)[0]
    T.check(peaks(rs(turn(g, 0.5))) == 9, "effect: 9 pattern waves", peaks(rs(turn(g, 0.5))))
    g = make(z_waves=6, amp_profile=[[0, 0], [0.5, 0.5], [1, 0.5]], height=20)[0]
    w = turn(g, 0.8)
    flat = [m.z - 0.3 * i / 240 for i, m in enumerate(w)]
    near((max(flat) - min(flat)) / 2, 0.5, 0.02, "wave height 0.5")
    T.check(peaks(flat) == 6, "effect: 6 waves around", peaks(flat))
    for loops in (1, 4):
        g = make(brim=loops)[0]
        low = [m for m in g.moves if m.e > 0 and "base" in m.sec and m.z < 0.3]
        near((max(rs(low)) - 20) / (0.45 / 0.75 * 1.25), loops, 0.35, "brim %d: loops out" % loops)
    g = make(skirt=2)[0]
    ring = rs([m for m in g.moves if m.e > 0 and m.xy > 0 and "skirt" in m.sec])
    T.check(min(ring) > 22.5 and max(ring) - min(ring) > 0.4, "effect: 2 skirt loops, clear of "
            "the part", (min(ring), max(ring)))
    for n in (0, 1, 3):
        g = make(base_layers=n)[0]
        inner = {round(m.z, 1) for m in g.moves if m.e > 0 and m.xy > 0 and 2 < polar(m)[0] < 15}
        T.check(len(inner) == n or n > 1 and len(inner) >= n, "effect: %d base layers" % n, inner)
        near(g.wall()[0].z0, 0.225 + 0.3 * max(0, n - 1), 0.02, "%d base layers: wall start" % n)
    a, b = make(base_style="spiral")[0], make(base_style="concentric")[0]
    near(sum(m.e for m in b.moves) / sum(m.e for m in a.moves), 1, 0.03,
         "concentric base: the same plastic")
    for sq in (0.5, 1.0):
        near(min(m.z for m in make(squish=sq)[0].moves if m.e > 0 and "base" in m.sec), 0.3 * sq,
             0.001, "squish %g" % sq)
    near(min(m.z for m in make(first_layer_height=0.2)[0].moves if m.e > 0 and "base" in m.sec),
         0.2, 0.001, "first layer height 0.2")
    near(max(m.f for m in g0.moves if m.e > 0 and "base" in m.sec and m.z < 0.2251) / 60, 18, 0.01,
         "first layer speed 18")

    def pulls(g):
        last = max(m.line for m in g.wall())
        return [m for m in g.moves if m.e < 0 and m.line >= last]
    p = pulls(make(retraction_length=2.5, retraction_speed=35)[0])
    near(p[0].e, -2.5, 0.001, "retraction 2.5")
    near(p[0].f / 60, 35, 0.1, "retraction speed 35")
    g = make(unretract_speed=22, retraction_length=1.5)[0]
    back = [m for m in g.moves if abs(m.e - 1.5) < 1e-6 and m.xy == 0]
    T.check(back and abs(back[0].f / 60 - 22) < 0.1, "effect: unretract speed 22", back[:1])
    p = pulls(make(wipe_enabled=True, wipe_distance=2, retract_before_wipe=30,
                   retraction_length=1)[0])
    near(sum(m.xy for m in p if m.e < 0), 2, 0.02, "wipe 2 mm")
    near(p[0].e, -0.3, 0.001, "30 % of the retraction before the wipe")
    near(sum(m.e for m in p[:2]), -1, 0.001, "wipe: the whole retraction is kept")
    for hop in (2, 9):
        g = make(travel_clearance=hop)[0]
        go = next(m for m in g.moves if m.xy > 1 and "move to" in m.sec)
        near(go.z, 0.225 + hop, 0.01, "travel height %g" % hop)
    wide = dict(radius_profile=[[0, 1], [1, 1.5]])
    T.check(bead(part(make(overhang_flow_k=1, **wide)[0], .3, .9))
            > 1.02 * bead(part(make(**wide)[0], .3, .9)), "effect: more flow on an overhang")
    deep = dict(shape="star", star_points=5, star_depth=0.6)
    w = turn(make(radius_speed_comp=True, **deep)[0], 0.6)
    lo, hi = min(w, key=lambda m: polar(m)[0]), max(w, key=lambda m: polar(m)[0])
    T.check(lo.f < 0.8 * hi.f, "effect: slower at a small radius", (lo.f, hi.f))
    near(max(m.f for m in w), max(m.f for m in turn(make(**deep)[0], 0.6)), 1,
         "speed by radius: never faster")
    g = make(fan_min=0.2, fan_max=0.9, **wide)[0]
    fans = [a["S"] / 255 for _n, c, a, _l in g.cmds if c == "M106"]
    T.check(fans and min(fans) >= 0.19 and 0.2 < max(fans) <= 0.91, "effect: fan follows the overhang",
            fans[:5])
    ffd = [[[1.5, 0, 0]] * 6] * 4
    w = turn(make(point_ffd={"cage": ffd, "strength": 1})[0], 0.5)
    near(sum(m.x for m in w) / len(w) - cx, 1.5, 0.15, "point cage moved 1.5 mm")
    push = {"amp_mm": 1.0, "strength": 1}
    near(max(rs(turn(make(point_radial_push=push)[0], 0.5))), 21, 0.05, "radial push 1 mm")
    near(rs(turn(make(point_radial_push=push, point_protection={"protect_bottom": 0.3})[0],
                 0.1))[0], 20, 0.05, "protected bottom stays")
    w = turn(make(point_radial_push=push, point_mask={"channel": "stripes_v", "scale_u": 8,
                                                      "scale_v": 4})[0], 0.5)
    T.check(min(rs(w)) < 20.2 and max(rs(w)) > 20.8, "effect: mask limits the push",
            (min(rs(w)), max(rs(w))))
    ribs = dict(pattern="vwave", pattern_amp=1.5, pattern_waves=20)
    a, b = turn(make(**ribs)[0], 0.5), turn(make(point_smooth={"iterations": 12, "strength": 2},
                                                 **ribs)[0], 0.5)
    T.check(max(rs(b)) - min(rs(b)) < 0.97 * (max(rs(a)) - min(rs(a))), "effect: smooth flattens",
            (max(rs(b)) - min(rs(b)), max(rs(a)) - min(rs(a))))
    g = make(zone_overrides=[{"t_lo": 0.4, "t_hi": 0.7, "blend": 0.02, "pattern": "vwave",
                              "pattern_amp": 1.5}])[0]
    near(max(rs(part(g, .1, .3))), 20, 0.05, "zone: plain below it")
    T.check(max(rs(part(g, .5, .6))) > 20.8, "effect: zone: pattern inside it")
    near(max(rs(part(g, .85, .95))), 20, 0.05, "zone: plain above it")
    T.check(make()[1]["gcode"] == j0["gcode"], "effect: after all of these, the first request "
            "gives the first file again")


def group_fan(base):
    """The fan starts after exactly the number of layers asked for."""
    for solid in (0, 1, 2, 3):
        plain = gen(base, {"printer": "bambu_a1", "radius": 20, "height": 6, "z_waves": 0,
                           "base_layers": solid})[1]["gcode"]
        T.check(plain == gen(base, {"printer": "bambu_a1", "radius": 20, "height": 6, "z_waves": 0,
                                    "base_layers": solid, "fan_off_layers": 0})[1]["gcode"],
                "%d base layers: 0 is the same as not asking" % solid)
        for ask in (1, 2, 3, 5):
            j = gen(base, {"printer": "bambu_a1", "radius": 20, "height": 6, "z_waves": 0,
                           "base_layers": solid, "fan_off_layers": ask, "fan_min": 0.4,
                           "fan_max": 0.4})[1]
            g = Gcode(j["gcode"])
            on = next(n for n, c, a, _l in g.cmds if c == "M106" and a.get("S", 0) > 0)
            T.check(all(a.get("S") == 102 for n, c, a, _l in g.cmds if c == "M106"),
                    "%d base layers, fan off for %d: 40%% when it comes" % (solid, ask))
            # Turns of wall (and of the flat first ring) laid before it, by angle.
            turn = sum(abs(math.remainder(math.atan2(m.y - 128, m.x - 128)
                                          - math.atan2(m.y0 - 128, m.x0 - 128), 2 * math.pi))
                       for m in g.moves if m.e > 0 and m.line < on
                       and ("wall" in m.sec or "priming" in m.sec)) / (2 * math.pi)
            T.near(turn, max(0, ask - solid), 0.02,
                   "%d base layers, fan off for %d: turns without fan" % (solid, ask))


ONE_SERVER = {"effects": group_effects, "fan": group_fan, "sessions": group_sessions,
              "printers": group_printers, "imported": group_imported, "errors": group_errors,
              "guards": group_guards, "report": group_report,
              "stream": group_stream, "export": group_export, "cli": group_cli,
              "orca": group_orca, "stitches": group_stitches, "seams": group_seams,
              "brim": group_brim,
              "sideways": group_sideways, "known": group_known}


def pool_init(q, opt):
    global OPT
    OPT = opt
    worker_start(q)


def one_group(name):
    """Run a group in a worker and hand its lines back."""
    import io
    import contextlib
    global T
    T = Checks()
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        try:
            ONE_SERVER[name](BASE)
        except Exception:
            import traceback
            T.check(False, name + ": the group ran to its end", traceback.format_exc()[-900:])
    return name, buf.getvalue(), T.failed, T.passed, T.skipped


def main():
    global OPT
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--only", default=",".join(list(KINDS) + list(ONE_SERVER)))
    ap.add_argument("--n", type=int, default=200, help="random requests per kind")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--jobs", type=int, default=6)
    ap.add_argument("--body", help="judge the one request in this JSON file")
    OPT = ap.parse_args()
    wrong = set(OPT.only.split(",")) - set(KINDS) - set(ONE_SERVER)
    if wrong:           # nothing run must not look like nothing wrong
        ap.error("no such group: %s (there are %s)" % (
            ", ".join(sorted(wrong)), ", ".join(list(KINDS) + list(ONE_SERVER))))
    t0 = time.time()
    servers = start_servers(OPT.jobs)
    try:
        run_all(servers)
        for srv in servers:
            out = srv.output()
            T.check("Traceback" not in out, "port %d: no traceback in the server's log" % srv.port,
                    out[-900:])
    finally:
        stop_servers(servers)
    return T.summary(time.time() - t0)


def run_all(servers):
    import multiprocessing as mp
    q = mp.Queue()
    for srv in servers:
        q.put(srv.base)
    if OPT.body:
        worker_start(q)
        with open(OPT.body) as f:
            status, bad = run_one(json.load(f))
        T.check(status == 200 and not bad, OPT.body, (status, bad))
        return
    names = OPT.only.split(",")
    with mp.Pool(len(servers), pool_init, (q, OPT)) as pool:
        waiting = [pool.apply_async(one_group, (n,)) for n in names if n in ONE_SERVER]
        for kind in [n for n in names if n in KINDS]:
            fails, refused = {}, 0
            for seed, how, bad, body in pool.imap_unordered(
                    job, [(kind, s) for s in range(OPT.seed, OPT.seed + OPT.n)]):
                refused += how == "refused"
                for code, detail in bad[:1]:
                    fails.setdefault(code, []).append((len(json.dumps(body)), seed, detail, body))
            label = "%s: %d random requests, seeds %d-%d" % (kind, OPT.n, OPT.seed,
                                                             OPT.seed + OPT.n - 1)
            T.check(refused < (0.9 if kind == "broken" else 0.4) * OPT.n,
                    label + ", enough of them printed", refused)
            T.check(not fails, label + ": every file holds")
            for code, l in sorted(fails.items()):
                _n, seed, detail, body = min(l, key=lambda x: x[0])
                T.check(False, "%s: %s (%d x)" % (kind, code, len(l)),
                        "seed %d %s\n      %s" % (seed, detail, json.dumps(body)))
        for w in waiting:
            name, text, failed, passed, skipped = w.get()
            print("\n== %s" % name)
            print(text, end="")
            T.failed += failed
            T.passed += passed
            T.skipped += skipped
        pool.close()
        pool.join()


if __name__ == "__main__":
    sys.exit(main())
