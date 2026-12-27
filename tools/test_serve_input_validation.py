#!/usr/bin/env python3
"""Tests for serve.py's server-side numeric input validation (SPEC A items 1-5).

Plain ``python tools/test_serve_input_validation.py``: prints PASS/FAIL per
case, exits non-zero on any failure. Mirrors tools/test_serve_limits.py's
style.

Background: none of these fields were validated server-side before -- only
the browser's own <input min/max> kept them sane, and CLAUDE.md is explicit
that a server clamp must be AT LEAST as strict as the UI's, because a raw
HTTP client bypasses the browser entirely. scratchpad/probe1.py (not part of
this repo) demonstrated the holes this file locks down: layer_height=0 threw
ZeroDivisionError -> HTTP 500, layer_height=0.01 hung the process for 20+
seconds, print_speed<=0 generated tens of thousands of F0/negative-F moves
with issues == [], and so on.

Each case below has a matching "teeth" assertion: a normal, in-range request
must still generate cleanly, so a clamp that is too aggressive fails just as
loudly as one that is missing.
"""
from __future__ import annotations

import io
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import serve

_FAILURES: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    if cond:
        print(f"PASS  {label}")
    else:
        print(f"FAIL  {label}  {detail}")
        _FAILURES.append(label)


def _base_body(**extra):
    body = {"shape": "circle", "radius": 30, "height": 30, "layer_height": 0.3}
    body.update(extra)
    return body


def _rejects(fn, body, needle=None):
    try:
        fn(body)
        return False, "no exception raised"
    except ValueError as e:
        if needle and needle not in str(e):
            return False, f"wrong message: {e}"
        return True, str(e)
    except Exception as e:
        return False, f"wrong exception type {type(e).__name__}: {e}"


def _generates(fn, body):
    try:
        r = fn(body)
        return True, r
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


# ---------------------------------------------------------------------------
# 1. Numeric field validation, generate_design (parametric).
# ---------------------------------------------------------------------------
def test_layer_height():
    for bad in (0, -0.3):
        ok, detail = _rejects(serve.generate_design, _base_body(layer_height=bad),
                              "layer_height")
        check(ok, f"layer_height={bad} rejected", detail)

    # Out-of-range but positive -> clamped, not rejected, and fast (the
    # original hole: 0.01 ran 500k+ lines and 20+ seconds).
    import time
    t0 = time.time()
    ok, r = _generates(serve.generate_design, _base_body(layer_height=0.01, height=20))
    dt = time.time() - t0
    check(ok, "layer_height=0.01 clamped up, not rejected", r if not ok else "")
    # The line count is the real guard; wall time depends on how busy the PC
    # is, so its limit is only the original hole's 20 s.
    n_lines = r["gcode"].count("\n") if ok else 0
    ok2, r2 = _generates(serve.generate_design,
                         _base_body(layer_height=serve.LAYER_HEIGHT_MIN, height=20))
    check(ok and ok2 and n_lines == r2["gcode"].count("\n") and n_lines < 150000,
          "layer_height=0.01 builds exactly what the minimum layer height builds",
          "%d lines" % n_lines)
    check(dt < 20.0, "layer_height=0.01 clamped FAST (no 500k-line build)",
          f"{dt:.1f}s")

    ok, r = _generates(serve.generate_design, _base_body(layer_height=3))
    check(ok, "layer_height=3 clamped down, not rejected", r if not ok else "")

    # Teeth: an ordinary in-range value still generates.
    ok, r = _generates(serve.generate_design, _base_body(layer_height=0.3))
    check(ok, "layer_height=0.3 (in range) generates cleanly", r if not ok else "")


def test_print_speed():
    for bad in (-40, 0):
        ok, detail = _rejects(serve.generate_design, _base_body(print_speed=bad),
                              "print_speed")
        check(ok, f"print_speed={bad} rejected", detail)
    ok, r = _generates(serve.generate_design, _base_body(print_speed=40))
    check(ok, "print_speed=40 (in range) generates cleanly", r if not ok else "")
    # Clamped, not rejected, for an absurdly high in-range-sign value.
    ok, r = _generates(serve.generate_design, _base_body(print_speed=99999))
    check(ok, "print_speed=99999 clamped down, not rejected", r if not ok else "")
    if ok:
        check("F0" not in r["gcode"] and " F-" not in r["gcode"],
              "clamped print_speed never emits a bad F token")


