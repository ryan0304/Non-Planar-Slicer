#!/usr/bin/env python3
"""Functional (non-byte-exact) tests for build_profile_spiral()'s Zone
Overrides support (trident_gcode/generators/profile_spiral.py).

Plain ``python tools/test_profile_spiral_zones.py``: prints PASS/FAIL per
case, exits non-zero on any failure. Mirrors tools/test_hybrid.py's style.

This is the CONTOUR-STACK counterpart to paths.py's spiral_path() zone
support (regression-tested byte-exact in ref_zone_overrides.gcode /
ref_zone_overlap.gcode) -- build_profile_spiral is the generator hybrid and
mesh-hybrid walls use, which had no Zone Override support at all until now.
check_regression.py already proves zones=None is byte-identical to before
this parameter existed; this file checks the ACTIVE-zone behavior, which
check_regression.py cannot (no existing reference passes zones=...).
"""
from __future__ import annotations

import math
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from trident_gcode.gcode import GcodeWriter
from trident_gcode.generators.continuous_spiral import build_continuous_spiral
from trident_gcode.generators.profile_spiral import build_profile_spiral
from trident_gcode.paths import (
    R_PATTERN_NAMES, SpiralSpec, ZoneOverride, _r_pattern_fn, circle, spiral_path, star)
from trident_gcode.point_edit import FFDSpec
from trident_gcode.profile import PrinterProfile
from trident_gcode.profile_stack import stack_from_shape


_FAILURES: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    if cond:
        print(f"PASS  {label}")
    else:
        print(f"FAIL  {label}  {detail}")
        _FAILURES.append(label)


_MOVE_RE = re.compile(r"^G1\b.*\bX([-\d.]+)\s+Y([-\d.]+)")


def _new_writer(profile, layer_height=0.5):
    return GcodeWriter(
        profile=profile, line_width=0.45, layer_height=layer_height,
        bed_temp=60.0, nozzle_temp=210.0, material="PLA",
        print_speed=40.0, first_layer_speed=20.0,
    )


def _run(zones=None, **kwargs):
    """Build a small circular wall (radius 5mm, height 10mm, 0.5mm layers,
    60 points/turn -- 21 rings, ~1260 wall points) and return the parsed
    (x, y) of every G1 move that carries both X and Y, in emission order.
    """
    profile = PrinterProfile()
    writer = _new_writer(profile)
    shape = circle(5.0)
    contours = stack_from_shape(shape, 5.0, 10.0, 0.5, 60)
    heights = [i * 0.5 for i in range(len(contours))]
    args = dict(points_per_turn=60, center=(profile.bed_center))
    args.update(kwargs)
    build_profile_spiral(writer, contours, heights, zones=zones, **args)
    text = writer.text()
    # Only the wall spiral's own G1 moves -- the two travel moves + unretract
    # emitted just before it also carry X/Y and would otherwise misalign
    # every turn-to-turn (index i vs i-points_per_turn) comparison below by
    # a constant few-point offset.
    wall_text = text.split("; wall spiral", 1)[1]
    pts = []
    for line in wall_text.splitlines():
        m = _MOVE_RE.match(line)
        if m:
            pts.append((float(m.group(1)), float(m.group(2))))
    return pts


