#!/usr/bin/env python3
"""Tests for serve.py's two request-boundary resource limits:

  * ``_read_json_body``'s JSON_BODY_MAX_BYTES ceiling, and
  * the per-session mesh cache (``_mesh_cache_put`` / ``_mesh_cache_get``).

Plain ``python tools/test_serve_limits.py``: prints PASS/FAIL per case, exits
non-zero on any failure. Mirrors test_serve_mesh_params.py's style.

Neither area had a single test before. Both are memory limits on a shared
512 MB box, which makes them safety limits for every OTHER visitor rather than
for the sender: an unbounded Content-Length read is an out-of-memory kill for
everyone mid-print-generation, and a global mesh cache of four meant the fifth
STL uploaded site-wide silently deleted the first user's upload.

The eviction tests below are written against counts and bucket membership, not
against wall-clock or memory, so they stay deterministic.
"""
from __future__ import annotations

import http.client
import os
import socket
import threading
import time
import io
import json
import math
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import serve
from trident_gcode.blobs import LoopSpec
from trident_gcode.gcode import GcodeWriter
from trident_gcode.generators.loop_fabric import build_loop_fabric
from trident_gcode.paths import circle
from trident_gcode.profile import PrinterProfile, PRINTER_PROFILES
from trident_gcode import printer_store

_FAILURES: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    if cond:
        print(f"PASS  {label}")
    else:
        print(f"FAIL  {label}  {detail}")
        _FAILURES.append(label)


# ---------------------------------------------------------------------------
# A minimal stand-in for the BaseHTTPRequestHandler surface _read_json_body
# touches: .headers, .rfile, ._send_json and .close_connection. Deliberately
# NOT a real socket -- this is a unit test of the boundary, and the end-to-end
# version runs against a live server separately.
# ---------------------------------------------------------------------------
class FakeHandler:
    def __init__(self, body: bytes, content_length=None):
        self.headers = {"Content-Length": str(
            len(body) if content_length is None else content_length)}
        # rfile holds `body`; a lying Content-Length is simulated by declaring
        # a different number in the header than the stream actually carries.
        self.rfile = io.BytesIO(body)
        self.sent = None
        self.status = None
        self.close_connection = False

    def _send_json(self, obj, status=200):
        self.sent = obj
        self.status = status


def _design_body(mask_rows=0):
    """A body shaped like what the viewer actually posts to /api/generate."""
    body = {
        "mode": "parametric",
        "shape": "circle",
        "radius": 40.0,
        "height": 120.0,
        "layer_height": 0.30,
        "amp_profile": [[0.0, 0.2], [0.5, 0.8], [1.0, 0.4]],
        "radius_profile": [[0.0, 1.0], [1.0, 0.9]],
        "zone_overrides": [
            {"z0": 10.0, "z1": 40.0, "pattern": "ribs", "pattern_amp": 1.0}
            for _ in range(4)
        ],
    }
    if mask_rows:
        body["point_mask"] = {
            "channel": "none",
            "image": [[0.12345678901234567] * mask_rows
                      for _ in range(mask_rows)],
        }
    return body


def test_json_body_accepts_a_real_design():
    raw = json.dumps(_design_body()).encode("utf-8")
    h = FakeHandler(raw)
    got = serve._read_json_body(h)
    check(isinstance(got, dict) and got["shape"] == "circle",
          "json body: an ordinary design body parses",
          f"status={h.status} sent={h.sent}")
    check(h.sent is None, "json body: a good body sends no error", h.sent)

    # The real worst case a client can legitimately send: the 64x64 Point Edit
    # mask image at full float precision, plus the FFD cage. The ceiling has
    # to clear this comfortably or the cap breaks a supported feature.
    body = _design_body(mask_rows=64)
    body["point_ffd"] = {
        "cage": [[[0.123456789, 0.987654321, 0.55555555] for _ in range(24)]
                 for _ in range(12)],
        "strength": 1.0,
    }
    raw = json.dumps(body).encode("utf-8")
    check(len(raw) < serve.JSON_BODY_MAX_BYTES,
          f"json body: the largest legitimate body ({len(raw)} bytes) fits "
          f"under the {serve.JSON_BODY_MAX_BYTES}-byte ceiling with room to "
          "spare",
          f"{len(raw)} vs {serve.JSON_BODY_MAX_BYTES}")
    h = FakeHandler(raw)
    got = serve._read_json_body(h)
    check(isinstance(got, dict) and h.sent is None,
          "json body: the max-feature design body is accepted",
          f"status={h.status} sent={h.sent}")


def test_json_body_rejects_oversized():
    over = serve.JSON_BODY_MAX_BYTES + 1
    # Honest header, genuinely oversized payload.
    raw = b'{"pad":"' + b"a" * over + b'"}'
    h = FakeHandler(raw)
    got = serve._read_json_body(h)
    check(got is None,
          "json body: an oversized body returns the None sentinel callers "
          "already check for", repr(got)[:80])
    check(h.status == 400, "json body: oversized -> 400", h.status)
    check(isinstance(h.sent, dict) and "error" in h.sent
          and isinstance(h.sent["error"], str),
          "json body: oversized sends the same {'error': str} shape as "
          "malformed JSON does", h.sent)
    check("too large" in (h.sent or {}).get("error", ""),
          "json body: the 400 says what was wrong", h.sent)
    # A moderate overage is drained so the connection is left consistent and
    # the 400 is actually readable by the client. Found the hard way against a
    # live server: refusing without draining resets the socket on Windows,
    # which discards the response body already written and leaves the browser
    # with a bare network error instead of the message.
    check(h.close_connection is False,
          "json body: a moderately oversized body is drained, so the "
          "connection stays usable and the 400 reaches the client",
          h.close_connection)
    check(h.rfile.tell() == len(raw),
          "json body: the declared body was consumed exactly", h.rfile.tell())


