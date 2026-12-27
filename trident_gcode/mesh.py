"""Minimal, dependency-free STL loading and horizontal slicing.

Just enough geometry to drive continuous "vase-style" prints from a mesh: load
an STL (binary or ASCII), then at any height extract the **outer contour** of the
cross-section as a closed polygon. No numpy / trimesh / shapely required — handy
on fresh Python installs where those wheels may not exist yet.

Limitations (matching the continuous single-wall use case):
- We keep only the largest closed loop per slice (the outer silhouette), so
  interior holes/islands are ignored — exactly what vase-style wrapping wants.
- The mesh should be reasonably watertight; small gaps are tolerated by the
  endpoint-stitching epsilon.
"""
from __future__ import annotations

import math
import struct
from collections import defaultdict

Vec3 = tuple[float, float, float]
Vec2 = tuple[float, float]
Triangle = tuple[Vec3, Vec3, Vec3]


# ------------------------------------------------------------------ loading --
def load_stl(path: str) -> list[Triangle]:
    with open(path, "rb") as fh:
        data = fh.read()
    if len(data) < 84:
        raise ValueError("file too small to be an STL")

    # Trust the binary layout if the size matches exactly: 80B header + uint32
    # count + 50B per triangle. This is the only reliable binary/ASCII test.
    count = struct.unpack_from("<I", data, 80)[0]
    if len(data) == 84 + count * 50:
        return _load_binary(data, count)

    # A leading "solid" marks ASCII -- but some binary headers say it too.
    head = data[:1024].lstrip(b"\xef\xbb\xbf \t\r\n")
    if head[:5].lower() == b"solid" and b"\0" not in data:
        return _load_ascii(data.decode("utf-8", "replace"))

    # Binary with trailing bytes is accepted; binary that is short is not.
    if len(data) >= 84 + count * 50 and count:
        return _load_binary(data, count)
    raise ValueError(
        "STL is truncated or malformed: not ASCII, and its header declares %d "
        "triangles (%d bytes) but the file is %d bytes"
        % (count, 84 + count * 50, len(data)))


def _nonfinite_error(index: int) -> ValueError:
    """The one message both loaders raise, so the rule reads the same either way.

    NaN/Infinity must be rejected here and never clamped: every comparison
    against NaN is False, so a NaN vertex survives min()/max() clamping, slides
    through :func:`mesh_bounds` (which reports sane-looking bounds because
    ``min(inf, nan)`` is ``inf``), and only surfaces as NaN coordinates in a
    G-code move. ``float("1e999")`` is ``inf``, and a crafted binary STL can
    carry either bit pattern directly, so both loaders check.
    """
    return ValueError(
        "STL triangle %d has a non-finite vertex coordinate (NaN or Infinity) -- "
        "non-finite values defeat every bounds check downstream, so the mesh is "
        "rejected rather than clamped" % index)


def _load_binary(data: bytes, count: int) -> list[Triangle]:
    isfinite = math.isfinite
    tris: list[Triangle] = []
    off = 84
    for i in range(count):
        # 12 little-endian floats: normal(3) + v0(3) + v1(3) + v2(3), then 2B attr
        vals = struct.unpack_from("<12f", data, off)
        # Vertex coordinates only -- the normal is never used by this module, so
        # a junk normal is not a reason to reject an otherwise-printable mesh.
        # all(map(...)) keeps the per-triangle cost to one C-level loop over a
        # 9-float slice; this runs up to 500k times per upload.
        coords = vals[3:]
        if not all(map(isfinite, coords)):
            raise _nonfinite_error(i)
        v0 = (coords[0], coords[1], coords[2])
        v1 = (coords[3], coords[4], coords[5])
        v2 = (coords[6], coords[7], coords[8])
        tris.append((v0, v1, v2))
        off += 50
    return tris


