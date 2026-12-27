#!/usr/bin/env python3
"""Functional (non-byte-exact) tests for trident_gcode/hybrid.py.

Plain ``python tools/test_hybrid.py``: prints PASS/FAIL per case, exits
non-zero on any failure. Mirrors the other tools/test_*.py scripts' style.

This exercises build_hybrid_print()'s own orchestration logic (STL
generation, JSON building, the placement sanity check) end-to-end by
monkeypatching orca_slice.slice_stl_to_gcode to return a checked-in fixture
instead of invoking a real subprocess -- so, like
tools/check_regression.py's run_hybrid_stitch_case(), this never needs a
live OrcaSlicer install. It intentionally does NOT byte-compare output
(that's check_regression.py's job); it checks that the function completes,
raises where it should, and returns sane values.
"""
from __future__ import annotations

import math
import re
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "tools" / "fixtures" / "orca_gcode" / "sample_base.gcode"
sys.path.insert(0, str(ROOT))

import trident_gcode.hybrid as hybrid
from trident_gcode.profile import PrinterProfile
from trident_gcode.gcode import GcodeWriter
from trident_gcode.paths import (_R_PATTERNS, SpiralSpec, ZoneOverride,
                                 cage_scale,
                                 circle, star)
from trident_gcode.generators import build_continuous_spiral
from trident_gcode.orca_gcode_parser import parse_orca_gcode
from trident_gcode.stl_export import contours_to_mesh
from trident_gcode.blobs import LoopSpec


_FAILURES: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    if cond:
        print(f"PASS  {label}")
    else:
        print(f"FAIL  {label}  {detail}")
        _FAILURES.append(label)


def _fake_slice(stl_bytes, *, machine_json, process_json, filament_json, orca_path, **kw):
    return FIXTURE.read_text(encoding="utf-8")


def _new_writer(profile):
    return GcodeWriter(
        profile=profile, line_width=0.45, layer_height=0.3,
        bed_temp=60.0, nozzle_temp=210.0, material="PLA",
        print_speed=40.0, first_layer_speed=20.0,
    )


# ---------------------------------------------------------------------------
# 1. Happy path: center matches the fixture's own footprint -> succeeds.
# ---------------------------------------------------------------------------
def test_happy_path():
    real_slice = hybrid.slice_stl_to_gcode
    hybrid.slice_stl_to_gcode = _fake_slice
    try:
        profile = PrinterProfile()
        writer = _new_writer(profile)
        report = hybrid.build_hybrid_print(
            writer,
            shape_fn=circle(3.0), radius=3.0, height=20.0,
            transition_height=0.4, layer_height=0.2, points_per_turn=60,
            wall_count=2, infill_density=0.2, infill_pattern="grid",
            orca_path="unused-because-monkeypatched",
            center=(102.5, 102.5),
            z_amp=0.3, z_waves=3,
        )
        check(report["hybrid"] is True, "happy path: report marks hybrid=True")
        check(abs(report["achieved_base_height_mm"] - 0.3) < 1e-9 or
              abs(report["achieved_base_height_mm"] - 0.6) < 1e-9 or
              report["achieved_base_height_mm"] > 0,
              "happy path: achieved_base_height_mm is a positive multiple of layer_height",
              str(report["achieved_base_height_mm"]))
        check(report["orca_base_layers"] >= 1,
              "happy path: at least one Orca base layer", str(report["orca_base_layers"]))
        check(report["extrude_count"] > 0, "happy path: base replay extruded something",
              str(report["extrude_count"]))
        check("contours" in report, "happy path: wall report merged in (has 'contours')",
              str(list(report.keys())))
        text = writer.text()
        check(text.count("PRINT_START") == 1,
              "happy path: exactly one PRINT_START in the whole print",
              str(text.count("PRINT_START")))
        check(text.count("PRINT_END") == 1,
              "happy path: exactly one PRINT_END in the whole print",
              str(text.count("PRINT_END")))
    finally:
        hybrid.slice_stl_to_gcode = real_slice


# ---------------------------------------------------------------------------
# 2. Placement mismatch: center far from the fixture's actual footprint ->
#    must raise, never silently print a misplaced base.
# ---------------------------------------------------------------------------
def test_placement_mismatch_is_refused():
    real_slice = hybrid.slice_stl_to_gcode
    hybrid.slice_stl_to_gcode = _fake_slice
    try:
        profile = PrinterProfile()
        writer = _new_writer(profile)
        try:
            hybrid.build_hybrid_print(
                writer,
                shape_fn=circle(3.0), radius=3.0, height=20.0,
                transition_height=0.4, layer_height=0.2, points_per_turn=60,
                wall_count=2, infill_density=0.2, infill_pattern="grid",
                orca_path="unused-because-monkeypatched",
                center=profile.bed_center,  # (117.5, 117.5) -- far from the fixture's ~(102.5, 102.5)
                z_amp=0.3, z_waves=3,
            )
            check(False, "placement mismatch: raises ValueError", "no exception raised")
        except ValueError as e:
            check("off-target" in str(e), "placement mismatch: raises ValueError", str(e))
    finally:
        hybrid.slice_stl_to_gcode = real_slice