def test_line_width():
    for bad in (-0.5, 0):
        ok, detail = _rejects(serve.generate_design, _base_body(line_width=bad),
                              "line_width")
        check(ok, f"line_width={bad} rejected", detail)
    ok, r = _generates(serve.generate_design, _base_body(line_width=5))
    check(ok, "line_width=5 clamped down, not rejected", r if not ok else "")
    ok, r = _generates(serve.generate_design, _base_body())  # line_width omitted -> auto
    check(ok, "line_width omitted (auto) still generates cleanly", r if not ok else "")


def test_radius_and_height():
    for bad in (-20, 0):
        ok, detail = _rejects(serve.generate_design, _base_body(radius=bad), "radius")
        check(ok, f"radius={bad} rejected", detail)
    for bad in (-10, 0):
        ok, detail = _rejects(serve.generate_design, _base_body(height=bad), "height")
        check(ok, f"height={bad} rejected", detail)
    # No UI ceiling on radius/height -- the safe-area / z_max checks are the
    # real limit, and they must still fire for something genuinely too big
    # (this is why radius/height have NO upper clamp in _num()).
    ok, detail = _rejects(serve.generate_design, _base_body(radius=300),
                          "safe print area")
    check(ok, "radius=300 still refused by the FOOTPRINT check (no upper "
              "clamp swallowed it)", detail)


def test_base_brim_skirt_clamped():
    ok, r = _generates(serve.generate_design,
                       _base_body(base_layers=500, height=20))
    check(ok, "base_layers=500 clamped, not rejected", r if not ok else "")
    ok, r = _generates(serve.generate_design, _base_body(brim=500))
    check(ok, "brim=500 clamped, not rejected", r if not ok else "")
    ok, r = _generates(serve.generate_design, _base_body(skirt=500))
    check(ok, "skirt=500 clamped, not rejected", r if not ok else "")


def test_z_and_pattern_fields_clamped():
    ok, r = _generates(serve.generate_design,
                       _base_body(z_waves=-4, amp_profile=[[0, 0.5], [1, 0.5]]))
    check(ok, "z_waves=-4 clamped up, not rejected", r if not ok else "")
    ok, r = _generates(serve.generate_design,
                       _base_body(pattern="vwave", pattern_waves=100000, height=15))
    check(ok, "pattern_waves=100000 clamped, not rejected", r if not ok else "")
    ok, r = _generates(serve.generate_design, _base_body(pattern_bands=-9))
    check(ok, "pattern_bands=-9 clamped, not rejected", r if not ok else "")
    ok, r = _generates(serve.generate_design, _base_body(xy_twist=-99, z_twist=99))
    check(ok, "xy_twist/z_twist extreme values clamped, not rejected",
          r if not ok else "")


def test_first_layer_height_negative_is_absent_not_error():
    ok, r = _generates(serve.generate_design, _base_body(first_layer_height=-1))
    check(ok, "first_layer_height=-1 is treated as absent, not rejected",
          r if not ok else "")


# ---------------------------------------------------------------------------
# 2. Defense in depth: GcodeWriter._move rejects F <= 0 directly.
# ---------------------------------------------------------------------------
def test_gcodewriter_rejects_nonpositive_feedrate():
    from trident_gcode.gcode import GcodeWriter
    from trident_gcode.profile import TRIDENT

    w = GcodeWriter(profile=TRIDENT, line_width=0.45, layer_height=0.3,
                    print_speed=40.0)
    w._x, w._y, w._z, w._has_position = 100.0, 100.0, 0.3, True
    try:
        w._move(105.0, 100.0, 0.3, e=1.0, speed=0.0, comment=None)
        check(False, "GcodeWriter._move rejects speed=0 (F0)",
              "no exception raised")
    except ValueError as e:
        check("greater than 0" in str(e), "GcodeWriter._move rejects speed=0 (F0)",
              str(e))
    try:
        w._move(110.0, 100.0, 0.3, e=1.0, speed=-40.0, comment=None)
        check(False, "GcodeWriter._move rejects a negative speed",
              "no exception raised")
    except ValueError as e:
        check("greater than 0" in str(e), "GcodeWriter._move rejects a negative speed",
              str(e))
    # Teeth: a normal positive speed still emits.
    w._move(115.0, 100.0, 0.3, e=1.0, speed=40.0, comment=None)
    check(any(" F2400" in ln for ln in w._lines),
          "a normal positive speed still emits an ordinary F token",
          w._lines[-3:])