def _load_ascii(text: str) -> list[Triangle]:
    """Parse ASCII STL, rejecting (never skipping) anything unreadable: one
    dropped vertex shifts every triangle after it."""
    isfinite = math.isfinite
    tris: list[Triangle] = []
    facet: list[Vec3] = []
    ended = False
    tokens: list[str] = []
    for line in text.splitlines():
        words = line.split()
        first = words[0].lower().lstrip("\ufeff") if words else ""
        if first == "endsolid":
            ended = True
        elif first != "solid":      # the solid's name is free text
            if words:
                ended = False
            tokens.extend(words)

    i, n = 0, len(tokens)
    while i < n:
        word = tokens[i].lower()
        if word == "vertex":
            try:
                v = (float(tokens[i + 1]), float(tokens[i + 2]),
                     float(tokens[i + 3]))
            except (ValueError, IndexError):
                raise ValueError(
                    "ASCII STL triangle %d has an unreadable or missing vertex "
                    "coordinate" % len(tris)) from None
            # float() accepts "nan"/"inf"/"1e999", so check the value itself.
            if not (isfinite(v[0]) and isfinite(v[1]) and isfinite(v[2])):
                raise _nonfinite_error(len(tris))
            facet.append(v)
            i += 4
            continue
        if word == "endfacet":
            if len(facet) != 3:
                raise ValueError(
                    "ASCII STL triangle %d has %d vertices, not 3"
                    % (len(tris), len(facet)))
            tris.append((facet[0], facet[1], facet[2]))
            facet = []
        i += 1
    if facet or not ended or not tris:
        raise ValueError(
            "ASCII STL is truncated or malformed (%d complete triangles, no "
            "clean 'endsolid' after them)" % len(tris))
    return tris


# ------------------------------------------------------------------ bounds ---
def mesh_bounds(tris: list[Triangle]) -> tuple[Vec3, Vec3]:
    # These min()/max() folds cannot detect a NaN vertex -- min(inf, nan) is
    # inf, so a poisoned mesh reports perfectly sane bounds. That is why the
    # rejection lives in the loaders (see _nonfinite_error), not here: by the
    # time triangles reach this function they are already known finite.
    lo = [math.inf, math.inf, math.inf]
    hi = [-math.inf, -math.inf, -math.inf]
    for tri in tris:
        for v in tri:
            for k in range(3):
                lo[k] = min(lo[k], v[k])
                hi[k] = max(hi[k], v[k])
    return (tuple(lo), tuple(hi))  # type: ignore[return-value]


# ------------------------------------------------------------------ slicing --
def _edge_cross(p0: Vec3, p1: Vec3, h: float) -> Vec2:
    t = (h - p0[2]) / (p1[2] - p0[2])
    return (p0[0] + t * (p1[0] - p0[0]), p0[1] + t * (p1[1] - p0[1]))


def slice_segments(tris: list[Triangle], h: float) -> list[tuple[Vec2, Vec2]]:
    """All intersection segments of the mesh with the plane z=h."""
    segs: list[tuple[Vec2, Vec2]] = []
    for a, b, c in tris:
        hits: list[Vec2] = []
        for p0, p1 in ((a, b), (b, c), (c, a)):
            below0 = p0[2] < h
            below1 = p1[2] < h
            if below0 != below1:                 # edge straddles the plane
                hits.append(_edge_cross(p0, p1, h))
        if len(hits) == 2:
            segs.append((hits[0], hits[1]))
    return segs


def _polygon_area(loop: list[Vec2]) -> float:
    a = 0.0
    n = len(loop)
    for i in range(n):
        x0, y0 = loop[i]
        x1, y1 = loop[(i + 1) % n]
        a += x0 * y1 - x1 * y0
    return a / 2.0


# Largest gap (mm) still treated as the same point when closing a contour. A
# wider break means part of the outline is missing from the mesh.
_CLOSE_GAP = 0.05


