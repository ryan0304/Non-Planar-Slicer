#!/usr/bin/env python3
"""Local design server for the Trident non-planar G-code generator.

Serves the project directory statically AND exposes a tiny JSON API so the
in-browser viewer can DESIGN a vase (shape/size + two editable curves over
height) and get back machine-safe G-code rendered immediately.

Pure standard library only. ASCII-only console/server strings.

Safety is not optional: every design is generated through GcodeWriter (which
clamps Z feedrate, volumetric flow, footprint, top Z) and then re-checked with
analyze_gcode before it is returned. Every Z-excursion ceiling -- wave
amplitude, loop-fabric stitch dip, loop row height -- is additionally clamped
server-side to the selected PrinterProfile's own z_amp_max (see amp_ceiling()
below), so a malicious or buggy client can never ask for more Z dip than the
chosen machine itself declares safe.

Run:

    python serve.py

then open http://localhost:8777/viewer/index.html

The server binds loopback ONLY by default. Set TRIDENT_BIND=0.0.0.0 to expose
it (a hosted deployment must); see _bind_config() for what that costs you.
PORT overrides the listen port, which is what Render and similar platforms
supply.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import socket
import sys
import tempfile
import threading
import time
from collections import OrderedDict
from urllib.parse import unquote, urlparse, parse_qs
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer, SimpleHTTPRequestHandler

from trident_gcode import PRINTER_PROFILES, TRIDENT, GcodeWriter, PrinterProfile
from trident_gcode import printer_store
from trident_gcode.printer_import import parse as parse_printer_config, PrinterImportError
from trident_gcode.printer_validate import validate_raw, validate_profile_dict
from trident_gcode.blobs import LoopSpec
from trident_gcode.paths import SpiralSpec, circle, star, superellipse, ZoneOverride
from trident_gcode.generators import build_continuous_spiral, build_profile_spiral, build_surface_spiral
from trident_gcode.generators.surface_spiral import _archimedean, surface_spiral_geometry
from trident_gcode.generators.loop_fabric import build_loop_fabric
from trident_gcode import surface as surf
from trident_gcode.analyze import SUPPORT_Z_HI_MM, analyze_gcode, format_report
from trident_gcode.mesh import load_stl, mesh_bounds, analyze_vase_compatibility
from trident_gcode.profile_stack import stack_from_mesh, stack_from_shape, contour_normals
from trident_gcode.point_edit import (MaskSpec, ProtectionSpec, FFDSpec, SmoothSpec,
                                       RadialPushSpec, MASK_CHANNEL_NAMES, FFD_MAX_MM,
                                       apply_point_edits)
from trident_gcode.paths import PathPoint
from trident_gcode.paths import _R_PATTERNS, _fade_envelope, R_PATTERN_NAMES, cage_scale
from trident_gcode.paths import zone_weight, zone_twist_integral, _r_pattern_fn, _r_coords
from trident_gcode.stl_export import contours_to_mesh, write_binary_stl
from trident_gcode.orca import orca_binary_path
from trident_gcode.orca_slice import (OrcaSliceError, _ALLOWED_BRIM_TYPES,
                                      _ALLOWED_INFILL_PATTERNS,
                                      _ALLOWED_SEAM_POSITIONS,
                                      _ALLOWED_SURFACE_PATTERNS,
                                      _ALLOWED_SUPPORT_TYPES,
                                      _ALLOWED_WALL_GENERATORS,
                                      _ALLOWED_WALL_SEQUENCES)
from trident_gcode.hybrid import (
    BaseFanCurve,
    build_hybrid_print,
    build_loop_hybrid_print,
    build_mesh_hybrid_print,
    build_mesh_loop_hybrid_print,
)

DEFAULT_PRINTER_KEY = "trident"

# Texture mode that replaces the wall emission entirely (loop fabric), rather
# than displacing the radius. Not a member of _R_PATTERNS, and it has no
# surface representation, so an STL export falls back to the smooth wall
# instead of rejecting the design. The UI already omits `pattern` for this;
# this keeps direct API callers (and saved designs that carry the name
# through) from hitting a spurious 400.
_SITE_TEXTURE_PATTERNS = frozenset({"loops"})

# A single export request must not be able to exhaust memory. The G-code path is
# bounded by the printer (profile.z_max rejects an over-tall design), but an STL
# export has no machine to bound it -- height=1e6 at a 0.3 mm layer is 3.3 M
# rings, and every ring costs points_per_turn vertices, so the build balloons
# long before anything is returned. These ceilings sit far above any real design
# (4 M vertices is a 16k-layer part at 240 points/turn).
_EXPORT_MAX_VERTICES = 4_000_000
_EXPORT_MAX_PPT = 2000


def _check_export_budget(n_layers, points_per_turn):
    """Reject an export whose vertex count would blow up, with a clear reason."""
    if points_per_turn > _EXPORT_MAX_PPT:
        raise ValueError(
            "points_per_turn %d exceeds the export limit of %d"
            % (points_per_turn, _EXPORT_MAX_PPT))
    total = n_layers * points_per_turn
    if total > _EXPORT_MAX_VERTICES:
        raise ValueError(
            "design is too large to export: %d layers x %d points = %d vertices "
            "(limit %d). Reduce height, or raise layer height."
            % (n_layers, points_per_turn, total, _EXPORT_MAX_VERTICES))


def _get_profile(body):
    """Resolve the request's printer KEY against this session's profiles.

    ``body["_session"]`` is injected by the request handler and overwritten
    unconditionally, so a client cannot pick its own session by putting the
    field in the JSON it sends.

    An unknown key is a hard error, never a fallback to DEFAULT_PRINTER_KEY.
    Custom printers now live in a session store that empties when the server
    restarts, so "key not found" is an ordinary, expected condition rather
    than a rare one -- and falling back would mean generating with the
    Trident's limits for someone who selected a 180x180 machine. That is
    exactly the "never inherit another machine's limits" rule: the
    conservative answer to an unresolvable printer is to refuse, because
    there is no such thing as a conservative default bed size.
    """
    from dataclasses import replace
    sid = body.get("_session")
    requested = body.get("printer")
    # Only absent/null mean "the default". "", 0 or false is a broken request,
    # not a request for the Trident's limits.
    key = DEFAULT_PRINTER_KEY if requested is None else requested
    profiles = printer_store.session_all_profiles(sid)
    profile = profiles.get(key) if isinstance(key, str) else None
    if profile is None:
        raise ValueError(
            "unknown printer '%s'. Custom printers are held for the browser "
            "session and are cleared when the server restarts; reload the "
            "page to restore them, or re-import the printer config."
            % key)
    nozzle = body.get("nozzle")
    if nozzle is not None and nozzle != "":     # "" is the UI's "auto"
        try:
            nd = None if isinstance(nozzle, bool) else float(nozzle)
        except (TypeError, ValueError, OverflowError):
            nd = None
        if nd is None or not (0.1 <= nd <= 1.2):
            raise ValueError("nozzle must be between 0.1 and 1.2 mm")
        profile = replace(profile, nozzle_diameter=nd)
    return profile


# The session id is opaque and carries no authority: it only selects which
# bucket of replayed custom printers this request sees. It is read from a
# header so the same helper serves GET and POST alike.
_SESSION_HEADER = "X-Trident-Session"


def _session_id(handler):
    sid = handler.headers.get(_SESSION_HEADER) or ""
    return sid if printer_store.is_valid_session(sid) else None

PORT = 8777
REPO_ROOT = os.path.dirname(os.path.abspath(__file__))


def amp_ceiling(profile) -> float:
    """Max wave amplitude (mm) for this machine.

    This is the profile's own z_amp_max -- the max Z excursion below
    already-printed material before the toolhead fouls something. It was
    previously a module constant fixed at the Trident's 0.95, which silently
    capped high-clearance machines and, worse, allowed nearly 2.5x over the
    limit on a custom printer that declared a tighter one.
    """
    return max(0.0, float(profile.z_amp_max))


def slope_ceiling(profile) -> float:
    """Max printable wave-wall slope (amp*waves/(radius*silhouette)) for this
    machine.

    This used to be QUALITY_SLOPE_LIMIT, a module constant fixed at the
    Trident's empirically measured 0.25 and applied to every printer -- the
    exact shape of the already-fixed amp_ceiling defect (a hardcoded
    AMP_MAX = 0.95 once capped a Bambu at 0.95 against its own 4.0 and
    allowed 0.95 on a printer declaring 0.40). CLAUDE.md: "No machine limit
    may be a module constant. Ceilings come from the selected
    PrinterProfile." Reads profile.quality_slope_max instead.

    Non-finite (NaN/inf) survives min()/max() clamping silently (every
    comparison against NaN is False), so it is refused outright and mapped
    to the conservative QUALITY_SLOPE_DEFAULT rather than being clamped.
    A finite value is clamped into [0.0, 10.0]; a declared 0.0 stays 0.0,
    mirroring the amp_ceiling/z_amp_max precedent where a printer declaring
    zero tolerance keeps zero -- over-warning is the safe direction here.
    """
    value = getattr(profile, "quality_slope_max", None)
    if value is None:
        return QUALITY_SLOPE_DEFAULT
    try:
        value = float(value)
    except (TypeError, ValueError):
        return QUALITY_SLOPE_DEFAULT
    if not math.isfinite(value):
        return QUALITY_SLOPE_DEFAULT
    return min(max(value, 0.0), 10.0)


def _peak_wave_slope(amp_fn, z_waves, radius_at) -> float:
    """Sample amp_fn(t) * z_waves / radius_at(t) across the design height and
    return the peak -- the empirical print-quality metric slope_ceiling()
    gates. ``radius_at(t)`` is the effective wall radius at height-fraction
    t (radius * silhouette(t) for the parametric wall; a fixed bottom_radius
    for the mesh-texture path, which has no separate silhouette function).

    Factored out of generate_design/generate_mesh_texture_design so both
    call sites (and the regression test that guards against slope_ceiling
    ever being replaced by a constant again) share one sampling loop rather
    than three copies that could quietly drift apart.
    """
    peak = 0.0
    for k in range(51):
        t = k / 50.0
        peak = max(peak, amp_fn(t) * z_waves / max(radius_at(t), 1e-6))
    return peak


def _min_wall_radius(radius_at) -> float:
    """Narrowest effective wall radius across the design height.

    The slope-implied amplitude cap must be derived from THIS, not from the
    design's nominal radius: slope is amp*waves/(radius*silhouette), so a
    waisted silhouette reads the same amplitude as a steeper wall and trips
    the check sooner. Quoting the nominal radius instead overstates the cap
    by 1/min(silhouette) -- on a design waisted to 0.5 it would tell the user
    they have twice the amplitude headroom they actually have.

    Samples the same 51 points as _peak_wave_slope so the number in the
    message is the one the check actually used.
    """
    return min(max(radius_at(k / 50.0), 1e-6) for k in range(51))


def _slope_exceeded_message(peak_slope, limit, min_radius, z_waves, amp_cap_limit) -> str:
    """Explain WHY the quality-slope check fired below the amplitude (z-amp)
    ceiling: the two gate independently (see
    PrinterProfile.quality_slope_max), and a design can be miles under
    z_amp_max while still exceeding the slope this printer can hold.

    Derives the amplitude this slope limit implies at the design's own
    narrowest wall radius / wave count (limit * min_radius / waves) so the
    number is actionable, not just descriptive. Guarded against z_waves == 0
    -- zero waves has no meaningful slope-implied amplitude cap.

    The "under the z-amp ceiling" clause is stated only when it is TRUE. The
    slope cap is not always the binding one: on a waisted silhouette the
    check can fire with a cap that sits ABOVE z_amp_max (the waist, not the
    amplitude, is what got there first), and a message asserting otherwise
    would be a false claim about which limit the user has to move.
    """
    msg = ("Peak wave slope %.2f exceeds this printer's printable ~%.2f "
           "(amp*waves/radius) - upper waves may collapse" % (peak_slope, limit))
    if z_waves > 0:
        amp_cap = limit * min_radius / z_waves
        msg += (". At its narrowest wall radius %.1f mm with %d waves that caps "
                "amplitude at %.2f mm" % (min_radius, z_waves, amp_cap))
        if amp_cap < amp_cap_limit:
            msg += ", under this printer's %.2f mm z-amp ceiling" % amp_cap_limit
    return msg + "; reduce amplitude or wave count."


# Smallest loop-fabric row / stitch height the server will accept, in mm.
# NOT a machine limit -- machine limits come from the PrinterProfile and never
# live here (see CLAUDE.md). This is the GENERATOR's own lower bound:
# build_loop_fabric() starts with ``row_mm = max(0.5, spec.row_mm)``, so
# accepting anything smaller would just be silently raised there, and the panel
# would show a row height the print does not use. Every ceiling that matters is
# still the profile's.
LOOP_MIN_MM = 0.5

# How far apart loop-fabric rows may sit, in mm, REGARDLESS of how much Z
# clearance the machine has. Not a machine limit -- machine limits come from
# the PrinterProfile and never live here -- but a process one, and it binds
# separately from z_amp_max via the min() in loop_up_ceiling().
#
# A fabric row has to land on the row beneath it. SUPPORT_Z_HI_MM is the
# analyzer's statement of how far below already-printed material may sit and
# still be something you can deposit onto; a row pitch wider than that leaves
# each stitch hanging with nothing in reach. On machines with clearance to
# spare that is exactly what happened: the shipped styles ask for 2.5-4.0mm
# rows, and on a 4.0mm-clearance profile they were used as authored, so 5-28%
# of every loop-fabric print was extrusion into air the analyzer could not
# find support for -- against 0.1% on the Trident, whose 0.95mm ceiling had
# been holding the pitch down by accident rather than by intent.
#
# The 0.8 factor is margin, and it IS a guess: the support test measures the
# MIDPOINT of each move, while the pitch is measured line-to-line, so a stitch
# sample sits partway down its own dip and needs the row below closer than the
# raw ceiling. 0.8 * 2.0 = 1.6mm puts all seven shipped styles under 1%
# unsupported where 1.8mm leaves the widest at 1.98% -- right on the 2%
# threshold. Conservative default, NOT print-tested: bridging really does
# depend on part cooling, so a machine with strong cooling could likely carry
# a wider pitch. If that is ever measured, it belongs on the PrinterProfile as
# its own field, not as a bigger number here.
LOOP_SUPPORT_REACH_MM = round(0.8 * SUPPORT_Z_HI_MM, 3)


def loop_up_ceiling(profile) -> float:
    """Max loop-fabric stitch height (mm) for this machine.

    The machine's own Z-excursion ceiling AND the process support reach,
    whichever is tighter. Both bind: z_amp_max is what the toolhead can
    physically clear (see amp_ceiling), LOOP_SUPPORT_REACH_MM is how far a
    stitch can get from the material it has to attach to.

    Deliberately NOT amp_ceiling() itself -- the wave amplitude is a different
    consumer of z_amp_max and must keep the machine's full range; only the
    fabric is bounded by reach. Leaves the Trident (0.95) and every Creality
    (1.0) exactly where they were, and brings the 4.0mm profiles down to 1.6.
    """
    return min(amp_ceiling(profile), LOOP_SUPPORT_REACH_MM)


def loop_row_ceiling(profile) -> float:
    """Max loop-fabric row height (mm) for this machine.

    Derived from loop_up_ceiling the same way the client used to derive it, so
    the two can never drift. The 0.3 subtraction is build_loop_fabric's own
    interlock margin (``loop_h = max(row_mm + 0.3, up_mm)``): keeping the row
    that far under the stitch ceiling is what stops the derived loop height
    from exceeding it and quietly undoing the cap.

    Rounded because the naive subtraction is not exact in binary floating
    point -- 0.95 - 0.3 is 0.6499999999999999, which reached the browser and
    ended up as a number input's literal `min` attribute. A clearance is a
    physical measurement; three decimals is far finer than anyone can set a
    nozzle.
    """
    return round(max(0.4, loop_up_ceiling(profile) - 0.3), 3)


# Server-side safety ceilings (mirror the UI clamps).
RADIUS_SCALE_MIN, RADIUS_SCALE_MAX = 0.2, 1.5
# Mirrors viewer/index.html's #d-starpoints / #d-stardepth min/max attributes.
# The floor matters because cos() is even, so points < 3 doesn't just look
# odd -- it's indistinguishable from a plain circle. The ceiling matters
# because the spiral is sampled at a fixed points_per_turn (240, see
# generate_design() below): above ~120 lobes the cross-section aliases into
# XY jumps of a large fraction of depth*radius at full print speed.
STAR_POINTS_MIN, STAR_POINTS_MAX = 3, 12
STAR_DEPTH_MIN, STAR_DEPTH_MAX = 0.0, 1.0

# --- UI/process ranges mirrored server-side (see _num()'s docstring) -------
# These are NOT machine limits (CLAUDE.md: no machine limit may be a module
# constant) -- they are the same UI/process ranges the browser's <input
# min/max> already enforces (viewer/index.html control ids in each comment),
# repeated here only because a raw HTTP client bypasses the browser entirely.
# The real machine ceilings (bed, z_max, max_velocity, max_z_velocity, ...)
# stay exactly where they already lived: the selected PrinterProfile and
# GcodeWriter's own bounds checks.
LAYER_HEIGHT_MIN, LAYER_HEIGHT_MAX = 0.2, 0.6           # #d-lh
MESH_LAYER_HEIGHT_MIN, MESH_LAYER_HEIGHT_MAX = 0.1, 0.6  # #mesh-lh
PRINT_SPEED_MIN, PRINT_SPEED_MAX = 20.0, 90.0           # #d-speed
LINE_WIDTH_MIN, LINE_WIDTH_MAX = 0.1, 1.2               # #d-lwoverride
BASE_LAYERS_MIN, BASE_LAYERS_MAX = 0, 3                 # #d-base
BRIM_MIN, BRIM_MAX = 0, 5                               # #d-brim
SKIRT_MIN, SKIRT_MAX = 0, 3                             # #d-skirt (already clamped)
Z_WAVES_MIN, Z_WAVES_MAX = 0, 12                        # #d-waves
Z_TWIST_MIN, Z_TWIST_MAX = 0.0, 2.0                     # #d-ztwist
XY_TWIST_MIN, XY_TWIST_MAX = -3.0, 3.0                  # #d-xytwist
PATTERN_WAVES_MIN, PATTERN_WAVES_MAX = 1, 40            # #d-pwaves
PATTERN_BANDS_MIN, PATTERN_BANDS_MAX = 0.0, 30.0        # #d-pbands
MESH_SCALE_MIN, MESH_SCALE_MAX = 0.1, 10.0              # #mesh-scale
PATTERN_TWIST_MIN, PATTERN_TWIST_MAX = -3.0, 3.0        # #d-ptwist
ZONE_TWIST_MAX = 6.0            # zone editor's twist inputs are -6..6
# Sanity floor for a requested radius/height (mm), not a machine limit. Well
# under the UI's own minimum (10), so a small CLI-style part still works.
SIZE_FLOOR_MM = 1.0
# The curve editors create at most 24 points (designer.js MAX_PTS); every
# generator sample walks the whole list.
CURVE_MAX_POINTS = 256
# Layers /api/mesh_profile will slice for a draft preview (500 mm at the
# finest 0.1 mm mesh layer height).
MESH_PROFILE_MAX_LAYERS = 5000
# How long a request waits for a job slot before 503 (only when
# TRIDENT_MAX_CONCURRENT_JOBS is set).
JOB_WAIT_S = 5.0
# Socket timeout while READING a request. Lifted once a response starts, see
# Handler.end_headers.
REQUEST_READ_TIMEOUT_S = 30.0
# points_per_turn has no dedicated UI control (240 is the fixed default the
# viewer sends); floor keeps a ring from degenerating into too few points to
# trace the silhouette, ceiling matches _EXPORT_MAX_PPT so the G-code path can
# never be looser than the STL export path already is.
POINTS_PER_TURN_MIN, POINTS_PER_TURN_MAX = 32, _EXPORT_MAX_PPT
# Fallback ONLY for a profile object that lacks quality_slope_max entirely
# (e.g. a bare object built outside PrinterProfile's dataclass default) --
# see slope_ceiling() above. Every real PrinterProfile carries its own
# quality_slope_max (0.25 for the Trident's 2026-07-05 measurement, 0.25 as
# an unmeasured conservative placeholder for everything else); this constant
# is deliberately NOT read directly by either quality check below, so it can
# never regress into the module-constant defect slope_ceiling() replaced.
QUALITY_SLOPE_DEFAULT = 0.25
DEFAULT_FILAMENT = "PLA"

# Mesh upload caps and cache.
MESH_MAX_BYTES = 50 * 1024 * 1024     # 50 MB
MESH_MAX_TRIANGLES = 500_000

# JSON request-body ceiling for /api/generate, /api/generate_stream and
# /api/export_stl -- the three POSTs that go through _read_json_body().
#
# Why a ceiling at all: the hosted deployment is a 512 MB box, and
# _read_json_body used to read Content-Length bytes with no bound, so one
# oversized POST was an out-of-memory kill for every concurrent user. Both of
# the other upload paths in this file (MESH_MAX_BYTES above,
# PRINTER_UPLOAD_MAX_BYTES below) already capped; this one was simply missed.
#
# Why 1 MB: a design body is NOT tiny. The largest legitimate blocks a client
# can send are the Point Edit mask image (up to 64x64 floats, see
# _parse_point_mask -- ~80 KB at full float precision), the FFD cage (up to
# 12x24x3, see _parse_point_ffd -- ~15 KB), up to ZONE_MAX*4 zone-override
# objects, the curve profiles, and the ~30-field planar-base block. A
# generously-serialized worst case lands around 150 KB, so 1 MB is ~7x
# headroom for a real request while still being small enough that many
# concurrent parses cannot exhaust the dyno (json.loads expands a numeric
# body by roughly an order of magnitude into Python objects, so the cap has
# to be well under the box size, not near it).
JSON_BODY_MAX_BYTES = 1024 * 1024     # 1 MB

# How much of an over-size body _read_json_body will drain (in 64 KB chunks,
# discarded as it goes -- memory stays flat) before answering 400.
#
# Draining is not politeness. A socket closed with unread data left in it is
# reset, not shut down, and on Windows that reset discards the response
# already written: the browser then sees a network error instead of the 400
# explaining what it did wrong. Verified against a live server -- an
# undrained refusal produced "HTTP 400" with an unreadable body.
#
# It is bounded because draining is itself the resource the attacker wants to
# spend: an 8 GB claim gets the connection dropped rather than eight
# gigabytes of the server's time.
JSON_BODY_DRAIN_MAX_BYTES = 8 * JSON_BODY_MAX_BYTES   # 8 MB

# Mesh cache: session id (or _MESH_NO_SESSION) -> OrderedDict of
# mesh_id -> {"tris": [...]}. See _mesh_cache_put() for the eviction rules
# and why the structure is nested rather than one flat bucket.
#
# Per-session count is what the single global MESH_CACHE_MAX used to be, so
# no individual visitor loses capacity; the two global ceilings below exist
# because a per-session cap alone lets N sessions multiply without bound.
#
# MESH_CACHE_MAX_TOTAL_TRIANGLES is the honest memory bound. A count ceiling
# alone bounds nothing useful: uploads range from a few hundred triangles to
# MESH_MAX_TRIANGLES, and a triangle is a tuple of three 3-tuples of Python
# floats -- on the order of 450-500 bytes each, so a single mesh at the
# per-mesh cap is already a couple of hundred MB. This budget is an ESTIMATE
# from that object layout, not a profiled measurement; it is deliberately
# larger than MESH_MAX_TRIANGLES so that one legal max-size upload can still
# be cached.
MESH_CACHE_MAX_PER_SESSION = 4
MESH_CACHE_MAX_TOTAL = 16
MESH_CACHE_MAX_TOTAL_TRIANGLES = 1_000_000

# Bucket key for requests that carry no (or a malformed) X-Trident-Session
# header: the local single-user CLI case and any older client. It is a
# deliberately impossible session id -- printer_store._SESSION_RE only
# accepts [a-z0-9]{8,64}, so no real client id can ever collide with it.
_MESH_NO_SESSION = "-no-session-"

_mesh_cache: "OrderedDict[str, OrderedDict[str, dict]]" = OrderedDict()
# ThreadingHTTPServer means uploads and generates run concurrently on
# different threads; every mutation of the structure above takes this.
_mesh_cache_lock = threading.RLock()


# --------------------------------------------------------------------------
# Piecewise-linear interpolator from a list of [t, value] control points.
# --------------------------------------------------------------------------
def _make_interp(points, clamp_lo, clamp_hi):
    """Return f(t) -> clamped, piecewise-linear value.

    points: list of [t, value]. Sorted by t; values clamped into range; the
    curve is held flat (clamped) beyond the first/last control point.
    """
    pts = []
    for pair in points:
        try:
            t = float(pair[0])
            v = float(pair[1])
        except (TypeError, ValueError, IndexError):
            continue
        v = min(max(v, clamp_lo), clamp_hi)
        pts.append((min(max(t, 0.0), 1.0), v))
    if not pts:
        pts = [(0.0, clamp_lo)]
    pts.sort(key=lambda p: p[0])

    def f(t):
        if t <= pts[0][0]:
            return pts[0][1]
        if t >= pts[-1][0]:
            return pts[-1][1]
        for i in range(1, len(pts)):
            t0, v0 = pts[i - 1]
            t1, v1 = pts[i]
            if t <= t1:
                if t1 - t0 < 1e-9:
                    return v1
                frac = (t - t0) / (t1 - t0)
                return v0 + frac * (v1 - v0)
        return pts[-1][1]

    return f


def _catmull_rom(p0, p1, p2, p3, frac):
    f2 = frac * frac
    f3 = f2 * frac
    return 0.5 * (
        (2 * p1)
        + (-p0 + p2) * frac
        + (2 * p0 - 5 * p1 + 4 * p2 - p3) * f2
        + (-p0 + 3 * p1 - 3 * p2 + p3) * f3
    )


def _make_smooth_interp(points, clamp_lo, clamp_hi):
    """Like _make_interp, but uses a Catmull-Rom spline through the control
    points instead of straight line segments (mirrors preview_math.js
    makeSmoothInterp so the live preview matches the generated g-code)."""
    pts = []
    for pair in points:
        try:
            t = float(pair[0])
            v = float(pair[1])
        except (TypeError, ValueError, IndexError):
            continue
        v = min(max(v, clamp_lo), clamp_hi)
        pts.append((min(max(t, 0.0), 1.0), v))
    if not pts:
        pts = [(0.0, clamp_lo)]
    pts.sort(key=lambda p: p[0])
    n = len(pts)

    def f(t):
        if t <= pts[0][0]:
            return pts[0][1]
        if t >= pts[-1][0]:
            return pts[-1][1]
        for i in range(1, n):
            t0, v0 = pts[i - 1]
            t1, v1 = pts[i]
            if t <= t1:
                frac = 1.0 if (t1 - t0) < 1e-9 else (t - t0) / (t1 - t0)
                vm1 = pts[i - 2][1] if i - 2 >= 0 else v0
                v2 = pts[i + 1][1] if i + 1 < n else v1
                v = _catmull_rom(vm1, v0, v1, v2, frac)
                return min(max(v, clamp_lo), clamp_hi)
        return pts[-1][1]

    return f


def _num(body, key, default, lo, hi, *, kind=float, reject_nonpositive=False):
    """Parse + clamp one numeric request field, the same shape _parse_star's
    two lines already used -- pulled out because those were about to stop
    being the only unclamped pair (CLAUDE.md: server clamps must be at least
    as strict as UI clamps; see viewer/index.html's <input min/max> for the
    values callers pass as lo/hi).

    Missing or explicit JSON null -> ``default`` returned as-is, unvalidated
    (every caller's default is already a safe in-range constant, so there is
    nothing to check). Present but not parseable as ``kind`` -> ValueError
    naming the field (-> HTTP 400 at the handler). Present, parses, but
    ``reject_nonpositive`` and <= 0 -> ValueError naming the field -- this
    runs BEFORE clamping, so a positive lo (e.g. layer_height's 0.2) can never
    silently turn a nonsense 0 or a negative number into an accepted value.
    Otherwise clamped into [lo, hi] (either bound may be None to skip that
    side, e.g. radius/height: positive is required but there is no UI
    ceiling -- the machine's own z_max/footprint checks are the real limit).

    Non-finite (NaN/Infinity) never reaches here: _read_json_body's
    _reject_nonfinite_tree already rejects those for the whole request body
    before any field-level parsing runs, exactly as _parse_star's docstring
    already noted for star_points/star_depth.
    """
    raw = body.get(key, default)
    if raw is None:
        return default
    try:
        value = kind(raw)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("%s must be a number" % key)
    if reject_nonpositive and value <= 0:
        raise ValueError("%s must be greater than 0" % key)
    if lo is not None:
        value = max(lo, value)
    if hi is not None:
        value = min(value, hi)
    return value


def _given(body, key, default, kind=float):
    """A number that may be left out, but not sent as null."""
    if key in body and body[key] is None:
        raise ValueError("%s must be a number" % key)
    return _num(body, key, default, None, None, kind=kind)


def _num_or_zero(body, key, kind):
    """A number where absent, null, "" and other empty values mean 0."""
    return _num({key: body.get(key) or 0}, key, 0, None, None, kind=kind)


def _pattern_name(body):
    """The texture name, or None. A list here used to be answered with
    Python's own "unhashable type" text."""
    name = body.get("pattern") or None
    if name is not None and not isinstance(name, str):
        raise ValueError("pattern must be a texture name")
    return name


def _dim(body, key, default):
    """A radius/height: positive, at least SIZE_FLOOR_MM, no upper clamp."""
    value = _num(body, key, default, None, None, reject_nonpositive=True)
    if value < SIZE_FLOOR_MM:
        raise ValueError("%s must be at least %g mm" % (key, SIZE_FLOOR_MM))
    return value


def _curve(body, key, default):
    """A curve profile from the request: a bounded list of [t, value] pairs."""
    raw = body.get(key) or default
    if not isinstance(raw, list) or not all(isinstance(p, list) for p in raw):
        raise ValueError("%s must be a list of [t, value] points" % key)
    if len(raw) > CURVE_MAX_POINTS:
        raise ValueError("%s has %d points; the limit is %d"
                         % (key, len(raw), CURVE_MAX_POINTS))
    return raw


def _parse_star(body):
    """Read + clamp star_points/star_depth from a request body.

    Mirrors viewer/index.html's #d-starpoints / #d-stardepth min/max so a
    client that skips the browser (or a loaded design JSON that skips
    bindNumber's clamp) can never hand the generator an out-of-range lobe
    count or depth. Non-finite values (NaN/Infinity) never reach here --
    _read_json_body rejects those for the whole request body before any
    field-level parsing runs, so this only needs to handle range and type.

    One helper shared by both call sites (generate_design and
    _export_contours_parametric) rather than duplicating the clamp inline:
    the two lines were already duplicated verbatim and still drifted into
    being the only unclamped pair in either function.
    """
    try:
        points = int(body.get("star_points", 5))
        depth = float(body.get("star_depth", 0.35))
    except (TypeError, ValueError):
        raise ValueError("star_points/star_depth must be numbers")
    points = max(STAR_POINTS_MIN, min(points, STAR_POINTS_MAX))
    depth = max(STAR_DEPTH_MIN, min(depth, STAR_DEPTH_MAX))
    return points, depth


def _make_shape(name, radius, star_points=5, star_depth=0.35):
    if name == "circle":
        return circle(radius)
    if name == "star":
        return star(radius, points=int(star_points), depth=float(star_depth))
    if name == "square":
        return superellipse(radius, n=4.0)
    raise ValueError("unknown shape: %s (use circle, star, or square)" % name)


def _parse_cage(raw):
    """Validate + clean an asymmetric control-cage grid from the request body.

    Expects a list of lists of numbers: N rows (height) x M cols (azimuth).
    Rules: 2 <= rows <= 9, 3 <= cols <= 16, all rows the same length; every
    value is clamped to [0.5, 1.5]; non-numeric values become 1.0. Returns None
    (symmetric, byte-identical default) when the field is missing, not a
    list-of-lists of the required shape, or every value is within 1e-6 of 1.0.
    """
    if not isinstance(raw, list):
        return None
    rows = len(raw)
    if rows < 2 or rows > 9:
        return None
    if not isinstance(raw[0], list):
        return None
    cols = len(raw[0])
    if cols < 3 or cols > 16:
        return None
    cleaned = []
    for row in raw:
        if not isinstance(row, list) or len(row) != cols:
            return None
        out = []
        for val in row:
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                v = 1.0
            else:
                v = float(val)
                if v != v:  # NaN
                    v = 1.0
            out.append(min(1.5, max(0.5, v)))
        cleaned.append(out)
    if all(abs(v - 1.0) < 1e-6 for row in cleaned for v in row):
        return None
    return cleaned


# --------------------------------------------------------------------------
# Point Edit Modifiers: parse the 5 optional purple-modifier request blocks.
# Each returns None (no-op, byte-identical output) when disabled/malformed.
# --------------------------------------------------------------------------
POINT_FFD_ROWS_MIN, POINT_FFD_ROWS_MAX = 2, 12
POINT_FFD_COLS_MIN, POINT_FFD_COLS_MAX = 3, 24


def _parse_point_mask(raw) -> MaskSpec | None:
    if not isinstance(raw, dict):
        return None
    channel = str(raw.get("channel", "none"))
    image = raw.get("image")
    cleaned_image = None
    if isinstance(image, list) and image and isinstance(image[0], list):
        rows = len(image)
        cols = len(image[0])
        if 2 <= rows <= 64 and 2 <= cols <= 64:
            cleaned_image = []
            for row in image:
                if not isinstance(row, list) or len(row) != cols:
                    cleaned_image = None
                    break
                cleaned_image.append([
                    min(1.0, max(0.0, float(v))) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0
                    for v in row
                ])
    if channel not in MASK_CHANNEL_NAMES and not cleaned_image:
        return None
    return MaskSpec(
        channel=channel if channel in MASK_CHANNEL_NAMES else "none",
        scale_u=max(0.5, min(_given(raw, "scale_u", 8.0), 40.0)),
        scale_v=max(0.5, min(_given(raw, "scale_v", 6.0), 40.0)),
        invert=bool(raw.get("invert", False)),
        image=cleaned_image,
    )


def _parse_point_protection(raw) -> ProtectionSpec | None:
    if not isinstance(raw, dict):
        return None
    pb = max(0.0, min(_given(raw, "protect_bottom", 0.0), 1.0))
    pt = max(0.0, min(_given(raw, "protect_top", 0.0), 1.0))
    if pb <= 0.0 and pt <= 0.0:
        return None
    fo = max(0.005, min(_given(raw, "falloff", 0.08), 0.5))
    return ProtectionSpec(protect_bottom=pb, protect_top=pt, falloff=fo)


def _ffd_z_limit(body):
    """The selected printer's z_amp_max, or None if no printer resolves (only
    possible on a model export, which involves no machine)."""
    try:
        return amp_ceiling(_get_profile(body))
    except (ValueError, TypeError):
        return None


def _ffd_z_was_capped(body) -> bool:
    free = _parse_point_ffd(body.get("point_ffd"))
    limit = _ffd_z_limit(body)
    return (free is not None and limit is not None
            and any(abs(c[2] * free.strength) > limit + 1e-9
                    for row in free.cage for c in row))


def _parse_point_ffd(raw, z_limit=None) -> FFDSpec | None:
    if not isinstance(raw, dict):
        return None
    cage = raw.get("cage")
    if not isinstance(cage, list):
        return None
    rows = len(cage)
    if rows < POINT_FFD_ROWS_MIN or rows > POINT_FFD_ROWS_MAX:
        return None
    if not isinstance(cage[0], list):
        return None
    cols = len(cage[0])
    if cols < POINT_FFD_COLS_MIN or cols > POINT_FFD_COLS_MAX:
        return None
    cleaned = []
    any_nonzero = False
    for row in cage:
        if not isinstance(row, list) or len(row) != cols:
            return None
        out_row = []
        for cell in row:
            if not isinstance(cell, list) or len(cell) != 3:
                out_row.append([0.0, 0.0, 0.0])
                continue
            v = []
            for comp in cell:
                f = float(comp) if isinstance(comp, (int, float)) and not isinstance(comp, bool) else 0.0
                if f != f:  # NaN
                    f = 0.0
                f = min(FFD_MAX_MM, max(-FFD_MAX_MM, f))
                if abs(f) > 1e-6:
                    any_nonzero = True
                v.append(f)
            out_row.append(v)
        cleaned.append(out_row)
    if not any_nonzero:
        return None
    strength = max(0.0, min(_given(raw, "strength", 1.0), 2.0))
    if z_limit is not None and strength > 0.0:
        # |dz * strength| may not exceed the machine's z_amp_max; dx/dy keep
        # the FFD_MAX_MM range.
        cap = z_limit / strength
        for row in cleaned:
            for v in row:
                v[2] = max(-cap, min(cap, v[2]))
    return FFDSpec(cage=cleaned, strength=strength)


def _parse_point_smooth(raw) -> SmoothSpec | None:
    if not isinstance(raw, dict):
        return None
    iterations = _num_or_zero(raw, "iterations", int)
    if iterations <= 0:
        return None
    iterations = max(1, min(iterations, 12))
    theta_amt = max(0.0, min(_given(raw, "theta_amount", 0.5), 1.0))
    t_amt = max(0.0, min(_given(raw, "t_amount", 0.5), 1.0))
    strength = max(0.0, min(_given(raw, "strength", 1.0), 2.0))
    return SmoothSpec(iterations=iterations, theta_amount=theta_amt,
                       t_amount=t_amt, strength=strength)


def _parse_point_radial_push(raw) -> RadialPushSpec | None:
    if not isinstance(raw, dict):
        return None
    amp = _num_or_zero(raw, "amp_mm", float)
    if amp == 0.0:
        return None
    amp = max(-5.0, min(amp, 5.0))
    strength = max(0.0, min(_given(raw, "strength", 1.0), 2.0))
    return RadialPushSpec(amp_mm=amp, strength=strength)


def _parse_point_edit_specs(body):
    """Parse all 5 point-edit blocks from a request body at once."""
    return (
        _parse_point_mask(body.get("point_mask")),
        _parse_point_protection(body.get("point_protection")),
        _parse_point_ffd(body.get("point_ffd"), _ffd_z_limit(body)),
        _parse_point_smooth(body.get("point_smooth")),
        _parse_point_radial_push(body.get("point_radial_push")),
    )


def _point_edit_active(body) -> bool:
    return any(x is not None for x in _parse_point_edit_specs(body))


# --------------------------------------------------------------------------
# Zone Overrides: height-band regions that generate with a different texture
# pattern/depth/twist and/or xy-twist than the rest of the print. Distinct
# from, and generated BEFORE, the Point Edit Modifier stack above -- see
# trident_gcode/paths.py's ZoneOverride docstring. Never affects loop fabric.
# Zones may overlap; spiral_path() harmonizes them via weighted
# normalization (max(1, sum-of-weights)) rather than this parser resolving
# overlap by trimming.
# --------------------------------------------------------------------------
ZONE_MAX = 8   # a compute/UI budget, not affected by overlap


def _parse_zone_overrides(raw, layer_height, height) -> tuple[list[ZoneOverride], list[str]]:
    """Parse the ``zone_overrides`` request array into validated ZoneOverride
    objects, plus a list of human-readable notes for anything dropped or
    adjusted. Returns ``([], [])`` for absent/malformed/empty input -- the
    byte-identical no-op case. Zones may overlap in the returned list; the
    generator (spiral_path()) is what harmonizes overlapping weights.

    Every numeric field is clamped or dropped here; nothing here trusts the
    client. Non-finite numbers cannot actually reach this function (the
    request body is rejected wholesale by ``_reject_nonfinite_tree`` before
    ``generate_design`` runs at all), but each field is still guarded
    individually -- the same defense-in-depth the point-edit parsers use --
    so a change to that boundary check can never quietly reopen this one.
    """
    if not isinstance(raw, list) or not raw:
        return [], []

    min_span = max(2.0 * layer_height / max(height, 1e-6), 1e-4)
    notes: list[str] = []
    zones: list[ZoneOverride] = []

    def _finite_float(v, default=None):
        if not isinstance(v, (int, float)) or isinstance(v, bool):
            return default
        f = float(v)
        return f if math.isfinite(f) else default

    for entry in raw[:ZONE_MAX * 4]:  # cap work even before the ZONE_MAX truncation note
        if not isinstance(entry, dict):
            notes.append("a zone override entry was not an object - skipped.")
            continue
        t_lo = _finite_float(entry.get("t_lo"))
        t_hi = _finite_float(entry.get("t_hi"))
        if t_lo is None or t_hi is None:
            notes.append("a zone override was missing a finite t_lo/t_hi - skipped.")
            continue
        t_lo = max(0.0, min(t_lo, 1.0))
        t_hi = max(0.0, min(t_hi, 1.0))
        if t_lo > t_hi:
            t_lo, t_hi = t_hi, t_lo
        if t_hi - t_lo < min_span:
            notes.append(
                "a zone override spanned less than two layers (%.3f-%.3f of "
                "height) - skipped." % (t_lo, t_hi))
            continue

        blend = _finite_float(entry.get("blend"), 0.02)
        blend = max(0.0, min(blend, 0.25))
        blend = min(blend, (t_hi - t_lo) / 2.0)

        r_pattern = entry.get("pattern", None)
        if r_pattern is not None:
            if not isinstance(r_pattern, str):
                r_pattern = None
                notes.append("a zone override's pattern was not a name - inheriting the global pattern.")
            elif r_pattern == "":
                pass  # explicit "no texture in this band"
            elif r_pattern in _SITE_TEXTURE_PATTERNS:
                notes.append(
                    "zone overrides cannot use '%s' (a site-based texture, not "
                    "a radial one) - inheriting the global pattern instead." % r_pattern)
                r_pattern = None
            elif r_pattern not in _R_PATTERNS:
                notes.append(
                    "a zone override named an unknown pattern '%s' - inheriting "
                    "the global pattern instead." % r_pattern)
                r_pattern = None

        r_amp = None
        if "pattern_amp" in entry:
            r_amp = _finite_float(entry.get("pattern_amp"))
            if r_amp is not None:
                r_amp = max(0.0, min(r_amp, 4.0))

        r_twist_turns = None
        if "pattern_twist" in entry:
            r_twist_turns = _finite_float(entry.get("pattern_twist"))
        xy_twist_turns = None
        if "xy_twist" in entry:
            xy_twist_turns = _finite_float(entry.get("xy_twist"))

        # Twist is bounded: a huge value winds the wall into long chords of
        # extrusion through mid-air within a single turn.
        twists = [r_twist_turns, xy_twist_turns]
        for i, v in enumerate(twists):
            if v is not None and abs(v) > ZONE_TWIST_MAX:
                twists[i] = math.copysign(ZONE_TWIST_MAX, v)
                notes.append("a zone override's twist was limited to +/-%g "
                             "turns." % ZONE_TWIST_MAX)
        r_twist_turns, xy_twist_turns = twists

        if (r_pattern is None and r_amp is None
                and r_twist_turns is None and xy_twist_turns is None):
            notes.append(
                "a zone override at %.3f-%.3f of height set no override "
                "(pattern/depth/twist all inherited) - skipped." % (t_lo, t_hi))
            continue

        zones.append(ZoneOverride(
            t_lo=t_lo, t_hi=t_hi, blend=blend,
            r_pattern=r_pattern, r_amp=r_amp, r_twist_turns=r_twist_turns,
            xy_twist_turns=xy_twist_turns,
        ))

    if len(raw) > ZONE_MAX and len(zones) >= ZONE_MAX:
        notes.append(
            "only the first %d zone overrides are used (%d were sent)."
            % (ZONE_MAX, len(raw)))
    zones = zones[:ZONE_MAX]

    # Zones MAY overlap (v2) -- trident_gcode/paths.py's spiral_path()
    # rescales overlapping weights (max(1, sum-of-weights)) so the combined
    # displacement can never exceed the deepest single zone's own r_amp, and
    # the same normalization runs in _export_contours_parametric() below and
    # in viewer/preview_math.js's mirror. This function no longer trims
    # overlap; it only sorts.
    #
    # Floating-point summation is not associative, so the order active_zones
    # is walked in spiral_path() determines the last bits of every blended
    # radius. Sorting by t_lo (Python's sort is stable, so equal t_lo keeps
    # request order) makes the generated G-code independent of the order the
    # client happened to serialize the array in -- regression_ref/
    # ref_zone_overlap.gcode depends on this ordering being deterministic.
    zones.sort(key=lambda z: z.t_lo)

    return zones, notes


def _parse_hybrid_params(body, height):
    """Parse the hybrid planar-base request fields. ``hybrid_base_height``
    of 0 (the default) means the feature is off -- matches
    base_layers/brim/skirt's existing "0 = off" numeric convention rather
    than a separate boolean flag. Returns None when off, else a dict of
    server-clamped fields ready for build_hybrid_print().

    Every numeric field is clamped here, at least as strictly as any UI
    control -- the client is never trusted. hybrid_infill_pattern is
    checked against orca_slice.py's own allow-list (imported, not
    duplicated) so the two can never drift apart.
    """
    raw_height = _num_or_zero(body, "hybrid_base_height", float)
    hybrid_base_height = max(0.0, min(raw_height, height))
    if hybrid_base_height <= 0.0:
        return None
    wall_count = max(1, min(_num_or_zero(body, "hybrid_wall_count", int) or 3, 8))
    infill_density = 0.15 if "hybrid_infill_density" not in body else max(
        0.0, min(_num_or_zero(body, "hybrid_infill_density", float), 1.0))
    infill_pattern = str(body.get("hybrid_infill_pattern") or "grid")
    if infill_pattern not in _ALLOWED_INFILL_PATTERNS:
        raise ValueError(
            "Unknown hybrid infill pattern '%s'; must be one of %s"
            % (infill_pattern, sorted(_ALLOWED_INFILL_PATTERNS)))
    return {
        "hybrid_base_height": hybrid_base_height,
        "wall_count": wall_count,
        "infill_density": infill_density,
        "infill_pattern": infill_pattern,
    }


def _parse_mesh_hybrid_params(body, height):
    """Parse the mesh-hybrid request fields. ``mesh_base_id`` absent (the
    default) means the feature is off -- there is no meaningful "0" value
    for an id string, so presence (not a numeric threshold) is the switch,
    unlike ``_parse_hybrid_params``'s ``hybrid_base_height``. Returns None
    when off, else a dict of server-clamped fields ready for
    build_mesh_hybrid_print().

    Deliberately named ``mesh_base_id``, not ``mesh_id`` -- mesh_texture
    mode's own request field -- so a request can never ambiguously mean
    both "drape a texture over this mesh" and "use this mesh as a hybrid
    planar base".

    Every numeric field is clamped here, at least as strictly as any UI
    control -- the client is never trusted. mesh_base_infill_pattern is
    checked against orca_slice.py's own allow-list (imported, not
    duplicated) so the two can never drift apart.

    Non-finite guards are NOT satisfied by clamping (CLAUDE.md): every
    comparison against NaN is False, so max(0.0, min(x, hi)) lets a NaN
    straight through instead of clamping it, and json.loads accepts the
    bare tokens NaN/Infinity from a request body. Every numeric field here
    is explicitly checked with math.isfinite and REJECTED (not clamped) if
    it fails, mirroring _parse_nozzle_temp's own guard.
    """
    mesh_base_id = body.get("mesh_base_id")
    if not mesh_base_id:
        return None

    def _finite_float(name, raw, default):
        if raw is None or raw == "":
            raw = default
        try:
            val = float(raw)
        except (TypeError, ValueError):
            raise ValueError("%s must be a finite number, got %r" % (name, raw))
        if not math.isfinite(val):
            raise ValueError(
                "%s must be a finite number, got %r -- a non-finite value "
                "passes every comparison downstream instead of tripping "
                "it, so it is rejected here rather than clamped."
                % (name, raw))
        return val

    scale = _finite_float("mesh_base_scale", body.get("mesh_base_scale"), 1.0)
    if scale <= 0.0:
        raise ValueError("mesh_base_scale must be positive, got %r" % (scale,))
    # Same [0.1, 10] ceiling as #mesh-scale (the mesh_texture path's own
    # "scale" field, and viewer/index.html's control) -- the viewer sends this
    # DOM value straight through unclamped, so nothing upstream of here bounds
    # a raw/malicious request. No UI exposes a DIFFERENT range for the hybrid
    # base's own scale, so mirroring the one that does exist is the
    # conservative choice rather than inventing a second, unreviewed ceiling.
    scale = max(0.1, min(scale, 10.0))

    blend_height = _finite_float(
        "mesh_base_blend_height", body.get("mesh_base_blend_height"), 0.0)
    if blend_height < 0.0:
        raise ValueError(
            "mesh_base_blend_height must not be negative, got %r"
            % (blend_height,))
    blend_height = min(blend_height, height)

    # Seam style + coverage: SEPARATE knobs from blend_height (how far the
    # transition spans). seam_style picks the transition CURVE -- "fillet"
    # (smooth round-over) or "chamfer" (straight beveled facet); seam_coverage
    # is what fraction of blend_height the corner actually spans, sent by the
    # client as a 0-100 percentage (matching the UI's slider), converted to
    # the 0-1 fraction blend_stack() expects. Defaults ("fillet", 100 -> 1.0)
    # reproduce today's exact smoothstep-over-the-whole-span curve, so an
    # untouched control changes nothing.
    seam_style = body.get("mesh_base_seam_style")
    if seam_style is None or seam_style == "":
        seam_style = "fillet"
    if seam_style not in ("fillet", "chamfer"):
        raise ValueError(
            "mesh_base_seam_style must be 'fillet' or 'chamfer', got %r"
            % (seam_style,))

    raw_coverage = _finite_float(
        "mesh_base_seam_coverage", body.get("mesh_base_seam_coverage"), 100.0)
    seam_coverage = max(0.0, min(raw_coverage, 100.0)) / 100.0

    raw_wall_count = _finite_float(
        "mesh_base_wall_count", body.get("mesh_base_wall_count"), 3)
    wall_count = max(1, min(int(raw_wall_count), 8))

    raw_density = _finite_float(
        "mesh_base_infill_density", body.get("mesh_base_infill_density"), 0.15)
    infill_density = max(0.0, min(raw_density, 1.0))

    infill_pattern = str(body.get("mesh_base_infill_pattern") or "grid")
    if infill_pattern not in _ALLOWED_INFILL_PATTERNS:
        raise ValueError(
            "Unknown mesh hybrid infill pattern '%s'; must be one of %s"
            % (infill_pattern, sorted(_ALLOWED_INFILL_PATTERNS)))

    # Solid skins. The top default is 3, NOT the 0 that build_process_json
    # still defaults to for the parametric path: the non-planar wall is a
    # single bead tracing one outline, so with no top shell everything inside
    # that outline is left as exposed sparse infill -- visible as "the planar
    # base is missing its top layer" on any mesh wider than the wall.
    # 8 is the same ceiling wall_count uses; more is a modelling mistake, not
    # a print setting.
    raw_top = _finite_float(
        "mesh_base_top_layers", body.get("mesh_base_top_layers"), 3)
    top_shell_layers = max(0, min(int(raw_top), 8))

    raw_bottom = _finite_float(
        "mesh_base_bottom_layers", body.get("mesh_base_bottom_layers"), 3)
    bottom_shell_layers = max(0, min(int(raw_bottom), 8))

    # --- Quality / Strength / Speed / Support / Others --------------------
    # Every one of these is OPTIONAL: absent means the key is never put in
    # `overrides` at all, and build_process_json then emits nothing for it, so
    # the inherited OrcaSlicer base profile's own value stands. An untouched
    # control therefore cannot change today's output -- which is the whole
    # reason the UI shows these as blank/"(default)" rather than pre-filled.
    #
    # Two clamping layers, deliberately, and they own different things.
    # THIS layer rejects non-finite values and obvious nonsense and applies
    # the geometry ranges (support/brim distances, layer counts, angles).
    # build_process_json owns every MACHINE ceiling -- speeds against
    # profile.max_velocity, acceleration against profile.max_accel, line
    # widths against the profile's own nozzle diameter -- because those depend
    # on the selected printer, which this function does not have. Per
    # CLAUDE.md: serve.py must be at least as strict as any UI, and
    # build_process_json must be at least as strict as any caller.
    overrides = {}

    def _opt_speed(field):
        """A speed/acceleration: positive and finite here, machine-clamped in
        build_process_json. No ceiling is applied at this layer on purpose --
        a millimetre-per-second figure typed into serve.py would be exactly
        the hardcoded machine limit CLAUDE.md forbids."""
        raw = body.get(field)
        if raw is None or raw == "":
            return None
        val = _finite_float(field, raw, None)
        if val <= 0.0:
            raise ValueError("%s must be positive, got %r" % (field, val))
        return val

    def _opt_num(field, lo, hi):
        """A slicer-geometry number (a support gap, a bridge angle). Unlike a
        speed these are NOT machine limits, so a fixed sanity range belongs
        here rather than on the printer profile."""
        raw = body.get(field)
        if raw is None or raw == "":
            return None
        val = _finite_float(field, raw, None)
        return max(lo, min(val, hi))

    def _opt_int(field, lo, hi):
        val = _opt_num(field, lo, hi)
        return None if val is None else int(val)

    def _opt_enum(field, allowed, label):
        raw = body.get(field)
        if raw is None or raw == "":
            return None
        val = str(raw)
        if val not in allowed:
            raise ValueError(
                "Unknown mesh hybrid %s '%s'; must be one of %s"
                % (label, val, sorted(allowed)))
        return val

    def _opt_mm_or_pct(field, lo, hi):
        """A value that is either a plain millimetre number or that number
        followed by '%' (Orca's own avoid_crossing_perimeters_max_detour
        convention). The numeric part goes through the same non-finite
        rejection _finite_float already gives every other boundary here; a
        '%' suffix is preserved on the way back out. Unlike _opt_num, this
        cannot use _finite_float's own type coercion directly (the raw value
        may carry a trailing '%'), so the suffix is stripped first."""
        raw = body.get(field)
        if raw is None or raw == "":
            return None
        s = str(raw).strip()
        pct = s.endswith('%')
        num_part = s[:-1].strip() if pct else s
        val = _finite_float(field, num_part, None)
        val = max(lo, min(val, hi))
        return "%g%%" % val if pct else "%g" % val

    def _put(key, val):
        if val is not None:
            overrides[key] = val

    # Speeds. build_process_json clamps each to profile.max_velocity.
    for field, key in (
        ("mesh_base_outer_wall_speed", "outer_wall_speed"),
        ("mesh_base_inner_wall_speed", "inner_wall_speed"),
        ("mesh_base_infill_speed", "infill_speed"),
        ("mesh_base_travel_speed", "travel_speed"),
        ("mesh_base_first_layer_speed", "initial_layer_speed"),
        ("mesh_base_first_layer_infill_speed", "initial_layer_infill_speed"),
        ("mesh_base_solid_infill_speed", "internal_solid_infill_speed"),
        ("mesh_base_top_surface_speed", "top_surface_speed"),
        ("mesh_base_overhang_speed", "overhang_speed"),
        ("mesh_base_acceleration", "acceleration"),
    ):
        _put(key, _opt_speed(field))

    # Quality: per-feature line widths, in mm. The real ceiling is a multiple
    # of the selected profile's nozzle diameter and lives in
    # build_process_json; the wide range here only keeps a nonsense value from
    # travelling any further, and rejects non-finite outright.
    for field, key in (
        ("mesh_base_lw_outer", "outer_wall_line_width"),
        ("mesh_base_lw_inner", "inner_wall_line_width"),
        ("mesh_base_lw_top", "top_surface_line_width"),
        ("mesh_base_lw_infill", "sparse_infill_line_width"),
        ("mesh_base_lw_solid", "internal_solid_infill_line_width"),
    ):
        _put(key, _opt_num(field, 0.05, 10.0))

    _put("seam_position", _opt_enum(
        "mesh_base_seam_position", _ALLOWED_SEAM_POSITIONS, "seam position"))
    _put("wall_sequence", _opt_enum(
        "mesh_base_wall_sequence", _ALLOWED_WALL_SEQUENCES, "wall order"))
    _put("wall_generator", _opt_enum(
        "mesh_base_wall_generator", _ALLOWED_WALL_GENERATORS, "wall generator"))

    # Avoid crossing walls: a checkbox that defaults OFF, same "absence is a
    # real value, not unset" contract as enable_support below -- routes a
    # travel move around already-printed walls instead of straight over them.
    # Max detour length is a normal optional override (mm, or mm followed by
    # '%'), emitted whether or not the checkbox is currently on -- Orca
    # ignoring a setting it is not using is harmless, same reasoning as the
    # Support fields below.
    if body.get("mesh_base_avoid_crossing_walls"):
        overrides["avoid_crossing_perimeters"] = True
    _put("avoid_crossing_perimeters_max_detour",
         _opt_mm_or_pct("mesh_base_avoid_crossing_detour", 0.0, 1000.0))

    # Strength.
    _put("top_surface_pattern", _opt_enum(
        "mesh_base_top_pattern", _ALLOWED_SURFACE_PATTERNS, "top surface pattern"))
    _put("bottom_surface_pattern", _opt_enum(
        "mesh_base_bottom_pattern", _ALLOWED_SURFACE_PATTERNS, "bottom surface pattern"))
    # 0 is meaningful here: OrcaSlicer reads bridge_angle 0 as "choose the
    # bridge direction automatically", so it is a real value, not "unset".
    # Absence (a blank field) is what means unset.
    _put("bridge_angle", _opt_num("mesh_base_bridge_angle", 0.0, 360.0))

    # Adhesion / Others.
    brim_type = body.get("mesh_base_brim_type")
    if brim_type:
        brim_type = str(brim_type)
        if brim_type not in _ALLOWED_BRIM_TYPES:
            raise ValueError(
                "Unknown mesh hybrid brim type '%s'; must be one of %s"
                % (brim_type, sorted(_ALLOWED_BRIM_TYPES)))
        overrides["brim_type"] = brim_type

    raw_brim_w = body.get("mesh_base_brim_width")
    if raw_brim_w is not None and raw_brim_w != "":
        bw = _finite_float("mesh_base_brim_width", raw_brim_w, 0.0)
        overrides["brim_width"] = max(0.0, min(bw, 100.0))

    _put("brim_object_gap", _opt_num("mesh_base_brim_gap", 0.0, 5.0))
    _put("skirt_loops", _opt_int("mesh_base_skirt_loops", 0, 10))

    # Support. enable_support is the one field here whose absence is a real
    # value rather than "unset": it is a checkbox that defaults OFF, so a
    # falsy/absent field means off, matching build_process_json's own default.
    # Everything else in this group is a normal optional override, emitted
    # whether or not support is currently on -- Orca ignoring a setting it is
    # not using is harmless, and dropping them would make a saved design's
    # support numbers vanish the moment the box was unticked.
    if body.get("mesh_base_enable_support"):
        overrides["enable_support"] = True
    raw_angle = body.get("mesh_base_support_threshold")
    if raw_angle is not None and raw_angle != "":
        ang = _finite_float("mesh_base_support_threshold", raw_angle, 30)
        overrides["support_threshold_angle"] = max(0, min(int(ang), 90))

    _put("support_type", _opt_enum(
        "mesh_base_support_type", _ALLOWED_SUPPORT_TYPES, "support type"))
    _put("support_top_z_distance", _opt_num("mesh_base_support_top_z", 0.0, 5.0))
    _put("support_bottom_z_distance", _opt_num("mesh_base_support_bottom_z", 0.0, 5.0))
    _put("support_interface_top_layers",
         _opt_int("mesh_base_support_interface_layers", 0, 10))
    _put("support_interface_spacing",
         _opt_num("mesh_base_support_interface_spacing", 0.0, 10.0))
    _put("support_object_xy_distance", _opt_num("mesh_base_support_xy", 0.0, 10.0))
    _put("support_object_first_layer_gap",
         _opt_num("mesh_base_support_first_layer_gap", 0.0, 5.0))

    return {
        "mesh_base_id": mesh_base_id,
        "scale": scale,
        "blend_height": blend_height,
        "seam_style": seam_style,
        "seam_coverage": seam_coverage,
        "wall_count": wall_count,
        "infill_density": infill_density,
        "infill_pattern": infill_pattern,
        "top_shell_layers": top_shell_layers,
        "bottom_shell_layers": bottom_shell_layers,
        "process_overrides": overrides,
    }


def _env_positive_int(name, env=None):
    """An optional hosting limit from the environment, or None when unset."""
    env = os.environ if env is None else env
    raw = (env.get(name) or "").strip()
    if not raw:
        return None
    try:
        val = int(raw)
    except ValueError:
        val = -1
    if val <= 0:
        sys.stderr.write(
            "WARNING: %s=%r is not a positive integer; ignoring it "
            "(no limit applied).\n" % (name, raw))
        return None
    return val


# Both hybrid endpoints hardcode this rather than taking the request's own
# points_per_turn (the parametric non-hybrid path's own control) -- named
# once here so the pre-flight complexity estimate in
# _hybrid_complexity_limits' caller can never drift from the actual value
# passed to build_hybrid_print/build_mesh_hybrid_print below.
_HYBRID_POINTS_PER_TURN = 240


def _hybrid_complexity_limits(env=None):
    """(max_wall_points, max_mesh_triangles) for the hybrid planar-base
    endpoints, or None for either when there is no ceiling.

    Deliberately UNLIMITED (None) by default, everywhere including a
    self-hosted deployment with plenty of CPU/RAM and no request timeout --
    this is NOT the CLAUDE.md "missing config becomes a conservative
    default" rule (that rule is about a PHYSICAL machine limit silently
    inheriting a different printer's number, e.g. max_z_velocity). This gate
    guards a HOSTING resource budget instead, which does not exist for a
    local run at all, so there is nothing conservative to default to -- an
    artificial cap here would just be a made-up restriction on a machine it
    was never measured against.

    tools/orca_render_feasibility/'s feasibility probe measured a real
    hybrid slice (star shape, 3 overlapping Zone Overrides, the production
    points_per_turn=240, 37680 total wall points) at 65.1s wall-clock inside
    a container capped at Render's free-tier 512 MB RAM / 0.1 vCPU -- most
    of that time is pure-Python wall math (zone_weight/zone_twist_integral
    per point), not the Orca subprocess, so it scales with point count
    however tall/dense the request is, independent of whether Orca itself
    would fit. Render's own render.yaml sets TRIDENT_MAX_HYBRID_WALL_POINTS
    for that specific deployment; nothing here hardcodes a number for it.
    """
    return (
        _env_positive_int("TRIDENT_MAX_HYBRID_WALL_POINTS", env),
        _env_positive_int("TRIDENT_MAX_HYBRID_MESH_TRIANGLES", env),
    )


def _loop_fabric_wall_point_estimate(profile, loop_spec, base_z, wall_height,
                                      points_per_turn):
    """Cheap point-count estimate for a RESUMED Loop Fabric wall (base_z > 0,
    no cuff -- the only shape build_loop_hybrid_print ever builds), computed
    the same way build_loop_fabric itself does
    (trident_gcode/generators/loop_fabric.py) -- WITHOUT emitting any G-code,
    so the hosting-resource complexity gate below can refuse a request
    before either the OrcaSlicer subprocess or the (expensive, pure-Python)
    fabric loop ever runs.

    A parametric hybrid wall's own point count is layer_count * points_per_
    turn (see the _n_upper_layers_est estimate this function sits next to) --
    entirely decoupled from Loop Fabric's own n_rows * stitches * segs_per_
    stitch, which depends on row/loop geometry and this printer's own
    z_amp_max clamping instead of layer_height/points_per_turn. Reusing the
    parametric estimate for a loop-fabric wall would be meaningless (the
    generator that actually runs is a different one entirely), so this
    reproduces build_loop_fabric's own row/stitch-count math directly,
    sharing its module constants (imported, not retyped) so the two can
    never drift apart. Mirrors that generator's z_amp clamping too (it only
    ever SHRINKS loop_h/row_mm, which INCREASES n_rows) so this can never
    under-count a design the real build would generate more points for.
    """
    from trident_gcode.generators.loop_fabric import (
        _CUFF_HOOK_MM, _INTERLOCK_MM, _MIN_ROW_MM, max_moves_per_row,
        rows_must_follow, strand_height)

    stitches = max(4, loop_spec.loops_per_turn)
    row_mm = max(_MIN_ROW_MM, loop_spec.row_mm)
    mode = loop_spec.stitch_mode if loop_spec.stitch_mode in ("dip", "spike") else "dip"
    loop_h = max(row_mm + _INTERLOCK_MM, loop_spec.up_mm)
    wave_amp = max(0.0, loop_spec.wave_amp)
    z_cap = getattr(profile, "z_amp_max", 0.95)
    if mode == "spike":
        if profile.has_probe and (loop_h - row_mm) > z_cap:
            loop_h = row_mm + z_cap
        if (wave_amp > 0.0 and profile.has_probe
                and (loop_h - row_mm) + 2.0 * wave_amp > z_cap):
            wave_amp = max(0.0, (z_cap - (loop_h - row_mm)) / 2.0)
    else:
        if loop_h > z_cap:
            loop_h = z_cap
            row_mm = min(row_mm, max(loop_h - _INTERLOCK_MM, _MIN_ROW_MM))
        if (wave_amp > 0.0 and profile.has_probe
                and loop_h + 2.0 * wave_amp > z_cap):
            wave_amp = max(0.0, (z_cap - loop_h) / 2.0)
    strand_h = strand_height(profile)
    follow = rows_must_follow(loop_h, row_mm, wave_amp, strand_h)
    if follow:
        wave_amp = 0.0      # it starts from a flat row: count from there
    cuff_hook = min(_CUFF_HOOK_MM, 0.4 * loop_h)
    wall_top = base_z + wall_height
    if mode == "spike":
        line0 = base_z + strand_h + wave_amp
    else:
        line0 = base_z + loop_h - cuff_hook + wave_amp
    n_rows = max(1, int((wall_top - line0) / row_mm) + 1)
    return (n_rows * max_moves_per_row(mode, stitches, max(1, loop_spec.waves), follow)
            + 2 * points_per_turn)


def _parse_overhang_fan(body):
    """Fan min/max bounds (0..1 fractions) -- always concrete, never None. The
    fan runs between these two speeds, selected by wall lean (see
    _overhang_fan). The client only sends fan_min/fan_max when they differ
    from the "always full fan" default (100/100); absence just means both 1.0.

    Deliberately authoritative over any fan speed a selected filament profile
    suggests (Orca's fan_max_speed etc.): the UI's own promise is "both at
    100% = constant full fan", so the sliders must be what actually reaches
    M106, not silently overridden by writer.fan_speed. A filament that wants
    a specific fan curve requires the user to actually dial the sliders to it.
    """
    fan_min = body.get("fan_min")
    fan_max = body.get("fan_max")
    try:
        fan_min = max(0.0, min(float(fan_min), 1.0)) if fan_min is not None else 1.0
        fan_max = max(0.0, min(float(fan_max), 1.0)) if fan_max is not None else 1.0
    except (TypeError, ValueError):
        fan_min, fan_max = 1.0, 1.0
    # "min" ramps up to "max" as overhang steepens -- if the client ever sends
    # them inverted, treat max as the floor so the ramp direction stays sane.
    fan_max = max(fan_max, fan_min)
    return fan_min, fan_max


def _parse_nozzle_temp(body, profile):
    """User-requested nozzle temp override, bounded by ``profile``.

    Returns None when absent/null/empty/0 -- meaning "don't touch it", so the
    profile's (and any selected filament's) own default keeps flowing through
    unchanged. Only a genuine, non-zero value becomes an override.

    The ceiling comes from the SELECTED profile, never from a constant here.
    A hardcoded 320 let a request for 320 C through on every built-in profile
    in the app -- they declare 260 or 300, so the module constant was looser
    than every real machine it was supposed to be protecting. That is the same
    shape as the AMP_MAX bug in CLAUDE.md: a limit typed into serve.py belongs
    on the profile. 320 is kept only as an absolute backstop for a profile
    that somehow declares something wilder.

    The 150 floor stays absolute: there is no min_nozzle_temp on the profile,
    and a cold-extrude floor is not something a config should be able to relax.
    """
    raw = body.get("nozzle_temp")
    if raw is None or raw == "":
        return None
    try:
        temp = float(raw)
    except (TypeError, ValueError):
        return None
    # float() accepts the strings "NaN"/"Infinity", and every comparison
    # against NaN is False -- it would survive the min()/max() below rather
    # than being clamped by it (it currently lands on the floor only by luck
    # of Python's argument order). Reject non-finite at the boundary.
    if not math.isfinite(temp):
        return None
    if temp == 0:
        return None
    ceiling = min(320.0, float(profile.max_nozzle_temp))
    return max(150.0, min(temp, ceiling))


def _parse_bed_temp(body, profile):
    """User-requested bed temp override, bounded by ``profile``.

    Mirrors _parse_nozzle_temp with ONE deliberate difference: a nozzle at
    0 C is meaningless (there's no such thing as "no nozzle temp"), so that
    path treats 0 as "no override". A bed is different -- 0 C means "bed off",
    which is a real, requestable setting (see the built-in end_gcode templates,
    which all send "M140 S0" on purpose). So here, 0 is preserved as a genuine
    override rather than being folded into "absent". This is not a new output
    class: trident_gcode/orca.py's FilamentSettings.writer_kwargs() already
    passes a filament's bed_temp straight through, so bed_temp=0 is reachable
    today; this just lets a user ask for it explicitly too.

    Returns None only when the request is absent/null/empty/unparseable/non-
    finite -- meaning "don't touch it", so the profile's (and any selected
    filament's) own default keeps flowing through unchanged.

    The ceiling comes from the SELECTED profile's max_bed_temp, never from a
    constant here -- same reasoning as the nozzle version and the same shape
    CLAUDE.md warns about (a limit typed into serve.py belongs on the profile).
    Unlike the nozzle temp there is no absolute floor other than 0: a bed
    genuinely can be run at 0.
    """
    raw = body.get("bed_temp")
    if raw is None or raw == "":
        return None
    try:
        temp = float(raw)
    except (TypeError, ValueError):
        return None
    # float() accepts the strings "NaN"/"Infinity", and every comparison
    # against NaN is False -- it would survive the min()/max() below rather
    # than being clamped by it, and could reach the writer's own min() at
    # gcode.py:91 to be emitted as "M140 Snan". Reject non-finite at the
    # boundary; never clamp it.
    if not math.isfinite(temp):
        return None
    ceiling = float(profile.max_bed_temp)
    return max(0.0, min(temp, ceiling))


def _parse_retraction_length(body):
    """User-requested retraction length override (mm), or None to leave the
    profile/filament default alone.

    Not a machine limit -- CLAUDE.md's "ceilings come from the selected
    PrinterProfile" rule is about physical machine ceilings, and this is a
    process setting instead, the same category as first_layer_flow /
    spacing_factor -- so a fixed sane range is clamped here rather than
    something derived from the printer. 0 is a legitimate, meaningful
    override (some direct-drive setups run retraction-free) and is
    preserved, not folded into "absent" -- same "!= None" discipline
    _parse_bed_temp uses for its own 0.
    """
    raw = body.get("retraction_length")
    if raw is None or raw == "":
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    # Non-finite is already rejected at the whole-request boundary
    # (_reject_nonfinite_tree), but this stays defensive at the point of use
    # for the same reason _parse_bed_temp does: never clamp a non-finite
    # value, refuse it outright.
    if not math.isfinite(val):
        return None
    return max(0.0, min(val, 15.0))


def _parse_retraction_speed(body):
    """User-requested retraction speed override (mm/s), or None to leave the
    default alone. See _parse_retraction_length for why this is a fixed
    sane range rather than a PrinterProfile-derived ceiling. Unlike
    retraction length, 0 is excluded: 0 mm/s retraction speed means "never
    actually retracts", which is a degenerate request rather than a real
    user intent, so the floor is 1.0.
    """
    raw = body.get("retraction_speed")
    if raw is None or raw == "":
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val):
        return None
    return max(1.0, min(val, 150.0))


def _parse_unretract_speed(body):
    """User-requested unretract (prime-back) speed override (mm/s), or None
    to leave the default alone. Same reasoning as _parse_retraction_speed."""
    raw = body.get("unretract_speed")
    if raw is None or raw == "":
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val):
        return None
    return max(1.0, min(val, 150.0))