def _max_emitted_z_rate(gcode):
    """(peak Z-rate mm/s, moves within 1% of that peak) recomputed from the
    EMITTED text -- the F the firmware actually reads -- not the writer's
    internal float, with G90/G91 tracked."""
    import re
    x = y = z = 0.0
    f = 0.0
    absolute = True
    rates = []
    for line in gcode.splitlines():
        up = line.split(";", 1)[0].strip().upper()
        if up.startswith("G91"):
            absolute = False
            continue
        if up.startswith("G90"):
            absolute = True
            continue
        if not re.match(r"G[01]\s", up):
            continue
        nx, ny, nz = x, y, z
        for tok in up.split()[1:]:
            try:
                v = float(tok[1:])
            except ValueError:
                continue
            if tok[0] == "X":
                nx = v if absolute else x + v
            elif tok[0] == "Y":
                ny = v if absolute else y + v
            elif tok[0] == "Z":
                nz = v if absolute else z + v
            elif tok[0] == "F":
                f = v
        dist = ((nx - x) ** 2 + (ny - y) ** 2 + (nz - z) ** 2) ** 0.5
        if dist > 0 and f > 0:
            rates.append((f / 60.0) * abs(nz - z) / dist)
        x, y, z = nx, ny, nz
    peak = max(rates) if rates else 0.0
    return peak, sum(1 for r in rates if r >= 0.99 * peak)


def test_emitted_feedrate_never_exceeds_z_limit():
    """Every F is rounded DOWN, so a Z-clamped feedrate can never round back
    up past max_z_velocity. Found live: a Z-clamped 1841.6 mm/min printed as
    F1842 asked an Ender 3 for 5.005 mm/s against its 5.0 limit, and two
    regression references carried 25.004 mm/s on the Trident's 25.0."""
    from trident_gcode.gcode import _feedrate_word
    check(_feedrate_word(1841.6) == 1841, "a fractional feedrate rounds down, never up",
          str(_feedrate_word(1841.6)))
    check(_feedrate_word(2399.9999999997) == 2400,
          "float noise under a whole number does not cost a whole unit",
          str(_feedrate_word(2399.9999999997)))
    # A design that actually drives Z to its ceiling on each machine, so the
    # check cannot pass vacuously on a print that never reaches the limit.
    for printer in ("creality_ender3", "trident"):
        body = _base_body(printer=printer, shape="star", height=20, z_waves=8,
                          amp_profile=[[0, 0.0], [0.3, 0.9], [1, 0.9]], print_speed=90)
        ok, r = _generates(serve.generate_design, body)
        if not ok:
            check(False, f"{printer}: Z-limited design generates", r)
            continue
        limit = serve.printer_store.session_all_profiles(None)[printer].max_z_velocity
        peak, near = _max_emitted_z_rate(r["gcode"])
        check(peak <= limit + 1e-9,
              f"{printer}: no emitted move asks for more than max_z_velocity {limit}",
              f"peak {peak:.4f} mm/s")
        check(peak >= 0.95 * limit and near > 0,
              f"{printer}: teeth -- the design really does run Z at its ceiling",
              f"peak {peak:.4f} of {limit}")


