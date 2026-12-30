# Test plan

This is not an index of test files -- README's "Tests" section already lists
every `tools/test_*.py` script and what it covers. This document exists
because that index kept passing (1,500+ checks, all green) while real bugs
shipped to the public site anyway. It answers a different question: **what
does passing the suite NOT tell you, and what do you have to check by hand
because nothing automated will?**

Update this file whenever a bug reaches production (or a live-tested build)
that the existing suite did not catch. The "Incident log" at the bottom is
the point of the whole document -- if it stops growing, either bugs have
stopped slipping through, or nobody is writing them down. Assume the latter
and check.

## What each layer actually proves

| Layer | Proves | Does NOT prove |
|---|---|---|
| `tools/test_*.py` (unit) | One function, one module, with the Orca subprocess mocked away | That two features behave correctly *combined*, or that the server and viewer agree on anything |
| `tools/check_regression.py` | Output is byte-identical to a known-good reference | That the reference was ever correct, or that a *new* code path (nothing to regress against yet) works at all |
| `tools/test_phase_integration.py` | A real server, driven over real HTTP, with several features combined in one request | Anything about the browser UI -- it never touches `viewer/*.js` |
| `tools/test_ui_engine.py` | Random and single-control requests to a real server: limits, heat, plastic, collisions, warnings and statistics hold in the file itself, by a parser that shares nothing with the app | That the page sends the right request, or that a design looks or prints well |
| `tools/test_website.py` | A real Chrome with an empty profile, driven by mouse and keyboard against a real server: the downloaded file matches the typed values, by formulas and a parser that share nothing with the app | Drag handles on the 3D model, loop fabric geometry, touch, browsers other than Chrome, anything about the deployed copy |
| `tools/test_ui_view.py` | Handles, menus, dialogs and playback of the 3D view with real input; undo returns the exact design; screen = design = request after every step, also in a random walk | Loop fabric geometry, browsers other than Chrome, real touch screens |
| `tools/test_ui_panel.py` | The settings panel under real CDP input, each action undone and redone, with the mouse crossing other things in between | That the G-code is right (see `test_website.py`), or that the settings print well |
| `viewer/dev_smoke.html?selftest=1` | Viewer logic in a real browser: panel visibility rules, draft-preview math, severity/jump wiring | Nothing about the deployed server's behavior, real GPUs, touch input or other browsers |
| Manual pass on `http://localhost:8777` | The local server and the local viewer agree, right now, on your machine | Nothing about what is actually deployed |
| Manual pass on the live site (trident.mmucybertron.com) | What a real visitor actually gets, on the actual deployed build, with a cold browser profile | Nothing you didn't think to click -- this layer only catches what you go looking for |

The gap between "1,500 checks pass" and "the live site works" lives entirely
in the last two rows. Both bugs in the incident log's most recent entries
were invisible to every layer above the live-site pass.

## Failure patterns this project keeps having

Naming a recurring shape makes it recognizable the next time, rather than
each instance looking like a one-off. Five keep coming back:

1. **A control looks global but is silently scoped.** A checkbox, a mode
   radio, a field on the main panel -- it reads as "this affects the whole
   design," but one mode/combination quietly narrows what it does, with no
   signal anywhere that it happened. (Zone overrides ignored under loop
   fabric; radius-speed comp ignored for a mesh; the Height field doing
   nothing in Texture mode.) The fix is never just "make it work everywhere"
   -- often it structurally can't (a mesh-derived contour has no nominal
   radius to scale speed against). The fix is **telling the user**, in the
   report AND in the panel before they ever click Generate.

2. **State lives in N places; teardown clears fewer than N.** A mesh upload
   is a client `meshState` object, an IndexedDB record, a 3D object on the
   bed, and a server-side per-session cache entry. A "clear" or "reset"
   action that only touches the place it was first written against looks
   complete in review -- nothing forces a diff to check the others. When you
   add a second place a piece of state lives, immediately go find every
   place that already "clears" the first place and check whether it still
   clears all of them.

3. **A warning is computed but never reaches the user.** `issues_extra` used
   to be folded into the JSON `issues` array (so a check counting entries in
   `result["issues"]` would go green) but never into the human-readable
   `report_text` the viewer actually displays. Any test that asserts against
   the structured array without ALSO asserting the same string is a substring
   of the rendered report can pass while the feature is invisible to a real
   user. `test_report_extra_issues.py` exists specifically to keep both
   checked together.

