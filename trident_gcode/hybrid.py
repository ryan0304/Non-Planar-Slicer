"""Orchestrate a hybrid planar-base + non-planar-spiral print.

Solid planar layers (real walls + infill, sliced by OrcaSlicer) from z=0 up
to a chosen transition height, then the existing non-planar spiral continues
above that height to the top of the model -- v1's single-split scope for
combining planar and non-planar printing in one print.

Two entry points, differing only in where the planar base comes from and, as
a direct consequence, in what `height` means:

* :func:`build_hybrid_print` -- the base is a silhouette extrusion of the same
  parametric shape as the wall, and `height` is the WHOLE object (the base
  eats into it).
* :func:`build_mesh_hybrid_print` -- the base is the user's own imported STL,
  sliced by Orca as a true solid so holes and internal features survive, and
  `height` is ONLY the non-planar wall ABOVE the mesh (a 20 mm mount plus
  height=200 is a 220 mm object).

Both cross Orca's trust boundary through the single shared
:func:`_slice_replay_and_seam`, so neither can grow a weaker version of the
parse/replay/placement/retract sequence than the other.

Orca's own text output is never trusted or emitted verbatim: it is parsed
(orca_gcode_parser.py) and replayed (orca_replay.py) onto this app's own
GcodeWriter, so every existing safety check (_check_bounds, non-finite
rejection, PrinterProfile clamps) applies to the planar portion exactly as
it does to the non-planar portion. There is no silent fallback to a
non-planar-only print anywhere in this module -- every failure raises.
"""
from __future__ import annotations

import itertools
import math
import struct
from dataclasses import dataclass
from typing import Callable

from .blobs import LoopSpec
from .gcode import GcodeWriter
from .mesh import Triangle, mesh_bounds, slice_outer_loop
from .orca import FilamentSettings
from .orca_gcode_parser import parse_orca_gcode
from .orca_replay import replay_moves_onto_writer
from .orca_slice import (
    build_filament_json,
    build_machine_json,
    build_process_json,
    slice_stl_to_gcode,
)
from .profile_stack import (
    _blend_weight,
    blend_stack,
    mesh_xy_midpoint,
    stack_from_shape,
    top_contour_from_mesh,
)
from .stl_export import contours_to_mesh, write_binary_stl
from .generators.loop_fabric import build_loop_fabric
from .generators.profile_spiral import _MAX_AMP_STEP, build_profile_spiral
from .paths import (
    _R_PATTERNS,
    ZoneOverride,
    _fade_envelope,
    cage_scale,
    zone_twist_integral,
)

_PLACEMENT_TOLERANCE_MM = 2.0

# How far the top of Orca's own extruding moves may sit from the seam height
# this module predicted before slicing, as a FRACTION OF ONE LAYER. Half a
# layer is the whole slack the layer-count rounding can produce, so anything
# beyond it means Orca added or dropped a whole layer -- which would leave the
# non-planar wall starting a layer above or below the surface it is supposed to
# land on. Expressed as a fraction of the caller's own layer_height rather than
# a millimetre figure: this is a rounding tolerance, not a machine limit, and
# it must scale with whatever layer height the caller asked for.
_SEAM_Z_TOLERANCE_LAYERS = 0.5


def _stl_xy_center(stl_bytes: bytes) -> tuple[float, float]:
    """XY bounding-box centre of the binary STL handed to Orca."""
    count = struct.unpack_from("<I", stl_bytes, 80)[0]
    xs: list[float] = []
    ys: list[float] = []
    for i in range(count):
        v = struct.unpack_from("<9f", stl_bytes, 84 + 50 * i + 12)
        xs += (v[0], v[3], v[6])
        ys += (v[1], v[4], v[7])
    return (min(xs) + max(xs)) / 2.0, (min(ys) + max(ys)) / 2.0


def _mesh_base_layers(mesh_height: float, layer_height: float) -> tuple[int, float]:
    """(layer count, layer height) that put a mesh base's printed top exactly
    on the mesh's own top.

    A mesh is rarely a whole number of layers tall, and Orca's top then lands
    up to half a layer above or below it -- a wall started at the mesh height
    would plough into the base or float. The base's layers are thinned (never
    thickened) to divide the height exactly.
    """
    # 1e-4 layers: float32 STL noise must not add a layer to an exact multiple.
    count = max(1, math.ceil(mesh_height / layer_height - 1e-4))
    return count, mesh_height / count


def _check_seam_height(orca_top_z: float, seam_z: float,
                       layer_height: float) -> None:
    """Raise if Orca added or dropped a layer relative to the planned seam."""
    tolerance = _SEAM_Z_TOLERANCE_LAYERS * layer_height
    # 1e-6: a top exactly half a layer off is legitimate rounding, and must
    # not be rejected for float noise alone.
    if abs(orca_top_z - seam_z) > tolerance + 1e-6:
        raise ValueError(
            "OrcaSlicer's base tops out at z=%.4f mm but the seam was planned "
            "for z=%.4f mm (tolerance %.4f mm, half a layer): Orca added or "
            "dropped a layer, so the wall's first ring no longer matches the "
            "surface under it. Refusing to continue." % (
                orca_top_z, seam_z, tolerance))


def _nearest_ring_index(ring, target: tuple[float, float]) -> int:
    """Index into ``ring`` (a list of (x, y) points, both in the SAME local
    frame as ``target``) whose point sits nearest ``target``.

    Brute-force distance scan -- ``ring`` is at most a few hundred points
    (``points_per_turn``), which costs nothing next to the OrcaSlicer
    subprocess call that always precedes every use of this function. Mirrors
    ``trident_gcode/mesh.py``'s ``align_start()``, generalized to return the
    index rather than rotating the list in place: a caller here needs the
    SAME index reused as a ``theta0`` offset for a SEPARATE ring
    (``stack_from_shape``'s parametric layers) that must stay index-aligned
    with whichever ring this was computed against.
    """
    tx, ty = target
    best_i, best_d2 = 0, None
    for i, (x, y) in enumerate(ring):
        d2 = (x - tx) ** 2 + (y - ty) ** 2
        if best_d2 is None or d2 < best_d2:
            best_d2 = d2
            best_i = i
    return best_i


# ---------------------------------------------------------------------------
# Planar-base cooling curve (layer-time driven).
# ---------------------------------------------------------------------------
#
# WHAT THIS IS -- AND WHAT IT IS NOT
# ----------------------------------
# This reproduces the SHAPE of the cooling model OrcaSlicer/PrusaSlicer expose
# in "Material settings > Cooling" (min/max fan speed with a layer-time
# threshold each, "keep fan always on", "no cooling for the first N layers").
# It is a BEST-EFFORT REPRODUCTION WRITTEN FROM MEMORY OF THE DOCUMENTED
# BEHAVIOUR. It has NOT been verified against OrcaSlicer's actual source, and
# it is NOT a confirmed spec. Deliberately NOT reproduced: Orca's "full fan
# speed at layer N" ramp -- a second, rarely-needed axis (a linear 0->100%
# ramp between the no-cooling phase and the layer-time curve) that added a
# third region to reason about for a case the no-cooling-layers + min-speed
# combination already covers well enough. One specific point below is this
# module's own reasonable-but-unconfirmed reading:
#
#   * "keep fan always on" is implemented as a FLOOR at *min_speed* during the
#     no-cooling-for-first-N-layers phase (instead of a true 0), because that
#     is the only interpretation of "always on" that does anything at all in
#     that phase. Orca's exact internal behaviour here is not confirmed.
#
# Orca's OWN fan output is never consulted for any of this: M106/M107 are in
# orca_gcode_parser.py's _IGNORED_COMMANDS and never reach a move. The layer
# TIMES fed to this model are computed by this module from Orca's already-
# trusted geometry/feedrate data (the same OrcaMove fields orca_replay.py
# already derives line width and speed from), never from Orca's text fan
# commands. That keeps orca_replay.py's invariant intact: "fan speed... never
# read from Orca's text at all".


@dataclass(frozen=True)
class BaseFanCurve:
    """Layer-time-driven part-cooling curve for a hybrid print's PLANAR BASE.

    Bundled as one object rather than seven loose keyword arguments so the
    whole feature is one parameter to thread through, and so "the curve is
    off" is a single ``None`` rather than seven values that each have to be
    checked for an untouched default -- see :func:`_slice_replay_and_seam`.
    The server builds it in ``serve.py::_parse_base_fan_curve``; when the
    master gate is off, that function returns ``None`` and NOTHING here is
    ever consulted, which is what makes the existing regression references
    trivially byte-identical.

    Scope: the planar base ONLY. The non-planar wall has its own, entirely
    separate tilt-driven fan_overhang_min/fan_overhang_max ramp
    (build_profile_spiral), untouched by this.

    off_layers
        Layer count (0-based, from the base's own first layer) printed with
        no cooling. 0 = none.
    min_speed / min_layer_time_s
        Fan fraction (0..1) for a SLOW layer, and the layer time at or above
        which it applies. A slow layer has had longer to cool on its own.
    max_speed / max_layer_time_s
        Fan fraction (0..1) for a FAST layer, and the layer time at or below
        which it applies. Normally max_layer_time_s < min_layer_time_s.
    always_on
        Floor the fan at *min_speed* during the *off_layers* phase instead of
        turning it fully off.
    """

    off_layers: int = 0
    min_speed: float = 0.0
    min_layer_time_s: float = 10.0
    max_speed: float = 1.0
    max_layer_time_s: float = 3.0
    always_on: bool = False

    def fraction_for(self, layer_index: int, layer_time_s: float) -> float:
        """Fan fraction (0..1) for a base layer, from its APPROXIMATE print
        time. See :func:`base_fan_fraction` -- this is a thin bound form of
        it so callers cannot pass the six knobs in the wrong order.
        """
        return base_fan_fraction(
            layer_index, layer_time_s,
            off_layers=self.off_layers,
            min_speed=self.min_speed,
            min_layer_time_s=self.min_layer_time_s,
            max_speed=self.max_speed,
            max_layer_time_s=self.max_layer_time_s,
            always_on=self.always_on,
        )