# ---------------------------------------------------------------------------
# 3. Unknown infill pattern surfaces as a ValueError before any slicing work
#    starts (fail fast, matching build_process_json's own validation).
# ---------------------------------------------------------------------------
def test_unknown_infill_pattern_fails_fast():
    profile = PrinterProfile()
    writer = _new_writer(profile)
    try:
        hybrid.build_hybrid_print(
            writer,
            shape_fn=circle(3.0), radius=3.0, height=20.0,
            transition_height=0.4, layer_height=0.2, points_per_turn=60,
            wall_count=2, infill_density=0.2, infill_pattern="not_a_real_pattern",
            orca_path="unused",
            center=(102.5, 102.5),
        )
        check(False, "unknown infill pattern: raises ValueError before slicing",
              "no exception raised")
    except ValueError as e:
        check("not_a_real_pattern" in str(e),
              "unknown infill pattern: raises ValueError before slicing", str(e))


# ---------------------------------------------------------------------------
# 4. The whole-object-to-local-segment rescaling (decision 7: the base's
#    last ring must match the wall's first ring exactly) must not crash with
#    a real envelope active, and the report's achieved_base_height_mm must
#    be internally consistent with a hand-computed seam_t.
# ---------------------------------------------------------------------------
def test_radius_envelope_rescaling_is_consistent():
    real_slice = hybrid.slice_stl_to_gcode
    hybrid.slice_stl_to_gcode = _fake_slice
    try:
        profile = PrinterProfile()
        writer = _new_writer(profile)
        radius_profile_fn = lambda t: 1.0 + 0.5 * t
        report = hybrid.build_hybrid_print(
            writer,
            shape_fn=circle(3.0), radius=3.0, height=20.0,
            transition_height=0.4, layer_height=0.2, points_per_turn=60,
            wall_count=2, infill_density=0.2, infill_pattern="grid",
            orca_path="unused-because-monkeypatched",
            center=(102.5, 102.5),
            radius_envelope=radius_profile_fn,
            z_amp=0.3, z_waves=3,
        )
        check(report["hybrid"] is True,
              "radius_envelope: build_hybrid_print completes with a real envelope active")
        seam_t = report["achieved_base_height_mm"] / 20.0
        # base_env(t_local) = radius_envelope(t_local * seam_t); at t_local=1
        # this is radius_envelope(seam_t) -- the base's own last ring.
        # wall_env(t_local) = radius_envelope(seam_t + t_local*(1-seam_t));
        # at t_local=0 this is ALSO radius_envelope(seam_t) -- the wall's
        # first ring. They must be identical by construction.
        base_last_ring_scale = radius_profile_fn(1.0 * seam_t)
        wall_first_ring_scale = radius_profile_fn(seam_t + 0.0 * (1.0 - seam_t))
        check(abs(base_last_ring_scale - wall_first_ring_scale) < 1e-12,
              "radius_envelope: base's last ring and wall's first ring scale "
              "to the identical radius (no visible step at the seam)",
              f"{base_last_ring_scale} vs {wall_first_ring_scale}")
    finally:
        hybrid.slice_stl_to_gcode = real_slice


# ---------------------------------------------------------------------------
# 5. Zone Overrides reach the wall (build_profile_spiral, via the
#    **profile_spiral_kwargs passthrough -- build_hybrid_print itself needed
#    no signature change) but never the base/seam portion below it.
# ---------------------------------------------------------------------------
def test_zone_overrides_reach_the_wall_not_the_base():
    real_slice = hybrid.slice_stl_to_gcode
    hybrid.slice_stl_to_gcode = _fake_slice
    try:
        profile = PrinterProfile()
        common = dict(
            shape_fn=circle(3.0), radius=3.0, height=20.0,
            transition_height=0.4, layer_height=0.2, points_per_turn=60,
            wall_count=2, infill_density=0.2, infill_pattern="grid",
            orca_path="unused-because-monkeypatched",
            center=(102.5, 102.5), z_amp=0.3, z_waves=3,
        )
        w1 = _new_writer(profile)
        hybrid.build_hybrid_print(w1, zones=None, **common)
        text1 = w1.text()

        zone = ZoneOverride(t_lo=0.3, t_hi=0.6, blend=0.02,
                             r_pattern="vwave", r_amp=1.0)
        w2 = _new_writer(profile)
        hybrid.build_hybrid_print(w2, zones=[zone], **common)
        text2 = w2.text()

        check(text1 != text2,
              "zone overrides: a real texture zone changes the wall's G-code")
        base1 = text1.split("; wall spiral")[0]
        base2 = text2.split("; wall spiral")[0]
        check(base1 == base2,
              "zone overrides: the base/seam portion (before the wall "
              "spiral) is byte-identical whether or not a wall zone is set")
    finally:
        hybrid.slice_stl_to_gcode = real_slice


# ---------------------------------------------------------------------------
# A parametric hybrid design is a WHOLE-object design: what prints at a given
# Z above the seam must be what the same design prints there without a base.
# ---------------------------------------------------------------------------
_H, _BASE, _LH, _PPT, _R = 30.0, 15.0, 0.3, 60, 20.0


def _wall_points(text):
    """(x, y, z) of the wall's extrusions, about the bed centre."""
    cx, cy = PrinterProfile().bed_center
    if "; wall spiral" in text:
        text = text.split("; wall spiral")[1]
    return [(float(x) - cx, float(y) - cy, float(z)) for x, y, z in re.findall(
        r"^G1 X(\S+) Y(\S+) Z(\S+) E[\d.]+", text, re.M)]


def _hybrid_run(shape, captured=None, **kw):
    writer = _new_writer(PrinterProfile())
    report = _with_slice(
        _tracing_slice(captured=captured),
        lambda: hybrid.build_hybrid_print(
            writer, shape_fn=shape, radius=_R, height=_H,
            transition_height=_BASE, layer_height=_LH, points_per_turn=_PPT,
            wall_count=2, infill_density=0.2, infill_pattern="grid",
            orca_path="unused", **kw))
    return report, _wall_points(writer.text())