def _parse_travel_clearance(body):
    """User-requested Z-hop / travel clearance override (mm): how far the
    toolhead lifts above the current surface before crossing to a new XY
    position. Every generator's own initial approach to the print, any
    skirt shielding, and (for a hybrid print) the planar-base-to-wall seam
    handoff all use this value. Returns the generators' own 5.0mm default
    when absent, so an untouched design's output is unchanged.

    Deliberately not derived from PrinterProfile: the real safety net is
    unchanged by this control -- every travel it produces still runs
    through GcodeWriter.travel() -> _move() -> _check_bounds(), which
    independently rejects a non-finite or out-of-envelope Z regardless of
    what is clamped here. 0 is a legitimate override (disables the lift, at
    the user's own risk of dragging over the brim/base) and is preserved,
    not folded into "absent".
    """
    raw = body.get("travel_clearance")
    if raw is None or raw == "":
        return 5.0
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return 5.0
    if not math.isfinite(val):
        return 5.0
    return max(0.0, min(val, 30.0))


def _parse_wipe_distance(body):
    """User-requested wipe-on-retract distance override (mm), or None to
    leave GcodeWriter's own default (0.0, i.e. wipe off) alone. See
    _parse_retraction_length for why this is a fixed sane range rather than
    a PrinterProfile-derived ceiling -- it's a process setting, not a
    machine limit. 0 is preserved as a real override (explicitly disables
    the wipe), not folded into "absent".
    """
    raw = body.get("wipe_distance")
    if raw is None or raw == "":
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val):
        return None
    return max(0.0, min(val, 20.0))