def base_fan_fraction(
    layer_index: int,
    layer_time_s: float,
    *,
    off_layers: int = 0,
    min_speed: float = 0.0,
    min_layer_time_s: float = 10.0,
    max_speed: float = 1.0,
    max_layer_time_s: float = 3.0,
    always_on: bool = False,
) -> float:
    """The whole cooling model, as one pure function of (layer index, layer
    time). Returns a fraction in 0..1.

    Two regions, tested in this order:

    1. ``layer_index < off_layers`` -- no cooling. Returns 0.0, or
       *min_speed* when *always_on* (this module's own unconfirmed reading of
       "keep fan always on"; see this section's header comment).
    2. Otherwise -- linear interpolation on LAYER TIME between *min_speed*
       (at or above *min_layer_time_s*: a slow layer needs less help) and
       *max_speed* (at or below *max_layer_time_s*: a fast layer needs more).

    DEGENERATE-THRESHOLD GUARD: region 2 divides by
    ``min_layer_time_s - max_layer_time_s``. If the caller hands over
    thresholds that are equal or in the WRONG order (min <= max), there is no
    interval to interpolate across, so this collapses to a clean STEP at
    *max_layer_time_s* (max_speed at or below it, min_speed above it) rather
    than dividing by zero or returning a negative/over-unity interpolation
    fraction. serve.py rejects that ordering at the request boundary anyway;
    this guard exists so a direct Python caller cannot reach a ZeroDivision
    or an out-of-range fan value either.

    Non-finite inputs are REJECTED, not clamped -- CLAUDE.md's standing rule.
    A NaN layer time would compare False against every threshold below and
    slip out as a NaN fan fraction, which set_fan() would then pass to
    int(round(...)) as a hard crash at best and a wrong M106 at worst.
    """
    if not isinstance(layer_time_s, (int, float)) or isinstance(layer_time_s, bool) \
            or not math.isfinite(float(layer_time_s)):
        raise ValueError(
            "layer_time_s must be a finite number, got %r -- a non-finite "
            "value passes every comparison below instead of tripping it, so "
            "it is rejected here rather than clamped" % (layer_time_s,))
    for name, val in (("min_speed", min_speed), ("max_speed", max_speed),
                      ("min_layer_time_s", min_layer_time_s),
                      ("max_layer_time_s", max_layer_time_s)):
        if not isinstance(val, (int, float)) or isinstance(val, bool) \
                or not math.isfinite(float(val)):
            raise ValueError(
                "%s must be a finite number, got %r" % (name, val))

    lo = min(max(float(min_speed), 0.0), 1.0)
    hi = min(max(float(max_speed), 0.0), 1.0)

    # 1. No-cooling phase.
    if layer_index < off_layers:
        return lo if always_on else 0.0

    # 2. Layer-time interpolation.
    interval = float(min_layer_time_s) - float(max_layer_time_s)
    if interval <= 0.0:
        # Degenerate/inverted thresholds -- step, do not divide. See docstring.
        return hi if layer_time_s <= max_layer_time_s else lo
    if layer_time_s >= min_layer_time_s:
        return lo
    if layer_time_s <= max_layer_time_s:
        return hi
    f = (float(min_layer_time_s) - float(layer_time_s)) / interval
    return min(max(lo + f * (hi - lo), 0.0), 1.0)


@dataclass(frozen=True)
class _LayerRun:
    """One contiguous run of Orca moves belonging to a single base layer."""

    layer_index: int | None   # None only for a leading run with no extrusion yet
    moves: list
    time_s: float


def _layer_runs(moves: list, *, layer_height: float, initial_feed: float) -> list[_LayerRun]:
    """Split a parsed Orca move list into per-layer runs, each carrying an
    APPROXIMATE print time in seconds.

    A new layer starts at the first EXTRUDING move whose Z differs from the
    Z the current layer is being printed at, and layers are then numbered
    sequentially from 0 for the base's own first printed layer -- which is
    what every field on BaseFanCurve means by "layer".

    NOT ``round(move.z / layer_height)``, which was the obvious first choice
    and is wrong in a way that only shows up on real output. Measured against
    a live OrcaSlicer 0.3 mm slice of this app's own parametric base, Orca
    printed its layers at z = 0.2, 0.5, 0.8, 1.1 ... -- a 0.2 mm FIRST layer
    with 0.3 mm steps on top, not the uniform 0.3 mm grid the process JSON
    asked for. That makes z/layer_height a sequence of 0.667, 1.667, 2.667...
    which rounds fine here but sits half a step away from the .5 boundaries
    where Python's round() switches to banker's rounding: a different
    first-layer height (0.15 on 0.3, say) puts every layer exactly on .5, and
    round() would then map two adjacent layers onto the SAME index, silently
    merging them into one fan step. Comparing Z directly cannot do that, and
    needs no assumption about Orca's layer grid at all. *layer_height* is
    still taken as an argument because it sets the "is this a different
    layer" tolerance below.

    Numbering from the base's first printed layer (rather than from z=0) is
    also what makes "no cooling for the first 2 layers" mean two layers:
    Orca's first layer prints at a positive Z, so any absolute-Z-derived
    index starts at 1 and would leave only one layer uncooled.

    Taking the index from extruding moves only means a Z-hop travel cannot
    invent a spurious layer: travels simply join whichever layer is currently
    open, so a run always begins at the first extrusion of its layer, which is
    exactly where a fan change wants to land.

    TIME IS AN APPROXIMATION, deliberately. It sums
    ``3d_segment_length / requested_feed`` over the layer's extruding moves,
    using Orca's OWN requested feedrate -- not the post-clamp speed the real
    replay will actually use after GcodeWriter's clamp_feedrate_for_z() and
    volumetric-flow cap, and with no acceleration/jerk model at all. It is a
    FIRST-PASS HEURISTIC, not a validated print-time estimate: on a small,
    fast layer where the writer clamps hard, the real layer takes longer than
    this says, so the computed fan runs slightly hotter (faster) than a true
    time would ask for. Getting the exact figure would mean replaying the
    whole base a second time just to measure it, which doubles the work done
    at this app's one trust boundary with Orca for a marginal accuracy gain --
    not worth it.

    ``feed_mm_s is None`` means "F unchanged from the previous move" (Orca's
    own convention, normalized by orca_gcode_parser.py), so the last non-None
    value carries forward. *initial_feed* seeds it for the moves before Orca's
    first F word -- pass ``writer.print_speed``, matching the exact fallback
    ``GcodeWriter.extrude_to`` itself applies for a speed of None.
    """
    # "Different layer" tolerance. A fraction of the layer height rather than
    # a fixed millimetre figure so it scales with whatever the caller asked
    # for, and small enough that even a very fine adaptive layer still reads
    # as a new layer -- planar layers hold Z exactly constant while extruding,
    # so anything above float noise is a real change.
    eps_z = max(layer_height * 0.01, 1e-6)

    runs: list[_LayerRun] = []
    prev = (0.0, 0.0, 0.0)   # the parser's own starting position default
    feed = float(initial_feed)
    cur_index: int | None = None
    cur_z: float | None = None
    cur_moves: list = []
    cur_time = 0.0

    for move in moves:
        if move.feed_mm_s is not None:
            feed = move.feed_mm_s
        z = prev[2] if move.z is None else move.z
        extruding = (move.z is not None and move.e_delta is not None
                     and move.e_delta > 0)
        if extruding:
            if cur_index is None:
                cur_index, cur_z = 0, move.z
            elif abs(move.z - cur_z) > eps_z:
                runs.append(_LayerRun(cur_index, cur_moves, cur_time))
                cur_moves, cur_time = [], 0.0
                cur_index, cur_z = cur_index + 1, move.z
        cur_moves.append(move)
        if extruding and feed > 0.0:
            cur_time += math.dist((move.x, move.y, z), prev) / feed
        prev = (move.x, move.y, z)

    if cur_moves:
        runs.append(_LayerRun(cur_index, cur_moves, cur_time))
    return runs


_REPLAY_COUNTERS = (
    "extrude_count", "travel_count", "retract_count", "unretract_count",
    "filament_mm",
)


def _merge_replay_reports(reports: list[dict]) -> dict:
    """Combine the per-layer replay reports into the single dict the one-call
    path returns, so callers downstream cannot tell the two paths apart.

    Every counter sums. ``ends_retracted`` takes the last report that
    actually SAW a retract/unretract/extrude -- not simply the last report.
    replay_moves_onto_writer's local ``retracted`` flag starts False on every
    call, so a trailing run made only of travels would report False even
    though the extruder is still retracted, and _slice_replay_and_seam would
    then emit a SECOND retract on top of the first (GcodeWriter.retract() has
    no double-retract guard). Carrying the flag across silent runs reproduces
    the single-call semantics exactly.
    """
    merged = {name: 0 for name in _REPLAY_COUNTERS}
    merged["filament_mm"] = 0.0
    ends_retracted = False
    for report in reports:
        for name in _REPLAY_COUNTERS:
            merged[name] += report.get(name, 0)
        if (report.get("retract_count", 0) or report.get("unretract_count", 0)
                or report.get("extrude_count", 0)):
            ends_retracted = report.get("ends_retracted", False)
    merged["ends_retracted"] = ends_retracted
    return merged


# ---------------------------------------------------------------------------
# Parametric hybrid: the design is a WHOLE-object design, the wall generator
# only ever sees the part above the seam.
#
# build_profile_spiral runs its own height fraction u = 0..1 over the wall it
# is given. The same design without a base has t = 0..1 over the whole object,
# and at the same printed Z the two are related by t = s + k*u (s: fraction at
# the seam, k: fraction the wall spans). Everything that varies with height is
# re-expressed in u here, and whatever shapes the outline (twist, cage,
# ovality, spine) is applied to the base as well, or the wall would start
# beside it rather than on it.
# ---------------------------------------------------------------------------

_pattern_ids = itertools.count()


def _twist_turns(t: float, xy_twist: float,
                 zones: "list[ZoneOverride] | None") -> float:
    """Accumulated xy-twist, in turns, at whole-object height fraction *t*."""
    turns = xy_twist * t
    for z in zones or ():
        if z.xy_twist_turns is not None:
            turns += (z.xy_twist_turns - xy_twist) * zone_twist_integral(z, t)
    return turns


def _deform_base(contours: list, height: float, layer_height: float, *,
                 xy_twist: float = 0.0, zones: "list | None" = None,
                 cage: list | None = None, ovality: float = 0.0,
                 spine_offset=None) -> list:
    """Give the planar base the outline the whole-object design has at each of
    its rings. Returns *contours* untouched when nothing shapes the outline.
    """
    twisted = xy_twist != 0.0 or any(
        z.xy_twist_turns is not None for z in zones or ())
    if not (twisted or cage is not None or ovality != 0.0
            or spine_offset is not None):
        return contours
    out = []
    for i, ring in enumerate(contours):
        t = min(1.0, i * layer_height / height)
        angle = 2.0 * math.pi * _twist_turns(t, xy_twist, zones)
        cos_a, sin_a = math.cos(angle), math.sin(angle)
        sdx, sdy = spine_offset(t) if spine_offset is not None else (0.0, 0.0)
        new_ring = []
        for j, (x, y) in enumerate(ring):
            if angle != 0.0:
                x, y = x * cos_a - y * sin_a, x * sin_a + y * cos_a
            if cage is not None:
                scale = cage_scale(
                    cage, 2.0 * math.pi * j / len(ring) + angle, t)
                x, y = x * scale, y * scale
            new_ring.append((x * (1.0 + ovality) + sdx,
                             y * (1.0 - ovality) + sdy))
        out.append(new_ring)
    return out


def _shifted_pattern(name: str, da: float, db: float, registered: list) -> str:
    """Name of a temporary radial pattern equal to *name* at (a+da, b+db).

    build_profile_spiral has no parameter for a vertical phase, or for a
    per-zone angular one. The caller removes every key in *registered*.
    """
    fn = _R_PATTERNS.get(name)
    if fn is None or (da == 0.0 and db == 0.0):
        return name
    key = "%s@hybrid%d" % (name, next(_pattern_ids))
    _R_PATTERNS[key] = lambda a, b: fn(a + da, b + db)
    registered.append(key)
    return key