def _dist(a, b):
    return ((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2) ** 0.5


# ---------------------------------------------------------------------------
# 1. zones=None and zones=[] are both byte-identical to omitting the param.
# ---------------------------------------------------------------------------
def test_no_zones_is_unchanged():
    baseline = _run(zones=None)
    omitted = _run()
    check(baseline == omitted,
          "zones=None matches the parameter being omitted entirely",
          f"{len(baseline)} vs {len(omitted)} points")
    empty = _run(zones=[])
    check(baseline == empty,
          "zones=[] (empty list) is byte-identical to zones=None",
          f"{len(baseline)} vs {len(empty)} points")


# ---------------------------------------------------------------------------
# 2. A texture zone displaces points INSIDE [t_lo, t_hi] and leaves every
#    point strictly outside the band (past its blend ramp) untouched.
# ---------------------------------------------------------------------------
def test_texture_zone_contained_to_its_band():
    baseline = _run(zones=None)
    zone = ZoneOverride(t_lo=0.3, t_hi=0.5, blend=0.02,
                         r_pattern="vwave", r_amp=2.0)
    zoned = _run(zones=[zone])
    check(len(baseline) == len(zoned),
          "texture zone: point count unchanged", f"{len(baseline)} vs {len(zoned)}")

    n = len(baseline)
    any_displaced_inside = False
    max_outside_diff = 0.0
    for i, (b, z) in enumerate(zip(baseline, zoned)):
        t = i / max(n - 1, 1)
        d = _dist(b, z)
        # Well outside the band + its blend ramp: must be an EXACT match.
        if t < 0.3 - 0.02 - 1e-9 or t > 0.5 + 0.02 + 1e-9:
            max_outside_diff = max(max_outside_diff, d)
        # Solidly inside (past the ramp on both sides): displacement expected.
        elif 0.3 + 0.02 < t < 0.5 - 0.02:
            if d > 1e-6:
                any_displaced_inside = True

    check(max_outside_diff < 1e-9,
          "texture zone: every point outside [t_lo-blend, t_hi+blend] is "
          "an EXACT match to the no-zone baseline", f"max diff {max_outside_diff}")
    check(any_displaced_inside,
          "texture zone: at least one point solidly inside the band is "
          "measurably displaced from the no-zone baseline")


# ---------------------------------------------------------------------------
# 3. A zone's own r_pattern works even when the GLOBAL r_pattern is None --
#    proves normals are computed whenever a zone needs them, not gated on
#    the global texture alone (the bug this task's own port must avoid).
# ---------------------------------------------------------------------------
def test_zone_texture_active_with_no_global_pattern():
    baseline = _run(zones=None)  # r_pattern defaults to None
    zone = ZoneOverride(t_lo=0.4, t_hi=0.6, blend=0.02,
                         r_pattern="hwave", r_amp=1.5)
    zoned = _run(zones=[zone])
    n = len(baseline)
    displaced = any(_dist(b, z) > 1e-6
                     for i, (b, z) in enumerate(zip(baseline, zoned))
                     if 0.4 + 0.02 < i / max(n - 1, 1) < 0.6 - 0.02)
    check(displaced,
          "a zone's own r_pattern displaces points even when the global "
          "r_pattern is None")


# ---------------------------------------------------------------------------
# 4. Overlapping zones: combined displacement never exceeds the deepest
#    single zone's own r_amp (weight-normalization proof).
# ---------------------------------------------------------------------------
def test_overlapping_zones_never_exceed_max_r_amp():
    z1 = ZoneOverride(t_lo=0.30, t_hi=0.55, blend=0.02, r_pattern="vwave", r_amp=1.0)
    z2 = ZoneOverride(t_lo=0.40, t_hi=0.65, blend=0.02, r_pattern="hwave", r_amp=3.0)
    baseline = _run(zones=None)
    zoned = _run(zones=[z1, z2])
    max_r_amp = max(z1.r_amp, z2.r_amp)
    n = len(baseline)
    worst = 0.0
    for i, (b, z) in enumerate(zip(baseline, zoned)):
        t = i / max(n - 1, 1)
        if 0.42 < t < 0.53:  # solidly inside BOTH bands' ramps
            worst = max(worst, _dist(b, z))
    check(worst <= max_r_amp + 1e-6,
          "overlapping zones: combined displacement never exceeds the "
          f"deepest zone's own r_amp ({max_r_amp})", f"worst observed: {worst}")


# ---------------------------------------------------------------------------
# 5. xy_twist_turns zone override: the extra rotation applied at height
#    fraction t must equal -zone_twist_integral(zone, t) * 2*pi (matching
#    spiral_path()'s own sign/scale convention exactly), checked directly
#    against the actual output geometry at several t values spanning
#    before/inside/after the zone -- proves the WIRING (sign, scale, which
#    function gets called) is correct. zone_twist_integral() itself is
#    already continuous by construction (closed-form integral of a
#    trapezoid) and is untouched, shared code -- not re-proven here.
# ---------------------------------------------------------------------------
def test_xy_twist_zone_matches_predicted_rotation():
    import math
    from trident_gcode.paths import zone_twist_integral

    # Points come back in bed-absolute coordinates (cx+px, cy+py) -- subtract
    # the same center _run() uses so atan2 reads the wall's own LOCAL angle;
    # otherwise a local rotation is swamped by the bed-center offset and
    # reads as near-zero (the print area does not allow centering at the
    # origin directly, so this subtraction is done here instead).
    cx, cy = PrinterProfile().bed_center
    zone = ZoneOverride(t_lo=0.3, t_hi=0.6, blend=0.05, xy_twist_turns=2.0)
    baseline = _run(zones=None, xy_twist_turns=0.0)
    zoned = _run(zones=[zone], xy_twist_turns=0.0)
    n = len(baseline)
    ppt = 60
    n_rings = n // ppt

    worst_err = 0.0
    for ring in (2, 6, 9, 11, 15, 18):
        if ring >= n_rings:
            continue
        j = 0  # angle index within the ring; frac = j/ppt = 0.0
        idx = ring * ppt + j
        t = ring / max(n_rings - 1, 1)  # matches the generator's own t at frac=0
        bx, by = baseline[idx]
        zx, zy = zoned[idx]
        base_theta = math.atan2(by - cy, bx - cx)
        zoned_theta = math.atan2(zy - cy, zx - cx)
        actual_delta = math.atan2(math.sin(zoned_theta - base_theta),
                                   math.cos(zoned_theta - base_theta))
        predicted_extra = ((zone.xy_twist_turns - 0.0)
                           * zone_twist_integral(zone, t))
        # POSITIVE: spiral_path() samples shape(theta - twist), so the shape
        # itself turns by +twist. This test once predicted the negative angle
        # and so locked in a mirrored twist on every profile-spiral wall.
        predicted_delta = math.atan2(
            math.sin(predicted_extra * 2.0 * math.pi),
            math.cos(predicted_extra * 2.0 * math.pi))
        err = abs(math.atan2(math.sin(actual_delta - predicted_delta),
                              math.cos(actual_delta - predicted_delta)))
        worst_err = max(worst_err, err)
    # Tolerance, not exact equality: G-code coordinates round-trip through
    # fixed-decimal text (a few 1e-4 mm), which shows up as ~1e-5 rad of
    # atan2 noise at this radius -- real, not a bug in the rotation math.
    check(worst_err < 1e-4,
          "xy_twist zone: actual point rotation at each sampled ring matches "
          "+zone_twist_integral(zone, t) * 2*pi exactly (same convention "
          "spiral_path() uses)", f"worst angular error {worst_err} rad")


# ---------------------------------------------------------------------------
# 6. An unknown r_pattern name on a ZONE fails the same way a bad global one
#    does -- fast, before any point is emitted.
# ---------------------------------------------------------------------------
def test_unknown_zone_pattern_raises():
    profile = PrinterProfile()
    writer = _new_writer(profile)
    shape = circle(5.0)
    contours = stack_from_shape(shape, 5.0, 10.0, 0.5, 60)
    heights = [i * 0.5 for i in range(len(contours))]
    bad_zone = ZoneOverride(t_lo=0.2, t_hi=0.4, r_pattern="not_a_real_pattern")
    try:
        build_profile_spiral(writer, contours, heights, points_per_turn=60,
                              center=profile.bed_center, zones=[bad_zone])
        check(False, "unknown zone r_pattern: raises ValueError", "no exception raised")
    except ValueError as e:
        check("not_a_real_pattern" in str(e),
              "unknown zone r_pattern: raises ValueError naming the bad pattern",
              str(e))


# ---------------------------------------------------------------------------
# Twist: a profile-spiral wall must match spiral_path() for the same design.
# ---------------------------------------------------------------------------
def _both_walls(shape, **kw):
    """(profile-spiral points, spiral_path points), both centred on (0, 0)."""
    n, lh, height = 240, 0.3, 12.0
    contours = stack_from_shape(shape, 20.0, height, lh, n)
    writer = GcodeWriter(profile=PrinterProfile(), layer_height=lh)
    build_profile_spiral(writer, contours,
                         [i * lh for i in range(len(contours))],
                         points_per_turn=n, **kw)
    cx, cy = PrinterProfile().bed_center
    body = writer.text().split("wall spiral", 1)[1]
    wall = [(float(x) - cx, float(y) - cy) for x, y in re.findall(
        r"^G1 X(\S+) Y(\S+) Z\S+ E[0-9]", body, re.M)]
    ref = spiral_path(SpiralSpec(base_radius=20.0, height=height,
                                 layer_height=lh, points_per_turn=n, **kw), shape)
    return wall, [(p.x, p.y) for p in ref]


def test_twist_turns_the_same_way_as_spiral_path():
    def lobe(points, ring):
        x, y = max(points[ring * 240:ring * 240 + 240], key=lambda p: math.hypot(*p))
        return (math.degrees(math.atan2(y, x)) + 45.0) % 90.0 - 45.0
    for label, kw in (("plain", dict(xy_twist_turns=0.05)),
                      ("zone", dict(zones=[ZoneOverride(t_lo=0.2, t_hi=0.6,
                                    blend=0.05, xy_twist_turns=0.1)]))):
        wall, ref = _both_walls(star(20.0, 4, 0.35), **kw)
        for ring in (10, 25, 38):
            check(abs(lobe(wall, ring) - lobe(ref, ring)) < 1.6,
                  "%s twist: lobe angle matches spiral_path at turn %d" % (label, ring),
                  "%.1f vs %.1f" % (lobe(wall, ring), lobe(ref, ring)))


def test_texture_keeps_its_depth_under_twist():
    wall, ref = _both_walls(circle(20.0), xy_twist_turns=0.25,
                            r_pattern="pleats", r_amp=2.0)
    for ring in (10, 25, 38):
        a = [math.hypot(*p) for p in wall[ring * 240:ring * 240 + 240]]
        b = [math.hypot(*p) for p in ref[ring * 240:ring * 240 + 240]]
        check(abs(min(a) - min(b)) < 0.1 and abs(max(a) - max(b)) < 0.1,
              "twisted texture depth matches spiral_path at turn %d" % ring,
              "%.2f-%.2f vs %.2f-%.2f" % (min(a), max(a), min(b), max(b)))


# ---------------------------------------------------------------------------
# No turn may sink into the one below (judged from the emitted G-code text).
# ---------------------------------------------------------------------------
_FLOOR_PPT = 240
_FLOOR_LH = 0.3


def _wall_z(text: str, start: str) -> list[float]:
    body = text.split(start, 1)[1]
    return [float(z) for z in re.findall(
        r"^G1 X\S+ Y\S+ Z(\S+) E[0-9]", body, re.M)]


def _sink(z: list[float], upto: int | None = None) -> float:
    """Worst shortfall (mm) below z(i-ppt) + 0.4*layer_height."""
    n = len(z) if upto is None else upto
    return max(z[i - _FLOOR_PPT] + 0.4 * _FLOOR_LH - z[i]
               for i in range(_FLOOR_PPT, n))


def _spiral(amp=None, base_layers=0, printer=None, start="wall spiral",
            **spec_kw):
    profile = printer or PrinterProfile()
    writer = GcodeWriter(profile=profile, layer_height=_FLOOR_LH)
    kw = dict(base_radius=30.0, height=12.0, layer_height=_FLOOR_LH,
              z_waves=4)
    if amp is not None:
        kw.update(z_amp=1.0, z_amp_ramp=0.0, z_amp_envelope=lambda t: amp(t))
    edits = {k: spec_kw.pop(k) for k in list(spec_kw) if k.startswith("point_")}
    kw.update(spec_kw)
    report = build_continuous_spiral(writer, SpiralSpec(**kw),
                                     base_layers=base_layers, **edits)
    if not base_layers:
        start = "move to spiral start"
    return report, writer, _wall_z(writer.text(), start)


def test_wave_never_goes_below_the_base_top():
    top = _FLOOR_LH * 2                  # second base disk, squish 1.0
    report, writer, z = _spiral(amp=lambda t: 0.5, base_layers=2)
    check(min(z) >= top - 1e-4, "wall never below the base top it stands on",
          "min Z %.3f, base top %.3f" % (min(z), top))
    check(_sink(z) <= 2e-4, "flat full-amplitude wave keeps the turn floor",
          "sinks %.3f" % _sink(z))
    check(writer.z_floor_events > 0 and report["z_floor_events"] > 0,
          "raising the wall is counted")


def test_z_twist_never_sinks_into_the_previous_turn():
    from trident_gcode.profile import PRINTER_PROFILES
    amp = lambda t: 4.0 * min(1.0, t / 0.3)
    _r, _w, z = _spiral(amp=amp, printer=PRINTER_PROFILES["bambu_a1"],
                        height=30.0, z_waves=2, z_twist_turns=2.0)
    check(_sink(z) <= 2e-4, "rotating 4mm wave keeps the turn floor",
          "sinks %.3f" % _sink(z))


def test_point_ffd_is_capped_and_floored():
    cage = [[[0.0, 0.0, 4.0 if j % 2 else -4.0] for j in range(6)]
            for _ in range(4)]
    report, _w, z = _spiral(base_layers=4, height=20.0,
                            point_ffd=FFDSpec(cage=cage, strength=2.0))
    check(min(z) >= 4 * _FLOOR_LH - 1e-4, "point FFD never dips into the base",
          "min Z %.3f" % min(z))
    check(_sink(z) <= 2e-4, "point FFD keeps the turn floor",
          "sinks %.3f" % _sink(z))
    check(max(z) <= 4 * _FLOOR_LH + 20.0 + PrinterProfile().z_amp_max + 1e-3,
          "FFD |dz| is capped at z_amp_max", "max Z %.3f" % max(z))
    check(abs(report["top_z_mm"] - max(z)) < 0.01 + 1e-9,
          "reported top Z matches the floored wall",
          "%s vs %.3f" % (report["top_z_mm"], max(z)))


def test_wave_below_the_bed_is_still_refused():
    try:
        _spiral(amp=lambda t: 0.95)
        refused = False
    except ValueError as e:
        refused = "floor" in str(e)
    check(refused, "a wall asked to go under the bed plate is refused, not floored")


def test_floor_is_a_noop_on_an_ordinary_design():
    report, writer, _z = _spiral(height=20.0, z_amp=0.8)
    check(writer.z_floor_events == 0 and report["z_floor_events"] == 0,
          "default waves are not touched by the floor",
          str(writer.z_floor_events))


def test_profile_spiral_wall_obeys_the_floor_on_a_base():
    contours = stack_from_shape(circle(30.0), 30.0, 12.0, _FLOOR_LH, _FLOOR_PPT)
    heights = [i * _FLOOR_LH for i in range(len(contours))]
    writer = GcodeWriter(profile=PrinterProfile(), layer_height=_FLOOR_LH)
    build_profile_spiral(writer, contours, heights, points_per_turn=_FLOOR_PPT,
                         z_amp=0.5, z_amp_ramp=0.0, base_layers=2)
    z = _wall_z(writer.text(), "wall spiral")
    lead_out = len(z) - _FLOOR_PPT
    check(min(z) >= 2 * _FLOOR_LH - 1e-4, "profile wall never below its base top",
          "min Z %.3f" % min(z))
    check(_sink(z, lead_out) <= 2e-4, "profile wall keeps the turn floor",
          "sinks %.3f" % _sink(z, lead_out))
    check(all(z[i] >= z[i - _FLOOR_PPT] - 1e-4 for i in range(lead_out, len(z))),
          "flat lead-out turn is never below the turn underneath")


def test_no_texture_goes_deeper_than_its_depth():
    # "hammered" adds three waves and used to cut 1.6 times its depth setting.
    for name in R_PATTERN_NAMES:
        fn = _r_pattern_fn(name)
        worst = max(abs(fn(a * 0.17, b * 0.13))
                    for a in range(440) for b in range(300))
        check(0.5 < worst <= 1.0 + 1e-9, f"{name} stays within its depth",
              f"reaches {worst:.3f} times it")


def main() -> int:
    test_no_texture_goes_deeper_than_its_depth()
    test_twist_turns_the_same_way_as_spiral_path()
    test_texture_keeps_its_depth_under_twist()
    test_wave_never_goes_below_the_base_top()
    test_z_twist_never_sinks_into_the_previous_turn()
    test_point_ffd_is_capped_and_floored()
    test_wave_below_the_bed_is_still_refused()
    test_floor_is_a_noop_on_an_ordinary_design()
    test_profile_spiral_wall_obeys_the_floor_on_a_base()
    test_no_zones_is_unchanged()
    test_texture_zone_contained_to_its_band()
    test_zone_texture_active_with_no_global_pattern()
    test_overlapping_zones_never_exceed_max_r_amp()
    test_xy_twist_zone_matches_predicted_rotation()
    test_unknown_zone_pattern_raises()

    if _FAILURES:
        print(f"\n{len(_FAILURES)} FAILURE(S):")
        for f in _FAILURES:
            print(f"  - {f}")
        return 1
    print("\nALL PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
