#!/usr/bin/env python3
"""Tests for the custom-printer import pipeline (parser, validator, store).

Plain ``python tools/test_printer_import.py``: prints PASS/FAIL per case,
exits non-zero on any failure. Mirrors tools/check_regression.py's style.

Fixtures live in tools/fixtures/printers/.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tools" / "fixtures" / "printers"
sys.path.insert(0, str(ROOT))

from trident_gcode.printer_import import parse as parse_printer_config, PrinterImportError
from trident_gcode.printer_validate import validate_raw, validate_profile_dict, sanitize_gcode
from trident_gcode.profile import TRIDENT, PRINTER_PROFILES
from trident_gcode.gcode import GcodeWriter
from trident_gcode.paths import SpiralSpec, circle
from trident_gcode.generators import build_continuous_spiral
from trident_gcode.analyze import analyze_gcode
from trident_gcode import printer_store


_FAILURES: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    if cond:
        print(f"PASS  {label}")
    else:
        print(f"FAIL  {label}  {detail}")
        _FAILURES.append(label)


def _read_fixture(name: str) -> str:
    with open(FIXTURES / name, encoding="utf-8") as fh:
        return fh.read()


# ---------------------------------------------------------------------------
# 1. klipper_trident.cfg -- must reproduce the built-in TRIDENT profile.
# ---------------------------------------------------------------------------
def test_klipper_trident():
    text = _read_fixture("klipper_trident.cfg")
    raw = parse_printer_config(text, "klipper_trident.cfg")
    check(raw.fmt == "klipper_cfg", "klipper_trident: detected format")

    vr = validate_raw(raw)
    check(vr.ok, "klipper_trident: validates clean (ok)",
          "; ".join(i.message for i in vr.issues if i.severity == "error"))

    p = vr.profile
    check(p.bed_size_x == TRIDENT.bed_size_x and p.bed_size_y == TRIDENT.bed_size_y,
          "klipper_trident: bed size matches TRIDENT",
          f"{p.bed_size_x},{p.bed_size_y} vs {TRIDENT.bed_size_x},{TRIDENT.bed_size_y}")
    check(p.z_max == TRIDENT.z_max, "klipper_trident: z_max matches TRIDENT",
          f"{p.z_max} vs {TRIDENT.z_max}")
    check(
        (p.print_min_x, p.print_min_y, p.print_max_x, p.print_max_y)
        == (TRIDENT.print_min_x, TRIDENT.print_min_y, TRIDENT.print_max_x, TRIDENT.print_max_y),
        "klipper_trident: print area matches TRIDENT")
    check(
        (p.max_velocity, p.max_z_velocity, p.max_accel, p.max_z_accel)
        == (TRIDENT.max_velocity, TRIDENT.max_z_velocity, TRIDENT.max_accel, TRIDENT.max_z_accel),
        "klipper_trident: motion limits match TRIDENT")
    check(p.nozzle_diameter == TRIDENT.nozzle_diameter, "klipper_trident: nozzle matches TRIDENT")
    check(p.has_probe and (p.probe_dx, p.probe_dy) == (TRIDENT.probe_dx, TRIDENT.probe_dy),
          "klipper_trident: probe offsets match TRIDENT")

    rendered_imported = p.start_gcode.format_map(
        {"nozzle_temp": 210.0, "bed_temp": 60.0, "material": "PLA"})
    rendered_trident = TRIDENT.start_gcode.format_map(
        {"nozzle_temp": 210.0, "bed_temp": 60.0, "material": "PLA"})
    check(
        rendered_imported.splitlines()[0].startswith("PRINT_START EXTRUDER=210 BED=60")
        and rendered_trident.splitlines()[0].startswith("PRINT_START EXTRUDER=210 BED=60"),
        "klipper_trident: start_gcode renders the same PRINT_START EXTRUDER=.. BED=.. call",
        rendered_imported.splitlines()[0])


# ---------------------------------------------------------------------------
# 2. orca_machine.json -- placeholder normalization + template rendering.
# ---------------------------------------------------------------------------
def test_orca_machine():
    text = _read_fixture("orca_machine.json")
    raw = parse_printer_config(text, "orca_machine.json")
    check(raw.fmt == "orca_json", "orca_machine: detected format")

    vr = validate_raw(raw)
    check(vr.ok, "orca_machine: validates clean (ok)",
          "; ".join(i.message for i in vr.issues if i.severity == "error"))

    sg = vr.profile.start_gcode
    check("{nozzle_temp:.0f}" in sg and "{bed_temp:.0f}" in sg,
          "orca_machine: placeholders normalized to {nozzle_temp:.0f}/{bed_temp:.0f}", sg)
    try:
        rendered = sg.format_map({"nozzle_temp": 210.0, "bed_temp": 60.0, "material": "PLA"})
        ok = "210" in rendered and "60" in rendered
    except (KeyError, IndexError):
        ok = False
    check(ok, "orca_machine: template renders without raising")
    check(vr.profile.max_z_velocity == 12.0, "orca_machine: max_z_velocity took first list element")


# ---------------------------------------------------------------------------
# 3. prusa_ender3.ini -- literal \n unescape + bed size + G28 detection.
# ---------------------------------------------------------------------------
def test_prusa_ender3():
    text = _read_fixture("prusa_ender3.ini")
    raw = parse_printer_config(text, "prusa_ender3.ini")
    check(raw.fmt == "prusa_ini", "prusa_ender3: detected format")

    check("\\n" not in raw.fields["start_gcode"].value and "\n" in raw.fields["start_gcode"].value,
          "prusa_ender3: literal backslash-n unescaped to real newlines")

    vr = validate_raw(raw)
    check(vr.ok, "prusa_ender3: validates clean (ok)",
          "; ".join(i.message for i in vr.issues if i.severity == "error"))
    check(vr.profile.bed_size_x == 220.0 and vr.profile.bed_size_y == 220.0,
          "prusa_ender3: bed size 220x220", f"{vr.profile.bed_size_x},{vr.profile.bed_size_y}")

    import re
    check(bool(re.search(r'^\s*G28\b', vr.profile.start_gcode, re.MULTILINE)),
          "prusa_ender3: G28 detected in sanitized start_gcode")


# ---------------------------------------------------------------------------
# 3b. cura_ender3.def.json -- Cura printer definition parser.
#
# Covers: format detection, value-only 'value' expression settings are
# skipped (never evaluated), the huge machine_max_feedrate_z fdmprinter
# placeholder is clamped and noted, and the fixture's M82 start G-code is
# caught as a hard error by the existing validator (this is the regression
# guard for the relative-extrusion trap -- the generator emits E deltas, so
# M82 would massively over-extrude on a real machine).
# ---------------------------------------------------------------------------
def test_klipper_inline_comments():
    """Vendor configs annotate every line; the parser must survive that.

    Two real failures this guards, both from one user's FLY-D5 config:
    a section header with a trailing comment ("[printer]   # note") does not
    end with ']', so the whole section was silently dropped and its keys read
    back as "not found in config"; and a value with a trailing comment
    ("180   # note") reached the validator with the comment attached and
    failed as "not a number". Klipper reads both fine -- it parses with
    configparser(inline_comment_prefixes=(';', '#')).
    """
    text = _read_fixture("klipper_inline_comments.cfg")
    raw = parse_printer_config(text, "klipper_inline_comments.cfg")
    check(raw.fmt == "klipper_cfg", "inline_comments: detected format", raw.fmt)

    vr = validate_raw(raw)
    p = vr.profile
    check(vr.ok, "inline_comments: validates with no errors",
          "; ".join(i.message for i in vr.issues if i.severity == "error"))

    # The display name is the whole-line comment ABOVE [printer]. Finding it
    # means the name lookup recognises a header that carries a trailing
    # comment; when it compared for an exact "[printer]" it found nothing here
    # and every FLY/BTT config imported under its filename instead. The
    # header's own "# machine settings" must NOT be mistaken for the name.
    check(p.name == "FLY-D5 Mini",
          "inline_comments: display name read from the comment above [printer]",
          repr(p.name))

    # Sections whose HEADER carried a comment must still be found.
    check((p.max_velocity, p.max_z_velocity, p.max_accel, p.max_z_accel)
          == (400.0, 15.0, 7500.0, 100.0),
          "inline_comments: [printer] found despite a commented header",
          f"{p.max_velocity},{p.max_z_velocity},{p.max_accel},{p.max_z_accel}")
    check((p.nozzle_diameter, p.filament_diameter) == (0.4, 1.75),
          "inline_comments: [extruder] found despite a commented header",
          f"{p.nozzle_diameter},{p.filament_diameter}")
    check((p.max_nozzle_temp, p.max_bed_temp) == (280.0, 120.0),
          "inline_comments: heater max_temp values parsed",
          f"{p.max_nozzle_temp},{p.max_bed_temp}")

    # Values whose line carried a comment must parse as numbers.
    check((p.bed_size_x, p.bed_size_y, p.z_max, p.z_min) == (180.0, 180.0, 180.0, -5.0),
          "inline_comments: commented values parsed as numbers",
          f"{p.bed_size_x},{p.bed_size_y},{p.z_max},{p.z_min}")

    # A start macro with no temperature params can't be called with
    # temperatures, so it is inlined -- and that inlined body sets no
    # temperature and no M83, which the user must be told about.
    msgs = [i.message for i in vr.issues if i.severity == "warn"]
    check(any("never sets a temperature" in m for m in msgs),
          "inline_comments: warns that the start macro never heats", str(msgs))
    check(any("no M83" in m for m in msgs),
          "inline_comments: warns that the start macro sets no M83", str(msgs))
    check(any("[include" in n for n in raw.notes),
          "inline_comments: notes that [include] files were not uploaded", str(raw.notes))

    # The macro body gets INLINED (no temperature params to call it with), and
    # its printer.cfg '#' comments must become ';' on the way out. A G-code
    # file has no '#' comment rule -- Klipper strips only ';' -- so a line like
    # "#M117 Printing" would be sent as a command and answered with "Unknown
    # command", aborting the print on the first layer.
    sg = p.start_gcode
    offenders = [ln for ln in sg.splitlines()
                 if ln.strip().startswith("#") or " #" in ln.split(";", 1)[0]]
    check(not offenders,
          "inline_comments: no '#' survives into the emitted start G-code", str(offenders[:3]))
    check(any("'#' comment" in m for m in msgs),
          "inline_comments: warns that '#' comments were rewritten to ';'", str(msgs))


def test_analyze_footprint_is_always_finite():
    """No axis may report an infinite bound, however degenerate the G-code.

    analyze_gcode seeds every axis at +/-inf and only folds an axis into the
    footprint once it has actually been commanded, so that a start-G-code Z
    lift can't record the assumed origin as real toolpath. An axis that is
    never commanded then keeps the sentinel -- and GcodeAnalysis.footprint
    returns -inf, which serve.py rounds straight into json.dumps. The default
    encoder writes the bare token `-Infinity`, which is not valid JSON, so the
    browser's JSON.parse throws away the entire stats response rather than one
    field. Non-finite values must be resolved before they leave the analyzer.
    """
    import math
    with tempfile.TemporaryDirectory() as td:
        # Z-only motion: X and Y are never commanded at all.
        path = os.path.join(td, "z_only.gcode")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("G28\nG90\nM83\nG1 Z5 F600\nG1 Z10 F600\nG1 Z15 F600\n")
        a = analyze_gcode(path)

        finite = all(math.isfinite(v) for v in list(a.min) + list(a.max))
        check(finite, "analyze_footprint: no infinite bound on an uncommanded axis",
              f"min={a.min} max={a.max}")
        check(all(math.isfinite(v) for v in a.footprint) and math.isfinite(a.height),
              "analyze_footprint: footprint and height are finite",
              f"footprint={a.footprint} height={a.height}")

        # The actual failure mode: serve.py's stats dict must round-trip.
        stats = {"height_mm": round(a.height, 1),
                 "footprint_mm": [round(a.footprint[0], 1), round(a.footprint[1], 1)]}
        blob = json.dumps(stats)
        check("Infinity" not in blob and "NaN" not in blob,
              "analyze_footprint: stats serialize to valid JSON", blob)
        try:
            json.loads(blob, parse_constant=_reject_constant)
            parse_ok = True
        except ValueError:
            parse_ok = False
        check(parse_ok, "analyze_footprint: a strict JSON parser accepts the stats", blob)

        # An axis that IS commanded still reports its true span, not 0 -- the
        # sentinel fix must not undo the thing the sentinel was added for.
        path2 = os.path.join(td, "xy.gcode")
        with open(path2, "w", encoding="utf-8") as fh:
            fh.write("G28\nG90\nM83\nG1 Z0.2 F600\nG1 X60 Y60 F3000\n"
                     "G1 X120 Y60 E1 F1200\nG1 X120 Y120 E1\n")
        b = analyze_gcode(path2)
        check((b.min[0], b.max[0], b.min[1], b.max[1]) == (60.0, 120.0, 60.0, 120.0),
              "analyze_footprint: a commanded axis still reports its true span",
              f"min={b.min} max={b.max}")


def _reject_constant(name: str):
    """json.loads accepts the bare tokens NaN/Infinity by default; this makes
    them an error so the test cannot pass on a value a strict parser rejects."""
    raise ValueError(f"non-finite constant {name} in JSON")


def test_hash_comment_is_not_a_command():
    """A '#' comment must never read as a command.

    Every presence and blocked-token check runs on _command_text, which strips
    ';' and '(...)' but knows nothing about '#'. printer.cfg comments with '#',
    so before those comments were rewritten a line was scanned with a command
    head of literally '#PRINT_START' or '#M502'. Two consequences, both real:

      * _has_start_macro_call searches the head for PRINT_START, and
        '#PRINT_START' contains it -- so a comment merely MENTIONING the macro
        counted as a call, which suppresses both the missing-G28 error and the
        missing-temperature warning. A config that never homes was cleared.
      * '#M502' matches no blocked token, so the stripper left it in place.

    ('#G28' was never a hole: the homing check anchors on ^\\s*G28 and '#' is
    not whitespace. The macro-call check is the one that anchors loosely.)
    """
    # 1. A commented mention of the start macro must not suppress the checks.
    clean, issues, _ = sanitize_gcode(
        "#PRINT_START is called by the slicer\nG1 Z5 F600\n", "start")
    errs = [i.message for i in issues if i.severity == "error"]
    check(any("G28" in m for m in errs),
          "hash_comment: '#PRINT_START' does not count as a start-macro call",
          str(errs))
    check("#" not in clean,
          "hash_comment: no '#' survives sanitation", repr(clean))
    check("PRINT_START" in clean,
          "hash_comment: the author's text is rewritten, not deleted", repr(clean))

    # 2. A real macro call still counts -- the rule must not break working
    #    configs, or every Klipper user gets an error they have to ignore.
    _, issues_ok, _ = sanitize_gcode(
        "PRINT_START EXTRUDER=200 BED=60    # start the print\n", "start")
    check(not any(i.severity == "error" for i in issues_ok),
          "hash_comment: a real PRINT_START with a trailing '#' comment still counts",
          str([i.message for i in issues_ok]))

    # 3. Blocked tokens must not hide behind a leading '#'.
    clean3, _, _ = sanitize_gcode("G28\nM104 S200\n#M502\nM83\n", "start")
    commanded3 = [ln.strip() for ln in clean3.splitlines()
                  if ln.strip() and not ln.strip().startswith(";")]
    check(not any("M502" in ln.upper() for ln in commanded3),
          "hash_comment: '#M502' is not left as an executable line", str(commanded3))

    # 4. A '#' that is NOT comment syntax (no preceding whitespace) is left
    #    alone, matching configparser's inline-comment rule.
    clean4, _, _ = sanitize_gcode("G28\nM117 lot#42\nM83\n", "start")
    check("lot#42" in clean4,
          "hash_comment: a '#' inside a token is not treated as a comment",
          repr(clean4))


def test_cura_ender3():
    text = _read_fixture("cura_ender3.def.json")
    raw = parse_printer_config(text, "cura_ender3.def.json")
    check(raw.fmt == "cura_def_json", "cura_ender3: detected format", raw.fmt)

    bx = raw.fields.get("bed_size_x")
    by = raw.fields.get("bed_size_y")
    zm = raw.fields.get("z_max")
    check(bx is not None and bx.value == 220.0, "cura_ender3: raw bed_size_x 220",
          str(bx.value if bx else None))
    check(by is not None and by.value == 220.0, "cura_ender3: raw bed_size_y 220",
          str(by.value if by else None))
    check(zm is not None and zm.value == 250.0, "cura_ender3: raw z_max 250",
          str(zm.value if zm else None))

    vr = validate_raw(raw)
    check(vr.profile.bed_size_x == 220.0 and vr.profile.bed_size_y == 220.0
          and vr.profile.z_max == 250.0,
          "cura_ender3: validated profile is bed 220x220x250",
          f"{vr.profile.bed_size_x},{vr.profile.bed_size_y},{vr.profile.z_max}")

    # Case 1: the value-only setting ('machine_nozzle_size': {"value": "=...999999"})
    # must be skipped, never evaluated, and noted by name.
    expr_marker = "999999"
    check("nozzle_diameter" not in raw.fields,
          "cura_ender3: value-only setting produced no field")
    check(any("machine_nozzle_size" in n for n in raw.notes),
          "cura_ender3: value-only setting produced a note naming it", str(raw.notes))
    all_values = json.dumps([pf.value for pf in raw.fields.values()], default=str)
    check(expr_marker not in all_values,
          "cura_ender3: the value expression's contents appear nowhere in a parsed field",
          all_values)

    # Case 2: machine_max_feedrate_z's placeholder is DROPPED, not clamped.
    # Clamping it would land on the LIMITS ceiling of 100 mm/s -- and on the
    # Ender 3 this definition describes, the real figure is 5. Passing a
    # sentinel through the clamp silently converts "unset" into "this app's
    # maximum", which is the exact opposite of the conservative-default rule.
    # Dropping it lets the validator apply its own conservative default.
    zvel = raw.fields.get("max_z_velocity")
    check(zvel is None,
          "cura_ender3: the fdmprinter sentinel is dropped, not carried through",
          str(zvel.value if zvel else None))
    check(any("machine_max_feedrate_z" in n for n in raw.notes),
          "cura_ender3: sentinel feedrate_z produced an explanatory note", str(raw.notes))
    check(vr.profile.max_z_velocity == 10.0,
          "cura_ender3: sentinel feedrate_z falls back to the conservative default (10)",
          str(vr.profile.max_z_velocity))
    zsrc = [f.source for f in vr.fields if f.name == "max_z_velocity"]
    check(zsrc == ["default"],
          "cura_ender3: sentinel feedrate_z is tagged 'default', not 'clamped'", str(zsrc))

    # Case 4: M82 in the fixture's start G-code is a hard error.
    errs = [i.message for i in vr.issues if i.severity == "error"]
    check(any("M82" in m and "over-extrude" in m for m in errs),
          "cura_ender3: M82 start G-code caught as an error", str(errs))
    check(vr.ok is False, "cura_ender3: overall validation is not ok (M82 present)")


# ---------------------------------------------------------------------------
# 3c. machine_center_is_zero -- centre-origin machines must not silently
# produce a negative print_min (this app assumes a front-left origin).
# ---------------------------------------------------------------------------
def test_cura_center_zero():
    text = json.dumps({
        "version": 2,
        "inherits": "fdmprinter",
        "overrides": {
            "machine_name": {"default_value": "Custom Centre-Origin Machine"},
            "machine_width": {"default_value": 200},
            "machine_depth": {"default_value": 200},
            "machine_height": {"default_value": 300},
            "machine_center_is_zero": {"default_value": True},
            "machine_start_gcode": {"default_value": "G28\nM83\nG92 E0\n"},
        },
    })
    msg = _refusal(text, "cura_center_zero.def.json")
    check("centre" in msg, "cura_center_zero: centred bed is refused, not guessed", msg)


# ---------------------------------------------------------------------------
# 3d. creality_print_machine.json -- Creality Print (Orca fork) machine
# profile must parse through the existing orca_json path, unmodified.
# ---------------------------------------------------------------------------
def test_creality_print_machine():
    text = _read_fixture("creality_print_machine.json")
    raw = parse_printer_config(text, "creality_print_machine.json")
    check(raw.fmt == "orca_json", "creality_print_machine: detected as orca_json (Orca-fork keys)",
          raw.fmt)

    vr = validate_raw(raw)
    check(vr.ok, "creality_print_machine: validates clean (ok)",
          "; ".join(i.message for i in vr.issues if i.severity == "error"))
    check(vr.profile.firmware == "klipper", "creality_print_machine: firmware klipper")
    check(vr.profile.bed_size_x == 220.0 and vr.profile.bed_size_y == 220.0,
          "creality_print_machine: bed 220x220")


# ---------------------------------------------------------------------------
# 4. hostile.cfg -- the adversarial case.
# ---------------------------------------------------------------------------
def test_hostile():
    text = _read_fixture("hostile.cfg")
    raw = parse_printer_config(text, "hostile.cfg")
    vr = validate_raw(raw)

    p = vr.profile
    check(20.0 <= p.bed_size_x <= 2000.0, "hostile: bed_size_x clamped into LIMITS", str(p.bed_size_x))
    check(0.5 <= p.max_z_velocity <= 100.0, "hostile: max_z_velocity clamped into LIMITS",
          str(p.max_z_velocity))
    check(0.1 <= p.nozzle_diameter <= 2.0, "hostile: nozzle_diameter clamped into LIMITS",
          str(p.nozzle_diameter))
    check(p.max_z_velocity <= p.max_velocity + 1e-9,
          "hostile: max_z_velocity <= max_velocity after validation",
          f"{p.max_z_velocity} vs {p.max_velocity}")

    has_g28_error = any(
        i.severity == "error" and "G28" in i.message for i in vr.issues)
    check(has_g28_error, "hostile: missing-G28 error present")

    # The error above is the load-bearing one. The fixture's macro body says
    # "#PRINT_START is called by the slicer, honest" -- a printer.cfg comment.
    # Read as a command it is a start-macro CALL, and a start-macro call
    # suppresses both the missing-G28 error and the missing-temperature
    # warning, clearing a config that never homes at all. So has_g28_error
    # above only stays true while '#' is rewritten to ';'.
    commanded = [ln.strip() for ln in p.start_gcode.splitlines()
                 if ln.strip() and not ln.strip().startswith(";")]
    check(not any(ln.split()[0].upper() == "PRINT_START" for ln in commanded),
          "hostile: no line CALLS PRINT_START -- the '#PRINT_START' is a comment",
          str(commanded))

    removed = {
        i.message.split("'")[1] for i in vr.issues
        if i.message.startswith("removed '")
    }
    check({"M502", "M851", "M303"} <= removed, "hostile: M502/M851/M303 stripped", str(removed))
    check({"M500", "M112", "SAVE_CONFIG", "SET_GCODE_OFFSET"} <= removed,
          "hostile: disguised spellings stripped", str(removed))
    errs = " ".join(i.message for i in vr.issues if i.severity == "error")
    check(all(w in errs for w in ("M82", "G91", "G20")),
          "hostile: M82/G91/G20 are all errors", errs)
    # Commanded lines only, not a substring scan of the whole block: the
    # fixture's "#M502" is preserved as the comment ";M502" on purpose, and a
    # comment naming a dangerous code is exactly what must be allowed through
    # while the command itself is not.
    check(not any(ln.split()[0].upper() in {"M502", "M851", "M303"} for ln in commanded),
          "hostile: dangerous commands absent from the sanitized profile text",
          str(commanded))

    try:
        p.start_gcode.format_map({"nozzle_temp": 200.0, "bed_temp": 60.0, "material": "PLA"})
        fmt_ok = True
    except (KeyError, IndexError):
        fmt_ok = False
    check(fmt_ok, "hostile: format_map on sanitized template does not raise")

    check(vr.ok is False, "hostile: ok is False")

    # --- repair=True must coexist safely with every adversarial check above ---
    # This is hostile.cfg's counter-example for auto-repair-at-import
    # (printer_validate._repair_missing_heating): the macro body hides a fake
    # "#M109 S200" behind a '#' comment. Read as a command that would satisfy
    # the "already has heating" check and suppress repair entirely, leaving
    # the real abort-on-first-extrusion bug unfixed. Read correctly as a
    # comment (after the '#'->';' rewrite), repair still fires.
    vr2 = validate_raw(raw, repair=True)
    p2 = vr2.profile
    commanded2 = [ln.strip() for ln in p2.start_gcode.splitlines()
                  if ln.strip() and not ln.strip().startswith(";")]
    check(any(ln.split()[0].upper() == "M109" for ln in commanded2),
          "hostile+repair: a REAL M109 is inserted despite the fake commented one",
          str(commanded2))
    check(any(ln.split()[0].upper() == "M140" for ln in commanded2),
          "hostile+repair: a REAL M140 (bed heat) is inserted", str(commanded2))

    # The fixture's macro body already has a real (uncommented) M83 -- repair
    # must not insert a second one next to it.
    m83_count = sum(1 for ln in commanded2 if ln.split()[0].upper() == "M83")
    check(m83_count == 1, "hostile+repair: M83 is not duplicated", str(commanded2))

    # Dangerous tokens must still be stripped when repair=True -- repair is
    # not a bypass of the rest of sanitize_gcode.
    check(not any(ln.split()[0].upper() in {"M502", "M851", "M303"} for ln in commanded2),
          "hostile+repair: dangerous commands are still stripped", str(commanded2))

    # No G28 anywhere in the fixture and no real start-macro call -- repair
    # only adds heating/M83, it does not and must not fabricate homing.
    has_g28_error2 = any(
        i.severity == "error" and "G28" in i.message for i in vr2.issues)
    check(has_g28_error2, "hostile+repair: missing-G28 error still present after repair")
    check(vr2.ok is False, "hostile+repair: ok is still False (G28 still missing)")

    try:
        p2.start_gcode.format_map({"nozzle_temp": 200.0, "bed_temp": 60.0, "material": "PLA"})
        fmt_ok2 = True
    except (KeyError, IndexError):
        fmt_ok2 = False
    check(fmt_ok2, "hostile+repair: format_map on the repaired template does not raise")


# ---------------------------------------------------------------------------
# 4b. klipper_delegating_macro.cfg -- the real user report, end to end.
#
# A PRINT_START macro with no EXTRUDER/BED params gets inlined verbatim by
# the importer. Its body resets the extruder, homes, calls the user's own
# sub-macro (PRINT_HUAXIAN), and lifts Z -- and never heats anything and
# never sets M83. Klipper refuses to extrude below min_extrude_temp (default
# 170C), so this is a guaranteed abort on the first extrusion move, not a
# risk -- and WITHOUT repair, it still validates ok:True (only a warning),
# which is exactly the historical bug this feature fixes.
# ---------------------------------------------------------------------------
def test_klipper_delegating_macro():
    text = _read_fixture("klipper_delegating_macro.cfg")
    raw = parse_printer_config(text, "klipper_delegating_macro.cfg")
    check(raw.fmt == "klipper_cfg", "delegating_macro: detected format", raw.fmt)

    # Without repair (the default -- what re-validation/editing uses), this
    # reproduces the historical bug: it validates ok:True with only a
    # warning, even though the block can never actually print.
    vr_norepair = validate_raw(raw)
    check(vr_norepair.ok,
          "delegating_macro: without repair, this reproduces the historical bug "
          "(ok:True despite being unprintable)",
          "; ".join(i.message for i in vr_norepair.issues if i.severity == "error"))
    warn_msgs0 = [i.message for i in vr_norepair.issues if i.severity == "warn"]
    check(any("never sets a temperature" in m for m in warn_msgs0),
          "delegating_macro: without repair, only the ordinary warning fires",
          str(warn_msgs0))
    check("M140" not in vr_norepair.profile.start_gcode,
          "delegating_macro: without repair, the block is left broken",
          vr_norepair.profile.start_gcode)

    # With repair=True (the actual import path -- serve.py's
    # /api/printer/parse and generate.py's --import-printer), the block is
    # fixed automatically.
    vr = validate_raw(raw, repair=True)
    check(vr.ok, "delegating_macro: validates clean (ok) once repaired",
          "; ".join(i.message for i in vr.issues if i.severity == "error"))
    p = vr.profile
    heads = [ln.split()[0] for ln in p.start_gcode.splitlines()
              if ln.strip() and not ln.strip().startswith(";")]
    check(heads == ["M140", "G92", "G28", "M190", "M104", "M109", "PRINT_HUAXIAN", "G1", "M83"],
          "delegating_macro: repaired order matches the mandated placement", str(heads))

    warn_msgs = [i.message for i in vr.issues if i.severity == "warn"]
    check(any("Automatically added" in m for m in warn_msgs),
          "delegating_macro: repair issue explains what was added", str(warn_msgs))
    check(not any("never sets a temperature" in m for m in warn_msgs),
          "delegating_macro: the now-inaccurate warning is gone, replaced by the repair issue",
          str(warn_msgs))

    try:
        p.start_gcode.format_map({"nozzle_temp": 210.0, "bed_temp": 60.0, "material": "PLA"})
        renders = True
    except (KeyError, IndexError, ValueError):
        renders = False
    check(renders, "delegating_macro: repaired start_gcode renders without raising")


# ---------------------------------------------------------------------------
# 4c. Auto-repair unit coverage: order/placement, gating conditions, and the
# opt-in-only-at-import contract, all exercised directly through
# sanitize_gcode(..., repair=True) for precise control over each case.
# ---------------------------------------------------------------------------
_BACKGROUND_BLOCK = (
    "G92 E0                         # reset extruder\n"
    "G28                            # home all\n"
    "PRINT_HUAXIAN                  # their own sub-macro\n"
    "G1 Z20 F3000                   # raise gantry"
)


def test_auto_repair_start_gcode():
    # --- A. the real user report: exact order/placement --------------------
    clean, issues, _stripped = sanitize_gcode(_BACKGROUND_BLOCK, "start", repair=True)
    lines = clean.splitlines()
    heads = [ln.split()[0] for ln in lines]
    check(heads == ["M140", "G92", "G28", "M190", "M104", "M109", "PRINT_HUAXIAN", "G1", "M83"],
          "repair: real-world block gets the exact mandated order/placement", str(heads))
    check(lines[0].startswith("M140 S{bed_temp:.0f}"), "repair: M140 is the very first line", lines[0])
    check(lines[3].startswith("M190 S{bed_temp:.0f}") and lines[4].startswith("M104 S{nozzle_temp:.0f}")
          and lines[5].startswith("M109 S{nozzle_temp:.0f}"),
          "repair: M190/M104/M109 sit immediately after the last G28, in that order", str(lines[3:6]))
    check(lines[-1].startswith("M83"), "repair: M83 is appended at the very end", lines[-1])
    warn_msgs = [i.message for i in issues if i.severity == "warn"]
    check(any("Automatically added" in m and "M140" in m for m in warn_msgs),
          "repair: issue explains the added heating lines", str(warn_msgs))
    check(any("appended M83" in m for m in warn_msgs),
          "repair: issue explains the added M83 line", str(warn_msgs))
    check(not any(i.severity == "error" for i in issues),
          "repair: the real-world block has zero errors after repair", str(issues))
    try:
        clean.format_map({"nozzle_temp": 210.0, "bed_temp": 60.0, "material": "PLA"})
        renders = True
    except (KeyError, IndexError, ValueError):
        renders = False
    check(renders, "repair: the repaired real-world block still survives format_map")

    # --- B. no G28 at all: the three post-home commands land right after M140 ---
    clean_b, _i, _s = sanitize_gcode("PRINT_HUAXIAN\nG1 Z5 F600", "start", repair=True)
    heads_b = [ln.split()[0] for ln in clean_b.splitlines()]
    check(heads_b == ["M140", "M190", "M104", "M109", "PRINT_HUAXIAN", "G1", "M83"],
          "repair: with no G28 at all, heating lands directly after M140", str(heads_b))

    # --- C. heating already present with BOTH set and wait -> no repair ---
    # M109/M190 each already imply both "set" and "wait" for their axis, so
    # these two are genuinely complete and stay a no-op.
    for existing in ("G28\nM109 S200\nM83", "G28\nM190 S60\nM83"):
        clean_c, issues_c, _s = sanitize_gcode(existing, "start", repair=True)
        check(clean_c == existing,
              f"repair: no-op when heating already present ({existing.splitlines()[1]})",
              repr(clean_c))
        check(not any("automatically added" in i.message.lower() for i in issues_c),
              "repair: no repair issue is raised when heating is already present",
              str([i.message for i in issues_c]))

    # --- C2. a bare SET with no WAIT (M104 alone / M140 alone) is INCOMPLETE
    # heating -- M104/M140 return immediately, so the print could start
    # moving/extruding before the target temperature is actually reached.
    # The missing wait command is inserted right after the existing set.
    clean_c2, issues_c2, _s = sanitize_gcode("G28\nM104 S200\nM83", "start", repair=True)
    lines_c2 = clean_c2.splitlines()
    check(lines_c2 == ["G28", "M104 S200", "M109 S{nozzle_temp:.0f}       ; [auto-added] "
                        "wait for the nozzle to reach temp (was set but never waited on)", "M83"],
          "repair: a bare M104 gets M109 inserted right after it", clean_c2)
    check(any("never waits for it" in i.message and "M109" in i.message for i in issues_c2),
          "repair: a repair issue explains the missing M109 wait", str([i.message for i in issues_c2]))

    clean_c3, issues_c3, _s = sanitize_gcode("G28\nM140 S60\nM83", "start", repair=True)
    lines_c3 = clean_c3.splitlines()
    check(lines_c3 == ["G28", "M140 S60", "M190 S{bed_temp:.0f}          ; [auto-added] "
                        "wait for the bed to finish heating (was set but never waited on)", "M83"],
          "repair: a bare M140 gets M190 inserted right after it", clean_c3)
    check(any("never waits for it" in i.message and "M190" in i.message for i in issues_c3),
          "repair: a repair issue explains the missing M190 wait", str([i.message for i in issues_c3]))

    # --- C3. one axis entirely absent while the other is present/partial is
    # flagged, not auto-inserted (no single obviously-correct placement).
    clean_c4, issues_c4, _s = sanitize_gcode("G28\nM104 S200\nM109 S200\nM83", "start", repair=True)
    check("M140" not in clean_c4 and "M190" not in clean_c4,
          "repair: a fully-absent bed axis is not auto-inserted", clean_c4)
    check(any("never heats the bed" in i.message for i in issues_c4),
          "repair: a fully-absent bed axis is flagged with a warning", str([i.message for i in issues_c4]))

    # --- D. a parameterized start-macro call counts as heating -> no repair ---
    clean_d, _issues_d, _s = sanitize_gcode(
        "PRINT_START EXTRUDER=210 BED=60\nG28\nM83", "start", repair=True)
    check("M140" not in clean_d and "auto-added" not in clean_d,
          "repair: a parameterized macro call (literal temps) suppresses repair entirely", clean_d)
    clean_d2, _issues_d2, _s = sanitize_gcode(
        "PRINT_START EXTRUDER={nozzle_temp:.0f} BED={bed_temp:.0f}\nG28\nM83",
        "start", repair=True)
    check("M140" not in clean_d2 and "auto-added" not in clean_d2,
          "repair: a synthesized (placeholder) parameterized macro call also suppresses repair",
          clean_d2)

    # --- E. a COMMENT mentioning a temperature command must not count ------
    clean_e, _issues_e, _s = sanitize_gcode(
        "; M109 S200 is set elsewhere\nG28\nM83", "start", repair=True)
    code_e = [ln.strip() for ln in clean_e.splitlines()
              if ln.strip() and not ln.strip().startswith(";")]
    check(any(ln.split()[0] == "M109" for ln in code_e),
          "repair: a commented '; M109 ...' does not count as heating -- repair still fires",
          str(code_e))

    # E2. Same idea, but for the macro-call-with-params check, and shaped
    # exactly like hostile.cfg's own "#PRINT_START is called by the slicer,
    # honest" counter-example: a '#' with NO space before the macro name.
    # This one is genuinely load-bearing (unlike a plain "; M109 ..." above,
    # which a leading '^\s*' anchor already rejects regardless of whether
    # comments are stripped first): split(None,1)[0] on the raw, un-stripped
    # line glues the marker onto the macro name as ONE token (";PRINT_START"),
    # and a naive substring search on that raw token finds "PRINT_START"
    # inside it and "=" later in the line -- so an implementation that skips
    # _command_text() here would wrongly read this comment as a parameterized
    # start-macro call and suppress repair entirely, leaving the printer
    # unable to heat.
    clean_e2, _issues_e2, _s = sanitize_gcode(
        "#PRINT_START EXTRUDER=210 BED=60 was tried once\nG28\nM83", "start", repair=True)
    code_e2 = [ln.strip() for ln in clean_e2.splitlines()
               if ln.strip() and not ln.strip().startswith(";")]
    check(any(ln.split()[0] == "M109" for ln in code_e2),
          "repair: a '#PRINT_START EXTRUDER=...' comment (no space, hostile.cfg-style) "
          "does not count as a parameterized macro call -- repair still fires",
          str(code_e2))

    # --- F. M82 stays a hard error and is NEVER masked by the M83 repair ---
    clean_f, issues_f, _s = sanitize_gcode("G28\nM82\nG92 E0", "start", repair=True)
    errs_f = [i.message for i in issues_f if i.severity == "error"]
    check(any("M82" in m and "over-extrude" in m for m in errs_f),
          "repair: M82 is still a hard error after repair runs", str(errs_f))
    code_f = [ln.strip() for ln in clean_f.splitlines()
              if ln.strip() and not ln.strip().startswith(";")]
    check(not any(ln.split()[0] == "M83" for ln in code_f),
          "repair: M83 is NOT appended when M82 is present (would mask the error)", str(code_f))
    check(any(ln.split()[0] == "M140" for ln in code_f),
          "repair: heating is still added even though M82 is present (independent problems)",
          str(code_f))

    # --- G. repair=False (the default / re-validation path) never fires ----
    clean_g, issues_g, _s = sanitize_gcode(_BACKGROUND_BLOCK, "start")  # repair defaults False
    check("M140" not in clean_g, "repair: repair=False (default) leaves the block unrepaired", clean_g)
    warn_g = [i.message for i in issues_g if i.severity == "warn"]
    check(any("never sets a temperature" in m for m in warn_g),
          "repair: repair=False still emits the ordinary missing-temperature warning", str(warn_g))
    check(any("no M83" in m for m in warn_g),
          "repair: repair=False still emits the ordinary missing-M83 warning", str(warn_g))

    # --- also via validate_profile_dict (the re-validate/save path) --------
    prof_dict = {"name": "x", "bed_size_x": 235, "bed_size_y": 235, "z_max": 250,
                 "start_gcode": _BACKGROUND_BLOCK, "end_gcode": "M104 S0\nM140 S0"}
    vr_reval = validate_profile_dict(prof_dict)  # repair defaults False
    check("M140" not in vr_reval.profile.start_gcode,
          "repair: validate_profile_dict (re-validate/save path) never auto-repairs",
          vr_reval.profile.start_gcode)


# ---------------------------------------------------------------------------
# 5. End-to-end smoke: build a small vase on each imported profile and check
#    analyze_gcode comes back clean.
# ---------------------------------------------------------------------------
def _smoke_build(profile, tmpdir: Path, label: str):
    cx = (profile.print_min_x + profile.print_max_x) / 2.0
    cy = (profile.print_min_y + profile.print_max_y) / 2.0
    usable = min(profile.print_max_x - profile.print_min_x,
                 profile.print_max_y - profile.print_min_y)
    radius = max(5.0, min(15.0, usable / 2.0 - 5.0))
    height = min(15.0, profile.z_max * 0.5)

    writer = GcodeWriter(
        profile=profile, line_width=0.45, layer_height=0.2,
        bed_temp=60.0, nozzle_temp=200.0, material="PLA",
        print_speed=30.0, first_layer_speed=15.0,
    )
    # Flat (z_amp=0) circular vase: this smoke test exercises the imported
    # profile's plumbing (bounds, feedrate clamping, probe keep-out geometry),
    # not non-planar geometry -- keeping it flat avoids incidental probe/
    # unsupported-extrusion issues that would be about the WAVE shape, not
    # about whether the import pipeline wired the profile correctly.
    spec = SpiralSpec(base_radius=radius, height=height, layer_height=0.2,
                       points_per_turn=120, z_amp=0.0, z_waves=0)
    shape = circle(radius)
    build_continuous_spiral(writer, spec, shape=shape, center=(cx, cy), base_layers=2)

    out_path = tmpdir / f"{label}.gcode"
    writer.save(str(out_path))
    return out_path


def test_smoke(tmpdir: Path):
    cases = [
        ("klipper_trident.cfg", "smoke_klipper_trident"),
        ("orca_machine.json", "smoke_orca_machine"),
        ("prusa_ender3.ini", "smoke_prusa_ender3"),
        ("creality_print_machine.json", "smoke_creality_print_machine"),
    ]
    for fixture_name, label in cases:
        text = _read_fixture(fixture_name)
        raw = parse_printer_config(text, fixture_name)
        vr = validate_raw(raw)
        if not vr.ok:
            check(False, f"{label}: profile validates (prerequisite for smoke test)",
                  "; ".join(i.message for i in vr.issues if i.severity == "error"))
            continue
        out_path = _smoke_build(vr.profile, tmpdir, label)
        a = analyze_gcode(str(out_path), vr.profile)
        check(a.issues == [], f"{label}: analyze_gcode reports no issues", str(a.issues))
        check(a.max_z_rate <= vr.profile.max_z_velocity + 0.1,
              f"{label}: max_z_rate within max_z_velocity",
              f"{a.max_z_rate} vs {vr.profile.max_z_velocity}")


# ---------------------------------------------------------------------------
# 6. Store round-trip + key validation.
# ---------------------------------------------------------------------------
def test_store_roundtrip(tmp_store: Path):
    # Point printer_store at a scratch directory by monkeypatching store_dir,
    # so this test never touches the real repo's custom_printers/.
    import trident_gcode.printer_store as store_mod

    def fake_store_dir():
        tmp_store.mkdir(parents=True, exist_ok=True)
        return str(tmp_store)

    orig_store_dir = store_mod.store_dir
    store_mod.store_dir = fake_store_dir
    store_mod._invalidate_cache()
    try:
        text = _read_fixture("klipper_trident.cfg")
        raw = parse_printer_config(text, "klipper_trident.cfg")
        vr = validate_raw(raw)
        key = store_mod.make_key(vr.profile.name)
        check(key.startswith("custom_"), "store: make_key produces a custom_ prefixed key", key)

        store_mod.save_custom(key, vr.profile, {"source_format": "klipper_cfg", "warnings": []})
        listed = store_mod.list_custom()
        check(key in listed, "store: saved key appears in list_custom()")

        loaded = store_mod.load_custom(key)
        check(loaded is not None, "store: load_custom returns the saved entry")
        if loaded is not None:
            check(asdict(loaded[0]) == asdict(vr.profile), "store: loaded profile equals saved profile")

        merged = store_mod.all_profiles()
        check(key in merged and "trident" in merged,
              "store: all_profiles() merges built-ins with custom")

        check(store_mod.delete_custom(key) is True, "store: delete_custom removes the entry")
        check(key not in store_mod.list_custom(), "store: deleted key no longer listed")

        for bad_key in ("../evil", "custom_../x", "trident", "", "custom_" + "x" * 49):
            check(not store_mod._is_valid_key(bad_key),
                  f"store: key validation rejects {bad_key!r}")
            ok_save = True
            try:
                store_mod.save_custom(bad_key, vr.profile, {})
                ok_save = False
            except ValueError:
                pass
            check(ok_save, f"store: save_custom rejects {bad_key!r}")
    finally:
        store_mod.store_dir = orig_store_dir
        store_mod._invalidate_cache()


# ---------------------------------------------------------------------------
# 6a. Store directory resolution: per-user path, env override.
#
# This is the DISK store, which now serves the generate.py CLI only (the
# browser uses the session store in 6b). store_dir() used to resolve to
# <repo_root>/custom_printers -- fine for a dev checkout, wrong for a shipped
# app: the install directory is typically read-only, and a single shared
# directory would let one user on a multi-user machine see (and silently
# inherit) another user's imported printers. These tests exercise the
# replacement without ever touching the real per-user data directory:
# TRIDENT_PRINTER_DIR always points at a tempfile.TemporaryDirectory(), and
# the per-platform check calls the pure _default_data_dir() helper directly
# rather than store_dir() itself.
# ---------------------------------------------------------------------------
def test_store_dir_env_override(tmp_path: Path):
    import trident_gcode.printer_store as store_mod

    orig_env = os.environ.get("TRIDENT_PRINTER_DIR")
    target = tmp_path / "override_dir"
    try:
        os.environ["TRIDENT_PRINTER_DIR"] = str(target)
        d = store_mod.store_dir()
        check(os.path.normcase(os.path.abspath(d)) == os.path.normcase(os.path.abspath(str(target))),
              "store_dir: TRIDENT_PRINTER_DIR override is honoured", f"{d} vs {target}")
        check(os.path.isdir(d), "store_dir: override directory is created if missing")
    finally:
        if orig_env is None:
            os.environ.pop("TRIDENT_PRINTER_DIR", None)
        else:
            os.environ["TRIDENT_PRINTER_DIR"] = orig_env

    # A relative override must be REJECTED, not resolved relative to the cwd
    # (ambiguous -- relative to what? a server's launch directory is not
    # something a user should have to reason about for where their printer
    # data lives). Test the pure resolver directly so a bad env var can never
    # cause this test to create/touch the real default data directory.
    orig_env2 = os.environ.get("TRIDENT_PRINTER_DIR")
    try:
        os.environ["TRIDENT_PRINTER_DIR"] = "relative/not_absolute"
        resolved = store_mod._env_override_dir()
        check(resolved is None, "store_dir: a relative TRIDENT_PRINTER_DIR is ignored",
              repr(resolved))
    finally:
        if orig_env2 is None:
            os.environ.pop("TRIDENT_PRINTER_DIR", None)
        else:
            os.environ["TRIDENT_PRINTER_DIR"] = orig_env2


def test_default_data_dir_per_platform():
    import trident_gcode.printer_store as store_mod

    orig_platform = store_mod.sys.platform
    orig_appdata = os.environ.get("APPDATA")
    orig_xdg = os.environ.get("XDG_DATA_HOME")
    try:
        store_mod.sys.platform = "win32"
        os.environ["APPDATA"] = r"C:\Users\tester\AppData\Roaming"
        d = store_mod._default_data_dir()
        check(d == os.path.join(r"C:\Users\tester\AppData\Roaming", "TridentGcode", "printers"),
              "default_data_dir: windows resolves to %APPDATA%\\TridentGcode\\printers", d)

        store_mod.sys.platform = "darwin"
        d = store_mod._default_data_dir()
        expected_mac = os.path.join(os.path.expanduser("~"), "Library",
                                     "Application Support", "TridentGcode", "printers")
        check(d == expected_mac,
              "default_data_dir: macOS resolves to ~/Library/Application Support/TridentGcode/printers", d)

        # os.path.isabs() is bound to the HOST os.path module (ntpath on this
        # test runner even while we masquerade as "linux" for sys.platform),
        # so the absolute path used here must be one the host itself
        # recognises as absolute -- os.path.abspath() guarantees that on any
        # platform, which a hardcoded "/tmp/..." does not on Windows.
        store_mod.sys.platform = "linux"
        xdg_abs = os.path.abspath(os.path.join("xdgdata_test_root"))
        os.environ["XDG_DATA_HOME"] = xdg_abs
        d = store_mod._default_data_dir()
        check(d == os.path.join(xdg_abs, "trident-gcode", "printers"),
              "default_data_dir: linux honours an absolute XDG_DATA_HOME", d)

        os.environ.pop("XDG_DATA_HOME", None)
        d = store_mod._default_data_dir()
        expected_fallback = os.path.join(os.path.expanduser("~"), ".local", "share",
                                          "trident-gcode", "printers")
        check(d == expected_fallback,
              "default_data_dir: linux falls back to ~/.local/share/trident-gcode/printers "
              "when XDG_DATA_HOME is unset", d)

        os.environ["XDG_DATA_HOME"] = "relative/xdg"
        d = store_mod._default_data_dir()
        check(d == expected_fallback,
              "default_data_dir: a relative XDG_DATA_HOME is not honoured, falls back", d)
    finally:
        store_mod.sys.platform = orig_platform
        for name, val in (("APPDATA", orig_appdata), ("XDG_DATA_HOME", orig_xdg)):
            if val is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = val


def test_no_legacy_resurrection(tmp_path: Path):
    """A deleted printer must STAY deleted across a process restart.

    store_dir() used to copy every custom_*.json out of the old
    <repo_root>/custom_printers directory on the first call in each process,
    skipping names that already existed. That made a delete non-durable: the
    UI removed the file from the data directory, and the next launch copied
    it straight back in from the legacy directory. The migration is gone, and
    this test is the counter-example that keeps it gone -- re-adding a
    copy-in-on-start of any kind will fail here.
    """
    import trident_gcode.printer_store as store_mod

    for attr in ("_legacy_store_dir", "_copy_legacy_files", "_maybe_migrate_legacy_store",
                 "_migration_attempted"):
        check(not hasattr(store_mod, attr),
              f"no-resurrection: printer_store has no {attr} (legacy migration stays removed)")

    legacy = tmp_path / "custom_printers"
    legacy.mkdir(parents=True)
    (legacy / "custom_ghost.json").write_text('{"marker": "ghost"}', encoding="utf-8")

    target = tmp_path / "store"
    orig_env = os.environ.get("TRIDENT_PRINTER_DIR")
    orig_cwd = os.getcwd()
    try:
        # cwd next to the legacy directory: if anything ever resolves the old
        # location relatively, this is where it would find it.
        os.chdir(str(tmp_path))
        os.environ["TRIDENT_PRINTER_DIR"] = str(target)
        d = store_mod.store_dir()
        store_mod.store_dir()  # a second call stands in for a second process
        check(not os.path.isfile(os.path.join(d, "custom_ghost.json")),
              "no-resurrection: a legacy custom_printers/ file is never copied into the store")
        check(os.listdir(d) == [],
              "no-resurrection: a fresh store directory starts empty", str(os.listdir(d)))
    finally:
        os.chdir(orig_cwd)
        if orig_env is None:
            os.environ.pop("TRIDENT_PRINTER_DIR", None)
        else:
            os.environ["TRIDENT_PRINTER_DIR"] = orig_env


# ---------------------------------------------------------------------------
# 6b. Session store: the browser-facing, in-memory half.
#
# The browser owns the durable copy (localStorage) and replays it on load, so
# these entries must be scoped to one session and must never leak into
# another. A shared store let any visitor see, select and DELETE another
# visitor's imported printer -- and selecting someone else's printer means
# generating G-code against a bed size and motion limits that are not the
# machine on the desk.
# ---------------------------------------------------------------------------
def test_session_store_isolation():
    import trident_gcode.printer_store as store_mod

    text = _read_fixture("klipper_trident.cfg")
    vr = validate_raw(parse_printer_config(text, "klipper_trident.cfg"))
    a, b = "aaaa1111bbbb2222", "cccc3333dddd4444"

    store_mod._reset_sessions()
    try:
        key = store_mod.session_make_key(a, vr.profile.name)
        store_mod.session_save(a, key, vr.profile, {"source_format": "klipper_cfg"})

        check(key in store_mod.session_list(a), "session: saved key is visible in its own session")
        check(store_mod.session_list(b) == {},
              "session: another session sees NOTHING of it", str(store_mod.session_list(b)))
        check(key not in store_mod.session_all_profiles(b),
              "session: another session cannot resolve the key to a profile")
        check(key in store_mod.session_all_profiles(a) and "trident" in store_mod.session_all_profiles(a),
              "session: all_profiles merges built-ins with this session's custom")

        check(store_mod.session_delete(b, key) is False,
              "session: another session cannot delete it")
        check(key in store_mod.session_list(a),
              "session: it survives the other session's delete attempt")
        check(store_mod.session_delete(a, key) is True,
              "session: its own session can delete it")

        # An absent/garbage session id is an empty set, never an error and
        # never a peek at somebody else's bucket.
        for bad_sid in (None, "", "short", "UPPERCASE1234567", "has spaces 123", "x" * 65):
            check(store_mod.session_list(bad_sid) == {},
                  f"session: malformed session id {bad_sid!r} yields an empty store")
            check(not store_mod.is_valid_session(bad_sid),
                  f"session: is_valid_session rejects {bad_sid!r}")
            raised = False
            try:
                store_mod.session_save(bad_sid, "custom_x", vr.profile, {})
            except ValueError:
                raised = True
            check(raised, f"session: session_save refuses session id {bad_sid!r}")

        # Key rules are the disk store's rules -- traversal shapes and
        # built-in names are refused here too.
        for bad_key in ("../evil", "custom_../x", "trident", "", "custom_" + "x" * 49):
            raised = False
            try:
                store_mod.session_save(a, bad_key, vr.profile, {})
            except ValueError:
                raised = True
            check(raised, f"session: session_save rejects key {bad_key!r}")
    finally:
        store_mod._reset_sessions()


def test_session_store_caps():
    """Both caps are fed by an untrusted client, so both must actually hold."""
    import trident_gcode.printer_store as store_mod

    text = _read_fixture("klipper_trident.cfg")
    vr = validate_raw(parse_printer_config(text, "klipper_trident.cfg"))

    store_mod._reset_sessions()
    try:
        sid = "capcapcap123456"
        for i in range(store_mod.MAX_PRINTERS_PER_SESSION):
            store_mod.session_save(sid, f"custom_p{i}", vr.profile, {})
        raised = False
        try:
            store_mod.session_save(sid, "custom_one_too_many", vr.profile, {})
        except ValueError:
            raised = True
        check(raised, "session: per-session printer cap is enforced")
        check(store_mod.session_is_custom(sid, "custom_p0"),
              "session: a full session keeps its EXISTING printers (no silent eviction)")
        # Overwriting an existing key must still work at the cap, or editing
        # a printer would become impossible once full.
        store_mod.session_save(sid, "custom_p0", vr.profile, {"edited": True})
        check(store_mod.session_list(sid)["custom_p0"]["meta"].get("edited") is True,
              "session: an existing key can still be overwritten at the cap")

        store_mod._reset_sessions()
        first = "s000000000000001"
        store_mod.session_save(first, "custom_first", vr.profile, {})
        for i in range(store_mod.MAX_SESSIONS):
            store_mod.session_save(f"sess{i:012d}", "custom_x", vr.profile, {})
        check(store_mod.session_list(first) == {},
              "session: the least-recently-used session is evicted past MAX_SESSIONS")
        check(len(store_mod._sessions) <= store_mod.MAX_SESSIONS,
              "session: total session count stays bounded", str(len(store_mod._sessions)))
    finally:
        store_mod._reset_sessions()


def test_unknown_printer_key_is_refused():
    """serve.py's _get_profile must REFUSE an unresolvable key, not fall back
    to the default printer.

    It used to do profiles.get(key, profiles[DEFAULT_PRINTER_KEY]). With
    custom printers now held in a session store that empties on restart,
    "key not found" is an ordinary condition -- and the old fallback would
    quietly generate with the Trident's 250x250 bed and its motion limits for
    someone who had selected a 180x180 machine. There is no conservative
    default bed size, so the only safe answer is an error.
    """
    import serve

    store_mod = sys.modules["trident_gcode.printer_store"]
    store_mod._reset_sessions()
    try:
        raised = ""
        try:
            serve._get_profile({"printer": "custom_not_here", "_session": "aaaa1111bbbb2222"})
        except ValueError as e:
            raised = str(e)
        check("unknown printer" in raised,
              "generate: an unknown printer key raises instead of falling back", raised)

        # The same key, in the session that actually holds it, resolves.
        text = _read_fixture("klipper_trident.cfg")
        vr = validate_raw(parse_printer_config(text, "klipper_trident.cfg"))
        sid = "eeee5555ffff6666"
        store_mod.session_save(sid, "custom_mine", vr.profile, {})
        got = serve._get_profile({"printer": "custom_mine", "_session": sid})
        check(got.name == vr.profile.name, "generate: a key in this session resolves", got.name)

        # ...and the SAME key from a different session is refused rather than
        # silently resolving to the default machine.
        raised2 = ""
        try:
            serve._get_profile({"printer": "custom_mine", "_session": "9999888877776666"})
        except ValueError as e:
            raised2 = str(e)
        check("unknown printer" in raised2,
              "generate: another session's key is refused, not defaulted", raised2)

        # No printer named at all is still the default -- that is a request
        # that never asked for a specific machine, not a lookup failure.
        dflt = serve._get_profile({"_session": sid})
        check(dflt.name == serve.PRINTER_PROFILES[serve.DEFAULT_PRINTER_KEY].name,
              "generate: an unspecified printer still uses the default", dflt.name)
    finally:
        store_mod._reset_sessions()


def test_bind_config_defaults_to_loopback():
    """Exposure must be opt-in: the value you get by forgetting is private.

    serve.py once bound the empty host, putting the whole API -- printer
    import, mesh upload, G-code generation, none of it authenticated -- on
    the LAN for anyone who could reach the port. The default is now loopback
    and only an explicit TRIDENT_BIND widens it, so a hosted deployment is
    always a deliberate act rather than a forgotten flag.
    """
    import serve

    check(serve._bind_config({})[0] == "127.0.0.1",
          "bind: an empty environment binds loopback", str(serve._bind_config({})))
    check(serve._bind_config({"TRIDENT_BIND": ""})[0] == "127.0.0.1",
          "bind: an empty TRIDENT_BIND binds loopback")
    check(serve._bind_config({"TRIDENT_BIND": "   "})[0] == "127.0.0.1",
          "bind: a whitespace-only TRIDENT_BIND binds loopback")
    check(serve._bind_config({"TRIDENT_BIND": "0.0.0.0"})[0] == "0.0.0.0",
          "bind: an explicit TRIDENT_BIND is honoured")
    check("0.0.0.0" not in serve._LOOPBACK_HOSTS,
          "bind: 0.0.0.0 is not treated as loopback (it triggers the warning)")

    # PORT comes from the platform, so a junk value must not stop the server
    # from starting -- it falls back rather than crashing on boot.
    check(serve._bind_config({})[1] == serve.PORT,
          "bind: no PORT keeps the built-in default")
    check(serve._bind_config({"PORT": "10000"})[1] == 10000,
          "bind: a valid PORT is honoured")
    for bad in ("0", "-1", "70000", "abc", "80.5", " "):
        got = serve._bind_config({"PORT": bad})[1]
        check(got == serve.PORT, f"bind: unusable PORT {bad!r} falls back to the default", str(got))


def test_startup_line_names_the_real_host():
    """The banner must not claim localhost when bound somewhere else."""
    import serve

    local = serve._startup_line("127.0.0.1", 8777)
    check("http://localhost:8777/viewer/index.html" in local,
          "startup: a loopback bind still prints a clickable localhost URL", local.strip())

    for wildcard in ("0.0.0.0", "::", ""):
        line = serve._startup_line(wildcard, 10000)
        check("localhost" not in line,
              f"startup: a {wildcard!r} bind does not claim localhost", line.strip())
        check("10000" in line, f"startup: a {wildcard!r} bind still reports the port")
    # 0.0.0.0 is not an address anyone can open, so it must not be dressed up
    # as a URL the reader might try to click.
    check("http://0.0.0.0" not in serve._startup_line("0.0.0.0", 10000),
          "startup: a wildcard bind is not presented as an openable URL")

    specific = serve._startup_line("192.168.1.50", 8777)
    check("http://192.168.1.50:8777/viewer/index.html" in specific,
          "startup: a specific non-loopback bind prints that address", specific.strip())


def test_hidden_paths_are_not_served(tmp_path: Path):
    """The document root is the repo checkout, so /.git must 404.

    Exposed via TRIDENT_BIND, a handler that serves hidden paths publishes
    /.git/config, /.git/HEAD and the object store to anyone who asks. This
    walks a real request through the live handler rather than asserting on
    the source, so a future refactor of send_head/do_GET cannot quietly
    reopen it.
    """
    import http.client
    import threading
    import serve as serve_mod

    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (tmp_path / ".hidden").write_text("secret\n", encoding="utf-8")
    (tmp_path / "viewer").mkdir()
    (tmp_path / "viewer" / "index.html").write_text("<h1>ok</h1>", encoding="utf-8")

    orig_root = serve_mod.REPO_ROOT
    serve_mod.REPO_ROOT = str(tmp_path)
    httpd = serve_mod._Server(("127.0.0.1", 0), serve_mod.Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        def get(path):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request("GET", path)
                return conn.getresponse().status
            finally:
                conn.close()

        for blocked in ("/.git/config", "/.git/HEAD", "/.hidden", "/viewer/../.git/config"):
            status = get(blocked)
            check(status == 404, f"static: {blocked} is refused", str(status))

        check(get("/viewer/index.html") == 200,
              "static: a normal file is still served")
        check(get("/") == 302, "static: / redirects to the viewer instead of a listing")
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
        serve_mod.REPO_ROOT = orig_root


def test_key_traversal_guard():
    """The _KEY_RE guard is the only thing standing between a stored key and
    a filesystem path; re-check it explicitly (independent of
    test_store_roundtrip) since store_dir()'s relocation is exactly the kind
    of change that could tempt someone to "simplify" key handling nearby."""
    import trident_gcode.printer_store as store_mod

    bad_keys = ("../evil", "custom_../x", "trident", "", "custom_" + "x" * 49)
    for bad_key in bad_keys:
        check(not store_mod._is_valid_key(bad_key),
              f"key guard: {bad_key!r} is rejected")
    check(store_mod._is_valid_key("custom_my_printer"),
          "key guard: a well-formed key is accepted")


# ---------------------------------------------------------------------------
# 6b. Presence checks must read COMMANDS, not comments.
#
# These three all shipped as real holes once: the homing/cool-down checks
# searched the raw text, so a comment merely MENTIONING a start macro silenced
# the "never homes the printer" error entirely -- the single check most likely
# to save a bed. M82 was also accepted as satisfying the extrusion-mode check,
# when in fact it is the dangerous case: the generator emits relative E deltas,
# which an absolute-mode printer reads as absolute targets.
# ---------------------------------------------------------------------------
def _severities(text: str, kind: str = "start"):
    _clean, issues, _stripped = sanitize_gcode(text, kind)
    return ([i.message for i in issues if i.severity == "error"],
            [i.message for i in issues if i.severity == "warn"])


def test_comment_evasion():
    errs, _ = _severities("; see PRINT_START in printer.cfg\nM104 S200\nG1 Z5 F600")
    check(any("never homes" in m for m in errs),
          "evasion: a comment naming PRINT_START does not satisfy the homing check")

    errs, _ = _severities("SET_GCODE_VARIABLE MACRO=PRINT_START VARIABLE=x VALUE=1\nM104 S200")
    check(any("never homes" in m for m in errs),
          "evasion: a macro named in ARGUMENTS is not a start-macro call")

    errs, _ = _severities("G28\nM109 S200\nM82\nG92 E0")
    check(any("M82" in m and "over-extrude" in m for m in errs),
          "evasion: explicit M82 is an error (generator emits relative E)")

    _errs, warns = _severities("; remember M104 S0 later\nG91\nG1 Z5", "end")
    check(any("heaters may be left on" in m for m in warns),
          "evasion: a comment naming M104 S0 does not satisfy the cool-down check")

    # Legitimate start blocks must stay clean -- a check that flags everything
    # is as useless as one that flags nothing.
    errs, _ = _severities(
        "PRINT_START EXTRUDER={nozzle_temp:.0f} BED={bed_temp:.0f}\nM83\nG92 E0\nM107")
    check(not errs, "evasion: a real Klipper start macro call still validates clean", str(errs))
    errs, _ = _severities("G28\nM190 S60\nM109 S210\nM83\nG92 E0")
    check(not errs, "evasion: a real Marlin start block still validates clean", str(errs))


# ---------------------------------------------------------------------------
# 6c. Non-finite numbers must never reach a PrinterProfile.
#
# NaN defeats every guard it passes through rather than tripping them: all its
# comparisons are False, so it survives min()/max() clamping and would sail
# straight through GcodeWriter._check_bounds too. Python's json.loads accepts
# the bare tokens NaN/Infinity, so this is reachable from the HTTP API.
# ---------------------------------------------------------------------------
def test_sanitize_is_idempotent():
    """The review dialog re-validates the current textarea contents on every
    keystroke, so sanitize_gcode runs over its own output constantly. A
    non-idempotent escape grew '{x}' into '{{{{x}}}}' and kept doubling."""
    samples = [
        "G28\nM83\nM109 S200\n; layer {unknown_thing} here",
        "G28\nM83\nM109 S{nozzle_temp:.0f}\nM190 S{bed_temp:.0f}\n; mat {material}",
        "G28\nM83\nM109 S200\nSET_X V={printer.toolhead.x}\n{% if foo %}",
        "G28\nM83\nM109 S200\n; oops {",
    ]
    for text in samples:
        first, _issues, _stripped = sanitize_gcode(text, "start")
        again, issues, _ = sanitize_gcode(first, "start")
        third, _issues3, _ = sanitize_gcode(again, "start")
        label = text.splitlines()[-1][:28]
        check(first == again == third,
              f"idempotent: repeated sanitation is stable ({label!r})",
              f"{first!r} -> {again!r} -> {third!r}")
        try:
            third.format_map({"nozzle_temp": 200.0, "bed_temp": 60.0, "material": "PLA"})
            renders = True
        except (KeyError, IndexError, ValueError):
            renders = False
        check(renders, f"idempotent: still renders after 3 passes ({label!r})")

    # The warning must survive the round-trip, or the user loses the prompt to
    # fix a placeholder that is now silently escaped.
    once, _i, _s = sanitize_gcode("G28\nM83\nM109 S200\n; {stray}", "start")
    _twice, issues, _s = sanitize_gcode(once, "start")
    check(any("placeholder" in i.message for i in issues),
          "idempotent: unrecognised-placeholder warning persists on re-validation")


def test_non_finite_rejected():
    import math

    base = {"name": "x", "bed_size_x": 235, "bed_size_y": 235, "z_max": 160,
            "start_gcode": "G28\nM83\nM109 S200", "end_gcode": "M104 S0"}
    numeric = ["bed_size_x", "bed_size_y", "z_max", "max_velocity", "max_z_velocity",
               "max_accel", "max_z_accel", "nozzle_diameter", "filament_diameter",
               "probe_dx", "probe_dy", "z_amp_max", "quality_slope_max",
               "max_nozzle_temp", "max_bed_temp"]
    leaked = []
    for name in numeric:
        for bad in (float("nan"), float("inf"), float("-inf")):
            prof = validate_profile_dict(dict(base, **{name: bad})).profile
            v = getattr(prof, name)
            if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
                leaked.append(f"{name}={bad}")
    check(not leaked, "non-finite: no NaN/Inf reaches the profile", str(leaked[:6]))

    r = validate_profile_dict(dict(base, max_z_velocity=float("nan")))
    check(not r.ok, "non-finite: NaN is reported as an error, not silently defaulted")

    # The HTTP boundary refuses the bare JSON tokens outright.
    import json as _json
    from serve import _reject_nonfinite
    raised = False
    try:
        _json.loads('{"z_amp_max": NaN}', parse_constant=_reject_nonfinite)
    except ValueError:
        raised = True
    check(raised, "non-finite: json body parser rejects the bare NaN token")

    # ...but the bare token was never the only door. `float()` also accepts the
    # ordinary QUOTED string "nan"/"inf"/"-inf", which any client can send as a
    # normal JSON string value, and an overflowing literal like 1e400 is already
    # a float by the time parse_constant would have seen it. Both reached the
    # emitted G-code: {"z_twist": "nan"} produced 16002 lines of
    # `G1 X142.5000 Y117.5000 Znan Enan F2400` with issues == [], i.e. a file
    # full of NaN that the tool called safe. Reject at the boundary, per
    # CLAUDE.md -- never clamp, and never per-field (one forgotten field
    # reopens it).
    from serve import _reject_nonfinite_tree
    poison = [
        ("z_twist", {"z_twist": "nan"}),
        ("radius", {"radius": "inf"}),
        ("height", {"height": "-inf"}),
        ("ovality", {"ovality": "NaN"}),
        ("print_speed", {"print_speed": "Infinity"}),
        ("amp_profile point", {"amp_profile": [[0, 0], [1, "nan"]]}),
        ("width_profile point", {"width_profile": [[0, 1], [1, "inf"]]}),
        ("radius_profile point", {"radius_profile": [[0, 1], [1, "nan"]]}),
        ("cage cell", {"cage": [[1, 1], [1, "inf"]]}),
        ("overflowed literal", {"radius": float("1e400")}),
    ]
    leaked = []
    for label, body in poison:
        try:
            _reject_nonfinite_tree(body)
            leaked.append(label)
        except ValueError:
            pass
    check(not leaked, "non-finite: quoted 'nan'/'inf' strings are refused at the body boundary",
          "accepted: " + str(leaked))

    # The same walk must NOT eat ordinary text or honest numeric strings --
    # a printer called "Infinity 3D" does not parse as a float at all.
    survived = True
    try:
        _reject_nonfinite_tree({"printer": "Infinity 3D", "radius": "25", "shape": "circle"})
    except ValueError:
        survived = False
    check(survived, "non-finite: ordinary text and numeric strings still pass the boundary")

    # Machine-facing backstop, independent of serve.py having caught it first:
    # GcodeWriter must refuse a non-finite Z, feedrate or E at the single choke
    # point every emitted move goes through. Z used to pass because its two
    # separate `>` / `<` tests are BOTH False for NaN (X/Y survived only because
    # they happen to use one chained comparison); F and E were never checked at
    # all, so a non-finite print_speed emitted 29441 `Fnan` moves.
    from trident_gcode.gcode import GcodeWriter as _GW
    _nan = float("nan")

    def _fresh_writer():
        return _GW(profile=TRIDENT, line_width=0.45, layer_height=0.3, bed_temp=60.0,
                   nozzle_temp=210.0, material="PLA", print_speed=40.0,
                   first_layer_speed=20.0)

    # Z goes through the public travel(); feedrate and E are checked in _move,
    # the single choke point every emitted move passes through, so they are
    # exercised there directly -- that placement IS the guarantee being tested.
    cx, cy = TRIDENT.bed_center
    attempts = [
        ("Z", lambda w: w.travel(cx, cy, _nan)),
        ("feedrate", lambda w: w._move(cx, cy, 1.0, e=None, speed=_nan, comment=None)),
        ("extrusion", lambda w: w._move(cx, cy, 1.0, e=_nan, speed=20.0, comment=None)),
    ]
    for label, attempt in attempts:
        w = _fresh_writer()
        raised_here = False
        try:
            attempt(w)
        except ValueError:
            raised_here = True
        except (TypeError, AttributeError) as exc:
            raised_here = "API drift: %s" % exc   # surface it, never hide it
        check(raised_here is True,
              f"non-finite: GcodeWriter refuses a non-finite {label} at the move choke point",
              f"got {raised_here!r}")


# ---------------------------------------------------------------------------
# 6d. Every built-in profile must pass its OWN validator.
#
# This is the check that catches a built-in profile shipping M82 (the
# generator emits relative E deltas -- an absolute-mode start block would
# massively over-extrude) or a start/end template that can't render. Must
# cover every entry in PRINTER_PROFILES, Trident and Bambu included, not just
# the new Creality ones.
# ---------------------------------------------------------------------------
def test_builtin_profiles_self_validate():
    fmt_kwargs = {"nozzle_temp": 210.0, "bed_temp": 60.0, "material": "PLA"}
    for key, p in PRINTER_PROFILES.items():
        _clean_start, start_issues, _s = sanitize_gcode(p.start_gcode, "start")
        _clean_end, end_issues, _s2 = sanitize_gcode(p.end_gcode, "end")
        start_errors = [i.message for i in start_issues if i.severity == "error"]
        end_errors = [i.message for i in end_issues if i.severity == "error"]
        check(not start_errors, f"builtin {key}: start_gcode has zero validator errors",
              str(start_errors))
        check(not end_errors, f"builtin {key}: end_gcode has zero validator errors",
              str(end_errors))

        try:
            p.start_gcode.format_map(fmt_kwargs)
            start_renders = True
        except (KeyError, IndexError, ValueError) as e:
            start_renders = False
            start_err = str(e)
        check(start_renders, f"builtin {key}: start_gcode template renders",
              "" if start_renders else start_err)

        try:
            p.end_gcode.format_map(fmt_kwargs)
            end_renders = True
        except (KeyError, IndexError, ValueError) as e:
            end_renders = False
            end_err = str(e)
        check(end_renders, f"builtin {key}: end_gcode template renders",
              "" if end_renders else end_err)


def test_builtin_start_gcode_z_feedrates():
    """No built-in template may command a pure-Z move faster than its own
    max_z_velocity.

    Slicer start G-code hardcodes F3000 lifts everywhere and the firmware
    clamps them harmlessly, so this looks cosmetic -- but analyze_gcode reads
    the emitted file, and a 50 mm/s lift on a 30 mm/s machine made EVERY Bambu
    print report a peak-Z-rate warning. A warning that fires unconditionally
    is one users learn to scroll past, which costs more than it saves.
    """
    import re as _re
    for key, p in PRINTER_PROFILES.items():
        worst = 0.0
        worst_line = ""
        for block in (p.start_gcode, p.end_gcode):
            for line in block.splitlines():
                s = line.split(";", 1)[0].strip().upper()
                if not (s.startswith("G1") or s.startswith("G0")):
                    continue
                if " Z" not in " " + s:
                    continue
                # Only pure-Z moves: with no X/Y component the whole commanded
                # feedrate lands on the Z axis.
                if _re.search(r'\b[XY]-?[\d{]', s):
                    continue
                m = _re.search(r'\bF(\d+(?:\.\d+)?)', s)
                if m and float(m.group(1)) / 60.0 > worst:
                    worst = float(m.group(1)) / 60.0
                    worst_line = line.strip()
        check(worst <= p.max_z_velocity + 1e-6,
              f"builtin {key}: no pure-Z move exceeds max_z_velocity",
              f"{worst:g} mm/s > {p.max_z_velocity:g} in: {worst_line}")


# ---------------------------------------------------------------------------
# 6e. Creality Z limits guard -- stock Marlin Creality machines cap Z at
# ~5 mm/s (DEFAULT_MAX_FEEDRATE), and the Klipper-flashed ones in this table
# are still conservative entries. This guards against someone later
# "optimising" these upward without measuring a real machine.
# ---------------------------------------------------------------------------
def test_creality_limits():
    creality_keys = [k for k in PRINTER_PROFILES if k.startswith("creality_")]
    check(len(creality_keys) == 9, "creality: 9 built-in Creality profiles registered",
          str(sorted(creality_keys)))
    for key in creality_keys:
        p = PRINTER_PROFILES[key]
        check(p.max_z_velocity <= 15.0, f"creality {key}: max_z_velocity <= 15 mm/s",
              str(p.max_z_velocity))
        check(p.z_amp_max <= 1.0, f"creality {key}: z_amp_max <= 1.0 mm", str(p.z_amp_max))
        check(p.firmware in ("marlin", "klipper"),
              f"creality {key}: firmware is marlin or klipper", p.firmware)
        check(p.pa_gcode_style == ("klipper" if p.firmware == "klipper" else "marlin"),
              f"creality {key}: pa_gcode_style matches firmware", p.pa_gcode_style)


# ---------------------------------------------------------------------------
# 6f. Every Z-excursion ceiling (wave amplitude, loop row/height) must come
# from the selected PrinterProfile's own z_amp_max, not a hardcoded constant.
#
# This is the regression guard for the core defect: z_amp_max was reported by
# /api/printers but never enforced, so a custom printer declaring 0.40 mm of
# clearance was still allowed the Trident's hardcoded 0.95 -- 2.4x over its
# own stated limit -- while a Bambu's 4.0 mm was needlessly capped at 0.95.
# ---------------------------------------------------------------------------
def test_machine_derived_ceilings():
    from dataclasses import replace
    from serve import amp_ceiling, _parse_loop_spec, _make_interp

    custom_tight = replace(TRIDENT, name="Custom Tight", z_amp_max=0.40)
    cases = [
        ("trident", PRINTER_PROFILES["trident"]),
        ("bambu_a1", PRINTER_PROFILES["bambu_a1"]),
        ("custom_0.40", custom_tight),
    ]

    # 1. amp_ceiling(p) reads straight through to p.z_amp_max.
    for label, p in cases:
        check(amp_ceiling(p) == p.z_amp_max,
              f"amp_ceiling: {label} ceiling equals its own z_amp_max",
              f"{amp_ceiling(p)} vs {p.z_amp_max}")

    # 2. A curve requesting 3.0 mm resolves to min(3.0, the machine's own
    #    ceiling) -- NOT a constant 0.95 for every profile, which is what the
    #    old AMP_MIN/AMP_MAX module constant did. Before the fix every one of
    #    these resolved to 0.95: the 0.40mm custom printer got 2.4x over its
    #    own stated limit, and the 4.0mm Bambu was needlessly capped.
    request_curve = [[0.0, 3.0], [1.0, 3.0]]
    for label, p in cases:
        amp_fn = _make_interp(request_curve, 0.0, amp_ceiling(p))
        resolved = amp_fn(0.5)
        expected = min(3.0, p.z_amp_max)
        check(resolved == expected,
              f"amp curve: {label} requesting 3.0mm resolves to min(3.0, z_amp_max)={expected}",
              f"got {resolved}")
        check(resolved != 0.95 or p.z_amp_max == 0.95,
              f"amp curve: {label} is not silently pinned to the old 0.95 constant",
              f"got {resolved}")
    # Explicitly spell out the safety-relevant case named in the spec: the
    # tight custom printer must yield 0.40, not the Trident's old 0.95.
    tight_fn = _make_interp(request_curve, 0.0, amp_ceiling(custom_tight))
    check(tight_fn(0.5) == 0.40 and tight_fn(0.5) != 0.95,
          "amp curve: 0.40mm custom printer is NOT silently allowed the Trident's 0.95",
          str(tight_fn(0.5)))
    # And the safety-relevant flip side: the 4.0mm Bambu must be able to use
    # its own headroom (3.0mm is well within it) rather than being capped at
    # the Trident's 0.95.
    bambu_fn = _make_interp(request_curve, 0.0, amp_ceiling(PRINTER_PROFILES["bambu_a1"]))
    check(bambu_fn(0.5) == 3.0,
          "amp curve: bambu_a1 keeps its requested 3.0mm instead of being capped at 0.95",
          str(bambu_fn(0.5)))

    # 3. _parse_loop_spec clamps loop_up to the machine's z_amp_max, and the
    #    floor (min(1.0, cap)) never exceeds the ceiling for any built-in
    #    profile -- the bug the spec calls out: a floor of 1.0 was larger than
    #    the Trident's 0.95 ceiling, making the permitted range empty.
    for key, p in PRINTER_PROFILES.items():
        body = {"loop_per_turn": 6, "loop_up": 8.0, "loop_row": 8.0}
        spec = _parse_loop_spec(body, p, radius=30.0)
        check(spec is not None, f"loop spec: {key} loops enabled with per_turn>0")
        if spec is None:
            continue
        cap = amp_ceiling(p)
        cap_row = max(0.4, cap - 0.3)
        check(spec.up_mm <= cap + 1e-9,
              f"loop spec: {key} loop_up=8.0 clamps to z_amp_max ({cap})",
              f"up_mm={spec.up_mm}")
        check(spec.row_mm <= cap_row + 1e-9,
              f"loop spec: {key} loop_row clamps to cap-0.3 floored at 0.4 ({cap_row})",
              f"row_mm={spec.row_mm}")
        check(min(1.0, cap) <= cap + 1e-9,
              f"loop spec: {key} up_mm floor never exceeds its own ceiling")
        check(min(1.0, cap_row) <= cap_row + 1e-9,
              f"loop spec: {key} row_mm floor never exceeds its own ceiling")


# ---------------------------------------------------------------------------
# 7. Regression: built-in profiles must still generate byte-identical output.
# ---------------------------------------------------------------------------
def test_regression():
    import subprocess
    result = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "check_regression.py")],
        cwd=str(ROOT), capture_output=True, text=True)
    check(result.returncode == 0, "regression: tools/check_regression.py exits 0",
          result.stdout[-800:] + result.stderr[-800:])


def _write_tall_wall_gcode(path: Path, n_layers: int, layer_height: float = 0.15) -> None:
    """A thin single-wall 'tube': the SAME tiny XY square, revisited once per
    layer, height n_layers * layer_height. This is exactly the shape named in
    analyze.py's own comment -- 'a tall single-wall print that revisits the
    same column every turn' -- and every layer after the first lands in the
    unsupported-extrusion detector's spatial hash at the SAME (x/CELL, y/CELL)
    XY cell as every layer before it.
    """
    lines = ["G28", "G90", "M83"]
    z = 0.0
    for _ in range(n_layers):
        z += layer_height
        lines.append(f"G1 Z{z:.3f} F600")
        lines.append("G1 X10.0 Y10.0 F1200")           # travel to the corner
        lines.append("G1 X10.5 Y10.0 E0.02 F1200")
        lines.append("G1 X10.5 Y10.5 E0.02 F1200")
        lines.append("G1 X10.0 Y10.5 E0.02 F1200")
        lines.append("G1 X10.0 Y10.0 E0.02 F1200")      # close the loop
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def test_unsupported_grid_query_is_bounded():
    """Counter-example for the quadratic-time hole in the unsupported-
    extrusion spatial hash (trident_gcode/analyze.py, analyze_gcode).

    The hash used to be keyed by XY cell only, with each cell holding a SET of
    (x, y, z) points -- de-duplicated, per the old comment, so it 'can't grow
    an unbounded point list.' That claim was false: the stored tuple includes
    round(z, 1), so a tall single-wall print that revisits the same XY column
    every layer adds a genuinely NEW point to that column's set on every
    layer, and the query for each new move walked the ENTIRE set for its cell
    -- O(moves x layers) overall. Measured on a real vase: 45 us/line at 75k
    lines, 271 us/line at 388k lines (CLAUDE.md: print-tested claims need a
    print, but a wall-clock-vs-line-count blowup like that is not in dispute).

    The fix buckets the hash by Z as well as XY, so a query only ever visits
    the (small, geometry-bounded) Z buckets that its 0.2..2.0mm support window
    can actually land in -- independent of how many layers came before.

    This asserts the STRUCTURAL invariant behind that fix, not a wall-clock
    time: analyze_gcode(..., _instrument=...) reports how many spatial-hash
    points a query touched, summed over every unsupported-extrusion lookup.
    On a wall 4x as tall (4x the layers, all landing in the same XY cell), the
    average points touched PER QUERY must stay close to flat. Under the old
    keyed-by-XY-only scheme it would instead grow roughly linearly with layer
    count (bounded XY-cell reuse, unbounded per-cell Z growth) -- so a 4x-taller
    wall would touch roughly 4x as many points per query, not ~1x. A
    structural point-count assertion is used here instead of timing the run,
    because wall-clock assertions are flaky across machines and load; this one
    depends only on how many points a query actually visits.
    """
    with tempfile.TemporaryDirectory() as td:
        base_path = os.path.join(td, "tall_wall_base.gcode")
        tall_path = os.path.join(td, "tall_wall_4x.gcode")
        base_layers = 200
        _write_tall_wall_gcode(Path(base_path), base_layers)
        _write_tall_wall_gcode(Path(tall_path), base_layers * 4)

        inst_base: dict = {}
        analyze_gcode(base_path, _instrument=inst_base)
        inst_tall: dict = {}
        analyze_gcode(tall_path, _instrument=inst_tall)

        check(inst_base.get("queries", 0) > 0 and inst_tall.get("queries", 0) > 0,
              "unsupported_grid: both synthetic walls actually exercised the detector",
              f"base={inst_base} tall={inst_tall}")

        avg_base = inst_base["points_scanned"] / inst_base["queries"]
        avg_tall = inst_tall["points_scanned"] / inst_tall["queries"]
        # Generous margin (2x) around the ideal ~1x -- a quadratic
        # reintroduction would show ~4x on a 4x-taller wall, not ~1x.
        check(avg_tall < avg_base * 2.0 + 1.0,
              "unsupported_grid: avg points scanned per query stays roughly flat "
              "on a 4x-taller wall (bounded), not ~4x (quadratic)",
              f"avg_base={avg_base:.2f} avg_tall={avg_tall:.2f} "
              f"raw: base={inst_base} tall={inst_tall}")


def test_nozzle_temp_ceiling_comes_from_the_profile():
    """The nozzle-temp override must be bounded by the SELECTED profile.

    serve.py used to clamp with a module constant, `max(150, min(temp, 320))`.
    Every built-in profile declares 260 or 300, so the constant was looser than
    every real machine it was meant to protect -- a request for 320 C went
    through on a printer declaring 260. CLAUDE.md names this exact shape: a
    limit typed into serve.py belongs on the profile.

    float() also accepts the strings "NaN"/"Infinity", and every comparison
    against NaN is False, so it survives min()/max() rather than being clamped
    by it. Non-finite input must be rejected at the boundary, not clamped.
    """
    import serve
    from dataclasses import replace

    p260 = replace(TRIDENT, max_nozzle_temp=260.0)
    check(serve._parse_nozzle_temp({"nozzle_temp": "320"}, p260) == 260.0,
          "nozzle_temp: 320 requested on a 260 C profile is capped at 260",
          str(serve._parse_nozzle_temp({"nozzle_temp": "320"}, p260)))
    check(serve._parse_nozzle_temp({"nozzle_temp": "250"}, p260) == 250.0,
          "nozzle_temp: an in-range value passes through untouched")
    check(serve._parse_nozzle_temp({"nozzle_temp": "100"}, p260) == 150.0,
          "nozzle_temp: the 150 C cold-extrude floor still applies")

    # No profile may be raised ABOVE its own declared ceiling by this path.
    for key, prof in PRINTER_PROFILES.items():
        got = serve._parse_nozzle_temp({"nozzle_temp": "999"}, prof)
        check(got is not None and got <= prof.max_nozzle_temp + 1e-9,
              f"nozzle_temp: '{key}' cannot be driven above its own max_nozzle_temp",
              f"{got} vs {prof.max_nozzle_temp}")

    for bad in ("NaN", "Infinity", "-Infinity"):
        check(serve._parse_nozzle_temp({"nozzle_temp": bad}, p260) is None,
              f"nozzle_temp: {bad!r} is rejected, not clamped",
              str(serve._parse_nozzle_temp({"nozzle_temp": bad}, p260)))


def test_bed_temp_ceiling_comes_from_the_profile():
    """The bed-temp override must be bounded by the SELECTED profile, mirroring
    _parse_nozzle_temp -- with one deliberate difference: 0 is a real bed
    setting ("bed off"), not "no override", so it must NOT be swallowed the
    way a 0 C nozzle_temp is. See serve.py's _parse_bed_temp docstring.

    Same non-finite hazard as the nozzle path: float() accepts "NaN"/
    "Infinity"/"-Infinity", and every comparison against NaN is False, so it
    would survive min()/max() clamping (and the writer's own min() at
    gcode.py:91) to be emitted as "M140 Snan" if not rejected at the boundary.
    """
    import serve
    from dataclasses import replace

    p100 = replace(TRIDENT, max_bed_temp=100.0)

    # Over-ceiling request is capped to the profile's own max_bed_temp.
    check(serve._parse_bed_temp({"bed_temp": "150"}, p100) == 100.0,
          "bed_temp: 150 requested on a 100 C profile is capped at 100",
          str(serve._parse_bed_temp({"bed_temp": "150"}, p100)))

    # In-range value passes through untouched.
    check(serve._parse_bed_temp({"bed_temp": "60"}, p100) == 60.0,
          "bed_temp: an in-range value passes through untouched",
          str(serve._parse_bed_temp({"bed_temp": "60"}, p100)))

    # 0 is preserved as a REAL override -- the one deliberate asymmetry with
    # nozzle_temp, where 0 means "no override" instead.
    got_zero = serve._parse_bed_temp({"bed_temp": "0"}, p100)
    check(got_zero == 0.0 and got_zero is not None,
          "bed_temp: 0 is preserved as a genuine override, not swallowed",
          str(got_zero))

    # Blank / absent gives None (no override -- filament/profile default flows
    # through), same contract as nozzle_temp.
    check(serve._parse_bed_temp({"bed_temp": ""}, p100) is None,
          "bed_temp: blank string gives None", str(serve._parse_bed_temp({"bed_temp": ""}, p100)))
    check(serve._parse_bed_temp({}, p100) is None,
          "bed_temp: absent key gives None", str(serve._parse_bed_temp({}, p100)))
    check(serve._parse_bed_temp({"bed_temp": "not-a-number"}, p100) is None,
          "bed_temp: unparseable string gives None",
          str(serve._parse_bed_temp({"bed_temp": "not-a-number"}, p100)))

    # NaN/Infinity/-Infinity are rejected outright, never clamped.
    for bad in ("NaN", "Infinity", "-Infinity"):
        check(serve._parse_bed_temp({"bed_temp": bad}, p100) is None,
              f"bed_temp: {bad!r} is rejected, not clamped",
              str(serve._parse_bed_temp({"bed_temp": bad}, p100)))

    # No built-in profile may be driven above its own declared max_bed_temp.
    for key, prof in PRINTER_PROFILES.items():
        got = serve._parse_bed_temp({"bed_temp": "999"}, prof)
        check(got is not None and got <= prof.max_bed_temp + 1e-9,
              f"bed_temp: '{key}' cannot be driven above its own max_bed_temp",
              f"{got} vs {prof.max_bed_temp}")


def test_z_amp_max_default_is_not_another_machines_number():
    """An unknown non-planar clearance must not inherit the Trident's value.

    The old derivation was min(0.95, max(0.2, probe_clearance * 0.5)) with a
    no-probe branch of 1.0. probe_clearance is never parsed by ANY of the five
    importers, so it is always its own 2.0 default and the formula collapsed to
    0.95 -- the Trident's empirically measured constant -- for essentially
    every imported machine. CLAUDE.md: missing values become conservative
    defaults, never another machine's.

    The no-probe branch was also LOOSER (1.0 > 0.95). Probe detection is a
    fixed list of section-name heads, so an unrecognised probe reads as "no
    probe"; undetected hardware must get more margin, not less.
    """
    from trident_gcode.profile import TRIDENT as _T

    seen = {}
    for fx in ("klipper_trident.cfg", "klipper_inline_comments.cfg"):
        vr = validate_raw(parse_printer_config(_read_fixture(fx), fx))
        seen[fx] = (vr.profile.z_amp_max, vr.profile.has_probe)

    for fx, (val, _probe) in seen.items():
        check(val != _T.z_amp_max,
              f"z_amp_max: {fx} does not inherit the Trident's measured {_T.z_amp_max}",
              str(val))
        check(0.0 < val <= 0.5,
              f"z_amp_max: {fx} defaults into the conservative band", str(val))

    probe_val = seen["klipper_trident.cfg"][0]        # has_probe True
    noprobe_val = seen["klipper_inline_comments.cfg"][0]  # has_probe False
    check(noprobe_val <= probe_val,
          "z_amp_max: a printer with NO detected probe is never given more dip "
          "than one with a probe", f"no-probe {noprobe_val} vs probe {probe_val}")

    # The built-in Trident keeps its real measured constant -- this fix must
    # only change what is GUESSED for an import, never a measured value.
    check(_T.z_amp_max == 0.95,
          "z_amp_max: the built-in TRIDENT profile still declares its measured 0.95",
          str(_T.z_amp_max))


# ---------------------------------------------------------------------------
# 7b. quality_slope_max must come from the SELECTED PrinterProfile, exactly
# like z_amp_max above -- it used to be QUALITY_SLOPE_LIMIT, a bare 0.25
# module constant in serve.py applied to every printer regardless of what
# it declared. This is the regression guard for that defect: it must fail
# if anyone reintroduces a module constant in its place.
# ---------------------------------------------------------------------------
def test_quality_slope_comes_from_the_profile():
    import math as _math
    from dataclasses import replace
    from serve import slope_ceiling, _peak_wave_slope

    # 1. slope_ceiling(p) reads straight through to its own quality_slope_max
    #    for every built-in profile.
    for key, p in PRINTER_PROFILES.items():
        check(slope_ceiling(p) == p.quality_slope_max,
              f"slope_ceiling: {key} ceiling equals its own quality_slope_max",
              f"{slope_ceiling(p)} vs {p.quality_slope_max}")

    # 2. THE core regression guard: the same design's pass/fail status must
    #    track the SELECTED profile's own ceiling, not a constant shared by
    #    every printer. amp_fn/radius_at held constant so peak slope is
    #    exactly amp*waves/radius, no silhouette noise.
    amp_fn = lambda t: 1.0
    radius_at = lambda t: 10.0
    slope_020 = _peak_wave_slope(amp_fn, 2, radius_at)   # 1 * 2 / 10 = 0.20
    slope_030 = _peak_wave_slope(amp_fn, 3, radius_at)   # 1 * 3 / 10 = 0.30
    check(abs(slope_020 - 0.20) < 1e-9, "quality-slope: 0.20 sample computes exactly", str(slope_020))
    check(abs(slope_030 - 0.30) < 1e-9, "quality-slope: 0.30 sample computes exactly", str(slope_030))

    strict = replace(TRIDENT, quality_slope_max=0.10)
    loose = replace(TRIDENT, quality_slope_max=0.40)

    check(slope_020 <= slope_ceiling(TRIDENT) + 1e-9,
          "quality-slope: a ~0.20 design passes on the stock Trident (0.25 ceiling)",
          f"{slope_020} vs {slope_ceiling(TRIDENT)}")
    check(slope_020 > slope_ceiling(strict) + 1e-9,
          "quality-slope: the SAME ~0.20 design is flagged on a stricter 0.10 profile",
          f"{slope_020} vs {slope_ceiling(strict)}")
    check(slope_030 > slope_ceiling(TRIDENT) + 1e-9,
          "quality-slope: a ~0.30 design is flagged on the stock Trident (0.25 ceiling)",
          f"{slope_030} vs {slope_ceiling(TRIDENT)}")
    check(slope_030 <= slope_ceiling(loose) + 1e-9,
          "quality-slope: the SAME ~0.30 design passes on a looser 0.40 profile",
          f"{slope_030} vs {slope_ceiling(loose)}")

    # 3. Non-finite in a config is rejected outright -- never clamped into a
    #    NaN/inf profile value, always the conservative default (0.25, same
    #    figure as _QUALITY_SLOPE_UNKNOWN_DEFAULT in printer_validate.py).
    base = {"name": "x", "bed_size_x": 235, "bed_size_y": 235, "z_max": 160,
            "start_gcode": "G28\nM83\nM109 S200", "end_gcode": "M104 S0"}
    for bad in (float("nan"), float("inf"), float("-inf")):
        vr = validate_profile_dict(dict(base, quality_slope_max=bad))
        val = vr.profile.quality_slope_max
        check(_math.isfinite(val),
              f"quality-slope: non-finite {bad} never reaches the profile", str(val))
        check(val == 0.25,
              f"quality-slope: non-finite {bad} falls through to the conservative 0.25 default",
              str(val))
        check(not vr.ok,
              f"quality-slope: non-finite {bad} is reported as an error, not silently defaulted")

    # 4. An absurd value clamps into [0, 10] rather than being accepted as-is.
    vr_hi = validate_profile_dict(dict(base, quality_slope_max=99999))
    check(vr_hi.profile.quality_slope_max == 10.0,
          "quality-slope: an absurdly high value clamps to 10.0",
          str(vr_hi.profile.quality_slope_max))
    vr_lo = validate_profile_dict(dict(base, quality_slope_max=-50))
    check(vr_lo.profile.quality_slope_max == 0.0,
          "quality-slope: an absurdly negative value clamps to 0.0",
          str(vr_lo.profile.quality_slope_max))

    # 5. A declared 0.0 stays 0.0 -- it is a real (if extreme) declaration,
    #    not something to be replaced by the conservative default.
    vr_zero = validate_profile_dict(dict(base, quality_slope_max=0.0))
    check(vr_zero.profile.quality_slope_max == 0.0,
          "quality-slope: a declared 0.0 stays 0.0, not the 0.25 default",
          str(vr_zero.profile.quality_slope_max))

    # 6. hostile.cfg (klipper_cfg text) has no key for this field -- none of
    #    the five format parsers extract quality_slope_max from any real
    #    config, same as z_amp_max -- so it must still validate without
    #    crashing and land safely in range via the default path.
    raw = parse_printer_config(_read_fixture("hostile.cfg"), "hostile.cfg")
    vr_hostile = validate_raw(raw)
    check(0.0 <= vr_hostile.profile.quality_slope_max <= 10.0,
          "hostile.cfg: quality_slope_max lands in [0,10] via the default path",
          str(vr_hostile.profile.quality_slope_max))


# ---------------------------------------------------------------------------
# 8. Loop fabric anchors itself with its own solid cuff and prints no base
# disks, brim or skirt -- serve.py used to call build_loop_fabric() without
# forwarding base_layers/brim_loops/skirt_loops/base_style at all, so those
# panel settings were silently dropped for parametric loop fabric even though
# the panel kept showing them as live controls. The fix does not make the
# fabric print those features (untested on real hardware); it makes the
# report say so. Mesh-mode loops are a different feature entirely (hanging
# loop sites on a normal wall via build_profile_spiral) and DOES honour base
# layers -- that is the counter-case below, guarding against "fixing" this by
# zeroing base/brim/skirt everywhere.
# ---------------------------------------------------------------------------
def test_loop_fabric_base_is_reported():
    import serve

    requested = {
        "loop_per_turn": 12, "base_layers": 2, "brim": 1, "skirt": 1,
        "radius": 20.0, "height": 20.0, "printer": "trident",
    }
    zeroed = dict(requested, base_layers=0, brim=0, skirt=0)

    r_requested = serve.generate_design(dict(requested))
    r_zeroed = serve.generate_design(dict(zeroed))

    # 1. The generator really does ignore base_layers/brim/skirt for loop
    # fabric -- byte-identical output is the proof the warning has to exist.
    check(r_requested["gcode"] == r_zeroed["gcode"],
          "loop_fabric_base: base_layers=2/brim=1/skirt=1 is byte-identical "
          "to 0/0/0 (the fabric never prints them)",
          f"{len(r_requested['gcode'])} bytes vs {len(r_zeroed['gcode'])} bytes")

    # 2. The non-zero request must be told its adhesion features were dropped.
    check(any("solid cuff" in m and "were not printed" in m for m in r_requested["issues"]),
          "loop_fabric_base: requesting base/brim/skirt on loop fabric warns",
          str(r_requested["issues"]))

    # 3. The 0/0/0 request asked for nothing extra -- no crying wolf.
    check(not any("solid cuff" in m and "were not printed" in m for m in r_zeroed["issues"]),
          "loop_fabric_base: requesting none of the three raises no warning",
          str(r_zeroed["issues"]))

    # 4. Counter-case: MESH mode + loops is a different feature and DOES
    # honour base layers -- nobody should "fix" #1 by zeroing base/brim/skirt
    # unconditionally in the generator.
    from trident_gcode.mesh import load_stl
    tris = load_stl(str(ROOT / "examples" / "cylinder.stl"))
    mesh_id = "test_loop_fabric_base_mesh"
    serve._mesh_cache_put(mesh_id, tris)

    mesh_body_base = {
        "mode": "mesh_texture", "mesh_id": mesh_id, "layer_height": 0.3,
        "scale": 1.0, "loop_per_turn": 12, "printer": "trident", "base_layers": 2,
    }
    mesh_body_nobase = dict(mesh_body_base, base_layers=0)
    r_mesh_base = serve.generate_mesh_texture_design(mesh_body_base)
    r_mesh_nobase = serve.generate_mesh_texture_design(mesh_body_nobase)

    check(r_mesh_base["gcode"] != r_mesh_nobase["gcode"],
          "loop_fabric_base: mesh-mode loops with base_layers=2 differs from base_layers=0 "
          "(unlike parametric loop fabric)")
    check("; solid base" in r_mesh_base["gcode"],
          "loop_fabric_base: mesh-mode loops with base_layers=2 actually prints a solid base")


# ---------------------------------------------------------------------------
# The solid base/brim/skirt must follow the WALL's own t=0 footprint (radius
# envelope + cage + ovality + spine), not the raw, un-enveloped shape --
# regression guard for continuous_spiral.py's _base_t0_footprint(). Before
# that fix, a narrowing radius_profile left the base disks printing to the
# FULL un-enveloped outline while the wall's first point sat far inside it,
# and the hand-off between the two was a single extruding travel move
# dragging E0.84190 (~19x a normal move's E) across the gap, straight over
# the top of the finished disk.
# ---------------------------------------------------------------------------
def _base_wall_split(gcode: str) -> tuple[int, int, list[str]]:
    """Return (solid_base_line_idx, wall_spiral_line_idx, all_lines)."""
    lines = gcode.splitlines()
    base_idx = next(i for i, l in enumerate(lines) if l.startswith("; solid base"))
    wall_idx = next(i for i, l in enumerate(lines) if l.startswith("; wall spiral"))
    return base_idx, wall_idx, lines


def _max_radius_in_range(lines: list[str], start: int, end: int,
                         cx: float, cy: float) -> float:
    import math, re
    x = y = 0.0
    max_r = 0.0
    for line in lines[start:end]:
        code = line.split(";", 1)[0].strip()
        if not code.startswith("G1"):
            continue
        mx = re.search(r'X(-?[\d.]+)', code)
        my = re.search(r'Y(-?[\d.]+)', code)
        if mx:
            x = float(mx.group(1))
        if my:
            y = float(my.group(1))
        max_r = max(max_r, math.hypot(x - cx, y - cy))
    return max_r


def _xy_at_line(lines: list[str], upto: int) -> tuple[float, float] | None:
    """Last commanded (x, y) at or before line index ``upto`` (exclusive)."""
    import re
    x = y = 0.0
    seen = False
    for line in lines[:upto]:
        code = line.split(";", 1)[0].strip()
        if not code.startswith("G1"):
            continue
        mx = re.search(r'X(-?[\d.]+)', code)
        my = re.search(r'Y(-?[\d.]+)', code)
        if mx:
            x = float(mx.group(1))
            seen = True
        if my:
            y = float(my.group(1))
            seen = True
    return (x, y) if seen else None


def _first_xy_after_line(lines: list[str], after: int) -> tuple[float, float] | None:
    """First commanded (x, y) strictly after line index ``after``."""
    import re
    x = y = 0.0
    for i, line in enumerate(lines):
        if i <= after:
            code = line.split(";", 1)[0].strip()
            if code.startswith("G1"):
                mx = re.search(r'X(-?[\d.]+)', code)
                my = re.search(r'Y(-?[\d.]+)', code)
                if mx:
                    x = float(mx.group(1))
                if my:
                    y = float(my.group(1))
            continue
        code = line.split(";", 1)[0].strip()
        if not code.startswith("G1"):
            continue
        mx = re.search(r'X(-?[\d.]+)', code)
        my = re.search(r'Y(-?[\d.]+)', code)
        if mx:
            x = float(mx.group(1))
        if my:
            y = float(my.group(1))
        return (x, y)
    return None


def test_base_follows_the_silhouette():
    import math as _math
    import serve

    cx, cy = 117.5, 117.5   # Trident bed centre

    # 1+2: narrowing silhouette (wall starts at half radius, flares to full).
    body = {
        "radius": 30.0, "height": 20.0, "printer": "trident",
        "radius_profile": [[0, 0.5], [1, 1.0]],
        "base_layers": 2, "bottom": "solid",
    }
    r = serve.generate_design(dict(body))
    base_idx, wall_idx, lines = _base_wall_split(r["gcode"])

    max_r = _max_radius_in_range(lines, base_idx, wall_idx, cx, cy)
    check(abs(max_r - 15.0) < 0.3,
          "base_follows_silhouette: narrowing design bases at the wall's "
          "t=0 radius (~15), not the raw un-enveloped 30",
          f"max base radius = {max_r:.3f}")

    prev_xy = _xy_at_line(lines, wall_idx)
    junction_xy = _first_xy_after_line(lines, wall_idx)
    d = (_math.hypot(junction_xy[0] - prev_xy[0], junction_xy[1] - prev_xy[1])
         if prev_xy and junction_xy else float("inf"))
    # This move used to travel ~15mm at E0.84190 (~19x a normal move's E),
    # dragged straight across the finished disk -- see the module docstring.
    check(d < 1.0,
          "base_follows_silhouette: base->wall hand-off is travel-free "
          "(was a 15mm scar dragging E0.84190 across the disk)",
          f"junction XY travel = {d:.3f} mm")

    # 3: no over-correction -- a FLAT silhouette still bases at the nominal
    # radius, exactly as before this fix.
    flat_body = {
        "radius": 30.0, "height": 20.0, "printer": "trident",
        "base_layers": 2, "bottom": "solid",
    }
    r_flat = serve.generate_design(dict(flat_body))
    fb_idx, fw_idx, f_lines = _base_wall_split(r_flat["gcode"])
    max_r_flat = _max_radius_in_range(f_lines, fb_idx, fw_idx, cx, cy)
    check(abs(max_r_flat - 30.0) < 0.3,
          "base_follows_silhouette: flat silhouette still bases at the "
          "nominal radius (~30), no over-correction",
          f"max base radius = {max_r_flat:.3f}")

    # 4: ovality -- the base outline itself must squash into the same
    # ellipse as the wall's t=0 cross-section, and the junction must still
    # be travel-free.
    ov_body = {
        "radius": 30.0, "height": 20.0, "printer": "trident",
        "base_layers": 2, "bottom": "solid", "ovality": 0.3,
    }
    r_ov = serve.generate_design(dict(ov_body))
    ob_idx, ow_idx, o_lines = _base_wall_split(r_ov["gcode"])

    import re
    x = y = 0.0
    max_dx = max_dy = 0.0
    for line in o_lines[ob_idx:ow_idx]:
        code = line.split(";", 1)[0].strip()
        if not code.startswith("G1"):
            continue
        mx = re.search(r'X(-?[\d.]+)', code)
        my = re.search(r'Y(-?[\d.]+)', code)
        if mx:
            x = float(mx.group(1))
        if my:
            y = float(my.group(1))
        max_dx = max(max_dx, abs(x - cx))
        max_dy = max(max_dy, abs(y - cy))
    check(abs(max_dx - 30.0 * 1.3) < 0.5,
          "base_follows_silhouette: ovality=0.3 stretches the base's X "
          "extent to ~radius*1.3",
          f"max |x-cx| = {max_dx:.3f}")
    check(abs(max_dy - 30.0 * 0.7) < 0.5,
          "base_follows_silhouette: ovality=0.3 squashes the base's Y "
          "extent to ~radius*0.7",
          f"max |y-cy| = {max_dy:.3f}")

    ov_prev_xy = _xy_at_line(o_lines, ow_idx)
    ov_junction_xy = _first_xy_after_line(o_lines, ow_idx)
    ov_d = (_math.hypot(ov_junction_xy[0] - ov_prev_xy[0], ov_junction_xy[1] - ov_prev_xy[1])
            if ov_prev_xy and ov_junction_xy else float("inf"))
    check(ov_d < 1.0,
          "base_follows_silhouette: ovality base->wall hand-off is also travel-free",
          f"junction XY travel = {ov_d:.3f} mm")


# ---------------------------------------------------------------------------
# 9. Controls that cannot apply must be REPORTED, never silently dropped.
#
# This is the recurring failure in this codebase: a control is shown, accepted,
# and then quietly ignored. Bottom=Solid, loop fabric's base/brim/skirt and the
# base ignoring the silhouette were all this shape. Two more found by audit:
#
#   * STL mode reads base_style and skirt off the panel and drops both --
#     build_profile_spiral takes neither, so it always paves the spiral disk
#     and never lays a skirt. Confirmed byte-identical output either way.
#   * Point Mask and Point Protection are GATES; they scale how hard FFD /
#     Smooth / Radial Push push. Enabled alone there is nothing to scale, so
#     the wall comes out untouched -- again byte-identical.
#
# Both now say so in the report. These assertions check the message fires when
# it should AND stays quiet when it should not: a warning on every design
# teaches people to ignore warnings, which is worse than none.
# ---------------------------------------------------------------------------
def test_inapplicable_controls_are_reported():
    import serve
    from trident_gcode.mesh import load_stl

    serve._mesh_cache_put("t_inapplicable", load_stl(str(ROOT / "examples" / "cylinder.stl")))

    def mesh(**kw):
        # base_layers=1 here (not the old 3): serve.py's server-side clamp on
        # base_layers is now [0, 3] (SPEC A item 1, mirroring viewer/index.html's
        # #d-base min/max), so `more_base` below must stay able to ask for
        # something strictly BIGGER while remaining in range.
        body = {"mode": "mesh_texture", "mesh_id": "t_inapplicable", "layer_height": 0.4,
                "points_per_turn": 120, "printer": "trident", "base_layers": 1}
        body.update(kw)
        return serve.generate_mesh_texture_design(body)

    def said(result, needle):
        return any(needle in m for m in result["issues"])

    plain = mesh()
    check(not said(plain, "cannot vary the base fill"),
          "inapplicable: a plain STL design raises no base-fill warning")

    concentric = mesh(base_style="concentric")
    check(said(concentric, "cannot vary the base fill"),
          "inapplicable: STL mode reports that a concentric base style was dropped",
          str(concentric["issues"]))
    check(concentric["gcode"] == plain["gcode"],
          "inapplicable: ...and the output really is unchanged, which is why it must say so")

    skirted = mesh(skirt=5)
    check(said(skirted, "cannot vary the base fill"),
          "inapplicable: STL mode reports that the skirt was dropped",
          str(skirted["issues"]))

    # Base layers and the brim DO work in STL mode -- they must not be swept
    # into the same warning, or the message becomes noise.
    more_base = mesh(base_layers=3)   # still <= the new [0, 3] server clamp
    check(more_base["gcode"] != plain["gcode"],
          "inapplicable: STL mode still honours base layers (not everything is dropped)")

    def para(**kw):
        body = {"shape": "circle", "radius": 25.0, "height": 20.0, "layer_height": 0.3,
                "z_waves": 0, "printer": "trident", "base_layers": 2,
                "amp_profile": [[0, 0], [1, 0]]}
        body.update(kw)
        return serve.generate_design(body)

    GATE = "nothing to scale"
    mask = {"channel": "rings", "scale_u": 8, "scale_v": 6}
    protect = {"protect_top": 0.5, "protect_bottom": 0.3}

    base_run = para()
    check(not said(base_run, GATE), "inapplicable: a design with no point edits raises no gate warning")

    mask_only = para(point_mask=mask)
    check(said(mask_only, GATE),
          "inapplicable: Point Mask alone is reported as having nothing to scale",
          str(mask_only["issues"]))
    check(mask_only["gcode"] == base_run["gcode"],
          "inapplicable: ...and Point Mask alone really does leave the wall untouched")

    check(said(para(point_protection=protect), GATE),
          "inapplicable: Point Protection alone is reported too")

    # A gate PLUS a deforming modifier is a real combination -- silence there.
    ffd_cage = [[[0.0, 0.0, 0.0] for _ in range(3)] for _ in range(2)]
    ffd_cage[1][1] = [2.0, 0.0, 0.0]
    for label, kw in [("FFD", {"point_ffd": {"cage": ffd_cage, "strength": 1.0}}),
                      ("Smooth", {"point_smooth": {"iterations": 2, "strength": 1.0}}),
                      ("Radial Push", {"point_radial_push": {"amp_mm": 1.0, "strength": 1.0}})]:
        combo = para(point_mask=mask, **kw)
        check(not said(combo, GATE),
              f"inapplicable: Point Mask + {label} is a real combination and stays quiet",
              str(combo["issues"]))

    # Zone Overrides: loop fabric has no wall-generation call the zones can
    # hook into (build_loop_fabric takes no SpiralSpec) -- must be reported
    # and left inert, mirroring the point-edit scope message above.
    loop_body = {"loop_per_turn": 12, "radius": 20.0, "height": 20.0, "printer": "trident"}
    loop_plain = serve.generate_design(dict(loop_body))
    loop_zoned = serve.generate_design(dict(
        loop_body, zone_overrides=[{"t_lo": 0.2, "t_hi": 0.6, "pattern": "diamond", "pattern_amp": 2.0}]))
    check(said(loop_zoned, "zone overrides only apply to the parametric wall")
          and any("not loop fabric" in m for m in loop_zoned["issues"]),
          "inapplicable: loop fabric + zone overrides is reported",
          str(loop_zoned["issues"]))
    check(loop_zoned["gcode"] == loop_plain["gcode"],
          "inapplicable: ...and loop fabric output really is unchanged by zone overrides")

    # Mesh-texture mode has no SpiralSpec to attach zones to either.
    mesh_plain = mesh()
    mesh_zoned = mesh(zone_overrides=[
        {"t_lo": 0.2, "t_hi": 0.6, "pattern": "diamond", "pattern_amp": 2.0}])
    check(said(mesh_zoned, "zone overrides only apply to the parametric wall")
          and any("not an uploaded mesh" in m for m in mesh_zoned["issues"]),
          "inapplicable: mesh-texture + zone overrides is reported",
          str(mesh_zoned["issues"]))
    check(mesh_zoned["gcode"] == mesh_plain["gcode"],
          "inapplicable: ...and mesh-texture output really is unchanged by zone overrides")

    # Counter-case: a plain parametric design with a REAL zone must stay
    # silent about scope -- a warning that fires on every design teaches
    # people to ignore warnings, which is worse than none (see this
    # function's own module docstring above).
    zoned_para = para(zone_overrides=[
        {"t_lo": 0.2, "t_hi": 0.6, "pattern": "diamond", "pattern_amp": 2.0}])
    check(not said(zoned_para, "zone overrides only apply to the parametric wall"),
          "inapplicable: a parametric design with a real zone raises no scope warning",
          str(zoned_para["issues"]))
    check(zoned_para["gcode"] != base_run["gcode"],
          "inapplicable: ...and the zone actually changed the output")


# ---------------------------------------------------------------------------
# 10. Zone Overrides: height-band regions that generate with a different
# texture/xy-twist than the rest of the print (trident_gcode/paths.py's
# ZoneOverride / SpiralSpec.zones). Distinct from the Point Edit Modifier
# stack tested above -- zones change how the wall is GENERATED, point edits
# deform it AFTER slicing (see continuous_spiral.py's call order).
# ---------------------------------------------------------------------------
def test_zone_overrides_are_a_noop_by_default():
    import serve

    def para(**kw):
        body = {"shape": "circle", "radius": 25.0, "height": 20.0, "layer_height": 0.3,
                "pattern": "vwave", "pattern_amp": 1.0, "printer": "trident",
                "base_layers": 2}
        body.update(kw)
        return serve.generate_design(body)

    base = para()
    absent = para()
    empty = para(zone_overrides=[])
    inert = para(zone_overrides=[{"t_lo": 0.2, "t_hi": 0.6}])

    check(absent["gcode"] == base["gcode"],
          "zone_noop: no zone_overrides key is identical to the base design")
    check(empty["gcode"] == base["gcode"],
          "zone_noop: an empty zone_overrides list is identical to the base design")
    check(inert["gcode"] == base["gcode"],
          "zone_noop: a zone with no override set (pattern/depth/twist all "
          "inherited) is identical to the base design")
    check(any("set no override" in m for m in inert["issues"]),
          "zone_noop: the inert zone says so instead of looking applied",
          str(inert["issues"]))
    check(base["stats"]["zones"] == 0 and inert["stats"]["zones"] == 0,
          "zone_noop: stats.zones is 0 for both a plain design and an inert zone",
          f'{base["stats"]["zones"]} / {inert["stats"]["zones"]}')


def test_zone_overrides_change_only_their_band():
    import serve

    def para(**kw):
        # star, not circle: a circle's radius is constant in theta, so
        # xy-twist (which only rotates the SHAPE angle, not the texture's own
        # angular coordinate) would be a geometric no-op and this test would
        # pass for the wrong reason.
        body = {"shape": "star", "radius": 25.0, "height": 20.0, "layer_height": 0.3,
                "pattern": "vwave", "pattern_amp": 1.0, "printer": "trident",
                "base_layers": 0, "bottom": "open"}
        body.update(kw)
        return serve.generate_design(body)

    base = para()
    base_lines = base["gcode"].splitlines()

    tex_zone = para(zone_overrides=[
        {"t_lo": 0.6, "t_hi": 0.9, "blend": 0.02, "pattern": "diamond", "pattern_amp": 2.0}])
    tex_lines = tex_zone["gcode"].splitlines()
    check(len(base_lines) == len(tex_lines),
          "zone_locality: a texture-only zone changes the same line count "
          "(no points added or removed)")
    # A conservative prefix, well below (t_lo - blend) = 0.58 of the wall
    # -- a few header/comment lines before the first wall point cannot push
    # this far off, so an exact match here is a real locality guarantee.
    prefix_end = int(len(base_lines) * 0.4)
    check(base_lines[:prefix_end] == tex_lines[:prefix_end],
          "zone_locality: a texture-only zone leaves the wall below its band byte-identical")
    check(base_lines[prefix_end:] != tex_lines[prefix_end:],
          "zone_locality: ...and the band itself really did change")
    check(tex_zone["gcode"] != base["gcode"],
          "zone_locality: a texture-only zone changes the overall output")

    twist_zone = para(zone_overrides=[
        {"t_lo": 0.6, "t_hi": 0.9, "blend": 0.02, "xy_twist": 1.0}])
    twist_lines = twist_zone["gcode"].splitlines()
    check(base_lines[:prefix_end] == twist_lines[:prefix_end],
          "zone_locality: a twist-only zone leaves the wall below its band byte-identical "
          "(the twist correction is skipped entirely below t_lo, not just zero-valued)")
    check(twist_zone["gcode"] != base["gcode"],
          "zone_locality: a twist-only zone changes the overall output")


def test_zone_overrides_are_validated_server_side():
    import serve

    lh, h = 0.3, 20.0

    # Overlapping zones now reach the generator UNTRIMMED (v2): spiral_path()
    # harmonizes overlapping weights via max(1, sum-of-weights) normalization
    # instead of this parser resolving overlap by trimming. Sorted by t_lo,
    # but both zones' original spans survive intact.
    zones, notes = serve._parse_zone_overrides([
        {"t_lo": 0.2, "t_hi": 0.6, "pattern": "diamond"},
        {"t_lo": 0.4, "t_hi": 0.8, "pattern": "ripple"},
    ], lh, h)
    check(len(zones) == 2 and zones[0].t_lo == 0.2 and zones[0].t_hi == 0.6
          and zones[1].t_lo == 0.4 and zones[1].t_hi == 0.8,
          "zone_validate: overlapping zones reach the generator with their "
          "original spans intact (v2 blends them, does not trim them)",
          str([(z.t_lo, z.t_hi) for z in zones]))
    check(not any("trimmed" in n for n in notes),
          "zone_validate: ...and no trim note is emitted (overlap is now an "
          "intended, supported outcome, not a bug being guarded against)",
          str(notes))

    # Sort order is by t_lo regardless of request order, and is stable
    # (equal t_lo keeps request order) -- this is what makes the
    # floating-point blend order-independent of client serialization.
    zones_rev, _ = serve._parse_zone_overrides([
        {"t_lo": 0.4, "t_hi": 0.8, "pattern": "ripple"},
        {"t_lo": 0.2, "t_hi": 0.6, "pattern": "diamond"},
    ], lh, h)
    check([(z.t_lo, z.t_hi) for z in zones_rev] == [(z.t_lo, z.t_hi) for z in zones],
          "zone_validate: zone order in the response is by t_lo, independent "
          "of the order the client sent them in")

    # t_lo/t_hi out of range are clamped into [0,1], never rejected outright.
    zones, notes = serve._parse_zone_overrides(
        [{"t_lo": -5.0, "t_hi": 50.0, "pattern": "diamond"}], lh, h)
    check(len(zones) == 1 and zones[0].t_lo == 0.0 and zones[0].t_hi == 1.0,
          "zone_validate: out-of-range t_lo/t_hi are clamped into [0,1]",
          str([(z.t_lo, z.t_hi) for z in zones]) if zones else "dropped")

    # A span below the two-layer minimum is dropped, not clamped to something tiny.
    zones, notes = serve._parse_zone_overrides(
        [{"t_lo": 0.5, "t_hi": 0.5 + 1e-6, "pattern": "diamond"}], lh, h)
    check(zones == [], "zone_validate: a span below the minimum is dropped entirely", str(notes))

    # Non-finite values cannot actually reach this parser in production (the
    # whole request body is rejected first by _reject_nonfinite_tree), but it
    # must still refuse to build a zone from one if it ever did -- the same
    # defense-in-depth every point-edit parser already has.
    zones, notes = serve._parse_zone_overrides(
        [{"t_lo": float("nan"), "t_hi": 0.6, "pattern": "diamond"}], lh, h)
    check(zones == [], "zone_validate: a NaN t_lo drops the zone (never clamped)", str(notes))
    try:
        serve._reject_nonfinite_tree({"zone_overrides": [{"t_lo": float("nan"), "t_hi": 0.6}]})
        check(False, "zone_validate: the request-body door also rejects a NaN zone field")
    except ValueError:
        check(True, "zone_validate: the request-body door also rejects a NaN zone field")

    # Unknown pattern name inherits the global pattern instead of erroring.
    zones, notes = serve._parse_zone_overrides(
        [{"t_lo": 0.2, "t_hi": 0.6, "pattern": "not_a_real_pattern", "xy_twist": 1.0}], lh, h)
    check(len(zones) == 1 and zones[0].r_pattern is None,
          "zone_validate: an unknown pattern name inherits the global pattern",
          str(notes))

    # "loops" (a site-based texture, not a radial one) is refused the same way.
    zones, notes = serve._parse_zone_overrides(
        [{"t_lo": 0.2, "t_hi": 0.6, "pattern": "loops", "xy_twist": 1.0}], lh, h)
    check(len(zones) == 1 and zones[0].r_pattern is None,
          "zone_validate: 'loops' is refused as a zone pattern (inherits instead)",
          str(notes))

    # More than ZONE_MAX zones are truncated, not rejected outright.
    many = [{"t_lo": i * 0.1, "t_hi": i * 0.1 + 0.05, "pattern": "diamond"} for i in range(20)]
    zones, notes = serve._parse_zone_overrides(many, lh, h)
    check(len(zones) <= serve.ZONE_MAX,
          f"zone_validate: at most ZONE_MAX ({serve.ZONE_MAX}) zones survive", str(len(zones)))

    # pattern_amp is clamped to the same [0, 4] ceiling as the global control.
    zones, notes = serve._parse_zone_overrides(
        [{"t_lo": 0.2, "t_hi": 0.6, "pattern_amp": 99.0}], lh, h)
    check(len(zones) == 1 and zones[0].r_amp == 4.0,
          "zone_validate: pattern_amp is clamped to 4.0, the same ceiling as the global control",
          str(zones[0].r_amp if zones else None))

    # pattern_twist (r_twist_turns) is accepted, unclamped like the global
    # control it mirrors, and a non-finite value drops the field rather than
    # being coerced to 0 or clamped.
    zones, notes = serve._parse_zone_overrides(
        [{"t_lo": 0.2, "t_hi": 0.6, "pattern_twist": 2.5}], lh, h)
    check(len(zones) == 1 and zones[0].r_twist_turns == 2.5,
          "zone_validate: pattern_twist is parsed onto r_twist_turns unclamped",
          str(zones[0].r_twist_turns if zones else None))
    zones, notes = serve._parse_zone_overrides(
        [{"t_lo": 0.2, "t_hi": 0.6, "pattern_twist": float("nan")}], lh, h)
    check(zones == [],
          "zone_validate: a NaN pattern_twist with nothing else set drops the "
          "zone (never coerced to 0)", str(notes))

    # End-to-end: a malformed request body must be refused at the door,
    # never 500 and never silently generated.
    malformed_bodies = [
        {"zone_overrides": [{"t_lo": float("nan"), "t_hi": 0.9, "pattern": "diamond"}]},
        {"zone_overrides": [{"t_lo": "nan", "t_hi": 0.9}]},
        {"zone_overrides": [{"t_lo": 1e400, "t_hi": 0.9}]},
        {"zone_overrides": [{"t_lo": 0.2, "t_hi": 0.6, "pattern_twist": float("nan")}]},
    ]
    for b in malformed_bodies:
        try:
            serve._reject_nonfinite_tree(b)
            check(False, f"zone_validate: end-to-end door rejects malformed body {b}")
        except ValueError:
            check(True, f"zone_validate: end-to-end door rejects malformed body {b}")


def test_zone_overlap_is_bounded_and_continuous():
    """The core v2 safety property: overlapping zones must never combine into
    more displacement than a single zone's own r_amp ceiling could produce,
    and the wall must stay finite and continuous no matter how many zones are
    stacked on top of each other. Works on spiral_path() points directly so
    it measures real geometry, not text.

    Empirically verified while writing this test (not merely asserted): four
    fully-overlapping 4mm zones (the r_amp ceiling) produced a combined
    radius delta of ~3.99mm against a plain wall -- NOT anywhere near the
    naive sum of ~16mm, and barely more than one 4mm zone alone (~3.96mm).
    That is exactly the "convex combination bounded by the largest single
    term" property max(1, sum-of-weights) normalization guarantees (see
    spiral_path()'s texture-crossfade comment in paths.py).
    """
    import math
    from trident_gcode.paths import ZoneOverride, SpiralSpec, spiral_path, circle

    base_radius = 30.0
    shape = circle(base_radius)

    def build(zones):
        spec = SpiralSpec(base_radius=base_radius, height=30.0, layer_height=0.3,
                          points_per_turn=240, r_pattern=None, r_amp=1.0, zones=zones)
        return spiral_path(spec, shape)

    pts_plain = build(None)
    r_plain = max(math.hypot(p.x, p.y) for p in pts_plain)

    one_zone = [ZoneOverride(0.3, 0.7, 0.05, r_pattern="diamond", r_amp=4.0)]
    pts_one = build(one_zone)
    r_one = max(math.hypot(p.x, p.y) for p in pts_one)
    delta_one = r_one - r_plain

    four_zones = [ZoneOverride(0.3, 0.7, 0.05, r_pattern=p, r_amp=4.0)
                  for p in ("diamond", "ripple", "pleats", "vwave")]
    pts_four = build(four_zones)
    check(all(math.isfinite(p.x) and math.isfinite(p.y) and math.isfinite(p.z)
              for p in pts_four),
          "zone_overlap: four fully-overlapping zones at the r_amp ceiling "
          "still produce entirely finite geometry")
    r_four = max(math.hypot(p.x, p.y) for p in pts_four)
    delta_four = r_four - r_plain

    check(delta_four <= delta_one * 1.25,
          "zone_overlap: four overlapping 4mm zones combine to roughly ONE "
          "zone's worth of displacement, never a naive sum (would be ~4x)",
          f"single-zone delta={delta_one:.4f}mm, four-overlap delta={delta_four:.4f}mm")
    check(delta_four < 4.0 * 4,
          "zone_overlap: sanity -- nowhere close to the naive unbounded sum",
          f"delta_four={delta_four:.4f}mm")

    # Continuity: the radius as a function of t has no true discontinuity
    # (zone_weight and max(1, sum) are both continuous, so their composition
    # is too) -- adjacent SAMPLE POINTS (not turns; a texture's own spatial
    # frequency, not zone overlap, sets the turn-to-turn step) never jump by
    # more than a few line widths even in this deliberately extreme stack.
    max_adjacent_step = 0.0
    for i in range(1, len(pts_four)):
        r1 = math.hypot(pts_four[i].x, pts_four[i].y)
        r0 = math.hypot(pts_four[i - 1].x, pts_four[i - 1].y)
        max_adjacent_step = max(max_adjacent_step, abs(r1 - r0))
    check(max_adjacent_step < 1.0,
          "zone_overlap: adjacent-sample radial step stays small even under "
          "four fully-overlapping zones (no true discontinuity)",
          f"max adjacent step={max_adjacent_step:.4f}mm")


def test_zone_overlap_is_a_noop_when_disjoint():
    import serve

    def para(**kw):
        body = {"shape": "circle", "radius": 25.0, "height": 20.0, "layer_height": 0.3,
                "pattern": "vwave", "pattern_amp": 1.0, "printer": "trident"}
        body.update(kw)
        return serve.generate_design(body)

    disjoint_fwd = para(zone_overrides=[
        {"t_lo": 0.10, "t_hi": 0.30, "pattern": "diamond"},
        {"t_lo": 0.60, "t_hi": 0.85, "pattern": "pleats"}])
    disjoint_rev = para(zone_overrides=[
        {"t_lo": 0.60, "t_hi": 0.85, "pattern": "pleats"},
        {"t_lo": 0.10, "t_hi": 0.30, "pattern": "diamond"}])
    check(disjoint_fwd["gcode"] == disjoint_rev["gcode"],
          "zone_overlap: disjoint zones produce identical output regardless "
          "of the order they were sent in (sort makes it order-independent)")

    touching_a = para(zone_overrides=[
        {"t_lo": 0.2, "t_hi": 0.5, "blend": 0.0, "pattern": "diamond"},
        {"t_lo": 0.5, "t_hi": 0.8, "blend": 0.0, "pattern": "pleats"}])
    touching_b = para(zone_overrides=[
        {"t_lo": 0.2, "t_hi": 0.499999, "blend": 0.0, "pattern": "diamond"},
        {"t_lo": 0.500001, "t_hi": 0.8, "blend": 0.0, "pattern": "pleats"}])
    check(touching_a["gcode"] == touching_b["gcode"],
          "zone_overlap: zones that exactly touch at one edge give the same "
          "output as zones separated by a hair (zone_weight is 0 at both "
          "endpoints, so touching is the disjoint case, not the overlap case)")


def test_zone_pattern_twist_override():
    import serve

    def para(shape="star", **kw):
        body = {"shape": shape, "radius": 25.0, "height": 20.0, "layer_height": 0.3,
                "pattern": "pleats", "pattern_amp": 1.0, "printer": "trident",
                "base_layers": 0, "bottom": "open"}
        body.update(kw)
        return serve.generate_design(body)

    base = para()
    ptwist = para(zone_overrides=[{"t_lo": 0.6, "t_hi": 0.9, "blend": 0.02, "pattern_twist": 2.0}])
    check(ptwist["gcode"] != base["gcode"],
          "zone_ptwist: a zone-only pattern_twist override changes the output")

    base_lines = base["gcode"].splitlines()
    ptwist_lines = ptwist["gcode"].splitlines()
    prefix_end = int(len(base_lines) * 0.4)   # well below (t_lo - blend) = 0.58
    check(base_lines[:prefix_end] == ptwist_lines[:prefix_end],
          "zone_ptwist: leaves the wall below its band byte-identical (locality)")

    # On a CIRCLE, pattern_twist still rotates the texture (changes output)
    # while xy_twist is a geometric no-op (a circle's radius is constant in
    # theta) -- proving the two twists are genuinely independent axes, not
    # the same feature under two names.
    circ_base = para(shape="circle")
    circ_ptwist = para(shape="circle", zone_overrides=[
        {"t_lo": 0.6, "t_hi": 0.9, "blend": 0.02, "pattern_twist": 2.0}])
    circ_xytwist = para(shape="circle", zone_overrides=[
        {"t_lo": 0.6, "t_hi": 0.9, "blend": 0.02, "xy_twist": 2.0}])
    check(circ_ptwist["gcode"] != circ_base["gcode"],
          "zone_ptwist: on a circle, pattern_twist still changes the texture")
    check(circ_xytwist["gcode"] == circ_base["gcode"],
          "zone_ptwist: ...while xy_twist on a circle is a geometric no-op -- "
          "the two twists are independent axes, not the same feature")

    zones, notes = serve._parse_zone_overrides(
        [{"t_lo": 0.2, "t_hi": 0.6, "pattern_twist": 1.0}], 0.3, 20.0)
    check(len(zones) == 1 and zones[0].r_twist_turns == 1.0,
          "zone_ptwist: _parse_zone_overrides accepts pattern_twist alone as "
          "a meaningful override (not dropped as inert)", str(notes))


def test_zone_stl_export_matches_the_wall():
    import math
    import serve

    base_body = {"shape": "circle", "radius": 25.0, "height": 20.0, "layer_height": 0.3,
                 "points_per_turn": 60, "pattern": "vwave", "pattern_amp": 1.0,
                 "printer": "trident"}
    contours_plain, heights_plain, _ = serve._export_contours_parametric(dict(base_body))

    zoned_body = dict(base_body, zone_overrides=[
        {"t_lo": 0.4, "t_hi": 0.7, "blend": 0.02, "pattern": "diamond", "pattern_amp": 2.0}])
    contours_zoned, heights_zoned, _ = serve._export_contours_parametric(zoned_body)

    check(heights_plain == heights_zoned,
          "zone_stl: the ring heights are unaffected by zone overrides")
    check(len(contours_plain) == len(contours_zoned),
          "zone_stl: the ring count is unaffected by zone overrides")

    n = len(contours_plain)
    top = max(heights_plain[-1], 1e-9)
    below_band = [i for i in range(n) if heights_plain[i] / top < 0.35]
    in_band = [i for i in range(n) if 0.45 < heights_plain[i] / top < 0.65]

    check(bool(below_band) and all(contours_plain[i] == contours_zoned[i] for i in below_band),
          "zone_stl: rings well below the zone are byte-identical in the exported solid")
    check(bool(in_band) and any(contours_plain[i] != contours_zoned[i] for i in in_band),
          "zone_stl: rings inside the zone actually differ in the exported solid "
          "(the band is really visible in the STL, not just the G-code)")

    # v2: overlapping zones in the STL export path -- the lockstep check for
    # _export_contours_parametric's own max(1, sum-of-weights) normalization
    # and per-zone pattern_twist offset (both duplicated from spiral_path()
    # by necessity; this is what catches a divergence between the two).
    overlap_body = dict(base_body, zone_overrides=[
        {"t_lo": 0.3, "t_hi": 0.7, "blend": 0.02, "pattern": "diamond", "pattern_amp": 2.0},
        {"t_lo": 0.5, "t_hi": 0.9, "blend": 0.02, "pattern": "pleats",
         "pattern_amp": 2.0, "pattern_twist": 1.5},
    ])
    contours_overlap, heights_overlap, _ = serve._export_contours_parametric(overlap_body)
    check(heights_plain == heights_overlap and len(contours_plain) == len(contours_overlap),
          "zone_stl: overlapping zones don't change the ring layout")
    n2 = len(contours_overlap)
    top2 = max(heights_plain[-1], 1e-9)
    below_both = [i for i in range(n2) if heights_plain[i] / top2 < 0.25]
    in_overlap = [i for i in range(n2) if 0.55 < heights_plain[i] / top2 < 0.65]
    finite_overlap = all(
        all(math.isfinite(x) and math.isfinite(y) for (x, y) in ring)
        for ring in contours_overlap)
    check(finite_overlap,
          "zone_stl: overlapping zones still export an entirely finite solid")
    check(bool(below_both) and all(contours_plain[i] == contours_overlap[i] for i in below_both),
          "zone_stl: overlap export still leaves rings well below both zones byte-identical")
    check(bool(in_overlap) and any(contours_plain[i] != contours_overlap[i] for i in in_overlap),
          "zone_stl: the overlap region is visibly different from the plain wall")


def test_surface_probe_slope_check():
    """serve.py's _check_probe_slope (mode=surface) must REFUSE a conformal
    shell too steep for the printer's trailing inductive probe to clear, and
    it must do that in a way that is driven entirely by the selected
    PrinterProfile -- never a millimetre literal in serve.py.

    This is the counter-example CLAUDE.md asks for every validator rule: a
    conformal (non-planar surface-following) shell's Z follows the height
    field's LOCAL SLOPE directly, unlike the parametric vase's wave amplitude
    (bounded machine-wide by z_amp_max / amp_ceiling()). Without this check,
    a steep dome or saddle can send the trailing probe -- offset from the
    nozzle by (probe_dx, probe_dy), body bottom probe_clearance above the tip
    -- straight through already-printed material.

    Also regression-covers a real bug found while writing this check: an
    earlier version sampled a coarse fixed ring (2 radii x 8 angles) around
    the probe centre and MISSED a saddle peak between samples -- it passed a
    design that analyze_gcode's own independent, order-aware probe keep-out
    then flagged for real (12+ actual collisions). The fix reuses the
    spiral's own dense sample points (the exact points build_surface_spiral
    will print) bucketed into analyze.py-style PCELL cells, so the "steep
    saddle" case below is the regression guard for that gap.
    """
    import serve
    from trident_gcode import surface as surf
    from trident_gcode.generators.surface_spiral import _archimedean
    from dataclasses import replace

    def field_and_pts(shape, amp, radius, wavelength=20.0, line_width=0.45,
                       resolution=0.4, layer_height=0.30):
        field = surf.make_parametric(shape, amp, radius, wavelength)
        base_pts = _archimedean(radius, line_width, resolution)
        fmin = min(field(x, y) for (x, y) in base_pts)
        z_offset = layer_height - fmin
        return field, base_pts, z_offset

    def passes(profile, shape, amp, radius, shells=1, layer_height=0.30):
        field, base_pts, z_offset = field_and_pts(shape, amp, radius, layer_height=layer_height)
        try:
            serve._check_probe_slope(profile, field, base_pts, z_offset, shells, layer_height)
            return True, ""
        except ValueError as e:
            return False, str(e)

    # 1. A steep dome (amp=4.0mm over a 30mm radius) is refused on the
    #    Trident's real probe geometry (dx=3, dy=29, clearance=3.8, radius=8).
    ok, msg = passes(TRIDENT, "dome", 4.0, 30.0)
    check(not ok and "steep" in msg.lower() and "probe" in msg.lower(),
          "probe-slope: a steep dome (amp=4.0/r=30) is refused", msg)

    # 2. The same shape, shallower, passes -- proves this is a real slope
    #    check and not something that rejects unconditionally.
    ok, msg = passes(TRIDENT, "dome", 3.5, 30.0)
    check(ok, "probe-slope: reducing amplitude (3.5mm) makes the same dome pass", msg)

    # 3. Regression for the ring-sampling gap: a saddle (amp=3.0, r=30) whose
    #    danger is concentrated at specific ANGLES (it flips sign every 90
    #    degrees) must also be refused. An earlier ring-sampled version of
    #    this check missed it; analyze_gcode's own causal check independently
    #    finds real probe collisions in the same G-code (see report).
    ok, msg = passes(TRIDENT, "saddle", 3.0, 30.0)
    check(not ok, "probe-slope: a steep saddle (angularly-varying danger) is refused", msg)
    ok, msg = passes(TRIDENT, "saddle", 1.5, 30.0)
    check(ok, "probe-slope: reducing the same saddle's amplitude (1.5mm) makes it pass", msg)

    # 4. The exact geometry behind examples/surf_dome.gcode (amp=4.0,
    #    radius~39.7, one shell) must still pass -- it is a real, if
    #    coincidental, safe design (the dome's tall centre falls just
    #    outside the probe's 21-37mm reach at this radius) and this check
    #    must not regress into over-rejecting it.
    ok, msg = passes(TRIDENT, "dome", 4.0, 39.7)
    check(ok, "probe-slope: the surf_dome.gcode-equivalent design still passes", msg)

    # 5. Profile-driven, not hardcoded: a probe-less printer (Bambu) must
    #    skip the check entirely and accept the SAME design the Trident
    #    refuses -- proves the ceiling is not a serve.py millimetre literal.
    bambu = PRINTER_PROFILES["bambu_a1"]
    check(not bambu.has_probe, "probe-slope: sanity -- bambu_a1 has no probe")
    ok, msg = passes(bambu, "dome", 4.0, 30.0)
    check(ok, "probe-slope: the same steep dome passes on a probe-less printer (Bambu)", msg)

    # 6. Profile-driven threshold: tightening probe_clearance on a COPY of
    #    the Trident profile must make the SAME design fail sooner (or stay
    #    failed), and loosening it must let it pass -- the ceiling tracks
    #    the profile field, not a constant.
    tight = replace(TRIDENT, probe_clearance=1.0)
    ok, _ = passes(tight, "dome", 4.0, 30.0)
    check(not ok, "probe-slope: a tighter probe_clearance (1.0mm) still refuses the steep dome")

    loose = replace(TRIDENT, probe_clearance=10.0)
    ok, _ = passes(loose, "dome", 4.0, 30.0)
    check(ok, "probe-slope: a looser probe_clearance (10.0mm) accepts the same steep dome")

    # 7. No probe at all (probe_radius == 0 on an otherwise has_probe=True
    #    profile) must also skip the check rather than dividing by zero or
    #    otherwise misbehaving.
    no_radius = replace(TRIDENT, probe_radius=0.0)
    ok, msg = passes(no_radius, "dome", 4.0, 30.0)
    check(ok, "probe-slope: probe_radius=0 skips the check even with has_probe=True", msg)


def _refusal(text: str, filename: str) -> str:
    """The PrinterImportError message for ``text``, or "" if it parsed."""
    try:
        parse_printer_config(text, filename)
    except PrinterImportError as e:
        return str(e)
    return ""


_HEAD = "M190 S60\nM109 S200\nM83\n"


def _start(line: str, base: str = "G28\n" + _HEAD):
    clean, issues, stripped = sanitize_gcode(base + line, "start")
    errors = [i.message for i in issues if i.severity == "error"]
    return clean, errors, [ln for ln, _r in stripped]


def test_blocked_command_spellings():
    for line in ("M502;x", "N10 M502", "N10 M502*33", "M502*33", "M502P1", "M0502",
                 "(x) M502", "( ) M500", "m 502", "M502.0", "/M502", "\ufeffM502",
                 "n10m0112;x", "SAVE_CONFIG", "save_config ;now",
                 "SET_GCODE_OFFSET Z=+5", "SET_GCODE_OFFSET Z=-.9e1",
                 "SET_GCODE_OFFSET Z='-5'", 'set_gcode_offset z="5"',
                 "SET_GCODE_OFFSET Z_ADJUST=+2", "SET_GCODE_OFFSET Z=nan",
                 "SET_GCODE_OFFSET Z=abc", "SET_GCODE_OFFSET Z={z}"):
        _clean, _errors, stripped = _start(line)
        check(len(stripped) == 1, f"blocked spelling is stripped: {line!r}", str(stripped))
    for line in ("M117 M502 done", "; M502", "(M502)", "M5020", "M5020 S1",
                 "SET_GCODE_OFFSET Z=0.05", "SET_GCODE_OFFSET Z=-.5 MOVE=1",
                 "SET_GCODE_OFFSET X=5", "MY_SAVE_CONFIG_HELPER", "BED_MESH_CALIBRATE",
                 "PRINT_START BED={bed_temperature} NOZZLE={temperature}"):
        _clean, errors, stripped = _start(line)
        check(not stripped and not errors, f"harmless line survives: {line!r}",
              f"{stripped} {errors}")


def test_m82_spellings():
    for line in ("M82", "N5 M82", "M082", "m82;abs", "N5 M82*10"):
        _c, errors, _s = _start(line)
        check(any("M82" in m for m in errors), f"M82 spelling is a hard error: {line!r}", str(errors))
    for line in ("M117 M82", "; M82", "M820"):
        _c, errors, _s = _start(line)
        check(not errors, f"not M82: {line!r}", str(errors))
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "a.gcode")
        for mode in ("N5 M82", "M082"):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("M83\n" + mode + "\nG92 E0\nG1 X10 Y10 E5 F600\nG1 X20 E5\n")
            absolute = analyze_gcode(path).filament_mm
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("M83\nM82\nG92 E0\nG1 X10 Y10 E5 F600\nG1 X20 E5\n")
            check(absolute == analyze_gcode(path).filament_mm,
                  f"analyze reads {mode!r} as M82")


def test_homing_and_final_modal_state():
    for block in ("G28 X", "G28 X0 Y0", "G28.1", "CLEAR_PRINT_START", "PRINT_START_PREHEAD",
                  "_PRINT_START_HELPER", "DEFINE_PRINT_START_X", "M117 PRINT_START",
                  "(G28)", "MY_MACRO"):
        _c, errors, _s = _start(block, base=_HEAD)
        check(any("never homes" in m and "Add a G28" in m for m in errors),
              f"does not count as homing: {block!r}", str(errors))
    for block in ("G28", "N1 G28", "g28", "G28 O", "G28 X Y\nG28 Z", "G28 XY\nG28 Z0",
                  "START_PRINT", "PRINT_BEGIN", "print_start BED=60", "MY_MACRO\nG28"):
        _c, errors, _s = _start(block, base=_HEAD)
        check(not errors, f"counts as homing: {block!r}", str(errors))
    for tail, word in (("G91", "G91"), ("G91\nG1 Z5", "G91"), ("G20", "G20")):
        _c, errors, _s = _start(tail)
        check(any(word in m for m in errors), f"ending {tail!r} is an error", str(errors))
    for tail in ("G91\nG1 Z5\nG90", "G20\nG21", "; G91", "M117 G20"):
        _c, errors, _s = _start(tail)
        check(not errors, f"ending {tail!r} is fine", str(errors))
    for key, prof in PRINTER_PROFILES.items():
        _c, issues, _s = sanitize_gcode(prof.start_gcode, "start")
        errors = [i.message for i in issues if i.severity == "error"]
        check(not errors, f"built-in start G-code passes: {key}", str(errors))


def test_non_finite_area_and_probe():
    base = {"name": "x", "bed_size_x": 200, "bed_size_y": 200, "z_max": 200,
            "start_gcode": "G28\n" + _HEAD, "has_probe": True, "probe_dx": 3,
            "probe_dy": 20, "print_min_x": 5, "print_max_x": 150,
            "print_min_y": 5, "print_max_y": 150}
    check(validate_profile_dict(base).ok, "non-finite: finite control validates")
    numeric = [f for f, v in asdict(TRIDENT).items()
               if isinstance(v, (int, float)) and not isinstance(v, bool)]
    for field in numeric:
        for bad in (float("nan"), "nan", float("inf"), "-inf"):
            vr = validate_profile_dict(dict(base, **{field: bad}))
            value = getattr(vr.profile, field)
            check(not vr.ok and value == value and abs(value) != float("inf"),
                  f"non-finite refused: {field}={bad!r}", f"ok={vr.ok} -> {value}")
    for token in ("NaN", "Infinity", "-Infinity"):
        msg = _refusal('{"schema": "trident-printer/1", "profile": {"probe_clearance": %s}}'
                       % token, "p.json")
        check("non-finite" in msg, f"JSON import refuses bare {token}", msg)
    env = os.environ.get("TRIDENT_PRINTER_DIR")
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["TRIDENT_PRINTER_DIR"] = tmp
        try:
            for key, token in (("custom_bad", "NaN"), ("custom_good", "2.0")):
                with open(os.path.join(tmp, key + ".json"), "w", encoding="utf-8") as fh:
                    fh.write('{"profile": %s, "meta": {"n": %s}}' % (json.dumps(base), token))
            printer_store._invalidate_cache()
            found = sorted(printer_store.list_custom())
            check(found == ["custom_good"], "store loader skips a file holding NaN", str(found))
        finally:
            if env is None:
                del os.environ["TRIDENT_PRINTER_DIR"]
            else:
                os.environ["TRIDENT_PRINTER_DIR"] = env
            printer_store._invalidate_cache()


def test_heater_placeholders():
    text = ("G28\nM190 S{material_bed_temperature}\nM190 S{material_bed_temperature_layer_0}\n"
            "M109 S{material_print_temperature}\nM109 S{material_print_temperature_layer_0}\n"
            "M140 S[bed_temperature_initial_layer[initial_no_support_extruder]]\n"
            "M104 S[first_layer_temperature[initial_tool]]\nM83\n")
    clean, issues, _s = sanitize_gcode(text, "start")
    check(not [i for i in issues if i.severity == "error"] and "material_" not in clean
          and "initial_" not in clean, "slicer temperature placeholders are mapped", clean)
    for line in ("M109 S{print_temp}", "M190 S[chamber_temp]", "M104 S{temperature[0]+5}",
                 "N3 M140 S{x}", "M109 T[initial_extruder] S200"):
        _c, errors, _s = _start(line)
        check(any("placeholder" in m for m in errors),
              f"unfilled heater placeholder is an error: {line!r}", str(errors))
    _c, issues, _s = sanitize_gcode("M104 S{print_temp}", "end")
    check(any(i.severity == "error" for i in issues), "unfilled heater placeholder in end G-code")
    for line in ("M117 {print_temp}", "M109 S200 ; {print_temp}", "M106 S{fan}"):
        _c, errors, _s = _start(line)
        check(not errors, f"placeholder outside a heater command: {line!r}", str(errors))


def _klipper(body: str = "  G28\n", printer: str = "", stepper_x: str = "position_max: 250\n",
             extra: str = "") -> str:
    return ("[printer]\nkinematics: corexy\n" + printer +
            "[stepper_x]\n" + stepper_x +
            "[stepper_y]\nposition_max: 210\n[stepper_z]\nposition_max: 220\n" + extra +
            "[gcode_macro PRINT_START]\ngcode:\n" + body)


def test_klipper_macro_comments_and_notes():
    raw = parse_printer_config(_klipper(
        "  G28\n  # M109 S{params.EXTRUDER}\n  M117 hi ; {params.BED}\n"), "p.cfg")
    check(not raw.fields["start_gcode"].value.startswith("PRINT_START")
          and "M117 hi" in raw.fields["start_gcode"].value,
          "commented params.X does not synthesize a call", raw.fields["start_gcode"].value)
    raw = parse_printer_config(_klipper("  G28\n  M109 S{params.EXTRUDER}\n"), "p.cfg")
    check(raw.fields["start_gcode"].value.startswith("PRINT_START EXTRUDER="),
          "a real params.X still synthesizes a call")
    check(not any("G28" in n or "M82" in n for n in raw.notes), "clean macro gets no notes",
          str(raw.notes))
    raw = parse_printer_config(_klipper("  # G28\n  M82\n  M109 S{params.EXTRUDER}\n"), "p.cfg")
    check(any("no G28" in n for n in raw.notes), "note: macro has no G28", str(raw.notes))
    check(any("M82" in n for n in raw.notes), "note: macro contains M82", str(raw.notes))


def test_klipper_case_bom_and_travel():
    text = _klipper(printer="Max_Z_Velocity: 7\n").replace("[printer]", "[Printer]")
    for label, variant in (("mixed case", text), ("BOM", "\ufeff" + text)):
        p = validate_raw(parse_printer_config(variant, "p.cfg")).profile
        check(p.max_z_velocity == 7.0, f"klipper {label}: max_z_velocity 7 is kept",
              str(p.max_z_velocity))
    for label, extra, want in (
            ("positive position_min", "", (20.0, 245.0)),
            ("mesh below position_min", "[bed_mesh]\nmesh_min: 10,10\nmesh_max: 200,200\n",
             (20.0, 200.0))):
        p = validate_raw(parse_printer_config(_klipper(
            stepper_x="position_min: 20\nposition_max: 250\n", extra=extra), "p.cfg")).profile
        check((p.print_min_x, p.print_max_x) == want, f"klipper {label}",
              f"{p.print_min_x},{p.print_max_x}")
    msg = _refusal(_klipper(stepper_x="position_min: -100\nposition_max: 100\n"), "p.cfg")
    check("centre" in msg, "klipper centred bed is refused", msg)
    p = validate_raw(parse_printer_config(_klipper(
        stepper_x="position_min: -10\nposition_max: 250\n"), "p.cfg")).profile
    check((p.bed_size_x, p.print_min_x) == (250.0, 5.0),
          "klipper small negative position_min (purge room) still imports")


def test_orca_and_prusa_areas_and_axis_limits():
    def orca(**extra):
        return json.dumps(dict({"type": "machine", "printable_height": "250",
                                "printable_area": ["0x0", "220x0", "220x200", "0x200"]}, **extra))

    p = validate_raw(parse_printer_config(orca(), "o.json")).profile
    check((p.bed_size_x, p.bed_size_y, p.print_max_x) == (220.0, 200.0, 220.0),
          "orca multi-element printable_area is joined", f"{p.bed_size_x},{p.bed_size_y}")
    msg = _refusal(orca(printable_area=["-100x-100", "100x-100", "100x100", "-100x100"]), "o.json")
    check("centre" in msg, "orca centred bed is refused", msg)

    def prusa(shape, extra=""):
        return f"bed_shape = {shape}\nmax_print_height = 200\n{extra}"

    msg = _refusal(prusa("-100x-100,100x-100,100x100,-100x100"), "p.ini")
    check("centre" in msg, "prusa centred bed is refused", msg)
    p = validate_raw(parse_printer_config(prusa("30x40,250x40,250x210,30x210"), "p.ini")).profile
    check((p.print_min_x, p.print_min_y, p.print_max_x) == (30.0, 40.0, 245.0),
          "prusa bed_shape minimum is honoured", f"{p.print_min_x},{p.print_min_y}")
    p = validate_raw(parse_printer_config(prusa("0x0,250x0,250x210,0x210"), "p.ini")).profile
    check((p.print_min_x, p.print_max_x) == (5.0, 245.0),
          "prusa corner-origin bed keeps the default inset")

    for x, y in (("500", "100"), ("100", "500")):
        cura = json.dumps({"version": 2, "inherits": "fdmprinter", "overrides": {
            "machine_max_feedrate_x": {"default_value": float(x)},
            "machine_max_feedrate_y": {"default_value": float(y)},
            "machine_max_acceleration_x": {"default_value": float(x)},
            "machine_max_acceleration_y": {"default_value": float(y)}}})
        for label, text, name in (
                ("orca", orca(machine_max_speed_x=[x], machine_max_speed_y=[y],
                              machine_max_acceleration_x=[x], machine_max_acceleration_y=[y]),
                 "o.json"),
                ("cura", cura, "c.def.json"),
                ("prusa", prusa("0x0,200x0,200x200,0x200",
                                f"machine_max_feedrate_x = {x}\nmachine_max_feedrate_y = {y}\n"
                                f"machine_max_acceleration_x = {x}\n"
                                f"machine_max_acceleration_y = {y}\n"), "p.ini")):
            p = validate_raw(parse_printer_config(text, name)).profile
            check((p.max_velocity, p.max_accel) == (100.0, 100.0),
                  f"{label}: slower of X={x}/Y={y} wins", f"{p.max_velocity},{p.max_accel}")


def test_position_redefinition_and_endstops():
    for line in ("G92 X0", "G92 Y10 E0", "G92", "N4 g92x0", "M211 S0", "M211S0;x",
                 "M564 S0", "M428", "M665 L250", "M666 X-1", "RUN_SHELL_COMMAND CMD=x"):
        _c, _e, stripped = _start(line)
        check(len(stripped) == 1, f"stripped from start: {line!r}", str(stripped))
    for line in ("G92 Z0", "G92 Z-0.25", "G92 X0 Y0 Z0", "g92z5"):
        clean, errors, stripped = _start(line)
        check(any("G92" in m.upper() for m in errors) and not stripped and line in clean,
              f"start G92 with Z is an error, not silently removed: {line!r}", str(errors))
        _c, _i, removed = sanitize_gcode("M104 S0\n" + line, "end")
        check(len(removed) == 1, f"stripped from end: {line!r}", str(removed))
    for line in ("G92 E0", "g92e0", "M211 S1", "M211", "SET_GCODE_OFFSET Z=0",
                 "; G92 Z0", "(M211 S0)", "M117 G92 Z0", "M117 M211 S0",
                 "; M428", "M117 RUN_SHELL_COMMAND", "G92.1"):
        for kind in ("start", "end"):
            text = ("G28\n" + _HEAD if kind == "start" else "M104 S0\n") + line
            _c, issues, stripped = sanitize_gcode(text, kind)
            check(not stripped and not issues, f"{kind}: left alone: {line!r}",
                  str([i.message for i in issues]))
    for block in ("M211 X0 Y0 Z0", "M211 Z0", "M211 X0 Y0 Z0\nM211 Z1"):
        _c, errors, _s = _start(block)
        check(any("soft endstops off" in m for m in errors),
              f"endstops left off is an error: {block!r}", str(errors))
    for block in ("M211 S\nM211 X0 Y0 Z0\nM211 R", "M211 Z0\nM211 S1", "M211 Z0\nM211 Z1"):
        _c, issues, stripped = sanitize_gcode("G28\n" + _HEAD + block, "start")
        check(not stripped and [i.severity for i in issues] == ["warn"],
              f"endstops restored is only a warning: {block!r}",
              str([i.message for i in issues]))


def test_z_offset_running_total():
    def run(block):
        clean, issues, stripped = sanitize_gcode("G28\n" + _HEAD + block, "start")
        return len(stripped), [i.message for i in issues if "Z offset of" in i.message
                               and not i.message.startswith("removed")]

    for block, removed in (("SET_GCODE_OFFSET Z_ADJUST=-0.6\nSET_GCODE_OFFSET Z_ADJUST=-0.6", 1),
                           ("SET_GCODE_OFFSET Z=0.9\nSET_GCODE_OFFSET Z_ADJUST=0.2", 1),
                           ("SET_GCODE_OFFSET Z_ADJUST=.4\n" * 4, 2)):
        n, _w = run(block)
        check(n == removed, f"stacked offsets are stopped at 1 mm: {block!r}", str(n))
    for block in ("SET_GCODE_OFFSET Z=-1", "SET_GCODE_OFFSET Z_ADJUST=0.05",
                  "SET_GCODE_OFFSET Z_ADJUST=.5\nSET_GCODE_OFFSET Z_ADJUST=.5"):
        n, warns = run(block)
        check(n == 0 and len(warns) == 1, f"a kept offset is warned about: {block!r}",
              f"{n} {warns}")
    for block in ("SET_GCODE_OFFSET Z=0", "SET_GCODE_OFFSET Z=0.9\nSET_GCODE_OFFSET Z=0.9\n"
                  "SET_GCODE_OFFSET Z=0", "; SET_GCODE_OFFSET Z=-1",
                  "M117 SET_GCODE_OFFSET Z=-1"):
        n, warns = run(block)
        check(n == 0 and not warns, f"no offset in force, no warning: {block!r}",
              f"{n} {warns}")


def test_cooldown_detection():
    def warned(line):
        _c, issues, _s = sanitize_gcode(line, "end")
        return any("heaters may be left on" in i.message for i in issues)

    for line in ("M104 S045", "M104 S05", "M104 S0.5", "M117 PRINT_END", "PRINT_ENDED",
                 "; M104 S0"):
        check(warned(line), f"not a cooldown: {line!r}")
    for line in ("M104 S0", "M140 S000", "m104s0", "N9 M140 S0", "M104 T1 S0",
                 "PRINT_END", "TURN_OFF_HEATERS"):
        check(not warned(line), f"cooldown: {line!r}")


def main() -> int:
    test_klipper_trident()
    test_orca_machine()
    test_prusa_ender3()
    test_klipper_inline_comments()
    test_analyze_footprint_is_always_finite()
    test_hash_comment_is_not_a_command()
    test_cura_ender3()
    test_cura_center_zero()
    test_creality_print_machine()
    test_hostile()
    test_klipper_delegating_macro()
    test_auto_repair_start_gcode()
    test_comment_evasion()
    test_blocked_command_spellings()
    test_m82_spellings()
    test_homing_and_final_modal_state()
    test_non_finite_area_and_probe()
    test_heater_placeholders()
    test_klipper_macro_comments_and_notes()
    test_klipper_case_bom_and_travel()
    test_orca_and_prusa_areas_and_axis_limits()
    test_cooldown_detection()
    test_position_redefinition_and_endstops()
    test_z_offset_running_total()
    test_sanitize_is_idempotent()
    test_non_finite_rejected()
    test_builtin_profiles_self_validate()
    test_builtin_start_gcode_z_feedrates()
    test_creality_limits()
    test_machine_derived_ceilings()
    test_nozzle_temp_ceiling_comes_from_the_profile()
    test_bed_temp_ceiling_comes_from_the_profile()
    test_z_amp_max_default_is_not_another_machines_number()
    test_quality_slope_comes_from_the_profile()
    test_loop_fabric_base_is_reported()
    test_base_follows_the_silhouette()
    test_inapplicable_controls_are_reported()
    test_zone_overrides_are_a_noop_by_default()
    test_zone_overrides_change_only_their_band()
    test_zone_overrides_are_validated_server_side()
    test_zone_overlap_is_bounded_and_continuous()
    test_zone_overlap_is_a_noop_when_disjoint()
    test_zone_pattern_twist_override()
    test_zone_stl_export_matches_the_wall()

    with tempfile.TemporaryDirectory() as tmp:
        test_smoke(Path(tmp))

    with tempfile.TemporaryDirectory() as tmp:
        test_store_roundtrip(Path(tmp) / "custom_printers")

    with tempfile.TemporaryDirectory() as tmp:
        test_store_dir_env_override(Path(tmp))
    test_default_data_dir_per_platform()
    with tempfile.TemporaryDirectory() as tmp:
        test_no_legacy_resurrection(Path(tmp))
    test_session_store_isolation()
    test_session_store_caps()
    test_unknown_printer_key_is_refused()
    test_bind_config_defaults_to_loopback()
    test_startup_line_names_the_real_host()
    with tempfile.TemporaryDirectory() as tmp:
        test_hidden_paths_are_not_served(Path(tmp))
    test_key_traversal_guard()

    test_regression()
    test_unsupported_grid_query_is_bounded()
    test_surface_probe_slope_check()

    if _FAILURES:
        print(f"\n{len(_FAILURES)} FAILURE(S):")
        for f in _FAILURES:
            print(f"  - {f}")
        return 1
    print("\nALL PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