def _build_wall(writer: GcodeWriter, contours: list, *, height: float,
                seam_z: float, base_layer_count: int, theta0: float,
                amp_envelope, kwargs: dict, **fixed) -> tuple[dict, list]:
    """build_profile_spiral over the wall, re-expressing the whole-object
    design *kwargs* in the wall's own height fraction. Returns
    ``(wall_report, zone_notes)``.
    """
    kw = dict(kwargs)
    lh = writer.layer_height
    n_turns = max(len(contours) - 1, 1)
    # No-base designs start their spiral one layer up, so height fraction 0 is
    # Z = one layer: the same printed Z is the same fraction in both.
    s = (seam_z - lh) / height
    k = n_turns * lh / height

    def t_of(u):
        return min(1.0, s + k * u)

    xy_twist = kw.pop("xy_twist_turns", 0.0)
    zones = kw.pop("zones", None) or []
    cage = kw.pop("cage", None)
    notes: list[str] = []

    # -- radial texture: phases --------------------------------------------
    r_pattern = kw.get("r_pattern")
    r_waves = kw.get("r_waves", 12)
    r_bands = kw.get("r_bands", 6.0)
    r_phase = kw.get("r_phase", 0.0)
    # The texture stays put on the bed while the outline twists under it.
    bed_turns = r_waves * xy_twist
    r_twist = kw.get("r_twist_turns", 0.0) + bed_turns
    # Odd/even turns are counted from the bed in the whole-object design.
    alternate_flip = (0.5 if kw.get("r_alternate")
                      and (base_layer_count - 1) % 2 == 1 else 0.0)
    band_shift = 2.0 * math.pi * r_bands * s

    registered: list = []
    try:
        wall_zones = []
        for z in zones:
            textured = (z.r_pattern is not None or z.r_amp is not None
                        or z.r_twist_turns is not None)
            # Zone t -> Z is one layer + t*height, as everywhere else.
            inside_base = lh + z.t_hi * height <= seam_z + 1e-9
            if inside_base and textured:
                notes.append(
                    "Z %.1f-%.1f mm is inside the planar base (top Z %.1f mm), "
                    "which carries no zone texture - that zone's texture is "
                    "NOT printed%s." % (
                        lh + z.t_lo * height, lh + z.t_hi * height, seam_z,
                        " (its twist still applies)"
                        if z.xy_twist_turns is not None else ""))
            if inside_base and z.xy_twist_turns is None:
                continue
            # A zone crossing the seam keeps a negative t_lo: the wall then
            # starts part-way through it, as the design does at that Z.
            name = z.r_pattern
            twist = z.r_twist_turns
            if textured:
                da = 0.0
                if twist is not None:
                    twist += bed_turns
                    da = 2.0 * math.pi * (twist - r_twist) * s
                    twist *= k
                used = name if name is not None else r_pattern
                if used and not (name is None and da == 0.0):
                    name = _shifted_pattern(used, da, band_shift, registered)
            wall_zones.append(ZoneOverride(
                t_lo=(z.t_lo - s) / k, t_hi=(z.t_hi - s) / k,
                blend=z.blend / k, r_pattern=name, r_amp=z.r_amp,
                r_twist_turns=twist,
                xy_twist_turns=(None if z.xy_twist_turns is None
                                else z.xy_twist_turns * k)))
        if xy_twist != 0.0:
            # A zone lying wholly below u=0 adds a constant: the twist already
            # accumulated at the seam. Built this way, not by rotating the
            # contours, so it turns the same way the generator's own twist does.
            wall_zones.append(ZoneOverride(
                t_lo=-1.0, t_hi=0.0, blend=0.0,
                xy_twist_turns=xy_twist * k + xy_twist * s))

        if r_pattern:
            kw["r_pattern"] = _shifted_pattern(
                r_pattern, 0.0, band_shift, registered)
        kw["xy_twist_turns"] = xy_twist * k
        kw["r_bands"] = r_bands * k
        kw["r_twist_turns"] = r_twist * k
        kw["r_phase"] = (r_phase + r_twist * s + alternate_flip
                         + r_waves * theta0 / (2.0 * math.pi))

        design_env = kw.pop("r_envelope", None)
        fade_in = kw.get("r_fade_in", 0.10)
        fade_out = kw.get("r_fade_out", 0.0)

        def r_envelope(u):
            e = (design_env(t_of(u)) if design_env is not None
                 else _fade_envelope(t_of(u), fade_in, fade_out))
            # The one deliberate difference from the no-base design: the base
            # is smooth, so the texture still grows out of it.
            return e * _fade_envelope(u, fade_in, 0.0)

        kw["r_envelope"] = r_envelope

        spine = kw.get("spine_offset")
        if spine is not None:
            kw["spine_offset"] = lambda u: spine(t_of(u))
        width = kw.get("width_callback")
        if width is not None:
            kw["width_callback"] = lambda u: width(t_of(u))

        # -- cage and z-wave, baked into the contours ------------------------
        # Both are anchored to the bed angle of the whole-object design, which
        # the generator's ring index (rolled by theta0, turned by the twist)
        # is not.
        n = len(contours[0])
        angles = [2.0 * math.pi * _twist_turns(t_of(i / n_turns), xy_twist,
                                               zones)
                  for i in range(len(contours))]
        if cage is not None:
            contours = [
                [(x * c, y * c) for (x, y), c in zip(ring, (
                    cage_scale(cage, theta0 + 2.0 * math.pi * j / n + angles[i],
                               t_of(i / n_turns)) for j in range(n)))]
                for i, ring in enumerate(contours)]
        z_amp = kw.get("z_amp", 0.0)
        targets = None
        if amp_envelope is not None and z_amp != 0.0:
            targets = [z_amp * amp_envelope(t_of(i / n_turns))
                       for i in range(len(contours))]
        if amp_envelope is not None and not (targets and any(targets)):
            # Flat: without an envelope the generator would apply its own ramp
            # and print the z_amp passed alongside (serve.py passes 1.0).
            kw["z_amp_envelope"] = lambda u: 0.0
        elif targets:
            waves = kw.pop("z_waves", 4)
            z_twist = kw.pop("z_twist_turns", 0.0)
            kw["z_amp"] = 0.0
            # The base top is flat, so the amplitude starts from zero at the
            # seam and grows at the generator's own per-turn limit. Full
            # amplitude on the first turn drove the nozzle into the base.
            amp = 0.0
            baked = []
            for i, ring in enumerate(contours):
                step = _MAX_AMP_STEP * lh
                if i:
                    amp = min(max(targets[i], amp - step), amp + step)
                phase = 2.0 * math.pi * z_twist * t_of(i / n_turns)
                baked.append([
                    (x, y, i * lh + (amp * math.sin(
                        waves * (theta0 + 2.0 * math.pi * j / n + angles[i])
                        + phase) if waves > 0 else 0.0))
                    for j, (x, y) in enumerate(ring)])
            contours = baked

        report = build_profile_spiral(
            writer, contours, [i * lh for i in range(len(contours))],
            resume=True, base_z=seam_z, base_layers=0,
            zones=wall_zones or None, **kw, **fixed)
    finally:
        for key in registered:
            _R_PATTERNS.pop(key, None)
    return report, notes


def _slice_replay_and_seam(
    writer: GcodeWriter,
    *,
    stl_bytes: bytes,
    layer_height: float,
    wall_count: int,
    infill_density: float,
    infill_pattern: str,
    orca_path: str,
    top_shell_layers: int = 0,
    bottom_shell_layers: int = 3,
    process_overrides: dict | None = None,
    filament_name: str | None,
    seam_z: float,
    planar_fan_speed: float | None = None,
    base_fan_curve: "BaseFanCurve | None" = None,
) -> tuple[dict, float, float]:
    """The one trust boundary between OrcaSlicer and this app's own output.

    Builds the machine/process/filament JSON from ``writer.profile``, slices
    *stl_bytes*, parses the result, emits the print's single header, replays
    every parsed move through ``GcodeWriter`` (so ``_check_bounds``,
    non-finite rejection and the ``PrinterProfile`` clamps apply to the planar
    portion exactly as they do to the non-planar portion), sanity-checks where
    Orca actually placed the base, retracts if the replay did not already end
    retracted, and writes the viewer's seam marker comment at *seam_z*.

    Returns ``(replay_report, wall_z, orca_top_z)``: *wall_z* is where the
    wall must start -- *seam_z*, or Orca's own top if that is higher, so the
    wall never starts inside the base. All hybrid entry points -- the
    parametric :func:`build_hybrid_print` and the mesh-based
    :func:`build_mesh_hybrid_print` -- go through here, so neither can grow a
    weaker version of these checks than the other.

    Raises OrcaSliceError (from orca_slice.py), OrcaGcodeParseError (from
    orca_gcode_parser.py) or ValueError. Never falls back to anything.

    planar_fan_speed : float | None
        Independent part-cooling fan fraction (0..1) for the planar base
        ONLY, set the instant the base's own G-code starts (before any of
        its moves) so the whole base prints at one explicit speed -- never
        derived from Orca's own sliced-in fan curve, which is silently
        discarded on replay regardless (orca_gcode_parser.py's own
        _IGNORED_COMMANDS drops every M106/M107 Orca emits; see
        orca_replay.py's docstring: "fan speed... never read from Orca's
        text at all"). None (default) leaves the base fan to whatever the
        caller's own fan_off_layers-driven logic decides (today's exact
        behaviour, unchanged) -- see build_hybrid_print's/
        build_mesh_hybrid_print's own "5b. Fan" step for how the two knobs
        divide the print: this one covers only the base, the non-planar
        wall's own fan_overhang_min/max/fan_off_layers cover only the wall,
        and setting this one makes the wall's own cold-start logic moot
        (the wall's overhang-adaptive fan takes over immediately at the
        seam, ramping from whatever this value left the fan at).
    base_fan_curve : BaseFanCurve | None
        Layer-time-driven cooling curve for the base (see BaseFanCurve and
        base_fan_fraction above). None (default) -- and it is None unless the
        client explicitly turned the master gate on -- takes the ORIGINAL
        single-call replay path below, byte-for-byte unchanged.

        PRECEDENCE: *planar_fan_speed* WINS OUTRIGHT. If the caller set both,
        the base gets the one flat speed and this curve is not consulted at
        all. An explicit constant beating an automatic curve is the least
        surprising of the two possible rules, and it means the two controls
        can never half-apply and leave the base at a speed neither asked for.
    """
    profile = writer.profile

    # 1. Machine/process/filament JSON, entirely derived from *profile*.
    filament = FilamentSettings.from_orca(filament_name) if filament_name else None
    machine_json = build_machine_json(profile)
    process_json = build_process_json(
        profile, layer_height=layer_height, first_layer_height=layer_height,
        wall_count=wall_count, infill_density=infill_density,
        infill_pattern=infill_pattern, line_width=writer.line_width,
        top_shell_layers=top_shell_layers, bottom_shell_layers=bottom_shell_layers,
        # Caller-tunable process settings (speeds, adhesion, support). Passed
        # straight to build_process_json rather than re-validated here: that
        # function is the single place brim/speed/support values are checked
        # and clamped against the PrinterProfile, and a second copy of those
        # rules here is exactly the drift CLAUDE.md warns about. An unknown key
        # raises TypeError there rather than reaching the subprocess.
        **(process_overrides or {}),
    )
    filament_json = build_filament_json(filament, profile)

    # 2. Slice. Raises OrcaSliceError on any failure -- caught by the caller
    #    (serve.py), never swallowed here. OrcaSliceError already carries
    #    Orca's own captured stderr verbatim (orca_slice.py), which is the
    #    likeliest real-world failure for a hand-modelled mount: our own 2D
    #    slicer is more tolerant than Orca's 3D mesh repair.
    gcode_text = slice_stl_to_gcode(
        stl_bytes, machine_json=machine_json, process_json=process_json,
        filament_json=filament_json, orca_path=orca_path,
    )

    # 3. Parse. Raises OrcaGcodeParseError on anything not trusted.
    moves = parse_orca_gcode(gcode_text)

    # Did Orca agree with the planned seam? Checked before anything is emitted.
    extrude_moves = [m for m in moves
                     if m.z is not None and m.e_delta is not None and m.e_delta > 0]
    if not extrude_moves:
        raise ValueError(
            "OrcaSlicer produced no extruding moves, so there is no planar base "
            "to continue from; refusing to print a wall floating at z=%.3f mm."
            % (seam_z,))
    orca_top_z = max(m.z for m in extrude_moves)
    _check_seam_height(orca_top_z, seam_z, layer_height)
    wall_z = max(seam_z, orca_top_z)

    # 4. The ONE header call for the whole hybrid print -- the wall above
    #    resumes rather than emitting its own.
    writer.header()
    if planar_fan_speed is not None:
        # Set BEFORE any base move is replayed, so the base prints at this
        # speed from its very first layer -- see this function's own
        # planar_fan_speed docstring for why this is the only place the
        # base's fan can meaningfully be controlled at all.
        writer.set_fan(planar_fan_speed)

    # 5. Replay onto the writer -- every move still passes through
    #    GcodeWriter's own _check_bounds()/non-finite guards.
    #
    #    Two branches, kept deliberately separate rather than folded into one
    #    "loop over N buckets" (which for N==1 would be equivalent in theory
    #    but is exactly the kind of rewrite that perturbs byte-identical
    #    output in practice). The first branch is the ORIGINAL, untouched code
    #    path and is what every existing regression reference was generated
    #    through; it is taken whenever the curve is off, and also whenever the
    #    flat planar_fan_speed override is set (that override wins outright --
    #    see this function's own base_fan_curve docstring).
    if base_fan_curve is None or planar_fan_speed is not None:
        replay_report = replay_moves_onto_writer(writer, moves, profile=profile)
    else:
        # Per-layer replay so a fan change can be inserted BETWEEN layers.
        # Safe because replay_moves_onto_writer holds no cross-move state of
        # its own: the toolhead position and the real retraction state live on
        # the GcodeWriter instance (writer.position, writer.retract()/
        # unretract()), and its local `retracted` variable only feeds the
        # returned ends_retracted flag -- which _merge_replay_reports carries
        # across runs for exactly that reason. So N ordered calls over disjoint
        # slices emit the same G-code as one call over their concatenation,
        # plus the M106 lines added here.
        runs = _layer_runs(
            moves, layer_height=layer_height, initial_feed=writer.print_speed)
        reports = []
        for run in runs:
            if run.layer_index is not None:
                # set_fan_if_changed (not set_fan): same convention the
                # non-planar wall's own per-point fan already uses, so a run
                # of layers that resolve to the same speed costs one M106,
                # not one per layer.
                writer.set_fan_if_changed(
                    base_fan_curve.fraction_for(run.layer_index, run.time_s))
            reports.append(
                replay_moves_onto_writer(writer, run.moves, profile=profile))
        replay_report = _merge_replay_reports(reports)

    # 6. Placement sanity check: refuse to continue a hybrid print with a
    #    base Orca placed off-target, rather than silently printing it in
    #    the wrong spot under a correctly-centered wall.
    #
    #    Compared against the bbox centre of what Orca was actually given,
    #    not the wall's axis: a star or other lopsided outline has a bbox
    #    centre well away from its axis. Only EXTRUDING moves count -- Orca's
    #    leading position-less retract reports at the parser's (0, 0) default.
    cx, cy = _stl_xy_center(stl_bytes)
    xs = [m.x for m in extrude_moves]
    ys = [m.y for m in extrude_moves]
    placed_cx = (min(xs) + max(xs)) / 2.0
    placed_cy = (min(ys) + max(ys)) / 2.0
    if (abs(placed_cx - cx) > _PLACEMENT_TOLERANCE_MM
            or abs(placed_cy - cy) > _PLACEMENT_TOLERANCE_MM):
        raise ValueError(
            "OrcaSlicer placed the base off-target "
            f"(bounding-box center {placed_cx:.1f},{placed_cy:.1f} vs "
            f"intended {cx:.1f},{cy:.1f}); refusing to continue a "
            "hybrid print with a misaligned base."
        )

    # 7. Defensive retract, mirroring every existing generator's own
    #    pre-footer retract -- only if the replay didn't already end
    #    retracted (avoids a double retract if Orca's own gcode already
    #    ended with one, which it normally does).
    if not replay_report.get("ends_retracted", False):
        writer.retract()

    # Marker comment for the viewer's 3D preview -- it scans the served
    # gcode text client-side for this literal string and draws one reference
    # plane at this Z, so the hybrid seam is visible without plumbing new
    # per-move metadata through the API. writer.comment() already exists;
    # no new GcodeWriter capability needed.
    writer.comment(f"hybrid: non-planar wall begins here (z={wall_z:.4f})")

    return replay_report, wall_z, orca_top_z