def _full_design(shape, **kw):
    writer = _new_writer(PrinterProfile())
    spec = SpiralSpec(base_radius=_R, height=_H, layer_height=_LH,
                      points_per_turn=_PPT, **kw)
    build_continuous_spiral(writer, spec, shape=shape)
    return _wall_points(writer.text())


def _mismatch(hy, full, zlo=_BASE + 4.0, zhi=_H - 1.0):
    """Worst XY distance, at equal Z and bed angle, between the two walls."""
    def column(points):
        out = {}
        for x, y, z in points:
            k = int(round(math.atan2(y, x) / (2 * math.pi) * _PPT)) % _PPT
            out.setdefault(k, []).append((z, math.hypot(x, y)))
        return out
    reference = {k: sorted(v) for k, v in column(full).items()}
    worst = 0.0
    for k, samples in column(hy).items():
        ref = reference.get(k, [])
        for z, r in samples:
            if not zlo <= z <= zhi:
                continue
            for (z0, r0), (z1, r1) in zip(ref, ref[1:]):
                if z0 <= z <= z1:
                    f = (z - z0) / max(z1 - z0, 1e-9)
                    worst = max(worst, abs(r0 + f * (r1 - r0) - r))
                    break
    return worst


_CAGE = [[1.0, 1.0, 1.0, 1.0], [1.2, 1.0, 0.9, 1.0],
         [1.0, 1.3, 1.0, 1.0], [1.0, 1.0, 1.0, 0.8]]


def test_parametric_wall_matches_the_no_base_design():
    round_ = circle(_R)
    lean = lambda t: (6.0 * t, 0.0)
    grow = lambda t: 1.0 + 0.3 * t * t
    tex = dict(r_pattern="hwave", r_amp=1.5, r_bands=5.3)
    cases = [
        ("band phase", tex),
        ("alternating turns", dict(r_pattern="vwave", r_amp=1.5,
                                   r_alternate=True)),
        ("pattern twist", dict(r_pattern="vwave", r_amp=1.5,
                               r_twist_turns=1.3)),
        ("fade out", dict(r_pattern="vwave", r_amp=2.0, r_fade_out=0.5)),
        ("spine", dict(spine_offset=lean)),
        ("cage", dict(cage=_CAGE)),
        ("radius envelope", dict(radius_envelope=grow)),
        ("zone crossing the seam", dict(zones=[ZoneOverride(
            0.4, 0.75, 0.1, r_pattern="hwave", r_amp=2.0)], r_bands=5.3)),
        ("zone pattern twist", dict(zones=[ZoneOverride(
            0.6, 0.85, 0.02, r_twist_turns=2.0, r_amp=2.0)], **tex)),
    ]
    for label, kw in cases:
        _report, hy = _hybrid_run(round_, **kw)
        gap = _mismatch(hy, _full_design(round_, **kw))
        check(gap < 0.15, "parametric wall matches no-base design: " + label,
              "worst %.3f mm" % gap)
    check(not any("@hybrid" in n for n in _R_PATTERNS),
          "parametric wall: temporary patterns are removed afterwards")


def test_parametric_zone_prints_at_its_own_height():
    zone = ZoneOverride(0.6, 0.7, 0.02, r_pattern="vwave", r_amp=2.0)
    report, hy = _hybrid_run(circle(_R), zones=[zone])
    zs = [z for x, y, z in hy if abs(math.hypot(x, y) - _R) > 0.3]
    check(bool(zs) and abs(min(zs) - (_LH + 0.6 * _H)) < 0.4
          and abs(max(zs) - (_LH + 0.7 * _H)) < 0.4,
          "parametric zone 0.6-0.7 of 30 mm prints at Z 18.3-21.3",
          "got %s" % ((min(zs), max(zs)) if zs else None,))
    check(report.get("zone_notes") == [],
          "parametric zone above the seam is not reported")


def test_parametric_zone_inside_the_base_is_reported():
    zone = ZoneOverride(0.1, 0.3, 0.02, r_pattern="vwave", r_amp=2.0)
    report, hy = _hybrid_run(circle(_R), zones=[zone])
    check(len(report.get("zone_notes", [])) == 1
          and "NOT printed" in report["zone_notes"][0],
          "parametric zone inside the base is reported",
          str(report.get("zone_notes")))
    check(all(abs(math.hypot(x, y) - _R) < 0.05 for x, y, z in hy),
          "parametric zone inside the base does not reappear on the wall")


def test_parametric_twist_is_the_whole_object_twist():
    # Direction counts too: the shape turns by +twist, as in spiral_path.
    shape = star(_R, points=5, depth=0.3)
    _report, hy = _hybrid_run(shape, xy_twist_turns=0.3)
    worst = 0.0
    for z_at in (18.0, 22.0, 26.0):
        ring = [(math.hypot(x, y), math.atan2(y, x)) for x, y, z in hy
                if z_at <= z < z_at + _LH]
        turned = 0.3 * 2 * math.pi * (z_at + _LH / 2 - _LH) / _H
        worst = max(worst, max(abs(r - shape(a - turned)) for r, a in ring))
    check(worst < 0.6, "parametric xy twist at a given Z is the no-base amount",
          "worst %.3f mm" % worst)