def stitch_chains(
    segs: list[tuple[Vec2, Vec2]], eps: float = 1e-4,
) -> tuple[list[list[Vec2]], list[list[Vec2]]]:
    """Connect intersection segments end-to-end. Returns (closed, open)."""
    def key(p: Vec2) -> tuple[int, int]:
        return (round(p[0] / eps), round(p[1] / eps))

    def cell(p: Vec2) -> tuple[int, int]:
        return (math.floor(p[0] / _CLOSE_GAP), math.floor(p[1] / _CLOSE_GAP))

    def gap(a: Vec2, b: Vec2) -> float:
        return math.hypot(a[0] - b[0], a[1] - b[1])

    endmap: dict[tuple[int, int], list[int]] = defaultdict(list)
    for i, (p, q) in enumerate(segs):
        endmap[key(p)].append(i)
        endmap[key(q)].append(i)

    used = [False] * len(segs)
    near: dict[tuple[int, int], list[int]] = {}   # built only if a chain breaks

    def step(cur: Vec2) -> Vec2 | None:
        """Consume an unused segment continuing from *cur*; return its far end."""
        k = key(cur)
        for j in endmap.get(k, ()):
            if not used[j]:
                used[j] = True
                a, b = segs[j]
                return b if key(a) == k else a
        if not near:
            for j, (a, b) in enumerate(segs):
                near.setdefault(cell(a), []).append(j)
                near.setdefault(cell(b), []).append(j)
        cx, cy = cell(cur)
        best = None
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for j in near.get((cx + dx, cy + dy), ()):
                    if used[j]:
                        continue
                    a, b = segs[j]
                    for here, there in ((a, b), (b, a)):
                        d = gap(cur, here)
                        if d <= _CLOSE_GAP and (best is None or d < best[0]):
                            best = (d, j, there)
        if best is None:
            return None
        used[best[1]] = True
        return best[2]

    closed_loops: list[list[Vec2]] = []
    open_chains: list[list[Vec2]] = []
    for start in range(len(segs)):
        if used[start]:
            continue
        used[start] = True
        p, q = segs[start]
        loop = [p, q]
        start_key = key(p)
        closed = False
        while True:
            nxt = step(loop[-1])
            if nxt is None:
                break
            loop.append(nxt)
            if key(nxt) == start_key:
                closed = True
                break
        if not closed:
            # Extend from the other end too, so one break in the outline does
            # not leave the part before the start segment behind.
            front: list[Vec2] = []
            while True:
                nxt = step(front[-1] if front else p)
                if nxt is None:
                    break
                front.append(nxt)
            loop = front[::-1] + loop
            closed = len(loop) > 2 and gap(loop[0], loop[-1]) <= _CLOSE_GAP
        if not closed:
            open_chains.append(loop)
        elif len(loop) >= 4:
            closed_loops.append(loop)
    return closed_loops, open_chains


def stitch_loops(segs: list[tuple[Vec2, Vec2]], eps: float = 1e-4) -> list[list[Vec2]]:
    """Connect intersection segments end-to-end into closed loops."""
    return stitch_chains(segs, eps)[0]


def significant_open_chains(closed: list, opened: list,
                            area_eps: float = 0.01) -> list:
    """Open chains big enough to be a broken outline, not a stray sliver."""
    big = max((abs(_polygon_area(c)) for c in closed + opened), default=0.0)
    return [c for c in opened
            if big > 0.0 and abs(_polygon_area(c)) >= area_eps * big]


def slice_outer_loop(tris: list[Triangle], h: float) -> list[Vec2] | None:
    """Return the largest closed contour at height ``h``, wound counter-clockwise."""
    segs = slice_segments(tris, h)
    if not segs:
        return None
    loops, opened = stitch_chains(segs)
    if not loops:
        return None
    # A broken chain at least as big as the best closed loop means the outline
    # itself is missing: returning a hole or an island in its place would be
    # printing a different shape.
    biggest = max(abs(_polygon_area(lp)) for lp in loops)
    if any(abs(_polygon_area(c)) >= biggest for c in opened):
        return None
    outer = max(loops, key=lambda lp: abs(_polygon_area(lp)))
    if _polygon_area(outer) < 0:        # enforce CCW winding
        outer = outer[::-1]
    return outer


# --------------------------------------------------------------- resampling --
def resample_closed(loop: list[Vec2], n: int) -> list[Vec2]:
    """Resample a closed polygon to exactly ``n`` points, equally spaced by arc length."""
    # Cumulative perimeter length.
    pts = loop
    m = len(pts)
    seg_len = []
    total = 0.0
    for i in range(m):
        x0, y0 = pts[i]
        x1, y1 = pts[(i + 1) % m]
        d = math.hypot(x1 - x0, y1 - y0)
        seg_len.append(d)
        total += d
    if total == 0.0:
        return [pts[0]] * n

    out: list[Vec2] = []
    step = total / n
    target = 0.0
    i = 0
    acc = 0.0
    for _ in range(n):
        while acc + seg_len[i] < target and i < m - 1:
            acc += seg_len[i]
            i += 1
        # interpolate within segment i
        x0, y0 = pts[i]
        x1, y1 = pts[(i + 1) % m]
        local = (target - acc) / seg_len[i] if seg_len[i] > 0 else 0.0
        out.append((x0 + local * (x1 - x0), y0 + local * (y1 - y0)))
        target += step
    return out


def align_start(loop: list[Vec2], ref: Vec2) -> list[Vec2]:
    """Rotate the point list so it begins at the point nearest ``ref``.

    Keeps the spiral seam from wandering between successive layers.
    """
    best = 0
    best_d = math.inf
    for i, (x, y) in enumerate(loop):
        d = (x - ref[0]) ** 2 + (y - ref[1]) ** 2
        if d < best_d:
            best_d = d
            best = i
    return loop[best:] + loop[:best]