def build_hybrid_print(
    writer: GcodeWriter,
    *,
    shape_fn: Callable[[float], float],
    radius: float,
    height: float,
    transition_height: float,
    layer_height: float,
    points_per_turn: int,
    wall_count: int,
    infill_density: float,
    infill_pattern: str,
    orca_path: str,
    filament_name: str | None = None,
    radius_envelope: Callable[[float], float] | None = None,
    amp_envelope: Callable[[float], float] | None = None,
    center: tuple[float, float] | None = None,
    planar_fan_speed: float | None = None,
    base_fan_curve: "BaseFanCurve | None" = None,
    radius_speed_comp: bool = False,
    **profile_spiral_kwargs,
) -> dict:
    """Emit a hybrid print: an OrcaSlicer-sliced planar base up to
    *transition_height*, then the existing non-planar spiral wall for the
    rest of *height*. Returns a merged report dict.

    *shape_fn*/*radius*/*points_per_turn* are shared between the base and
    the wall so the seam is a per-vertex match (no visible step).

    *radius_envelope* and *amp_envelope* are the caller's WHOLE-OBJECT
    curves (height fraction t in [0,1], 0=bed 1=top -- the same meaning
    `radius_profile`/`amp_profile` already have everywhere else in the UI).
    This function -- not the caller -- rescales them onto each of the two
    local segments (base: [0, seam_t], wall: [seam_t, 1]) once
    achieved_base_height is known, since that value is only computed here
    (step 1, layer-snapped) and isn't available to a caller in advance.
    *profile_spiral_kwargs* must NOT include `z_amp_envelope` -- pass the
    whole-object curve via *amp_envelope* instead, so it gets the same
    rescaling treatment.

    *radius_speed_comp* (default False) is a plain bool here rather than
    build_profile_spiral's `radius_speed_ref` millimetre value, so the
    reference radius can only ever be THIS call's own *radius* -- the same
    number the wall is generated from. A caller cannot accidentally
    normalize the wall's feedrate against a radius the wall was not built
    with. It applies to the non-planar WALL only: the planar base below the
    seam is an Orca-sliced solid replayed move-for-move and has no per-point
    speed of ours to scale (identical scope to Zone Overrides).

    Raises OrcaSliceError (from orca_slice.py) or ValueError on any
    failure -- there is never a silent fallback to a non-planar-only print.
    """
    profile = writer.profile

    # 1. Snap to a whole number of Orca layers; the ACHIEVED value (not the
    #    requested one) drives everything downstream. At least TWO layers --
    #    not one -- because contours_to_mesh() needs two distinct Z rings to
    #    build side walls at all; a single-layer "base" has no height
    #    difference between its top and bottom ring.
    n_base_layers = max(2, round(transition_height / layer_height))
    achieved_base_height = n_base_layers * layer_height
    seam_t = achieved_base_height / height if height > 0 else 0.0

    def _base_radius_env(t_local):
        return radius_envelope(t_local * seam_t)

    # 2. Base contour stack: silhouette only, same shape_fn as the wall.
    # One ring more than the layer count: n rings at i*layer_height would give
    # an STL only (n-1) layers tall, under a seam planned at n layers.
    base_contours = stack_from_shape(
        shape_fn, radius, (n_base_layers + 1) * layer_height, layer_height,
        points_per_turn,
        radius_envelope=(_base_radius_env if radius_envelope is not None else None),
    )
    base_heights = [i * layer_height for i in range(len(base_contours))]
    base_contours = _deform_base(
        base_contours, height, layer_height,
        xy_twist=profile_spiral_kwargs.get("xy_twist_turns", 0.0),
        zones=profile_spiral_kwargs.get("zones"),
        cage=profile_spiral_kwargs.get("cage"),
        ovality=profile_spiral_kwargs.get("ovality", 0.0),
        spine_offset=profile_spiral_kwargs.get("spine_offset"),
    )

    # 3. Absolute bed coordinates -- bed center, NOT origin-centered like
    #    contours_to_mesh's usual /api/export_stl convention. Intentional:
    #    Orca needs to place this where the whole print actually sits.
    cx, cy = center if center is not None else profile.bed_center
    translated = [[(x + cx, y + cy) for (x, y) in ring] for ring in base_contours]

    # 4. Watertight STL for Orca to slice.
    tris = contours_to_mesh(translated, base_heights, cap_bottom=True, cap_top=True)
    stl_bytes = write_binary_stl(tris)

    # 5. Slice -> parse -> header -> replay -> placement check -> retract ->
    #    seam marker. Shared verbatim with build_mesh_hybrid_print() so both
    #    paths cross Orca's trust boundary through the same code.
    replay_report, wall_z, _top_z = _slice_replay_and_seam(
        writer, stl_bytes=stl_bytes, layer_height=layer_height,
        wall_count=wall_count, infill_density=infill_density,
        infill_pattern=infill_pattern, orca_path=orca_path,
        filament_name=filament_name,
        seam_z=achieved_base_height, planar_fan_speed=planar_fan_speed,
        base_fan_curve=base_fan_curve,
    )

    # 5b. Fan: fan_off_layers is a TOTAL count from the absolute start of the
    #     print (base + wall combined), same convention continuous_spiral.py's
    #     _fan_on_threshold() documents for a NATIVE disk-stack base ("a
    #     requested count at or below base_layers just means turn on right
    #     after the base, same as the default"). The Orca-sliced base above
    #     never gets a fan call of its own (orca_replay.py's own docstring:
    #     "fan speed... never read from Orca's text at all" -- there is
    #     nowhere in that replay to turn it on mid-base, exactly like the
    #     native base's own limitation), so it always prints n_base_layers
    #     layers fully cold regardless of fan_off_layers. Once that many (or
    #     more) layers were requested off, the base alone already satisfies
    #     the request -- the fan must turn on IMMEDIATELY at the seam, not
    #     wait one more wall turn on top of it (the bug this fixes: a
    #     fan_off_layers of 0/unset used to fall through to
    #     _fan_on_threshold's own "wait one warm-up turn" default, landing
    #     the first M106 a whole extra wall layer after the seam). Only a
    #     request for MORE layers off than the base alone provides should
    #     make the wall wait any additional turns, and only for the
    #     REMAINDER -- the base's own layers already count toward the total.
    #
    #     When planar_fan_speed was given, none of the above applies: the
    #     base's fan was already set to that explicit value BEFORE its first
    #     move (see _slice_replay_and_seam), so it is unconditionally
    #     "already on" by the time the wall starts, and calling set_fan()
    #     again here with the WALL's own default would incorrectly overwrite
    #     the user's planar setting before the wall even begins. The wall's
    #     own overhang-adaptive fan (build_profile_spiral's per-point
    #     set_fan_if_changed) still takes over cleanly from there, ramping
    #     away from whatever planar_fan_speed left the fan at.
    #
    #     base_fan_curve counts the same way for the same reason: when it is
    #     active the base has already been getting real M106 calls, layer by
    #     layer, so the fan is unconditionally "already on" at the seam and
    #     the wall's cold-start layer count has nothing left to do. (It cannot
    #     be active at the same time as planar_fan_speed in any way that
    #     matters -- planar_fan_speed wins outright inside
    #     _slice_replay_and_seam -- so either being set gives the same answer
    #     here.)
    fan_off_layers = profile_spiral_kwargs.pop("fan_off_layers", 0)
    fan_overhang_min = profile_spiral_kwargs.get("fan_overhang_min")
    fan_overhang_max = profile_spiral_kwargs.get("fan_overhang_max")
    fan_overhang_active = fan_overhang_min is not None and fan_overhang_max is not None
    if planar_fan_speed is not None or base_fan_curve is not None:
        fan_already_on = True
        wall_fan_off_layers = 0
    else:
        fan_already_on = fan_off_layers <= n_base_layers
        wall_fan_off_layers = 0 if fan_already_on else fan_off_layers - n_base_layers
        if fan_already_on:
            writer.set_fan(fan_overhang_min if fan_overhang_active else writer.fan_speed)

    # The wall starts where the base actually ended: the planned height, or
    # Orca's own top when that is (within tolerance) higher.
    achieved_base_height = wall_z

    # 6. Upper (non-planar) contour stack + wall, resuming from wherever
    #     the replay left the toolhead.
    #
    #     Seam alignment: without this, the wall's own first point always
    #     sat at shape_fn's fixed theta=0 -- unrelated to wherever Orca's own
    #     seam algorithm happened to finish the base -- so the "move to
    #     profile spiral start" travel right after resume=True could cross
    #     most of the part's diameter for no reason. Probe the wall's own
    #     t=0 ring (a single-layer stack_from_shape call, cheap) at theta0=0,
    #     find the point nearest wherever the replay actually left the
    #     toolhead, and re-anchor the whole upper stack's angle grid there --
    #     stack_from_shape's theta0 rotates every layer by the same constant,
    #     so this only relabels which physical point is index 0, it does not
    #     change the ring's shape or any per-index effect (cage/texture/twist).
    upper_height = height - achieved_base_height
    s_wall = (achieved_base_height - layer_height) / height
    n_upper = max(1, int(round(upper_height / layer_height)))
    k_wall = max(n_upper - 1, 1) * layer_height / height

    def _wall_radius_env(u):
        return radius_envelope(min(1.0, s_wall + k_wall * u))

    wall_radius_envelope = _wall_radius_env if radius_envelope is not None else None
    wx, wy, _wz = writer.position
    probe_ring = stack_from_shape(
        shape_fn, radius, layer_height, layer_height, points_per_turn,
        radius_envelope=wall_radius_envelope,
    )[0]
    probe_ring = _deform_base(
        [probe_ring], height, layer_height,
        ovality=profile_spiral_kwargs.get("ovality", 0.0))[0]
    seam_k = _nearest_ring_index(probe_ring, (wx - cx, wy - cy))
    theta0 = 2.0 * math.pi * seam_k / points_per_turn
    upper_contours = stack_from_shape(
        shape_fn, radius, upper_height, layer_height, points_per_turn,
        radius_envelope=wall_radius_envelope, theta0=theta0,
    )
    wall_report, zone_notes = _build_wall(
        writer, upper_contours, height=height, seam_z=achieved_base_height,
        base_layer_count=n_base_layers, theta0=theta0,
        amp_envelope=amp_envelope, kwargs=profile_spiral_kwargs,
        points_per_turn=points_per_turn,
        center=(cx, cy),
        fan_off_layers=wall_fan_off_layers, fan_already_on=fan_already_on,
        radius_speed_ref=(radius if radius_speed_comp else None),
    )

    return {
        "hybrid": True,
        "achieved_base_height_mm": achieved_base_height,
        "orca_base_layers": n_base_layers,
        "zone_notes": zone_notes,
        **replay_report,
        **wall_report,
    }


