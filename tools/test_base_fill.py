#!/usr/bin/env python3
"""The solid base gets the plastic its area has room for, on every shape.

Plain ``python tools/test_base_fill.py``: PASS/FAIL per case, non-zero exit on
failure. The expected amount is area x layer height, integrated here from the
outline alone, so nothing is taken from the generator under test. A star base
used to get 21% to 331% too much with no warning (loops crowd on its flanks).
"""
from __future__ import annotations

import math
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from trident_gcode.gcode import GcodeWriter
from trident_gcode.generators.base_fill import crowding_flow, layered_base_and_brim
from trident_gcode.generators.continuous_spiral import build_continuous_spiral
from trident_gcode.generators.profile_spiral import build_profile_spiral
from trident_gcode.paths import SpiralSpec, circle, star
from trident_gcode.printer_import import parse
from trident_gcode.printer_validate import default_lift_feed
from trident_gcode.profile import PrinterProfile
from trident_gcode.profile_stack import stack_from_shape

LH, LW, BASE = 0.3, 0.45, 3
FIL = math.pi * 1.75 ** 2 / 4
_FAILURES: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    print(f"PASS  {label}" if cond else f"FAIL  {label}  {detail}")
    if not cond:
        _FAILURES.append(label)


def area(shape) -> float:
    n = 7200
    return sum(shape(2 * math.pi * k / n) ** 2 for k in range(n)) * math.pi / n


def plastic_ratio(text: str, shape) -> float:
    """Plastic in the last base layer / (area x layer height)."""
    body = text.split("; solid base", 1)[1].split("; wall spiral", 1)[0]
    zs: dict[float, float] = {}
    for line in body.splitlines():
        z, e = re.search(r"\bZ([\d.]+)", line), re.search(r"\bE([\d.]+)", line)
        if line.startswith("G1") and z and e:
            key = round(float(z.group(1)), 3)
            zs[key] = zs.get(key, 0.0) + float(e.group(1)) * FIL
    return zs[max(zs)] / (area(shape) * LH)


def writer() -> GcodeWriter:
    return GcodeWriter(profile=PrinterProfile(), line_width=LW, layer_height=LH)


def main() -> int:
    shapes = [("circle", circle(30.0)), ("star 5 / 0.35", star(30.0, 5, 0.35)),
              ("star 6 / 0.4", star(30.0, 6, 0.4)), ("star 12 / 0.8", star(30.0, 12, 0.8))]
    for name, shape in shapes:
        for style in ("spiral", "concentric"):
            w = writer()
            build_continuous_spiral(w, SpiralSpec(height=6.0, layer_height=LH), shape,
                                    base_layers=BASE, base_style=style)
            got = plastic_ratio(w.text(), shape)
            # The Z ramp into the layer is a sliver counted at other heights.
            check(0.90 <= got <= 1.05, f"{name}, {style}: right amount of plastic", f"{got:.3f}")
        w = writer()
        contours = stack_from_shape(shape, 30.0, 6.0, LH, 240)
        build_profile_spiral(w, contours, [i * LH for i in range(len(contours))],
                             points_per_turn=240, base_layers=BASE)
        got = plastic_ratio(w.text(), shape)
        check(0.90 <= got <= 1.05, f"{name}, outline wall: right amount of plastic", f"{got:.3f}")
        flow = crowding_flow(shape, layered_base_and_brim(
            shape, LW, base_layers=2, brim_loops=2))
        check(all(0.0 < f <= 1.0 for f in flow), f"{name}: flow is only ever reduced",
              f"{min(flow)}..{max(flow)}")
        if name == "circle":
            check(set(flow) == {1.0}, "a circle is left exactly as it was")

    # The default end lift obeys the imported printer's own Z limit.
    for limit, want in ((4, 240), (10, 600), (25, 600), (None, 600),
                        (float("nan"), 600), (0, 600)):
        check(default_lift_feed(limit) == want, f"end lift with a Z limit of {limit}",
              str(default_lift_feed(limit)))

    for macro in ("PRINT_END", "END_PRINT"):
        raw = parse(f"[printer]\nkinematics: cartesian\nmax_velocity: 200\n"
                           f"[gcode_macro {macro}]\ngcode:\n  M104 S0\n", "printer.cfg")
        end = raw.fields.get("end_gcode")
        check(end is not None and end.value == macro, f"macro {macro} is used as end G-code", str(end))

    print(f"\n{len(_FAILURES)} FAILURE(S)" if _FAILURES else "\nALL PASS")
    return 1 if _FAILURES else 0


if __name__ == "__main__":
    raise SystemExit(main())