def _parse_retract_before_wipe(body):
    """User-requested "retract amount before wipe" override (0..1 fraction
    of the retraction length pulled back in place before the wipe move
    starts), or None to leave the default (1.0, i.e. no wipe overlap) alone.
    Sent by the client as a 0-100 percentage (matching the UI slider,
    same wire convention as fan_min/fan_max) and converted to a fraction
    here.
    """
    raw = body.get("retract_before_wipe")
    if raw is None or raw == "":
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val):
        return None
    return max(0.0, min(val, 100.0)) / 100.0


_Z_HOP_TYPES = frozenset({"auto", "normal", "slope", "spiral"})


def _parse_z_hop_type(body):
    """User-requested Z-hop TYPE at the one travel this app can safely vary
    it for: the seam where a hybrid print's already-finished planar base
    hands off to the non-planar wall (build_profile_spiral's resume=True
    path -- see that function's own z_hop_type docstring for what each of
    the four values does). "auto" (default) reproduces today's exact
    travel byte-for-byte. Every OTHER travel in this app (the very first
    move of a fresh print, a skirt, loop fabric, a surface shell) has no
    real prior position to shape a lift from at that point, or has no
    resume concept at all, so this setting has no effect there -- it is
    only ever forwarded to the hybrid/mesh-hybrid generator calls below.
    Unrecognised values fall back to "auto" rather than raising -- this is
    a travel-shape preference, not a safety-relevant clamp.
    """
    raw = body.get("z_hop_type")
    if not isinstance(raw, str) or raw not in _Z_HOP_TYPES:
        return "auto"
    return raw


def _parse_planar_fan_speed(body):
    """User-requested part-cooling fan speed (0..1 fraction) for a hybrid
    print's PLANAR base ONLY, independent of the non-planar wall's own
    fan_overhang_min/fan_overhang_max/fan_off_layers -- see hybrid.py's
    _slice_replay_and_seam's own planar_fan_speed docstring for exactly how
    the two are kept independent (the base gets this fixed value from its
    very first move; the wall's own overhang-adaptive fan takes over
    immediately at the seam, unaffected by fan_off_layers once this is set).

    Sent by the client as a 0-100 percentage (matching fan_min/fan_max's own
    wire convention). None (absent/blank) leaves the base's fan to the
    existing fan_off_layers-driven default, byte-identical to before this
    setting existed.
    """
    raw = body.get("planar_fan_speed")
    if raw is None or raw == "":
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val):
        return None
    return max(0.0, min(val, 100.0)) / 100.0


def _parse_base_fan_curve(body):
    """Parse the hybrid planar base's layer-time-driven cooling curve into a
    ``BaseFanCurve``, or None when the master gate is off.

    ``base_fan_curve_enabled`` is a real boolean gate (default OFF), not a
    "0 means off" numeric like hybrid_base_height: when it is false NONE of
    the other fields are read at all, so there is no question of what counts
    as an untouched default for the five numeric/boolean knobs, and today's
    output stays byte-identical by construction. Same "absence is a real
    value" contract as wipe_enabled / mesh_base_enable_support.

    Scope, and the precedence rule -- both worth stating here because this is
    the only place a client can see them: the curve applies to the PLANAR
    BASE ONLY (the non-planar wall keeps its own separate tilt-driven
    fan_overhang_min/fan_overhang_max ramp), and the flat
    ``planar_fan_speed`` override WINS OUTRIGHT over it. If a request sets
    both, the base prints at the flat speed and this curve is ignored --
    hybrid.py's _slice_replay_and_seam is where that is enforced, and its
    base_fan_curve docstring says why.

    The curve model itself is a BEST-EFFORT REPRODUCTION of OrcaSlicer's
    documented cooling behaviour, NOT verified against Orca's own source --
    see trident_gcode/hybrid.py's base_fan_fraction() for the exact formula
    and for which parts of it are this app's own interpretation.

    Clamps and rejections, at least as strict as the UI's (CLAUDE.md: a buggy
    or malicious client must not be able to get past this):

    * every numeric field goes through _finite (rejected, never clamped, on
      NaN/Infinity -- json.loads accepts those bare tokens),
    * speeds arrive as 0-100 percentages (planar_fan_speed's own wire
      convention) and are clamped into 0..1,
    * layer times must be > 0 -- a threshold of 0 s or a negative one is not
      a slow/fast boundary, it is a malformed request,
    * layer counts are clamped to >= 0 and to a sane ceiling, and
    * the two layer-time thresholds must be strictly ordered
      (max_layer_time_s < min_layer_time_s). base_fan_fraction() has its own
      degenerate-threshold guard so a direct Python caller cannot divide by
      zero either, but a REQUEST that inverts them is rejected here rather
      than silently reinterpreted as a step function the user did not ask
      for.
    """
    if not body.get("base_fan_curve_enabled"):
        return None

    def _finite(name, raw, default):
        if raw is None or raw == "":
            raw = default
        try:
            val = float(raw)
        except (TypeError, ValueError):
            raise ValueError("%s must be a finite number, got %r" % (name, raw))
        if not math.isfinite(val):
            raise ValueError(
                "%s must be a finite number, got %r -- a non-finite value "
                "passes every comparison downstream instead of tripping "
                "it, so it is rejected here rather than clamped."
                % (name, raw))
        return val

    off_layers = int(max(0.0, min(
        _finite("base_fan_off_layers", body.get("base_fan_off_layers"), 0), 1000.0)))

    min_speed = max(0.0, min(
        _finite("base_fan_min_speed", body.get("base_fan_min_speed"), 0.0),
        100.0)) / 100.0
    max_speed = max(0.0, min(
        _finite("base_fan_max_speed", body.get("base_fan_max_speed"), 100.0),
        100.0)) / 100.0

    min_layer_time_s = _finite(
        "base_fan_min_layer_time_s", body.get("base_fan_min_layer_time_s"), 10.0)
    max_layer_time_s = _finite(
        "base_fan_max_layer_time_s", body.get("base_fan_max_layer_time_s"), 3.0)
    for name, val in (("base_fan_min_layer_time_s", min_layer_time_s),
                      ("base_fan_max_layer_time_s", max_layer_time_s)):
        if not (val > 0.0):
            raise ValueError(
                "%s must be greater than 0 seconds, got %r" % (name, val))
    if not (max_layer_time_s < min_layer_time_s):
        raise ValueError(
            "base_fan_max_layer_time_s (%r) must be strictly less than "
            "base_fan_min_layer_time_s (%r): the fast-layer threshold is the "
            "SHORTER time (a layer that prints quickly gets more cooling) and "
            "the slow-layer threshold the longer one. Equal or inverted "
            "values leave no range to interpolate across."
            % (max_layer_time_s, min_layer_time_s))

    return BaseFanCurve(
        off_layers=off_layers,
        min_speed=min_speed,
        min_layer_time_s=min_layer_time_s,
        max_speed=max_speed,
        max_layer_time_s=max_layer_time_s,
        always_on=bool(body.get("base_fan_always_on")),
    )


def _parse_loop_spec(body, profile, radius: float | None = None) -> LoopSpec | None:
    """Extract hanging-loop parameters from the request body.

    Returns None when loops are disabled.  ``loop_spacing_mm`` (with a known
    radius) overrides ``loop_per_turn`` via the circumference.

    row_mm and up_mm are Z excursions (the stitch dip / row height), so their
    ceilings are derived from the selected machine's amp_ceiling() rather than
    a fixed constant -- see amp_ceiling() for why. row_mm's cap mirrors the
    formula the client already uses in applyPrinterCaps() (cap - 0.3, floored
    at 0.4) so both paths agree.

    The FLOOR is LOOP_MIN_MM, not the old min(1.0, cap). That expression was a
    patch for a genuinely empty range (a hardcoded 1.0 floor sat above the
    Trident's 0.95 ceiling) but it overshot: whenever the ceiling is at or
    below 1.0 it makes floor == ceiling, and the whole control collapses to a
    single value. Ten of the fifteen shipped profiles are in that band -- the
    Trident (0.65 row / 0.95 loop) and every Creality (0.7 / 1.0) -- so on all
    of them EVERY loop style resolved to identical row and loop heights, and
    picking a different style changed nothing about the fabric's proportions.
    Only the three Bambus (4.0) had a usable range.

    A floor is not a safety bound in this direction: smaller row/loop values
    are strictly smaller Z excursions, i.e. strictly safer. The safety-relevant
    bound is the CEILING, and it is untouched -- z_amp_max still caps both, as
    it must. LOOP_MIN_MM matches build_loop_fabric's own row floor
    (``row_mm = max(0.5, spec.row_mm)``) so the server never accepts a row the
    generator would silently raise, and is itself capped by the machine so a
    profile declaring less than LOOP_MIN_MM of clearance still gets a valid
    (if degenerate) range rather than an inverted one.
    """
    cap = loop_up_ceiling(profile)
    cap_row = loop_row_ceiling(profile)
    floor_row = min(LOOP_MIN_MM, cap_row)
    floor_up = min(LOOP_MIN_MM, cap)
    per_turn = _num(body, "loop_per_turn", 0, None, None, kind=int)
    spacing_mm = _num_or_zero(body, "loop_spacing_mm", float)
    if spacing_mm > 0 and radius:
        per_turn = int(round(2.0 * math.pi * radius / max(spacing_mm, 1.0)))
    if per_turn <= 0:
        return None
    per_turn = max(1, min(per_turn, 48))
    align = str(body.get("loop_align", "column"))
    if align not in ("stagger", "column", "jitter"):
        align = "column"
    stitch_mode = str(body.get("loop_mode", "dip"))
    if stitch_mode not in ("dip", "spike"):
        stitch_mode = "dip"
    return LoopSpec(
        stitch_mode=stitch_mode,
        lean_deg=max(0.0, min(_given(body, "loop_lean", 20.0), 45.0)),
        coast_mm=max(0.0, min(_given(body, "loop_coast", 0.8), 6.0)),
        tip_retract_mm=max(0.0, min(_given(body, "loop_retract", 0.0), 2.0)),
        loops_per_turn=per_turn,
        turn_stride=max(1, _given(body, "loop_turn_stride", 1, int)),
        align=align,
        jitter=max(0.0, min(_given(body, "loop_jitter", 0.5), 1.0)),
        row_mm=max(floor_row, min(_given(body, "loop_row", 2.5), cap_row)),
        up_mm=max(floor_up, min(_given(body, "loop_up", 3.5), cap)),
        out_mm=max(0.0, min(_given(body, "loop_out", 0.5), 5.0)),
        rejoin_mm=max(0.5, min(_given(body, "loop_rejoin", 2.0), 6.0)),
        dwell_ms=max(0, min(_given(body, "loop_dwell", 0, int), 2000)),
        flow=max(0.5, min(_given(body, "loop_flow", 1.2), 2.5)),
        speed_mm_s=max(5.0, min(_given(body, "loop_speed", 10.0), 30.0)),
        cuff_turns=max(1, min(_given(body, "loop_cuff", 3, int), 10)),
        wave_amp=max(0.0, min(_given(body, "loop_wave_amp", 0.0), 3.0)),
        waves=max(1, min(_given(body, "loop_waves", 12, int), 40)),
        fade_in=max(0.0, min(_given(body, "loop_fade_in", 0.10), 0.5)),
        fade_out=max(0.0, min(_given(body, "loop_fade_out", 0.0), 0.5)),
    )


# --------------------------------------------------------------------------
# Core: turn a design request dict into (gcode_text, report_text, issues, stats)
# --------------------------------------------------------------------------
def _append_extra_issues(report_text, issues_extra):
    """issues_extra (scope/gate warnings computed after format_report already
    ran) must reach the same report text the UI's "see report" message points
    users to -- a warning that exists only in the JSON issues count and never
    in visible text is functionally no warning at all. See CLAUDE.md's
    "Presence checks must read commands, not comments" precedent: this is the
    same class of silently-invisible safety information.
    """
    if not issues_extra:
        return report_text
    lines = [report_text, "", "  ADDITIONAL WARNINGS:"]
    lines += ["    - %s" % m for m in issues_extra]
    return "\n".join(lines)


def _writer_issues(writer, body):
    """Things the writer changed on the way out, which the G-code alone does
    not show. All of them must reach the visible report."""
    out = []
    if writer.z_floor_events:
        out.append(
            "%d wall points were raised so no turn sinks into the plastic "
            "under it - the printed shape differs from the one requested "
            "(reduce amplitude, wave twist or point-edit height)."
            % writer.z_floor_events)
    if writer.z_settle_events:
        out.append(
            "%d wall points were printed up to %.1f mm higher or lower than "
            "asked: twist, lean, the silhouette, a pattern or point edits move "
            "the wall sideways, and its waves would have run into the turn "
            "below. The waves can come out lower and less regular than in the draft "
            "(reduce the sideways movement, the wave height or the number of "
            "waves)." % (writer.z_settle_events, writer.z_settle_worst))
    clamped = writer.layer_height_clamp_events - writer.lh_design_clamps
    if clamped:
        out.append(
            "%d moves had local layer height clamped to [0.25,1.5]x nominal - "
            "extrusion there does not match the gap (steep non-planar "
            "geometry)." % clamped)
    if writer.width_clamp_events:
        out.append(
            "%d moves had local line width clamped to [0.5,2.0]x nominal - the "
            "requested width was not printed there."
            % writer.width_clamp_events)
    if _ffd_z_was_capped(body):
        out.append(
            "point FFD height offsets were limited to this printer's z-amp "
            "ceiling.")
    return out


def _shape_min_factor(shape, radius, cage, ovality, t):
    """Smallest wall radius the shape, cage and ovality leave at height t, as
    a fraction of the nominal radius (1.0 for a plain circle)."""
    low = min(shape(2.0 * math.pi * k / 240)
              * (cage_scale(cage, 2.0 * math.pi * k / 240, t) if cage else 1.0)
              for k in range(240)) / max(radius, 1e-9)
    return low * (1.0 - abs(ovality))


# ---------------------------------------------------------------------------
# Issue severity + the control each issue is about.
#
# The response's "issues" array is a flat list of STRINGS and stays that way --
# tools/test_report_extra_issues.py, test_printer_import.py's said() helper and
# any external caller all compare them as strings. Severity travels alongside
# in "issues_detail", so the viewer can give a probe-strike risk and a cosmetic
# scope note visibly different weight (TASTES.md: "Give risk/caution copy its
# own visually distinct treatment") without breaking a single existing reader.
#
# WHY MATCHING ON OUR OWN TEXT IS SAFE HERE, AND HOW IT IS KEPT SAFE:
# these are strings this codebase itself emits, not untrusted input -- but a
# reword would still silently reclassify one. That is exactly the silent-
# downgrade class CLAUDE.md warns about, so two things guard it:
#   1. An analysis issue that matches no rule defaults to "warn", never the
#      quiet "note" -- an unrecognised machine-safety finding must not be able
#      to render as a cosmetic remark.
#   2. tools/test_issue_severity.py drives every message _evaluate() in
#      trident_gcode/analyze.py can produce through this table and asserts an
#      EXPLICIT rule matched each one. Reword a message there and that test
#      fails loudly instead of the severity quietly degrading.
#
# "control" is the DOM id of the control the reader should go change. The
# viewer turns it into a click that reveals and pulses that control (see
# window.__revealControl in viewer/designer.js). None = nothing to jump to.
_SEVERITY_DANGER = "danger"
_SEVERITY_WARN = "warn"
_SEVERITY_NOTE = "note"

# Ordered: first match wins, so put the specific before the general.
_ISSUE_RULES = (
    # -- machine-safety findings from analyze.py's _evaluate() ---------------
    ("PROBE COLLISION RISK", _SEVERITY_DANGER, "amp-curve"),
    ("falls outside the safe area", _SEVERITY_DANGER, "d-radius"),
    ("exceeds Z max", _SEVERITY_DANGER, "d-height"),
    ("move(s) with F <= 0", _SEVERITY_DANGER, "d-speed"),
    ("exceeds max_z_velocity", _SEVERITY_WARN, "amp-curve"),
    ("exceeds max_z_accel", _SEVERITY_WARN, "amp-curve"),
    ("unsupported extrusion moves", _SEVERITY_WARN, "d-base"),
    ("G20 (inch units)", _SEVERITY_DANGER, None),
    ("non-finite value", _SEVERITY_DANGER, None),
    ("below the bed surface", _SEVERITY_DANGER, None),
    ("Nozzle temperature", _SEVERITY_DANGER, None),
    ("Bed temperature", _SEVERITY_DANGER, None),
    ("arc move(s)", _SEVERITY_WARN, None),
    ("extrusion cross-section", _SEVERITY_WARN, None),
    # -- writer findings (_writer_issues) ------------------------------------
    ("wall points were raised", _SEVERITY_WARN, "amp-curve"),
    ("waves would have run into the turn", _SEVERITY_WARN, "amp-curve"),
    ("local layer height clamped", _SEVERITY_WARN, "amp-curve"),
    ("local line width clamped", _SEVERITY_WARN, None),
    ("loop wave: the rows follow", _SEVERITY_WARN, "d-loop-waveamp"),
    # -- issues_extra: scope notes, advisories, honesty labels ---------------
    ("GUESS, NOT PRINT-TESTED", _SEVERITY_NOTE, None),
    ("Probe-slope check passed", _SEVERITY_NOTE, None),
    # Two different messages both say "exceeds this printer's printable", and
    # they are fixed by DIFFERENT controls -- so both are matched on their own
    # distinctive opening, ahead of that shared phrase. Getting this wrong is
    # not cosmetic: it sends the reader to a control that cannot affect the
    # warning they are looking at. (Caught by live testing, where a wave-slope
    # warning offered to jump to the mesh-blend field.)
    ("Peak wave slope", _SEVERITY_WARN, "amp-curve"),
    ("mesh-to-wall blend", _SEVERITY_WARN, "d-meshbase-blend"),
    ("exceeds this printer's printable", _SEVERITY_WARN, None),
    ("does not apply in this mode", _SEVERITY_NOTE, "d-height"),
    # Ahead of the generic "only applies to the parametric wall" rule below
    # for the same reason as the wave-slope/mesh-blend pair above: this one
    # is fixed by the Hybrid base height field, not the pattern dropdown.
    ("a hybrid planar base only applies", _SEVERITY_NOTE, "d-hybrid-height"),
    ("only applies to the parametric wall", _SEVERITY_NOTE, "d-pattern"),
    ("only apply to the parametric wall", _SEVERITY_NOTE, "d-pattern"),
    ("ignored for this design", _SEVERITY_NOTE, "d-pattern"),
    ("were not printed", _SEVERITY_NOTE, "d-base"),
    ("was not printed", _SEVERITY_NOTE, "d-base"),
    ("zone override", _SEVERITY_NOTE, None),
    ("only scales", _SEVERITY_NOTE, None),
    ("only scale", _SEVERITY_NOTE, None),
)


def _classify_issue(text, from_analysis):
    """(severity, control_id) for one issue string.

    *from_analysis* selects the fallback: an unmatched machine-safety finding
    is a "warn", an unmatched advisory is a "note". See the header above for
    why the fallbacks differ.
    """
    for needle, severity, control in _ISSUE_RULES:
        if needle in text:
            return severity, control
    return (_SEVERITY_WARN if from_analysis else _SEVERITY_NOTE), None


def _issues_detail(analysis_issues, issues_extra):
    """The parallel, severity-carrying view of the same issues.

    Order matches the flat "issues" array exactly (analysis findings first,
    then the extras), so the two can be read side by side or zipped.
    """
    out = []
    for text in analysis_issues:
        severity, control = _classify_issue(text, True)
        out.append({"text": text, "severity": severity, "control": control})
    for text in (issues_extra or []):
        severity, control = _classify_issue(text, False)
        out.append({"text": text, "severity": severity, "control": control})
    return out