def build_loop_hybrid_print(
    writer: GcodeWriter,
    *,
    shape_fn: Callable[[float], float],
    radius: float,
    height: float,
    transition_height: float,
    layer_height: float,
    points_per_turn: int,
    loop_spec: "LoopSpec",
    wall_count: int,
    infill_density: float,
    infill_pattern: str,
    orca_path: str,
    filament_name: str | None = None,
    radius_envelope: Callable[[float], float] | None = None,
    center: tuple[float, float] | None = None,
    cage: list | None = None,
    xy_twist_turns: float = 0.0,
    first_layer_squish: float = 0.75,
    cuff_lh: float = 0.3,
    fan_speed: float | None = None,
    travel_z_clearance: float = 5.0,
    planar_fan_speed: float | None = None,
    base_fan_curve: "BaseFanCurve | None" = None,
) -> dict:
    """Emit a hybrid print: an OrcaSlicer-sliced planar base up to
    *transition_height*, then a LOOP FABRIC (knitted) wall for the rest of
    *height*. Returns a merged report dict.

    Mirrors :func:`build_hybrid_print`'s own structure -- layer-snapped base,
    silhouette STL, the same shared :func:`_slice_replay_and_seam` trust
    boundary, the same seam-angle probe via ``_nearest_ring_index`` -- but
    calls :func:`trident_gcode.generators.loop_fabric.build_loop_fabric` with
    ``resume=True`` for the wall above the seam instead of
    :func:`build_profile_spiral`. See that function's own ``resume``/
    ``base_z``/``seam_theta``/``fan_already_on`` docstrings for exactly what
    each does; this is the ONE place in the app that constructs them.

    *shape_fn*/*radius*/*points_per_turn* are shared between the base and the
    wall so the seam is a per-vertex match (no visible step), exactly as in
    build_hybrid_print. *height* is the WHOLE object (the base eats into it,
    same convention as build_hybrid_print -- NOT build_mesh_hybrid_print's
    "wall only" convention).

    *radius_envelope* is the caller's WHOLE-OBJECT curve (height fraction t
    in [0,1], 0=bed 1=top). This function rescales it onto the base
    ([0, seam_t]) and the wall ([seam_t, 1]) the same way build_hybrid_print
    does for its own radius_envelope, once achieved_base_height is known.
    There is no amp_envelope/z_pattern equivalent here: Loop Fabric has no
    z-wave/radial-texture concept at all (same scope restriction the plain,
    non-hybrid Loop Fabric branch in serve.py already documents).

    *cage*/*xy_twist_turns* are whole-object, like *radius_envelope*: they
    shape the base outline too, and the wall continues them from the seam.

    *first_layer_squish*/*cuff_lh* are accepted and forwarded to
    build_loop_fabric for interface symmetry with its non-hybrid signature,
    but have no visible effect here: the cuff they would configure never
    prints when resume=True.

    UNTESTED ON REAL HARDWARE, like every other Loop Fabric + hybrid-base
    combination this feature adds -- see CLAUDE.md's print-tested-claims
    rule; serve.py surfaces a "GUESS, NOT PRINT-TESTED" warning for this
    combined path.

    Raises OrcaSliceError (from orca_slice.py) or ValueError on any
    failure -- there is never a silent fallback to a cuff-anchored,
    non-hybrid Loop Fabric print.
    """
    profile = writer.profile

    # 1. Snap to a whole number of Orca layers; the ACHIEVED value (not the
    #    requested one) drives everything downstream -- identical to
    #    build_hybrid_print's own step 1.
    n_base_layers = max(2, round(transition_height / layer_height))
    achieved_base_height = n_base_layers * layer_height
    seam_t = achieved_base_height / height if height > 0 else 0.0

    def _base_radius_env(t_local):
        return radius_envelope(t_local * seam_t)

    def _wall_radius_env(t_local):
        return radius_envelope(seam_t + t_local * (1.0 - seam_t))

    # 2. Base contour stack: silhouette only, same shape_fn as the wall --
    #    identical to build_hybrid_print's own step 2.
    # One ring more than the layer count: n rings at i*layer_height would give
    # an STL only (n-1) layers tall, under a seam planned at n layers.
    base_contours = stack_from_shape(
        shape_fn, radius, (n_base_layers + 1) * layer_height, layer_height,
        points_per_turn,
        radius_envelope=(_base_radius_env if radius_envelope is not None else None),
    )
    base_heights = [i * layer_height for i in range(len(base_contours))]
    base_contours = _deform_base(
        base_contours, height, layer_height,
        xy_twist=xy_twist_turns, cage=cage)

    # 3. Absolute bed coordinates -- identical to build_hybrid_print's own
    #    step 3.
    cx, cy = center if center is not None else profile.bed_center
    translated = [[(x + cx, y + cy) for (x, y) in ring] for ring in base_contours]

    # 4. Watertight STL for Orca to slice.
    tris = contours_to_mesh(translated, base_heights, cap_bottom=True, cap_top=True)
    stl_bytes = write_binary_stl(tris)

    # 5. Slice -> parse -> header -> replay -> placement check -> retract ->
    #    seam marker. Shared verbatim with build_hybrid_print()/
    #    build_mesh_hybrid_print() so every hybrid entry point crosses
    #    Orca's trust boundary through the same code.
    replay_report, wall_z, _top_z = _slice_replay_and_seam(
        writer, stl_bytes=stl_bytes, layer_height=layer_height,
        wall_count=wall_count, infill_density=infill_density,
        infill_pattern=infill_pattern, orca_path=orca_path,
        filament_name=filament_name,
        seam_z=achieved_base_height, planar_fan_speed=planar_fan_speed,
        base_fan_curve=base_fan_curve,
    )

    # 5b. Fan: Loop Fabric has no fan_off_layers ramp of its own -- the whole
    #     generator has exactly ONE fan-on trigger point (right after the
    #     cuff's first full turn, see loop_fabric.py), and that trigger lives
    #     inside the solid-cuff block, which never runs at all once
    #     resume=True. So unlike build_hybrid_print's wall (which can still
    #     make the caller wait extra turns via wall_fan_off_layers), there is
    #     nothing left to wait FOR once the seam is reached -- the fan has to
    #     be turned on HERE, right after the base/seam finishes, at the same
    #     flat speed the non-hybrid Loop Fabric path already uses (fan_speed
    #     if given, else writer.fan_speed). The one exception is when the
    #     base's own planar_fan_speed/base_fan_curve already left the fan on
    #     (at whichever speed THAT set it to) -- that value simply carries
    #     forward unchanged, the same precedent build_hybrid_print's own step
    #     5b sets for its wall. Either way fan_already_on is True by the time
    #     build_loop_fabric runs below, so its own (structurally unreachable
    #     once resume=True, but still gated for symmetry) fan trigger never
    #     fires a redundant second M106.
    if planar_fan_speed is not None or base_fan_curve is not None:
        fan_already_on = True
    else:
        writer.set_fan(fan_speed if fan_speed is not None else writer.fan_speed)
        fan_already_on = True

    achieved_base_height = wall_z
    seam_t = achieved_base_height / height

    # build_loop_fabric measures its own height fraction from the seam. Turn
    # the outline by the twist already accumulated below it, and hand it the
    # part of the twist and of the cage that belongs to the wall.
    k_wall = 1.0 - seam_t
    wall_shape = shape_fn
    if xy_twist_turns != 0.0:
        seam_angle = 2.0 * math.pi * xy_twist_turns * seam_t

        def wall_shape(theta):
            return shape_fn(theta - seam_angle)

    wall_cage = None
    if cage is not None:
        columns = len(cage[0])
        rows = 200  # dense enough that re-easing between rows is invisible
        wall_cage = [
            [cage_scale(cage, 2.0 * math.pi * c / columns,
                        seam_t + k_wall * r / (rows - 1))
             for c in range(columns)]
            for r in range(rows)]

    # 6. Seam alignment: probe the wall's own t=0 ring exactly as
    #    build_hybrid_print's own step 6 does, and re-anchor Loop Fabric's
    #    stitch angles there via seam_theta. Unlike build_hybrid_print,
    #    this is a plain angle offset rather than a ring re-index/roll:
    #    build_loop_fabric's stitches are evaluated continuously (dtheta
    #    steps, bezier/cosine sampling in between), never on
    #    stack_from_shape's discrete points_per_turn grid, so there is no
    #    ring to roll -- see loop_fabric.py's own seam_theta docstring.
    upper_height = height - achieved_base_height
    wall_radius_envelope = _wall_radius_env if radius_envelope is not None else None
    wx, wy, _wz = writer.position
    probe_ring = stack_from_shape(
        wall_shape, radius, layer_height, layer_height, points_per_turn,
        radius_envelope=wall_radius_envelope,
    )[0]
    seam_k = _nearest_ring_index(probe_ring, (wx - cx, wy - cy))
    seam_theta = 2.0 * math.pi * seam_k / points_per_turn

    wall_report = build_loop_fabric(
        writer, shape=wall_shape, height=upper_height, spec=loop_spec,
        radius_envelope=wall_radius_envelope,
        xy_twist_turns=xy_twist_turns * k_wall,
        cage=wall_cage,
        center=(cx, cy),
        first_layer_squish=first_layer_squish,
        cuff_lh=cuff_lh,
        points_per_turn=points_per_turn,
        travel_z_clearance=travel_z_clearance,
        fan_speed=fan_speed,
        resume=True, base_z=achieved_base_height, seam_theta=seam_theta,
        fan_already_on=fan_already_on,
    )

    return {
        "hybrid": True,
        "loop_hybrid": True,
        "achieved_base_height_mm": achieved_base_height,
        "orca_base_layers": n_base_layers,
        **replay_report,
        **wall_report,
    }


