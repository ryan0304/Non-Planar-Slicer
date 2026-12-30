"""Loop-fabric wall generator: knitted / chainmail vases.

The wall is NOT a solid bead — it is stacked rows of VERTICAL loop stitches,
like knitting.  Each spiral turn climbs ``row_mm`` (several millimetres), and
along the turn the strand continuously traces cursive loop-de-loops in the
wall plane: per stitch the nozzle advances along the perimeter while dipping
``up_mm`` down and back up, self-crossing so the extruded strand forms a
closed loop hanging BELOW the row line.  Because the loop height exceeds the
row pitch, every loop reaches past the row beneath and hooks around it — the
rows interlock into a fabric.

A short solid cuff (normal vase-mode turns) anchors the first row to the bed.

Stitch parametrisation (u in [0,1], one stitch spanning arc angle dtheta):

    theta(u) = theta0 + dtheta * (u - q * sin(2*pi*u))     q ~ 0.30
    z(u)     = line_z - up_mm * (1 - cos(2*pi*u)) / 2
    r(u)     = R(theta) + out_mm * (1 - cos(2*pi*u)) / 2

The sin term drives theta BACKWARD near the stitch ends (q*2*pi > 1), so the
path crosses itself at the row line — a genuine loop, not a zigzag.
"""
from __future__ import annotations

import math
from typing import Callable

from ..blobs import LoopSpec
from ..gcode import GcodeWriter
from ..paths import cage_scale
from ..profile_stack import Contour, _blend_weight, mesh_ring_radius_at

_SEGS_PER_STITCH = 12
_LOOP_Q = 0.30            # backtrack fraction: >1/(2*pi) guarantees self-crossing
_CUFF_HOOK_MM = 0.8       # how far row 0's loops dip below the cuff top edge
_MIN_ROW_MM = 0.5         # smallest row pitch this generator will build
_INTERLOCK_MM = 0.3       # loop must clear the row pitch by at least this much
# Least Z clearance a DIP-mode fabric can be built in: the row pitch cannot go
# below _MIN_ROW_MM and the loop has to reach _INTERLOCK_MM past it, while in
# dip mode the whole loop height is the nozzle's excursion below the line and
# so must fit under z_amp_max. Spike mode is exempt -- its stitch stands ABOVE
# the line, so only (loop_h - row_mm) is an excursion and it can interlock in
# any clearance at all.
_MIN_DIP_CLEARANCE_MM = _MIN_ROW_MM + _INTERLOCK_MM
# Following rows only: largest step of the row line's wave phase in one move,
# so that a straight move does not cut the corner through the row below.
_WAVE_STEP_RAD = 0.4
# How far, in loop heights, the last dip stitch of a row would run under the
# strand of the row's first one (measured on the stitch curve, see _seam_cap).
_SEAM_DIG = 0.7


def strand_height(profile) -> float:
    """Strands are round-ish beads about a nozzle diameter tall."""
    return min(max(profile.nozzle_diameter, 0.3), 0.6)


def rows_must_follow(mode: str, loop_h: float, row_mm: float,
                     wave_amp: float, strand_h: float) -> bool:
    """True when waved rows may not cross (opposite phase on alternate rows).

    A stitch reaches loop_h - row_mm into the row below; where two crossing
    rows meet crest over trough the waves add 2 * wave_amp to that, which on a
    machine with a high z_amp_max drove the nozzle 3 mm into printed fabric.
    Rows may cross only while the waves add no more than half a strand, or the
    total stays at the depth row 0 may already hook into the cuff, give or take
    half a strand. Spikes hook into nothing: a row only presses on the tips
    below it, so there the waves alone decide. That is a limit of the process,
    not of a machine; z_amp_max is applied separately and on top.
    """
    half = 0.5 * strand_h + 1e-9
    return (2.0 * wave_amp > half
            and (mode == "spike"
                 or loop_h - row_mm + 2.0 * wave_amp > _CUFF_HOOK_MM + half))


def _seam_cap(loop_h: float, dtheta: float, radius: float,
              clear: float) -> float | None:
    """Angle before the end of a dip row that its last stitch may climb to.

    A dip stitch curls back past its own start, so it hangs partly over the
    stitch before it. That one is still soft, but the last stitch of a row meets
    the row's FIRST one, a whole turn old, and would climb up through it from
    below, _SEAM_DIG of the loop height under its strand. So the last stitch
    climbs ``clear`` mm (strand and nozzle tip) before the curl instead and
    crosses it at the top. None where the dig is no deeper than row 0 hooks into
    the solid cuff, the depth every fabric allows anyway.
    """
    if _SEAM_DIG * loop_h <= _CUFF_HOOK_MM:
        return None
    # The curl's reach: where u - Q sin(2 pi u) turns round.
    u = math.acos(1.0 / (2.0 * math.pi * _LOOP_Q)) / (2.0 * math.pi)
    curl = _LOOP_Q * math.sin(2.0 * math.pi * u) - u
    # Not back beyond the bottom of the stitch, however short that is.
    return min(curl * dtheta + clear / max(radius, 1e-6), 0.5 * dtheta)