def test_analyzer_flags_nonpositive_feedrate():
    """analyze_gcode must report F<=0 moves as an issue, classified DANGER."""
    import tempfile, os
    from trident_gcode.analyze import analyze_gcode
    from trident_gcode.profile import TRIDENT

    gcode = (
        "G90\n"
        "G1 X10 Y10 Z0.3 F1200\n"
        "G1 X20 Y10 Z0.3 E1.0 F0\n"       # bad: F0
        "G1 X30 Y10 Z0.3 E2.0 F-600\n"    # bad: negative F
        "G1 X40 Y10 Z0.3 E3.0 F1200\n"
    )
    fd, path = tempfile.mkstemp(suffix=".gcode")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(gcode)
        a = analyze_gcode(path, TRIDENT)
    finally:
        os.remove(path)

    check(a.nonpositive_feedrate_moves == 2,
          "analyze_gcode counts exactly the 2 bad-F moves",
          a.nonpositive_feedrate_moves)
    check(any("F <= 0" in i for i in a.issues),
          "analyze_gcode's issues include the F<=0 finding", a.issues)
    for msg in a.issues:
        if "F <= 0" in msg:
            sev, ctrl = serve._classify_issue(msg, True)
            check(sev == serve._SEVERITY_DANGER,
                  "the F<=0 finding classifies as DANGER, not warn/note", sev)


def test_analyzer_ignores_moves_before_the_first_f_word():
    """curF starts at 0.0 before any F word has been parsed -- that is "no F
    word yet" (normal in external G-code, which may rely on the firmware's
    own default feedrate for early travel moves), NOT a commanded F0. Only an
    F word the file itself wrote may count as a nonpositive-feedrate finding.

    Repro that motivated this (QC finding against the first version of this
    check, which had no f_seen guard and flagged every pre-F move as DANGER):
    M83 / G1 Z5 / G1 X100 Y100 / G1 X110 Y100 E1 F1200
    """
    import tempfile, os
    from trident_gcode.analyze import analyze_gcode
    from trident_gcode.profile import TRIDENT

    gcode = (
        "M83\n"
        "G1 Z5\n"
        "G1 X100 Y100\n"
        "G1 X110 Y100 E1 F1200\n"
    )
    fd, path = tempfile.mkstemp(suffix=".gcode")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(gcode)
        a = analyze_gcode(path, TRIDENT)
    finally:
        os.remove(path)

    check(a.nonpositive_feedrate_moves == 0,
          "moves before the first F word are NOT counted as nonpositive "
          "feedrate", a.nonpositive_feedrate_moves)
    check(not any("F <= 0" in i for i in a.issues),
          "...and no F<=0 issue is raised for them", a.issues)

    # And once F has been set (even to something bad), it is sticky: a LATER
    # move that omits F inherits the last commanded value, including if that
    # value was <= 0.
    gcode2 = (
        "M83\n"
        "G1 X10 Y10 F0\n"          # bad: explicit F0
        "G1 X20 Y10 E1\n"          # no F token, but F is STILL 0 (sticky/modal)
    )
    fd, path = tempfile.mkstemp(suffix=".gcode")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(gcode2)
        a2 = analyze_gcode(path, TRIDENT)
    finally:
        os.remove(path)
    # Only 1, not 2: the very FIRST G1 in a file establishes the toolhead's
    # initial position rather than moving FROM one (analyze_gcode's own
    # `have` flag gates a.moves the same way), so only the SECOND line here
    # is counted as a move at all -- and it inherits F0 from the first line,
    # sticky/modal, with no F token of its own.
    check(a2.nonpositive_feedrate_moves == 1,
          "once F has been explicitly set, it stays sticky across a later "
          "move that omits an F token, including a bad one",
          a2.nonpositive_feedrate_moves)


# ---------------------------------------------------------------------------
# 3. /api/mesh_profile query-string layer_height boundary.
# ---------------------------------------------------------------------------
class _FakeMeshProfileHandler:
    """Minimal stand-in for the bits _handle_mesh_profile touches."""
    def __init__(self, query: str):
        self.path = "/api/mesh_profile?" + query
        self.headers = {}
        self.sent = None
        self.status = None

    def _send_json(self, obj, status=200):
        self.sent = obj
        self.status = status