4. **A test outlives the assumption it was written against.** Six
   `test_mesh_hybrid.py` cases pinned exact geometry from before a seam-angle
   rotation was added; the tests were never wrong about what the *old* code
   did, they just never got re-derived against what the *new* code does, and
   nothing forced that re-check. When behavior underneath a passing test
   changes on purpose, re-derive the test's expected values from the new
   code path explicitly -- don't just leave the old assertion green by
   coincidence or update it without checking why it needed updating.

5. **A control is gated on the wrong condition.** Two mutually exclusive
   modes both make some OTHER control dead (mesh-as-planar-base and
   mesh-as-texture both make the parametric hybrid-base fields meaningless,
   for different reasons), but the gate that hides/disables the dead control
   only checks ONE of the two conditions -- usually because it was written
   for the first mode that needed it, and the second mode's version of the
   same bug was never re-derived, just assumed covered. Grep for every place
   a sibling condition is checked (`meshBaseActive` in one place,
   `meshLoaded` in another) whenever you add a new "this makes that field
   dead" rule, rather than trusting the first one you find.

## Before shipping: scenario checklist

Sweeping `tools/test_*.py` is necessary and is already documented in
CLAUDE.md. It is not sufficient for anything that touches session/UI state
or a mode with special-cased behavior. For those, walk the actual scenario
by hand -- locally at minimum, on the live site before telling the user a
fix is confirmed.

**Any change touching mesh upload, mesh state, or session restore:**
- [ ] Upload a mesh, reload the page (no other action) -- it must restore.
- [ ] Upload a mesh, immediately (sub-50ms) trigger whatever reset/clear
      action exists, before any async restore/upload could have finished --
      the mesh must NOT reappear. This is the race that hid the
      "Start new design" bug: waiting a comfortable few seconds before
      testing made it look fixed when it wasn't.
- [ ] After a reset/clear, check EVERY place the mesh could still be
      referenced: in-memory state, IndexedDB, the visible 3D bed, the panel
      text (filename/height/triangle count), and the next Generate request
      body (it must not send a stale `mesh_id`).
- [ ] Two browsers/sessions uploading different meshes must not evict or
      cross-contaminate each other.

**Any change to a mode with scoped/special-cased behavior (mesh texture,
loop fabric, hybrid planar base, zone overrides, point edits):**
- [ ] For every field that mode ignores or treats differently, confirm there
      is a signal BOTH before Generate (a dimmed row, a hint, a disabled
      control) AND after Generate (a report line, not just a JSON field
      nobody reads).
- [ ] Switch INTO and OUT OF the mode with a value already sitting in the
      now-irrelevant field, and confirm the signal appears/disappears
      correctly rather than needing a page reload to catch up.
- [ ] Generate once in the mode and check the actual numeric result (height,
      footprint, whatever the field claimed to control) against what the
      field's value would predict -- don't just check that *a* file came
      back.

**Any change to warnings/issues:**
- [ ] The new message must appear as a substring of `report_text`, not just
      the structured `issues`/`issues_detail` arrays -- write the assertion
      against the rendered report the way `test_report_extra_issues.py` does.
- [ ] Check `_ISSUE_RULES` classifies it (severity + jump target) rather than
      falling back silently -- `test_issue_severity.py`'s
      `test_every_control_id_in_the_rules_exists_in_the_ui` will catch a
      dangling control id, but only if the rule was added at all.