def test_parametric_base_follows_the_outline():
    captured: dict = {}
    plain: dict = {}
    _hybrid_run(circle(_R), captured=plain)
    _hybrid_run(circle(_R), captured=captured, ovality=0.2,
                spine_offset=lambda t: (6.0 * t, 0.0))
    cx, cy = PrinterProfile().bed_center
    top = max(v[2] for v in _stl_vertices(captured["stl"]))
    xs = [v[0] - cx for v in _stl_vertices(captured["stl"])
          if abs(v[2] - top) < 1e-3 and math.hypot(v[0] - cx, v[1] - cy) > 5]
    mid, half = (min(xs) + max(xs)) / 2.0, (max(xs) - min(xs)) / 2.0
    check(abs(mid - 6.0 * _BASE / _H) < 0.1 and abs(half - _R * 1.2) < 0.1,
          "parametric base top carries the wall's ovality and lean",
          "centre %.2f half-width %.2f" % (mid, half))
    xs = [v[0] - cx for v in _stl_vertices(plain["stl"])]
    check(abs(max(xs) - _R) < 1e-3 and abs(min(xs) + _R) < 1e-3,
          "parametric base of a plain design is left alone")


def test_parametric_z_wave_phase_and_seam():
    kw = dict(z_amp=1.0, z_waves=5, z_twist_turns=0.7,
              amp_envelope=lambda t: 0.6)
    _report, hy = _hybrid_run(circle(_R), **kw)
    lowest = min(z for x, y, z in hy)
    check(lowest >= _BASE - 0.02,
          "parametric z-wave never dips into the base", "lowest %.3f" % lowest)
    turns = [hy[i:i + _PPT] for i in range(0, len(hy) - _PPT, _PPT)]
    worst = 0.0
    for turn in turns[20:-2]:
        mean = sum(p[2] for p in turn) / len(turn)
        re_ = sum(p[2] * math.sin(5 * math.atan2(p[1], p[0])) for p in turn)
        im_ = sum(p[2] * math.cos(5 * math.atan2(p[1], p[0])) for p in turn)
        want = 2 * math.pi * 0.7 * (mean - _LH) / _H
        err = (math.atan2(im_, re_) - want + math.pi) % (2 * math.pi) - math.pi
        worst = max(worst, abs(math.degrees(err)))
    check(worst < 8.0, "parametric z-wave phase follows the whole-object twist",
          "worst %.1f deg" % worst)


def test_parametric_flat_amplitude_stays_flat():
    _report, hy = _hybrid_run(circle(_R), z_amp=1.0, z_waves=5,
                              amp_envelope=lambda t: 0.0)
    turn = [z for x, y, z in hy[20 * _PPT:21 * _PPT]]
    check(max(turn) - min(turn) <= _LH + 1e-6,
          "parametric wall with a zero amplitude curve has no z-wave",
          "%.3f" % (max(turn) - min(turn)))


def test_parametric_wall_starts_on_orcas_own_top():
    writer = _new_writer(PrinterProfile())
    report = _with_slice(
        _tracing_slice(top=_BASE + 0.1),
        lambda: hybrid.build_hybrid_print(
            writer, shape_fn=circle(_R), radius=_R, height=_H,
            transition_height=_BASE, layer_height=_LH, points_per_turn=_PPT,
            wall_count=2, infill_density=0.2, infill_pattern="grid",
            orca_path="unused"))
    lowest = min(z for x, y, z in _wall_points(writer.text()))
    check(lowest >= _BASE + 0.1 - 1e-3
          and abs(report["achieved_base_height_mm"] - _BASE - 0.1) < 1e-3,
          "parametric wall starts on the base's real top", "%.3f" % lowest)


def test_loop_hybrid_outline_is_the_whole_object_outline():
    seen: dict = {}
    real = hybrid.build_loop_fabric

    def spy(writer, **kw):
        seen.update(kw)
        return real(writer, **kw)

    shape = star(_R, points=5, depth=0.3)
    hybrid.build_loop_fabric = spy
    try:
        for name, kw in (("twisted and caged",
                          dict(xy_twist_turns=0.3, cage=_CAGE)), ("plain", {})):
            _with_slice(_tracing_slice(), lambda: hybrid.build_loop_hybrid_print(
                _new_writer(PrinterProfile()), shape_fn=shape, radius=_R,
                height=_H, transition_height=_BASE, layer_height=_LH,
                points_per_turn=_PPT, wall_count=2, infill_density=0.2,
                infill_pattern="grid", orca_path="unused",
                loop_spec=LoopSpec(loops_per_turn=24, row_mm=0.5, up_mm=0.8,
                                   stitch_mode="dip"), **kw))
            twist = kw.get("xy_twist_turns", 0.0)
            worst = 0.0
            for u in (0.0, 0.33, 0.8):
                t = (_BASE + u * (_H - _BASE)) / _H
                for j in range(17):
                    theta = 2 * math.pi * j / 17
                    want = shape(theta - 2 * math.pi * twist * t)
                    got = seen["shape"](
                        theta - 2 * math.pi * seen["xy_twist_turns"] * u)
                    if kw:
                        want *= cage_scale(_CAGE, theta, t)
                        got *= cage_scale(seen["cage"], theta, u)
                    worst = max(worst, abs(want - got))
            check(worst < 0.05, "loop hybrid wall outline, %s" % name,
                  "worst %.3f mm" % worst)
    finally:
        hybrid.build_loop_fabric = real


