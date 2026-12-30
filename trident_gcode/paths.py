"""2D base profiles and continuous (seamless) spiral path generation.

A continuous thick print is, at heart, vase-mode on steroids: a single XY loop
that is swept upward without ever lifting the nozzle, while Z is free to wobble
non-planar.  This module builds the *geometry*; ``gcode.py`` turns it into moves.

Coordinates here are produced centred on (0,0) and then offset to the bed centre
by the caller, so the profile shapes stay easy to reason about.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Callable


# ---------------------------------------------------------------- base shapes
# Each base shape is a function theta -> radius(theta), theta in radians.
# This makes it trivial to compose organic outlines (stars, lobes, superellipse).

def circle(radius: float) -> Callable[[float], float]:
    return lambda theta: radius


def star(radius: float, points: int = 5, depth: float = 0.3) -> Callable[[float], float]:
    """Smooth star / gear-like lobed profile. ``depth`` 0..1 of the radius."""
    return lambda theta: radius * (1.0 - depth * 0.5 * (1 - math.cos(points * theta)))


def superellipse(radius: float, n: float = 4.0) -> Callable[[float], float]:
    """Squircle-ish profile. n=2 circle, larger n -> squarer."""
    def r(theta: float) -> float:
        c = abs(math.cos(theta)) ** n
        s = abs(math.sin(theta)) ** n
        return radius / max((c + s) ** (1.0 / n), 1e-9)
    return r


@dataclass
class SpiralSpec:
    """Parameters for a continuous non-planar spiral."""
    base_radius: float = 35.0          # mm
    height: float = 60.0               # mm total
    layer_height: float = 0.30         # mm rise per turn (spiral pitch)
    points_per_turn: int = 240         # XY resolution

    # XY twist: rotate the cross-section as it rises so lobes spiral up the
    # column (the classic "twisted vase" look). Measured in full turns over the
    # whole height. 0 = lobes run straight up.
    xy_twist_turns: float = 0.0

    # Non-planar Z modulation: z gets += z_amp * sin(z_waves*theta + z_phase*t)
    z_amp: float = 0.0                 # mm wave amplitude (0 = planar top)
    z_waves: int = 4                   # number of waves around the perimeter
    z_twist_turns: float = 0.0         # how much the wave pattern rotates over height
    # Fraction of total height over which the wave amplitude ramps 0 -> full.
    # Keeps the first layers planar so the bottom adheres and the nozzle never
    # dips below the bed.
    z_amp_ramp: float = 0.15

    # Radius modulation for organic bulging (function of height fraction t).
    radius_envelope: Callable[[float], float] | None = None  # t in [0,1] -> scale

    # Asymmetric "control cage": a grid of radius scale factors applied AFTER the
    # symmetric radius_envelope, letting users bulge/dent LOCAL regions of the
    # wall. N rows (height; bottom row = t 0, top row = t 1, evenly spaced) x M
    # columns (azimuth; column j at bed angle theta = 2*pi*j/M, periodic). The
    # cage is sampled with cosine-eased bilinear interpolation (see cage_scale)
    # and is anchored to the BED, not the twisted shape. None = symmetric.
    cage: list | None = None

    # Spine offset: maps height fraction t -> (dx, dy) XY displacement of the
    # cross-section CENTRE, breaking radial symmetry (leaning / bent vases).
    # Applied to the final x/y AFTER radius+texture+ovality. None = centred.
    spine_offset: Callable[[float], tuple[float, float]] | None = None

    # Ovality: turns the circular cross-section elliptical. Applied to the final
    # x/y AFTER radius+texture but BEFORE the spine offset, so textures stay
    # attached to the wall. Used value is clamped to [-0.4, 0.4].
    # x *= (1 + ovality); y *= (1 - ovality). 0 = circular.
    ovality: float = 0.0

    # Z-amplitude envelope: callable(t) -> scale multiplying z_amp.
    # None = current behaviour (ramp from z_amp_ramp, then full amplitude).
    # When provided, overrides the built-in ramp: z_mod = z_amp * envelope(t).
    z_amp_envelope: Callable[[float], float] | None = None

    # --- Radial surface texture (OGcode-style pattern library) ---------------
    # Displaces the RADIUS, not Z — so it costs zero Z-velocity budget and can
    # never strike the probe behind the nozzle. Aggressive textures are fine
    # here; the practical limit is overhang (radial change per turn).
    # Patterns: vwave | hwave | ripple | diamond | bubbles | pleats | hammered
    r_pattern: str | None = None
    r_amp: float = 1.0                 # mm radial displacement amplitude
    r_waves: int = 12                  # pattern repeats around the perimeter
    r_bands: float = 6.0               # pattern cycles over the full height
    r_twist_turns: float = 0.0         # rotate the pattern over the height
    r_phase: float = 0.0               # pattern offset (fraction of a cycle)
    r_fade_in: float = 0.10            # height fraction to fade the texture in
    r_fade_out: float = 0.0            # height fraction to fade it out at the top
    r_envelope: Callable[[float], float] | None = None  # overrides fades: t -> 0..1
    # Open-lattice mode: flip the pattern phase half a cycle on every other
    # turn. Successive turns then displace in OPPOSITE radial directions and
    # only bond where the zigzags cross — the wall becomes an open mesh of
    # strands bridging air between crossing nodes (fabric/chainmail vases).
    # Works best with vwave/pleats, amp 2-3mm, waves 15-40, slow print speed.
    r_alternate: bool = False

    # Zone Overrides: height-band regions that override texture pattern/depth
    # and/or xy-twist rate for just that band (see ZoneOverride below). None
    # or an empty list = today's behaviour exactly, byte-identical.
    zones: "list[ZoneOverride] | None" = None

    # Radius-based speed compensation (opt-in, default OFF = byte-identical).
    # On an asymmetric cross-section (star, lobes, deep texture) a point at a
    # small local radius travels a shorter arc per turn, so LESS time passes
    # before the nozzle lays the next turn on top of it -- that spot gets less
    # cooling than a wide one. When True, spiral_path() attaches a per-point
    # ``speed_scale`` (see radius_speed_scale()) that the generators multiply
    # into the already-selected feedrate, evening out the time-per-turn.
    # Safety: the scale is only ever <= 1.0, so this can only SLOW the print
    # relative to the speed already asked for -- it can never raise a
    # feedrate, and the machine ceiling stays clamp_feedrate_for_z()'s job
    # (extrusion.py), taken from the selected PrinterProfile.
    # FIRST-PASS HEURISTIC: not validated on real hardware.
    radius_speed_comp: bool = False


@dataclass
class ZoneOverride:
    """One height band of the wall generated with different parameters than
    the rest of the print -- the "Zone Overrides" feature.

    ``t_lo``/``t_hi`` are height fractions (0..1); ``blend`` is the ramp
    width, in t, at EACH edge (so a full band shorter than 2*blend still
    ramps smoothly, never spikes). ``r_pattern``: ``None`` inherits
    ``SpiralSpec.r_pattern``, ``""`` means "no texture in this band" (an
    explicit override to smooth), any name in ``_R_PATTERNS`` overrides.
    ``r_amp``/``r_twist_turns``/``xy_twist_turns``: ``None`` inherits the
    global value.

    ``r_twist_turns`` rotates only this zone's TEXTURE (the pattern's own
    angular coordinate), crossfaded exactly like ``r_pattern``/``r_amp`` --
    its contribution is already bounded by ``r_amp`` and made continuous by
    the same weight ramp, so it needs no separate integral treatment.
    ``xy_twist_turns`` instead rotates the WALL's own cross-section, which is
    unbounded and must accumulate continuously (see zone_twist_integral
    below) -- the two twists are independent axes and can be set differently.

    Zones MAY overlap (v2): where two bands' weights both cover a point,
    spiral_path() rescales the weights (max(1, sum of weights)) so the
    combined displacement can never exceed the deepest single zone's own
    r_amp -- see spiral_path()'s texture-crossfade block for the exact
    argument. This module does not itself store any resolution of overlap;
    each zone_weight()/zone_twist_integral() call is independent of every
    other zone.
    """
    t_lo: float
    t_hi: float
    blend: float = 0.02
    r_pattern: str | None = None
    r_amp: float | None = None
    r_twist_turns: float | None = None
    xy_twist_turns: float | None = None


# Max change of the Z-wave amplitude per spiral turn, as a fraction of the
# layer height. Keeps the vertical gap between successive turns positive
# (worst case gap = (1 - _MAX_AMP_STEP) * layer_height at aligned crests), so
# the nozzle can never dive into the previous turn when the amplitude changes.
_MAX_AMP_STEP = 0.6


# --------------------------------------------------- radius speed compensation
# Floor on the per-point feedrate scale (SpiralSpec.radius_speed_comp). 0.5 =
# a point at half the reference radius or less prints at half the requested
# speed and no slower. Below this the head would crawl to a near-stop on a
# sharp star point (a deep 5-point star dips close to r=0), which oozes and
# strings where it dwells and inflates print time without bound. Named and
# tunable, in the style of _MAX_AMP_STEP above, deliberately conservative.
_MIN_SPEED_SCALE = 0.5

# Smallest reference radius the scale will divide by (mm). Guards the
# DENOMINATOR only -- never the result -- so a pathological spec (base_radius
# 0, or a spine offset that puts the wall on its own centre) yields a finite
# ratio instead of inf/NaN, which would then survive every min()/max() below
# it silently (CLAUDE.md: non-finite floats defeat guards rather than trip
# them). Not a machine limit: it is a divide-by-zero guard, and no ceiling of
# any kind is derived from it.
_MIN_SPEED_REF_MM = 1.0


def radius_speed_scale(local_radius: float, ref_radius: float) -> float:
    """Per-point feedrate SCALE in (0, 1] for radius-based cooling evening.

    ``local_radius`` is the point's distance from its own cross-section
    centre; ``ref_radius`` is the design's nominal radius (SpiralSpec.
    base_radius) -- a stable, always-present reference, deliberately NOT the
    shape's own peak/min radius, which would need a second full pass over the
    path to compute honestly.

    Returns ``min(max(local/ref, _MIN_SPEED_SCALE), 1.0)``: at or beyond the
    nominal radius the speed is untouched, and inside it the feedrate is
    scaled DOWN so a narrow section takes closer to the same time per turn as
    a wide one, giving the fresh bead a more even amount of time to cool
    before the next turn lands on it. Never above 1.0 -- this only ever slows
    a move down relative to the speed the caller already chose, so it can
    never ask the machine for more than it was going to get.

    Non-finite inputs would be an internal geometry bug, not user input
    (serve.py rejects non-finite request fields at the boundary): fall back to
    1.0, i.e. exactly the pre-feature speed. Returning the unchanged nominal
    speed is the conservative answer -- it cannot produce Fnan, cannot stall
    the head at scale 0, and cannot exceed what was requested.

    FIRST-PASS HEURISTIC. The linear radius ratio is a plausible model of
    time-per-turn, not a measured cooling curve; nobody has printed it. Treat
    the numbers here as a starting point pending a real print test.
    """
    if not (math.isfinite(local_radius) and math.isfinite(ref_radius)):
        return 1.0
    scale = abs(local_radius) / max(abs(ref_radius), _MIN_SPEED_REF_MM)
    if not math.isfinite(scale):
        return 1.0
    return min(max(scale, _MIN_SPEED_SCALE), 1.0)


def _tri(x: float) -> float:
    """Triangle wave, period 2*pi, range [-1, 1]."""
    return 2.0 / math.pi * math.asin(math.sin(x))


# Each pattern maps (a, b) -> [-1, 1], where a = angular coordinate (radians,
# already includes waves/twist/phase) and b = vertical coordinate (radians,
# 2*pi per band). Positive values displace the wall outward.
_R_PATTERNS: dict = {
    # vertical ridges running straight up the wall
    "vwave":   lambda a, b: math.sin(a),
    # horizontal ripples wrapping the wall
    "hwave":   lambda a, b: math.sin(b),
    # diagonal ripple (classic candle-wax look)
    "ripple":  lambda a, b: math.sin(a + b),
    # diamond lattice from two crossing triangle waves
    "diamond": lambda a, b: _tri(a + b) * _tri(a - b),
    # rounded outward bumps on a grid
    "bubbles": lambda a, b: max(0.0, math.sin(a) * math.sin(b)) ** 1.5,
    # sharp vertical pleats (triangle ridges)
    "pleats":  lambda a, b: _tri(a),
    # pseudo-random hammered-metal facets (inward dimples, deterministic)
    # Three waves can add up past 1: held there, so depth means depth (it used to
    # cut up to 1.63 times deeper than r_amp).
    "hammered": lambda a, b: -min(1.0, abs(
        (math.sin(a) * math.sin(b)
         + math.sin(1.618 * a + 2.4) * math.sin(0.7 * b + 1.3)
         + math.sin(0.5347 * a + 4.0) * math.sin(1.93 * b + 2.2)) / 1.8)),
}

R_PATTERN_NAMES = sorted(_R_PATTERNS.keys())


def _r_pattern_fn(name: str):
    """``_R_PATTERNS[name]``, raising the same error ``spiral_path`` always
    has for an unknown pattern name. Shared by the global texture and every
    Zone Override so there is exactly one implementation of each pattern.
    """
    fn = _R_PATTERNS.get(name)
    if fn is None:
        raise ValueError(
            f"unknown r_pattern '{name}', expected one of {R_PATTERN_NAMES}")
    return fn


def zone_weight(z: "ZoneOverride", t: float) -> float:
    """Trapezoid membership of height fraction ``t`` in zone ``z``: 0 outside
    ``[t_lo, t_hi]``, ramping linearly 0->1 over ``blend`` at each edge, 1 in
    the middle. Same shape as point_edit.py's ProtectionSpec falloff ramp.
    """
    a, d = z.t_lo, z.t_hi
    if t <= a or t >= d:
        return 0.0
    bl = max(0.0, min(z.blend, (d - a) / 2.0))
    if bl <= 0.0:
        return 1.0
    b, c = a + bl, d - bl
    if t < b:
        return (t - a) / bl
    if t > c:
        return (d - t) / bl
    return 1.0


def zone_twist_integral(z: "ZoneOverride", t: float) -> float:
    """Closed-form INTEGRAL_0^t zone_weight(z, u) du.

    Lets a zone's xy-twist be treated as a RATE and integrated into a
    continuous rotation angle instead of switched abruptly at the zone edges
    -- an abrupt switch would rotate the cross-section instantly between two
    adjacent turns, printing a new turn with nothing underneath it. O(1),
    resolution-independent (matches at any points_per_turn), and mirrored
    verbatim in viewer/preview_math.js for the live draft preview.
    """
    a, d = z.t_lo, z.t_hi
    if t <= a:
        return 0.0
    bl = max(0.0, min(z.blend, (d - a) / 2.0))
    b, c = a + bl, d - bl
    if bl <= 0.0:
        return min(t, d) - a if t > a else 0.0
    if t <= b:
        return (t - a) ** 2 / (2.0 * bl)
    if t <= c:
        return bl / 2.0 + (t - b)
    if t <= d:
        return bl / 2.0 + (c - b) + (t - c) - (t - c) ** 2 / (2.0 * bl)
    return (d - a) - bl


def _fade_envelope(t: float, fade_in: float, fade_out: float) -> float:
    """0..1 envelope ramping in over ``fade_in`` and out over ``fade_out``."""
    e = 1.0
    if fade_in > 0.0 and t < fade_in:
        e = min(e, t / fade_in)
    if fade_out > 0.0 and t > 1.0 - fade_out:
        e = min(e, (1.0 - t) / fade_out)
    return max(0.0, e)


def _r_coords(spec: SpiralSpec, theta: float, t: float, phi: float,
              r_twist_turns: float | None = None) -> tuple[float, float, float]:
    """(a, b, env) angular/vertical texture coordinates + fade envelope, for
    the GLOBAL r_pattern settings on ``spec`` -- exactly the expression
    ``spiral_path`` has always used, factored out so a Zone Override's own
    pattern can reuse it (its ``a``/``b`` differ only when the zone sets its
    own r_pattern/r_amp/r_twist_turns, never its own waves/bands/phase/fades
    -- those stay global by design, see paths.py's SpiralSpec docstring).

    ``r_twist_turns``: ``None`` (the default) uses ``spec.r_twist_turns`` --
    the SAME float, so a caller that never passes this gets a bit-identical
    ``a`` to before this parameter existed. A Zone Override with its own
    ``r_twist_turns`` passes it here instead, rotating only that zone's own
    sampled texture.
    """
    tw = spec.r_twist_turns if r_twist_turns is None else r_twist_turns
    a = spec.r_waves * theta + 2.0 * math.pi * (tw * t + spec.r_phase)
    if spec.r_alternate and int(phi / (2.0 * math.pi)) % 2 == 1:
        a += math.pi          # odd turns swing the opposite way
    b = 2.0 * math.pi * spec.r_bands * t
    env = (spec.r_envelope(t) if spec.r_envelope is not None
           else _fade_envelope(t, spec.r_fade_in, spec.r_fade_out))
    return a, b, env


def cage_scale(cage, theta, t):
    """Smooth (cosine-eased bilinear) sample of the cage grid.

    Periodic in theta; clamped in t. cage: N rows x M cols, row 0 = bottom.
    """
    n = len(cage)
    m = len(cage[0])
    ft = min(max(t, 0.0), 1.0) * (n - 1)
    i0 = min(int(ft), n - 2)
    u = ft - i0
    u = (1.0 - math.cos(math.pi * u)) / 2.0
    tau = (theta % (2.0 * math.pi)) / (2.0 * math.pi) * m
    j0 = int(tau) % m
    v = tau - int(tau)
    v = (1.0 - math.cos(math.pi * v)) / 2.0
    j1 = (j0 + 1) % m
    a = cage[i0][j0] * (1.0 - v) + cage[i0][j1] * v
    b = cage[i0 + 1][j0] * (1.0 - v) + cage[i0 + 1][j1] * v
    return a * (1.0 - u) + b * u


@dataclass
class PathPoint:
    x: float
    y: float
    z: float
    # True local layer height: the vertical gap to the point one turn below
    # (z(i) - z(i - points_per_turn)). None on the first turn, where the bead
    # sits on the bed and the nominal layer height applies. With z twist/waves
    # or during the amplitude ramp this varies around each turn, so gap-aware
    # extrusion needs it per point.
    gap: float | None = None
    # Wall tilt angle (radians). Positive = leaning outward (overhang).
    # Computed from the radial change vs one turn below. None on the first turn.
    tilt: float | None = None
    # Radius-based speed scale in (0, 1], or None when
    # SpiralSpec.radius_speed_comp is off (the default). Generators multiply
    # it into the feedrate they already selected; None means "leave the speed
    # alone", which is what keeps the default output byte-identical.
    speed_scale: float | None = None
    # Centre of this point's cross-section (the spine offset). Wall tilt is
    # measured from here, not from the world origin.
    ox: float = 0.0
    oy: float = 0.0


def recompute_gap_tilt(pts: list[PathPoint], ppt: int,
                       gaps: list[float | None] | None = None) -> None:
    """Set each point's gap (true vertical distance to the point one turn
    below) and wall tilt from the FINAL geometry. None on the first turn.
    ``gaps``: distances to the plastic really underneath, where those differ."""
    for i, p in enumerate(pts):
        if i >= ppt:
            prev = pts[i - ppt]
            p.gap = p.z - prev.z if gaps is None else gaps[i]
            # Radial change relative to the (possibly moving) cross-section
            # centre, each point from its own.
            dr = (math.hypot(p.x - p.ox, p.y - p.oy)
                  - math.hypot(prev.x - prev.ox, prev.y - prev.oy))
            vgap = max(p.gap, 0.01)
            p.tilt = math.atan2(dr, vgap)
        else:
            p.gap = None
            p.tilt = None


# ---------------------------------------------------------------- Z floor
# Float noise allowance: a gap that is exactly the minimum must not be
# "corrected", or unaffected designs would change in the last bit.
_FLOOR_TOL = 1e-9


def floor_z(z: float, below_z: float | None, layer_height: float,
            surface_z: float = 0.0, nominal_gap: float | None = None,
            bed_z: float | None = None) -> float:
    """The one rule that keeps a spiral wall out of plastic already printed.

    ``below_z`` is the FINAL (already floored) Z of the point one turn below,
    or None on the first turn, where ``surface_z`` (base top, or the
    first-layer height above the bed) is the floor. Otherwise the floor is
    ``below_z + (1 - _MAX_AMP_STEP) * layer_height``. ``nominal_gap`` is the
    unmodulated pitch at this point, for walls whose own design closes up
    (the flat lead-out turn of a contour stack): the floor never asks for more
    than that, but never goes below the turn underneath either.

    Only ever raises Z. XY is never touched. A point requested below the bed
    plate itself (``bed_z``) is returned as is: GcodeWriter refuses the whole
    design, and the floor must not turn that refusal into an accepted print.
    """
    if bed_z is not None and z < bed_z - 1e-6:
        return z
    if below_z is None:
        limit = surface_z
    else:
        gap = (1.0 - _MAX_AMP_STEP) * layer_height
        if nominal_gap is not None:
            gap = min(gap, max(nominal_gap, 0.0))
        limit = below_z + gap
    return limit if z < limit - _FLOOR_TOL else z


# ---------------------------------------------------- plastic really underneath
# floor_z() compares a point with the SAME INDEX one turn down. That is the
# plastic under the nozzle only while the outline stays where it is. Twist,
# lean, a changing silhouette or cage, a moving pattern and the point edits all
# shift a turn sideways, and on a waved wall another part of the turn below,
# at another height, then lies under the nozzle. The functions here look the
# plastic up by its place on the bed instead.

# Nozzle below laid plastic by less than this share of a layer height is the
# rounding of two polylines, not a strike.
_STRIKE_TOL = 0.05


class _LaidPlastic:
    """The wall laid so far, as segments k-1 -> k, found by place."""

    def __init__(self, xs, ys, zs, reach):
        self.xs, self.ys, self.zs, self.reach = xs, ys, zs, reach
        self.cell = max(1.5, 2.0 * reach)
        self.segs: dict = {}       # cell -> [(top z, k)]
        self.top: dict = {}        # cell -> highest z ever laid in it

    def _cells(self, k, grow):
        x0, x1, y0, y1 = self.xs[k - 1], self.xs[k], self.ys[k - 1], self.ys[k]
        if x0 > x1:
            x0, x1 = x1, x0
        if y0 > y1:
            y0, y1 = y1, y0
        c = self.cell
        a, b = int((x0 - grow) // c), int((x1 + grow) // c)
        d, e = int((y0 - grow) // c), int((y1 + grow) // c)
        if a == b and d == e:
            return ((a, d),)
        return [(i, j) for i in range(a, b + 1) for j in range(d, e + 1)]

    def lay(self, k, low, keep_from):
        """Add segment k. ``low``: nothing at or under it matters any more,
        except segments from ``keep_from`` on."""
        z0, z1 = self.zs[k - 1], self.zs[k]
        hi = z0 if z0 > z1 else z1
        for c in self._cells(k, 0.0):
            old = self.segs.get(c)
            if old is None:
                self.segs[c] = [(hi, k)]
                self.top[c] = hi
                continue
            if len(old) > 24 and len(old) % 8 == 0:
                old[:] = [q for q in old if q[0] > low or q[1] >= keep_from]
            old.append((hi, k))
            if hi > self.top[c]:
                self.top[c] = hi

    def under(self, i, above):
        """[(u, plastic z, distance, k)]: where segment i (u = 0..1 along it)
        passes over, or within reach beside, a strand reaching over ``above``.
        Per strand only its nearest place counts, not everything in a circle:
        on a slope that would find the strand's own higher part."""
        xs, ys, zs = self.xs, self.ys, self.zs
        r = self.reach
        ax, ay, bx, by = xs[i - 1], ys[i - 1], xs[i], ys[i]
        fx, fy = bx - ax, by - ay
        ff = fx * fx + fy * fy
        found: list = []
        seen: set = set()
        # Out of reach at a glance: both ends off to the same side.
        x0, x1 = (ax - r, bx + r) if ax < bx else (bx - r, ax + r)
        y0, y1 = (ay - r, by + r) if ay < by else (by - r, ay + r)
        for c in self._cells(i, r):
            if self.top.get(c, above) <= above:
                continue
            for hi, k in self.segs[c]:
                if hi <= above:
                    continue
                cx, dx = xs[k - 1], xs[k]
                if (cx < x0 and dx < x0) or (cx > x1 and dx > x1):
                    continue
                cy, dy = ys[k - 1], ys[k]
                if (cy < y0 and dy < y0) or (cy > y1 and dy > y1) or k in seen:
                    continue
                seen.add(k)
                ex, ey = dx - cx, dy - cy
                ll = ex * ex + ey * ey
                if ll <= 0.0:
                    continue
                z0, rise = zs[k - 1], zs[k] - zs[k - 1]
                for u, px, py in ((0.0, ax, ay), (1.0, bx, by)):
                    v = ((px - cx) * ex + (py - cy) * ey) / ll
                    if v < 0.0:
                        continue            # nearer to the segment before
                    if v > 1.0:
                        # The corner itself, unless the next segment is nearer.
                        if ((px - dx) * (xs[k + 1] - dx)
                                + (py - dy) * (ys[k + 1] - dy)) > 0.0:
                            continue
                        v = 1.0
                    d = math.hypot(cx + ex * v - px, cy + ey * v - py)
                    if d <= r:
                        found.append((u, z0 + rise * v, d, k))
                if ff > 0.0:                # its corner beside this segment
                    u = ((dx - ax) * fx + (dy - ay) * fy) / ff
                    if 0.0 < u < 1.0:
                        d = math.hypot(ax + fx * u - dx, ay + fy * u - dy)
                        if d <= r:
                            found.append((u, zs[k], d, k))
                den = fx * ey - fy * ex
                if den != 0.0:              # the two strands cross
                    u = ((cx - ax) * ey - (cy - ay) * ex) / den
                    v = ((cx - ax) * fy - (cy - ay) * fx) / den
                    if 0.0 < u < 1.0 and 0.0 <= v <= 1.0:
                        found.append((u, z0 + rise * v, 0.0, k))
        return found