def generate_design(body):
    shape_name = str(body.get("shape", "circle"))
    # radius/height: no upper clamp here -- the machine's own footprint/z_max
    # checks below are the real ceiling (CLAUDE.md: no machine limit as a
    # module constant); only positivity is enforced at this boundary.
    radius = _dim(body, "radius", 32.0)
    height = _dim(body, "height", 60.0)
    layer_height = _num(body, "layer_height", 0.30,
                        LAYER_HEIGHT_MIN, LAYER_HEIGHT_MAX, reject_nonpositive=True)
    line_width = body.get("line_width", None)
    if line_width is not None:
        line_width = _num(body, "line_width", 0.0,
                          LINE_WIDTH_MIN, LINE_WIDTH_MAX, reject_nonpositive=True)
    z_waves = _num(body, "z_waves", 5, Z_WAVES_MIN, Z_WAVES_MAX, kind=int)
    xy_twist = _num(body, "xy_twist", 0.0, XY_TWIST_MIN, XY_TWIST_MAX)
    z_twist = _num(body, "z_twist", 0.0, Z_TWIST_MIN, Z_TWIST_MAX)
    base_layers = _num(body, "base_layers", 2, BASE_LAYERS_MIN, BASE_LAYERS_MAX, kind=int)
    if str(body.get("bottom", "solid")) == "open":
        base_layers = 0
    brim = _num(body, "brim", 0, BRIM_MIN, BRIM_MAX, kind=int)
    # Base fill style + shielding skirt.
    base_style = str(body.get("base_style", "spiral"))
    if base_style not in ("spiral", "concentric"):
        base_style = "spiral"
    skirt_loops = _num(body, "skirt", 0, SKIRT_MIN, SKIRT_MAX, kind=int)
    # First-layer height (mm) takes precedence over the raw squish factor:
    # lower first layer = bead pressed harder into the plate = firmer grip.
    # A negative value is treated as absent (0), same as before -- the squish
    # branch below only ever activates for _flh > 0.
    _flh = max(0.0, _num(body, "first_layer_height", 0.0, None, None))
    if _flh > 0:
        squish = min(max(_flh / max(layer_height, 1e-6), 0.5), 1.0)
    else:
        squish = _num(body, "squish", 0.75, 0.5, 1.0)
    spacing_factor = _num(body, "first_layer_spacing_factor", 1.25, 0.8, 1.5)
    filament = body.get("filament", None)
    print_speed = _num(body, "print_speed", 40.0,
                       PRINT_SPEED_MIN, PRINT_SPEED_MAX, reject_nonpositive=True)
    star_points, star_depth = _parse_star(body)

    # Symmetry-breaking: leaning spine + elliptical cross-section.
    spine_mm = _num(body, "spine_mm", 0.0, 0.0, 20.0)
    spine_deg = _num(body, "spine_deg", 0.0, None, None)
    ovality = _num(body, "ovality", 0.0, -0.4, 0.4)
    spine_offset = None
    if spine_mm > 0.0:
        _sc = math.cos(math.radians(spine_deg))
        _ss = math.sin(math.radians(spine_deg))
        spine_offset = lambda t: (t * spine_mm * _sc, t * spine_mm * _ss)

    # Radial surface texture (probe-safe: displaces radius, never Z).
    pattern = _pattern_name(body)
    pattern_amp = _num(body, "pattern_amp", 1.0, 0.0, 4.0)
    pattern_waves = _num(body, "pattern_waves", 12,
                         PATTERN_WAVES_MIN, PATTERN_WAVES_MAX, kind=int)
    pattern_bands = _num(body, "pattern_bands", 6.0,
                         PATTERN_BANDS_MIN, PATTERN_BANDS_MAX)
    pattern_twist = _num(body, "pattern_twist", 0.0,
                         PATTERN_TWIST_MIN, PATTERN_TWIST_MAX)
    pattern_phase = _num(body, "pattern_phase", 0.0, None, None)
    pattern_fade_in = _num(body, "pattern_fade_in", 0.10, 0.0, 0.5)
    pattern_fade_out = _num(body, "pattern_fade_out", 0.0, 0.0, 0.5)
    pattern_alternate = bool(body.get("pattern_alternate", False))

    # Radius-based speed compensation: slow the wall down where its local
    # radius is small so each spot gets closer to the same time to cool
    # before the next turn lands on it (paths.py's radius_speed_scale).
    # A plain bool over the wire, same convention as pattern_alternate above
    # -- no millimetre figure crosses this boundary, so there is no
    # non-finite float to reject and no machine limit to clamp: the ceiling
    # stays clamp_feedrate_for_z()'s, from the selected PrinterProfile. The
    # scale itself can only ever be <= 1.0, so a hostile client cannot use
    # this field to request a print FASTER than it already asked for.
    radius_speed_comp = bool(body.get("radius_speed_comp", False))

    amp_profile = _curve(body, "amp_profile", [[0, 0.0], [1, 0.0]])
    radius_profile = _curve(body, "radius_profile", [[0, 1.0], [1, 1.0]])
    radius_profile_smooth = bool(body.get("radius_profile_smooth", False))
    width_profile = _curve(body, "width_profile", [[0, 1.0], [1, 1.0]])

    # Asymmetric control cage: N rows (height) x M cols (azimuth) of radius scale
    # factors. Validate shape, clamp values to [0.5, 1.5], coerce non-numeric to
    # 1.0. An all-1.0 (or missing/malformed) cage resolves to None so default
    # output stays byte-identical.
    cage = _parse_cage(body.get("cage"))

    # Resolved before amp_fn below: the amplitude ceiling is derived from the
    # selected machine's own z_amp_max (amp_ceiling()), so the profile must be
    # in scope first.
    profile = _get_profile(body)

    # Server-side clamps (never trust the client). width_fn's band (0.6-1.8) is
    # tighter than the writer's hard [0.5, 2.0] line_width_override clamp -- the
    # writer's clamp is the real safety net, this just keeps a malicious/buggy
    # client from ever getting close to it.
    amp_fn = _make_interp(amp_profile, 0.0, amp_ceiling(profile))
    radius_interp = _make_smooth_interp if radius_profile_smooth else _make_interp
    radius_fn = radius_interp(radius_profile, RADIUS_SCALE_MIN, RADIUS_SCALE_MAX)
    width_fn = _make_interp(width_profile, 0.6, 1.8)

    # Line width: default like generate.py (~1.125x a 0.4 nozzle, rounded).
    nozzle = profile.nozzle_diameter
    if line_width is None:
        lw = round(nozzle * 1.125, 3)
    else:
        lw = float(line_width)

    # Writer kwargs: selected-printer defaults; merge Orca filament settings if given.
    writer_kwargs = dict(
        profile=profile,
        line_width=lw,
        layer_height=layer_height,
        print_speed=print_speed,
        first_layer_speed=18.0,
    )
    if filament:
        from trident_gcode.orca import FilamentSettings
        # No try/except here: FilamentSettings.from_orca already raises a
        # plain-message KeyError ("Filament 'x' not found.") -- catching it
        # just to re-raise KeyError(str(e)) double-repr's the message (str()
        # of a KeyError already quotes+escapes args[0]), and the handler that
        # eventually catches this only strips ONE layer of that. Let the
        # original KeyError propagate unchanged so the handler's e.args[0]
        # is the plain sentence, not a quoted-twice mess.
        fs = FilamentSettings.from_orca(str(filament))
        writer_kwargs.update(fs.writer_kwargs())

    # Applied AFTER the filament merge: fs.writer_kwargs() carries its own
    # nozzle_temp/bed_temp, which would otherwise silently clobber an explicit
    # user override. The user's choice must win over the filament's default.
    nozzle_temp = _parse_nozzle_temp(body, profile)
    if nozzle_temp is not None:
        writer_kwargs["nozzle_temp"] = nozzle_temp
    bed_temp = _parse_bed_temp(body, profile)
    if bed_temp is not None:
        writer_kwargs["bed_temp"] = bed_temp
    # Retraction / travel overrides: same "applied after the filament merge
    # so the user's explicit choice always wins" placement as nozzle/bed
    # temp above. travel_clearance is resolved here (rather than left as a
    # writer_kwarg) because it is a GENERATOR parameter (travel_z_clearance=),
    # not a GcodeWriter field -- see _parse_travel_clearance's own docstring.
    retraction_length = _parse_retraction_length(body)
    if retraction_length is not None:
        writer_kwargs["retraction_length"] = retraction_length
    retraction_speed = _parse_retraction_speed(body)
    if retraction_speed is not None:
        writer_kwargs["retraction_speed"] = retraction_speed
    unretract_speed = _parse_unretract_speed(body)
    if unretract_speed is not None:
        writer_kwargs["unretract_speed"] = unretract_speed
    # Wipe on retract: only turned on when the client explicitly asks for it
    # (a real boolean default-OFF checkbox, same "absence is a real value"
    # contract as mesh_base_enable_support) -- distance/before-wipe overrides
    # are otherwise inert on their own (GcodeWriter.wipe_enabled defaults
    # False), matching every other optional override's "untouched control
    # changes nothing" guarantee.
    if body.get("wipe_enabled"):
        writer_kwargs["wipe_enabled"] = True
        wipe_distance = _parse_wipe_distance(body)
        if wipe_distance is not None:
            writer_kwargs["wipe_distance"] = wipe_distance
        retract_before_wipe = _parse_retract_before_wipe(body)
        if retract_before_wipe is not None:
            writer_kwargs["retract_before_wipe"] = retract_before_wipe
    travel_clearance = _parse_travel_clearance(body)
    # Only meaningful at the hybrid/mesh-hybrid seam (build_profile_spiral's
    # resume=True path) -- see _parse_z_hop_type's own docstring.
    z_hop_type = _parse_z_hop_type(body)
    # Only meaningful for a hybrid/mesh-hybrid planar base -- see
    # _parse_planar_fan_speed's own docstring.
    planar_fan_speed = _parse_planar_fan_speed(body)
    # Layer-time-driven cooling curve for that same planar base. None unless
    # the client explicitly turned base_fan_curve_enabled on, and superseded
    # outright by planar_fan_speed when both are set -- see
    # _parse_base_fan_curve's own docstring.
    base_fan_curve = _parse_base_fan_curve(body)

    # Fail fast on a height that cannot fit whatever the waves do.
    #
    # The authoritative check is build_continuous_spiral's (continuous_spiral.py,
    # "Print top Z ... exceeds Z max"), and it stays exactly where it is -- but it
    # runs only after the whole spiral path has been generated. A height of 9000mm
    # at 0.3mm layers is 30,000 layers x 240 points, so the user waited 31 seconds
    # (measured) to be told a number that was impossible before any work started.
    #
    # This is deliberately a LOWER bound, not a second opinion. Every wave point
    # sits within amp_ceiling of the nominal height, so the path's top point is at
    # least (height - amp_cap); the base offset and any loop excursion only push it
    # higher. A design that fails this bound therefore cannot possibly pass the real
    # check, and one that passes here still faces the real check unchanged. It can
    # never reject something the generator would have accepted -- which is the only
    # way a fast pre-check is safe to add in front of a safety check.
    _amp_cap = amp_ceiling(profile)
    if height - _amp_cap > profile.z_max:
        raise ValueError(
            "Print height %.1f exceeds Z max %.1f. Reduce height or layer count."
            % (height, profile.z_max))

    writer = GcodeWriter(**writer_kwargs)

    # Progress side-channel (publish-only, for /api/generate_stream). Set only
    # when the streaming endpoint attached a dict via body["_progress"]; when
    # that key is absent (the plain /api/generate path, or any direct caller)
    # this block is a no-op and behaviour is identical to before it existed.
    # writer._lines grows monotonically as generation proceeds, so another
    # thread can read len(writer._lines) / total for a live fraction without
    # this function doing any extra work or changing anything it computes.
    _progress = body.get("_progress")
    if _progress is not None:
        _progress["writer"] = writer
        _progress["total"] = 240 * math.ceil(height / max(layer_height, 1e-6)) + 27623
        _progress["stage"] = "toolpath"

    # Zone Overrides: height-band regions that generate with a different
    # texture/xy-twist than the rest of the print. Parsed before SpiralSpec
    # so its `zones=` can be filled in directly; scope/emptiness issues are
    # raised alongside the other issues_extra below, once loop_spec is known.
    zone_specs, zone_notes = _parse_zone_overrides(
        body.get("zone_overrides"), layer_height, height)

    # z_amp=1.0 so the envelope's return value IS the absolute mm of amplitude
    # (exactly how calibrate.py's z-amp ladder drives it). z_amp_ramp=0 so the
    # user's own amp curve (which defaults to 0 at the base) controls ramp-in.
    spec = SpiralSpec(
        base_radius=radius,
        height=height,
        layer_height=layer_height,
        points_per_turn=240,
        xy_twist_turns=xy_twist,
        z_waves=z_waves,
        z_twist_turns=z_twist,
        z_amp=1.0,
        z_amp_ramp=0.0,
        z_amp_envelope=amp_fn,
        radius_envelope=radius_fn,
        r_pattern=pattern,
        r_amp=pattern_amp,
        r_waves=pattern_waves,
        r_bands=pattern_bands,
        r_twist_turns=pattern_twist,
        r_phase=pattern_phase,
        r_fade_in=pattern_fade_in,
        r_fade_out=pattern_fade_out,
        r_alternate=pattern_alternate,
        spine_offset=spine_offset,
        ovality=ovality,
        cage=cage,
        zones=zone_specs or None,
        radius_speed_comp=radius_speed_comp,
    )
    shape = _make_shape(shape_name, radius, star_points, star_depth)

    loop_spec = _parse_loop_spec(body, profile, radius=radius)
    overhang_flow_k = _num(body, "overhang_flow_k", 0.0, 0.0, 1.0)
    fan_overhang_min, fan_overhang_max = _parse_overhang_fan(body)
    fan_off_layers = max(0, min(_num_or_zero(body, "fan_off_layers", int), 50))

    # Hybrid planar base (real walls + infill, sliced by OrcaSlicer as an
    # external subprocess) + this app's own non-planar spiral above it.
    # Resolved/validated here, fail-fast, before any of the wall-generation
    # work below runs a single STL/subprocess step for it.
    #
    # Two mutually exclusive planar-base sources: hybrid_params (a
    # silhouette extrusion of the parametric shape) and mesh_hybrid_params
    # (the user's own uploaded mesh, keyed by mesh_base_id -- deliberately a
    # different field than mesh_texture mode's own mesh_id, so the two can
    # never collide). Both eventually cross Orca's trust boundary through
    # the same _slice_replay_and_seam (hybrid.py), so neither gets a weaker
    # check than the other.
    hybrid_params = _parse_hybrid_params(body, height)
    mesh_hybrid_params = _parse_mesh_hybrid_params(body, height)
    if hybrid_params is not None and mesh_hybrid_params is not None:
        raise ValueError(
            "hybrid_base_height and mesh_base_id both requested a planar "
            "base for this print, but they are two different bases (a "
            "silhouette extrusion of the parametric shape vs. your own "
            "imported mesh) -- honouring one silently would print "
            "something you did not ask for. Set only one."
        )
    orca_path = None
    if hybrid_params is not None or mesh_hybrid_params is not None:
        orca_path = orca_binary_path()
        if orca_path is None:
            raise ValueError(
                "Hybrid planar base requires a working OrcaSlicer install. "
                "Install it (https://github.com/OrcaSlicer/OrcaSlicer) and "
                "put it on PATH, or set TRIDENT_ORCA_PATH to its full path. "
                "If this is the public deployment, that means the server's "
                "own OrcaSlicer install is missing or broken -- a deployment "
                "problem, not something a client request can fix."
            )

    # Mesh-hybrid pre-flight: cache lookup and a conservative LOWER bound on
    # total print height, both before any STL/subprocess work starts.
    #
    # Mirrors the discipline of the whole-object "height - amp_cap > z_max"
    # check above -- a deliberately loose bound that can never reject a
    # design build_mesh_hybrid_print's own exact total_height check would
    # have accepted -- but folds in the mesh's own height too, since for
    # this branch the object is mesh_height + height, not height alone.
    mesh_hybrid_entry = None
    if mesh_hybrid_params is not None:
        mesh_hybrid_entry = _mesh_cache_get(
            body.get("_session"), mesh_hybrid_params["mesh_base_id"])
        if mesh_hybrid_entry is None:
            raise KeyError(
                "mesh_base_id not found (upload may have expired) - "
                "re-upload the STL")
        _mb_tris = mesh_hybrid_entry["tris"]
        if not _mb_tris:
            raise ValueError(
                "mesh_base_id refers to an empty mesh (no triangles) - "
                "re-upload the STL")
        _mb_min, _mb_max = mesh_bounds(_mb_tris)
        _mesh_height_est = (_mb_max[2] - _mb_min[2]) * mesh_hybrid_params["scale"]
        # build_mesh_hybrid_print snaps the achieved base height to a whole
        # number of layers (round(), floored at 2), which can differ from
        # this raw estimate by up to half a layer either way -- subtracting
        # that margin keeps this bound from ever rejecting a design the
        # real, layer-snapped check would have accepted.
        _mesh_lower_bound_top = (
            (_mesh_height_est - layer_height * 0.5) + height - _amp_cap)
        if _mesh_lower_bound_top > profile.z_max:
            raise ValueError(
                "Print height (mesh base ~%.1f mm + non-planar wall %.1f "
                "mm) exceeds Z max %.1f. Reduce height, scale the mesh "
                "down, or choose a printer with more Z clearance."
                % (_mesh_height_est, height, profile.z_max))

    # Hosting-resource complexity gate (see _hybrid_complexity_limits' own
    # docstring for why this is unlimited unless a specific deployment opts
    # in). Estimated, not exact -- build_hybrid_print's own layer-snapping
    # can differ by up to one layer -- and deliberately on the generous side
    # (ceil, not round) so this can never reject a design the real build
    # would have accepted; it only exists to reject requests the feasibility
    # probe's measurements say would blow past a reasonable request budget.
    if hybrid_params is not None or mesh_hybrid_params is not None:
        _max_wall_points, _max_mesh_tris = _hybrid_complexity_limits()
        if _max_wall_points is not None:
            if loop_spec is not None and (
                    hybrid_params is not None or mesh_hybrid_params is not None):
                # Loop Fabric's own wall generator (build_loop_fabric, via
                # build_loop_hybrid_print / build_mesh_loop_hybrid_print) has
                # a point count decoupled from layer_height/points_per_turn
                # entirely -- n_rows * stitches * segs_per_stitch instead --
                # so the layer-count estimate below would be meaningless
                # here. Estimate the SAME cheap way that generator itself
                # computes its own row count, before either the Orca
                # subprocess or the (expensive, pure-Python) fabric loop
                # ever runs. Reused for BOTH the parametric and mesh planar
                # bases -- one helper, not a second copy of this math.
                if hybrid_params is not None:
                    _n_base = max(2, round(hybrid_params["hybrid_base_height"] / layer_height))
                    _achieved_base_height = _n_base * layer_height
                    _upper_h = max(0.0, height - _achieved_base_height)
                else:
                    # mesh-hybrid: height IS the wall above the mesh already
                    # (see build_mesh_loop_hybrid_print's own height-
                    # semantics note), and the base height is the mesh's
                    # own measured height (_mesh_height_est, computed above)
                    # -- an ESTIMATE, same caveat as every other pre-slice
                    # figure here: the real achieved_base_height is Orca's
                    # own achieved layer top, only known after slicing.
                    _achieved_base_height = _mesh_height_est
                    _upper_h = max(0.0, height)
                _wall_points_est = _loop_fabric_wall_point_estimate(
                    profile, loop_spec, _achieved_base_height, _upper_h,
                    _HYBRID_POINTS_PER_TURN)
                if _wall_points_est > _max_wall_points:
                    raise ValueError(
                        "This loop fabric hybrid wall would generate an "
                        "estimated ~%d points, above this deployment's %d-"
                        "point limit (TRIDENT_MAX_HYBRID_WALL_POINTS) -- the "
                        "fabric's own Python geometry math, not OrcaSlicer, "
                        "is what scales with this and can take minutes on a "
                        "resource-constrained host. Reduce the wall height "
                        "or loop density, or run this generator locally "
                        "instead, where there is no such limit."
                        % (_wall_points_est, _max_wall_points))
            else:
                if hybrid_params is not None:
                    _n_base = max(2, round(hybrid_params["hybrid_base_height"] / layer_height))
                    _upper_h = max(0.0, height - _n_base * layer_height)
                else:
                    _upper_h = max(0.0, height)  # mesh-hybrid: height IS the wall above the mesh
                _n_upper_layers_est = math.ceil(_upper_h / layer_height) + 1
                _wall_points_est = _n_upper_layers_est * _HYBRID_POINTS_PER_TURN
                if _wall_points_est > _max_wall_points:
                    raise ValueError(
                        "This hybrid wall would generate an estimated ~%d points "
                        "(%d layers x %d points/turn), above this deployment's "
                        "%d-point limit (TRIDENT_MAX_HYBRID_WALL_POINTS) -- the "
                        "wall's own Python geometry math, not OrcaSlicer, is what "
                        "scales with this and can take minutes on a resource-"
                        "constrained host. Reduce height or run this generator "
                        "locally instead, where there is no such limit."
                        % (_wall_points_est, _n_upper_layers_est,
                           _HYBRID_POINTS_PER_TURN, _max_wall_points))
        if _max_mesh_tris is not None and mesh_hybrid_params is not None:
            _n_tris = len(mesh_hybrid_entry["tris"])
            if _n_tris > _max_mesh_tris:
                raise ValueError(
                    "This mesh has %d triangles, above this deployment's %d-"
                    "triangle limit (TRIDENT_MAX_HYBRID_MESH_TRIANGLES) for "
                    "the OrcaSlicer subprocess -- simplify/decimate the mesh, "
                    "or run this generator locally instead, where there is no "
                    "such limit." % (_n_tris, _max_mesh_tris))

    point_mask, point_protection, point_ffd, point_smooth, point_radial_push = (
        _parse_point_edit_specs(body))

    point_edit_issue = None
    fan_overhang_issue = None
    loop_base_issue = None
    zone_scope_issue = None
    radius_speed_scope_issue = None
    zone_empty_issue = None
    hybrid_scope_issue = None
    mesh_hybrid_scope_issue = None
    mesh_hybrid_overhang_issue = None
    loop_hybrid_issue = None
    if body.get("zone_overrides") and not zone_specs:
        zone_empty_issue = (
            "zone overrides were requested but none were valid or active - "
            "the wall was generated unchanged.")
    # Point Mask and Point Protection are GATES, not deformations: they scale
    # how strongly FFD / Smooth / Radial Push act at each point (see
    # point_edit.py). On their own there is nothing to scale, so
    # apply_point_edits returns the path untouched -- byte-identical output for
    # a modifier the user switched on and configured. The panel lets them be
    # enabled independently, so say so rather than letting it look applied.
    point_gate_issue = None
    if ((point_mask is not None or point_protection is not None)
            and point_ffd is None and point_smooth is None
            and point_radial_push is None):
        _gates = []
        if point_mask is not None:
            _gates.append("Point Mask")
        if point_protection is not None:
            _gates.append("Point Protection")
        point_gate_issue = (
            " and ".join(_gates)
            + (" only scale" if len(_gates) > 1 else " only scales")
            + " how strongly a deforming modifier acts - with no FFD, Smooth "
            "or Radial Push enabled there is nothing to scale, so the wall was "
            "generated unchanged.")
    if loop_spec is not None:
        # Loop fabric replaces the wall entirely (knitted rows of vertical
        # loop stitches) — z-waves/patterns don't apply; the silhouette does.
        if _point_edit_active(body):
            point_edit_issue = (
                "point edit modifiers only apply to the parametric wall "
                "(not loop fabric) - ignored for this design.")
        if zone_specs:
            zone_scope_issue = (
                "zone overrides only apply to the parametric wall (not loop "
                "fabric) - ignored for this design.")
        if radius_speed_comp:
            # Loop fabric is a different point generator entirely
            # (loop_fabric.py: knitted rows of stitches, not a spiral of
            # wall points), so there is no per-point speed of the wall kind
            # for the radius scale to multiply -- exactly the same reason
            # Zone Overrides do not reach it. Say so rather than accepting a
            # switch that silently does nothing.
            radius_speed_scope_issue = (
                "variable speed by radius only applies to the parametric wall "
                "(not loop fabric) - ignored for this design.")
        if fan_overhang_min != fan_overhang_max:
            fan_overhang_issue = (
                "fan min/max only ramp on the parametric wall (loop fabric has "
                "no wall lean to select a speed from) - a flat "
                f"{round(fan_overhang_min * 100)}% fan (your Fan min) was used.")
        if base_layers > 0 or brim > 0 or skirt_loops > 0:
            requested = []
            if base_layers > 0:
                requested.append("base layers")
            if brim > 0:
                requested.append("brim")
            if skirt_loops > 0:
                requested.append("skirt")
            loop_base_issue = (
                "loop fabric anchors itself with its own solid cuff, so the "
                "requested " + ", ".join(requested) + " were not printed.")
        # A PARAMETRIC hybrid_params base or a MESH mesh_hybrid_params base
        # under an actual loop fabric wall now BOTH have real support
        # (build_loop_hybrid_print / build_mesh_loop_hybrid_print below), so
        # neither sets a "your base was ignored" scope issue any more --
        # that message would no longer be true for either.
        if hybrid_params is not None:
            # A real Orca-sliced planar base UNDER an actual loop fabric
            # wall: build_loop_hybrid_print resumes the wall onto the base's
            # seam (loop_fabric.py's resume/base_z/seam_theta/fan_already_on
            # kwargs) instead of silently dropping the base. Every number
            # this combination produces is UNTESTED ON REAL HARDWARE
            # (CLAUDE.md's print-tested-claims rule) -- the resume plumbing
            # is new and has not been run on a physical machine.
            loop_hybrid_issue = (
                "GUESS, NOT PRINT-TESTED: this loop fabric wall resumes "
                "onto a real OrcaSlicer-sliced planar base - the seam "
                "geometry (base anchor height, seam angle, fan handoff) has "
                "not been verified on a physical print. Treat the first "
                "print of this combination as a test piece.")
            report = build_loop_hybrid_print(
                writer,
                shape_fn=shape, radius=radius, height=height,
                transition_height=hybrid_params["hybrid_base_height"],
                layer_height=layer_height, points_per_turn=_HYBRID_POINTS_PER_TURN,
                loop_spec=loop_spec,
                wall_count=hybrid_params["wall_count"],
                infill_density=hybrid_params["infill_density"],
                infill_pattern=hybrid_params["infill_pattern"],
                orca_path=orca_path, filament_name=filament,
                radius_envelope=radius_fn,
                xy_twist_turns=xy_twist,
                cage=cage,
                first_layer_squish=squish,
                cuff_lh=layer_height,
                fan_speed=fan_overhang_min,
                travel_z_clearance=travel_clearance,
                planar_fan_speed=planar_fan_speed,
                base_fan_curve=base_fan_curve,
            )
        elif mesh_hybrid_params is not None:
            # Phase 2: a real Orca-sliced MESH planar base UNDER an actual
            # loop fabric wall -- build_mesh_loop_hybrid_print resumes the
            # wall onto the base's seam and blends the wall's own shape in
            # from the mesh's own outline near the seam (loop_fabric.py's
            # blend_ring/blend_height/seam_style/seam_coverage kwargs)
            # instead of silently dropping the base. Every number this
            # combination produces is UNTESTED ON REAL HARDWARE (CLAUDE.md's
            # print-tested-claims rule) -- the blend plumbing is new and has
            # not been run on a physical machine.
            loop_hybrid_issue = (
                "GUESS, NOT PRINT-TESTED: this loop fabric wall resumes "
                "onto a real OrcaSlicer-sliced mesh planar base - the seam "
                "geometry (base anchor height, seam angle, mesh-outline "
                "blend, fan handoff) has not been verified on a physical "
                "print. Treat the first print of this combination as a "
                "test piece.")
            report = build_mesh_loop_hybrid_print(
                writer,
                tris=mesh_hybrid_entry["tris"],
                scale=mesh_hybrid_params["scale"],
                layer_height=layer_height, points_per_turn=_HYBRID_POINTS_PER_TURN,
                shape_fn=shape, radius=radius, height=height,
                blend_height=mesh_hybrid_params["blend_height"],
                loop_spec=loop_spec,
                wall_count=mesh_hybrid_params["wall_count"],
                infill_density=mesh_hybrid_params["infill_density"],
                infill_pattern=mesh_hybrid_params["infill_pattern"],
                top_shell_layers=mesh_hybrid_params["top_shell_layers"],
                bottom_shell_layers=mesh_hybrid_params["bottom_shell_layers"],
                process_overrides=mesh_hybrid_params["process_overrides"],
                orca_path=orca_path, filament_name=filament,
                radius_envelope=radius_fn,
                seam_style=mesh_hybrid_params["seam_style"],
                seam_coverage=mesh_hybrid_params["seam_coverage"],
                xy_twist_turns=xy_twist,
                cage=cage,
                first_layer_squish=squish,
                cuff_lh=layer_height,
                fan_speed=fan_overhang_min,
                travel_z_clearance=travel_clearance,
                planar_fan_speed=planar_fan_speed,
                base_fan_curve=base_fan_curve,
            )
        else:
            report = build_loop_fabric(
                writer, shape=shape, height=height, spec=loop_spec,
                radius_envelope=radius_fn,
                xy_twist_turns=xy_twist,
                cage=cage,
                first_layer_squish=squish,
                cuff_lh=layer_height,
                fan_speed=fan_overhang_min,
                travel_z_clearance=travel_clearance,
            )
    elif hybrid_params is not None:
        # build_profile_spiral (the wall generator hybrid mode uses) now has
        # Zone Override support, applying only within the wall it builds
        # above the seam -- the planar base is a separate Orca-sliced solid
        # with no zone concept, so this can never reach it. Point Edit
        # Modifiers remain a continuous_spiral.py/spiral_path()-only
        # subsystem -- say so, the same way loop fabric mode already does
        # above, rather than letting a request that set them look silently
        # applied.
        if _point_edit_active(body):
            point_edit_issue = (
                "point edit modifiers only apply to the parametric wall "
                "(not a hybrid planar base) - ignored for this design.")
        report = build_hybrid_print(
            writer,
            shape_fn=shape, radius=radius, height=height,
            transition_height=hybrid_params["hybrid_base_height"],
            layer_height=layer_height, points_per_turn=_HYBRID_POINTS_PER_TURN,
            wall_count=hybrid_params["wall_count"],
            infill_density=hybrid_params["infill_density"],
            infill_pattern=hybrid_params["infill_pattern"],
            orca_path=orca_path, filament_name=filament,
            radius_envelope=radius_fn, amp_envelope=amp_fn,
            z_amp=1.0, z_waves=z_waves, z_twist_turns=z_twist,
            r_pattern=pattern, r_amp=pattern_amp, r_waves=pattern_waves,
            r_bands=pattern_bands, r_twist_turns=pattern_twist,
            r_phase=pattern_phase, r_fade_in=pattern_fade_in,
            r_fade_out=pattern_fade_out, r_alternate=pattern_alternate,
            xy_twist_turns=xy_twist, cage=cage, ovality=ovality,
            spine_offset=spine_offset,
            zones=zone_specs or None,
            radius_speed_comp=radius_speed_comp,
            overhang_flow_k=overhang_flow_k,
            fan_overhang_min=fan_overhang_min, fan_overhang_max=fan_overhang_max,
            fan_off_layers=fan_off_layers, width_callback=width_fn,
            travel_z_clearance=travel_clearance, z_hop_type=z_hop_type,
            planar_fan_speed=planar_fan_speed,
            base_fan_curve=base_fan_curve,
        )
        zone_notes = zone_notes + report.pop("zone_notes", [])
    elif mesh_hybrid_params is not None:
        # Same scope as the parametric hybrid branch above: Zone Overrides now
        # reach this mesh base's own upper wall (build_profile_spiral), never
        # the mesh base itself. Point Edit Modifiers remain unsupported here.
        if _point_edit_active(body):
            point_edit_issue = (
                "point edit modifiers only apply to the parametric wall "
                "(not a mesh planar base) - ignored for this design.")
        report = build_mesh_hybrid_print(
            writer,
            tris=mesh_hybrid_entry["tris"],
            scale=mesh_hybrid_params["scale"],
            layer_height=layer_height, points_per_turn=_HYBRID_POINTS_PER_TURN,
            shape_fn=shape, radius=radius, height=height,
            blend_height=mesh_hybrid_params["blend_height"],
            seam_style=mesh_hybrid_params["seam_style"],
            seam_coverage=mesh_hybrid_params["seam_coverage"],
            wall_count=mesh_hybrid_params["wall_count"],
            infill_density=mesh_hybrid_params["infill_density"],
            infill_pattern=mesh_hybrid_params["infill_pattern"],
            top_shell_layers=mesh_hybrid_params["top_shell_layers"],
            bottom_shell_layers=mesh_hybrid_params["bottom_shell_layers"],
            process_overrides=mesh_hybrid_params["process_overrides"],
            orca_path=orca_path, filament_name=filament,
            radius_envelope=radius_fn, amp_envelope=amp_fn,
            z_amp=1.0, z_waves=z_waves, z_twist_turns=z_twist,
            r_pattern=pattern, r_amp=pattern_amp, r_waves=pattern_waves,
            r_bands=pattern_bands, r_twist_turns=pattern_twist,
            r_phase=pattern_phase, r_fade_in=pattern_fade_in,
            r_fade_out=pattern_fade_out, r_alternate=pattern_alternate,
            xy_twist_turns=xy_twist, cage=cage, ovality=ovality,
            spine_offset=spine_offset,
            zones=zone_specs or None,
            radius_speed_comp=radius_speed_comp,
            overhang_flow_k=overhang_flow_k,
            fan_overhang_min=fan_overhang_min, fan_overhang_max=fan_overhang_max,
            fan_off_layers=fan_off_layers, width_callback=width_fn,
            travel_z_clearance=travel_clearance, z_hop_type=z_hop_type,
            planar_fan_speed=planar_fan_speed,
            base_fan_curve=base_fan_curve,
        )
        # The printable-overhang check blend_stack() deliberately does NOT
        # apply itself (CLAUDE.md: no machine limit may be a module constant
        # -- the ceiling belongs on the PrinterProfile; see
        # build_mesh_hybrid_print's own "Overhang" docstring section).
        # build_mesh_hybrid_print surfaces the blend's steepest layer-to-
        # layer step as DATA (blend_max_slope, horizontal per vertical);
        # compare it here against this machine's own slope_ceiling(),
        # mirroring the peak-wall-slope quality check below -- advisory
        # only, never fatal (see how issues_extra is built and returned).
        _blend_slope = report.get("blend_max_slope")
        _blend_slope_limit = slope_ceiling(profile)
        if _blend_slope is not None and _blend_slope > _blend_slope_limit + 1e-9:
            mesh_hybrid_overhang_issue = (
                "the mesh-to-wall blend needs an overhang up to %.1f deg "
                "from vertical (slope %.2f, %.3f mm horizontal step over a "
                "%.2f mm layer) - exceeds this printer's printable ~%.2f "
                "slope; increase mesh_base_blend_height to ease the "
                "transition." % (
                    report.get("blend_max_overhang_deg", 0.0), _blend_slope,
                    report.get("blend_max_step_mm", 0.0), layer_height,
                    _blend_slope_limit))
    else:
        report = build_continuous_spiral(
            writer, spec, shape=shape,
            first_layer_squish=squish,
            first_layer_spacing_factor=spacing_factor,
            base_layers=base_layers,
            brim_loops=brim,
            base_style=base_style,
            skirt_loops=skirt_loops,
            overhang_flow_k=overhang_flow_k,
            fan_overhang_min=fan_overhang_min,
            fan_overhang_max=fan_overhang_max,
            fan_off_layers=fan_off_layers,
            width_callback=width_fn,
            point_mask=point_mask,
            point_protection=point_protection,
            point_ffd=point_ffd,
            point_smooth=point_smooth,
            point_radial_push=point_radial_push,
            travel_z_clearance=travel_clearance,
        )

    gcode_text = writer.text()

    # Re-check the generated G-code against the machine (independent verification).
    if _progress is not None:
        _progress["stage"] = "verify"
        # gcode_text.count("\n") is exact and cheap relative to writing the
        # temp file and re-parsing it below -- gives analyze_gcode's progress
        # counter a denominator so the bar can advance during this stage too.
        _progress["verify_total"] = gcode_text.count("\n")
    fd, tmp_path = tempfile.mkstemp(suffix=".gcode")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(gcode_text)
        analysis = analyze_gcode(tmp_path, profile, _progress=_progress)
        report_text = format_report(analysis, profile)
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass

    # Empirical print-quality check: peak wall slope = amp*waves/(radius*sil).
    # The ceiling is this machine's own quality_slope_max (slope_ceiling()) --
    # 0.25 (about 14 deg) is the Trident's 2026-07-05 measurement, not a
    # constant applied to every printer. Distinct from the probe amp ceiling.
    slope_limit = slope_ceiling(profile)
    wall_radius_at = lambda t: (radius * radius_fn(t)
                                * _shape_min_factor(shape, radius, cage, ovality, t))
    peak_slope = _peak_wave_slope(amp_fn, z_waves, wall_radius_at)
    issues_extra = []
    if peak_slope > slope_limit + 1e-9:
        issues_extra.append(_slope_exceeded_message(
            peak_slope, slope_limit, _min_wall_radius(wall_radius_at),
            z_waves, amp_ceiling(profile)))
    if point_edit_issue:
        issues_extra.append(point_edit_issue)
    if point_gate_issue:
        issues_extra.append(point_gate_issue)
    if fan_overhang_issue:
        issues_extra.append(fan_overhang_issue)
    if loop_base_issue:
        issues_extra.append(loop_base_issue)
    if zone_scope_issue:
        issues_extra.append(zone_scope_issue)
    if radius_speed_scope_issue:
        issues_extra.append(radius_speed_scope_issue)
    if zone_empty_issue:
        issues_extra.append(zone_empty_issue)
    if hybrid_scope_issue:
        issues_extra.append(hybrid_scope_issue)
    if mesh_hybrid_scope_issue:
        issues_extra.append(mesh_hybrid_scope_issue)
    if mesh_hybrid_overhang_issue:
        issues_extra.append(mesh_hybrid_overhang_issue)
    if loop_hybrid_issue:
        issues_extra.append(loop_hybrid_issue)
    for note in zone_notes:
        issues_extra.append("zone override: " + note)
    issues_extra.extend(_writer_issues(writer, body))
    if loop_spec is not None:
        issues_extra.extend(report.get("notes", []))
    if loop_spec is not None and str(body.get("loop_align", "")) == "jitter":
        issues_extra.append(
            "loop align 'jitter' is not implemented and was ignored - the rows "
            "were staggered instead.")
    report_text = _append_extra_issues(report_text, issues_extra)
    stats = {
        "wave_slope": round(peak_slope, 3),
        "moves": analysis.moves,
        "extrude_moves": analysis.extrude_moves,
        "height_mm": round(analysis.height, 1),
        "footprint_mm": [round(analysis.footprint[0], 1), round(analysis.footprint[1], 1)],
        "filament_m": round(analysis.filament_mm / 1000.0, 2),
        "est_time_s": round(analysis.est_time_s, 1),
        "max_z_rate": round(analysis.max_z_rate, 1),
        "max_flow": round(analysis.max_flow, 1),
        "probe_hits": analysis.probe_hits,
        "unsupported_moves": analysis.unsupported_moves,
        "top_z_mm": report.get("top_z_mm"),
        "fan_min_pct": (round(analysis.min_fan_speed * 100) if analysis.min_fan_speed is not None else None),
        "fan_max_pct": (round(analysis.max_fan_speed * 100) if analysis.max_fan_speed is not None else None),
        "zones": len(zone_specs) if loop_spec is None else 0,
        "hybrid_achieved_base_height_mm": report.get("achieved_base_height_mm"),
        "hybrid_base_layers": report.get("orca_base_layers"),
    }

    filename = "design_%s_%dmm.gcode" % (_clean_shape(shape_name), int(round(height)))

    return {
        "gcode": gcode_text,
        "report": report_text,
        "issues": list(analysis.issues) + issues_extra,
        # Same issues, carrying severity + the control to jump to. The
        # flat array above stays strings for every existing reader.
        "issues_detail": _issues_detail(analysis.issues, issues_extra),
        "stats": stats,
        "filename": filename,
    }