# ----------------------------------------------------- compatibility check ---
def _point_in_polygon(pt: Vec2, poly: list[Vec2]) -> bool:
    """Ray-casting containment test. Points exactly on an edge are undefined."""
    x, y = pt
    inside = False
    n = len(poly)
    for i in range(n):
        x0, y0 = poly[i]
        x1, y1 = poly[(i + 1) % n]
        if (y0 > y) != (y1 > y):
            xint = x0 + (y - y0) * (x1 - x0) / (y1 - y0)
            if x < xint:
                inside = not inside
    return inside


def _is_star_convex(loop: list[Vec2], center: Vec2 | None = None) -> bool:
    """True if ``loop`` is star-convex about ``center`` (default: its centroid).

    A star-convex outline traversed in order sweeps its angle about the centre
    monotonically. Any backtrack means some ray from the centre crosses the
    outline more than once, which is exactly what breaks the ``radius(theta)``
    sampling the base/brim fill relies on.

    Star-convexity is a property of the loop *and* the point the rays come from,
    not of the loop alone: the same outline can be star-convex about its
    centroid and not about its bounding-box midpoint. ``center`` defaults to the
    vertex-average centroid (the historical behaviour, which
    :func:`analyze_vase_compatibility` relies on), but any caller whose
    downstream sampling emanates from a different point must pass that point --
    otherwise it gets an answer about a ray origin it never uses.

    Winding-agnostic: raw stitched contours come out in either direction, so we
    take the sweep direction from the total and require every step to agree with
    it rather than assuming counter-clockwise.
    """
    n = len(loop)
    if n < 3:
        return False
    if center is None:
        cx = sum(p[0] for p in loop) / n
        cy = sum(p[1] for p in loop) / n
    else:
        cx, cy = center
    deltas = []
    for i in range(n):
        x0, y0 = loop[i][0] - cx, loop[i][1] - cy
        x1, y1 = loop[(i + 1) % n][0] - cx, loop[(i + 1) % n][1] - cy
        if (x0 == 0.0 and y0 == 0.0) or (x1 == 0.0 and y1 == 0.0):
            return False                           # centroid sits on the outline
        d = math.atan2(y1, x1) - math.atan2(y0, x0)
        deltas.append(math.atan2(math.sin(d), math.cos(d)))   # wrap to [-pi, pi]
    total = sum(deltas)
    if abs(abs(total) - 2.0 * math.pi) > 1e-3:
        return False              # centroid is outside, or the loop self-wraps
    sign = 1.0 if total >= 0.0 else -1.0
    return all(sign * d >= -1e-6 for d in deltas)  # tolerance beats float noise


def _slice_many(tris: list[Triangle], heights: list[float]) -> list[list[tuple[Vec2, Vec2]]]:
    """Slice at every height in ``heights`` in a single pass over the mesh.

    Calling :func:`slice_segments` once per height is O(triangles x heights),
    which is far too slow at our 500k-triangle ceiling. Each triangle only spans
    a contiguous run of sample planes, so we walk the mesh once and push each
    triangle's segment straight into the buckets it actually crosses. Assumes
    ``heights`` is sorted and evenly spaced.
    """
    k = len(heights)
    out: list[list[tuple[Vec2, Vec2]]] = [[] for _ in range(k)]
    if k == 0:
        return out
    h0 = heights[0]
    step = (heights[-1] - h0) / (k - 1) if k > 1 else 0.0

    for a, b, c in tris:
        zmin = a[2] if a[2] < b[2] else b[2]
        if c[2] < zmin:
            zmin = c[2]
        zmax = a[2] if a[2] > b[2] else b[2]
        if c[2] > zmax:
            zmax = c[2]
        if step > 0.0:
            i0 = int(math.ceil((zmin - h0) / step))
            i1 = int(math.floor((zmax - h0) / step))
            if i0 < 0:
                i0 = 0
            if i1 > k - 1:
                i1 = k - 1
        else:
            i0, i1 = 0, k - 1
        for i in range(i0, i1 + 1):
            h = heights[i]
            hits: list[Vec2] = []
            for p0, p1 in ((a, b), (b, c), (c, a)):
                if (p0[2] < h) != (p1[2] < h):
                    hits.append(_edge_cross(p0, p1, h))
            if len(hits) == 2:
                out[i].append((hits[0], hits[1]))
    return out


