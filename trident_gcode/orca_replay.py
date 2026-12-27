"""Replay parsed OrcaSlicer moves onto this app's own GcodeWriter.

Orca's own text is never trusted directly. Every extruding move is replayed
via GcodeWriter.extrude_to() with a derived line_width_override computed
from Orca's own (E-delta, 3D segment length), so the writer's *existing*
extrusion_for_segment() formula and clamp bands reproduce Orca's intended
volume by construction -- never by injecting a raw E value. Orca's F passes
through as an ordinary speed= request, re-clamped by the writer's own
_allowed_speed()/volumetric-flow cap against *our* PrinterProfile, not
Orca's assumptions. Retraction amounts, temperatures, and fan speed are
never read from Orca's text at all -- they come from the same
PrinterProfile/FilamentSettings values the non-planar phase already uses.
Every move still passes through GcodeWriter's own _check_bounds() and
non-finite guards exactly once, from exactly one code path, regardless of
whether it originated here or in a native generator.
"""
from __future__ import annotations

import math

from .gcode import GcodeWriter
from .orca_gcode_parser import OrcaMove
from .printer_validate import _command_text
from .profile import PrinterProfile

_EPS_XYZ = 1e-4   # mm -- "did XY/Z actually change" tolerance
_EPS_E = 1e-4     # mm -- "is this E delta actually zero" tolerance
# Height above the base's first layer used for the one travel made before Orca
# has stated a Z. Same value as the generators' own travel_z_clearance default.
_SAFE_LIFT_CLEARANCE_MM = 5.0


def _start_gcode_z(text: str) -> float | None:
    """Z where the already-emitted start G-code left the nozzle, or None when
    that cannot be known (no Z stated, or only a homing/macro call)."""
    z: float | None = None
    relative = False
    for line in _command_text(text).splitlines():
        tokens = line.split()
        if not tokens:
            continue
        cmd = tokens[0].upper()
        if cmd == "G90":
            relative = False
        elif cmd == "G91":
            relative = True
        elif cmd == "G28":
            z = None
        elif cmd in ("G0", "G1", "G92"):
            for tok in tokens[1:]:
                if tok[:1].upper() != "Z":
                    continue
                try:
                    v = float(tok[1:])
                except ValueError:
                    z = None
                    continue
                if not relative or cmd == "G92":
                    z = v
                elif z is not None:
                    z += v
    return z if z is not None and math.isfinite(z) else None


def _safe_travel_z(writer: GcodeWriter, moves: list[OrcaMove],
                   profile: PrinterProfile) -> float:
    """Height for the first travel: clear of the first layer (and of any hop
    before it), never under the start G-code's own height, never over z_max."""
    top: float | None = None
    for m in moves:
        if m.z is None:
            continue
        top = m.z if top is None else max(top, m.z)
        if m.e_delta is not None and m.e_delta > 0:
            break
    if top is None:
        raise ValueError(
            "OrcaSlicer output never states a Z height; refusing to replay it")
    safe = max(top + _SAFE_LIFT_CLEARANCE_MM, _start_gcode_z(writer.text()) or 0.0)
    return min(safe, profile.z_max)


def replay_moves_onto_writer(
    writer: GcodeWriter,
    moves: list[OrcaMove],
    *,
    profile: PrinterProfile,
) -> dict:
    """Replay a parsed Orca move list onto *writer*, returning a report dict."""
    extrude_count = 0
    travel_count = 0
    retract_count = 0
    unretract_count = 0
    filament_mm = 0.0
    retracted = False   # tracks the extruder's retraction state across the replay
    lifted = False      # parked at the safe height, waiting for Orca to state a Z

    for index, move in enumerate(moves):
        wx, wy, wz = writer.position
        mz = wz if move.z is None else move.z
        same_xy = abs(move.x - wx) < _EPS_XYZ and abs(move.y - wy) < _EPS_XYZ
        same_xyz = same_xy and abs(mz - wz) < _EPS_XYZ
        e = move.e_delta

        if move.z is None and not same_xy:
            if e is not None and e >= _EPS_E:
                raise ValueError(
                    "extruding move with an unknown Z height; refusing to replay it")
            if not writer.has_position:
                safe_z = _safe_travel_z(writer, moves[index:], profile)
                writer.safe_lift(safe_z)
                writer.travel(move.x, move.y, safe_z)
                travel_count += 1
                lifted = True
                continue

        if lifted and move.z is not None:
            lifted = False
            if e is not None and e >= _EPS_E and not same_xy:
                # Never extrude on the way down from the safe height.
                writer.travel(wx, wy, mz)
                travel_count += 1
                wz, same_xyz = mz, False

        if e is not None and e <= -_EPS_E and same_xyz:
            writer.retract()
            retract_count += 1
            retracted = True
            continue

        if e is not None and e >= _EPS_E and same_xyz:
            writer.unretract()
            unretract_count += 1
            retracted = False
            continue

        if e is not None and e >= _EPS_E:
            dx, dy, dz = move.x - wx, move.y - wy, mz - wz
            length_3d = math.hypot(dx, dy, dz)
            if abs(dz) < 1e-6:
                lh_override = writer.layer_height
            else:
                lo, hi = 0.25 * writer.layer_height, 1.5 * writer.layer_height
                lh_override = min(max(abs(dz), lo), hi)
            orca_volume = e * profile.filament_area
            lw_override = orca_volume / max(length_3d * lh_override, 1e-9)
            writer.extrude_to(
                move.x, move.y, mz,
                speed=move.feed_mm_s,
                layer_height_override=lh_override,
                line_width_override=lw_override,
            )
            extrude_count += 1
            filament_mm += e
            retracted = False
            continue

        if not same_xyz:
            # No meaningful E on this move (or a negative delta with XY/Z
            # also changing, which Orca does not normally emit -- retracts
            # are their own zero-length move) -- an ordinary travel.
            writer.travel(move.x, move.y, mz)
            travel_count += 1
            continue

        # same_xyz and no meaningful E: a genuine no-op line (e.g. a bare
        # feed-rate change with no move). Nothing to replay.

    return {
        "extrude_count": extrude_count,
        "travel_count": travel_count,
        "retract_count": retract_count,
        "unretract_count": unretract_count,
        "filament_mm": filament_mm,
        "ends_retracted": retracted,
    }