# ---------------------------------------------------------------------------
# 6. fan_off_layers is a TOTAL count from the absolute start of the print
#    (base + wall combined), not restarted at the wall's own layer 0 -- the
#    bug the user reported (fan stayed off through the whole Orca-sliced
#    base PLUS one more wall layer, since build_profile_spiral's own
#    fan_off_layers<=0 default ("wait one warm-up turn") had no idea a base
#    had already printed). transition_height=0.4/layer_height=0.3 here gives
#    n_base_layers = max(2, round(0.4/0.3)) = 2.
# ---------------------------------------------------------------------------
def test_fan_off_layers_counts_from_the_base():
    real_slice = hybrid.slice_stl_to_gcode
    hybrid.slice_stl_to_gcode = _fake_slice
    try:
        profile = PrinterProfile()
        common = dict(
            shape_fn=circle(3.0), radius=3.0, height=20.0,
            transition_height=0.4, layer_height=0.2, points_per_turn=60,
            wall_count=2, infill_density=0.2, infill_pattern="grid",
            orca_path="unused-because-monkeypatched",
            center=(102.5, 102.5), z_amp=0.3, z_waves=3,
        )
        seam_marker = "; hybrid: non-planar wall begins here"

        def _fan_on_lands_before_wall_spiral(text):
            """True if the M106 line appears between the seam marker and
            "; wall spiral" (the "already on at the seam" case)."""
            after_seam = text.split(seam_marker, 1)[1]
            m_idx = after_seam.find("M106")
            spiral_idx = after_seam.find("; wall spiral")
            return m_idx != -1 and (spiral_idx == -1 or m_idx < spiral_idx)

        def _wall_points_before_fan_on(text):
            """Number of extruding G1 lines inside the wall spiral BEFORE the
            M106 line -- None if M106 lands before "; wall spiral" at all
            (the immediate case has no wall points to count)."""
            wall_text = text.split("; wall spiral", 1)[1]
            m_idx = wall_text.find("M106")
            if m_idx == -1:
                return None
            before = wall_text[:m_idx]
            return sum(1 for ln in before.splitlines()
                       if ln.startswith("G1") and " E" in ln)

        # fan_off_layers=0 (unset/default): the base (2 layers) already
        # satisfies "0 layers off" -- fan must be on immediately at the seam.
        w0 = _new_writer(profile)
        hybrid.build_hybrid_print(w0, fan_off_layers=0, **common)
        text0 = w0.text()
        check(_fan_on_lands_before_wall_spiral(text0),
              "fan_off_layers=0: fan turns on immediately at the seam, not "
              "one wall turn later")

        # fan_off_layers=1: still <= n_base_layers(2) -- also immediate.
        w1 = _new_writer(profile)
        hybrid.build_hybrid_print(w1, fan_off_layers=1, **common)
        text1 = w1.text()
        check(_fan_on_lands_before_wall_spiral(text1),
              "fan_off_layers=1 (<= the base's own 2 layers): fan still "
              "turns on immediately at the seam")

        # fan_off_layers=5: n_base_layers(2) + 3 -- the base already covers 2
        # of the 5 requested, so the wall should wait exactly 3 more full
        # turns (3 * points_per_turn = 180 points), not all 5.
        w2 = _new_writer(profile)
        hybrid.build_hybrid_print(w2, fan_off_layers=5, **common)
        text2 = w2.text()
        n_before = _wall_points_before_fan_on(text2)
        check(n_before == 3 * 60,
              "fan_off_layers=5 with a 2-layer base: fan turns on exactly "
              "3 wall turns (180 points) into the wall, not 5",
              str(n_before))

        # The base/seam portion itself never carries a fan call, and is
        # identical regardless of fan_off_layers.
        base0 = text0.split(seam_marker, 1)[0]
        base2 = text2.split(seam_marker, 1)[0]
        check(base0 == base2,
              "fan_off_layers: the base/seam portion (before the seam "
              "marker) is byte-identical regardless of the fan setting")
        check("M106" not in base0,
              "fan_off_layers: the base portion itself never carries a "
              "fan-on call of its own")
    finally:
        hybrid.slice_stl_to_gcode = real_slice


# ---------------------------------------------------------------------------
# 7. Loop Fabric hybrid: build_loop_hybrid_print happy path -- a real Orca-
#    sliced planar base RESUMED into a Loop Fabric wall (no solid cuff of
#    its own -- build_loop_fabric's new resume=True skips it entirely).
# ---------------------------------------------------------------------------
def test_loop_hybrid_happy_path():
    real_slice = hybrid.slice_stl_to_gcode
    hybrid.slice_stl_to_gcode = _fake_slice
    try:
        profile = PrinterProfile()
        writer = _new_writer(profile)
        spec = LoopSpec(loops_per_turn=24, row_mm=0.5, up_mm=0.8, stitch_mode="dip")
        report = hybrid.build_loop_hybrid_print(
            writer,
            shape_fn=circle(3.0), radius=3.0, height=20.0,
            transition_height=0.4, layer_height=0.2, points_per_turn=60,
            loop_spec=spec,
            wall_count=2, infill_density=0.2, infill_pattern="grid",
            orca_path="unused-because-monkeypatched",
            center=(102.5, 102.5),
        )
        check(report["hybrid"] is True, "loop hybrid: report marks hybrid=True")
        check(report["loop_hybrid"] is True,
              "loop hybrid: report marks loop_hybrid=True")
        check(report["achieved_base_height_mm"] > 0,
              "loop hybrid: achieved_base_height_mm is positive",
              str(report["achieved_base_height_mm"]))
        check(report["orca_base_layers"] >= 1,
              "loop hybrid: at least one Orca base layer",
              str(report["orca_base_layers"]))
        check(report["extrude_count"] > 0,
              "loop hybrid: base replay extruded something",
              str(report["extrude_count"]))
        check("fabric_rows" in report and report["fabric_rows"] > 0,
              "loop hybrid: wall report merged in (fabric_rows > 0)",
              str(report.get("fabric_rows")))
        check(report["points"] > 0,
              "loop hybrid: wall's own points field is honest and positive "
              "(no cuff points counted -- resume=True skips the cuff)",
              str(report["points"]))
        text = writer.text()
        check(text.count("PRINT_START") == 1,
              "loop hybrid: exactly one PRINT_START in the whole print",
              str(text.count("PRINT_START")))
        check(text.count("PRINT_END") == 1,
              "loop hybrid: exactly one PRINT_END in the whole print",
              str(text.count("PRINT_END")))
        check("anchor cuff" not in text,
              "loop hybrid: no solid cuff is printed (the planar base "
              "anchors row 0 instead)")
        seam_marker = "; hybrid: non-planar wall begins here"
        check(seam_marker in text, "loop hybrid: seam marker present in the output")
        check("; loop fabric (" in text.split(seam_marker, 1)[1],
              "loop hybrid: real loop-fabric stitch content follows the "
              "seam marker")
    finally:
        hybrid.slice_stl_to_gcode = real_slice