# --------------------------------------------------------------------------
# Mesh cache helpers (in-memory; per session, bounded globally).
#
# This used to be one flat OrderedDict of 4 entries shared by every visitor,
# so on the public deployment the fifth STL uploaded site-wide silently
# evicted the first user's mesh and their next generate died with
# "mesh_base_id not found (upload may have expired)".
#
# The session id comes from the same X-Trident-Session header the custom
# printer store already uses (see _session_id() and printer_store's honest
# docstring): it is opaque, NOT a secret, and grants no authority. All it
# does here is pick a bucket, exactly as it picks a bucket of replayed
# printers there. Nothing below authenticates anything.
# --------------------------------------------------------------------------
def _mesh_session_key(session) -> str:
    """Bucket key for a request's session id.

    Anything that is not a well-formed session id -- absent header, garbage,
    None -- lands in the single shared _MESH_NO_SESSION bucket. That bucket is
    what keeps the local CLI/single-user case and older clients working; see
    _mesh_cache_put() for why filling it cannot evict anyone's session-scoped
    mesh.
    """
    return session if printer_store.is_valid_session(session) else _MESH_NO_SESSION


def _mesh_cache_total() -> tuple[int, int]:
    """(entry count, triangle count) across every bucket. Caller holds the lock."""
    n = 0
    tris = 0
    for bucket in _mesh_cache.values():
        n += len(bucket)
        for entry in bucket.values():
            tris += len(entry["tris"])
    return n, tris


def _mesh_triangle_limit() -> int:
    """Per-upload triangle cap. A deployment may only LOWER it."""
    env = _env_positive_int("TRIDENT_MAX_MESH_TRIANGLES")
    return min(MESH_MAX_TRIANGLES, env or MESH_MAX_TRIANGLES)


def _mesh_cache_triangle_limit() -> int:
    """Whole-cache triangle budget. A deployment may only LOWER it."""
    env = _env_positive_int("TRIDENT_MAX_MESH_CACHE_TRIANGLES")
    return min(MESH_CACHE_MAX_TOTAL_TRIANGLES,
               env or MESH_CACHE_MAX_TOTAL_TRIANGLES)


def _mesh_cache_over_budget() -> bool:
    """Caller holds the lock."""
    n, tris = _mesh_cache_total()
    return n > MESH_CACHE_MAX_TOTAL or tris > _mesh_cache_triangle_limit()


def _mesh_cache_drop_lru_from(key: str) -> bool:
    """Evict the least-recently-used entry of one bucket. Caller holds the lock."""
    bucket = _mesh_cache.get(key)
    if not bucket:
        return False
    bucket.popitem(last=False)
    if not bucket:
        _mesh_cache.pop(key, None)
    return True


def _mesh_cache_put(mesh_id, tris, session=None) -> bool:
    """Cache ``tris`` under ``mesh_id`` for ``session``.

    Returns True if the mesh is now cached, False if the server is too full to
    hold it (see the fallback rule below) -- the caller must surface that
    rather than letting the client discover it at generate time.

    Eviction, in order:

    1. The owning bucket is trimmed to MESH_CACHE_MAX_PER_SESSION. A visitor's
       fifth upload evicts their OWN oldest, which is the only fair answer and
       is what the old global cap did for everybody at once.
    2. If a global ceiling is still exceeded, the uploader's own older meshes
       go first. Only once the new mesh is all they hold are entries taken
       from other buckets, shared-fallback first and then least-recently-used
       session.
    3. Except: an insert into the shared _MESH_NO_SESSION bucket may ONLY ever
       evict from that same bucket. Otherwise a client that simply omits the
       session header would be handed a tool for evicting other people's
       session-scoped meshes -- the exact failure this whole change exists to
       remove. If the shared bucket has been drained to just the new entry and
       the global budget is still blown by session-scoped meshes, the upload is
       refused instead.
    """
    key = _mesh_session_key(session)
    with _mesh_cache_lock:
        bucket = _mesh_cache.get(key)
        if bucket is None:
            bucket = OrderedDict()
            _mesh_cache[key] = bucket
        bucket[mesh_id] = {"tris": tris}
        bucket.move_to_end(mesh_id)
        _mesh_cache.move_to_end(key)

        # 1. Per-session trim.
        while len(bucket) > MESH_CACHE_MAX_PER_SESSION:
            bucket.popitem(last=False)

        # 2/3. Global ceilings.
        while _mesh_cache_over_budget():
            # The uploader pays first: their own oldest, never the new one.
            if len(bucket) > 1:
                bucket.popitem(last=False)
                continue
            if key == _MESH_NO_SESSION:
                # Shared bucket: only ever eats its own.
                del bucket[mesh_id]
                _mesh_cache.pop(key, None)
                return False
            victim = None
            if _mesh_cache.get(_MESH_NO_SESSION):
                victim = _MESH_NO_SESSION
            else:
                for other in _mesh_cache:
                    if other != key and _mesh_cache[other]:
                        victim = other
                        break
            if victim is None:
                # One mesh, on its own, over the whole-server budget; keep it
                # rather than cache nothing at all.
                break
            _mesh_cache_drop_lru_from(victim)
        return True


def _mesh_cache_get(session, mesh_id):
    """Look a mesh up for this request, or None.

    The request's own session bucket wins; the shared _MESH_NO_SESSION bucket
    is consulted second so a client that uploaded before it had a session id
    (or that never sends the header at all) still finds its own upload instead
    of dead-ending on "re-upload the STL". That second lookup leaks nothing
    useful: a mesh_id is the md5 of the STL bytes, so guessing one means
    already having the file.
    """
    if not mesh_id or not isinstance(mesh_id, str):
        return None
    key = _mesh_session_key(session)
    with _mesh_cache_lock:
        for candidate in (key, _MESH_NO_SESSION):
            bucket = _mesh_cache.get(candidate)
            if bucket is None:
                continue
            entry = bucket.get(mesh_id)
            if entry is not None:
                # Touch both, so an actively-used mesh is not the first thing
                # a global eviction takes.
                bucket.move_to_end(mesh_id)
                _mesh_cache.move_to_end(candidate)
                return entry
    return None


def _clean_shape(s):
    return "".join(c if (c.isalnum()) else "_" for c in s)


# --------------------------------------------------------------------------
# Core: mode=surface -- non-planar conformal shell over a height field
# (dome/ripple/saddle/waves, or draped over an uploaded STL).
# --------------------------------------------------------------------------

# A surface spiral's point count scales with (footprint area) / (line_width *
# resolution) -- the Archimedean spiral fills the disk with turns spaced
# line_width apart, each turn stepped ~resolution mm apart, so total path
# length is roughly area / line_width and point count is that length /
# resolution. Verified against examples/surf_dome.gcode (radius ~39.7mm,
# line_width 0.45mm, resolution 0.4mm, 1 shell, 27924 actual extrude moves):
# this formula predicts ~27573, well within a small margin. Every point is
# then walked AGAIN by the probe-slope check below (each with its own ring of
# field samples), so the budget must be checked before either runs, not after
# either one hangs.
_SURFACE_MAX_POINTS = 2_000_000


def _check_surface_budget(radius, line_width, resolution, shells):
    """Reject a surface design whose point count would blow up, with a clear
    reason, before any generation or slope-checking work is done."""
    if resolution <= 0:
        raise ValueError("surface resolution must be positive")
    if line_width <= 0:
        raise ValueError("line width must be positive")
    approx_points = math.pi * radius * radius / (line_width * resolution)
    total = approx_points * max(shells, 1)
    if total > _SURFACE_MAX_POINTS:
        raise ValueError(
            "surface design is too large: an estimated %d points (radius "
            "%.1f mm / line_width %.3f mm x %d shells) exceeds the export "
            "limit of %d. Reduce the radius or shell count."
            % (int(total), radius, line_width, shells, _SURFACE_MAX_POINTS))


def _fmt_small_mm(v: float) -> str:
    """Format a small millimetre (or mm/mm slope) figure so a genuinely
    nonzero value never prints as the misleading "0.00" -- %.2f rounds
    anything under 0.005 to that, which reads as self-contradictory right
    next to a hard rejection ("would ride 0.00 mm above its clearance
    limit"). %.3f still rounds a sub-0.0005 violation to "0.000", so
    anything under 0.001 gets an honest phrase instead of a number that
    still looks like zero. Used only for _check_probe_slope's error message;
    the check's own threshold (material_z > limit, strict >) is unchanged.
    """
    if 0.0 < v < 0.001:
        return "less than 0.001"
    return "%.3f" % v


def _check_probe_slope(profile, field, base_pts, z_offset, shells, layer_height):
    """Refuse a conformal shell whose local slope the trailing probe cannot clear.

    Unlike the parametric vase's wave amplitude (bounded machine-wide by
    profile.z_amp_max / amp_ceiling() -- a small wiggle riding a big cylinder),
    a surface spiral's Z *is* the height field: it can rise and fall by many mm
    over a short XY run. The inductive probe rides at a fixed offset from the
    nozzle (profile.probe_dx, profile.probe_dy), body bottom profile.probe_clearance
    above the nozzle tip, keep-out radius profile.probe_radius. Descending a
    dome (or any steep field), the probe can pass directly over material well
    above the nozzle's own current height -- a physical collision risk during
    printing, not just during bed leveling.

    Every millimetre figure used here (probe_dx/dy, probe_clearance,
    probe_radius) comes from the selected PrinterProfile, never a literal, so
    a probe-less printer (has_probe=False) is skipped entirely and a printer
    with a different clearance gets a correctly-scaled ceiling of its own --
    never the Trident's.

    DELIBERATELY CONSERVATIVE: this assumes material exists wherever the
    height field is *defined* near the probe's swept centre, not only where
    the spiral has actually already deposited a bead by that point in the
    toolpath. That can only over-reject (flag something a print-order-aware
    model would pass) -- it can never under-reject, because "assume the whole
    neighbourhood is already printed" is a superset of whatever is actually
    there at any real moment in time.

    GUESS, NOT PRINT-TESTED: unlike z_amp_max (revised down after an actual
    probe strike on this machine), this specific slope-rejection threshold has
    not itself been validated by a real print. A pass here means "consistent
    with the same geometry that governs the physical probe", not "proven safe".

    Refuses (raises ValueError) rather than warning-and-continuing -- that is
    the explicit, deliberate choice for this check.
    """
    if not profile.has_probe or profile.probe_radius <= 0:
        return
    p_rad = profile.probe_radius
    p_dx, p_dy = profile.probe_dx, profile.probe_dy
    p_clear = profile.probe_clearance

    # Sample the neighbourhood the probe body sweeps using the SPIRAL'S OWN
    # sample points, not a hand-picked ring: base_pts already tile the whole
    # disk at the print's real resolution (turns spaced line_width apart,
    # stepped ~resolution mm along each turn), so reusing them is both denser
    # and cheaper than evaluating field() again at made-up offsets. This
    # matters for fields with fast ANGULAR variation (saddle flips sign every
    # 90 degrees) -- an earlier version of this check sampled a coarse 2-ring,
    # 8-angle pattern around the probe centre and missed a saddle peak that
    # analyze_gcode's own independent re-check then caught for real (probe
    # collision, not merely a slope warning). Bucketing the spiral's own
    # points into PCELL-sized cells and keeping each cell's max field value
    # mirrors analyze.py's probe keep-out grid (PCELL coarse cells, worst-
    # value-per-cell, a p_cells x p_cells window with a circular distance
    # test -- see analyze.py around line 131-136 and 305-322) -- except keyed
    # on the height FIELD (defined disk-wide, independent of print order)
    # rather than "material already printed by this point in time", which is
    # exactly the deliberate over-conservatism this check requires.
    PCELL = 4.0
    cell_max: dict = {}
    fvals = [0.0] * len(base_pts)
    for i, (x, y) in enumerate(base_pts):
        fv = field(x, y)
        fvals[i] = fv
        key = (round(x / PCELL), round(y / PCELL))
        if fv > cell_max.get(key, -1e30):
            cell_max[key] = fv

    p_cells = int(math.ceil(p_rad / PCELL)) + 1
    reach2 = (p_rad + PCELL * 0.71) ** 2

    # Evaluated at the top shell (the last one printed, i.e. tallest nozzle
    # path) per the spec this check implements.
    top_offset = max(0, shells - 1) * layer_height
    for (x, y), fv in zip(base_pts, fvals):
        nozzle_z = z_offset + fv + top_offset
        limit = nozzle_z + p_clear
        pcx, pcy = x + p_dx, y + p_dy
        gx, gy = round(pcx / PCELL), round(pcy / PCELL)
        worst = -1e30
        for cxx in range(gx - p_cells, gx + p_cells + 1):
            for cyy in range(gy - p_cells, gy + p_cells + 1):
                cval = cell_max.get((cxx, cyy))
                if cval is None or cval <= worst:
                    continue
                ddx = cxx * PCELL - pcx
                ddy = cyy * PCELL - pcy
                if ddx * ddx + ddy * ddy <= reach2:
                    worst = cval
        if worst <= -1e29:
            continue  # no sampled material anywhere near the probe centre
        material_z = z_offset + worst
        if material_z > limit:
            radius_here = math.hypot(x, y)
            overshoot = material_z - limit
            slope = overshoot / p_rad
            raise ValueError(
                "Surface too steep for this printer's probe: at radius "
                "%.1f mm from the surface centre, the trailing probe (offset "
                "%.1f/%.1f mm, %.1f mm keep-out radius, %.2f mm body "
                "clearance) would ride %s mm above its clearance limit -- "
                "local slope %s mm/mm across the probe's reach. Reduce "
                "amplitude, shrink the affected radius, or choose a "
                "shallower surface."
                % (radius_here, p_dx, p_dy, p_rad, p_clear,
                   _fmt_small_mm(overshoot), _fmt_small_mm(slope)))


def generate_surface_design(body):
    """mode=surface -- non-planar conformal shell over a height field.

    Mirrors generate_design's structure (profile resolution via _get_profile,
    writer construction, the progress side-channel, analyze_gcode
    re-verification, and the same gcode/report/issues/stats/filename return
    shape) but drives build_surface_spiral instead of build_continuous_spiral.
    See generate.py's ``--surface`` CLI wiring (around line 378) for the
    reference this mirrors.
    """
    surface_name = str(body.get("surface", "dome"))
    valid_surfaces = surf.PARAMETRIC | {"stl"}
    if surface_name not in valid_surfaces:
        raise ValueError(
            "unknown surface '%s', expected one of %s"
            % (surface_name, sorted(valid_surfaces)))

    # layer_height/print_speed/line_width: surface mode is not reachable from
    # the current viewer UI (no "surface" mode selector in index.html -- it
    # is an API/CLI-only mode), but these are the SAME request fields
    # generate_design's #d-lh/#d-speed/#d-lwoverride bind, so the same ranges
    # apply here too rather than leaving this mode's own copy of them as the
    # one path a raw client can still push arbitrarily far.
    layer_height = _num(body, "layer_height", 0.30,
                        LAYER_HEIGHT_MIN, LAYER_HEIGHT_MAX, reject_nonpositive=True)
    line_width = body.get("line_width", None)
    if line_width is not None:
        line_width = _num(body, "line_width", 0.0,
                          LINE_WIDTH_MIN, LINE_WIDTH_MAX, reject_nonpositive=True)
    print_speed = _num(body, "print_speed", 40.0,
                       PRINT_SPEED_MIN, PRINT_SPEED_MAX, reject_nonpositive=True)
    filament = body.get("filament", None)

    surface_amp = _num(body, "surface_amp", 5.0, None, None)
    surface_wavelength = _given(body, "surface_wavelength", 20.0)
    surface_shells = _num(body, "surface_shells", 1, 1, 20, kind=int)
    # radius: no upper clamp -- same reasoning as generate_design's radius.
    radius = _dim(body, "radius", 32.0)
    surface_scale = max(0.01, min(_given(body, "surface_scale", 1.0), 100.0))

    profile = _get_profile(body)

    # Sane-range clamps (never trust the client), resolved against THIS
    # printer -- surface_amp is bounded by the machine's own Z travel
    # (profile.z_max), not by z_amp_max: unlike the vase's wave amplitude,
    # this is the field's total excursion, not a dip below already-printed
    # material, so it is z_max (top-of-print ceiling, also re-checked inside
    # build_surface_spiral) and the probe-slope check below -- not
    # amp_ceiling() -- that bound this generator's safety.
    surface_amp = max(0.0, min(surface_amp, profile.z_max))
    surface_wavelength = max(1.0, min(surface_wavelength, 1000.0))

    nozzle = profile.nozzle_diameter
    lw = round(nozzle * 1.125, 3) if line_width is None else float(line_width)

    writer_kwargs = dict(
        profile=profile,
        line_width=lw,
        layer_height=layer_height,
        print_speed=print_speed,
        first_layer_speed=18.0,
    )
    if filament:
        from trident_gcode.orca import FilamentSettings
        # See generate_design()'s copy of this block for why there is no
        # try/except KeyError re-raise here: propagate the original
        # plain-message KeyError unchanged.
        fs = FilamentSettings.from_orca(str(filament))
        writer_kwargs.update(fs.writer_kwargs())

    # Applied AFTER the filament merge, same reasoning as generate_design: the
    # user's explicit override must win over the filament's own default.
    nozzle_temp = _parse_nozzle_temp(body, profile)
    if nozzle_temp is not None:
        writer_kwargs["nozzle_temp"] = nozzle_temp
    bed_temp = _parse_bed_temp(body, profile)
    if bed_temp is not None:
        writer_kwargs["bed_temp"] = bed_temp
    # Retraction / travel overrides -- same placement/reasoning as
    # generate_design()'s copy of this block.
    retraction_length = _parse_retraction_length(body)
    if retraction_length is not None:
        writer_kwargs["retraction_length"] = retraction_length
    retraction_speed = _parse_retraction_speed(body)
    if retraction_speed is not None:
        writer_kwargs["retraction_speed"] = retraction_speed
    unretract_speed = _parse_unretract_speed(body)
    if unretract_speed is not None:
        writer_kwargs["unretract_speed"] = unretract_speed
    # Wipe on retract: only turned on when the client explicitly asks for it
    # (a real boolean default-OFF checkbox, same "absence is a real value"
    # contract as mesh_base_enable_support) -- distance/before-wipe overrides
    # are otherwise inert on their own (GcodeWriter.wipe_enabled defaults
    # False), matching every other optional override's "untouched control
    # changes nothing" guarantee.
    if body.get("wipe_enabled"):
        writer_kwargs["wipe_enabled"] = True
        wipe_distance = _parse_wipe_distance(body)
        if wipe_distance is not None:
            writer_kwargs["wipe_distance"] = wipe_distance
        retract_before_wipe = _parse_retract_before_wipe(body)
        if retract_before_wipe is not None:
            writer_kwargs["retract_before_wipe"] = retract_before_wipe
    travel_clearance = _parse_travel_clearance(body)

    # Resolve the height field. STL comes from the shared mesh cache the
    # mesh_texture path also uses; radius then comes from the mesh's own
    # footprint (surface_from_stl) exactly like generate.py's CLI wiring --
    # a user-supplied radius is not meaningful for a draped mesh and is
    # discarded in favour of the mesh's real extent.
    if surface_name == "stl":
        mesh_id = body.get("mesh_id")
        if not mesh_id:
            raise ValueError("mesh_id is required for surface=stl")
        entry = _mesh_cache_get(body.get("_session"), mesh_id)
        if entry is None:
            raise KeyError(
                "mesh_id not found (upload may have expired) - re-upload the STL")
        field, radius = surf.surface_from_stl(entry["tris"], scale=surface_scale)
    else:
        field = surf.make_parametric(surface_name, surface_amp, radius, surface_wavelength)

    # Spiral sampling pitch. Now client-settable (it was fixed at 0.4), but
    # still server-clamped: too fine a resolution is a point-count blowup,
    # which _check_surface_budget below is what actually bounds.
    resolution = max(0.1, min(_num_or_zero(body, "resolution", float) or 0.4, 2.0))
    _check_surface_budget(radius, lw, resolution, surface_shells)

    # Adhesion package. Conformal shells used to start as a bare spiral on
    # bare glass -- no squish, no base, no brim -- which is the one mode in
    # this app that shipped with nothing holding the first layer down. Every
    # clamp below is the SAME expression the parametric path uses, so the two
    # cannot drift into disagreeing about what a given request means.
    # base_layers/brim ranges here are WIDER than #d-base/#d-brim's 0-3/0-5
    # (generate_design's shared control ids), deliberately: surface mode is
    # not reachable from the current viewer UI at all (no "surface" option in
    # index.html's mode selector -- API/CLI-only), so there is no UI clamp to
    # mirror or tighten to for these two fields specifically. Left at their
    # own existing sane ceiling rather than invented-to-match a control this
    # mode's requests never actually go through.
    surf_base_layers = _given(body, "base_layers", 0, int)
    if str(body.get("bottom", "solid")) == "open":
        surf_base_layers = 0
    surf_base_layers = max(0, min(surf_base_layers, 10))
    surf_brim = max(0, min(_given(body, "brim", 0, int), 20))
    surf_base_style = str(body.get("base_style", "spiral"))
    if surf_base_style not in ("spiral", "concentric"):
        surf_base_style = "spiral"
    _flh_s = max(0.0, _num(body, "first_layer_height", 0.0, None, None))
    if _flh_s > 0:
        surf_squish = min(max(_flh_s / max(layer_height, 1e-6), 0.5), 1.0)
    else:
        surf_squish = _num(body, "squish", 1.0, 0.5, 1.0)
    surf_spacing = _num(body, "first_layer_spacing_factor", 1.0, 0.8, 1.5)
    surf_first_flow = max(0.5, min(_given(body, "first_layer_flow", 1.0), 2.0))

    writer = GcodeWriter(**writer_kwargs)

    # One implementation of the geometry, shared with the generator itself
    # (surface_spiral.surface_spiral_geometry). This used to be a hand-copied
    # transcription of the generator's base-points/z-offset math -- with an
    # adhesion package in play that arithmetic moves, and a pre-flight check
    # that has drifted from the toolpath it is supposed to be checking proves
    # nothing. It raises on the same bad input the builder would refuse, so
    # this check can never accept something the builder then rejects.
    geom = surface_spiral_geometry(
        writer, field, radius,
        shells=surface_shells,
        resolution=resolution,
        first_layer_z=None,
        first_layer_squish=surf_squish,
        base_layers=surf_base_layers,
        brim_loops=surf_brim,
    )
    base_pts = geom["base_pts"]

    _check_probe_slope(profile, field, base_pts, geom["z_offset"],
                       surface_shells, writer.layer_height)

    # Progress side-channel (publish-only, for /api/generate_stream) -- same
    # publish-only pattern as generate_design: a no-op unless the streaming
    # endpoint attached a dict via body["_progress"].
    _progress = body.get("_progress")
    if _progress is not None:
        _progress["writer"] = writer
        _progress["total"] = int(len(base_pts) * surface_shells) + 200
        _progress["stage"] = "toolpath"

    report = build_surface_spiral(
        writer, field, radius,
        shells=surface_shells,
        resolution=resolution,
        # None, never writer.layer_height: an explicit first_layer_z OVERRIDES
        # the squish-derived height, so passing one silently disables the
        # squish this request just asked for.
        first_layer_z=None,
        first_layer_squish=surf_squish,
        first_layer_spacing_factor=surf_spacing,
        first_layer_flow=surf_first_flow,
        base_layers=surf_base_layers,
        brim_loops=surf_brim,
        base_style=surf_base_style,
        travel_z_clearance=travel_clearance,
    )

    gcode_text = writer.text()

    # Re-check the generated G-code against the machine (independent
    # verification), same as generate_design.
    if _progress is not None:
        _progress["stage"] = "verify"
        _progress["verify_total"] = gcode_text.count("\n")
    fd, tmp_path = tempfile.mkstemp(suffix=".gcode")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(gcode_text)
        analysis = analyze_gcode(tmp_path, profile, _progress=_progress)
        report_text = format_report(analysis, profile)
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass

    issues_extra = []
    if profile.has_probe and profile.probe_radius > 0:
        issues_extra.append(
            "Probe-slope check passed (probe offset %.1f/%.1f mm, clearance "
            "%.2f mm, keep-out radius %.1f mm). GUESS, NOT PRINT-TESTED: this "
            "ceiling is derived from probe geometry, not from an actual probe "
            "strike the way z_amp_max was -- treat a pass as consistent with "
            "the probe's geometry, not as a proven-safe claim."
            % (profile.probe_dx, profile.probe_dy, profile.probe_clearance,
               profile.probe_radius))

    issues_extra.extend(_writer_issues(writer, {}))
    report_text = _append_extra_issues(report_text, issues_extra)
    stats = {
        "moves": analysis.moves,
        "extrude_moves": analysis.extrude_moves,
        "height_mm": round(analysis.height, 1),
        "footprint_mm": [round(analysis.footprint[0], 1), round(analysis.footprint[1], 1)],
        "filament_m": round(analysis.filament_mm / 1000.0, 2),
        "est_time_s": round(analysis.est_time_s, 1),
        "max_z_rate": round(analysis.max_z_rate, 1),
        "max_flow": round(analysis.max_flow, 1),
        "probe_hits": analysis.probe_hits,
        "unsupported_moves": analysis.unsupported_moves,
        "top_z_mm": report.get("top_z_mm"),
        "shells": report.get("shells"),
        "footprint_radius_mm": report.get("footprint_radius_mm"),
        "fan_min_pct": (round(analysis.min_fan_speed * 100) if analysis.min_fan_speed is not None else None),
        "fan_max_pct": (round(analysis.max_fan_speed * 100) if analysis.max_fan_speed is not None else None),
        # Adhesion package, reported so the panel can state what actually got
        # printed under the shell rather than leaving the user to infer it.
        "surface_base_layers": report.get("base_layers"),
        "surface_brim_loops": report.get("brim_loops"),
        "surface_base_style": report.get("base_style"),
        "surface_first_layer_z_mm": report.get("first_layer_z_mm"),
        "surface_shell_floor_z_mm": report.get("shell_floor_z_mm"),
        "surface_resolution_mm": report.get("resolution_mm"),
    }

    filename = "design_surface_%s_%dmm.gcode" % (
        _clean_shape(surface_name), int(round(report.get("top_z_mm") or 0)))

    return {
        "gcode": gcode_text,
        "report": report_text,
        "issues": list(analysis.issues) + issues_extra,
        # Same issues, carrying severity + the control to jump to. The
        # flat array above stays strings for every existing reader.
        "issues_detail": _issues_detail(analysis.issues, issues_extra),
        "stats": stats,
        "filename": filename,
    }