def max_moves_per_row(mode: str, stitches: int, n_waves: int,
                      follow: bool) -> int:
    """Upper bound of the moves one fabric row is written with."""
    moves = stitches * (13 if mode == "spike" else _SEGS_PER_STITCH)
    if follow:
        # Splitting adds at most one move per _WAVE_STEP_RAD of angle travelled;
        # a stitch doubles back, but over less than twice its own arc.
        moves += math.ceil(2.0 * 2.0 * math.pi * n_waves / _WAVE_STEP_RAD)
    return moves


def build_loop_fabric(
    writer: GcodeWriter,
    shape: Callable[[float], float],
    height: float,
    spec: LoopSpec,
    radius_envelope: Callable[[float], float] | None = None,
    xy_twist_turns: float = 0.0,
    cage: list | None = None,
    center: tuple[float, float] | None = None,
    first_layer_squish: float = 0.75,
    cuff_lh: float = 0.3,
    travel_z_clearance: float = 5.0,
    points_per_turn: int = 240,
    fan_speed: float | None = None,
    resume: bool = False,
    base_z: float = 0.0,
    seam_theta: float = 0.0,
    fan_already_on: bool = False,
    blend_ring: "Contour | None" = None,
    blend_height: float = 0.0,
    seam_style: str = "fillet",
    seam_coverage: float = 1.0,
) -> dict:
    """Emit a complete loop-fabric print and return a report dict.

    ``fan_speed`` (0..1), when given, overrides ``writer.fan_speed`` for the
    fan turned on after the cuff. Loop fabric has no per-point wall tilt to
    ramp against (it's stitches, not a wall), so unlike the parametric wall
    there is no min->max overhang ramp here -- just a flat commanded speed.
    None (default) falls back to ``writer.fan_speed``, byte-identical output.

    ``xy_twist_turns`` rotates the cross-section with height (full turns over
    the whole height), exactly as spiral_path() does for the parametric wall:
    only the SHAPE angle twists -- the silhouette envelope is a function of
    height alone and the cage stays anchored to the bed.

    ``resume``, ``base_z``, ``seam_theta``, ``fan_already_on`` : the same
    resume contract build_profile_spiral() already exposes (see
    trident_gcode/generators/profile_spiral.py), so a Loop Fabric wall can
    continue an already-started print (a hybrid planar base, see
    trident_gcode/hybrid.py's build_loop_hybrid_print) instead of always
    printing its own solid cuff. All four default to values that reproduce
    today's exact output byte-for-byte when unused.

    resume : bool
        False (default) reproduces today's output byte-for-byte. True skips
        ``writer.header()`` and the ENTIRE solid-cuff block (the flat first
        ring plus the ``cuff_turns`` helix) -- a planar base underneath
        already anchors the print to the bed, so the cuff's job (anchoring
        row 0) is now that base's job. The "move to fabric start" travel
        still runs unconditionally (see ``base_z``), just without the
        priming ``safe_lift()`` a fresh print needs and this one does not
        (mirrors build_profile_spiral's own resume-mode travel handling).
    base_z : float
        0.0 (default; a no-op when ``resume`` is False, since the cuff's own
        height then anchors row 0 exactly as before). The seam height
        row 0 anchors to when resuming, taking over the role the cuff's own
        top edge (``cuff_top``) used to play: ``line0`` (the first row's
        line) is computed by substituting ``base_z`` for ``cuff_top`` in the
        cuff-anchored formulas below -- same "shallow hook onto the top of
        already-solid material" relationship, just anchored to the planar
        base's top instead of the cuff's. Also the origin ``_radius()``'s
        height-fraction ``t`` measures every z against (t=0 at ``base_z``,
        not bed z=0), so the shape/envelope/cage sampling stays correct once
        the wall's own z values are seam-absolute rather than starting at 0.
    seam_theta : float
        0.0 (default; a no-op). The angular offset re-anchoring stitch 0 to
        wherever the base replay actually left the toolhead (found via
        ``_nearest_ring_index`` in hybrid.py, reused there rather than
        duplicated). Because stitches are evaluated continuously here (not
        on a discrete points-per-turn grid), this can be an arbitrary real
        angle; it is added into every place an absolute angle is computed:
        stitch start angles, every ``_radius()`` theta argument, the closing
        rim, and the initial move-to-start point.
    fan_already_on : bool
        False (default) reproduces today's output byte-for-byte: the fan-on
        trigger inside the cuff loop fires after its first full turn,
        exactly as it always has. When ``resume`` is True there IS no cuff
        loop to hang that trigger on, so nothing in this function would ever
        turn the fan on during a resumed print -- turning it on is then
        entirely the CALLER's job (see build_loop_hybrid_print, which calls
        ``writer.set_fan(...)`` itself right after the resume travel/
        unretract and passes ``fan_already_on=True`` here so this function's
        own trigger -- reachable only via the cuff loop this parameter also
        gates -- never fires a redundant second one).

    ``blend_ring``, ``blend_height``, ``seam_style``, ``seam_coverage`` :
    Phase 2's mesh-ring blend (see trident_gcode/hybrid.py's
    build_mesh_loop_hybrid_print, the ONLY caller that sets these). All four
    default to values that are a no-op -- byte-identical output -- when
    unused, exactly like the resume-plumbing kwargs above.

    blend_ring : Contour | None
        None (default; a no-op -- the shape function alone decides every
        radius, exactly as before this parameter existed). When given (a
        Contour from top_contour_from_mesh -- points_per_turn points, point
        j implicitly at angle 2*pi*j/points_per_turn, mesh.xy-midpoint
        centred -- the mesh's own seam-height outline), the base "shape"
        radius at any given theta/z is no longer ``shape(theta_after_twist)``
        alone: it is a blend between ``mesh_ring_radius_at(blend_ring,
        theta_after_twist)`` and ``shape(theta_after_twist)`` (see
        trident_gcode/profile_stack.py's mesh_ring_radius_at -- continuous
        angular interpolation, unlike blend_stack's discrete index-aligned
        rings, because Loop Fabric's stitch angles do not land on a fixed
        points_per_turn grid). ``blend_ring`` must already be in the SAME
        coordinate frame as ``theta``/``seam_theta`` here (i.e. NOT rolled
        by a seam index the way build_mesh_hybrid_print rolls its own
        mesh_ring for blend_stack's discrete convention) -- theta_after_twist
        is an absolute angle in that shared frame on both sides of the
        blend, including for the plain ``shape()`` call, so blend_ring has
        to stay in that same absolute frame too.
    blend_height : float
        0.0 (default; a no-op -- see below). With ``blend_ring`` set, the
        seam height (measured from ``base_z``) over which the blend eases
        from the mesh ring to the parametric shape. Mirrors
        ``blend_stack``'s own ``blend_height`` meaning exactly.
    seam_style : str
        "fillet" (default) or "chamfer" -- same meaning and same
        ``_blend_weight`` curve ``blend_stack`` already uses (see
        trident_gcode/profile_stack.py). A no-op whenever ``blend_ring`` is
        None.
    seam_coverage : float
        1.0 (default) -- the fraction of ``blend_height`` the blend
        actually spans (``corner_extent = blend_height * seam_coverage``,
        the same formula ``blend_stack`` uses). A no-op whenever
        ``blend_ring`` is None.

    EXPLICIT Z-CLAMP, the one place this differs structurally from
    ``blend_stack``: every existing contour stack in this codebase is
    monotonically increasing from z=0 (or from ``base_z``), so ``t`` in
    ``blend_stack`` never needs to consider z BELOW the seam -- its ring 0
    is always the mesh ring, assigned exactly, never blended below it. Loop
    Fabric's DIP stitch mode genuinely goes below the row line (and, for
    row 0, below ``base_z`` itself -- see ``line0``'s own "dips below the
    cuff/base top" formula). For any ``z <= base_z`` the blend weight here
    clamps to EXACTLY 0 (pure ``blend_ring``, never extrapolated toward the
    parametric shape) rather than merely clamped-toward-zero by the normal
    min/max on the fraction -- so a dipping stitch that reaches below the
    seam can never blend past the mesh ring's own actual outline.
    """
    profile = writer.profile
    cx, cy = center if center is not None else profile.bed_center

    # Strand extrusion: fabric strands are round-ish beads about a nozzle
    # diameter tall — decoupled from the row pitch (which is several mm).
    strand_h = strand_height(profile)
    writer.layer_height = strand_h

    for name in ("row_mm", "up_mm", "wave_amp"):
        if not math.isfinite(getattr(spec, name)):
            raise ValueError(f"loop {name} must be a finite number")
    stitches = max(4, spec.loops_per_turn)
    row_mm = max(_MIN_ROW_MM, spec.row_mm)
    mode = spec.stitch_mode if spec.stitch_mode in ("dip", "spike") else "dip"
    loop_h = max(row_mm + _INTERLOCK_MM, spec.up_mm)  # exceed pitch to interlock
    wave_amp = max(0.0, spec.wave_amp)
    # Machine Z-excursion ceiling: the nozzle may only sit z_amp_max below
    # nearby printed material, or the toolhead (trailing probe, duct, heater
    # block) strikes the fabric. Applies on EVERY printer, probe or not.
    z_cap = getattr(profile, "z_amp_max", 0.95)
    # Refuse rather than emit a fabric that cannot hold together. Below this
    # clearance the dip-mode clamp further down drives loop_h under row_mm --
    # the loop ends up SHORTER than the row pitch, so it never reaches the row
    # beneath and the rows come out as separate, unconnected rings. The file
    # looks fine and the part falls apart. No shipped profile is anywhere near
    # this (the Trident's 0.95 is the tightest), but an imported custom printer
    # can declare any clearance it likes.
    if mode == "dip" and z_cap < _MIN_DIP_CLEARANCE_MM:
        raise ValueError(
            f"{getattr(profile, 'name', 'This printer')} allows only "
            f"{z_cap:.2f}mm of Z clearance, and a dipped loop fabric needs at "
            f"least {_MIN_DIP_CLEARANCE_MM:.2f}mm ({_MIN_ROW_MM:.2f}mm row "
            f"pitch plus {_INTERLOCK_MM:.2f}mm of interlock) or the loops "
            f"cannot reach the row below and the rows never join. Use the "
            f"spike stitch, which stands above the row line instead.")
    z_clamped = False
    if mode == "spike":
        # Spikes rise ABOVE the line: the probe exposure is only the NEXT
        # row's pass below the standing tips = (loop_h - row_mm). Probed
        # machines can therefore keep full open rows in this mode.
        if (loop_h - row_mm) > z_cap:
            loop_h = row_mm + z_cap
            z_clamped = True
        if wave_amp > 0.0 and (loop_h - row_mm) + 2.0 * wave_amp > z_cap:
            wave_amp = max(0.0, (z_cap - (loop_h - row_mm)) / 2.0)
            z_clamped = True
    else:
        # Dip mode: the nozzle descends the full loop height below the line.
        if loop_h > z_cap:
            loop_h = z_cap
            # Pull the pitch down with it so the loop still clears the row
            # beneath by _INTERLOCK_MM. The guard above guarantees z_cap is
            # large enough for this to land at or above _MIN_ROW_MM, so the
            # result can no longer invert (loop shorter than the pitch).
            row_mm = min(row_mm, max(loop_h - _INTERLOCK_MM, _MIN_ROW_MM))
            z_clamped = True
        if wave_amp > 0.0 and loop_h + 2.0 * wave_amp > z_cap:
            wave_amp = max(0.0, (z_cap - loop_h) / 2.0)
            z_clamped = True
    n_waves = max(1, spec.waves)
    cuff_turns = max(1, spec.cuff_turns)
    follow = rows_must_follow(mode, loop_h, row_mm, wave_amp, strand_h)
    stagger = spec.align != "column"

    intensity = 1.0 if seam_style == "fillet" else 0.0
    corner_extent = blend_height * seam_coverage

    def _radius(theta: float, z: float) -> float:
        # Height fraction measured against base_z, not bed z=0 -- a no-op
        # when base_z=0.0 (resume=False's default), but once a resumed
        # wall's z values are seam-absolute (base_z > 0), z alone would
        # evaluate radius_envelope/cage/mesh-blend far outside [0,1].
        t = min(1.0, max(0.0, (z - base_z) / max(height, 1e-6)))
        # twist the SHAPE angle only (paths.py:219)
        theta_after_twist = theta - xy_twist_turns * 2.0 * math.pi * t
        if blend_ring is None:
            r = shape(theta_after_twist)
        else:
            # Phase 2: blend the mesh ring's own outline in at the seam,
            # easing into the parametric shape over
            # corner_extent = blend_height * seam_coverage -- the SAME
            # formula (and the same shared _blend_weight curve) blend_stack
            # uses for the parametric hybrid wall (profile_stack.py),
            # reused here rather than reimplemented.
            #
            # EXPLICIT Z-CLAMP (see this function's own blend_ring
            # docstring): unlike blend_stack, which never samples below its
            # ring 0, Loop Fabric's DIP stitch mode can send z BELOW
            # base_z. For any z <= base_z the blend weight clamps to
            # EXACTLY 0 -- pure blend_ring, never extrapolated toward the
            # parametric shape -- rather than merely clamped-toward-zero by
            # the ordinary min/max below, so a dipping stitch below the
            # seam never blends past the mesh ring's own actual outline.
            if z <= base_z:
                t_blend = 0.0
            elif corner_extent <= 0.0:
                t_blend = 1.0
            else:
                t_blend = min(1.0, max(0.0, (z - base_z) / corner_extent))
            w = _blend_weight(t_blend, intensity)
            mesh_r = mesh_ring_radius_at(blend_ring, theta_after_twist)
            para_r = shape(theta_after_twist)
            r = mesh_r + (para_r - mesh_r) * w
        if radius_envelope is not None:
            r *= radius_envelope(t)
        if cage is not None:
            r *= cage_scale(cage, theta, t)   # asymmetric local deformation
        return r

    # ---- vertical layout -----------------------------------------------------
    z0 = first_layer_squish * cuff_lh
    # cuff_top is the Z row 0 anchors to. When NOT resuming this is the top
    # of the solid cuff this function is about to print (unchanged from
    # before base_z existed). When resuming there IS no cuff -- base_z (the
    # planar base's own top, supplied by the caller) takes over that role
    # instead, literally substituted in below: a no-op at base_z=0.0 since
    # that is only ever paired with resume=False.
    cuff_top = base_z if resume else (z0 + cuff_turns * cuff_lh)
    # Row 0 hooks into the cuff, but never below the first layer's own height:
    # over a low cuff the stitches would be pressed into the plate. A planar
    # base is solid down there, so only a very thin one limits the hook.
    lowest = max(0.25 * strand_h, 0.5 * z0) if resume else z0
    cuff_hook = max(0.0, min(_CUFF_HOOK_MM, 0.4 * loop_h, cuff_top - lowest))
    # Available vertical span for rows: the wall's own top (base_z + height,
    # ABSOLUTE) minus line0 -- not bare `height`, which is only the WALL's
    # local span once base_z is nonzero and would otherwise make n_rows
    # collapse toward 1 the moment a resumed wall sits high above the bed.
    # A no-op reduction to (height - line0) when base_z=0.0.
    wall_top = base_z + height
    if mode == "spike":
        # Row 0's line sits right on the cuff; its spikes stand up from it.
        line0 = cuff_top + strand_h + wave_amp
        n_rows = max(1, int((wall_top - line0) / row_mm) + 1)
        # Highest point: last row's spike tips or the closing rim, whichever
        # reaches further (rows are planar rings; rim = row_mm + 2 strands).
        top_z = (line0 + (n_rows - 1) * row_mm
                 + max(loop_h, row_mm + 2.0 * strand_h) + wave_amp)
    else:
        # Row 0's line sits so its loops dip cuff_hook below the cuff top.
        line0 = cuff_top + loop_h - cuff_hook + wave_amp
        n_rows = max(1, int((wall_top - line0) / row_mm) + 1)
        top_z = (line0 + (n_rows - 1) * row_mm
                 + 3.0 * strand_h + wave_amp)

    # Row line per row: centre height and wave amplitude. Crossing rows all have
    # the full amplitude, opposite phase on alternate rows.
    if follow:
        # Neighbouring rows wave in phase, so the wave adds nothing to how deep
        # a stitch reaches. It grows a little per row from the flat cuff up, the
        # row rising by the same amount: a trough then is no deeper than without
        # a wave, and a crest still reaches the row below (half the interlock).
        # On a slope the nozzle's own width reaches into the row below, so the
        # line may rise at most half a strand over one nozzle width.
        r_min = min(_radius(2.0 * math.pi * k / 240, base_z + height * j / 16.0)
                    for k in range(240) for j in range(17))
        slope = 0.5 * strand_h / max(profile.nozzle_diameter, strand_h)
        full = min(wave_amp, slope * max(r_min, 0.0) / n_waves)
        first = 0.0 if mode == "spike" else 0.25 * cuff_hook
        grow = 0.25 * (loop_h - row_mm)
        flat0 = line0 - wave_amp
        row_c, row_a = [], []
        while True:
            a = min(full, first + len(row_c) * grow)
            c = flat0 + len(row_c) * row_mm + a
            if row_c and c > wall_top:
                break
            row_c.append(c)
            row_a.append(a)
        n_rows = len(row_c)
        wave_amp = row_a[-1]
        top_z = row_c[-1] + wave_amp + (
            max(loop_h, row_mm + 2.0 * strand_h) if mode == "spike"
            else 3.0 * strand_h)
    else:
        row_c = [line0 + r * row_mm for r in range(n_rows)]
        row_a = [wave_amp] * n_rows

    # ---- safety ----------------------------------------------------------------
    max_r = 0.0
    # A twisted cross-section sweeps across a BED-anchored cage, so the widest
    # footprint can land at a height the three-sample scan never looks at (the
    # untwisted case cannot: shape() alone is rotationally periodic and the
    # envelope depends on height only). Sample densely only in that case, so an
    # untwisted design runs identical code and can never newly refuse.
    # Sampled over [base_z, base_z + height] -- the wall's own ABSOLUTE span
    # -- not [0, height]: a no-op shift at base_z=0.0, but once a resumed
    # wall's z values are seam-absolute this must scan where the wall
    # actually sits, matching _radius()'s own base_z-relative t formula.
    if xy_twist_turns != 0.0 and cage is not None:
        z_levels = tuple(base_z + height * k / 8.0 for k in range(9))
    else:
        z_levels = (base_z, base_z + height * 0.5, base_z + height)
    for k in range(points_per_turn):
        th = 2.0 * math.pi * k / points_per_turn
        for zz in z_levels:
            max_r = max(max_r, _radius(th, zz))
    fit_r = max_r + spec.out_mm
    if (cx - fit_r < profile.print_min_x or cx + fit_r > profile.print_max_x
            or cy - fit_r < profile.print_min_y or cy + fit_r > profile.print_max_y):
        raise ValueError(
            f"Fabric footprint radius {fit_r:.1f} at center ({cx:.0f},{cy:.0f}) "
            f"falls outside the safe print area. Shrink the radius.")
    if top_z > profile.z_max:
        raise ValueError(
            f"Print top Z {top_z:.1f} exceeds Z max {profile.z_max}. "
            f"Reduce height.")

    # ---- emit -------------------------------------------------------------------
    if not resume:
        writer.header()
    if z_clamped:
        # "probe keep-out" is only true on a machine that HAS a trailing
        # probe (Trident); a probe-less machine (e.g. Bambu P1S, has_probe=
        # False) is still clamped by z_amp_max, just for a different reason
        # -- calling it "probe keep-out" there would be a false claim about
        # hardware that isn't present.
        reason = "probe keep-out" if getattr(profile, "has_probe", True) else "z-amp ceiling"
        writer.comment(
            f"NOTE: loop height clamped to {loop_h:.2f}mm / row to {row_mm:.2f}mm "
            f"({profile.name} z_amp_max={z_cap}mm - {reason})")
    r0 = _radius(seam_theta, 0.0)
    sx = cx + r0 * math.cos(seam_theta)
    sy = cy + r0 * math.sin(seam_theta)
    writer.comment("move to fabric start")
    # start_z: the bottom of the cuff (z0) when this function is about to
    # print one, or straight to the row loop's own entry point (cuff_top,
    # which equals base_z when resuming -- see the vertical-layout section
    # above) when resume=True skips the cuff entirely. The travel calls
    # themselves stay unconditional either way (they already move generically
    # from wherever the toolhead is) -- only the priming safe_lift() is
    # skipped when resuming, mirroring build_profile_spiral's own resume-mode
    # travel handling (trident_gcode/generators/profile_spiral.py).
    start_z = cuff_top if resume else z0
    if not resume:
        writer.safe_lift(start_z + travel_z_clearance)
    writer.travel(sx, sy, start_z + travel_z_clearance)
    writer.travel(sx, sy, start_z)
    writer.unretract()

    cuff_pts = 0
    if not resume:
        # Solid cuff: one completely FLAT priming ring squished onto the
        # plate (the whole first layer sits level at z0 for maximum grip),
        # then a vase-mode helix climbs to the cuff top. A planar base
        # already anchors the print to the bed, so this whole block -- and
        # the fan-on trigger inside it -- is skipped when resuming; turning
        # the fan on for a resumed print is the CALLER's job (see
        # fan_already_on's own docstring above).
        writer.comment(f"anchor cuff (flat first ring + {cuff_turns} turns)")
        cuff_pts = (cuff_turns + 1) * points_per_turn
        for i in range(1, cuff_pts + 1):
            s = i / points_per_turn            # turns completed
            th = 2.0 * math.pi * (i % points_per_turn) / points_per_turn
            z = z0 + max(0.0, s - 1.0) * cuff_lh   # turn 0 flat, then helix
            r = _radius(th, z)
            speed = writer.first_layer_speed if s <= 1.0 else writer.print_speed
            writer.extrude_to(cx + r * math.cos(th), cy + r * math.sin(th), z,
                              speed=speed, layer_height_override=cuff_lh)
            if i == points_per_turn and not fan_already_on:
                writer.set_fan(fan_speed if fan_speed is not None else writer.fan_speed)

    # Fabric rows: continuous helix of stitches.
    writer.comment(f"loop fabric ({n_rows} rows x {stitches} stitches, "
                   f"{mode} stitch)")
    dtheta = 2.0 * math.pi / stitches
    two_pi = 2.0 * math.pi

    def _line_z(row: int, k: int, u: float, th: float) -> float:
        # PLANAR rows (level rings, not a helix): the bottom row hugs the
        # cuff all the way around and the top row ends level. The nozzle
        # climbs row_mm in a short seam strand between rows (the first
        # extrusion of each row connects from the previous row's end).
        lz = row_c[row]
        if wave_amp > 0.0:
            # Alternate rows wave in opposite phase so crossing wavy rows
            # meet at the nodes (zigzag weave) -- unless that would drive the
            # nozzle into the row below, see rows_must_follow().
            lz += row_a[row] * math.sin(
                n_waves * th + (0.0 if follow else math.pi * (row % 2)))
        return lz

    # Following rows: (angle, row, height over the row line, radius offset) of
    # the last point, to split the next move so it follows the wave.
    at = [None]

    def _follow(row: int, th: float, rel: float, r_extra: float,
                flow: float | None, **kw) -> None:
        if at[0] is not None:
            th0, row0, rel0, extra0 = at[0]
            if row != row0:
                th0 -= two_pi        # the row before ended one turn on
            steps = math.ceil(n_waves * abs(th - th0) / _WAVE_STEP_RAD)
            for i in range(1, steps):
                f = i / steps
                t = th0 + (th - th0) * f
                z0_ = _line_z(row0, 0, 0.0, t)
                lz = z0_ + (_line_z(row, 0, 0.0, t) - z0_) * f
                _emit(t, lz, lz + rel0 + (rel - rel0) * f,
                      extra0 + (r_extra - extra0) * f, flow, **kw)
        lz = _line_z(row, 0, 0.0, th)
        _emit(th, lz, lz + rel, r_extra, flow, **kw)
        at[0] = (th, row, rel, r_extra)

    def _emit(th: float, line_z: float, z: float, r_extra: float,
              flow: float | None = None, **kw) -> None:
        r = _radius(th, line_z) + r_extra
        writer.extrude_to(cx + r * math.cos(th), cy + r * math.sin(th), z,
                          speed=spec.speed_mm_s,
                          flow_override=spec.flow if flow is None else flow, **kw)

    for row in range(n_rows):
        phase = 0.5 * dtheta if (stagger and row % 2 == 1) else 0.0
        for k in range(stitches):
            # Renamed from "theta0" -- the new seam_theta parameter would
            # otherwise collide with this per-stitch local of the same name.
            stitch_theta0 = k * dtheta + phase + seam_theta
            if mode == "spike":
                # Rounded arch stitch: a cubic bezier that pulls up
                # diagonally HIGHER than the target, curves over the crown,
                # travels to directly above the drop point, then pushes
                # straight DOWN onto the row line to stick the landing —
                # straight legs cannot form real rounded loops on the bed.
                # Sampled in (u, z) space: u = fraction of the stitch arc,
                # z = height above the local row line.
                H = loop_h
                lean = min(max(spec.lean_deg, 0.0), 45.0)
                r_here = _radius(stitch_theta0, row_c[row])
                stitch_len = max(dtheta * r_here, 1e-6)
                # Forward advance of the rise (leaning arch toward the print
                # direction so the strand is partially self-supporting).
                u_lean = math.tan(math.radians(lean)) * 1.45 * H / stitch_len
                u_lean = min(max(u_lean, 0.08), 0.45)
                land_u = min(max(2.2 * u_lean + 0.15, 0.30), 0.70)
                # Control points (u, z). P0 = (0, 0) is the current position
                # (the anchor) and is NOT emitted — the nozzle is already
                # there. C2 sits directly above P3 so the ending tangent is
                # vertical: the descent "pushes down to stick" the landing.
                c1u, c1z = u_lean, 1.45 * H       # pull up diagonally, higher
                c2u, c2z = land_u, 1.05 * H       # directly above the drop
                p3u = land_u                       # landing u (z = 0)
                drop_depth = (0.18 * H if row == 0 else 0.34 * H)
                                                 # first row keeps a gentler drop;
                                                 # later rows plunge deeper after the
                                                 # crown to lock into the taller loop
                # Sample the bezier at t = j/10 for j = 1..10 (apex = j=5).
                us, zs = [], []
                for j in range(1, 11):
                    t = j / 10.0
                    mt = 1.0 - t
                    b1, b2, b3 = 3.0*mt*mt*t, 3.0*mt*t*t, t*t*t
                    us.append(b1*c1u + b2*c2u + b3*p3u)   # p0u = p... = 0
                    z_base = b1*c1z + b2*c2z            # p0z = p3z = 0
                    if j > 5:
                        z_base -= drop_depth * (j - 5) / 5.0
                    zs.append(z_base)
                # Cumulative 3D path length (chord lengths in the
                # (u*stitch_len, z) 2D plane, from the P0 anchor) so coasting
                # is measured along the real curve, not by sample index.
                cum = [0.0] * 11
                px, pz = 0.0, 0.0
                for j in range(1, 11):
                    xj, zj = us[j-1] * stitch_len, zs[j-1]
                    cum[j] = cum[j-1] + math.hypot(xj - px, zj - pz)
                    px, pz = xj, zj
                apex_len = cum[5]
                for j in range(1, 11):
                    u = us[j-1]
                    z = zs[j-1]
                    th = stitch_theta0 + dtheta * u
                    lz = _line_z(row, k, u, th)
                    # Radial lean toward the next layer's path so the next
                    # row lands square on the standing tie.
                    r_next = _radius(th, lz + row_mm)
                    r_here2 = _radius(th, lz)
                    radial_extra = ((r_next - r_here2 + spec.out_mm)
                                    * min(max(z / H, 0.0), 1.0))
                    # COASTING: on the rise, stop extruding once within
                    # coast_mm of the apex (residual pressure forms the
                    # crown); j=1 always lays material so the base sticks.
                    if j <= 5:
                        seg_flow = 0.0 if (j != 1 and
                                           apex_len - cum[j] < spec.coast_mm) \
                            else None
                    else:
                        seg_flow = None
                    if follow:
                        _follow(row, th, z, radial_extra, seg_flow)
                    else:
                        _emit(th, lz, lz + z, radial_extra, flow=seg_flow)
                    if j == 5:
                        # -- crown pause: the standing strand hardens as a
                        # tie. Optional retract kills melt pressure during
                        # the pause; re-prime before descending.
                        if spec.tip_retract_mm > 0.0:
                            writer.retract(spec.tip_retract_mm, wipe=False)
                        if spec.dwell_ms > 0:
                            writer.dwell(spec.dwell_ms)
                        if spec.tip_retract_mm > 0.0:
                            writer.unretract(spec.tip_retract_mm)
                # -- run along the row line to the next stitch
                for j in range(1, 4):
                    u = land_u + (1.0 - land_u) * j / 3.0
                    th = stitch_theta0 + dtheta * u
                    lz = _line_z(row, k, u, th)
                    if follow:
                        _follow(row, th, 0.0, 0.0, None)
                    else:
                        _emit(th, lz, lz, 0.0)
            else:
                cap = None
                if k == stitches - 1:
                    end = stitch_theta0 + dtheta
                    cap = _seam_cap(loop_h, dtheta, _radius(end, row_c[row]),
                                    writer.line_width + profile.nozzle_diameter)
                for j in range(1, _SEGS_PER_STITCH + 1):
                    u = j / _SEGS_PER_STITCH
                    bell = (1.0 - math.cos(two_pi * u)) / 2.0     # 0..1..0
                    th = stitch_theta0 + dtheta * (u - _LOOP_Q * math.sin(two_pi * u))
                    if cap is not None and 0.5 < u < 1.0:
                        th = min(th, end - cap)
                    lz = _line_z(row, k, u, th)
                    if follow:
                        _follow(row, th, -loop_h * bell, spec.out_mm * bell, None)
                    else:
                        _emit(th, lz, lz - loop_h * bell, spec.out_mm * bell)
        writer.comment(f"row {row + 1}/{n_rows}")

    # Closing rim ("bind-off"): plain rings that finish the top edge cleanly.
    # Spike mode: the first ring runs one row-pitch above the last line, so it
    # welds the standing spike tips exactly like another row would; a second
    # ring stacks on it for a solid edge. Dip mode: rings stack directly on
    # the last row line.
    last_line = row_c[-1]
    rim0 = last_line + (row_mm if mode == "spike" else strand_h)
    writer.comment("closing rim (2 turns)")
    for turn in range(2):
        rz = rim0 + turn * strand_h
        for i in range(1, points_per_turn + 1):
            th = two_pi * i / points_per_turn + seam_theta
            if follow:
                # Both rings ride the last row's wave: a level ring would cut
                # through its crests and hang over its troughs.
                if turn == 0 and i == 1:
                    # The last row ended one turn (and half a stitch) on.
                    at[0] = (at[0][0] - two_pi,) + at[0][1:]
                _follow(n_rows - 1, th, rz - last_line, 0.0, None,
                        layer_height_override=strand_h)
                if i == points_per_turn:
                    at[0] = (at[0][0] - two_pi,) + at[0][1:]
                continue
            if wave_amp > 0.0 and mode == "spike" and turn == 0:
                # First rim ring follows the last row's wave so it stays in
                # contact with the (wavy) spike tips all the way around.
                rz_i = rz + wave_amp * math.sin(
                    n_waves * th + math.pi * ((n_rows - 1) % 2))
            else:
                rz_i = rz
            r = _radius(th, rz_i)
            writer.extrude_to(cx + r * math.cos(th), cy + r * math.sin(th),
                              rz_i, speed=spec.speed_mm_s,
                              layer_height_override=strand_h,
                              flow_override=spec.flow)

    writer.retract()
    writer.footer()

    segs = 13 if mode == "spike" else _SEGS_PER_STITCH
    asked = max(0.0, spec.wave_amp)
    notes = []
    if follow:
        note = ("loop wave: the rows follow each other's wave instead of "
                "crossing it - crossing rows would push the nozzle deep into "
                "the row below at this wave height.")
        if wave_amp < asked - 0.005:
            note += (" The wave was also reduced from %.2f to %.2f mm (Z "
                     "clearance, steepness, or too few rows to build it up)."
                     % (asked, wave_amp))
        notes.append(note)
    return {
        "notes": notes,
        "points": cuff_pts + n_rows * stitches * segs + 2 * points_per_turn,
        "stitch_mode": mode,
        "fabric_rows": n_rows,
        "stitches_per_row": stitches,
        "loop_count": n_rows * stitches,
        "row_mm_effective": round(row_mm, 2),
        "loop_mm_effective": round(loop_h, 2),
        "wave_amp_effective": round(wave_amp, 2),
        "z_amp_clamped": z_clamped,
        "footprint_radius_mm": round(fit_r, 2),
        "top_z_mm": round(top_z, 2),
        "filament_mm": round(writer.total_filament_mm, 1),
        "max_z_rate_mm_s": round(writer.max_z_rate, 2),
        "layer_height_clamp_events": writer.layer_height_clamp_events,
        "bounds": writer.bounds,
    }