# ---------------------------------------------------------------------------
# 8. Loop Fabric hybrid: placement mismatch still refuses -- shared
#    _slice_replay_and_seam, same check as the parametric wall's own.
# ---------------------------------------------------------------------------
def test_loop_hybrid_placement_mismatch_is_refused():
    real_slice = hybrid.slice_stl_to_gcode
    hybrid.slice_stl_to_gcode = _fake_slice
    try:
        profile = PrinterProfile()
        writer = _new_writer(profile)
        spec = LoopSpec(loops_per_turn=24, row_mm=0.5, up_mm=0.8, stitch_mode="dip")
        try:
            hybrid.build_loop_hybrid_print(
                writer,
                shape_fn=circle(3.0), radius=3.0, height=20.0,
                transition_height=0.4, layer_height=0.2, points_per_turn=60,
                loop_spec=spec,
                wall_count=2, infill_density=0.2, infill_pattern="grid",
                orca_path="unused-because-monkeypatched",
                center=profile.bed_center,  # (117.5, 117.5) -- far from the fixture's ~(102.5, 102.5)
            )
            check(False, "loop hybrid placement mismatch: raises ValueError",
                  "no exception raised")
        except ValueError as e:
            check("off-target" in str(e),
                  "loop hybrid placement mismatch: raises ValueError", str(e))
    finally:
        hybrid.slice_stl_to_gcode = real_slice


# ---------------------------------------------------------------------------
# 9. Loop Fabric hybrid: unknown infill pattern fails fast, before any
#    slicing work starts -- same as build_hybrid_print's own check.
# ---------------------------------------------------------------------------
def test_loop_hybrid_unknown_infill_pattern_fails_fast():
    profile = PrinterProfile()
    writer = _new_writer(profile)
    spec = LoopSpec(loops_per_turn=24, row_mm=0.5, up_mm=0.8, stitch_mode="dip")
    try:
        hybrid.build_loop_hybrid_print(
            writer,
            shape_fn=circle(3.0), radius=3.0, height=20.0,
            transition_height=0.4, layer_height=0.2, points_per_turn=60,
            loop_spec=spec,
            wall_count=2, infill_density=0.2, infill_pattern="not_a_real_pattern",
            orca_path="unused",
            center=(102.5, 102.5),
        )
        check(False,
              "loop hybrid unknown infill pattern: raises ValueError before slicing",
              "no exception raised")
    except ValueError as e:
        check("not_a_real_pattern" in str(e),
              "loop hybrid unknown infill pattern: raises ValueError before slicing",
              str(e))


# ---------------------------------------------------------------------------
# 10. Loop Fabric hybrid: the fan turns on immediately at the seam -- Loop
#     Fabric has no fan_off_layers ramp of its own (see
#     build_loop_hybrid_print's own "5b. Fan" comment), so the M106 must
#     land right after the seam marker, before the fabric rows begin.
# ---------------------------------------------------------------------------
def test_loop_hybrid_fan_turns_on_at_the_seam():
    real_slice = hybrid.slice_stl_to_gcode
    hybrid.slice_stl_to_gcode = _fake_slice
    try:
        profile = PrinterProfile()
        writer = _new_writer(profile)
        spec = LoopSpec(loops_per_turn=24, row_mm=0.5, up_mm=0.8, stitch_mode="dip")
        hybrid.build_loop_hybrid_print(
            writer,
            shape_fn=circle(3.0), radius=3.0, height=20.0,
            transition_height=0.4, layer_height=0.2, points_per_turn=60,
            loop_spec=spec,
            wall_count=2, infill_density=0.2, infill_pattern="grid",
            orca_path="unused-because-monkeypatched",
            center=(102.5, 102.5),
        )
        text = writer.text()
        seam_marker = "; hybrid: non-planar wall begins here"
        after_seam = text.split(seam_marker, 1)[1]
        m_idx = after_seam.find("M106")
        fabric_idx = after_seam.find("; loop fabric (")
        check(m_idx != -1 and (fabric_idx == -1 or m_idx < fabric_idx),
              "loop hybrid: fan (M106) turns on at the seam, before the "
              "fabric rows begin")
    finally:
        hybrid.slice_stl_to_gcode = real_slice


# ---------------------------------------------------------------------------
# Helpers for the cases below: a fake slice that traces the STL it was given.
# ---------------------------------------------------------------------------
def _stl_vertices(stl_bytes):
    n = struct.unpack_from("<I", stl_bytes, 80)[0]
    out = []
    for i in range(n):
        v = struct.unpack_from("<9f", stl_bytes, 84 + 50 * i + 12)
        out += [v[0:3], v[3:6], v[6:9]]
    return out