def test_mesh_profile_layer_height_boundary():
    for bad in ("nan", "inf", "-inf", "0", "-0.3"):
        h = _FakeMeshProfileHandler("mesh_id=nope&layer_height=%s" % bad)
        serve.Handler._handle_mesh_profile(h)
        check(h.status == 400,
              f"mesh_profile layer_height={bad!r} rejected with 400",
              f"status={h.status} sent={h.sent}")

    # A tiny-but-positive value must be CLAMPED (not hang, not crash) --
    # reaches the mesh lookup (which 404s on a fake mesh id, proving the
    # layer_height boundary itself did not reject or hang).
    h = _FakeMeshProfileHandler("mesh_id=nope&layer_height=1e-9")
    serve.Handler._handle_mesh_profile(h)
    check(h.status == 404,
          "mesh_profile layer_height=1e-9 clamped, not rejected/hung -- "
          "request proceeds to the (fake) mesh lookup",
          f"status={h.status} sent={h.sent}")


# ---------------------------------------------------------------------------
# 4. _read_json_body: a non-dict JSON body must be a 400, not an AttributeError.
# ---------------------------------------------------------------------------
class _FakeBodyHandler:
    def __init__(self, body: bytes):
        self.headers = {"Content-Length": str(len(body))}
        self.rfile = io.BytesIO(body)
        self.sent = None
        self.status = None
        self.close_connection = False

    def _send_json(self, obj, status=200):
        self.sent = obj
        self.status = status


def test_non_dict_json_body_is_400_not_attributeerror():
    for raw, label in (
        (b"[1, 2, 3]", "a JSON array"),
        (b'"just a string"', "a JSON string"),
        (b"42", "a bare number"),
        (b"true", "a bare bool"),
        (b"null", "a bare null"),
    ):
        h = _FakeBodyHandler(raw)
        got = serve._read_json_body(h)
        check(got is None, f"{label} body returns the None sentinel",
              repr(got))
        check(h.status == 400, f"{label} body is rejected with 400",
              f"status={h.status}")
        check(isinstance(h.sent, dict) and "JSON object" in h.sent.get("error", ""),
              f"{label} body's error names the real problem", h.sent)

    # Teeth: an ordinary object body is untouched by this change.
    h = _FakeBodyHandler(b'{"shape": "circle"}')
    got = serve._read_json_body(h)
    check(isinstance(got, dict) and got.get("shape") == "circle",
          "an ordinary JSON object body still parses normally",
          f"status={h.status} got={got}")


# ---------------------------------------------------------------------------
# 5. _handle_printer_session: a malformed-SHAPE stored key must be re-minted,
#    not rejected outright.
# ---------------------------------------------------------------------------
def test_malformed_key_shape_is_reminted_not_rejected():
    from trident_gcode import printer_store

    check(printer_store.is_valid_key("custom_my_printer") is True,
          "is_valid_key: a well-shaped key is valid")
    check(printer_store.is_valid_key("My Printer") is False,
          "is_valid_key: a hand-edited, wrongly-shaped key is invalid")
    check(printer_store.is_valid_key("") is False,
          "is_valid_key: an empty key is invalid")

    # The actual condition serve.py's _handle_printer_session now uses --
    # exercised directly against the fixed expression rather than a full
    # HTTP round trip (the surrounding handler is otherwise untouched).
    def _would_reuse(key):
        return bool(key and key not in serve.PRINTER_PROFILES
                    and printer_store.is_valid_key(key))

    check(_would_reuse("custom_my_printer") is True,
          "a valid, non-built-in key is reused as-is")
    check(_would_reuse("My Printer") is False,
          "a wrongly-shaped key is NOT reused (gets re-minted instead), "
          "closing the hole where it reached session_save() and the whole "
          "printer was rejected")
    check(_would_reuse("") is False, "an empty key is not reused")
    check(_would_reuse("trident") is False,
          "a built-in key is never reused for a custom printer")

    # End-to-end: a printer whose ONLY problem is a bad key shape must be
    # RESTORED (re-keyed), not show up in "rejected".
    import serve as _serve
    sid = "abcdefgh12345678"
    profile_dict = {
        "name": "Bench Printer", "firmware": "klipper",
        "bed_size_x": 235, "bed_size_y": 235, "z_max": 160, "z_min": -8,
        "max_velocity": 400, "max_z_velocity": 25,
        "max_accel": 8000, "max_z_accel": 500,
        "nozzle_diameter": 0.4, "filament_diameter": 1.75,
    }
    body = {"printers": [{"key": "My Printer", "profile": profile_dict}]}

    class _Sess:
        headers = {_serve._SESSION_HEADER: sid}
        def __init__(self):
            self.sent = None
            self.status = None
        def _send_json(self, obj, status=200):
            self.sent, self.status = obj, status

    h = _Sess()
    orig_read = _serve._read_json_body
    _serve._read_json_body = lambda handler: body
    try:
        _serve.Handler._handle_printer_session(h)
    finally:
        _serve._read_json_body = orig_read
        printer_store._reset_sessions()

    check(h.status is None or h.sent.get("ok") is True,
          "printer_session call succeeded", h.sent)
    check(len(h.sent.get("restored", [])) == 1,
          "the malformed-key printer was RESTORED (re-keyed), not rejected",
          h.sent)
    check(len(h.sent.get("rejected", [])) == 0,
          "nothing was rejected for a key-shape problem alone", h.sent)
    if h.sent.get("restored"):
        new_key = h.sent["restored"][0]["key"]
        check(printer_store.is_valid_key(new_key),
              "the re-minted key has the valid custom_ shape", new_key)