- [ ] Add the "teeth" case: a request where the message must NOT fire (e.g.
      the field already matches, or the mode wasn't active), so the check
      can't pass by matching everything.

**Any change spanning the server AND the viewer (most features do):**
- [ ] Extend `test_phase_integration.py` rather than trusting two green
      unit-test files to imply the combination works -- this repo has
      shipped "both units pass, the combination is broken" at least three
      times (see incident log).
- [ ] Run `dev_smoke.html?selftest=1`. It clears `localStorage` for each group
      and restores yours afterwards, so a failure is worth believing. Use
      `&group=name` to repeat one group. A SKIP is not a pass.

**Before telling the user a live-site fix is confirmed:**
- [ ] Fetch the deployed `viewer/designer.js` (or relevant file) and grep for
      a string unique to your fix, to prove the deploy actually shipped
      before testing against it -- "Render - Application loading" tabs and
      CDN/edge caches make it easy to test stale code and believe it passed.
- [ ] Reproduce the ORIGINAL failure on the live site first if you can (not
      just the fix) -- confirming a fix without ever having reproduced the
      break leaves open the possibility you tested the wrong thing.
- [ ] Race-test timing-sensitive fixes at the actual speed a fast user
      would trigger them (see the mesh-state checklist above), not a
      comfortable multi-second gap.
- [ ] Clear `localStorage` and the `trident-mesh` IndexedDB database before
      trusting a manual live-site read, the same way you would for
      `dev_smoke.html`. Leftover state from your OWN earlier testing on the
      same browser profile produced a confusing false negative in this
      session: a fix that was actually deployed and correct looked broken
      because a stale mesh from a prior test was mid-restore in the
      background and re-asserted its own `mesh_base_mode` moments after a
      fresh action appeared to work.

## Incident log

Each row is a real bug this project shipped (or nearly shipped) that the
suite at the time did not catch, what pattern above it matches, and what now
guards against it. Newest first.

| Symptom | Pattern | Now guarded by |
|---|---|---|
| Escape while sliding a zone band far up left another band; opening a height chip and clicking away moved the zone by its rounding | A revert sent through the clamps of a live edit; a rounded display read back as input | `test_ui_view.py` `zones` |
| Zone and Point Edit boxes kept `900` or nothing while the design held the limited value, or the design held a value the server then cut, so draft and print differed | Limits applied at one of three places (box, design, server) | `test_ui_view.py` `zonedlg`, `points` |
| Scale or Layer height of an STL changed after Generate: the G-code was not marked outdated; after a reload the STL came back at scale 1; Layer height was offered in Print as base, where nothing reads it | Two settings that live outside `design` miss what `persistDesign()` does for the others | `test_ui_view.py` `stl` |
| Live readout showed a height up to 1 mm off the nozzle's; arrow keys skipped layers after a scrub | Share of moves used as share of height; nearest instead of next | `test_ui_view.py` `viewer` |
| Ctrl+Z did nothing after ticking a box or choosing from a list | A guard for text fields that caught every form control | `test_ui_view.py` `stl` |
| Stitch spacing 0 after choosing a loop style printed a plain wall without a base; a reload raised a fine loop row to the machine's most; `0,3` typed as a layer height became 3 and then 0.6 | Two settings each deferring to the other; a fixed limit in the HTML; the browser dropping a character | `test_ui_panel.py` `loops`, `numbers` |
| After +, the - on a curve was dead; a press meant to select a point moved it; removing one took two undos; Ctrl+Z did nothing after a slider, tick or list | Checks called functions or sent single made-up events; no test moved a real mouse from one thing to the next | `test_ui_panel.py` `curves`, `choices`, `walk` |
| An STL wall with twist and waves drove the nozzle into the turn below (1.1 mm on the Trident, 5 mm on a Bambu), without a warning | `floor_z()` compares the same point index, which twist has moved elsewhere on the bed | `paths.settle_wall()` looks the plastic up by place and lowers waves the wall cannot carry, with a warning; `test_ui_engine.py` `sideways` |
| A strong free-form Point Edit, lean, cage or turning pattern on a waved wall put the nozzle 0.2 to 1.2 mm into the turn below, although the report said points were raised to prevent it | The same: points moved sideways were compared with their old neighbours | The same; `test_ui_engine.py` `sideways` |
| `generate.py` wrote files for a NaN twist, a negative line width or a zero radius | Non-finite numbers pass every comparison | `test_ui_engine.py` `cli` |
| With a brim and a solid base, the first 10 mm or so of brim was laid in the air and the nozzle then cut about 0.2 mm through it | A rule meant for climbing applied to descending; the brim was printed after the base beside it | The brim prints first; `test_ui_engine.py` `brim`, `test_website.py` `gcode` |
| Loop fabric over a low cuff printed stitches 0.02 to 0.15 mm above the plate | A depth limited by the stitch only, not by what is under it | `test_ui_engine.py` `stitches` |
| Waved loop rows drove the nozzle up to 3 mm into the row below on printers with much Z clearance | A look that was harmless only because the first machine's limit was small | Rows follow each other's wave; `test_ui_engine.py` `stitches` |
| The last loop stitch of every row climbed through the row's first one, 0.9 to 1.1 mm under its strand on a Bambu; waved spike rows on the Trident went 0.3 to 0.6 mm into the row below | A crossing that is harmless between fresh neighbours meets hard plastic where a turn closes | `test_ui_engine.py` `seams`, `stitches` |
| Point Edit with a lift left a step of up to 0.19 mm on every turn of an STL wall | Closed rings were edited as if they were a rising spiral | `test_ui_engine.py` `seams` |
| A radius of 1e5 mm or more used up the memory and got a 500 | A check that grows with the size ran before the size check | `test_ui_engine.py` `errors` |
| Test servers that were stopped left 1.4 GB of G-code in the temp folder | Killed before their own cleanup | `web_harness.Server` has its own temp folder |
| The solid base of a star got 21% to 331% too much plastic with no warning | Loop spacing measured against the mean radius only | `test_base_fill.py`, `test_website.py` |
| An imported printer without end G-code lifted Z at 10 mm/s whatever its own limit; an `END_PRINT` macro was dropped without a note | A machine speed as a constant; two accepted names on one side, one on the other | `test_base_fill.py`, `test_website.py` `printers` |
| Without WebGL the designer was a black area, and the generated file could not be downloaded | The download button was revealed only by the 3D viewer | `test_website.py` `nowebgl` |
| A DANGER result still ended in the G-code viewer, about half a second later, hiding its warning (the older fix below was incomplete) | The test pinned the decision, not what was on screen; `load()` switched mode by itself | `load(..., {stay})`; dev_smoke `issues` waits for the G-code to finish loading |
| A zone texture on a smooth wall printed 12 waves where the draft showed 10 | Settings sent only when the wall had a texture itself; server defaults filled the gap | dev_smoke `draft` compares the draft with server G-code |
| The hammered texture cut 1.6 times deeper than its depth, in print and draft alike | Both sides agreed on the same wrong formula | `test_profile_spiral_zones.py` bounds every texture; dev_smoke `draft` |
| A preset printed differently depending on what was loaded before it | Only the keys a preset lists were reset | dev_smoke `presets` applies every preset after three others |
| G-code for any bed other than 235 mm was drawn off-centre | A machine size as a module constant | dev_smoke `printers` (A1 mini) |
| "Insert G28" was never offered for a printer without homing | UI matched the wording of a server message | dev_smoke `import` |
| Measure had Delta Y's sign wrong and could not pick a line end before a travel; zone rings trailed the pointer; Escape in a cage drag left an empty undo step | Never tested on known geometry or with a real drag | dev_smoke `measure`, `zones`, `cage` |
| The draft lacked the generator's height floor and loop clamp, and walked STL and hybrid walls by angle instead of ring index, so it showed shapes that would not print | Two implementations of one rule, with nothing comparing them | Mirrored in `preview_math.js`; dev_smoke floor, clamp and hybrid cases |
| After loading a file, Undo or a new design, the UI said PLA while the G-code heated for ABS or TPU | One state kept in several places; the label was not refreshed | `applyDesignToUI()` refreshes the filament control; dev_smoke V1 |
| A design naming a custom filament missing from this browser was silently printed as PLA | A missing value replaced by a default nobody saw | Notice, and Generate refuses; dev_smoke V1 |
| A cleared or replaced STL was still sent and printed if an upload was in flight | `meshState` written before the cancellation check | Callers adopt the upload only after the epoch check; dev_smoke V2 |
| A malformed design file stopped the app from starting, even after a reload | Unvalidated data merged and then saved | `sanitizeDesign()` on file load and on resume; dev_smoke V6 |
| A loaded file's numbers were cut to the previous printer's limits | Order of operations | Printer and caps applied before numbers are checked; dev_smoke V9 |
| The draft treated 0 as "unset" and drew edits the server ignores | #1 silently scoped control | `preview_math.js` uses the server's defaults and scopes; dev_smoke V10 |
| On a hybrid base, zones, twist, cage, lean and texture landed at the wrong height (a 36-42 mm zone printed at 48-51 mm), and waves dipped into the base | #1 whole-object settings applied to the wall alone | Wall compared with the no-base design at equal Z; `test_hybrid.py`, `test_mesh_hybrid.py` |
| The first move of a hybrid print could replay Orca's Z=0 travel and drive the nozzle at the bed | A replayed file trusted as if this app had written it | Safe lift first, first extruding height used; `test_hybrid.py`, `test_mesh_hybrid.py` |
| Waves, Z twist or point edits could put a turn inside the turn below it, or inside the solid base (0.38 to 3.9 mm) | Only machine limits were checked, never the nozzle against plastic already printed | `paths.floor_z()` after all modulation, counted in the report; emitted-text tests |
| The loop-fabric wave limit applied only to printers with a probe (3.96 mm on a K1) | #1 a limit that looks global but is scoped | Clamp applies to every printer; `test_serve_limits.py` |
| XY twist turned the other way, and texture faded out, on hybrid and STL walls. A test had locked in the wrong sign | Expected value derived by hand from the code under test | Lobe angle and texture depth compared against `spiral_path`; `test_profile_spiral_zones.py` |
| Blocked start G-code got through when spelled differently (`G092`, `N5 M82`, glued parameters) | Text matched instead of commands | `gcode_command.canonical_command()` shared by validator and analyzer; `test_printer_import.py`, `hostile.cfg` |
| A request with an unreadable or missing body length, or `printer: ""`, returned 200 and a default Trident file | A missing value became another machine's design | `_read_json_body` 400/411, `_get_profile`; `test_serve_limits.py`, `test_serve_input_validation.py` |
| Zone twist 500 wound a wall into long chords of mid-air extrusion, justified by a "no clamp" comment | Server looser than the UI | +/-6 and +/-3 clamps; `test_twist_is_clamped` |
| The server handed out its own source and docs as static files | Document root was the repo checkout | Allowlist; `test_static_allowlist.py` |
| A page load during generates got connection refused for its scripts | Default listen backlog of 5 | `request_queue_size`; `t_burst_during_generates` |
| The viewer showed "Max Z-rate 5.0 mm/s !" on a live Ender 3 print: a Z-clamped feedrate of 1841.6 mm/min was written as F1842 (5.005 mm/s). Two regression references had carried the same defect on the Trident (25.004 mm/s) all along, and 4-decimal coordinate rounding could push a clamped move to 25.011 even with F rounded down | Every check compared the writer's own full-precision floats, never the numbers actually written into the file -- the only numbers the firmware ever sees | `_clamp_to_emitted_z()` re-clamps on written coordinates, `_feedrate_word()` rounds F down; `test_emitted_feedrate_never_exceeds_z_limit` recomputes the Z-rate from the emitted TEXT on an Ender 3 and a Trident design that drive Z to its ceiling |
| After the custom-filament fix shipped, a real pre-existing custom ("PETG-R3D", saved before `base` was recorded) was sent as `filament=pla` -- PLA's flow ratio and volumetric ceiling on PETG. Every test used a freshly saved custom, which always has a `base` | Tests only exercised data the new code itself wrote; migration of data written by the OLD code was never tried. Found only on a live profile with real saved data | `customFilamentBase()` infers the material from the custom's name/key (PLA only when nothing matches); dev_smoke injects base-less legacy entries |
| A raw request with `print_speed` <= 0 generated ~40k moves at `F0`/negative F and the analyzer reported `issues == []`; `layer_height`/`line_width` <= 0 or tiny hung or 500'd the server; `radius`/`height` <= 0 generated a file. The server clamped none of `layer_height`, `print_speed`, `line_width`, `z_waves`, `pattern_waves`, `base_layers`, `brim` although the UI did | Server clamps looser than UI clamps (CLAUDE.md), plus a guard that could be defeated: nothing ever looked at F itself | `_num()` boundary helper in serve.py; `GcodeWriter._move` rejects F <= 0; analyzer flags an explicit F <= 0 as DANGER (never the unset initial F); `test_serve_input_validation.py` |
| Saving a custom filament in the filament modal and generating failed with "Filament 'custom_x' not found" -- the row had been deliberately hidden ("no backend exists for it"), then re-exposed without one; the dev_smoke assertion guarding it had gone stale and was simply failing | #4 test outlived its assumption -- a failing assertion was read as noise instead of as the feature being broken | Custom filaments resolve to their base material plus explicit overrides client-side (never a `custom_*` key on the wire); dev_smoke asserts the request body |
| The filament modal displayed PLA 205 C / ABS 245 C / TPU 220/45 C as defaults while the server printed 210 / 255 / 230/50 | Two copies of one table with nothing tying them together | Client table re-synced to `orca.py`'s BASIC_FILAMENTS, comment says both must change together |
| The G-code viewer ignored G90/G91 and G92, so every Bambu/Creality file this app generates previewed its end lift as a plunge to Z=10 through the part | Viewer parser not mirroring analyze.py | parseGcode mirrors analyze.py's G90/G91/G92/M82 handling; dev_smoke feeds it the real end sequence and an M82 + G92 E0 file |
| A loaded `.trident` file (or resumed session) with `layer_height: 0` reached the preview math unclamped (`turns = height / 0`) | #2 applied to validation: select fields were repaired on load, numeric fields never were | `repairNumericFields()` next to every `repairSelectBackedFields()` call |
| At 390 px wide the top-bar actions (undo/redo/load/history) were pushed off-screen and could not be scrolled to; the Point Edit modal overflowed | Nothing measured layout below tablet width | Flex shrink/ellipsis on the title; Point Edit modal stacks under 560 px |
| A manual upload of a NEW mesh could still be silently overwritten moments later by an OLDER mesh finishing its restore-from-IndexedDB in the background -- `meshEpoch` was bumped by `clearMeshEverywhere()` but not by `uploadSTL()`, so only the clear-vs-restore race was closed, not the upload-vs-restore one. Found live, testing the fix below on a dirty browser profile that made a correct fix look broken. | #2 incomplete teardown/guard, narrower instance -- the epoch mechanism existed but wasn't applied everywhere an in-flight restore could still land | `meshEpoch++` added to `uploadSTL()` too |
| A hybrid planar base (`hybrid_base_height`) typed in while the mesh was used to Texture the whole model produced no base and no explanation ("the planar base is missing") -- the field looked live because its hide condition only checked the OTHER mesh usage (planar-base mode) | #5 gated on the wrong condition, found immediately after "fixing" the sibling #1 bug above -- same root cause, different field | `refreshShapeRows()`'s hide condition widened from `meshBaseActive` to `meshLoaded`; matching `buildGenerateBody()` send-guard; server NOTE + `_ISSUE_RULES` entry as defense in depth; `test_mesh_texture_hybrid_base_height_ignored_scope_reaches_report_text` + its teeth twin |
| "Texture the whole model" printed only the mesh's own height with the Height field showing a different number and no explanation -- looked like "just a small base" | #1 silently scoped control | Server NOTE comparing requested vs. actual height (`generate_mesh_texture_design`); `#row-height` dims + hint the instant Texture mode is picked; `test_mesh_texture_height_ignored_scope_reaches_report_text` + its teeth twin |
| "Start new design" reset every design field but left the previous mesh in memory, in IndexedDB, and on the 3D bed; a fast click could even race the page-load mesh restore and put it back after the reset | #2 incomplete teardown | Single `clearMeshEverywhere()` used by both "Clear mesh" and "Start new design"; `meshEpoch` counter guards the restore-vs-clear race; dev_smoke assertions on `__clearMeshEverywhere` |
| A DANGER-severity result (e.g. probe collision risk) still auto-switched the user to the G-code viewer, navigating away from the one warning row that mattered | New pattern: navigation logic decided from a source the render path didn't use | `__shouldSwitchToViewer` extracted and exposed so the actual branch is pinned, not just `__worstSeverity`'s ranking |
| "Show setting" on curve-editor warnings (e.g. amplitude) did nothing -- `#amp-curve` was never in the UI's own control-search index | New pattern: two features (search index, jump-to-control) silently assumed the same coverage without a shared source of truth | `window.__revealControl` given a fallback path for non-indexed controls |
| A wave-slope warning's "Show setting" jumped to the mesh-blend field -- two different messages shared the substring "exceeds this printer's printable" | New pattern: substring-matching classification is only as good as its ordering | More specific discriminators moved ahead of the shared phrase in `_ISSUE_RULES`; `test_shared_phrase_messages_point_at_their_own_control` |
| Mesh restored into `dev_smoke.html`'s own test iframe on every load, silently changing which rows the suite's baseline expected to be visible | Test-infra pollution: a real feature interacting badly with the harness's own assumptions | `if(window.top === window.self)` guard before the restore call |
| Seam blend applied after the envelope/cage instead of before, and a `blendHeight<=0` gate skipped the mesh ring entirely at a hard seam | Not caught by any test -- found by manual review, not automated | Coverage added to `test_mesh_hybrid.py` after the fact |
| Draft preview showed yellow dots instead of the real texture whenever a mesh was loaded, even when the mesh was unrelated to the loop-fabric feature that broke | #1 silently scoped control, inverted -- a check disqualified too broadly, not too narrowly | `loopFabricActive()` narrowed to check `mesh_base_mode` specifically |
| Six `test_mesh_hybrid.py` cases failed at HEAD -- pinned geometry from before a seam-angle rotation (commit `d2300c8`) was added | #4 test outlived its assumption | Reference geometry re-derived by tracing the real `seam_k` through `_nearest_ring_index` |
| Scope/advisory warnings (`issues_extra`) reached the JSON `issues` array but never the rendered `report_text` the viewer actually shows -- "the planar base doesn't make it into the slicing" was really this | #3 warning computed, never shown | `_append_extra_issues`; `test_report_extra_issues.py` asserts against `report_text`, not just `issues` |