def test_lying_content_length_cannot_exhaust_memory():
    """A hostile client can claim any Content-Length it likes."""
    # 1. Absurd claim, tiny real body. Must be refused on the header alone,
    #    with no read attempted.
    h = FakeHandler(b"{}", content_length=8 * 1024 * 1024 * 1024)
    got = serve._read_json_body(h)
    check(got is None and h.status == 400,
          "lying length: an 8 GB Content-Length is refused", h.status)
    check(h.rfile.tell() == 0,
          "lying length: refused without reading a single byte -- an 8 GB "
          "read() is the out-of-memory kill this ceiling exists to stop",
          h.rfile.tell())
    check(h.close_connection is True,
          "lying length: an absurd claim is NOT drained (draining it is the "
          "resource the attacker wants spent); the connection is dropped",
          h.close_connection)
    check(serve.JSON_BODY_DRAIN_MAX_BYTES > serve.JSON_BODY_MAX_BYTES,
          "lying length: the drain limit leaves headroom above the ceiling, "
          "so an honest client that is merely a bit over still gets a "
          "readable error",
          f"{serve.JSON_BODY_DRAIN_MAX_BYTES} vs {serve.JSON_BODY_MAX_BYTES}")

    # The drain is chunked, not one read(length): a 7 MB overage must not be
    # pulled into memory whole just to be thrown away.
    src = __import__("inspect").getsource(serve._read_json_body)
    check("min(remaining, 65536)" in src,
          "lying length: the drain reads fixed-size chunks and discards them, "
          "so memory stays flat while draining", src)

    # 2. A negative Content-Length must not become a read(-1), which on a
    #    file-like object means "read everything".
    huge = b'{"pad":"' + b"a" * (serve.JSON_BODY_MAX_BYTES + 1) + b'"}'
    h = FakeHandler(huge, content_length=-1)
    got = serve._read_json_body(h)
    check(h.rfile.tell() == 0,
          "lying length: a negative Content-Length reads nothing, it does NOT "
          "become read(-1) == read-until-EOF", h.rfile.tell())
    check(got is None and h.status == 400,
          "lying length: a negative Content-Length is refused -- it used to "
          "read as {} and generate the default Trident vase", (got, h.status))

    # 3. Header under the cap, stream much longer (the classic desync probe).
    #    Only the declared bytes may be consumed.
    h = FakeHandler(huge, content_length=2)
    serve._read_json_body(h)
    check(h.rfile.tell() <= 2,
          "lying length: an understated Content-Length consumes only what it "
          "declared, never the rest of the stream", h.rfile.tell())

    # 4. The read call itself is capped independently of the header check --
    #    the guarantee must not rest on one `if`. Assert the source says so.
    import inspect
    src = inspect.getsource(serve._read_json_body)
    check("min(length, JSON_BODY_MAX_BYTES)" in src,
          "lying length: the read() argument is min()'d against the ceiling, "
          "so the bound survives even if the header check is edited away",
          src)


# ---------------------------------------------------------------------------
# Mesh cache. Triangles are stand-ins: _mesh_cache_put only stores and counts
# them, so a 1-triangle list exercises every path a 400k-triangle one does.
# ---------------------------------------------------------------------------
_TRI = [((0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0))]

SESSION_A = "aaaaaaaa1111"
SESSION_B = "bbbbbbbb2222"


def _reset_cache():
    with serve._mesh_cache_lock:
        serve._mesh_cache.clear()


def _ids_for(session):
    """Every mesh_id visible to `session`, in bucket order."""
    key = serve._mesh_session_key(session)
    with serve._mesh_cache_lock:
        return list(serve._mesh_cache.get(key, {}).keys())


def test_session_isolation():
    _reset_cache()
    serve._mesh_cache_put("b_keeper", _TRI, SESSION_B)

    # Session A uploads well past the OLD global cap of 4. Under the old flat
    # cache this evicted B's mesh outright; that was the bug.
    for i in range(12):
        serve._mesh_cache_put("a_%d" % i, _TRI, SESSION_A)

    check(serve._mesh_cache_get(SESSION_B, "b_keeper") is not None,
          "isolation: session A uploading 12 meshes does NOT evict session "
          "B's upload", _ids_for(SESSION_B))
    check(len(_ids_for(SESSION_A)) == serve.MESH_CACHE_MAX_PER_SESSION,
          "isolation: session A is capped at MESH_CACHE_MAX_PER_SESSION "
          "entries of its own", _ids_for(SESSION_A))
    check(serve._mesh_cache_get(SESSION_A, "a_0") is None
          and serve._mesh_cache_get(SESSION_A, "a_11") is not None,
          "isolation: a visitor's own 5th upload evicts their OWN oldest, LRU",
          _ids_for(SESSION_A))

    # And A cannot read B's mesh through its own session bucket lookup order.
    _reset_cache()
    serve._mesh_cache_put("private_to_b", _TRI, SESSION_B)
    check(serve._mesh_cache_get(SESSION_A, "private_to_b") is None,
          "isolation: session A does not see session B's session-scoped mesh",
          _ids_for(SESSION_A))