_NUMERIC_FIELDS = (
    "squish", "first_layer_spacing_factor", "spine_mm", "spine_deg",
    "ovality", "pattern_amp", "pattern_twist", "pattern_phase",
    "pattern_fade_in", "pattern_fade_out", "overhang_flow_k",
    "loop_per_turn")


def _cube(h=10.0):
    v = [(x, y, z) for x in (0.0, 20.0) for y in (0.0, 20.0) for z in (0.0, h)]
    faces = ((0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1), (2, 3, 7, 6),
             (0, 2, 6, 4), (1, 5, 7, 3))
    return [tri for a, b, c, d in faces
            for tri in ((v[a], v[b], v[c]), (v[a], v[c], v[d]))]


def test_every_numeric_field():
    """Table: every field x every parser x every kind of bad value."""
    serve._mesh_cache_put("cube", _cube(), None)
    mesh = dict(mode="mesh_texture", mesh_id="cube", height=0)
    surface = dict(mode="surface", radius=12, printer="bambu_a1")
    parsers = [
        ("generate", serve.generate_design, {"height": 3}, _NUMERIC_FIELDS),
        ("mesh", serve.generate_mesh_texture_design, mesh, _NUMERIC_FIELDS),
        ("export", serve.generate_export_stl, {"height": 3},
         ("spine_mm", "spine_deg", "ovality", "pattern_amp", "pattern_twist",
          "pattern_phase", "pattern_fade_in", "pattern_fade_out")),
        ("export mesh", serve.generate_export_stl, mesh,
         ("pattern_amp", "pattern_twist", "pattern_phase",
          "pattern_fade_in", "pattern_fade_out")),
        ("surface", serve.generate_surface_design, surface,
         ("squish", "first_layer_spacing_factor", "surface_amp",
          "surface_shells")),
    ]
    for label, fn, extra, fields in parsers:
        for field in fields:
            for bad in ("abc", [1], {"a": 1}):
                ok, detail = _rejects(fn, _base_body(**extra, **{field: bad}),
                                      field)
                check(ok, f"{label}: {field}={bad!r} -> ValueError", detail)
        nulls = {f: None for f in fields}
        ok, r = _generates(fn, _base_body(**extra, **nulls))
        check(ok, f"{label}: null numeric fields mean the default",
              r if not ok else "")