# --------------------------------------------------------------------------
# Core: mesh_texture mode -- contour stack from an uploaded STL + profile spiral.
# --------------------------------------------------------------------------
def generate_mesh_texture_design(body):
    mesh_id = body.get("mesh_id")
    if not mesh_id:
        raise ValueError("mesh_id is required for mode=mesh_texture")
    entry = _mesh_cache_get(body.get("_session"), mesh_id)
    if entry is None:
        raise KeyError("mesh_id not found (upload may have expired) - re-upload the STL")

    # scale: no dedicated UI control of its own for mesh_texture's stack
    # (mesh_base_scale, the HYBRID base's scale, is a different field -- see
    # _parse_mesh_hybrid_params) but #mesh-scale mirrors it 1:1 in the panel,
    # so the same [0.1, 10] range applies.
    scale = _num(body, "scale", 1.0, MESH_SCALE_MIN, MESH_SCALE_MAX,
                reject_nonpositive=True)
    # Read only to compare against the actual printed height below and warn
    # if they disagree -- this mode's print height is ALWAYS the mesh's own
    # height (stack_from_mesh slices exactly maxz-minz), never this field.
    # The Design tab's Height control still shows and accepts a value because
    # it is shared with every other mode; leaving it live-but-inert here with
    # no signal is what let a user's 5mm mounting bracket silently produce a
    # 5mm print while the panel still read "Height: 60mm". Absent/0/non-numeric
    # keeps its existing "mesh's own height" semantics -- handled below, not
    # through _num, since 0 and "missing" are both meaningful here (unlike
    # every other height field in this file).
    requested_height = body.get("height")
    layer_height = _num(body, "layer_height", 0.30,
                        MESH_LAYER_HEIGHT_MIN, MESH_LAYER_HEIGHT_MAX,
                        reject_nonpositive=True)
    points_per_turn = _num(body, "points_per_turn", 240,
                           POINTS_PER_TURN_MIN, POINTS_PER_TURN_MAX, kind=int)
    line_width = body.get("line_width", None)
    if line_width is not None:
        line_width = _num(body, "line_width", 0.0,
                          LINE_WIDTH_MIN, LINE_WIDTH_MAX, reject_nonpositive=True)
    base_layers = _num(body, "base_layers", 2, BASE_LAYERS_MIN, BASE_LAYERS_MAX, kind=int)
    if str(body.get("bottom", "solid")) == "open":
        base_layers = 0
    brim = _num(body, "brim", 0, BRIM_MIN, BRIM_MAX, kind=int)
    # First-layer height (mm) takes precedence over the raw squish factor:
    # lower first layer = bead pressed harder into the plate = firmer grip.
    # A negative value is treated as absent (0), same as generate_design.
    _flh = max(0.0, _num(body, "first_layer_height", 0.0, None, None))
    if _flh > 0:
        squish = min(max(_flh / max(layer_height, 1e-6), 0.5), 1.0)
    else:
        squish = _num(body, "squish", 0.75, 0.5, 1.0)
    spacing_factor = _num(body, "first_layer_spacing_factor", 1.25, 0.8, 1.5)
    filament = body.get("filament", None)
    print_speed = _num(body, "print_speed", 40.0,
                       PRINT_SPEED_MIN, PRINT_SPEED_MAX, reject_nonpositive=True)

    # Radial surface texture (probe-safe: displaces radius, never Z).
    pattern = _pattern_name(body)
    pattern_amp = _num(body, "pattern_amp", 1.0, 0.0, 4.0)
    pattern_waves = _num(body, "pattern_waves", 12,
                         PATTERN_WAVES_MIN, PATTERN_WAVES_MAX, kind=int)
    pattern_bands = _num(body, "pattern_bands", 6.0,
                         PATTERN_BANDS_MIN, PATTERN_BANDS_MAX)
    pattern_twist = _num(body, "pattern_twist", 0.0,
                         PATTERN_TWIST_MIN, PATTERN_TWIST_MAX)
    pattern_phase = _num(body, "pattern_phase", 0.0, None, None)
    pattern_fade_in = _num(body, "pattern_fade_in", 0.10, 0.0, 0.5)
    pattern_fade_out = _num(body, "pattern_fade_out", 0.0, 0.0, 0.5)
    pattern_alternate = bool(body.get("pattern_alternate", False))

    z_waves = _num(body, "z_waves", 5, Z_WAVES_MIN, Z_WAVES_MAX, kind=int)
    z_twist = _num(body, "z_twist", 0.0, Z_TWIST_MIN, Z_TWIST_MAX)
    xy_twist = _num(body, "xy_twist", 0.0, XY_TWIST_MIN, XY_TWIST_MAX)

    # Symmetry-breaking: leaning spine + elliptical cross-section. Same
    # clamps as generate_design()'s copy of this block -- ovality and the
    # spine are affine transforms (scale / translate) applied to the wall
    # point AFTER it is computed, so they need no assumption that the
    # underlying contour is star-convex and apply cleanly to a mesh-derived
    # contour stack (see build_profile_spiral).
    spine_mm = _num(body, "spine_mm", 0.0, 0.0, 20.0)
    spine_deg = _num(body, "spine_deg", 0.0, None, None)
    ovality = _num(body, "ovality", 0.0, -0.4, 0.4)
    spine_offset = None
    if spine_mm > 0.0:
        _sc = math.cos(math.radians(spine_deg))
        _ss = math.sin(math.radians(spine_deg))
        spine_offset = lambda t: (t * spine_mm * _sc, t * spine_mm * _ss)

    # Asymmetric control cage: reuses _parse_cage (identical [0.5, 1.5] clamp
    # to the parametric path). build_profile_spiral applies it as a per-point
    # radial scale about the origin, sampled at the ring-index angle -- no
    # star-convexity assumption needed (unlike base_fill's disk paver).
    cage = _parse_cage(body.get("cage"))

    # Resolved before amp_fn below: the amplitude ceiling is derived from the
    # selected machine's own z_amp_max (amp_ceiling()), so the profile must be
    # in scope first.
    profile = _get_profile(body)

    amp_profile = _curve(body, "amp_profile", [[0, 0.0], [1, 0.0]])
    amp_fn = _make_interp(amp_profile, 0.0, amp_ceiling(profile))
    # Server-side clamp tighter than the writer's hard [0.5, 2.0] line_width
    # override band -- see generate_design()'s width_fn for the rationale.
    width_profile = _curve(body, "width_profile", [[0, 1.0], [1, 1.0]])
    width_fn = _make_interp(width_profile, 0.6, 1.8)

    tris = entry["tris"]
    if scale != 1.0:
        tris = [tuple((vx * scale, vy * scale, vz * scale) for (vx, vy, vz) in t)
                for t in tris]

    # Height applies HERE too, not just to the parametric wall. This mode used
    # to slice the mesh over its own maxz-minz and ignore the field outright,
    # so a 5mm mount could only ever print 5mm tall no matter what the Design
    # tab said -- the field was inert and (worse, after a later change) shown
    # greyed out, which read as the app overriding a number the user had
    # deliberately set.
    #
    # Honouring it as a Z STRETCH of the mesh, rather than as "build a taller
    # wall on top", is what keeps this mode's own contract: the wall traces
    # THIS mesh's outline at every height. Stretching keeps every cross-section
    # the user can see in the draft -- the silhouette at a given fraction of
    # the height is unchanged -- and only re-spaces them, so the printed object
    # is recognisably the same model at the height that was asked for. X and Y
    # are untouched: Scale (the mesh panel's own control) owns those, and
    # quietly widening a part because someone raised its height would be its
    # own surprise.
    #
    # Absent/0/non-numeric height leaves the mesh exactly as it is, which is
    # the pre-existing behaviour byte-for-byte.
    _z_stretch = None
    _zmin = min((v[2] for t in tris for v in t), default=0.0)
    _mesh_h = max((v[2] for t in tris for v in t), default=0.0) - _zmin
    _final_h = _mesh_h
    if requested_height is not None:
        try:
            _rh = float(requested_height)
        except (TypeError, ValueError):
            _rh = None
        if _rh is not None and math.isfinite(_rh) and _rh > 0.0:
            if _rh < SIZE_FLOOR_MM:
                raise ValueError(
                    "height must be at least %g mm (or 0 to keep the mesh's "
                    "own height)" % SIZE_FLOOR_MM)
            if _mesh_h > 1e-9 and abs(_rh - _mesh_h) > 1e-9:
                _z_stretch = _rh / _mesh_h
                _final_h = _rh

    # Refuse an impossible height BEFORE slicing, which costs triangles x
    # layers in time and memory. A lower bound only: build_profile_spiral's
    # own top-Z check still runs, and nothing it would accept is refused here.
    # Deforming point edits can move points down in Z, hence the extra margin.
    _margin = 2.0 * layer_height + amp_ceiling(profile)
    if any(x is not None for x in _parse_point_edit_specs(body)[2:]):
        _margin += FFD_MAX_MM + 12.0 * layer_height
    if _final_h - _margin > profile.z_max:
        raise ValueError(
            "Print height %.1f exceeds Z max %.1f. Reduce height or layer count."
            % (_final_h, profile.z_max))
    _n_layers = max(1, int(round(_final_h / layer_height)))
    if _n_layers * points_per_turn > _EXPORT_MAX_VERTICES:
        raise ValueError(
            "design is too large: %d layers x %d points per turn (limit %d "
            "points). Reduce height, or raise layer height."
            % (_n_layers, points_per_turn, _EXPORT_MAX_VERTICES))
    if _z_stretch is not None:
        tris = [tuple((vx, vy, _zmin + (vz - _zmin) * _z_stretch)
                      for (vx, vy, vz) in t)
                for t in tris]

    contours = stack_from_mesh(tris, layer_height, points_per_turn)
    heights = [layer_height * (i + 0.5) for i in range(len(contours))]

    # Point Edit Modifier stack (FFD / Smooth / Radial Push, gated by Mask /
    # Protection): _point_edits_on_contours already applies the whole stack
    # to an arbitrary contour stack for the STL export path -- reused as-is
    # here, with the SAME clamps (_parse_point_* helpers), so the mesh
    # G-code path can never accept a looser edit than the parametric wall or
    # the STL export. Returns the contours unchanged (still 2-tuple (x, y))
    # when no deforming modifier is active; otherwise 3-tuple (x, y, z)
    # rings that build_profile_spiral below reads as a per-point Z override.
    contours = _point_edits_on_contours(body, contours, heights, points_per_turn)

    # Line width: default like generate.py (~1.125x a 0.4 nozzle, rounded).
    nozzle = profile.nozzle_diameter
    if line_width is None:
        lw = round(nozzle * 1.125, 3)
    else:
        lw = float(line_width)

    writer_kwargs = dict(
        profile=profile,
        line_width=lw,
        layer_height=layer_height,
        print_speed=print_speed,
        first_layer_speed=18.0,
    )
    if filament:
        from trident_gcode.orca import FilamentSettings
        # See generate_design()'s copy of this block for why there is no
        # try/except KeyError re-raise here: propagate the original
        # plain-message KeyError unchanged.
        fs = FilamentSettings.from_orca(str(filament))
        writer_kwargs.update(fs.writer_kwargs())

    # Applied AFTER the filament merge: fs.writer_kwargs() carries its own
    # nozzle_temp/bed_temp, which would otherwise silently clobber an explicit
    # user override. The user's choice must win over the filament's default.
    nozzle_temp = _parse_nozzle_temp(body, profile)
    if nozzle_temp is not None:
        writer_kwargs["nozzle_temp"] = nozzle_temp
    bed_temp = _parse_bed_temp(body, profile)
    if bed_temp is not None:
        writer_kwargs["bed_temp"] = bed_temp
    # Retraction / travel overrides -- same placement/reasoning as
    # generate_design()'s copy of this block.
    retraction_length = _parse_retraction_length(body)
    if retraction_length is not None:
        writer_kwargs["retraction_length"] = retraction_length
    retraction_speed = _parse_retraction_speed(body)
    if retraction_speed is not None:
        writer_kwargs["retraction_speed"] = retraction_speed
    unretract_speed = _parse_unretract_speed(body)
    if unretract_speed is not None:
        writer_kwargs["unretract_speed"] = unretract_speed
    # Wipe on retract: only turned on when the client explicitly asks for it
    # (a real boolean default-OFF checkbox, same "absence is a real value"
    # contract as mesh_base_enable_support) -- distance/before-wipe overrides
    # are otherwise inert on their own (GcodeWriter.wipe_enabled defaults
    # False), matching every other optional override's "untouched control
    # changes nothing" guarantee.
    if body.get("wipe_enabled"):
        writer_kwargs["wipe_enabled"] = True
        wipe_distance = _parse_wipe_distance(body)
        if wipe_distance is not None:
            writer_kwargs["wipe_distance"] = wipe_distance
        retract_before_wipe = _parse_retract_before_wipe(body)
        if retract_before_wipe is not None:
            writer_kwargs["retract_before_wipe"] = retract_before_wipe
    travel_clearance = _parse_travel_clearance(body)

    writer = GcodeWriter(**writer_kwargs)

    # Progress side-channel (publish-only, for /api/generate_stream) -- same
    # mechanism and same no-op-when-absent guarantee as generate_design()'s
    # copy of this block above. contours is already built at this point, so
    # the wall-line estimate uses the real layer count instead of guessing it.
    _progress = body.get("_progress")
    if _progress is not None:
        _progress["writer"] = writer
        _progress["total"] = points_per_turn * max(len(contours), 1) + 27623
        _progress["stage"] = "toolpath"

    # pt[0]/pt[1] rather than unpacking (x, y) directly: point edits above
    # may have widened each ring's points to 3-tuple (x, y, z).
    mesh_radius = (max(math.hypot(pt[0], pt[1]) for c in contours for pt in c)
                   if contours else None)
    loop_spec = _parse_loop_spec(body, profile, radius=mesh_radius)
    overhang_flow_k = _num(body, "overhang_flow_k", 0.0, 0.0, 1.0)
    fan_overhang_min, fan_overhang_max = _parse_overhang_fan(body)
    fan_off_layers = max(0, min(_num_or_zero(body, "fan_off_layers", int), 50))

    report = build_profile_spiral(
        writer, contours, heights,
        points_per_turn=points_per_turn,
        z_amp=1.0,
        z_waves=z_waves,
        z_twist_turns=z_twist,
        z_amp_ramp=0.0,
        z_amp_envelope=amp_fn,
        r_pattern=pattern,
        r_amp=pattern_amp,
        r_waves=pattern_waves,
        r_bands=pattern_bands,
        r_twist_turns=pattern_twist,
        r_phase=pattern_phase,
        r_fade_in=pattern_fade_in,
        r_fade_out=pattern_fade_out,
        r_alternate=pattern_alternate,
        xy_twist_turns=xy_twist,
        cage=cage,
        ovality=ovality,
        spine_offset=spine_offset,
        first_layer_squish=squish,
        first_layer_spacing_factor=spacing_factor,
        base_layers=base_layers,
        brim_loops=brim,
        loop_spec=loop_spec,
        overhang_flow_k=overhang_flow_k,
        fan_overhang_min=fan_overhang_min,
        fan_overhang_max=fan_overhang_max,
        fan_off_layers=fan_off_layers,
        width_callback=width_fn,
        travel_z_clearance=travel_clearance,
    )

    gcode_text = writer.text()

    if _progress is not None:
        _progress["stage"] = "verify"
        # Same denominator as generate_design()'s copy of this block: exact,
        # cheap, and gives analyze_gcode's progress counter something to
        # divide by so the bar can advance during verification too.
        _progress["verify_total"] = gcode_text.count("\n")
    fd, tmp_path = tempfile.mkstemp(suffix=".gcode")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(gcode_text)
        analysis = analyze_gcode(tmp_path, profile, _progress=_progress)
        report_text = format_report(analysis, profile)
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass

    # Empirical print-quality check: peak wall slope = amp*waves/(radius*sil).
    # pt[0]/pt[1] rather than unpacking (x, y): the bottom ring may be a
    # 3-tuple (x, y, z) after point edits above. Ceiling is this machine's
    # own quality_slope_max (slope_ceiling()), not a constant -- see the
    # generate_design() copy of this check for the full rationale.
    # The NARROWEST point of the bottom ring, with the cage and ovality the
    # wall generator applies on top of it.
    bottom_radius = (min(math.hypot(pt[0], pt[1]) for pt in contours[0])
                      if contours else 1.0)
    if cage:
        bottom_radius *= min(v for row in cage for v in row)
    bottom_radius *= 1.0 - abs(ovality)
    slope_limit = slope_ceiling(profile)
    peak_slope = _peak_wave_slope(amp_fn, z_waves, lambda t: bottom_radius)
    issues_extra = []
    # Height is honoured in this mode now (see the Z-stretch above), so there
    # is nothing to decline -- but a stretch big enough to change the part's
    # proportions is worth saying out loud, because the mesh's own height is
    # no longer what comes out. Only reported past 2x/0.5x, where "this is a
    # stretched version of my model" stops being obvious from the preview.
    if _z_stretch is not None and (_z_stretch > 2.0 or _z_stretch < 0.5):
        issues_extra.append(
            "Height stretched this mesh %.1fx vertically (its own height is "
            "%.1f mm). Cross-sections are unchanged; only their spacing is."
            % (_z_stretch, (layer_height * len(contours)) / max(_z_stretch, 1e-9)))
    if peak_slope > slope_limit + 1e-9:
        issues_extra.append(_slope_exceeded_message(
            peak_slope, slope_limit, bottom_radius, z_waves, amp_ceiling(profile)))
    # Point Mask and Point Protection are GATES, not deformations (see
    # point_edit.py): they scale how strongly FFD / Smooth / Radial Push act
    # at each point. On their own there is nothing to scale, so
    # apply_point_edits (inside _point_edits_on_contours above) returns the
    # contours untouched -- byte-identical output for a modifier the user
    # switched on and configured. Same message generate_design() gives for
    # the parametric wall, so the STL path doesn't look like it silently did
    # nothing.
    (_pe_mask, _pe_protection, _pe_ffd,
     _pe_smooth, _pe_radial_push) = _parse_point_edit_specs(body)
    if ((_pe_mask is not None or _pe_protection is not None)
            and _pe_ffd is None and _pe_smooth is None
            and _pe_radial_push is None):
        _gates = []
        if _pe_mask is not None:
            _gates.append("Point Mask")
        if _pe_protection is not None:
            _gates.append("Point Protection")
        issues_extra.append(
            " and ".join(_gates)
            + (" only scale" if len(_gates) > 1 else " only scales")
            + " how strongly a deforming modifier acts - with no FFD, Smooth "
            "or Radial Push enabled there is nothing to scale, so the wall "
            "was generated unchanged.")
    # build_profile_spiral takes neither base_style nor skirt_loops: it always
    # paves the disks as the Archimedean spiral and never lays a skirt (both
    # rely on a star-convex theta->radius function, which a mesh-derived
    # contour cannot guarantee -- see base_fill.py's module docstring). Report
    # the ones actually asked for.
    _mesh_dropped = []
    if str(body.get("base_style", "spiral")) == "concentric" and base_layers > 0:
        _mesh_dropped.append("concentric base style (the spiral disk was used)")
    if _num_or_zero(body, "skirt", int) > 0:
        _mesh_dropped.append("the skirt")
    if _mesh_dropped:
        issues_extra.append(
            "STL mode cannot vary the base fill or lay a skirt - "
            + ", ".join(_mesh_dropped) + " was not printed.")
    # build_profile_spiral takes r_pattern/xy_twist_turns as flat kwargs, not
    # a SpiralSpec, so it has no `zones=` to accept -- a mesh-derived contour
    # stack has no single spiral_path() call to hook the crossfade/twist
    # integral into. Report it the same way the point-edit gates and the
    # dropped base-style/skirt controls are reported above, rather than
    # silently accepting and ignoring the field.
    if body.get("zone_overrides"):
        issues_extra.append(
            "zone overrides only apply to the parametric wall (not an "
            "uploaded mesh) - ignored for this design.")
    # Radius-based speed compensation normalizes each point's local radius
    # against the design's NOMINAL radius (paths.py's radius_speed_scale).
    # A mesh-derived contour stack has no such number -- only a peak radius,
    # which would need a second full pass to compute and would still be the
    # wrong reference (see radius_speed_scale's own docstring). Rather than
    # invent one, decline it here and say so, the same way zone overrides
    # are declined just above.
    if body.get("radius_speed_comp"):
        issues_extra.append(
            "variable speed by radius only applies to the parametric wall "
            "(an uploaded mesh has no nominal radius to scale against) - "
            "ignored for this design.")
    # The OTHER planar base (a solid, Orca-sliced silhouette extrusion from
    # the BED up to hybrid_base_height, then the usual parametric wall
    # resumes) has nothing to resume onto here -- the wall in this mode IS
    # the mesh's own contour stack, sliced start to finish, with no seam ring
    # to hand off from a separate base. Reported live: a hybrid base height
    # typed in while the mesh was used to Texture the whole model produced no
    # base and no explanation ("the planar base is missing") -- the viewer
    # now hides these controls once any mesh is loaded (refreshShapeRows), so
    # this is defense in depth for a request built any other way.
    if _num_or_zero(body, "hybrid_base_height", float) > 0:
        issues_extra.append(
            "a hybrid planar base only applies to the parametric wall (not "
            "Texture the whole model) - ignored for this design.")

    issues_extra.extend(_writer_issues(writer, body))
    if loop_spec is not None and str(body.get("loop_align", "")) == "jitter":
        issues_extra.append(
            "loop align 'jitter' is not implemented and was ignored - the rows "
            "were staggered instead.")
    report_text = _append_extra_issues(report_text, issues_extra)
    stats = {
        "wave_slope": round(peak_slope, 3),
        "moves": analysis.moves,
        "extrude_moves": analysis.extrude_moves,
        "height_mm": round(analysis.height, 1),
        "footprint_mm": [round(analysis.footprint[0], 1), round(analysis.footprint[1], 1)],
        "filament_m": round(analysis.filament_mm / 1000.0, 2),
        "est_time_s": round(analysis.est_time_s, 1),
        "max_z_rate": round(analysis.max_z_rate, 1),
        "max_flow": round(analysis.max_flow, 1),
        "probe_hits": analysis.probe_hits,
        "unsupported_moves": analysis.unsupported_moves,
        "top_z_mm": report.get("top_z_mm"),
        "fan_min_pct": (round(analysis.min_fan_speed * 100) if analysis.min_fan_speed is not None else None),
        "fan_max_pct": (round(analysis.max_fan_speed * 100) if analysis.max_fan_speed is not None else None),
        "zones": 0,
    }

    filename = "design_mesh_%s_%dmm.gcode" % (_clean_shape(mesh_id), int(round(max(heights) if heights else 0)))

    return {
        "gcode": gcode_text,
        "report": report_text,
        "issues": list(analysis.issues) + issues_extra,
        # Same issues, carrying severity + the control to jump to. The
        # flat array above stays strings for every existing reader.
        "issues_detail": _issues_detail(analysis.issues, issues_extra),
        "stats": stats,
        "filename": filename,
    }


# --------------------------------------------------------------------------
# Core: surface-only export -- same design, no toolpath (no Z-waves, no loop
# fabric), turned into a watertight STL so Orca can slice it as a SOLID part.
# Mirrors generate_design()/generate_mesh_texture_design()'s parsing so the
# exported shape matches what the viewer shows, but stops at the contour
# stack instead of feeding it to a G-code generator.
# --------------------------------------------------------------------------
def _export_contours_mesh_texture(body):
    """Contour stack for mode=mesh_texture: sliced STL + radial texture only.

    xy_twist / cage / ovality / spine and the Point Edit stack do NOT apply
    here, unlike generate_mesh_texture_design (the G-code path), which now
    wires all of them through build_profile_spiral. This export path stops
    at stack_from_mesh + radial texture, so a solid STL exported from an
    xy_twist/cage/ovality/spine'd mesh design will not match the G-code
    preview -- a real gap, not mirrored intentionally; left alone here
    because solid-export parity for those knobs needs its own contour-stack
    plumbing and is out of scope for this pass.
    """
    mesh_id = body.get("mesh_id")
    if not mesh_id:
        raise ValueError("mesh_id is required for mode=mesh_texture")
    entry = _mesh_cache_get(body.get("_session"), mesh_id)
    if entry is None:
        raise KeyError("mesh_id not found (upload may have expired) - re-upload the STL")

    scale = _num(body, "scale", 1.0, MESH_SCALE_MIN, MESH_SCALE_MAX,
                reject_nonpositive=True)
    layer_height = _num(body, "layer_height", 0.30,
                        MESH_LAYER_HEIGHT_MIN, MESH_LAYER_HEIGHT_MAX,
                        reject_nonpositive=True)
    # Floor only here -- the upper bound stays _check_export_budget's own
    # explicit "points_per_turn %d exceeds the export limit" rejection below,
    # which is more informative than a silent clamp and already tested. A
    # floor is still needed: points_per_turn=0 (or negative) divides by zero
    # in the texture loop's `2*pi*j/n` below, well before that budget check
    # would otherwise catch anything.
    points_per_turn = _num(body, "points_per_turn", 240,
                           POINTS_PER_TURN_MIN, None, kind=int)

    pattern = _pattern_name(body)
    pattern_amp = _num(body, "pattern_amp", 1.0, 0.0, 4.0)
    pattern_waves = _num(body, "pattern_waves", 12,
                         PATTERN_WAVES_MIN, PATTERN_WAVES_MAX, kind=int)
    pattern_bands = _num(body, "pattern_bands", 6.0,
                         PATTERN_BANDS_MIN, PATTERN_BANDS_MAX)
    pattern_twist = _num(body, "pattern_twist", 0.0,
                         PATTERN_TWIST_MIN, PATTERN_TWIST_MAX)
    pattern_phase = _num(body, "pattern_phase", 0.0, None, None)
    pattern_fade_in = _num(body, "pattern_fade_in", 0.10, 0.0, 0.5)
    pattern_fade_out = _num(body, "pattern_fade_out", 0.0, 0.0, 0.5)
    pattern_alternate = bool(body.get("pattern_alternate", False))
    if pattern in _SITE_TEXTURE_PATTERNS:
        pattern = None
    elif pattern is not None and pattern not in _R_PATTERNS:
        raise ValueError(f"unknown pattern '{pattern}', expected one of {R_PATTERN_NAMES}")

    tris = entry["tris"]
    if scale != 1.0:
        tris = [tuple((vx * scale, vy * scale, vz * scale) for (vx, vy, vz) in t)
                for t in tris]

    # Same ceiling as the parametric path, but the height comes from the mesh's
    # own bounds -- a large `scale` on a tall STL is how this one runs away.
    (_mlo, _mhi) = mesh_bounds(tris)
    _check_export_budget(max(1, int(round((_mhi[2] - _mlo[2]) / layer_height))),
                         points_per_turn)

    contours = stack_from_mesh(tris, layer_height, points_per_turn)
    heights = [layer_height * (i + 0.5) for i in range(len(contours))]

    if pattern is not None:
        n_layers = len(contours)
        n = points_per_turn
        fn = _R_PATTERNS[pattern]
        textured = []
        for i, c in enumerate(contours):
            t = i / max(n_layers - 1, 1)
            normals = contour_normals(c)
            env = _fade_envelope(t, pattern_fade_in, pattern_fade_out)
            b = 2.0 * math.pi * pattern_bands * t
            new_c = []
            for j, (x, y) in enumerate(c):
                theta = 2.0 * math.pi * j / n
                a = pattern_waves * theta + 2.0 * math.pi * (pattern_twist * t + pattern_phase)
                if pattern_alternate and i % 2 == 1:
                    a += math.pi
                disp = pattern_amp * env * fn(a, b)
                nx, ny = normals[j]
                new_c.append((x + disp * nx, y + disp * ny))
            textured.append(new_c)
        contours = textured

    filename = "design_mesh_%s_%dmm.stl" % (_clean_shape(mesh_id), int(round(max(heights) if heights else 0)))
    return contours, heights, filename