# ---------------------------------------------------------------------------
# Mesh-based hybrid: the user's own STL is the planar base.
# ---------------------------------------------------------------------------

def _scaled(tris: list[Triangle], k: float) -> list[Triangle]:
    """Uniform vertex scale, mirroring serve.py's own mesh-scale step."""
    return [tuple((vx * k, vy * k, vz * k) for (vx, vy, vz) in t) for t in tris]


def _translated(tris: list[Triangle], dx: float, dy: float, dz: float) -> list[Triangle]:
    return [tuple((vx + dx, vy + dy, vz + dz) for (vx, vy, vz) in t) for t in tris]


def build_mesh_hybrid_print(
    writer: GcodeWriter,
    *,
    tris: list[Triangle],
    scale: float,
    layer_height: float,
    points_per_turn: int,
    shape_fn: Callable[[float], float],
    radius: float,
    height: float,
    blend_height: float,
    wall_count: int,
    infill_density: float,
    infill_pattern: str,
    orca_path: str,
    top_shell_layers: int = 3,
    bottom_shell_layers: int = 3,
    process_overrides: dict | None = None,
    center: tuple[float, float] | None = None,
    radius_envelope: Callable[[float], float] | None = None,
    amp_envelope: Callable[[float], float] | None = None,
    filament_name: str | None = None,
    seam_style: str = "fillet",
    seam_coverage: float = 1.0,
    planar_fan_speed: float | None = None,
    base_fan_curve: "BaseFanCurve | None" = None,
    radius_speed_comp: bool = False,
    **profile_spiral_kwargs,
) -> dict:
    """Emit a hybrid print whose planar base is the user's OWN solid STL.

    The imported mesh (a Fusion-modelled pendant-cord mount, say) is sliced by
    OrcaSlicer as a real solid -- walls, infill, holes, bosses and internal
    features all preserved, because the bytes handed to Orca are
    ``write_binary_stl(tris)`` on the user's actual triangles. There is NO
    ``contours_to_mesh`` round-trip here; that is the entire difference from
    :func:`build_hybrid_print`, whose base is a silhouette extrusion of the
    same parametric shape as its wall. Above the mesh, the existing non-planar
    spiral continues from the mesh's real top contour.

    HEIGHT SEMANTICS -- DELIBERATELY DIFFERENT FROM :func:`build_hybrid_print`
    -------------------------------------------------------------------------
    *height* here is ONLY the non-planar portion ABOVE the mesh. A 20 mm mount
    with ``height=200`` is a 220 mm object; in :func:`build_hybrid_print`,
    ``height=200`` would be the whole 200 mm object with the base eating into
    it. That is why *radius_envelope* and *amp_envelope* are passed straight
    through with their ``t in [0, 1]`` mapping over the WALL SEGMENT ALONE and
    get no height-fraction rescaling: there is no whole-object fraction to
    rescale onto, unlike ``build_hybrid_print``'s ``seam_t`` closures.

    Order of operations (each step exists for a reason)
    ---------------------------------------------------
    1. Uniform *scale* on the vertices (same step as serve.py's mesh path).
    2. The seam is the mesh's own height, and the base's layers are sized to
       divide it exactly (:func:`_mesh_base_layers`), so both the seam ring and
       the layer grid are fixed before Orca is ever invoked. Orca's own top is
       then checked against it, and the wall never starts below that top.
    3. Translate so :func:`mesh_xy_midpoint` (the exported one -- never a
       second, subtly different midpoint) lands on *center*, and ``minz`` -> 0
       so the mesh sits on the bed.
    4. Every cheap pre-flight check runs BEFORE the subprocess: footprint fits
       the bed, total height fits ``profile.z_max``, the mesh is sliceable and
       Z-up, and the seam contour at ``achieved_base_height`` exists, is a
       single loop and is star-convex about the placement origin
       (:func:`top_contour_from_mesh`'s own checks). ``slice_stl_to_gcode``
       has a 120 s timeout and runs with ``--arrange 0``, so a bad mesh must
       fail fast and clearly in-process rather than after a slow, opaque
       external failure.
    5. After slicing, the top of Orca's own extruding moves must agree with
       the predicted ``achieved_base_height`` to within half a layer -- if
       Orca silently added or dropped a layer this RAISES rather than leaving
       the seam at the wrong height.

    *blend_height*
    --------------
    Passed to :func:`blend_stack` verbatim -- it is NOT clamped or rewritten
    here. ``blend_stack`` already documents that a *blend_height* strictly
    greater than the span of the wall leaves the topmost ring partway through
    the blend, and having this function quietly disagree with that would give
    the same argument two meanings. Note the wall's topmost ring sits at
    ``(n_layers - 1) * layer_height``, not at *height*, so
    ``blend_height == height`` still leaves the top ring a fraction short of
    fully parametric. A caller that wants "fully parametric by the top ring"
    should pass ``blend_height = (n_layers - 1) * layer_height`` with
    ``n_layers = max(1, round(height / layer_height))``. The report says which
    of the two happened: ``blend_reaches_parametric`` and ``blend_top_weight``.

    *seam_style* ("fillet" default, or "chamfer") and *seam_coverage* (0..1,
    default 1.0) are the seam-corner knobs, independent of *blend_height*:
    "fillet" is a smooth round-over (the default smoothstep ease), "chamfer"
    is a straight beveled facet (a linear ramp), and *seam_coverage* is what
    fraction of *blend_height* the corner actually spans -- 1.0 uses the whole
    span, less finishes the corner early so the wall becomes the plain
    parametric shape sooner. Passed straight to :func:`blend_stack`; see
    ``_blend_weight`` for the exact formula. The defaults reproduce the
    pre-seam-style output (``blend_intensity = 1.0``) exactly.

    Overhang
    --------
    Neither this function nor ``blend_stack`` applies a printable-overhang
    ceiling to the blend rate: that ceiling belongs to the selected
    ``PrinterProfile`` (CLAUDE.md -- no machine limit may be a module
    constant), and this module does not own the profile's quality policy. The
    blend's steepest layer-to-layer step is surfaced as DATA instead --
    ``blend_max_step_mm``, ``blend_max_slope`` (horizontal per vertical) and
    ``blend_max_overhang_deg`` -- so the server layer can compare it against
    ``slope_ceiling(profile)`` and warn or refuse with the machine's own
    number.

    Raises OrcaSliceError (from orca_slice.py, carrying Orca's captured
    stderr verbatim), OrcaGcodeParseError or ValueError on any failure --
    there is never a silent fallback to a non-planar-only print.
    """
    profile = writer.profile

    if "z_amp_envelope" in profile_spiral_kwargs:
        raise ValueError(
            "pass the wall's amplitude curve as amp_envelope=, not as "
            "z_amp_envelope= in profile_spiral_kwargs -- one name, one meaning"
        )
    for name, val in (("scale", scale), ("layer_height", layer_height),
                      ("height", height), ("blend_height", blend_height),
                      ("radius", radius), ("seam_coverage", seam_coverage)):
        if not isinstance(val, (int, float)) or isinstance(val, bool) \
                or not math.isfinite(float(val)):
            raise ValueError(
                "%s must be a finite number, got %r -- a non-finite value "
                "passes every comparison downstream instead of tripping it, "
                "so it is rejected here rather than clamped" % (name, val))
    if seam_style not in ("fillet", "chamfer"):
        raise ValueError(
            "seam_style must be 'fillet' or 'chamfer', got %r" % (seam_style,))
    if scale <= 0.0:
        raise ValueError("scale must be positive, got %r" % (scale,))
    if layer_height <= 0.0:
        raise ValueError("layer_height must be positive, got %r" % (layer_height,))
    if height <= 0.0:
        raise ValueError(
            "height must be positive, got %r -- for this mesh hybrid it is the "
            "non-planar wall ABOVE the mesh, not the whole object" % (height,))
    if blend_height < 0.0:
        raise ValueError("blend_height must not be negative, got %r" % (blend_height,))
    if not tris:
        raise ValueError("no triangles to slice -- the imported mesh is empty")

    # 1. Uniform scale, mirroring serve.py's own mesh-scale step.
    if scale != 1.0:
        tris = _scaled(tris, scale)

    (minx, miny, minz), (maxx, maxy, maxz) = mesh_bounds(tris)
    mesh_height = maxz - minz
    if not (mesh_height > 0.0):
        raise ValueError(
            "the mesh has no Z extent (%.4f mm), so there is nothing to slice "
            "into a planar base. Export the model Z-up (the print direction is "
            "+Z) and check the units." % (mesh_height,))

    # 2. The seam height, decided BEFORE Orca runs.
    #
    #    It is the mesh's own top, NOT a layer-snapped multiple. The parametric
    #    path snaps (build_hybrid_print's max(2, round(...))) because THIS module
    #    generates that base's geometry and so gets to choose its height. Here
    #    the geometry is the user's file: Orca slices the solid it is given and
    #    adapts its own layer count to land on the model's true top. Snapping
    #    here is wrong in both directions -- measured against a real 5.000 mm
    #    mount at 0.3 mm layers, round() gave 5.1 mm (above the mesh, so the
    #    seam ring had no cross-section at all) and floor() gave 4.8 mm, which
    #    then tripped the drift check below because Orca had actually printed
    #    to 5.000 mm.
    achieved_base_height = mesh_height
    if achieved_base_height < 2.0 * layer_height:
        raise ValueError(
            "the mesh is only %.3f mm tall, which is under two %.3f mm layers, "
            "so there is no solid base to print before the non-planar wall "
            "starts. Use a taller model or a smaller layer height."
            % (mesh_height, layer_height))
    n_base_layers, base_layer_height = _mesh_base_layers(mesh_height, layer_height)

    # 3. Placement: the mesh's bounding-box midpoint (the EXPORTED one, so it
    #    cannot drift from the value top_contour_from_mesh measures its ring
    #    against) goes to *center*, and the mesh sits on the bed.
    mx, my = mesh_xy_midpoint(tris)
    cx, cy = center if center is not None else profile.bed_center
    tris = _translated(tris, cx - mx, cy - my, -minz)

    # 4. Pre-flight, all of it before the subprocess. ------------------------
    span_x, span_y = maxx - minx, maxy - miny
    lo_x, hi_x = cx - span_x / 2.0, cx + span_x / 2.0
    lo_y, hi_y = cy - span_y / 2.0, cy + span_y / 2.0
    if (lo_x < 0.0 or lo_y < 0.0
            or hi_x > profile.bed_size_x or hi_y > profile.bed_size_y):
        raise ValueError(
            "the mesh footprint %.1f x %.1f mm centered at (%.1f, %.1f) spans "
            "X[%.1f-%.1f] Y[%.1f-%.1f], outside this printer's %.0f x %.0f mm "
            "bed. Scale the model down or move it." % (
                span_x, span_y, cx, cy, lo_x, hi_x, lo_y, hi_y,
                profile.bed_size_x, profile.bed_size_y))

    total_height = achieved_base_height + height
    if total_height > profile.z_max:
        raise ValueError(
            "the mesh base (%.2f mm) plus the non-planar wall (%.2f mm) is "
            "%.2f mm tall, above this printer's %.0f mm Z limit. NOTE: for a "
            "mesh hybrid, height is the wall ABOVE the mesh, not the whole "
            "object." % (achieved_base_height, height, total_height,
                         profile.z_max))

    # Is it sliceable at all? A mesh with no printable cross-section has to
    # fail HERE, in-process and with a real message, not 120 s later inside an
    # opaque external slicer that was also told not to lay it flat
    # (--arrange 0, orca_slice.py).
    mid_loop = slice_outer_loop(tris, mesh_height / 2.0)
    if mid_loop is None or len(mid_loop) < 4:
        raise ValueError(
            "no printable cross-section at the mesh's own mid-height "
            "(z=%.3f mm) -- is the STL watertight and Z-up? Nothing was sent "
            "to OrcaSlicer." % (mesh_height / 2.0,))

    # The seam ring, extracted before slicing: top_contour_from_mesh raises on
    # a degenerate, multi-loop or non-star-convex section, and every one of
    # those is cheaper to discover now than after a 120 s slice.
    #
    #    Sampled at the MIDDLE of the last printed layer, not at its top face:
    #    stack_from_mesh already samples every layer at minz+(i+0.5)*layer_height
    #    for the same reason, and slicing exactly at a closed mesh's top face is
    #    degenerate (the plane touches it rather than cutting through it). Half a
    #    layer down is still the outline of the surface the wall lands on for any
    #    wall that is vertical over its last layer, and it is always strictly
    #    inside the solid -- including when the mesh height is an exact multiple
    #    of the layer height and achieved_base_height lands right on maxz.
    mesh_ring = top_contour_from_mesh(
        tris, points_per_turn, z=achieved_base_height - base_layer_height * 0.5)

    # 5. The user's TRUE solid, straight to Orca. No contours_to_mesh round
    #    trip: that would flatten the model to a silhouette extrusion and
    #    silently discard exactly the holes and internal features this
    #    feature exists to preserve.
    stl_bytes = write_binary_stl(tris)

    # 6. Slice -> parse -> header -> replay -> placement check -> retract ->
    #    seam marker. The same trust boundary the parametric path crosses.
    replay_report, achieved_base_height, orca_top_z = _slice_replay_and_seam(
        writer, stl_bytes=stl_bytes, layer_height=base_layer_height,
        wall_count=wall_count, infill_density=infill_density,
        infill_pattern=infill_pattern, orca_path=orca_path,
        top_shell_layers=top_shell_layers, bottom_shell_layers=bottom_shell_layers,
        process_overrides=process_overrides,
        filament_name=filament_name,
        seam_z=achieved_base_height, planar_fan_speed=planar_fan_speed,
        base_fan_curve=base_fan_curve,
    )

    # 7b. Fan: same absolute-layer-count fix as build_hybrid_print() above --
    #     see that function's own step 5b for the full rationale (including
    #     the planar_fan_speed / base_fan_curve overrides below).
    #     n_base_layers here is Orca's own achieved layer count
    #     (informational, step 2 above), not a value this module chose.
    fan_off_layers = profile_spiral_kwargs.pop("fan_off_layers", 0)
    fan_overhang_min = profile_spiral_kwargs.get("fan_overhang_min")
    fan_overhang_max = profile_spiral_kwargs.get("fan_overhang_max")
    fan_overhang_active = fan_overhang_min is not None and fan_overhang_max is not None
    if planar_fan_speed is not None or base_fan_curve is not None:
        fan_already_on = True
        wall_fan_off_layers = 0
    else:
        fan_already_on = fan_off_layers <= n_base_layers
        wall_fan_off_layers = 0 if fan_already_on else fan_off_layers - n_base_layers
        if fan_already_on:
            writer.set_fan(fan_overhang_min if fan_overhang_active else writer.fan_speed)

    # 7c. Seam alignment: same fix as build_hybrid_print's step 6 -- without
    #     it, index 0 of mesh_ring is wherever top_contour_from_mesh's fixed
    #     theta=0 ray happens to land on the mesh outline, unrelated to
    #     wherever Orca's own seam algorithm actually finished the base, so
    #     the "move to profile spiral start" travel right after resume=True
    #     could cross most of the part for no reason. Re-anchor index 0 on
    #     whichever point of mesh_ring sits nearest the replay's true ending
    #     position: roll the ALREADY-SAMPLED mesh_ring array by that index
    #     (exact and cheap -- no second ray-cast needed) and forward the SAME
    #     index, as theta0, into blend_stack's own stack_from_shape call, so
    #     ring 0 (mesh_ring, assigned exactly by blend_stack) and every
    #     parametric ring above it stay index-aligned under one rotation.
    wx, wy, _wz = writer.position
    seam_k = _nearest_ring_index(mesh_ring, (wx - cx, wy - cy))
    if seam_k:
        mesh_ring = mesh_ring[seam_k:] + mesh_ring[:seam_k]
    theta0 = 2.0 * math.pi * seam_k / points_per_turn

    # 8. The wall: starts as the mesh's own top outline and eases into the
    #    parametric shape. radius_envelope/amp_envelope map over THIS segment
    #    alone (see the height-semantics note in the docstring) -- no
    #    whole-object rescaling closures here, deliberately.
    contours, heights = blend_stack(
        mesh_ring, shape_fn, radius, height, layer_height, points_per_turn,
        blend_height, radius_envelope=radius_envelope,
        seam_style=seam_style, seam_coverage=seam_coverage,
        theta0=theta0,
    )
    wall_report = build_profile_spiral(
        writer, contours, heights,
        points_per_turn=points_per_turn,
        resume=True, base_z=achieved_base_height, base_layers=0,
        center=(cx, cy),
        z_amp_envelope=amp_envelope,
        fan_off_layers=wall_fan_off_layers, fan_already_on=fan_already_on,
        # Radius-based speed compensation: same bool-not-millimetres contract
        # as build_hybrid_print (see its docstring) -- the reference can only
        # be THIS call's own parametric wall radius, and it reaches the
        # non-planar wall only, never the Orca-sliced mesh base below it.
        radius_speed_ref=(radius if radius_speed_comp else None),
        **profile_spiral_kwargs,
    )

    # Blend diagnostics, surfaced as data for the server layer to judge
    # against slope_ceiling(profile) -- never judged against a constant here.
    max_step = 0.0
    for i in range(1, len(contours)):
        for (x0, y0), (x1, y1) in zip(contours[i - 1], contours[i]):
            d = math.hypot(x1 - x0, y1 - y0)
            if d > max_step:
                max_step = d
    if len(contours) > 1:
        corner_extent = blend_height * max(0.0, min(seam_coverage, 1.0))
        t_top = 1.0 if corner_extent <= 0.0 else (
            (len(contours) - 1) * layer_height / corner_extent)
        t_top = min(max(t_top, 0.0), 1.0)
        # Same curve blend_stack() used above -- see _blend_weight's own
        # docstring for why this must not be a second, independently-typed
        # copy of the formula.
        top_weight = _blend_weight(t_top, 1.0 if seam_style == "fillet" else 0.0)
    else:
        top_weight = 0.0          # a one-ring wall IS the mesh ring

    return {
        "hybrid": True,
        "mesh_base": True,
        "achieved_base_height_mm": achieved_base_height,
        "orca_base_layers": n_base_layers,
        "orca_base_top_z_mm": orca_top_z,
        "base_layer_height_mm": base_layer_height,
        "mesh_height_mm": mesh_height,
        "wall_height_mm": height,
        "total_height_mm": achieved_base_height + height,
        "wall_top_z_mm": achieved_base_height + heights[-1],
        "blend_height_mm": blend_height,
        "seam_style": seam_style,
        "seam_coverage": seam_coverage,
        "blend_top_weight": top_weight,
        "blend_reaches_parametric": top_weight >= 1.0 - 1e-12,
        "blend_max_step_mm": max_step,
        "blend_max_slope": max_step / layer_height,
        "blend_max_overhang_deg": math.degrees(math.atan2(max_step, layer_height)),
        **replay_report,
        **wall_report,
    }