def _max_chord(gcode):
    last, worst = None, 0.0
    for line in gcode.splitlines():
        parts = line.split()
        if not parts or parts[0] != "G1":
            continue
        words = {p[0]: p[1:] for p in parts[1:]}
        if "X" in words and "Y" in words:
            pos = (float(words["X"]), float(words["Y"]))
            if last and "E" in words:
                worst = max(worst, ((pos[0] - last[0]) ** 2
                                    + (pos[1] - last[1]) ** 2) ** 0.5)
            last = pos
    return worst


def test_twist_is_clamped():
    def gen(**kw):
        return serve.generate_design(_base_body(
            shape="star", star_depth=0.5, height=6, **kw))
    for key in ("xy_twist", "pattern_twist"):
        def zone(v):
            z = {"t_lo": 0, "t_hi": 1, "blend": 0, key: v}
            if key == "pattern_twist":
                z.update(pattern="pleats", pattern_amp=4)
            return gen(zone_overrides=[z])
        for sign in (1, -1):
            wild, limit = zone(500 * sign), zone(6 * sign)
            check(wild["gcode"] == limit["gcode"],
                  f"zone {key}={500 * sign} prints as {6 * sign}",
                  _max_chord(wild["gcode"]))
            check(any("limited" in i for i in wild["issues"])
                  and "limited" in wild["report"],
                  f"zone {key} clamp is reported")
        check(not any("limited" in i for i in zone(6)["issues"])
              and zone(6)["gcode"] != zone(3)["gcode"],
              f"zone {key}=6 is in range: untouched and not reported")
    pleats = dict(pattern="pleats", pattern_amp=4, pattern_waves=8)
    check(gen(pattern_twist=1000, **pleats)["gcode"]
          == gen(pattern_twist=3, **pleats)["gcode"],
          "global pattern_twist=1000 prints as 3")
    check(gen(pattern_twist=3, **pleats)["gcode"]
          != gen(pattern_twist=2, **pleats)["gcode"],
          "global pattern_twist 2..3 still has an effect")
    stl = lambda v: serve.generate_export_stl(
        _base_body(height=6, pattern_twist=v, **pleats))[0]
    check(stl(1000) == stl(3), "STL export clamps pattern_twist the same way")


def test_printer_nozzle_and_mode():
    for bad in ("", 0, False, [], {}):
        ok, detail = _rejects(serve.generate_design,
                              _base_body(printer=bad), "unknown printer")
        check(ok, f"printer={bad!r} rejected", detail)
    for good in (None, "trident"):
        ok, r = _generates(serve.generate_design,
                           _base_body(printer=good, height=3))
        check(ok, f"printer={good!r} accepted", r if not ok else "")
    for bad in (5, 0, 0.05, "abc", False, [1]):
        ok, detail = _rejects(serve.generate_design,
                              _base_body(nozzle=bad), "nozzle")
        check(ok, f"nozzle={bad!r} rejected", detail)
    for good in (None, "", "0.6", 1.2):
        ok, r = _generates(serve.generate_design,
                           _base_body(nozzle=good, height=3))
        check(ok, f"nozzle={good!r} accepted", r if not ok else "")
    for bad in ("nonsense", "", 0, [1]):
        o = serve._generate_outcome(_base_body(mode=bad))
        check(o.get("status") == 400 and "mode" in o.get("error", ""),
              f"generate mode={bad!r} -> 400", o.get("error"))
        ok, detail = _rejects(serve.generate_export_stl,
                              _base_body(mode=bad), "mode")
        check(ok, f"export mode={bad!r} rejected", detail)
    ok, detail = _rejects(serve.generate_export_stl,
                          _base_body(mode="surface"), "mode")
    check(ok, "export refuses surface mode instead of exporting a vase", detail)
    for good in (None, "parametric"):
        o = serve._generate_outcome(_base_body(mode=good, height=3))
        check("result" in o, f"generate mode={good!r} accepted", o.get("error"))


def test_nested_type_errors_are_400():
    for extra in (dict(point_mask={"channel": serve.MASK_CHANNEL_NAMES[-1],
                              "scale_u": None}),
                  dict(point_protection={"protect_bottom": []}),
                  dict(point_smooth={"iterations": [1]}),
                  dict(amp_profile=5), dict(radius_profile=[1, 2]),
                  dict(loop_per_turn=16, loop_row=None)):
        o = serve._generate_outcome(_base_body(height=3, **extra))
        check(o.get("status") == 400, f"{extra} -> 400", o.get("error"))