def _export_contours_parametric(body):
    """Contour stack for the parametric path: every input that defines the WALL
    SURFACE -- shape, xy_twist, silhouette envelope, cage, radial texture,
    ovality and the leaning spine.

    xy_twist / ovality / spine are sculpting controls (the UI's "Asymmetry"
    group), not toolpath effects, so an export that dropped them would hand back
    a straight, round vase for a design the user had deliberately leaned and
    squashed. Only z_waves and loop-fabric stitching are excluded, because those
    modulate the bead path itself and have no surface to hand a solid slicer.
    """
    shape_name = str(body.get("shape", "circle"))
    # radius/height/layer_height validated (and points_per_turn floored) up
    # front, before _parse_zone_overrides or anything else below runs on
    # them -- same "fail fast, before any real work" discipline as the
    # budget check further down, and _parse_zone_overrides divides by
    # layer_height internally so it must never see a non-positive one.
    radius = _dim(body, "radius", 32.0)
    height = _dim(body, "height", 60.0)
    layer_height = _num(body, "layer_height", 0.30,
                        LAYER_HEIGHT_MIN, LAYER_HEIGHT_MAX, reject_nonpositive=True)
    # Floor only -- see _export_contours_mesh_texture's copy of this same
    # comment for why the upper bound stays _check_export_budget's own
    # rejection rather than a silent clamp.
    points_per_turn = _num(body, "points_per_turn", 240,
                           POINTS_PER_TURN_MIN, None, kind=int)
    star_points, star_depth = _parse_star(body)

    radius_profile = _curve(body, "radius_profile", [[0, 1.0], [1, 1.0]])
    radius_profile_smooth = bool(body.get("radius_profile_smooth", False))
    radius_interp = _make_smooth_interp if radius_profile_smooth else _make_interp
    radius_fn = radius_interp(radius_profile, RADIUS_SCALE_MIN, RADIUS_SCALE_MAX)

    cage = _parse_cage(body.get("cage"))

    pattern = _pattern_name(body)
    pattern_amp = _num(body, "pattern_amp", 1.0, 0.0, 4.0)
    pattern_waves = _num(body, "pattern_waves", 12,
                         PATTERN_WAVES_MIN, PATTERN_WAVES_MAX, kind=int)
    pattern_bands = _num(body, "pattern_bands", 6.0,
                         PATTERN_BANDS_MIN, PATTERN_BANDS_MAX)
    pattern_twist = _num(body, "pattern_twist", 0.0,
                         PATTERN_TWIST_MIN, PATTERN_TWIST_MAX)
    pattern_phase = _num(body, "pattern_phase", 0.0, None, None)
    pattern_fade_in = _num(body, "pattern_fade_in", 0.10, 0.0, 0.5)
    pattern_fade_out = _num(body, "pattern_fade_out", 0.0, 0.0, 0.5)
    pattern_alternate = bool(body.get("pattern_alternate", False))
    if pattern in _SITE_TEXTURE_PATTERNS:
        pattern = None
    elif pattern is not None and pattern not in _R_PATTERNS:
        raise ValueError(f"unknown pattern '{pattern}', expected one of {R_PATTERN_NAMES}")

    xy_twist = _num(body, "xy_twist", 0.0, XY_TWIST_MIN, XY_TWIST_MAX)
    # Same clamps generate_design() applies, so the exported solid can never
    # differ from the printed wall just because one path validated harder.
    spine_mm = _num(body, "spine_mm", 0.0, 0.0, 20.0)
    spine_deg = _num(body, "spine_deg", 0.0, None, None)
    ovality = _num(body, "ovality", 0.0, -0.4, 0.4)
    spine_cos = math.cos(math.radians(spine_deg))
    spine_sin = math.sin(math.radians(spine_deg))

    shape = _make_shape(shape_name, radius, star_points, star_depth)

    # Zone Overrides: same parser generate_design() uses, so the exported
    # solid can never differ from the printed wall just because one path
    # validated the request harder (see this function's own docstring).
    zone_specs, _zone_notes = _parse_zone_overrides(body.get("zone_overrides"), layer_height, height)

    # Budget-check BEFORE building anything -- stack_from_shape would otherwise
    # allocate the whole oversized stack before we could reject it. (radius/
    # height/layer_height already validated positive above.)
    _check_export_budget(max(1, int(round(height / layer_height))), points_per_turn)

    # Layer count comes from the shared stack builder so an export always has the
    # same number of rings as the print; the outlines themselves are rebuilt
    # below rather than reused, because a twisted cross-section cannot be
    # recovered from baked XY (hypot loses the shape angle).
    n_layers = len(stack_from_shape(shape, radius, height, layer_height,
                                    points_per_turn, radius_envelope=radius_fn))
    n = points_per_turn
    heights = [height * (i / max(n_layers - 1, 1)) for i in range(n_layers)]

    # Mirrors spiral_path()'s per-point order exactly: twist the sampled shape
    # angle, scale by the silhouette envelope, scale by the cage, add the radial
    # texture, then squash to an ellipse and finally translate the whole
    # cross-section for the leaning spine. Any other order changes the surface.
    fn = _R_PATTERNS[pattern] if pattern is not None else None
    contours = []
    for i in range(n_layers):
        t = i / max(n_layers - 1, 1)
        r_env = radius_fn(t)
        env = _fade_envelope(t, pattern_fade_in, pattern_fade_out)
        b = 2.0 * math.pi * pattern_bands * t
        dx = t * spine_mm * spine_cos
        dy = t * spine_mm * spine_sin
        # Zone Overrides: same twist-integral + texture-crossfade math as
        # spiral_path() (paths.py) -- see ZoneOverride's docstring for why an
        # abrupt switch is unsafe, and spiral_path()'s texture block for why
        # overlapping weights are rescaled by max(1, sum-of-weights). Twist
        # correction and the normalization are per-ring (depend only on t);
        # active zones are filtered per-ring too, points_per_turn never
        # changes which zones are live within one ring.
        zone_extra_twist = 0.0
        active_zones = []
        zone_norm = 1.0
        if zone_specs:
            for z in zone_specs:
                if z.xy_twist_turns is not None:
                    zone_extra_twist += (z.xy_twist_turns - xy_twist) * zone_twist_integral(z, t)
            active_zones = [(z, zone_weight(z, t)) for z in zone_specs]
            active_zones = [(z, w) for z, w in active_zones
                             if w > 0.0 and (z.r_pattern is not None
                                             or z.r_amp is not None
                                             or z.r_twist_turns is not None)]
            if active_zones:
                wsum = 0.0
                for _z, w in active_zones:
                    wsum += w
                if wsum > 1.0:
                    zone_norm = wsum
        # Per-zone texture-angle offset, hoisted per ring (depends only on t,
        # not on theta) -- mirrors _r_coords()'s tw*t + phase term for each
        # active zone's own r_twist_turns (None = inherit pattern_twist).
        zone_a_offs = [
            2.0 * math.pi * ((z.r_twist_turns if z.r_twist_turns is not None
                              else pattern_twist) * t + pattern_phase)
            for z, _w in active_zones
        ]
        a_off = 2.0 * math.pi * (pattern_twist * t + pattern_phase)
        ring = []
        for j in range(n):
            theta = 2.0 * math.pi * j / n
            shape_angle = theta - xy_twist * 2.0 * math.pi * t
            if zone_extra_twist != 0.0:
                shape_angle -= zone_extra_twist * 2.0 * math.pi
            r = shape(shape_angle) * r_env
            if cage is not None:
                r *= cage_scale(cage, theta, t)
            if not active_zones:
                if fn is not None:
                    a = pattern_waves * theta + a_off
                    if pattern_alternate and i % 2 == 1:
                        a += math.pi
                    r += pattern_amp * env * fn(a, b)
            else:
                a = pattern_waves * theta + a_off
                if pattern_alternate and i % 2 == 1:
                    a += math.pi
                base_w = 1.0
                add = 0.0
                for (z, w), a_off_z in zip(active_zones, zone_a_offs):
                    wn = w / zone_norm
                    base_w -= wn
                    name = z.r_pattern if z.r_pattern is not None else pattern
                    amp = z.r_amp if z.r_amp is not None else pattern_amp
                    if z.r_twist_turns is None or z.r_twist_turns == pattern_twist:
                        a_z = a
                    else:
                        a_z = pattern_waves * theta + a_off_z
                        if pattern_alternate and i % 2 == 1:
                            a_z += math.pi
                    if name:
                        add += amp * env * _r_pattern_fn(name)(a_z, b) * wn
                if fn is not None and base_w > 0.0:
                    add += pattern_amp * env * fn(a, b) * base_w
                r += add
            x = r * math.cos(theta)
            y = r * math.sin(theta)
            if ovality != 0.0:
                x *= (1.0 + ovality)
                y *= (1.0 - ovality)
            ring.append((x + dx, y + dy))
        contours.append(ring)

    filename = "design_%s_%dmm.stl" % (_clean_shape(shape_name), int(round(height)))
    return contours, heights, filename


def _point_edits_on_contours(body, contours, heights, points_per_turn):
    """Run the point-edit stack (FFD / radial push / smooth) over a contour stack.

    The modifiers are defined against the printed point stream, but that stream
    is just this contour stack walked in layer-major order, and point_edit
    recovers (theta, t) from the point INDEX via _theta_t_at() -- theta from
    i % points_per_turn, t from i / (total - 1). Flattening the rings in the
    same order therefore reproduces the exact deformation the toolpath gets,
    rather than re-deriving it and risking drift.

    Returns 3-tuple rings when anything deformed, because FFD displaces Z per
    point and a single height per ring can no longer describe the result.
    """
    mask, protection, ffd, smooth, radial_push = _parse_point_edit_specs(body)
    if ffd is None and smooth is None and radial_push is None:
        return contours                     # nothing deforming; leave (x, y) rings
    pts = [PathPoint(x=x, y=y, z=heights[i])
           for i, ring in enumerate(contours) for (x, y) in ring]
    edited = apply_point_edits(
        pts, points_per_turn, mask=mask, protection=protection,
        ffd=ffd, smooth=smooth, radial_push=radial_push,
        z_limit=_ffd_z_limit(body), closed_rings=True)
    n = points_per_turn
    return [[(p.x, p.y, p.z) for p in edited[i * n:(i + 1) * n]]
            for i in range(len(contours))]


def generate_export_stl(body):
    """Turn a design request body into watertight STL bytes.

    Everything that shapes the WALL SURFACE: shape, xy_twist, silhouette
    envelope, cage, radial texture pattern, ovality, leaning spine, and the
    point-edit modifier stack (FFD, radial push, smooth). Deliberately excludes
    non-planar Z-waves and loop-fabric stitching -- both are toolpath artifacts
    of the single-wall vase print with no meaningful surface to hand a
    solid-part slicer. When the request asks for pattern="loops" the underlying
    smooth wall surface is exported (loop fabric replaces the WALL EMISSION,
    not the wall's own outline).
    """
    mode = _request_mode(body, _EXPORT_MODES)
    if mode == "mesh_texture":
        contours, heights, filename = _export_contours_mesh_texture(body)
    else:
        contours, heights, filename = _export_contours_parametric(body)

    if len(contours) < 2:
        raise ValueError("design is too short (need at least 2 layers) to export a solid mesh")

    # The ring's OWN length, not a second independent re-read of
    # body["points_per_turn"] -- both _export_contours_* helpers already
    # resample every ring to whatever points_per_turn they actually used
    # (clamped/floored there), so re-parsing the raw body value here could
    # disagree with it (a stale/differently-clamped number) and misalign
    # apply_point_edits' index -> (theta, t) recovery, which assumes this
    # value truly is the ring length.
    contours = _point_edits_on_contours(body, contours, heights, len(contours[0]))

    tris = contours_to_mesh(contours, heights, cap_bottom=True, cap_top=True)
    data = write_binary_stl(tris, name=b"trident_export")
    return data, filename


# --------------------------------------------------------------------------
# Custom printer import/validate/save/delete/export API.
#
# The browser is never trusted: /validate and /save both run the FULL
# printer_validate pipeline from scratch on whatever JSON arrives, exactly as
# strict as the server-side parser path (/parse). Only printer_store.save_custom
# ever writes to disk, and only after that re-validation has passed.
# --------------------------------------------------------------------------
PRINTER_UPLOAD_MAX_BYTES = 2 * 1024 * 1024  # 2 MB; mirrors printer_import's own cap


def _profile_to_json(profile):
    from dataclasses import asdict
    return asdict(profile)


def _keyerror_message(e: KeyError) -> str:
    """The plain-text message of a KeyError raised with a single string arg.

    str(a_keyerror) is NOT the message -- KeyError's __str__ is repr(args[0]),
    so KeyError("Filament 'x' not found.") stringifies to the quoted, escaped
    "\"Filament 'x' not found.\"". Every KeyError this server raises for a
    user-facing reason (unknown filament, unknown mesh_id) is constructed with
    exactly one string argument, so args[0] IS the real message and needs no
    unquoting at all. Falls back to str(e) only for the (should-never-happen)
    case of a KeyError with no string args.
    """
    if e.args and isinstance(e.args[0], str):
        return e.args[0]
    return str(e)


def _issues_json(issues):
    return [{"field": i.field, "message": i.message, "severity": i.severity} for i in issues]


def _clean_meta(meta_in):
    """The only printer metadata that is kept: four display fields, type
    checked and length capped. It arrives from the browser."""
    if not isinstance(meta_in, dict):
        meta_in = {}

    def _text(key, cap):
        value = meta_in.get(key)
        return value[:cap] if isinstance(value, str) else None

    warnings = meta_in.get("warnings")
    if not isinstance(warnings, list):
        warnings = []
    return {
        "source_format": _text("source_format", 40),
        "source_file": _text("source_file", 200) or "",
        "imported_at": _text("imported_at", 40) or "",
        "warnings": [w.strip()[:300] for w in warnings[:100]
                     if isinstance(w, str) and w.strip()][:50],
    }


def _printer_entry_json(key, profile, custom, meta=None):
    meta = meta or {}
    warnings = meta.get("warnings")
    if not isinstance(warnings, list):
        warnings = []
    # loop_row_max / loop_up_max mirror _parse_loop_spec's cap/cap_row formula
    # exactly, computed here from the same loop_up_ceiling() so the client
    # never re-derives it and the two can never drift apart. Note this is
    # loop_up_ceiling, NOT amp_ceiling: the fabric is bounded by the support
    # reach as well as by the machine, while z_amp_max below stays the raw
    # machine figure the amp curve and the draft's wave clamp need.
    cap = loop_up_ceiling(profile)
    cap_row = loop_row_ceiling(profile)
    # max_nozzle_temp/max_bed_temp: computed here (mirroring the 320 C
    # absolute backstop _parse_nozzle_temp applies server-side) so the client
    # never re-derives its input "max" attribute from a hardcoded HTML value
    # and the two can never drift apart. See _parse_nozzle_temp/_parse_bed_temp.
    return {
        "key": key,
        "name": profile.name,
        "bed": [profile.bed_size_x, profile.bed_size_y],
        "z_max": profile.z_max,
        "z_amp_max": profile.z_amp_max,
        "loop_row_max": cap_row,
        "loop_up_max": cap,
        # loop_min_mm: the FLOOR of the same two ranges, served for the same
        # reason as the ceilings above -- the client scales its loop-style
        # presets into [loop_min_mm, loop_row_max] and must not carry its own
        # copy of a bound the server enforces. Capped by the machine so a
        # profile with less clearance than LOOP_MIN_MM still reports a floor at
        # or below its own ceiling instead of an inverted range.
        "loop_min_mm": min(LOOP_MIN_MM, cap_row, cap),
        "max_nozzle_temp": min(320.0, float(profile.max_nozzle_temp)),
        "max_bed_temp": float(profile.max_bed_temp),
        # max_z_velocity: the viewer's Print Stats panel flags the peak Z-rate
        # of a loaded file, and it used to compare against a bare 25.1 literal
        # in viewer.js -- the Trident's own limit, applied to every printer.
        # That is the module-constant machine limit CLAUDE.md forbids: it would
        # pass a file at 20 mm/s on a machine declaring 10. Served from the
        # profile so the client never carries a ceiling of its own.
        "max_z_velocity": float(profile.max_z_velocity),
        # max_velocity: the XY ceiling, served for exactly the same reason as
        # max_z_velocity above. The Planar base panel's speed inputs (outer
        # wall / inner wall / infill / travel / first layer) are clamped to it
        # server-side in _parse_mesh_hybrid_params -> build_process_json; the
        # client needs the number so its own "max" attributes match, rather
        # than carrying a hardcoded speed ceiling that would be wrong on every
        # printer but the one it was written for.
        "max_velocity": float(profile.max_velocity),
        # max_accel: the Planar base panel exposes an acceleration override
        # (OrcaSlicer's default_acceleration, the "lower it for thin models"
        # knob). Served per-printer for the same reason as max_velocity above:
        # an mm/s^2 ceiling written into designer.js would be a machine limit
        # living in a module, wrong on every printer but the one it was typed
        # for. build_process_json clamps to this same value server-side.
        "max_accel": float(profile.max_accel),
        # quality_slope_max: same reasoning as max_z_velocity above -- this
        # used to be QUALITY_SLOPE_LIMIT, a bare 0.25 baked into serve.py and
        # applied to every printer regardless of what it actually declared.
        # Served from slope_ceiling(profile) so the client never carries a
        # quality ceiling of its own and the two can never drift apart.
        "quality_slope_max": slope_ceiling(profile),
        # has_probe: lets the client adapt copy (e.g. loop-fabric's "probe
        # keep-out" note, see loop_fabric.py) to probe-less machines without
        # hardcoding a machine list of its own.
        "has_probe": bool(profile.has_probe),
        "custom": bool(custom),
        "source_format": meta.get("source_format") if custom else None,
        "warnings": len(warnings) if custom else 0,
    }


def _validation_result_json(vr, detected_format=None, stripped_gcode=None):
    out = {
        "ok": vr.ok,
        "profile": _profile_to_json(vr.profile),
        "fields": [
            {"name": f.name, "label": f.label, "unit": f.unit, "group": f.group,
             "value": f.value, "source": f.source, "raw": f.raw, "note": f.note}
            for f in vr.fields
        ],
        "issues": _issues_json(vr.issues),
    }
    if detected_format is not None:
        out["detected_format"] = detected_format
    if stripped_gcode is not None:
        out["stripped_gcode"] = stripped_gcode
    return out


def _extract_stripped_gcode(source, allow_raw_gcode):
    """Re-run sanitize_gcode just to recover the removed-line list for the API
    response's `stripped_gcode` field. Cheap, and keeps ValidationResult's
    shape exactly as specified (no extra fields bolted on) while still giving
    the client the raw text of every line the safety scan stripped."""
    from trident_gcode.printer_validate import sanitize_gcode
    from trident_gcode.printer_import import RawConfig

    def get(field_name):
        if isinstance(source, RawConfig):
            pf = source.fields.get(field_name)
            return pf.value if pf is not None else None
        if isinstance(source, dict):
            return source.get(field_name)
        return None

    lines = []
    for kind, field_name in (("start", "start_gcode"), ("end", "end_gcode")):
        raw = get(field_name)
        if raw:
            _clean, _issues, stripped = sanitize_gcode(
                str(raw), kind, allow_raw_gcode=allow_raw_gcode)
            lines.extend(line for line, _reason in stripped)
    return lines


def _reject_nonfinite(token):
    """json.loads accepts the bare tokens NaN/Infinity/-Infinity by default.

    A non-finite number must never reach the generator: every comparison
    against NaN is False, so it survives clamping AND defeats the guards meant
    to catch it -- including GcodeWriter._check_bounds, whose out-of-bounds
    tests would all silently pass. Refuse it at the door instead.
    """
    raise ValueError("non-finite number %s is not allowed" % token)