def _lowest_from(zs: list[float]) -> list[float]:
    """out[i] = lowest of zs[i:]."""
    out = zs[:]
    for i in range(len(zs) - 2, -1, -1):
        if out[i + 1] < out[i]:
            out[i] = out[i + 1]
    return out


def wall_strikes(xs: list[float], ys: list[float], zs: list[float], ppt: int,
                 layer_height: float, line_width: float) -> bool:
    """Does this wall drive the nozzle into plastic it laid earlier?

    Cheap where it cannot: only plastic higher than something still to come is
    remembered, which is nothing at all on a wall without waves.
    """
    n = len(zs)
    lag = max(4, ppt // 4)          # not the strand still being drawn
    tol = _STRIKE_TOL * layer_height
    low = _lowest_from(zs)
    laid = _LaidPlastic(xs, ys, zs, line_width / 2.0)
    for i in range(lag + 1, n):
        k = i - lag
        if zs[k] > low[i] + tol or zs[k - 1] > low[i] + tol:
            laid.lay(k, low[i], n)
        if not laid.segs:
            continue
        z0, z1 = zs[i - 1], zs[i]
        for u, zc, _d, _k in laid.under(i, (z0 if z0 < z1 else z1) + tol):
            if zc - (z0 + (z1 - z0) * u) > tol:
                return True
    return False


def _steepest(xs: list[float], ys: list[float], zs: list[float]) -> float:
    """The steepest climb or drop along the strand, mm per mm."""
    out = 0.0
    for i in range(1, len(zs)):
        dz = abs(zs[i] - zs[i - 1])
        run = math.hypot(xs[i] - xs[i - 1], ys[i] - ys[i - 1])
        if run > 1e-3 and dz > out * run:
            out = dz / run
    return out


def _no_cliff(xs, ys, zs, gaps, i, z, slope, last) -> float:
    """Height for point i that keeps the strand from dropping or climbing more
    steeply than the design's own steepest place: a nozzle coming down a cliff
    would hit the bead it has just laid. Raises the low side only: this point,
    or the ones before it (not beyond ``last``)."""
    run = math.hypot(xs[i] - xs[i - 1], ys[i] - ys[i - 1])
    z = max(z, zs[i - 1] - slope * run)
    need, k = z, i
    while k > last:
        need -= slope * math.hypot(xs[k] - xs[k - 1], ys[k] - ys[k - 1])
        k -= 1
        up = need - zs[k]
        if up <= _FLOOR_TOL:
            break
        zs[k] = need
        if gaps[k] is not None:
            gaps[k] += up
    return z


def _beneath(xs, ys, zs, k, x, y, lo, hi):
    """(z, distance, k) of the place on the strand nearest to (x, y), walking
    from vertex k (lo <= k <= hi) for as long as it gets nearer."""
    d = (xs[k] - x) ** 2 + (ys[k] - y) ** 2
    while k < hi:
        e = (xs[k + 1] - x) ** 2 + (ys[k + 1] - y) ** 2
        if e >= d:
            break
        k, d = k + 1, e
    while k > lo:
        e = (xs[k - 1] - x) ** 2 + (ys[k - 1] - y) ** 2
        if e >= d:
            break
        k, d = k - 1, e
    z = zs[k]
    for m in (k - 1, k + 1):
        if lo <= m <= hi:
            ex, ey = xs[m] - xs[k], ys[m] - ys[k]
            ll = ex * ex + ey * ey
            if ll > 0.0:
                v = ((x - xs[k]) * ex + (y - ys[k]) * ey) / ll
                if v > 0.0:
                    v = min(v, 1.0)
                    e = (xs[k] + ex * v - x) ** 2 + (ys[k] + ey * v - y) ** 2
                    if e < d:
                        d, z = e, zs[k] + (zs[m] - zs[k]) * v
    return z, math.sqrt(d), k


def rest_on_plastic(xs: list[float], ys: list[float], raw: list[float],
                    ppt: int, layer_height: float, line_width: float,
                    surface_z: float = 0.0,
                    closing: list[float] | None = None,
                    asked: list[float] | None = None,
                    ) -> tuple[list[float], list[float | None]]:
    """Z for a wall that wall_strikes(): every point follows ``raw``, its asked
    height, but stays between the least and the most a bead can stand over the
    plastic really under it. So the nozzle neither sinks into a turn nor lays
    one in the air, and a wave the wall cannot carry comes out lower.

    ``asked`` is the height without waves, None for ``raw``: where that climbs
    by more than a turn may (a point edit stretching the wall), so may this.
    ``closing`` is floor_z()'s nominal height, for a wall whose own design
    closes up. Returns the heights and the true gap under each point, None on
    the first turn.
    """
    n = len(raw)
    lag = max(4, ppt // 4)
    half = line_width / 2.0
    step = _MAX_AMP_STEP * layer_height
    zs = raw[:]
    base = asked if asked is not None else raw
    gaps: list[float | None] = [None] * n
    laid = _LaidPlastic(xs, ys, zs, line_width)
    slope = _steepest(xs, ys, raw)
    at = 0                          # vertex of the turn below, followed along
    lowest = -math.inf              # of the last whole turn
    for i in range(n):
        z = raw[i] if raw[i] > surface_z else surface_z
        if i <= lag:
            zs[i] = z
            continue
        if i % ppt == 0:
            lowest = min(zs[i - ppt:i])
        laid.lay(i - lag, lowest, i - 2 * ppt)
        g_min, g_max = layer_height - step, layer_height + step
        under = None
        if i >= ppt:
            if closing is not None:
                g_min = min(g_min, max(closing[i] - closing[i - ppt], 0.0))
            g_max = max(g_max, base[i] - base[i - ppt])
            x, y = xs[i], ys[i]
            lo, hi = max(0, i - 2 * ppt), i - ppt // 2
            at = min(max(at + 1, lo), hi)
            under, d, at = _beneath(xs, ys, zs, at, x, y, lo, hi)
            if d > half:
                # Lost the strand (a sharp corner, an overhang): look at all
                # of the last turn for the nearest place.
                for m in range(max(0, i - ppt - ppt // 2), hi + 1, 4):
                    if (xs[m] - x) ** 2 + (ys[m] - y) ** 2 < d * d:
                        got = _beneath(xs, ys, zs, m, x, y, lo, hi)
                        if got[1] < d:
                            under, d, at = got
            # Off to the side the plastic says less about this place: the wall
            # may be higher or lower there by its own slope.
            loose = slope * max(0.0, d - half)
            z = max(min(z, under + g_max + loose), under + g_min - loose,
                    surface_z)
        # Whatever else is there: another strand, an older turn, a crossing.
        lift = 0.0
        for u, zc, d, k in laid.under(i, min(z, zs[i - 1]) - g_min):
            # Beside the nozzle and part of the same turn: level is enough.
            g = g_min if k <= i - ppt // 2 else 0.0
            if u == 1.0:
                if zc + g - max(0.0, d - half) > z:
                    z = zc + g - max(0.0, d - half)
                    if under is not None and d <= half and zc > under:
                        under = zc
            elif u > 0.0:
                lift = max(lift, zc + g - max(0.0, d - half)
                           - (zs[i - 1] + (z - zs[i - 1]) * u))
        if lift > 0.0:
            zs[i - 1] += lift
            z += lift
            if gaps[i - 1] is not None:
                gaps[i - 1] += lift
            _no_cliff(xs, ys, zs, gaps, i - 1, zs[i - 1], slope, i - lag + 1)
        zs[i] = z = _no_cliff(xs, ys, zs, gaps, i, z, slope, i - lag + 1)
        if under is not None:
            gaps[i] = z - under
    return zs, gaps


def raise_off_plastic(xs: list[float], ys: list[float], floored: list[float],
                      ppt: int, layer_height: float, line_width: float,
                      closing: list[float] | None = None,
                      most: float = 0.0,
                      ) -> tuple[list[float], list[float | None]] | None:
    """The small repair: lift only the points that sink into a strand, and
    leave the rest of the wall alone. None when some point would have to rise
    by more than ``most`` mm - then the turns above ride up on it, and laying
    the whole wall out by rest_on_plastic() is the smaller change."""
    n = len(floored)
    lag = max(4, ppt // 4)
    half = line_width / 2.0
    least = (1.0 - _MAX_AMP_STEP) * layer_height
    zs = floored[:]
    gaps: list[float | None] = [None] * n
    laid = _LaidPlastic(xs, ys, zs, line_width)
    low = _lowest_from(floored)
    slope = _steepest(xs, ys, floored)
    for i in range(lag + 1, n):
        k = i - lag
        if max(zs[k], zs[k - 1]) + least > low[i]:
            laid.lay(k, low[i] - least, n)
        g_min = least
        if closing is not None and i >= ppt:
            g_min = min(g_min, max(closing[i] - closing[i - ppt], 0.0))
        z, under, lift = zs[i], None, 0.0
        if i >= ppt:
            under = zs[i - ppt]
            z = max(z, under + g_min)
        for u, zc, d, k in laid.under(i, min(z, zs[i - 1]) - g_min):
            g = g_min if k <= i - ppt // 2 else 0.0
            if u == 1.0:
                if zc + g - max(0.0, d - half) > z + _FLOOR_TOL:
                    z = zc + g - max(0.0, d - half)
                    if under is not None and d <= half:
                        under = zc
            elif u > 0.0:
                lift = max(lift, zc + g - max(0.0, d - half)
                           - (zs[i - 1] + (z - zs[i - 1]) * u))
        if lift > _FLOOR_TOL:
            zs[i - 1] += lift
            z += lift
            if gaps[i - 1] is not None:
                gaps[i - 1] += lift
            _no_cliff(xs, ys, zs, gaps, i - 1, zs[i - 1], slope, i - lag + 1)
        zs[i] = z = _no_cliff(xs, ys, zs, gaps, i, z, slope, i - lag + 1)
        if z - floored[i] > most or zs[i - 1] - floored[i - 1] > most:
            return None
        if under is not None:
            gaps[i] = z - under
    return zs, gaps


@dataclass
class SettledWall:
    """What settle_wall() changed."""
    zs: list[float]
    gaps: list[float | None]
    moved: int                  # points not at the height they had
    worst: float                # mm, the largest such difference
    anew: bool                  # laid out from ``raw``: floor_z() has no part


def settle_wall(xs: list[float], ys: list[float], raw: list[float],
                floored: list[float], ppt: int, layer_height: float,
                line_width: float, *, surface_z: float = 0.0,
                bed_z: float | None = None,
                closing: list[float] | None = None,
                asked: list[float] | None = None) -> SettledWall | None:
    """The second half of the floor, for a whole wall. ``floored`` are the
    heights floor_z() left, ``raw`` those before it. None: the wall never meets
    its own plastic and stays exactly as it is.
    """
    if bed_z is not None and min(floored) < bed_z - 1e-6:
        return None                 # refused by GcodeWriter, see floor_z()
    if not wall_strikes(xs, ys, floored, ppt, layer_height, line_width):
        return None
    def strikes(zs):
        return wall_strikes(xs, ys, zs, ppt, layer_height, line_width)

    was, anew = floored, False
    done = raise_off_plastic(xs, ys, floored, ppt, layer_height, line_width,
                             closing, layer_height)
    if done is None or strikes(done[0]):
        # Whichever stays closer to the design.
        new = rest_on_plastic(xs, ys, raw, ppt, layer_height, line_width,
                              surface_z, closing, asked)
        off = max(abs(a - b) for a, b in zip(new[0], raw))
        done = raise_off_plastic(xs, ys, floored, ppt, layer_height,
                                 line_width, closing, off)
        if done is None or strikes(done[0]):
            was, anew, done = raw, True, new
    zs, gaps = done
    moved = [abs(a - b) for a, b in zip(zs, was)]
    # A point further off than the whole height of the asked waves is no longer
    # a flattened wave, it is another object.
    swing = max(max(raw[k:k + ppt]) - min(raw[k:k + ppt])
                for k in range(0, len(raw), ppt))
    if max(moved) > swing or anew and strikes(zs):
        raise ValueError(
            "The waves of this wall run into plastic already printed, because "
            "the wall moves sideways too fast under them. Reduce twist, lean, "
            "point edits, wave height or the number of waves.")
    return SettledWall(zs, gaps, sum(d > 1e-6 for d in moved), max(moved), anew)


def apply_z_floor(pts: list[PathPoint], ppt: int, layer_height: float,
                  bed_z: float | None = None,
                  line_width: float | None = None,
                  ) -> tuple[int, SettledWall | None]:
    """Apply floor_z(), then settle_wall(), to a wall polyline whose z is
    relative to the surface it starts on, and recompute gap/tilt. Returns the
    number of points floor_z() raised (0 when settle_wall() laid the wall out
    anew) and what settle_wall() did."""
    raw = [p.z for p in pts]
    raised = 0
    for i, p in enumerate(pts):
        z = floor_z(p.z, pts[i - ppt].z if i >= ppt else None, layer_height,
                    bed_z=bed_z)
        if z != p.z:
            p.z = z
            raised += 1
    if raised:
        recompute_gap_tilt(pts, ppt)
    settled = None
    if line_width is not None:
        settled = settle_wall(
            [p.x for p in pts], [p.y for p in pts], raw, [p.z for p in pts],
            ppt, layer_height, line_width, bed_z=bed_z)
    if settled is not None:
        if settled.anew:
            raised = 0
        for p, z in zip(pts, settled.zs):
            p.z = z
        recompute_gap_tilt(pts, ppt, settled.gaps)
    return raised, settled


def spiral_path(
    spec: SpiralSpec,
    shape: Callable[[float], float] | None = None,
) -> list[PathPoint]:
    """Generate a continuous list of points for the whole print.

    The result is one unbroken polyline from base to top — exactly what a
    non-planar continuous print needs (no per-layer seams).
    """
    shape = shape or circle(spec.base_radius)
    turns = spec.height / spec.layer_height
    total_steps = max(2, int(round(turns * spec.points_per_turn)))

    ov = max(-0.4, min(0.4, spec.ovality))   # clamp elliptical exaggeration

    pts: list[PathPoint] = []
    _amps: list[float] = []          # rate-limited wave amplitude per point
    for i in range(total_steps + 1):
        s = i / total_steps              # 0..1 over the whole print
        t = s                            # height fraction
        phi = turns * 2.0 * math.pi * s  # total swept angle
        theta = phi % (2.0 * math.pi)    # angle around this loop

        # Rotate the cross-section outline with height for a twisted column.
        # The point still sits at angle ``theta`` (so each loop is complete),
        # but the lobe pattern is sampled at a height-rotated angle.
        shape_angle = theta - spec.xy_twist_turns * 2.0 * math.pi * t
        if spec.zones:
            # Zone Overrides: treat each zone's xy_twist_turns as a RATE and
            # integrate it, so the extra rotation accumulates continuously
            # instead of stepping at the zone edges (paths.py's ZoneOverride
            # docstring). Skipped entirely (no float op at all) when no zone
            # actually overrides twist -- byte-identical to the line above.
            extra = 0.0
            for z in spec.zones:
                if z.xy_twist_turns is not None:
                    extra += ((z.xy_twist_turns - spec.xy_twist_turns)
                              * zone_twist_integral(z, t))
            if extra != 0.0:
                shape_angle -= extra * 2.0 * math.pi
        r = shape(shape_angle)
        if spec.radius_envelope is not None:
            r *= spec.radius_envelope(t)
        if spec.cage is not None:
            r *= cage_scale(spec.cage, theta, t)

        # Radial surface texture: probe-safe (never moves Z). ``a`` follows the
        # twisted angular coordinate, ``b`` climbs 2*pi per band over height.
        active_zones = ([(z, zone_weight(z, t)) for z in spec.zones]
                         if spec.zones else [])
        active_zones = [(z, w) for z, w in active_zones
                         if w > 0.0 and (z.r_pattern is not None
                                         or z.r_amp is not None
                                         or z.r_twist_turns is not None)]
        if not active_zones:
            if spec.r_pattern:
                a, b, env = _r_coords(spec, theta, t, phi)
                r += spec.r_amp * env * _r_pattern_fn(spec.r_pattern)(a, b)
        else:
            # Zone Overrides: crossfade the DISPLACEMENT (not switch the
            # pattern -- a pattern name can't be interpolated) so the radius
            # never steps between two adjacent turns, which would leave a new
            # turn's bead unsupported.
            #
            # Zones MAY overlap (v2). Where two bands' weights both cover this
            # t, their raw sum can exceed 1 and an unnormalized sum of
            # displacements could exceed what any single zone's own r_amp
            # clamp ever bounded (two 4mm zones at full weight would ask for
            # ~8mm combined). Rescaling every weight by max(1, sum-of-weights)
            # caps the blend at exactly one zone's worth of displacement while
            # preserving the RELATIVE mix each zone's ramp asks for -- a
            # convex combination (weights sum to <=1) of terms each bounded by
            # r_amp can never exceed r_amp itself.
            #
            # Exact no-op when zones do not overlap: at most one trapezoid is
            # non-zero at any t (two disjoint intervals cannot both contain a
            # point), so the raw sum is already <=1, norm is exactly 1.0, and
            # `w / 1.0` is bit-identical to `w` in IEEE754 -- the reason
            # regression_ref/ref_zone_overrides.gcode never needed
            # regenerating when overlap support was added.
            a, b, env = _r_coords(spec, theta, t, phi)
            norm = 1.0
            wsum = 0.0
            for _z, w in active_zones:
                wsum += w
            if wsum > 1.0:
                norm = wsum
            base_w = 1.0
            add = 0.0
            for z, w in active_zones:
                wn = w / norm
                base_w -= wn
                name = z.r_pattern if z.r_pattern is not None else spec.r_pattern
                amp = z.r_amp if z.r_amp is not None else spec.r_amp
                if z.r_twist_turns is None or z.r_twist_turns == spec.r_twist_turns:
                    a_z = a
                else:
                    a_z, _b_z, _env_z = _r_coords(spec, theta, t, phi, z.r_twist_turns)
                if name:
                    add += amp * env * _r_pattern_fn(name)(a_z, b) * wn
            if spec.r_pattern and base_w > 0.0:
                add += spec.r_amp * env * _r_pattern_fn(spec.r_pattern)(a, b) * base_w
            r += add

        x = r * math.cos(theta)
        y = r * math.sin(theta)

        # Ovality: stretch/squash the final wall coordinates into an ellipse.
        # Applied after texture so ridges ride the elliptical wall, before the
        # spine offset so the offset stays a pure centre translation.
        if ov != 0.0:
            x *= (1.0 + ov)
            y *= (1.0 - ov)

        # Radius-based speed compensation: measured HERE, after ovality and
        # texture but BEFORE the spine offset, so it is the radius from this
        # point's own cross-section centre -- identical by construction to the
        # hypot(p.x - ox, p.y - oy) the tilt pass below uses (the spine offset
        # is a pure translation added to both terms). Off by default: no float
        # op at all runs, and speed_scale stays None.
        speed_scale = (radius_speed_scale(math.hypot(x, y), spec.base_radius)
                       if spec.radius_speed_comp else None)

        # Spine offset: translate the whole cross-section centre in XY.
        ox = oy = 0.0
        if spec.spine_offset is not None:
            ox, oy = spec.spine_offset(t)
            x += ox
            y += oy

        z = t * spec.height
        if spec.z_amp != 0.0:
            phase = spec.z_twist_turns * 2.0 * math.pi * t
            if spec.z_amp_envelope is not None:
                # Caller-supplied envelope fully controls the amplitude scale.
                ramp = spec.z_amp_envelope(t)
            elif spec.z_amp_ramp > 0.0:
                # Default: ramp amplitude in from the base so the first layers
                # stay planar (nozzle won't dip below the bed).
                ramp = min(1.0, t / spec.z_amp_ramp)
            else:
                ramp = 1.0
            amp = ramp * spec.z_amp
            # RATE LIMITER: the amplitude may only change by a fraction of the
            # layer height per turn. An abrupt amplitude step (z-amp ladder
            # bands, steep user amp curves) would otherwise let a new turn's
            # trough dive BELOW the previous turn's surface - the nozzle plows
            # into printed plastic and squeezes filament out.
            if i >= spec.points_per_turn:
                prev_amp = _amps[i - spec.points_per_turn]
                d = _MAX_AMP_STEP * spec.layer_height
                if amp > prev_amp + d:
                    amp = prev_amp + d
                elif amp < prev_amp - d:
                    amp = prev_amp - d
            _amps.append(amp)
            z += amp * math.sin(spec.z_waves * theta + phase)
        else:
            _amps.append(0.0)

        pts.append(PathPoint(x, y, z, speed_scale=speed_scale, ox=ox, oy=oy))

    # Compute the true local layer height per point: the vertical gap to the
    # point exactly one turn below. Analytically exact for this spiral (the
    # index offset is constant), and correct even under z twist/waves/ramp.
    recompute_gap_tilt(pts, spec.points_per_turn)
    return pts


def bounding_radius(pts: list[PathPoint]) -> float:
    return max((p.x * p.x + p.y * p.y) ** 0.5 for p in pts)