def test_size_floor():
    for field in ("radius", "height"):
        ok, detail = _rejects(serve.generate_design,
                              _base_body(**{field: 0.01}), field)
        check(ok, f"{field}=0.01 rejected", detail)
    ok, r = _generates(serve.generate_design, _base_body(radius=2.5, height=3))
    check(ok, "a small but real part still generates", r if not ok else "")


def test_curve_point_cap():
    def curve(n, v):
        return [[i / (n - 1), v] for i in range(n)]
    for key, v in (("amp_profile", 0.0), ("radius_profile", 1.0),
                   ("width_profile", 1.0)):
        ok, detail = _rejects(serve.generate_design,
                              _base_body(**{key: curve(257, v)}), "limit is 256")
        check(ok, f"{key} with 257 points rejected", detail)
        ok, r = _generates(serve.generate_design,
                           _base_body(height=3, **{key: curve(256, v)}))
        check(ok, f"{key} with 256 points accepted", r if not ok else "")


def test_mesh_height_checked_before_slicing():
    """The slicer is replaced by a trap: it must never be reached."""
    serve._mesh_cache_put("cube", _cube(), None)
    serve._mesh_cache_put("tall", _cube(2000.0), None)
    real = serve.stack_from_mesh
    sliced = []

    def trap(*a):
        sliced.append(a[1:])
        raise AssertionError("sliced")
    serve.stack_from_mesh = trap
    try:
        for label, body in (
                ("requested height 2000", dict(mesh_id="cube", height=2000)),
                ("mesh's own height 2000", dict(mesh_id="tall")),
                ("layers x points", dict(mesh_id="cube", height=240,
                                         printer="bambu_a1",
                                         layer_height=0.1,
                                         points_per_turn=2000))):
            ok, detail = _rejects(serve.generate_mesh_texture_design, body)
            check(ok and not sliced, f"mesh {label}: refused unsliced", detail)
        try:
            serve.generate_mesh_texture_design(dict(mesh_id="cube", height=150))
        except AssertionError:
            pass
        check(len(sliced) == 1, "mesh: a height that fits does reach slicing")
        sliced.clear()

        for mesh_id, want in (("tall", 400), ("cube", None)):
            h = serve.Handler.__new__(serve.Handler)
            h.path = "/api/mesh_profile?layer_height=0.1&mesh_id=" + mesh_id
            h.headers = {}
            sent = []
            h._send_json = lambda obj, status=200: sent.append(status)
            h._handle_mesh_profile()
            if want:
                check(sent == [400] and not sliced,
                      "mesh_profile: 20000 layers refused unsliced", sent)
            else:
                check(len(sliced) == 1, "mesh_profile: a normal mesh slices")
    finally:
        serve.stack_from_mesh = real


def main() -> int:
    test_layer_height()
    test_print_speed()
    test_line_width()
    test_radius_and_height()
    test_base_brim_skirt_clamped()
    test_z_and_pattern_fields_clamped()
    test_first_layer_height_negative_is_absent_not_error()
    test_gcodewriter_rejects_nonpositive_feedrate()
    test_emitted_feedrate_never_exceeds_z_limit()
    test_analyzer_flags_nonpositive_feedrate()
    test_analyzer_ignores_moves_before_the_first_f_word()
    test_mesh_profile_layer_height_boundary()
    test_non_dict_json_body_is_400_not_attributeerror()
    test_malformed_key_shape_is_reminted_not_rejected()
    test_every_numeric_field()
    test_twist_is_clamped()
    test_printer_nozzle_and_mode()
    test_nested_type_errors_are_400()
    test_size_floor()
    test_curve_point_cap()
    test_mesh_height_checked_before_slicing()

    if _FAILURES:
        print(f"\n{len(_FAILURES)} FAILURE(S):")
        for f in _FAILURES:
            print(f"  - {f}")
        return 1
    print("\nALL PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