def build_mesh_loop_hybrid_print(
    writer: GcodeWriter,
    *,
    tris: list[Triangle],
    scale: float,
    layer_height: float,
    points_per_turn: int,
    shape_fn: Callable[[float], float],
    radius: float,
    height: float,
    blend_height: float,
    loop_spec: "LoopSpec",
    wall_count: int,
    infill_density: float,
    infill_pattern: str,
    orca_path: str,
    top_shell_layers: int = 3,
    bottom_shell_layers: int = 3,
    process_overrides: dict | None = None,
    center: tuple[float, float] | None = None,
    radius_envelope: Callable[[float], float] | None = None,
    filament_name: str | None = None,
    seam_style: str = "fillet",
    seam_coverage: float = 1.0,
    xy_twist_turns: float = 0.0,
    cage: list | None = None,
    first_layer_squish: float = 0.75,
    cuff_lh: float = 0.3,
    fan_speed: float | None = None,
    travel_z_clearance: float = 5.0,
    planar_fan_speed: float | None = None,
    base_fan_curve: "BaseFanCurve | None" = None,
) -> dict:
    """Emit a hybrid print whose planar base is the user's OWN solid STL,
    with a LOOP FABRIC (knitted) wall continuing above it instead of the
    parametric non-planar wall :func:`build_mesh_hybrid_print` builds.

    Mirrors :func:`build_mesh_hybrid_print`'s own structure closely -- mesh
    scale/placement, the same pre-flight checks (footprint fits the bed,
    mesh has Z extent, is sliceable, the seam ring is a single star-convex
    loop), the same :func:`top_contour_from_mesh` seam-ring extraction, the
    same :func:`_slice_replay_and_seam` trust boundary, the same
    Orca-agreement-on-seam-height check -- but calls
    :func:`trident_gcode.generators.loop_fabric.build_loop_fabric` with
    ``resume=True, blend_ring=mesh_ring, blend_height=..., seam_style=...,
    seam_coverage=...`` for the wall instead of :func:`blend_stack` +
    :func:`build_profile_spiral`. See that function's own ``blend_ring``/
    ``blend_height``/``seam_style``/``seam_coverage`` docstrings for exactly
    what each does; this is the one place in the app that constructs them
    for a MESH base (:func:`build_loop_hybrid_print` above is the parametric
    equivalent).

    HEIGHT SEMANTICS -- same as :func:`build_mesh_hybrid_print`, NOT
    :func:`build_loop_hybrid_print`
    -------------------------------------------------------------------
    *height* here is ONLY the non-planar wall ABOVE the mesh (a 20 mm mount
    with ``height=200`` is a 220 mm object) -- the mesh-hybrid convention,
    because the mesh's own height is not known until its bounds are read,
    unlike the parametric base's caller-supplied ``transition_height``.

    Seam-angle alignment -- deliberately NOT a ring roll
    ------------------------------------------------------
    :func:`build_mesh_hybrid_print` rolls its own ``mesh_ring`` array by the
    matching seam index so ring 0 lines up with ``blend_stack``'s
    ``theta0``-rotated parametric stack under ONE shared rotation -- a
    discrete, index-aligned scheme. Loop Fabric's blend is CONTINUOUS
    (:func:`trident_gcode.profile_stack.mesh_ring_radius_at`, angular
    interpolation at an arbitrary query angle) and every angle it is queried
    at -- stitch angles, the plain ``shape()`` call it blends against, the
    move-to-start point -- is already an ABSOLUTE angle in the mesh's own
    placement frame (``seam_theta`` is added at the call site, mirroring
    :func:`build_loop_hybrid_print`'s own seam_theta derivation exactly).
    So ``mesh_ring`` is passed to :func:`build_loop_fabric` UNROLLED, in
    exactly the frame :func:`top_contour_from_mesh` returns it in -- rolling
    it here would shift its own angle grid out from under the absolute
    angles the blend queries it at, corrupting the blend near the seam. The
    seam ANGLE itself is still found with :func:`_nearest_ring_index`
    against this same (unrolled) ``mesh_ring`` -- the identical mechanism
    :func:`build_mesh_hybrid_print` uses to find its own roll index -- just
    turned into radians instead of a rotation, because
    :func:`build_loop_fabric` takes an angle (``seam_theta``), not a ring
    rotation.

    Pre-flight height check -- deferred, like the parametric hybrid path
    ----------------------------------------------------------------------
    Unlike :func:`build_mesh_hybrid_print`'s own ``total_height >
    profile.z_max`` check, this function does NOT recompute an upfront
    total-height estimate: Loop Fabric's own top Z
    (``line0 + (n_rows-1)*row_mm + ...``, see loop_fabric.py) is a
    genuinely different formula from the parametric wall's, driven by
    row/loop geometry and this printer's own ``z_amp_max`` clamping rather
    than a flat ``layer_height`` stack. Duplicating an approximate version
    of that formula here would risk silently drifting from the real one.
    Exactly like :func:`build_loop_hybrid_print` (the parametric loop-hybrid
    entry point) above, this defers to :func:`build_loop_fabric`'s own
    internal ``top_z > profile.z_max`` check as the real backstop -- the
    server layer's own conservative lower-bound estimate
    (``serve.py``'s ``_mesh_lower_bound_top``) still runs before either
    function does, unconditionally, for any mesh-hybrid request.

    UNTESTED ON REAL HARDWARE, like every other Loop Fabric + hybrid-base
    combination this feature adds -- see CLAUDE.md's print-tested-claims
    rule; serve.py surfaces a "GUESS, NOT PRINT-TESTED" warning for this
    combined path.

    Raises OrcaSliceError (from orca_slice.py, carrying Orca's captured
    stderr verbatim), OrcaGcodeParseError or ValueError on any failure --
    there is never a silent fallback to a cuff-anchored, non-hybrid Loop
    Fabric print.
    """
    profile = writer.profile

    for name, val in (("scale", scale), ("layer_height", layer_height),
                      ("height", height), ("blend_height", blend_height),
                      ("radius", radius), ("seam_coverage", seam_coverage)):
        if not isinstance(val, (int, float)) or isinstance(val, bool) \
                or not math.isfinite(float(val)):
            raise ValueError(
                "%s must be a finite number, got %r -- a non-finite value "
                "passes every comparison downstream instead of tripping it, "
                "so it is rejected here rather than clamped" % (name, val))
    if seam_style not in ("fillet", "chamfer"):
        raise ValueError(
            "seam_style must be 'fillet' or 'chamfer', got %r" % (seam_style,))
    if scale <= 0.0:
        raise ValueError("scale must be positive, got %r" % (scale,))
    if layer_height <= 0.0:
        raise ValueError("layer_height must be positive, got %r" % (layer_height,))
    if height <= 0.0:
        raise ValueError(
            "height must be positive, got %r -- for this mesh hybrid it is "
            "the non-planar wall ABOVE the mesh, not the whole object"
            % (height,))
    if blend_height < 0.0:
        raise ValueError("blend_height must not be negative, got %r" % (blend_height,))
    if not tris:
        raise ValueError("no triangles to slice -- the imported mesh is empty")

    # 1. Uniform scale, mirroring serve.py's own mesh-scale step -- identical
    #    to build_mesh_hybrid_print's own step 1.
    if scale != 1.0:
        tris = _scaled(tris, scale)

    (minx, miny, minz), (maxx, maxy, maxz) = mesh_bounds(tris)
    mesh_height = maxz - minz
    if not (mesh_height > 0.0):
        raise ValueError(
            "the mesh has no Z extent (%.4f mm), so there is nothing to slice "
            "into a planar base. Export the model Z-up (the print direction is "
            "+Z) and check the units." % (mesh_height,))

    # 2. The seam height -- the mesh's own top, not a layer-snapped multiple.
    #    Identical reasoning to build_mesh_hybrid_print's own step 2.
    achieved_base_height = mesh_height
    if achieved_base_height < 2.0 * layer_height:
        raise ValueError(
            "the mesh is only %.3f mm tall, which is under two %.3f mm layers, "
            "so there is no solid base to print before the Loop Fabric wall "
            "starts. Use a taller model or a smaller layer height."
            % (mesh_height, layer_height))
    n_base_layers, base_layer_height = _mesh_base_layers(mesh_height, layer_height)

    # 3. Placement -- identical to build_mesh_hybrid_print's own step 3.
    mx, my = mesh_xy_midpoint(tris)
    cx, cy = center if center is not None else profile.bed_center
    tris = _translated(tris, cx - mx, cy - my, -minz)

    # 4. Pre-flight, all of it before the subprocess. Footprint-fits-bed and
    #    mesh-sliceable checks are identical to build_mesh_hybrid_print's own
    #    step 4; the total-height check is deliberately NOT duplicated here
    #    -- see this function's own docstring section on why.
    span_x, span_y = maxx - minx, maxy - miny
    lo_x, hi_x = cx - span_x / 2.0, cx + span_x / 2.0
    lo_y, hi_y = cy - span_y / 2.0, cy + span_y / 2.0
    if (lo_x < 0.0 or lo_y < 0.0
            or hi_x > profile.bed_size_x or hi_y > profile.bed_size_y):
        raise ValueError(
            "the mesh footprint %.1f x %.1f mm centered at (%.1f, %.1f) spans "
            "X[%.1f-%.1f] Y[%.1f-%.1f], outside this printer's %.0f x %.0f mm "
            "bed. Scale the model down or move it." % (
                span_x, span_y, cx, cy, lo_x, hi_x, lo_y, hi_y,
                profile.bed_size_x, profile.bed_size_y))

    mid_loop = slice_outer_loop(tris, mesh_height / 2.0)
    if mid_loop is None or len(mid_loop) < 4:
        raise ValueError(
            "no printable cross-section at the mesh's own mid-height "
            "(z=%.3f mm) -- is the STL watertight and Z-up? Nothing was sent "
            "to OrcaSlicer." % (mesh_height / 2.0,))

    # The seam ring -- identical extraction to build_mesh_hybrid_print's own
    # step (top_contour_from_mesh raises on a degenerate, multi-loop or
    # non-star-convex section). Sampled at the middle of the last printed
    # layer for the same reason build_mesh_hybrid_print samples there (see
    # its own comment): always strictly inside the solid, even when
    # achieved_base_height lands exactly on maxz.
    mesh_ring = top_contour_from_mesh(
        tris, points_per_turn, z=achieved_base_height - base_layer_height * 0.5)

    # 5. The user's TRUE solid, straight to Orca.
    stl_bytes = write_binary_stl(tris)

    # 6. Slice -> parse -> header -> replay -> placement check -> retract ->
    #    seam marker. The same trust boundary every hybrid entry point
    #    crosses.
    replay_report, achieved_base_height, orca_top_z = _slice_replay_and_seam(
        writer, stl_bytes=stl_bytes, layer_height=base_layer_height,
        wall_count=wall_count, infill_density=infill_density,
        infill_pattern=infill_pattern, orca_path=orca_path,
        top_shell_layers=top_shell_layers, bottom_shell_layers=bottom_shell_layers,
        process_overrides=process_overrides,
        filament_name=filament_name,
        seam_z=achieved_base_height, planar_fan_speed=planar_fan_speed,
        base_fan_curve=base_fan_curve,
    )

    # 7b. Fan: Loop Fabric has no fan_off_layers ramp of its own -- see
    #     build_loop_hybrid_print's own step 5b for the full rationale.
    #     Mirrored verbatim here.
    if planar_fan_speed is not None or base_fan_curve is not None:
        fan_already_on = True
    else:
        writer.set_fan(fan_speed if fan_speed is not None else writer.fan_speed)
        fan_already_on = True

    # 7c. Seam alignment: find the angle, NOT a ring roll -- see this
    #     function's own docstring section on why mesh_ring is passed to
    #     build_loop_fabric UNROLLED, unlike build_mesh_hybrid_print's own
    #     roll-mesh_ring-for-blend_stack scheme.
    wx, wy, _wz = writer.position
    seam_k = _nearest_ring_index(mesh_ring, (wx - cx, wy - cy))
    seam_theta = 2.0 * math.pi * seam_k / points_per_turn

    wall_report = build_loop_fabric(
        writer, shape=shape_fn, height=height, spec=loop_spec,
        radius_envelope=radius_envelope,
        xy_twist_turns=xy_twist_turns,
        cage=cage,
        center=(cx, cy),
        first_layer_squish=first_layer_squish,
        cuff_lh=cuff_lh,
        points_per_turn=points_per_turn,
        travel_z_clearance=travel_z_clearance,
        fan_speed=fan_speed,
        resume=True, base_z=achieved_base_height, seam_theta=seam_theta,
        fan_already_on=fan_already_on,
        blend_ring=mesh_ring, blend_height=blend_height,
        seam_style=seam_style, seam_coverage=seam_coverage,
    )

    return {
        "hybrid": True,
        "loop_hybrid": True,
        "mesh_base": True,
        "achieved_base_height_mm": achieved_base_height,
        "orca_base_layers": n_base_layers,
        "orca_base_top_z_mm": orca_top_z,
        "base_layer_height_mm": base_layer_height,
        "mesh_height_mm": mesh_height,
        "wall_height_mm": height,
        "total_height_mm": achieved_base_height + height,
        "blend_height_mm": blend_height,
        "seam_style": seam_style,
        "seam_coverage": seam_coverage,
        **replay_report,
        **wall_report,
    }