def analyze_vase_compatibility(
    tris: list[Triangle],
    *,
    samples: int = 24,
    area_eps: float = 0.01,
) -> dict:
    """Report what single-outer-contour slicing would silently discard.

    :func:`slice_outer_loop` keeps only the largest closed loop per layer, so
    interior holes and separate islands vanish without any warning and the print
    quietly becomes a different shape than the uploaded model. This samples the
    mesh at evenly spaced heights and classifies every extra contour it finds, so
    callers can say so up front instead of after a failed print.

    Holes and islands are reported separately because they fail differently:
    a hole gets paved over (the wall simply wraps the outside), whereas an island
    disappears from the print entirely.
    """
    (_minx, _miny, minz), (_maxx, _maxy, maxz) = mesh_bounds(tris)
    height = maxz - minz
    if height <= 0:
        raise ValueError("mesh has no height to slice")

    n = max(2, int(samples))
    # Inset the first/last samples so we never land exactly on the flat top or
    # bottom face, where the slice plane is coincident with the geometry.
    lo = minz + height * 0.02
    hi = maxz - height * 0.02
    heights = [lo + (hi - lo) * i / (n - 1) for i in range(n)]

    buckets = _slice_many(tris, heights)

    empty = 0
    hole_layers = 0
    island_layers = 0
    open_layers = 0
    max_contours = 1
    worst_h = heights[0]
    worst_discard = 0.0
    base_loop: list[Vec2] | None = None

    for h, segs in zip(heights, buckets):
        if not segs:
            empty += 1
            continue
        loops, opened = stitch_chains(segs)
        if significant_open_chains(loops, opened, area_eps):
            open_layers += 1
            continue
        if not loops:
            empty += 1
            continue
        areas = [abs(_polygon_area(lp)) for lp in loops]
        big = max(areas)
        if big <= 0.0:
            empty += 1
            continue
        # Drop numerical slivers so tessellation noise isn't reported as a hole.
        keep = [(lp, ar) for lp, ar in zip(loops, areas) if ar >= area_eps * big]
        outer = max(keep, key=lambda pair: pair[1])[0]
        if base_loop is None:
            base_loop = outer

        if len(keep) > max_contours:
            max_contours = len(keep)
            worst_h = h

        has_hole = False
        has_island = False
        island_area = 0.0
        for lp, ar in keep:
            if lp is outer:
                continue
            if _point_in_polygon(lp[0], outer):
                has_hole = True
            else:
                has_island = True
                island_area += ar
        if has_hole:
            hole_layers += 1
        if has_island:
            island_layers += 1
            frac = island_area / (island_area + big)
            if frac > worst_discard:
                worst_discard = frac

    star_convex = _is_star_convex(base_loop) if base_loop else False
    compatible = (hole_layers == 0 and island_layers == 0 and open_layers == 0)

    notes: list[str] = []
    if open_layers:
        notes.append(
            "%d of %d sampled layers have an outline that does not close - the "
            "mesh has a gap or missing triangle. Repair it before printing."
            % (open_layers, n))
    if island_layers:
        notes.append(
            "%d of %d sampled layers contain separate islands - only the largest "
            "contour is printed, so those parts will be missing entirely."
            % (island_layers, n))
    if hole_layers:
        notes.append(
            "%d of %d sampled layers contain interior holes - the wall wraps the "
            "outer silhouette only, so holes will be paved over."
            % (hole_layers, n))
    if not star_convex and (base_loop or not open_layers):
        notes.append(
            "The bottom contour is not star-convex (some rays from its centre "
            "cross the outline twice). The wall follows the true outline, but the "
            "solid base and brim fill may be distorted.")
    if empty:
        notes.append(
            "%d of %d sampled heights produced no cross-section - the mesh may not "
            "be watertight or Z-up." % (empty, n))

    # A hollow/shelled model shows an inner+outer contour at every sampled
    # layer (hole_layers > 0), so max_contours == 1 with zero holes means the
    # upload is a solid, filled volume - our single bead can only trace its
    # outline, so the print comes out hollow no matter what the source was.
    solid_cross_section = (hole_layers == 0 and max_contours == 1)

    return {
        "compatible": compatible,
        "samples": n,
        "max_contours": max_contours,
        "hole_layers": hole_layers,
        "island_layers": island_layers,
        "empty_layers": empty,
        "open_layers": open_layers,
        "worst_height_mm": round(worst_h, 2),
        "discarded_area_pct": round(worst_discard * 100.0, 1),
        "star_convex_base": star_convex,
        "solid_cross_section": solid_cross_section,
        "notes": notes,
    }