def _reject_nonfinite_tree(value, path="body"):
    """Walk a parsed JSON body and refuse every non-finite number in it.

    ``parse_constant`` above only intercepts the BARE tokens NaN/Infinity, and
    that is not the whole door. Two other ways in, both confirmed to reach the
    emitted G-code before this existed:

      * a quoted STRING -- ``{"z_twist": "nan"}``. Nothing exotic: ``float()``
        accepts "nan"/"inf"/"-inf" happily, and nearly every numeric field is a
        bare ``float(body.get(...))``. One such field produced 16002 lines of
        ``G1 X142.5000 Y117.5000 Znan Enan F2400`` with ``issues == []``.
      * a numeric literal that OVERFLOWS to inf on parse -- ``1e400`` -- which
        is a float by the time parse_constant would have seen it.

    Checked here, once, on the whole tree, rather than at each of the ~60
    numeric reads: this is the boundary CLAUDE.md means by "reject non-finite
    values at the boundary; never clamp them", and a per-field check is one
    forgotten field away from reopening the hole.

    Strings are only refused when ``float()`` itself yields a non-finite value,
    i.e. exactly the tokens "nan"/"inf"/"-infinity" and friends. Ordinary text
    is untouched -- a printer named "Infinity 3D" does not parse as a float at
    all, so it passes through unharmed.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        # float() of this raises OverflowError deep inside a generator.
        if abs(value) > sys.float_info.max:
            raise ValueError("%s is not a finite number (integer too large)"
                             % path)
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(
                "%s is not a finite number (got %r)" % (path, value))
        return value
    if isinstance(value, str):
        try:
            as_float = float(value)
        except (TypeError, ValueError):
            return value          # ordinary text, not a number at all
        if not math.isfinite(as_float):
            raise ValueError(
                "%s is not a finite number (got %r)" % (path, value))
        return value
    if isinstance(value, dict):
        for key, item in value.items():
            _reject_nonfinite_tree(item, "%s.%s" % (path, key))
        return value
    if isinstance(value, list):
        for i, item in enumerate(value):
            _reject_nonfinite_tree(item, "%s[%d]" % (path, i))
        return value
    return value


def _refuse_body(handler, message, status=400):
    """Refuse a request whose body length cannot be trusted.

    The unread bytes are discarded AFTER replying (bounded in size and time):
    closing a socket with data still queued resets it, and on Windows the
    client then never sees the reply.
    """
    handler.close_connection = True
    handler._send_json({"error": message}, status=status)
    conn = getattr(handler, "connection", None)
    if conn is None:
        return
    try:
        conn.shutdown(socket.SHUT_WR)
        conn.settimeout(0.5)
        deadline = time.monotonic() + 2.0
        remaining = JSON_BODY_DRAIN_MAX_BYTES
        while remaining > 0 and time.monotonic() < deadline:
            chunk = conn.recv(65536)
            if not chunk:
                break
            remaining -= len(chunk)
    except OSError:
        pass


def _read_json_body(handler):
    """Read + parse a JSON request body. On malformed JSON or an over-size
    body, sends the 400 itself and returns None -- callers must check for that
    sentinel.

    The size ceiling (JSON_BODY_MAX_BYTES) matches the header-first style the
    mesh and printer upload paths already use, for the same reason: this runs
    on a 512 MB box and reading an unbounded Content-Length is an
    out-of-memory kill for every concurrent user, not just the sender.
    """
    # A body that cannot be measured must never read as "{}": an empty design
    # request is a whole default vase for the Trident.
    if handler.headers.get("Transfer-Encoding") is not None:
        _refuse_body(handler, "Transfer-Encoding is not supported; send "
                              "Content-Length.")
        return None
    header = handler.headers.get("Content-Length")
    if header is None:
        _refuse_body(handler, "Content-Length is required.", status=411)
        return None
    header = str(header).strip()
    if not (header.isascii() and header.isdigit() and len(header) < 16):
        _refuse_body(handler, "Content-Length is not a valid number.")
        return None
    length = int(header)
    if length == 0:
        _refuse_body(handler, "Request body is empty.")
        return None
    if length > JSON_BODY_MAX_BYTES:
        # Refused on the header alone -- the oversized body is never held in
        # memory. What happens to the bytes still in the socket is a separate
        # question; see JSON_BODY_DRAIN_MAX_BYTES for why a moderate overage
        # is drained (in fixed-size chunks, discarded immediately) and an
        # absurd claim is not.
        if length <= JSON_BODY_DRAIN_MAX_BYTES:
            remaining = length
            while remaining > 0:
                chunk = handler.rfile.read(min(remaining, 65536))
                if not chunk:
                    break
                remaining -= len(chunk)
        else:
            handler.close_connection = True
        handler._send_json(
            {"error": "Request body too large (max %d MB)."
                      % (JSON_BODY_MAX_BYTES // (1024 * 1024))}, status=400)
        return None
    # Cap the read itself as well, never just the header: Content-Length is a
    # claim by the client, and this guarantee must not depend on the check
    # above surviving a future edit.
    raw = handler.rfile.read(min(length, JSON_BODY_MAX_BYTES))
    if len(raw) < min(length, JSON_BODY_MAX_BYTES):
        _refuse_body(handler, "Request body is shorter than Content-Length.")
        return None
    if len(raw) > JSON_BODY_MAX_BYTES:      # belt and braces; see above
        handler.close_connection = True
        handler._send_json(
            {"error": "Request body too large (max %d MB)."
                      % (JSON_BODY_MAX_BYTES // (1024 * 1024))}, status=400)
        return None
    try:
        body = json.loads(raw.decode("utf-8"), parse_constant=_reject_nonfinite)
        # Second pass: quoted "nan"/"inf" strings and overflowed literals like
        # 1e400 are already plain values by the time parse_constant has run.
        body = _reject_nonfinite_tree(body)
    except RecursionError:
        handler._send_json(
            {"error": "Request body is nested too deeply."}, status=400)
        return None
    except (ValueError, UnicodeDecodeError) as exc:
        # Name the offending field when we know it -- "body.amp_profile[1][1]
        # is not a finite number" is actionable, "not valid JSON" is not.
        detail = str(exc) if "finite" in str(exc) else "Request body is not valid JSON."
        handler._send_json({"error": detail}, status=400)
        return None
    if not isinstance(body, dict):
        # Valid JSON, but not an object -- a bare array/string/number/bool/
        # null. Every caller does body.get(...) immediately, which raises
        # AttributeError on anything but a dict; uncaught, that drops the
        # connection instead of sending a 400 (do_POST /api/generate,
        # _handle_printer_session, _handle_printer_delete and
        # _handle_generate_stream's worker thread all hit this the same way).
        handler._send_json(
            {"error": "Request body must be a JSON object."}, status=400)
        return None
    return body


def _progress_fraction(progress, floor):
    """Honest 0..0.99 progress estimate for /api/generate_stream.

    `progress` is the dict generate_design()/generate_mesh_texture_design()
    publish into (see the "Progress side-channel" comments there): "writer",
    "total" and "stage" appear only once generation has actually started, so
    before that this returns `floor` unchanged rather than guessing.

    Generation has two phases and each owns a slice of the bar instead of
    the second one being a dead zone at the end:
      - "toolpath" (building the G-code)  -> maps into [0.00, 0.45]
      - "verify"   (analyze_gcode's independent re-check of what toolpath
        just built) -> maps into [0.45, 0.99], driven by analyze_gcode's own
        "analyzed" line counter (see trident_gcode/analyze.py's _progress
        parameter) against "verify_total" (the exact line count of the
        G-code being re-checked, published just before analyze_gcode is
        called).
    The 0.45 split point is an estimate from a single measurement (one
    design took ~2.4s to build toolpath and ~4.7s to verify it) -- the real
    ratio depends on the design and the printer profile, it is not derived
    from anything exact. Treat it as a reasonable guess, not a promise.

    Two honesty rules enforced here, per CLAUDE.md ("this project cares a lot
    about not lying to the user"): the result never exceeds 0.99 -- an
    in-progress print must never look done -- and it never drops below
    `floor`, so a caller that always passes its own last-reported value gets
    a monotonic sequence even though both "total" and "verify_total" are
    estimates/line-counts a fast-moving stage can overshoot or that a slow
    poll can catch mid-update.
    """
    writer = progress.get("writer")
    total = progress.get("total")
    if writer is None or not total:
        return floor
    TOOLPATH_SPLIT = 0.45
    if progress.get("stage") == "verify":
        verify_total = progress.get("verify_total")
        analyzed = progress.get("analyzed", 0)
        verify_frac = min(analyzed / float(verify_total), 1.0) if verify_total else 0.0
        frac = TOOLPATH_SPLIT + verify_frac * (0.99 - TOOLPATH_SPLIT)
    else:
        toolpath_frac = min(len(writer._lines) / float(total), 1.0)
        frac = toolpath_frac * TOOLPATH_SPLIT
    return max(floor, min(frac, 0.99))


# --------------------------------------------------------------------------
# Static file allowlist. The document root is the repo checkout, so anything
# not named here (server source, docs, tools/, regression_ref/) must 404.
# --------------------------------------------------------------------------
# First URL segment -> (folder it is served from, extensions allowed anywhere
# beneath it). viewer/ is the app; examples/*.gcode is what
# viewer/dev_smoke.html fetches. css/, js/ and assets/ belong to the landing
# page, which is served from landing/ at the site root, so "/landing/..." is
# deliberately not a URL.
_LANDING_EXTS = frozenset({".html", ".js", ".css", ".png", ".svg", ".webp", ".jpg"})
_STATIC_ALLOW = {
    "viewer": (("viewer",), frozenset({".html", ".js", ".css", ".png", ".svg"})),
    "examples": (("examples",), frozenset({".gcode"})),
    "css": (("landing", "css"), _LANDING_EXTS),
    "js": (("landing", "js"), _LANDING_EXTS),
    "assets": (("landing", "assets"), _LANDING_EXTS),
}
# One URL path segment, after percent-decoding. Starting with a letter, digit
# or underscore keeps every hidden name (.git, .env) and "."/".." out; the
# character set leaves no backslash, colon (drive letter, NTFS stream), "%"
# (double encoding), "~" (8.3 short name) or control character.
_STATIC_SEGMENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")


def _static_target(url_path):
    """Map a decoded URL path to an allowlisted file, or None.

    "/" is the landing page. A non-canonical path (empty, "." or ".." segment)
    is refused rather than normalised. The answer is checked again on the
    resolved filesystem path, so a link or junction inside an allowed
    directory cannot lead out of it.
    """
    if url_path == "/":
        folder, rel, exts = ("landing",), ["index.html"], _LANDING_EXTS
    else:
        lead, _, rest = url_path.partition("/")
        parts = rest.split("/")
        if lead or len(parts) < 2 or parts[0] not in _STATIC_ALLOW:
            return None
        (folder, exts), rel = _STATIC_ALLOW[parts[0]], parts[1:]
    for seg in rel:
        # Windows drops trailing dots, so "name." would open "name".
        if not _STATIC_SEGMENT.fullmatch(seg) or seg.endswith("."):
            return None
    base = os.path.realpath(os.path.join(REPO_ROOT, *folder))
    real = os.path.realpath(os.path.join(REPO_ROOT, *folder, *rel))
    if not os.path.normcase(real).startswith(os.path.normcase(base) + os.sep):
        return None
    if any(s.startswith(".") for s in real[len(base) + 1:].split(os.sep)):
        return None
    if os.path.splitext(real)[1].lower() not in exts:
        return None
    return real if os.path.isfile(real) else None
# Jobs: mode dispatch, the optional concurrency limit, and cancellation.
# --------------------------------------------------------------------------
_GENERATE_MODES = ("parametric", "mesh_texture", "surface")
_EXPORT_MODES = ("parametric", "mesh_texture")


def _request_mode(body, allowed):
    """The request's mode. Absent/null is parametric; an unknown one is an
    error, never silently some other mode."""
    mode = body.get("mode")
    if mode is None:
        return "parametric"
    if not isinstance(mode, str) or mode not in allowed:
        raise ValueError("unsupported mode %.40r (use one of: %s)"
                         % (mode, ", ".join(allowed)))
    return mode


class _JobCancelled(BaseException):
    """The client is gone. A BaseException so no "except Exception" between
    here and the worker can swallow it and hand back partial G-code."""


def _raise_cancelled(*_args, **_kwargs):
    raise _JobCancelled()


class _Progress(dict):
    """The "_progress" side channel, doubling as the cancel switch.

    cancel() makes the next thing the worker does raise: the next toolpath
    move (GcodeWriter._move) or the next progress publication (which is how
    analyze_gcode's verify loop is reached).
    """
    cancelled = False

    def __setitem__(self, key, value):
        if self.cancelled:
            raise _JobCancelled()
        super().__setitem__(key, value)

    def cancel(self):
        self.cancelled = True
        writer = self.get("writer")
        if writer is not None:
            writer._move = _raise_cancelled


def _generate_outcome(body):
    """Run one generate request: {"result": ...} or {"error", "status"}."""
    try:
        mode = _request_mode(body, _GENERATE_MODES)
        if mode == "mesh_texture":
            return {"result": generate_mesh_texture_design(body)}
        if mode == "surface":
            return {"result": generate_surface_design(body)}
        return {"result": generate_design(body)}
    except KeyError as e:
        # Unknown filament profile / mesh_id. _keyerror_message, not str(e) --
        # str() of a KeyError is repr(args[0]).
        return {"error": _keyerror_message(e), "status": 400}
    except ValueError as e:
        # Footprint / height too big, unknown shape, bad numbers.
        return {"error": str(e), "status": 400}
    except (TypeError, OverflowError) as e:
        # Backstop for a wrongly-typed value nested somewhere in the request.
        return {"error": "Invalid request value: %s" % e, "status": 400}
    except Exception as e:
        return {"error": "Generation failed: %s" % e, "status": 500}


def _make_job_slots(env=None):
    n = _env_positive_int("TRIDENT_MAX_CONCURRENT_JOBS", env)
    return threading.BoundedSemaphore(n) if n else None


_JOB_SLOTS = _make_job_slots()
_BUSY_MESSAGE = ("The server is busy with other requests. Wait a moment and "
                 "try again.")


def _acquire_job_slot():
    """A release() callable, or None if no slot came free within JOB_WAIT_S."""
    slots = _JOB_SLOTS
    if slots is None:
        return lambda: None
    if not slots.acquire(timeout=JOB_WAIT_S):
        return None
    return slots.release


_CONTROL_CHARS = {c: "\\x%02x" % c for c in (*range(32), *range(127, 160))}


# --------------------------------------------------------------------------
# HTTP handler: static files + JSON API.
# --------------------------------------------------------------------------
class Handler(SimpleHTTPRequestHandler):
    # Not every OS's MIME table knows .webp.
    extensions_map = {**SimpleHTTPRequestHandler.extensions_map,
                      ".webp": "image/webp"}
    # Applied to the socket by StreamRequestHandler.setup(), so a client that
    # stops sending cannot hold a thread for ever.
    timeout = REQUEST_READ_TIMEOUT_S

    def handle_expect_100(self):
        ok = super().handle_expect_100()
        self.connection.settimeout(self.timeout)    # the body is still to come
        return ok

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=REPO_ROOT, **kwargs)

    def handle_one_request(self):
        # A visitor who leaves before the answer is written is normal, not a
        # server error: drop the connection without a traceback.
        try:
            super().handle_one_request()
        except ConnectionError:
            self.close_connection = True

    def log_message(self, fmt, *args):
        # Keep console quiet-ish and ASCII-safe.
        sys.stderr.write("%s - %s\n" % (
            self.address_string(), (fmt % args).translate(_CONTROL_CHARS)))

    def end_headers(self):
        # Static assets change during development: force the browser to
        # revalidate every request instead of heuristically caching JS/CSS.
        self.send_header("Cache-Control", "no-cache")
        # The request has been read. The read timeout must not apply to the
        # reply: sendall() treats it as a deadline for the whole body, which
        # would truncate a large G-code file on a slow link.
        conn = getattr(self, "connection", None)
        if conn is not None:
            conn.settimeout(None)
        super().end_headers()

    def _send_json(self, obj, status=200):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_busy(self):
        self._send_json({"error": _BUSY_MESSAGE}, status=503)

    def _write_ndjson_line(self, obj):
        """Write one NDJSON progress/result line and flush immediately.

        Without the explicit flush, a client sees nothing until the whole
        response completes (buffering happens either here or in the socket
        layer) -- for a 100+ second generate that defeats the entire point of
        streaming. Caller is responsible for catching the disconnect errors
        this can raise (BrokenPipeError / ConnectionAbortedError / OSError)
        if the client has gone away.
        """
        self.wfile.write((json.dumps(obj) + "\n").encode("utf-8"))
        self.wfile.flush()

    def send_head(self):
        """Static-file hook shared by GET and HEAD: allowlisted files only.

        SimpleHTTPRequestHandler would serve the whole checkout, including
        directory listings and, once TRIDENT_BIND makes this public, the
        server source and /.git. Everything not allowed by _static_target()
        is a plain 404.
        """
        raw, sep, query = self.path.partition("?")
        try:
            path = unquote(raw.partition("#")[0], errors="strict")
        except UnicodeDecodeError:
            path = ""
        if path == "/viewer":
            return self._redirect(301, "/viewer/" + sep + query)
        if path == "/viewer/":
            path = "/viewer/index.html"
        target = _static_target(path)
        if target is None:
            # No landing page: "/" still opens the app.
            if path == "/":
                return self._redirect(302, "/viewer/index.html")
            self.send_error(404, "Not Found")
            return None
        self._target = target
        return super().send_head()

    def translate_path(self, path):
        # Open exactly the file send_head() approved; never re-derive it.
        return self._target

    def _redirect(self, status, location):
        self.send_response(status)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()
        return None

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/api/printers":
            custom = printer_store.session_list(_session_id(self))
            printers = []
            for key, prof in PRINTER_PROFILES.items():
                printers.append(_printer_entry_json(key, prof, custom=False))
            for key, entry in custom.items():
                printers.append(_printer_entry_json(key, entry["profile"], custom=True, meta=entry["meta"]))
            self._send_json({"printers": printers, "default": DEFAULT_PRINTER_KEY})
            return
        if path == "/api/printer":
            self._handle_get_printer(parse_qs(urlparse(self.path).query))
            return
        if path == "/api/printer/export":
            self._handle_printer_export(parse_qs(urlparse(self.path).query))
            return
        if path == "/api/filaments":
            try:
                from trident_gcode.orca import list_filaments
                names = list_filaments()
                default = DEFAULT_FILAMENT if DEFAULT_FILAMENT in names else (
                    names[0] if names else None)
                self._send_json({"filaments": names, "default": default})
            except Exception:
                self._send_json({"filaments": [], "default": None})
            return
        if path == "/api/mesh_profile":
            self._handle_mesh_profile()
            return
        if path == "/api/orca_status":
            # Read-only capability probe so the viewer can show hybrid
            # planar-base controls as enabled/disabled up front, rather than
            # letting a user configure a hybrid print and only discover
            # OrcaSlicer isn't installed after clicking Generate.
            try:
                path_found = orca_binary_path()
            except Exception:
                path_found = None
            self._send_json({"available": path_found is not None})
            return
        return super().do_GET()

    def _handle_mesh_profile(self):
        query = parse_qs(urlparse(self.path).query)
        mesh_id = (query.get("mesh_id") or [None])[0]
        try:
            layer_height = float((query.get("layer_height") or ["0.30"])[0])
        except (TypeError, ValueError):
            layer_height = 0.30
        # This value comes from the query string, so it bypasses
        # _read_json_body's _reject_nonfinite_tree boundary entirely -- a bare
        # ?layer_height=nan or ?layer_height=inf parses as a legal Python
        # float. Reject non-finite/non-positive rather than clamp (CLAUDE.md:
        # every comparison against NaN is False, so it would sail through
        # max()/min() clamping), then clamp into the same [0.1, 0.6] range as
        # #mesh-lh so a tiny value (e.g. 1e-9) cannot hang this endpoint the
        # same way it can /api/generate.
        if not math.isfinite(layer_height) or layer_height <= 0:
            self._send_json(
                {"error": "layer_height must be a positive finite number"},
                status=400)
            return
        layer_height = max(MESH_LAYER_HEIGHT_MIN, min(layer_height, MESH_LAYER_HEIGHT_MAX))

        entry = _mesh_cache_get(_session_id(self), mesh_id)
        if entry is None:
            self._send_json(
                {"error": "mesh_id not found (upload may have expired) - "
                          "re-upload the STL"}, status=404)
            return

        (_lo, _hi) = mesh_bounds(entry["tris"])
        if (_hi[2] - _lo[2]) / layer_height > MESH_PROFILE_MAX_LAYERS:
            self._send_json(
                {"error": "mesh is too tall to preview (over %d layers) - "
                          "raise the layer height or shrink the mesh"
                          % MESH_PROFILE_MAX_LAYERS}, status=400)
            return

        release = _acquire_job_slot()
        if release is None:
            self._send_busy()
            return
        error = status = None
        try:
            contours = stack_from_mesh(entry["tris"], layer_height, 96)
        except ValueError as e:
            error, status = str(e), 400
        except Exception as e:
            error, status = "Slicing failed: %s" % e, 500
        finally:
            release()
        if error is not None:
            self._send_json({"error": error}, status=status)
            return

        downsampled = [
            [[round(x, 3), round(y, 3)] for (x, y) in c]
            for c in contours[::4]
        ]
        self._send_json({
            "mesh_id": mesh_id,
            "layers": len(contours),
            "contours": downsampled,
        })

    def _handle_upload_mesh(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            length = 0

        if length <= 0:
            self._send_json({"error": "Empty request body."}, status=400)
            return
        if length > MESH_MAX_BYTES:
            self._send_json(
                {"error": "File too large (max %d MB)." % (MESH_MAX_BYTES // (1024 * 1024))},
                status=400)
            return

        data = self.rfile.read(length)
        filename = self.headers.get("X-Filename", "upload.stl")

        # A binary STL states its triangle count at byte 80: refuse an
        # oversized one before building a Python object per triangle.
        limit = _mesh_triangle_limit()
        too_many = {"error": "Mesh has too many triangles (max %d)." % limit}
        if len(data) >= 84:
            count = int.from_bytes(data[80:84], "little")
            if count > limit and len(data) >= 84 + count * 50:
                self._send_json(too_many, status=400)
                return

        fd, tmp_path = tempfile.mkstemp(suffix=".stl")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            tris = load_stl(tmp_path)
        except Exception as e:
            self._send_json({"error": "Could not parse STL: %s" % e}, status=400)
            return
        finally:
            try:
                os.remove(tmp_path)
            except OSError:
                pass

        if len(tris) > limit:
            self._send_json(too_many, status=400)
            return
        if not tris:
            self._send_json({"error": "STL contained no triangles."}, status=400)
            return

        try:
            (minx, miny, minz), (maxx, maxy, maxz) = mesh_bounds(tris)
        except Exception as e:
            self._send_json({"error": "Could not compute mesh bounds: %s" % e}, status=400)
            return

        mesh_id = hashlib.md5(data).hexdigest()[:12]
        if not _mesh_cache_put(mesh_id, tris, _session_id(self)):
            # Only reachable for a request that sent no session id at all:
            # the shared fallback bucket is not allowed to evict anyone's
            # session-scoped mesh to make room (see _mesh_cache_put). Say so
            # plainly rather than returning a mesh_id that is already gone.
            self._send_json(
                {"error": "Server mesh cache is full; try again shortly, or "
                          "reload the page so the request carries a session "
                          "id."}, status=503)
            return

        # Single-outer-contour slicing silently discards holes and islands, so
        # check up front and hand the verdict to the UI rather than letting the
        # user discover it in a failed print. Never fatal: a mesh that fails the
        # check still slices, it just won't reproduce the uploaded shape.
        try:
            vase_check = analyze_vase_compatibility(tris)
        except Exception as e:
            vase_check = {"error": "Could not analyse mesh: %s" % e}

        self._send_json({
            "mesh_id": mesh_id,
            "bounds": {
                "min": [round(minx, 3), round(miny, 3), round(minz, 3)],
                "max": [round(maxx, 3), round(maxy, 3), round(maxz, 3)],
            },
            "triangles": len(tris),
            "height": round(maxz - minz, 3),
            "vase_check": vase_check,
        })
        # filename is accepted for client bookkeeping; not otherwise used server-side.
        _ = filename

    def _handle_get_printer(self, query):
        key = (query.get("key") or [None])[0]
        if not key:
            self._send_json({"ok": False, "error": "key is required"}, status=400)
            return
        sid = _session_id(self)
        custom_entries = printer_store.session_list(sid)
        entry = custom_entries.get(key)
        if entry is not None:
            profile, meta, custom = entry["profile"], entry["meta"], True
        elif key in PRINTER_PROFILES:
            profile, meta, custom = PRINTER_PROFILES[key], {}, False
        else:
            self._send_json({"ok": False, "error": "unknown printer key '%s'" % key}, status=404)
            return
        self._send_json({
            "ok": True, "key": key, "profile": _profile_to_json(profile),
            "meta": meta, "custom": custom,
        })

    def _handle_printer_export(self, query):
        key = (query.get("key") or [None])[0]
        if not key:
            self._send_json({"ok": False, "error": "key is required"}, status=400)
            return
        entry = printer_store.session_list(_session_id(self)).get(key)
        if entry is not None:
            profile, meta = entry["profile"], entry["meta"]
        elif key in PRINTER_PROFILES:
            profile, meta = PRINTER_PROFILES[key], {}
        else:
            self._send_json({"ok": False, "error": "unknown printer '%s'" % key}, status=404)
            return

        data_obj = {
            "schema": "trident-printer/1",
            "key": key,
            "profile": _profile_to_json(profile),
            "meta": meta,
        }
        payload = json.dumps(data_obj, indent=2).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Disposition", 'attachment; filename="%s.json"' % key)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _handle_printer_parse(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            length = 0
        if length <= 0:
            self._send_json({"ok": False, "error": "empty request body", "detected_format": None},
                             status=400)
            return
        if length > PRINTER_UPLOAD_MAX_BYTES:
            self._send_json(
                {"ok": False, "error": "file too large (max %d MB)" % (PRINTER_UPLOAD_MAX_BYTES // (1024 * 1024)),
                 "detected_format": None}, status=400)
            return

        data = self.rfile.read(length)
        filename = self.headers.get("X-Filename", "printer.cfg")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            self._send_json({"ok": False, "error": "file is not valid UTF-8 text",
                              "detected_format": None}, status=400)
            return

        from trident_gcode.printer_import import detect_format
        detected = detect_format(text, filename)
        try:
            raw = parse_printer_config(text, filename)
        except PrinterImportError as e:
            self._send_json({"ok": False, "error": str(e), "detected_format": detected}, status=400)
            return
        except Exception as e:
            self._send_json({"ok": False, "error": "parse failed: %s" % e,
                              "detected_format": detected}, status=400)
            return

        try:
            # repair=True: this IS the import boundary -- a freshly uploaded
            # config becoming a profile for the first time. A start block
            # with no heating at all is a guaranteed abort (Klipper refuses
            # to extrude below min_extrude_temp), so it gets fixed here, not
            # just warned about. Re-validation later (edit stage, /api/
            # printer/validate) must NOT repeat this -- see sanitize_gcode.
            vr = validate_raw(raw, repair=True)
            stripped = _extract_stripped_gcode(raw, allow_raw_gcode=False)
            out = _validation_result_json(vr, detected_format=raw.fmt, stripped_gcode=stripped)
            out["suggested_key"] = printer_store.session_make_key(
                _session_id(self), vr.profile.name)
            out["notes"] = list(raw.notes)
        except Exception as e:
            self._send_json({"ok": False, "error": "validation failed: %s" % e,
                              "detected_format": raw.fmt}, status=400)
            return
        self._send_json(out, status=200)

    def _handle_printer_validate(self):
        body = _read_json_body(self)
        if body is None:
            return
        profile_dict = body.get("profile") if isinstance(body, dict) else None
        if not isinstance(profile_dict, dict):
            profile_dict = {}
        allow_raw = bool(body.get("allow_raw_gcode", False)) if isinstance(body, dict) else False
        try:
            vr = validate_profile_dict(profile_dict, allow_raw_gcode=allow_raw)
            stripped = _extract_stripped_gcode(profile_dict, allow_raw_gcode=allow_raw)
            out = _validation_result_json(vr, stripped_gcode=stripped)
        except Exception as e:
            self._send_json({"ok": False, "error": "validation failed: %s" % e}, status=400)
            return
        self._send_json(out, status=200)

    def _handle_printer_save(self):
        body = _read_json_body(self)
        if body is None:
            return
        profile_dict = body.get("profile") if isinstance(body, dict) else None
        if not isinstance(profile_dict, dict):
            self._send_json({"ok": False, "error": "'profile' object is required"}, status=400)
            return
        allow_raw = bool(body.get("allow_raw_gcode", False))

        try:
            vr = validate_profile_dict(profile_dict, allow_raw_gcode=allow_raw)
        except Exception as e:
            self._send_json({"ok": False, "error": "validation failed: %s" % e}, status=400)
            return
        if not vr.ok:
            self._send_json({"ok": False, "issues": _issues_json(vr.issues)}, status=400)
            return

        sid = _session_id(self)
        if sid is None:
            self._send_json(
                {"ok": False, "error": "missing or malformed browser session id; reload the page"},
                status=400)
            return

        requested_key = body.get("key")
        if requested_key and printer_store.session_is_custom(sid, str(requested_key)):
            key = str(requested_key)
        elif requested_key and str(requested_key) in PRINTER_PROFILES:
            self._send_json(
                {"ok": False, "error": "'%s' is a built-in printer and cannot be overwritten" % requested_key},
                status=400)
            return
        else:
            key = printer_store.session_make_key(sid, vr.profile.name)

        import datetime as _dt
        meta = _clean_meta(body.get("meta"))
        meta["imported_at"] = meta["imported_at"] or _dt.datetime.now(
            _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        # Re-validating an already-complete profile legitimately produces almost
        # no warnings: "not found in config, using a conservative default" and
        # "clamped from 99999" can only be said at IMPORT time, and by now those
        # fields are all present and in range. Those are exactly the caveats
        # worth remembering, so the import-time list is carried in meta and
        # merged here.
        merged: list[str] = []
        seen: set = set()

        def _add(msg: str) -> None:
            # De-duplicated: the client sends its import-time list plus whatever
            # the latest re-validation produced, and those overlap heavily.
            if msg and msg not in seen:
                seen.add(msg)
                merged.append(msg)

        for w in meta["warnings"]:
            _add(w)
        for i in vr.issues:
            if i.severity == "warn":
                _add(i.message)
        meta["warnings"] = merged[:50]

        try:
            printer_store.session_save(sid, key, vr.profile, meta)
        except ValueError as e:
            self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        self._send_json({
            "ok": True, "key": key,
            "printer": _printer_entry_json(key, vr.profile, custom=True, meta=meta),
            "profile": _profile_to_json(vr.profile),
            "meta": meta,
            "issues": _issues_json(vr.issues),
        })

    def _handle_printer_session(self):
        """Replay the browser's localStorage copy into this session's store.

        This is the ONLY way a custom printer gets back into the server after
        a restart, and it is fed straight from client storage -- so every
        entry goes through the full validate_profile_dict pipeline here,
        exactly as strictly as a fresh import would. A profile that no longer
        passes (hand-edited localStorage, or a rule that got stricter since it
        was saved) is reported as rejected and simply does not exist, rather
        than being repaired into something the user did not check.
        """
        body = _read_json_body(self)
        if body is None:
            return
        sid = _session_id(self)
        if sid is None:
            self._send_json(
                {"ok": False, "error": "missing or malformed browser session id"}, status=400)
            return

        entries = body.get("printers")
        if not isinstance(entries, list):
            self._send_json({"ok": False, "error": "'printers' array is required"}, status=400)
            return

        restored, rejected = [], []
        for item in entries[:printer_store.MAX_PRINTERS_PER_SESSION]:
            if not isinstance(item, dict):
                continue
            key = str(item.get("key") or "")
            profile_dict = item.get("profile")
            if not isinstance(profile_dict, dict):
                rejected.append({"key": key, "reason": "no profile object"})
                continue
            try:
                vr = validate_profile_dict(
                    profile_dict, allow_raw_gcode=bool(item.get("allow_raw_gcode", False)))
            except Exception as e:
                rejected.append({"key": key, "reason": "validation failed: %s" % e})
                continue
            if not vr.ok:
                reason = "; ".join(i.message for i in vr.issues if i.severity == "error")
                rejected.append({"key": key, "reason": reason or "failed validation"})
                continue
            meta = _clean_meta(item.get("meta"))
            # The stored key is preserved so a saved design that references
            # it still resolves; if it is unusable, mint a fresh one rather
            # than dropping the printer. "Unusable" must include the wrong
            # SHAPE (e.g. hand-edited localStorage carrying "My Printer"),
            # not just "blank" or "collides with a built-in" -- a key that
            # fails printer_store's own custom_[a-z0-9_]{1,48} pattern would
            # otherwise reach session_save() below, which raises ValueError
            # for exactly that reason, and the printer was REJECTED instead
            # of being re-keyed the way this comment already says it should
            # be.
            if not (key and key not in PRINTER_PROFILES
                    and printer_store.is_valid_key(key)):
                key = printer_store.session_make_key(sid, vr.profile.name)
            try:
                printer_store.session_save(sid, key, vr.profile, meta)
            except ValueError as e:
                rejected.append({"key": key, "reason": str(e)})
                continue
            restored.append(_printer_entry_json(key, vr.profile, custom=True, meta=meta))

        self._send_json({"ok": True, "restored": restored, "rejected": rejected})

    def _handle_printer_delete(self):
        body = _read_json_body(self)
        if body is None:
            return
        sid = _session_id(self)
        key = str(body.get("key") or "")
        if not key or key in PRINTER_PROFILES or not printer_store.session_is_custom(sid, key):
            self._send_json({"ok": False, "error": "'%s' is not a deletable custom printer" % key},
                             status=400)
            return
        if not printer_store.session_delete(sid, key):
            self._send_json({"ok": False, "error": "could not delete '%s'" % key}, status=400)
            return
        self._send_json({"ok": True})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path == "/api/upload_mesh":
            self._handle_upload_mesh()
            return
        if path == "/api/export_stl":
            self._handle_export_stl()
            return
        if path == "/api/printer/parse":
            self._handle_printer_parse()
            return
        if path == "/api/printer/validate":
            self._handle_printer_validate()
            return
        if path == "/api/printer/save":
            self._handle_printer_save()
            return
        if path == "/api/printer/session":
            self._handle_printer_session()
            return
        if path == "/api/printer/delete":
            self._handle_printer_delete()
            return
        if path == "/api/generate_stream":
            self._handle_generate_stream()
            return
        if path != "/api/generate":
            self.send_error(404, "Not Found")
            return
        # Via _read_json_body, NOT a private copy of the parse: that helper is
        # where the non-finite boundary check lives, and this endpoint having
        # its own inline json.loads is exactly how a quoted "nan" reached the
        # generator while the shared boundary looked like it was guarding it.
        body = _read_json_body(self)
        if body is None:
            return

        # Injected, never read from the client's JSON: _get_profile resolves
        # the printer key against this session's store, and letting a request
        # name its own session would defeat the isolation entirely.
        if isinstance(body, dict):
            body["_session"] = _session_id(self)

        body.pop("_progress", None)     # server-owned; only the stream sets it

        release = _acquire_job_slot()
        if release is None:
            self._send_busy()
            return
        try:
            outcome = _generate_outcome(body)
        finally:
            release()
        if "error" in outcome:
            self._send_json({"error": outcome["error"]}, status=outcome["status"])
            return
        self._send_json(outcome["result"])

    def _handle_generate_stream(self):
        """POST /api/generate_stream -- NDJSON progress, then a final result.

        Same request body, same shared JSON boundary, same _session
        injection, and the exact same dispatch (generate_mesh_texture_design
        / generate_design) as /api/generate above -- this is deliberately
        NOT a parallel copy of that endpoint's validation. The only thing
        added is: generation runs on a worker thread while this (request)
        thread polls the "_progress" side channel those functions publish
        into and streams a line whenever the estimated fraction has moved.

        Wire format, one JSON object per "\\n"-terminated line:
            {"type":"progress","stage":"toolpath","frac":0.42}
            {"type":"done","result":{...same dict /api/generate returns...}}
          or, on failure, in place of "done":
            {"type":"error","error":"...","status":400}
        """
        body = _read_json_body(self)
        if body is None:
            return

        if isinstance(body, dict):
            # Both server-owned, never read from client JSON: _session for
            # the same isolation reason as /api/generate, and _progress is
            # unconditionally overwritten here so a client cannot hand in
            # its own dict and have this code publish a live GcodeWriter
            # reference into something it controls.
            body["_session"] = _session_id(self)
            body["_progress"] = _Progress()

        progress = body.get("_progress")

        outcome = {}

        release = _acquire_job_slot()
        if release is None:
            self._send_busy()
            return

        def _worker():
            # The worker owns the slot: it is what uses the CPU, and it can
            # outlive the connection.
            try:
                outcome.update(_generate_outcome(body))
            except _JobCancelled:
                pass                    # nobody to answer; no partial result
            finally:
                release()

        worker = threading.Thread(target=_worker, name="generate_stream", daemon=True)
        try:
            worker.start()
        except Exception:
            release()
            raise

        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
        except OSError:
            progress.cancel()
            return

        last_frac = 0.0
        last_emit = 0.0
        client_gone = False
        # Poll every 50ms so the worker finishing is noticed promptly, but
        # only ever WRITE a line every ~200ms -- polling fast and emitting
        # slow is what keeps this from spamming a line per iteration while
        # still closing the response quickly once generation is done.
        while worker.is_alive():
            worker.join(timeout=0.05)
            if client_gone or progress is None:
                continue
            now = time.monotonic()
            if now - last_emit < 0.2:
                continue
            frac = _progress_fraction(progress, last_frac)
            if frac <= last_frac:
                continue
            last_frac = frac
            last_emit = now
            stage = progress.get("stage") or "toolpath"
            try:
                self._write_ndjson_line(
                    {"type": "progress", "stage": stage, "frac": round(frac, 4)})
            except (BrokenPipeError, ConnectionAbortedError, OSError):
                # Client went away: stop the job and stop writing.
                client_gone = True
                progress.cancel()

        worker.join()
        if client_gone:
            return

        if "error" in outcome:
            try:
                self._write_ndjson_line(
                    {"type": "error", "error": outcome["error"], "status": outcome["status"]})
            except (BrokenPipeError, ConnectionAbortedError, OSError):
                pass
            return

        try:
            self._write_ndjson_line({"type": "done", "result": outcome["result"]})
        except (BrokenPipeError, ConnectionAbortedError, OSError):
            pass

    def _handle_export_stl(self):
        # Shared boundary, same reason as /api/generate above.
        body = _read_json_body(self)
        if body is None:
            return

        # Same server-owned injection as /api/generate: this path looks a mesh
        # up in the per-session cache too, so without it a session's own
        # upload would be invisible here.
        if isinstance(body, dict):
            body["_session"] = _session_id(self)

        release = _acquire_job_slot()
        if release is None:
            self._send_busy()
            return
        error = status = None
        try:
            data, filename = generate_export_stl(body)
        except KeyError as e:
            error, status = _keyerror_message(e), 400
        except (ValueError, TypeError, OverflowError) as e:
            # TypeError covers a malformed body (e.g. a nested list where a
            # number belongs) -- a bad request, not a server fault.
            error, status = str(e), 400
        except Exception as e:
            error, status = "STL export failed: %s" % e, 500
        finally:
            release()
        if error is not None:
            self._send_json({"error": error}, status=status)
            return

        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Disposition", 'attachment; filename="%s"' % filename)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class _Server(ThreadingHTTPServer):
    # The default listen backlog is 5. While generates keep the accept loop
    # waiting for the CPU, one page load overflows it and the browser gets
    # "connection refused" for its scripts.
    request_queue_size = 128

    # SO_REUSEADDR lets a second process silently bind a port that is still
    # LISTENing on Windows (unlike POSIX, where it only helps rebind a
    # socket stuck in TIME_WAIT) -- so a stale `python serve.py` left running
    # from an earlier edit session keeps answering requests with old code
    # while a newer instance starts up, prints the banner, and looks fine.
    # Disabling reuse on Windows makes that collision hit the OSError guard
    # in main() instead of silently double-binding. POSIX keeps reuse (quick
    # restarts there rebind a TIME_WAIT socket, which is the safe case).
    allow_reuse_address = (os.name != "nt")


# Loopback, deliberately. An empty host binds every interface, which put the
# whole API (printer import, G-code generation, mesh upload) on the LAN for
# anyone who could reach the port. This tool has no authentication.
_DEFAULT_BIND = "127.0.0.1"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
# Wildcard binds accept on every interface, so they are not themselves an
# address you can open -- printing "http://0.0.0.0:10000" hands the reader a
# URL that does not work anywhere.
_WILDCARD_HOSTS = frozenset({"0.0.0.0", "::", ""})


def _startup_line(host, port):
    """The one line telling the operator where the server actually is.

    It used to say "localhost" regardless of the bind, which is right for the
    default and wrong the moment TRIDENT_BIND is set: on a hosted instance it
    named an address that resolves to the container itself. Pure function of
    (host, port) so the wording is testable without a socket.
    """
    path = "/viewer/index.html"
    if host in _LOOPBACK_HOSTS:
        return ("Trident design server on http://localhost:%d%s (Ctrl-C to stop)\n"
                % (port, path))
    if host in _WILDCARD_HOSTS:
        return ("Trident design server listening on %s:%d (all interfaces).\n"
                "Open it at this host's own address, or the URL your platform\n"
                "assigns, path %s. (Ctrl-C to stop)\n" % (host, port, path))
    return ("Trident design server on http://%s:%d%s (Ctrl-C to stop)\n"
            % (host, port, path))


def _bind_config(env=None):
    """Resolve (host, port) from the environment.

    Exposing the server is opt-in and explicit: TRIDENT_BIND must be set to
    widen it, because the safe value is the one you get by forgetting. A
    hosted deployment needs 0.0.0.0, and that is a real change in what the
    process is -- there is no login, so every visitor can import printer
    configs and generate G-code. The session store keeps their printers
    apart, but it is not an access control.

    PORT is honoured because Render (and most PaaS) assign it at runtime; an
    unusable value falls back to the default rather than crashing on boot,
    since a design tool that will not start is worse than one on a surprising
    port. Pure function of ``env`` so tests need no live socket.
    """
    env = os.environ if env is None else env
    host = (env.get("TRIDENT_BIND") or "").strip() or _DEFAULT_BIND
    raw_port = (env.get("PORT") or "").strip()
    port = PORT
    if raw_port:
        try:
            candidate = int(raw_port)
        except ValueError:
            candidate = -1
        if 1 <= candidate <= 65535:
            port = candidate
        else:
            sys.stderr.write(
                "WARNING: PORT=%r is not a usable port; falling back to %d.\n"
                % (raw_port, PORT))
    return host, port


def main():
    host, port = _bind_config()
    try:
        httpd = _Server((host, port), Handler)
    except OSError as e:
        sys.stderr.write(
            "ERROR: could not bind %s:%d - is another server already running? (%s)\n"
            % (host, port, e))
        return 1
    if host not in _LOOPBACK_HOSTS:
        # Loud, because this is the moment the tool stops being private. Said
        # on every start, not once: an operator who scrolls past it is exactly
        # the person who needs to see it again.
        sys.stdout.write(
            "WARNING: bound to %s - this server is reachable beyond this machine.\n"
            "         It has NO authentication: anyone who can reach it can import\n"
            "         printer configs and generate G-code. Do not point it at a\n"
            "         printer you care about on an untrusted network.\n" % host)
    sys.stdout.write(_startup_line(host, port))
    sys.stdout.flush()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        sys.stdout.write("\nstopped.\n")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