def test_lru_touch_protects_an_active_mesh():
    _reset_cache()
    for i in range(serve.MESH_CACHE_MAX_PER_SESSION):
        serve._mesh_cache_put("m_%d" % i, _TRI, SESSION_A)
    # Use the oldest, then upload one more: the used one must survive.
    serve._mesh_cache_get(SESSION_A, "m_0")
    serve._mesh_cache_put("m_new", _TRI, SESSION_A)
    check(serve._mesh_cache_get(SESSION_A, "m_0") is not None,
          "lru: looking a mesh up marks it recently used, so an active "
          "design's mesh is not the first thing evicted", _ids_for(SESSION_A))
    check(serve._mesh_cache_get(SESSION_A, "m_1") is None,
          "lru: the genuinely least-recently-used entry went instead",
          _ids_for(SESSION_A))


def test_global_ceiling_still_bounds_total():
    _reset_cache()
    # More sessions than the global ceiling can hold, each filling its
    # per-session quota.
    n_sessions = (serve.MESH_CACHE_MAX_TOTAL
                  // serve.MESH_CACHE_MAX_PER_SESSION) + 4
    for s in range(n_sessions):
        sid = "s%09d" % s
        for i in range(serve.MESH_CACHE_MAX_PER_SESSION):
            serve._mesh_cache_put("s%d_m%d" % (s, i), _TRI, sid)

    total, tris = serve._mesh_cache_total()
    check(total <= serve.MESH_CACHE_MAX_TOTAL,
          f"global: {n_sessions} sessions x "
          f"{serve.MESH_CACHE_MAX_PER_SESSION} uploads stays under the "
          f"global ceiling of {serve.MESH_CACHE_MAX_TOTAL} entries "
          "(a per-session cap alone would let N sessions multiply)",
          f"total={total}")
    check(tris <= serve.MESH_CACHE_MAX_TOTAL_TRIANGLES,
          "global: the triangle budget also holds", f"tris={tris}")

    # The triangle budget is the honest memory bound, and it must be able to
    # bite on its own -- a count ceiling bounds nothing when one upload can be
    # MESH_MAX_TRIANGLES and another 200 triangles.
    check(serve.MESH_CACHE_MAX_TOTAL_TRIANGLES >= serve.MESH_MAX_TRIANGLES,
          "global: the cache triangle budget is at least one max-size mesh, "
          "so a legal upload is never uncacheable on arrival",
          f"{serve.MESH_CACHE_MAX_TOTAL_TRIANGLES} vs "
          f"{serve.MESH_MAX_TRIANGLES}")

    _reset_cache()
    big = _TRI * (serve.MESH_CACHE_MAX_TOTAL_TRIANGLES // 2)
    serve._mesh_cache_put("big_a", big, SESSION_A)
    serve._mesh_cache_put("big_b", big, SESSION_B)
    _, tris = serve._mesh_cache_total()
    serve._mesh_cache_put("big_c", big, "cccccccc3333")
    total_after, tris_after = serve._mesh_cache_total()
    check(tris_after <= serve.MESH_CACHE_MAX_TOTAL_TRIANGLES,
          "global: a third half-budget mesh evicts on the TRIANGLE budget, "
          "well before the entry-count ceiling of "
          f"{serve.MESH_CACHE_MAX_TOTAL} is anywhere near",
          f"tris={tris_after} entries={total_after}")
    check(total_after < 3,
          "global: memory, not entry count, is what triggered that eviction",
          total_after)


def test_no_session_fallback_works():
    _reset_cache()
    # The local single-user CLI case and any older client: no header at all.
    check(serve._mesh_cache_put("local_mesh", _TRI, None) is True,
          "fallback: an upload with no session id is accepted")
    check(serve._mesh_cache_get(None, "local_mesh") is not None,
          "fallback: and is found again by a request with no session id")

    # A malformed session id is the same case, never an error and never
    # another session's bucket (mirrors printer_store.session_list).
    check(serve._mesh_cache_get("!!not-a-session!!", "local_mesh") is not None,
          "fallback: a malformed session id falls back rather than erroring")
    check(serve._mesh_session_key("short") == serve._MESH_NO_SESSION,
          "fallback: a too-short id is not a valid session",
          serve._mesh_session_key("short"))

    # A session-carrying client still finds a mesh it uploaded before it had
    # a session id -- otherwise the header arriving mid-visit would dead-end
    # the user on 're-upload the STL'.
    check(serve._mesh_cache_get(SESSION_A, "local_mesh") is not None,
          "fallback: a session request falls through to the shared bucket, so "
          "a pre-session upload is not orphaned")
    # ...but its own bucket wins, so the shared bucket can never shadow it.
    serve._mesh_cache_put("local_mesh", _TRI * 7, SESSION_A)
    entry = serve._mesh_cache_get(SESSION_A, "local_mesh")
    check(entry is not None and len(entry["tris"]) == 7,
          "fallback: the session's OWN entry wins over a same-id entry in the "
          "shared bucket -- the shared bucket cannot shadow it",
          None if entry is None else len(entry["tris"]))


def test_no_session_fallback_cannot_evict_a_session():
    """The fallback bucket must not be a weapon.

    If flooding it evicted session-scoped meshes, then simply omitting the
    session header would hand any visitor the exact cross-user eviction this
    whole change removes.
    """
    _reset_cache()
    serve._mesh_cache_put("victim", _TRI, SESSION_B)

    for i in range(200):
        serve._mesh_cache_put("flood_%d" % i, _TRI, None)

    check(serve._mesh_cache_get(SESSION_B, "victim") is not None,
          "fallback: 200 no-session uploads do not evict a session-scoped "
          "mesh", _ids_for(SESSION_B))
    check(len(_ids_for(None)) <= serve.MESH_CACHE_MAX_PER_SESSION,
          "fallback: the shared bucket is itself capped, so it cannot grow "
          "into the global budget either", len(_ids_for(None)))

    # Same story on the triangle budget, which is the axis that actually
    # costs memory: a huge no-session upload is refused rather than allowed
    # to push session meshes out.
    _reset_cache()
    big = _TRI * (serve.MESH_CACHE_MAX_TOTAL_TRIANGLES - 1)
    serve._mesh_cache_put("session_big", big, SESSION_B)
    ok = serve._mesh_cache_put("anon_big", big, None)
    check(ok is False,
          "fallback: an over-budget no-session upload is REFUSED, not granted "
          "at a session's expense", ok)
    check(serve._mesh_cache_get(SESSION_B, "session_big") is not None,
          "fallback: the session's mesh survived that attempt")
    check(serve._mesh_cache_get(None, "anon_big") is None,
          "fallback: and the refused upload is not left half-cached, so the "
          "client is never handed a mesh_id that is already gone")


def test_put_signature_stays_backwards_compatible():
    """Other test scripts call _mesh_cache_put(mesh_id, tris) positionally."""
    _reset_cache()
    serve._mesh_cache_put("two_arg", _TRI)
    check(serve._mesh_cache_get(None, "two_arg") is not None,
          "compat: the two-argument call still works and lands in the shared "
          "bucket (test_printer_import.py and test_report_extra_issues.py "
          "both use it)")


def test_lookup_sites_all_go_through_the_helper():
    """No call site may reach into _mesh_cache directly any more.

    A bare ``_mesh_cache.get(mesh_id)`` against the nested structure now
    returns a whole session bucket rather than an entry -- it would not raise,
    it would quietly hand a dict to code expecting {"tris": [...]}.
    """
    import inspect
    src = inspect.getsource(serve)
    helper_names = ("_mesh_cache_put", "_mesh_cache_get", "_mesh_cache_total",
                    "_mesh_cache_over_budget", "_mesh_cache_drop_lru_from")
    helper_src = "".join(inspect.getsource(getattr(serve, n))
                         for n in helper_names)
    outside = src.count("_mesh_cache.") - helper_src.count("_mesh_cache.")
    check(outside == 0,
          "contract: every _mesh_cache access outside the helpers goes "
          "through _mesh_cache_get/_mesh_cache_put",
          f"{outside} direct access(es) remain")

    # And every generate entry point must inject _session, or a session's own
    # upload is invisible to it.
    for name in ("_handle_generate_stream", "_handle_export_stl"):
        fn_src = inspect.getsource(getattr(serve.Handler, name))
        check('body["_session"] = _session_id(self)' in fn_src,
              f"contract: {name} injects the server-owned _session")


# ---------------------------------------------------------------------------
# Writer and loop-fabric limits, and the server notes about them.
# ---------------------------------------------------------------------------
def _fabric(profile=None, wipe=False, **kw):
    writer = GcodeWriter(profile=profile or PrinterProfile(),
                         wipe_enabled=wipe, wipe_distance=2.0)
    spec_kw = {k: kw.pop(k) for k in list(kw) if k in LoopSpec.__dataclass_fields__}
    spec = LoopSpec(**dict(dict(loops_per_turn=24, row_mm=0.65, up_mm=0.95), **spec_kw))
    report = build_loop_fabric(writer, shape=circle(25.0), height=8.0, spec=spec, **kw)
    return report, writer.text()


def test_loop_clamps_apply_without_a_probe():
    ender = PRINTER_PROFILES["creality_ender3"]          # no probe, z_amp_max 1.0
    r, _ = _fabric(ender, wave_amp=3.0, waves=4)
    check(r["wave_amp_effective"] * 2 + r["loop_mm_effective"] <= 1.0 + 0.01,
          "dip: the wave is held to z_amp_max on a probe-less printer", str(r))
    r, _ = _fabric(ender, stitch_mode="spike", up_mm=5.0, wave_amp=3.0, waves=4)
    check(r["loop_mm_effective"] - r["row_mm_effective"]
          + 2 * r["wave_amp_effective"] <= 1.0 + 0.02,
          "spike: stitch plus wave held to z_amp_max on a probe-less printer", str(r))
    r, _ = _fabric(ender)
    check(not r["z_amp_clamped"], "an in-range fabric is not clamped")


def test_resumed_fabric_starts_at_the_seam_angle():
    for theta in (0.0, math.pi / 2, math.pi):
        writer = GcodeWriter(profile=PrinterProfile())
        writer.header()
        writer.travel(117.5, 150.0, 11.0)
        build_loop_fabric(writer, circle(25.0), 4.0,
                          LoopSpec(loops_per_turn=24, row_mm=0.65, up_mm=0.95),
                          resume=True, base_z=10.0, seam_theta=theta,
                          fan_already_on=True)
        before = writer.text().split("; loop fabric (")[0]
        x, y = [float(v) for v in re.findall(r"^G1 X(\S+) Y(\S+) Z", before, re.M)[-1]]
        cx, cy = PrinterProfile().bed_center
        check(math.hypot(x - cx - 25 * math.cos(theta), y - cy - 25 * math.sin(theta)) < 1e-3,
              "resumed fabric travels to the seam angle %.2f" % theta, "%s %s" % (x, y))


def test_crown_retract_stays_in_place_with_wipe():
    _r, text = _fabric(wipe=True, stitch_mode="spike", tip_retract_mm=0.5)
    fabric = text.split("; loop fabric (")[1].split("; closing rim")[0]
    check("; wipe" not in fabric, "no wipe move at a stitch crown")
    check("; wipe" in text, "the ordinary end-of-print retract still wipes")


def test_volumetric_cap_includes_flow_multiplier():
    def feed(flow):
        w = GcodeWriter(profile=PrinterProfile(), max_volumetric_speed=5.0,
                        flow_multiplier=flow, print_speed=100.0)
        w.travel(50.0, 50.0, 0.3)
        w.extrude_to(60.0, 50.0, 0.3)
        return int(re.findall(r"E\S+ F(\d+)", w.text())[0])
    check(feed(1.5) <= feed(1.0) / 1.5 + 1, "flow 1.5 slows to stay under the melt limit",
          "%d vs %d" % (feed(1.5), feed(1.0)))
    check(feed(0.8) == feed(1.0), "flow below 1 never speeds a move up")


def test_end_lift_is_bounded():
    prof = PRINTER_PROFILES["bambu_a1"]
    def end(z):
        w = GcodeWriter(profile=prof)
        w.travel(100.0, 100.0, z)
        w.footer()
        return w.text().split("G91", 1)[1]
    near = re.search(r"G1 Z(\S+) F", end(prof.z_max - 3.0))[1]
    check(abs(float(near) - 3.0) < 1e-4, "end lift cut to the headroom under z_max", near)
    check(float(re.search(r"G1 Z(\S+) F", end(prof.z_max))[1]) == 0.0,
          "at z_max the lift is zero, never downward")
    check("G1 Z10 F" in end(50.0), "an ordinary print keeps the profile's end code")


def test_writer_findings_reach_the_report():
    w = GcodeWriter(profile=PrinterProfile())
    check(serve._writer_issues(w, {}) == [], "clean print: no writer findings")
    w.travel(50.0, 50.0, 0.3)
    w.extrude_to(60.0, 50.0, 0.3, layer_height_override=3.0, line_width_override=9.0)
    w.z_floor_events = 2
    found = serve._writer_issues(w, {})
    for needle in ("wall points were raised", "local layer height clamped",
                   "local line width clamped"):
        hit = [m for m in found if needle in m]
        check(bool(hit) and serve._classify_issue(hit[0], False)[0] == "warn",
              "writer finding reported as a warning: " + needle, str(found))


def test_server_notes_and_ffd_cap():
    base = dict(radius=30, height=6, amp_profile=[[0, 0.5], [1, 0.5]], base_layers=2)
    res = serve.generate_design(dict(base))
    check("wall points were raised" in res["report"],
          "floored design says so in the visible report")
    plain = serve.generate_design(dict(radius=30, height=6))
    check("wall points were raised" not in plain["report"], "plain design has no such note")

    loop = dict(radius=30, height=6, pattern="loops", loop_per_turn=24)
    res = serve.generate_design(dict(loop, loop_align="jitter"))
    check("jitter' is not implemented" in res["report"], "jitter is reported as ignored")
    res = serve.generate_design(dict(loop, loop_align="stagger"))
    check("jitter" not in res["report"], "no jitter note otherwise")

    cage = [[[1.0, 0.0, 3.0] for _ in range(4)] for _ in range(2)]
    body = {"point_ffd": {"cage": cage, "strength": 2.0}}
    ffd = serve._parse_point_edit_specs(body)[2]
    cell = ffd.cage[0][0]
    check(abs(cell[2] * ffd.strength - 0.95) < 1e-9 and cell[0] == 1.0,
          "parse time caps |dz*strength| at z_amp_max and leaves dx/dy", str(cell))
    check(serve._ffd_z_was_capped(body) and not serve._ffd_z_was_capped({}),
          "the cap is reported only when it bites")


def test_slope_check_uses_the_narrowest_shape_radius():
    check(serve._shape_min_factor(circle(30.0), 30.0, None, 0.0, 0.5) == 1.0,
          "a circle has no narrowing")
    d = dict(radius=30, height=6, z_waves=4, amp_profile=[[0, 0.0], [0.3, 0.9], [1, 0.9]])
    res = serve.generate_design(dict(d, shape="circle"))
    check(not any("Peak wave slope" in i for i in res["issues"]),
          "circle at this amplitude passes")
    res = serve.generate_design(dict(d, shape="star", star_depth=0.6))
    check(any("Peak wave slope" in i for i in res["issues"]),
          "deep star: the valley radius trips the slope check", str(res["issues"]))
# Unmeasurable bodies, meta, hosting limits, job slots, timeouts, cancel.
# ---------------------------------------------------------------------------
def _serve_on_a_port():
    class Quiet(serve.Handler):
        def log_message(self, *a):
            pass
    httpd = serve._Server(("127.0.0.1", 0), Quiet)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


def _raw(port, data, wait=30, half_close=True):
    s = socket.create_connection(("127.0.0.1", port), wait)
    s.sendall(data)
    if half_close:
        s.shutdown(socket.SHUT_WR)
    out = b""
    try:
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            out += chunk
    except OSError:
        pass
    s.close()
    return out


def _request(port, method, path, body=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    c.request(method, path, body, headers or {})
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, data


def _post(path, head, body=b""):
    return (b"POST " + path + b" HTTP/1.0\r\n" + head + b"\r\n" + body)


def test_unmeasurable_bodies_never_generate():
    calls = []
    saved = serve.generate_design
    serve.generate_design = lambda body: calls.append(body) or {"gcode": "x"}
    httpd = _serve_on_a_port()
    port = httpd.server_address[1]
    try:
        design = b'{"printer":"bambu_a1","radius":20}'
        chunked = b"%x\r\n%s\r\n0\r\n\r\n" % (len(design), design)
        cases = [
            ("unparseable", b"Content-Length: abc\r\n", design, b"400"),
            ("missing", b"", design, b"411"),
            ("negative", b"Content-Length: -5\r\n", design, b"400"),
            ("chunked", b"Transfer-Encoding: chunked\r\n", chunked, b"400"),
            ("empty", b"Content-Length: 0\r\n", b"", b"400"),
            ("truncated", b"Content-Length: 500\r\n", b"", b"400"),
        ]
        for path in (b"/api/generate", b"/api/generate_stream",
                     b"/api/export_stl"):
            for name, head, body, code in cases:
                out = _raw(port, _post(path, head, body))
                check(out.split(b" ")[1:2] == [code] and b'"error"' in out,
                      "body: %s length on %s -> %s with a readable error"
                      % (name, path.decode(), code.decode()), out[:120])
        check(not calls, "body: none of those reached the generator", calls)
        out = _raw(port, _post(b"/api/generate", b"Content-Length: 2\r\n",
                               b"{}"))
        check(b" 200 " in out and len(calls) == 1,
              "body: an explicit {} still works", out[:120])
        deep = b"[" * 100000
        out = _raw(port, _post(b"/api/generate",
                               b"Content-Length: %d\r\n" % len(deep), deep))
        check(out.split(b" ")[1:2] == [b"400"],
              "body: deeply nested JSON -> 400, not a dropped connection",
              out[:120])
        big = b'{"radius":1' + b"0" * 400 + b"}"
        out = _raw(port, _post(b"/api/generate",
                               b"Content-Length: %d\r\n" % len(big), big))
        check(out.split(b" ")[1:2] == [b"400"],
              "body: an integer beyond float range -> 400", out[:120])
        forged = b'{"_progress": 5}'
        out = _raw(port, _post(b"/api/generate",
                               b"Content-Length: %d\r\n" % len(forged), forged))
        check("_progress" not in calls[-1],
              "body: a client _progress is dropped", calls[-1])
        st, data = _request(port, "GET", "/api/orca_status")
        check(st == 200 and set(json.loads(data)) == {"available"},
              "orca_status does not publish the server's install path", data)
    finally:
        serve.generate_design = saved
        httpd.shutdown()
        httpd.server_close()


def test_log_lines_have_no_control_characters():
    h = serve.Handler.__new__(serve.Handler)
    h.client_address = ("127.0.0.1", 1)
    buf, saved = io.StringIO(), sys.stderr
    sys.stderr = buf
    try:
        h.log_message("%s", "GET /\x1b[31mFORGED\r\nfake line")
    finally:
        sys.stderr = saved
    out = buf.getvalue()
    check("\x1b" not in out and "\r" not in out and out.count("\n") == 1
          and "FORGED" in out, "log: control characters are escaped", repr(out))


def test_printer_meta_is_filtered():
    junk = {"warnings": 5, "junk": [[]] * 1000, "source_file": "x" * 5000,
            "source_format": {"a": 1}, "imported_at": "2026-01-01"}
    m = serve._clean_meta(junk)
    check(set(m) == {"source_format", "source_file", "imported_at",
                     "warnings"}, "meta: only the four known keys are kept", m)
    check(m["warnings"] == [] and m["source_format"] is None
          and len(m["source_file"]) == 200, "meta: type checked and capped", m)
    good = serve._clean_meta({"source_format": "klipper", "warnings": ["a"],
                              "source_file": "p.cfg", "imported_at": "t"})
    check(good == {"source_format": "klipper", "warnings": ["a"],
                   "source_file": "p.cfg", "imported_at": "t"},
          "meta: a normal block passes through unchanged", good)

    httpd = _serve_on_a_port()
    port = httpd.server_address[1]
    try:
        hdr = {"X-Trident-Session": "metametameta1"}
        profile = json.loads(_request(
            port, "GET", "/api/printer?key=trident")[1])["profile"]
        items = [{"key": "custom_m", "profile": profile, "meta": junk}]
        st, data = _request(port, "POST", "/api/printer/session",
                            json.dumps({"printers": items}), hdr)
        st2, data2 = _request(port, "GET", "/api/printers", headers=hdr)
        check(st == 200 and st2 == 200 and b"custom_m" in data2,
              "meta: bad warnings do not break later GET /api/printers",
              (st, data[:200], st2))
        kept = printer_store.session_list("metametameta1")["custom_m"]["meta"]
        check("junk" not in kept, "meta: session replay stores no junk", kept)
    finally:
        httpd.shutdown()
        httpd.server_close()
        printer_store._reset_sessions()


def test_uploader_evicts_their_own_meshes_first():
    _reset_cache()
    saved = serve.MESH_CACHE_MAX_TOTAL_TRIANGLES
    serve.MESH_CACHE_MAX_TOTAL_TRIANGLES = 1000
    try:
        serve._mesh_cache_put("v", _TRI * 100, SESSION_B)
        for i in range(3):
            serve._mesh_cache_put("a%d" % i, _TRI * 400, SESSION_A)
        check(serve._mesh_cache_get(SESSION_B, "v") is not None
              and _ids_for(SESSION_A) == ["a1", "a2"],
              "evict: the uploader's own oldest goes before anyone else's",
              _ids_for(SESSION_A))
        serve._mesh_cache_put("a3", _TRI * 950, SESSION_A)
        check(serve._mesh_cache_get(SESSION_B, "v") is None
              and _ids_for(SESSION_A) == ["a3"],
              "evict: others are still evicted once the uploader has nothing "
              "left to give up", _ids_for(SESSION_A))
    finally:
        serve.MESH_CACHE_MAX_TOTAL_TRIANGLES = saved
        _reset_cache()


def test_hosting_limits():
    saved = {k: os.environ.pop(k, None) for k in (
        "TRIDENT_MAX_MESH_TRIANGLES", "TRIDENT_MAX_MESH_CACHE_TRIANGLES")}
    try:
        check(serve._mesh_triangle_limit() == serve.MESH_MAX_TRIANGLES
              and serve._mesh_cache_triangle_limit()
              == serve.MESH_CACHE_MAX_TOTAL_TRIANGLES,
              "env: unset keeps the built-in limits")
        os.environ["TRIDENT_MAX_MESH_TRIANGLES"] = "999999999"
        check(serve._mesh_triangle_limit() == serve.MESH_MAX_TRIANGLES,
              "env: can never widen a built-in limit")
        os.environ["TRIDENT_MAX_MESH_TRIANGLES"] = "10"
        parsed = []
        real = serve.load_stl
        serve.load_stl = lambda path: parsed.append(path) or []
        httpd = _serve_on_a_port()
        try:
            port = httpd.server_address[1]
            over = b"\0" * 80 + (11).to_bytes(4, "little") + b"\0" * 550
            st, data = _request(port, "POST", "/api/upload_mesh", over)
            check(st == 400 and b"too many triangles" in data and not parsed,
                  "stl: an over-limit binary header is refused before parsing",
                  (st, data, parsed))
            ok = b"\0" * 80 + (10).to_bytes(4, "little") + b"\0" * 500
            _request(port, "POST", "/api/upload_mesh", ok)
            check(len(parsed) == 1, "stl: one at the limit is parsed", parsed)
        finally:
            serve.load_stl = real
            httpd.shutdown()
            httpd.server_close()
    finally:
        for k, v in saved.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v


def test_job_slots():
    check(serve._make_job_slots({}) is None, "slots: unset means unlimited")
    saved = (serve._JOB_SLOTS, serve.JOB_WAIT_S, serve.generate_design,
             serve.generate_export_stl)
    serve._JOB_SLOTS = serve._make_job_slots(
        {"TRIDENT_MAX_CONCURRENT_JOBS": "1"})
    serve.JOB_WAIT_S = 0.1
    calls = []
    serve.generate_design = lambda body: calls.append(1) or {"gcode": "x"}
    serve.generate_export_stl = lambda body: (b"x", "x.stl")
    httpd = _serve_on_a_port()
    port = httpd.server_address[1]
    try:
        paths = ("/api/generate", "/api/generate_stream", "/api/export_stl")
        serve._JOB_SLOTS.acquire()
        try:
            for path in paths:
                st, data = _request(port, "POST", path, "{}")
                check(st == 503 and b"busy" in data,
                      "slots: full -> 503 with a message on " + path,
                      (st, data))
            check(not calls, "slots: a refused job does no work", calls)
        finally:
            serve._JOB_SLOTS.release()

        def boom(body):
            raise RuntimeError("boom")
        serve.generate_design = boom
        serve.generate_export_stl = boom
        for path in paths * 2:
            st, data = _request(port, "POST", path, "{}")
            check(st != 503, "slots: released after an exception on " + path,
                  (st, data))
    finally:
        (serve._JOB_SLOTS, serve.JOB_WAIT_S, serve.generate_design,
         serve.generate_export_stl) = saved
        httpd.shutdown()
        httpd.server_close()


def test_read_timeout_does_not_cut_off_slow_work():
    saved = (serve.Handler.timeout, serve.generate_design)
    check(saved[0] == serve.REQUEST_READ_TIMEOUT_S == 30.0,
          "timeout: request reads time out", saved[0])

    def slow(body):
        time.sleep(1.5)
        return {"gcode": "y" * 4_000_000}
    serve.Handler.timeout = 0.5
    serve.generate_design = slow
    httpd = _serve_on_a_port()
    port = httpd.server_address[1]
    try:
        t0 = time.time()
        out = _raw(port, _post(b"/api/generate", b"Content-Length: 500\r\n",
                               b'{"a"'), wait=10, half_close=False)
        check(time.time() - t0 < 5 and b" 200 " not in out,
              "timeout: a stalled body is dropped", out[:80])
        for path in ("/api/generate", "/api/generate_stream"):
            s = socket.create_connection(("127.0.0.1", port), 30)
            s.sendall(b"POST " + path.encode()
                      + b" HTTP/1.0\r\nContent-Length: 2\r\n\r\n{}")
            time.sleep(3.0)         # a reader slower than the read timeout
            got = 0
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    break
                got += len(chunk)
            s.close()
            check(got > 4_000_000,
                  "timeout: slow generation and a slow reader still get the "
                  "whole file on " + path, got)
    finally:
        serve.Handler.timeout, serve.generate_design = saved
        httpd.shutdown()
        httpd.server_close()


def test_disconnect_cancels_generation():
    saved = (serve.generate_design, serve._JOB_SLOTS)
    serve._JOB_SLOTS = serve._make_job_slots(
        {"TRIDENT_MAX_CONCURRENT_JOBS": "1"})
    state = {"moves": 0, "finished": False, "result": False}

    class Writer:
        def __init__(self):
            self._lines = []

        def _move(self):
            self._lines.append("G1")

    def fake(body):
        w = Writer()
        body["_progress"]["writer"] = w
        body["_progress"]["total"] = 2000
        body["_progress"]["stage"] = "toolpath"
        try:
            for _ in range(1500):
                time.sleep(0.01)
                try:
                    w._move()
                except Exception:
                    pass            # must not be able to swallow the cancel
                state["moves"] += 1
            state["result"] = True
            return {"gcode": "full"}
        finally:
            state["finished"] = True
    serve.generate_design = fake
    httpd = _serve_on_a_port()
    port = httpd.server_address[1]
    try:
        s = socket.create_connection(("127.0.0.1", port), 30)
        s.sendall(b"POST /api/generate_stream HTTP/1.0\r\n"
                  b"Content-Length: 2\r\n\r\n{}")
        while b"progress" not in s.recv(4096):
            pass
        s.close()
        deadline = time.time() + 10
        while not state["finished"] and time.time() < deadline:
            time.sleep(0.05)
        check(state["finished"] and not state["result"]
              and state["moves"] < 1500,
              "cancel: a disconnected stream stops generating and yields no "
              "result", state)
        got = serve._JOB_SLOTS.acquire(timeout=5)
        check(got, "cancel: the slot is released")
        if got:
            serve._JOB_SLOTS.release()
    finally:
        serve.generate_design, serve._JOB_SLOTS = saved
        httpd.shutdown()
        httpd.server_close()


def test_cancel_stops_the_real_writer():
    progress = serve._Progress()
    writer = serve.GcodeWriter(profile=serve.TRIDENT, line_width=0.45,
                               layer_height=0.3, print_speed=40,
                               first_layer_speed=18)
    progress["writer"] = writer
    writer.travel(100, 100, 1)
    progress.cancel()
    for name, call in (
            ("travel", lambda: writer.travel(101, 100, 1)),
            ("extrude", lambda: writer.extrude_to(102, 100, 1)),
            ("progress publish",
             lambda: progress.__setitem__("analyzed", 1))):
        try:
            call()
            check(False, "cancel: %s raises after cancel" % name)
        except serve._JobCancelled:
            check(True, "cancel: %s raises after cancel" % name)


def test_printer_key_rejects_a_trailing_newline():
    # The key goes into a Content-Disposition header; "$" would allow "\n".
    check(bool(printer_store._KEY_RE.match("custom_x")), "key: a normal key is accepted")
    for bad in ("custom_x\n", "custom_x\r\n", "custom_x\nX-Evil: 1"):
        check(not printer_store._KEY_RE.match(bad), "key: %r is refused" % bad)


def main() -> int:
    test_printer_key_rejects_a_trailing_newline()
    test_loop_clamps_apply_without_a_probe()
    test_resumed_fabric_starts_at_the_seam_angle()
    test_crown_retract_stays_in_place_with_wipe()
    test_volumetric_cap_includes_flow_multiplier()
    test_end_lift_is_bounded()
    test_writer_findings_reach_the_report()
    test_server_notes_and_ffd_cap()
    test_slope_check_uses_the_narrowest_shape_radius()
    test_json_body_accepts_a_real_design()
    test_json_body_rejects_oversized()
    test_lying_content_length_cannot_exhaust_memory()
    test_session_isolation()
    test_lru_touch_protects_an_active_mesh()
    test_global_ceiling_still_bounds_total()
    test_no_session_fallback_works()
    test_no_session_fallback_cannot_evict_a_session()
    test_put_signature_stays_backwards_compatible()
    test_lookup_sites_all_go_through_the_helper()
    test_unmeasurable_bodies_never_generate()
    test_log_lines_have_no_control_characters()
    test_printer_meta_is_filtered()
    test_uploader_evicts_their_own_meshes_first()
    test_hosting_limits()
    test_job_slots()
    test_read_timeout_does_not_cut_off_slow_work()
    test_disconnect_cancels_generation()
    test_cancel_stops_the_real_writer()
    _reset_cache()

    if _FAILURES:
        print(f"\n{len(_FAILURES)} FAILURE(S):")
        for f in _FAILURES:
            print(f"  - {f}")
        return 1
    print("\nALL PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