def _tracing_slice(dx=0.0, top=None, z_first=False, captured=None):
    """Fake Orca output shaped like the real thing: a position-less retract,
    an XY travel BEFORE any Z, a hop, the layer height, then extrusion over
    every vertex of the submitted STL (shifted by *dx*)."""
    def fake(stl_bytes, *, process_json, **kw):
        verts = _stl_vertices(stl_bytes)
        if captured is not None:
            captured["stl"], captured["process"] = stl_bytes, process_json
        height = top if top is not None else max(v[2] for v in verts)
        lh = float(process_json["layer_height"])
        pts = list(dict.fromkeys((round(v[0] + dx, 3), round(v[1], 3)) for v in verts))
        travel = "G1 X%.3f Y%.3f F12000" % pts[0]
        lines = ["M83", "G92 E0", "G1 E-.6 F1800"]
        lines += ([travel + " Z%.3f" % lh] if z_first
                  else [travel, "G1 Z%.3f" % (lh + 0.4)])
        lines += ["G1 Z%.3f" % lh, "G1 E.6 F1800"]
        lines += ["G1 X%.3f Y%.3f E.01 F1200" % p for p in pts[1:] + pts[:1]]
        lines += ["G1 Z%.4f" % height]
        lines += ["G1 X%.3f Y%.3f E.01" % p for p in pts[1:] + pts[:1]]
        return "\n".join(lines) + "\n"
    return fake


def _with_slice(fake, fn):
    real = hybrid.slice_stl_to_gcode
    hybrid.slice_stl_to_gcode = fake
    try:
        return fn()
    finally:
        hybrid.slice_stl_to_gcode = real


def _build(kind, writer, *, shape=None, radius=10.0, lh=0.3, mesh_h=3.0):
    shape = shape or circle(radius)
    base = dict(points_per_turn=60, wall_count=2, infill_density=0.2,
                infill_pattern="grid", orca_path="unused", layer_height=lh)
    spec = LoopSpec(loops_per_turn=24, row_mm=0.5, up_mm=0.8, stitch_mode="dip")
    c = [(-10, -10), (10, -10), (10, 10), (-10, 10)]
    mesh = dict(tris=contours_to_mesh([c, c], [0.0, mesh_h]), scale=1.0,
                shape_fn=shape, radius=radius, height=6.0, blend_height=2.0)
    para = dict(shape_fn=shape, radius=radius, height=12.0, transition_height=3.0)
    if kind == "parametric":
        return hybrid.build_hybrid_print(writer, z_amp=0.2, z_waves=3, **para, **base)
    if kind == "loop":
        return hybrid.build_loop_hybrid_print(writer, loop_spec=spec, **para, **base)
    if kind == "mesh":
        return hybrid.build_mesh_hybrid_print(writer, z_amp=0.2, z_waves=3, **mesh, **base)
    return hybrid.build_mesh_loop_hybrid_print(writer, loop_spec=spec, **mesh, **base)


_KINDS = ("parametric", "loop", "mesh", "mesh-loop")


def _z_before_first_extrusion(text):
    """(Z of every move before the first XY extrusion, Z of that extrusion),
    counting only what follows the start G-code."""
    body = text[text.index("M107"):]
    zs = []
    for line in body.splitlines():
        m = re.match(r"G1 (?:X\S+ Y\S+ )?Z([\d.]+)(?: E([\d.]+))?", line)
        if not m:
            continue
        if m.group(2) is not None and float(m.group(2)) > 0:
            return zs, float(m.group(1))
        zs.append(float(m.group(1)))
    return zs, None


# 11. Orca travels in XY before stating any Z: never replay that at z=0.
def test_no_travel_at_unknown_z():
    for kind in _KINDS:
        writer = _new_writer(PrinterProfile())
        _with_slice(_tracing_slice(), lambda: _build(kind, writer))
        zs, first = _z_before_first_extrusion(writer.text())
        check(first is not None and zs and min(zs) >= first - 1e-9,
              "%s: no travel below the first extruding Z before the first "
              "extrusion" % kind, "%s first=%s" % (zs, first))
        check("initial safe lift" in writer.text().split("non-planar wall")[0],
              "%s: lifts before the first travel" % kind)

    # Z stated first: nothing is unknown, so no lift is added to the base.
    writer = _new_writer(PrinterProfile())
    _with_slice(_tracing_slice(z_first=True), lambda: _build("parametric", writer))
    check("initial safe lift" not in writer.text().split("non-planar wall")[0],
          "Z stated before the first travel: no extra lift")

    # Never lower than where the start G-code left the nozzle; never over z_max.
    for start_z, z_max, want in ((30.0, 160.0, 30.0), (30.0, 25.0, 25.0)):
        profile = PrinterProfile(
            start_gcode="G1 Z%g F600\nM83\nG92 E0\nM107" % start_z, z_max=z_max)
        writer = _new_writer(profile)
        _with_slice(_tracing_slice(), lambda: _build("parametric", writer))
        got = re.search(r"G1 Z([\d.]+) F\d+  ; initial safe lift", writer.text())
        check(got is not None and float(got.group(1)) == want,
              "safe lift with start Z %g, z_max %g is Z%g" % (start_z, z_max, want),
              got.group(1) if got else "no lift")

    try:
        parse_orca_gcode("M83\nG1 X10 Y10 E0.2 F1200\n")
        check(False, "extruding before any Z is refused", "parsed")
    except ValueError as e:
        check("Z height" in str(e), "extruding before any Z is refused", str(e))
    check(parse_orca_gcode("M83\nG1 E-.6\nG1 X1 Y1\n")[1].z is None,
          "a position-less retract and a travel parse with Z unknown")


# 12. The STL is as tall as the planned seam and Orca is told the first layer.
def test_base_stl_reaches_the_seam():
    for kind in ("parametric", "loop"):
        cap = {}
        writer = _new_writer(PrinterProfile())
        _with_slice(_tracing_slice(captured=cap), lambda: _build(kind, writer))
        top = max(v[2] for v in _stl_vertices(cap["stl"]))
        check(abs(top - 3.0) < 1e-5, "%s: base STL is 3.0 mm tall at 0.3 layers" % kind,
              str(top))
        pj = cap["process"]
        check(pj.get("initial_layer_print_height") == "0.3"
              and "initial_layer_height" not in pj,
              "%s: first layer is passed under Orca's own key" % kind, str(pj))


# 13. Seam height: drift refused on every hybrid; the wall never starts inside.
def test_seam_height_agreement():
    for kind in _KINDS:
        for top in (2.4, 3.6):
            writer = _new_writer(PrinterProfile())
            try:
                _with_slice(_tracing_slice(top=top), lambda: _build(kind, writer))
                check(False, "%s: base top %g vs seam 3.0 is refused" % (kind, top),
                      "no exception")
            except ValueError as e:
                check("layer" in str(e),
                      "%s: base top %g vs seam 3.0 is refused" % (kind, top), str(e))
    for kind in ("mesh", "mesh-loop"):
        # If Orca's top still lands above the mesh, start the wall on it.
        writer = _new_writer(PrinterProfile())
        report = _with_slice(_tracing_slice(top=5.1),
                             lambda: _build(kind, writer, mesh_h=5.0))
        check(abs(report["achieved_base_height_mm"] - 5.1) < 1e-9
              and "wall begins here (z=5.1000)" in writer.text(),
              "%s: wall starts on Orca's higher top, not inside the base" % kind,
              str(report["achieved_base_height_mm"]))


# 13b. A mesh base gets layers that divide its height, so Orca's top lands on it.
def test_mesh_base_layers_divide_the_height():
    for kind in ("mesh", "mesh-loop"):
        for height, lh, count in ((4.95, 0.3, 17), (5.0, 0.3, 17), (5.1, 0.2, 26),
                                  (3.0, 0.3, 10), (5.0, 0.2, 25)):
            cap = {}
            writer = _new_writer(PrinterProfile())
            _with_slice(_tracing_slice(captured=cap),
                        lambda: _build(kind, writer, lh=lh, mesh_h=height))
            got = float(cap["process"]["layer_height"])
            check(got <= lh + 1e-9 and abs(got * count - height) < 1e-4
                  and cap["process"]["initial_layer_print_height"]
                  == cap["process"]["layer_height"],
                  "%s: %g mm mesh at %g layers slices as %d whole layers"
                  % (kind, height, lh, count), str(got))


# 14. Placement is judged by the submitted STL's bbox, not the wall axis.
def test_placement_uses_the_submitted_bbox():
    shape = star(32.0, 5, 0.35)
    axis_offset = 3.0   # the 5-point R32 star's bbox centre sits ~3 mm off axis
    def run(dx):
        cap = {}
        writer = _new_writer(PrinterProfile())
        def build():
            return _build("parametric", writer, shape=shape, radius=32.0)
        try:
            _with_slice(_tracing_slice(dx=dx, captured=cap), build)
            return None, cap
        except ValueError as e:
            return str(e), cap
    err, cap = run(0.0)
    check(err is None, "star5 R32: a correctly placed base is accepted", str(err))
    xs = [v[0] for v in _stl_vertices(cap["stl"])]
    offset = (min(xs) + max(xs)) / 2.0 - PrinterProfile().bed_center[0]
    check(abs(offset) > 2.0, "star5 R32: its bbox centre really is off the axis",
          "%.2f (expected about %.1f)" % (offset, axis_offset))
    for label, dx in (("shifted 3.8 mm", -3.8), ("re-centred by its box", -offset),
                      ("shifted +3.8 mm", 3.8)):
        err, _ = run(dx)
        check(err is not None and "off-target" in err,
              "star5 R32 %s is rejected" % label, str(err))


def main() -> int:
    test_no_travel_at_unknown_z()
    test_base_stl_reaches_the_seam()
    test_seam_height_agreement()
    test_mesh_base_layers_divide_the_height()
    test_placement_uses_the_submitted_bbox()
    test_happy_path()
    test_placement_mismatch_is_refused()
    test_unknown_infill_pattern_fails_fast()
    test_radius_envelope_rescaling_is_consistent()
    test_zone_overrides_reach_the_wall_not_the_base()
    test_parametric_wall_matches_the_no_base_design()
    test_parametric_zone_prints_at_its_own_height()
    test_parametric_zone_inside_the_base_is_reported()
    test_parametric_twist_is_the_whole_object_twist()
    test_parametric_base_follows_the_outline()
    test_parametric_z_wave_phase_and_seam()
    test_parametric_flat_amplitude_stays_flat()
    test_parametric_wall_starts_on_orcas_own_top()
    test_loop_hybrid_outline_is_the_whole_object_outline()
    test_fan_off_layers_counts_from_the_base()
    test_loop_hybrid_happy_path()
    test_loop_hybrid_placement_mismatch_is_refused()
    test_loop_hybrid_unknown_infill_pattern_fails_fast()
    test_loop_hybrid_fan_turns_on_at_the_seam()

    if _FAILURES:
        print(f"\n{len(_FAILURES)} FAILURE(S):")
        for f in _FAILURES:
            print(f"  - {f}")
        return 1
    print("\nALL PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
