import * as THREE from 'three';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';
import { LineSegments2 } from 'three/addons/lines/LineSegments2.js';
import { LineSegmentsGeometry } from 'three/addons/lines/LineSegmentsGeometry.js';
import { LineMaterial } from 'three/addons/lines/LineMaterial.js';
import { STLLoader } from 'three/addons/loaders/STLLoader.js';

const BED_X = 235, BED_Y = 235, BED_Z = 160;

// Bed centre (printer mm) of the machine a G-code file was made for. The plate
// drawn is one generic size, but the part has to sit in its middle whatever
// the printer: a fixed 235 mm centre drew a 180 mm bed's part 27.5 mm off.
let fileBed = [BED_X / 2, BED_Y / 2];
function designBed() {
  const b = window.__printerBedSize && window.__printerBedSize();
  return b && b[0] > 0 && b[1] > 0 ? [b[0] / 2, b[1] / 2] : [BED_X / 2, BED_Y / 2];
}
// The centre belonging to whatever is on the canvas right now.
function bedMid() { return viewerModeActive() ? fileBed : designBed(); }

// Acceleration constant used for print time estimation (mm/s^2)
const ACCEL = 8000;
// Max Z-axis speed (mm/s) for time estimation cap
const MAX_Z_SPEED = 25;
// First-layer height threshold for risky-extrusion detection (mm)
const RISK_Z_MIN = 1.0;
// XY support search radius for risky detection (mm)
const RISK_XY = 1.0;
// Vertical window below segment to look for support (mm, exclusive lower, inclusive upper)
const RISK_DZ_LO = 0.2;
const RISK_DZ_HI = 2.0;
// Grid cell size for the XY bucket hash used in O(n) risk detection
const BUCKET_CELL = 2.0;

// ---- overhang colouring constants -----------------------------------------
// Vertical window below a segment to look for its nearest support point (mm).
const OVH_DZ_LO = 0.05;   // exclusive lower bound (must be at least this far below)
const OVH_DZ_HI = 2.0;    // inclusive upper bound (no deeper than this)
// Max horizontal search radius for a support point (mm). Beyond this a segment
// is treated as unsupported (bridge/air, 90 deg).
const OVH_SEARCH_R = 6.0;
// First-layer threshold: segments at/below this printer-Z are always 0 deg.
const OVH_Z_FIRST = 0.6;
// Overhang angle break points (deg): safe -> caution -> full red.
const OVH_YELLOW_DEG = 30;
const OVH_RED_DEG = 55;

// ---- scene setup ----------------------------------------------------------
const wrap = document.getElementById('canvas-wrap');
// Easing, progress and the result card (ux_canvas.js). Null when it is missing:
// everything below then changes at once, as it always did.
const uxc = (window.UX && window.UX.canvas) || null;
let renderer;
try {
  renderer = new THREE.WebGLRenderer({ antialias: true });
} catch (err) {
  // Nothing below can run without it. Say so instead of leaving a black area;
  // the design panel, Generate and Download keep working.
  const note = document.createElement('div');
  note.className = 'no-webgl';
  note.setAttribute('role', 'status');
  note.textContent = 'The 3D view is unavailable: this browser has no WebGL. ' +
    'You can still design, generate and download G-code. ' +
    'To see the model, turn on hardware acceleration or use another browser.';
  wrap.appendChild(note);
  throw err;
}
renderer.setPixelRatio(Math.min(devicePixelRatio, 2));
wrap.appendChild(renderer.domElement);

const scene = new THREE.Scene();
// Raised from 0x1c1f22 to 0x2b3036 -- the old value was close enough to
// --bg (#17191b)/--surface (#1e2124) that the viewport stopped reading as
// its own region and blended into the surrounding chrome. The reference is
// Bambu Studio's mid-grey viewport against a dark bed: that pairing separates
// MORE than a uniformly dark scene does, because the dark bed now has a
// lighter surround to sit inside instead of matching it. Still unambiguously
// a dark theme -- --bg and --surface are untouched, so the panel stays
// darker than the canvas, which is more separation again, not less.
scene.background = new THREE.Color(0x2b3036);

const camera = new THREE.PerspectiveCamera(45, 1, 0.1, 4000);
camera.position.set(BED_X * 0.9, BED_Z * 1.1, BED_Y * 1.3);

const controls = new OrbitControls(camera, renderer.domElement);
controls.enableDamping = false;   // on-demand rendering instead of a perpetual loop
controls.minDistance = 2;         // nearer or farther there is nothing left to see
controls.maxDistance = 3000;
controls.target.set(0, BED_Z * 0.25, 0);

scene.add(new THREE.AmbientLight(0xffffff, 0.9));
const dir = new THREE.DirectionalLight(0xffffff, 0.6);
dir.position.set(1, 2, 1); scene.add(dir);

// ---- bed ------------------------------------------------------------------
// Printer X -> three X, printer Y -> three -Z (NEGATED), printer Z -> three Y
// (up). The Y negation is required, not cosmetic: swapping two axes of a
// right-handed system (Z-up -> Y-up) without also negating one of them is a
// reflection (determinant -1), which mirrors any chiral geometry (e.g. an
// xy_twist) in the preview relative to what actually prints. Origin shifted
// so bed centre sits at world origin. Every site that maps printer Y <-> world
// Z (parseGcode, fitView, computeTurns, the measure tool, the shape cage, the
// nav cube) must apply this same negation -- see parseGcode() below for the
// primary conversion.
const bedGroup = new THREE.Group(); scene.add(bedGroup);
{
  // Lifted again for the 0x2b3036 canvas background (see scene.background
  // above): 0x2a2e33 was the previous minor-line colour and is now almost
  // exactly the background colour itself -- the grid would have nearly
  // vanished. Both colours keep the same ~1.6x major/minor ratio as before.
  const grid = new THREE.GridHelper(BED_X, 23, 0x3b434e, 0x21262d);
  bedGroup.add(grid);
  // Safe-print-area outline (30-208 x 30-185 from printer.cfg).
  // (Removed on request)
  // const ax=[30,208], ay=[30,185], cx=BED_X/2, cy=BED_Y/2;
  // const c=[[ax[0],ay[0]],[ax[1],ay[0]],[ax[1],ay[1]],[ax[0],ay[1]],[ax[0],ay[0]]];
  // const pts=c.map(([x,y])=>new THREE.Vector3(x-cx,0.1,cy-y));
  // const ln=new THREE.Line(new THREE.BufferGeometry().setFromPoints(pts),
  //   new THREE.LineDashedMaterial({color:0x2f6bff,dashSize:4,gapSize:3,transparent:true,opacity:.7}));
  // ln.computeLineDistances(); bedGroup.add(ln);
}

// ---- Voron Trident build plate ---------------------------------------------
// The printer frame/gantry cage was removed on request so the model-viewing
// stage shows just the build plate and the print standing alone.
// Grey Trident logo baked into the PEI texture: the app's own brand mark
// (see viewer/brand/README.md, "Concept 06, Constructed Trident") -- same
// path data as index.html's #brand-mark-header full glyph, in the mark's
// grey (--ink-muted / #9aa0a6), no busy-highlight or nozzle dot since this
// is a static plate marking, not the animating header mark.
const TRIDENT_MARK_D =
  'M 22.000,78.000 L 22.000,45.127 A 4.200 4.200 0 0 1 28.370,43.720 ' +
  'L 30.499,48.307 A 4.200 4.200 0 0 0 38.303,47.836 L 44.006,30.290 ' +
  'A 4.200 4.200 0 0 1 51.994,30.290 L 57.697,47.836 A 4.200 4.200 0 0 0 ' +
  '65.501,48.307 L 67.630,43.720 A 4.200 4.200 0 0 1 74.000,45.127 ' +
  'L 74.000,78.000';
// full glyph's viewBox: "8.22 12.92 80.26 80.26" (see brand/README.md)
const TRIDENT_MARK_VB = { x: 8.22, y: 12.92, w: 80.26 };

function buildTridentLogoTexture(peiHex) {
  const size = 512;
  const c = document.createElement('canvas');
  c.width = c.height = size;
  const ctx = c.getContext('2d');
  ctx.fillStyle = peiHex;
  ctx.fillRect(0, 0, size, size);

  const logoPx = size * 0.30;                        // rendered mark size on the plate
  const boxTop = size / 2 - logoPx / 2;
  const scale = logoPx / TRIDENT_MARK_VB.w;
  ctx.save();
  ctx.translate(size / 2 - logoPx / 2, boxTop);
  ctx.scale(scale, scale);
  ctx.translate(-TRIDENT_MARK_VB.x, -TRIDENT_MARK_VB.y);
  ctx.strokeStyle = '#9aa0a6';   // --ink-muted, same grey as the app's mark
  ctx.lineWidth = 5;             // matches .brand-mark.full's stroke-width
  ctx.lineCap = 'round';
  ctx.lineJoin = 'round';
  ctx.stroke(new Path2D(TRIDENT_MARK_D));
  ctx.restore();

  // Draws `text` centered at (cx, baselineY) with manual per-character
  // letter-spacing (portable -- no reliance on ctx.letterSpacing support).
  function drawSpacedText(text, cx, baselineY, fontPx, weight, spacingFrac, fillStyle) {
    ctx.font = `${weight} ${fontPx}px -apple-system, "Segoe UI", Arial, sans-serif`;
    ctx.fillStyle = fillStyle;
    const spacing = fontPx * spacingFrac;
    const charW = [...text].map(ch => ctx.measureText(ch).width);
    const totalW = charW.reduce((a, b) => a + b, 0) + spacing * (text.length - 1);
    let x = cx - totalW / 2;
    for (let i = 0; i < text.length; i++) {
      ctx.fillText(text[i], x + charW[i] / 2, baselineY);
      x += charW[i] + spacing;
    }
  }

  // "TRIDENT" wordmark below the glyph, matching the naming used on the
  // brand's own social/promo assets. Ink bounds for the full glyph are y
  // 24.9-81.2 within its own 12.92-93.18 viewBox span (see brand/README.md),
  // so the ink's bottom edge sits 85.1% down the drawn box -- used here to
  // clear the glyph regardless of logoPx.
  ctx.textAlign = 'center';
  ctx.textBaseline = 'alphabetic';
  const inkBottom = boxTop + logoPx * ((81.2 - TRIDENT_MARK_VB.y) / TRIDENT_MARK_VB.w);
  const titlePx = size * 0.042;
  const titleY = inkBottom + size * 0.035 + titlePx * 0.8;
  drawSpacedText('TRIDENT', size / 2, titleY, titlePx, 700, 0.32, '#9aa0a6');

  const tex = new THREE.CanvasTexture(c);
  if (THREE.SRGBColorSpace) tex.colorSpace = THREE.SRGBColorSpace;
  return tex;
}

const printerGroup = new THREE.Group(); scene.add(printerGroup);
{
  const beam = (x, y, z, sx, sy, sz, mat) => {
    const m = new THREE.Mesh(new THREE.BoxGeometry(sx, sy, sz), mat);
    m.position.set(x, y, z); printerGroup.add(m); return m;
  };
  // moving bed plate. IMPORTANT: the PEI's TOP surface must sit exactly at
  // world Y=0 (the print's Z=0) or first layers get swallowed inside the
  // plate mesh by the depth buffer. Plate stack is built strictly below Y=0.
  // Plate materials are kept transparent so they can fade out when the camera
  // dips below the bed - otherwise the opaque boxes black out the whole model
  // when viewing from underneath.
  const plateMat = new THREE.MeshStandardMaterial({
    color: 0x14181f, metalness: 0.2,
    roughness: 0.85, transparent: true, opacity: 0.95
  });
  // color left white: MeshStandardMaterial multiplies map texels by `color`,
  // and the canvas texture already paints the PEI background itself, so a
  // tinted base color would darken the grey logo lines toward invisibility.
  const peiMat = new THREE.MeshStandardMaterial({
    color: 0xffffff, metalness: 0.1,
    roughness: 0.95, transparent: true, opacity: 0.95, map: buildTridentLogoTexture('#2a2f1c')
  });
  window.__bedMats = [plateMat, peiMat];
  const plate = beam(0, -4.6, 0, BED_X, 8, BED_Y, plateMat);
  const pei = beam(0, -0.32, 0, BED_X - 6, 0.6, BED_Y - 6, peiMat);
}

let pathObj = null, travelObj = null, hybridSeamObj = null;

// ---- hybrid seam marker: hover-and-dwell tooltip ---------------------------
// The plane built below (search "Hybrid planar/non-planar handoff marker")
// has no DOM element to hang the shared #fm-tooltip hover (designer.js,
// mouseenter/mouseleave on .fm-hover-target) off of -- it's a THREE.js mesh
// inside the canvas -- so this raycasts on pointer move instead, and only
// shows the tooltip once the cursor has sat on the plane for DWELL_MS, the
// same "hover a while, then explain" read as a native title attribute.
// Found live: without an explanation the plane reads as a rendering glitch
// ("stringing") rather than the intentional hybrid seam marker it is -- it
// needed a name, not a removal.
(function bindSeamTooltip() {
  const canvas = renderer.domElement;
  const raycaster = new THREE.Raycaster();
  const ndc = new THREE.Vector2();
  const tip = document.getElementById('fm-tooltip');
  if (!tip) return;
  const DWELL_MS = 2000;
  const TEXT = 'Hybrid Base Seam - planar base ends here, non-planar wall begins above.';
  let timer = 0;
  let shown = false;
  let lastX = 0, lastY = 0;

  function hide() {
    if (timer) { clearTimeout(timer); timer = 0; }
    if (shown) { tip.style.display = 'none'; shown = false; }
  }
  function show(clientX, clientY) {
    tip.textContent = TEXT;
    tip.style.display = 'block';
    const margin = 8, gap = 14;
    tip.style.left = '0px'; tip.style.top = '0px';
    const tw = tip.offsetWidth, th = tip.offsetHeight;
    let x = clientX + gap, y = clientY + gap;
    if (x + tw + margin > window.innerWidth) x = clientX - gap - tw;
    if (y + th + margin > window.innerHeight) y = clientY - gap - th;
    tip.style.left = Math.max(margin, Math.round(x)) + 'px';
    tip.style.top = Math.max(margin, Math.round(y)) + 'px';
    shown = true;
  }
  function hitsSeam(clientX, clientY) {
    if (!hybridSeamObj) return false;
    const rect = canvas.getBoundingClientRect();
    ndc.x = ((clientX - rect.left) / rect.width) * 2 - 1;
    ndc.y = -((clientY - rect.top) / rect.height) * 2 + 1;
    raycaster.setFromCamera(ndc, camera);
    return raycaster.intersectObject(hybridSeamObj).length > 0;
  }
  canvas.addEventListener('pointermove', function (e) {
    lastX = e.clientX; lastY = e.clientY;
    if (hitsSeam(e.clientX, e.clientY)) {
      if (!timer && !shown) {
        timer = setTimeout(function () { timer = 0; show(lastX, lastY); }, DWELL_MS);
      }
    } else {
      hide();
    }
  });
  canvas.addEventListener('pointerleave', hide);
  canvas.addEventListener('pointerdown', hide);
  window.__hideSeamTooltip = hide;
})();

// ---- toolpath bead mesh -----------------------------------------------------
// The real toolpath renders as one box per extrude segment (InstancedMesh,
// one draw call regardless of segment count), lit like any other object in
// the scene -- this is the same technique Cura/PrusaSlicer/OrcaSlicer use for
// their toolpath preview. A single shared unit-cube geometry is scaled/rotated
// per instance (line_width x layer_height x segment_length) rather than
// rebuilding geometry per load; only the InstancedMesh + material are rebuilt.
// Replaces an earlier approach (LineSegments2 "fat lines", vertex-coloured,
// UNLIT) that read as a noisy/moire scribble on a non-planar wall: camera-
// facing flat ribbons have no real depth relationship to each other and nothing
// to shade, so on a wavy surface they overlap in screen space unpredictably.
// Real boxes with normals pick up the scene's existing ambient+directional
// lights and read as clean, distinct, slightly-shaded beads instead.
const PATH_BOX_GEOM = new THREE.BoxGeometry(1, 1, 1);
// A dummy all-white per-vertex colour attribute. Per-INSTANCE colour
// (setColorAt/instanceColor below) is what actually varies per segment, but
// leaving the geometry with no "color" attribute at all made the instance
// colour multiply against nothing and render solid black -- giving the
// geometry its own neutral (1,1,1) colour to multiply against fixes it.
PATH_BOX_GEOM.setAttribute('color', new THREE.Float32BufferAttribute(
  new Array(PATH_BOX_GEOM.attributes.position.count * 3).fill(1), 3));
// Scratch objects reused every segment in buildGeometry() -- avoids allocating
// ~10 objects per segment for a 200k-segment print.
const _pbStart = new THREE.Vector3(), _pbEnd = new THREE.Vector3();
const _pbMid = new THREE.Vector3(), _pbDir = new THREE.Vector3();
const _pbScale = new THREE.Vector3(), _pbQuat = new THREE.Quaternion(), _pbM4 = new THREE.Matrix4();
const _pbColor = new THREE.Color();
const _pbUp = new THREE.Vector3(0, 1, 0), _pbAltUp = new THREE.Vector3(1, 0, 0);

// ---- nozzle marker + print-process animation state ------------------------
const nozzle = (() => {
  const g = new THREE.Group();
  const tip = new THREE.Mesh(
    new THREE.ConeGeometry(2.4, 7, 16),
    new THREE.MeshStandardMaterial({ color: 0xbfc6cf, metalness: 0.7, roughness: 0.35 }));
  tip.rotation.x = Math.PI;     // point the cone tip downward (to the bed)
  tip.position.y = 3.5;         // apex sits at the group origin = the print point
  g.add(tip);
  const hot = new THREE.Mesh(
    new THREE.CylinderGeometry(2.6, 2.6, 5, 16),
    new THREE.MeshStandardMaterial({ color: 0xe0402f, metalness: 0.3, roughness: 0.6 }));
  hot.position.y = 9.5;
  g.add(hot);
  g.visible = false;
  scene.add(g);
  return g;
})();

let animSeg = 0;        // number of extrude segments in the current path
let extArr = null;      // raw world-space segment endpoints (for nozzle lookup)
let pathMat = null;     // toolpath bead material (for X-ray toggling)
let progress = 1;       // 0..1 fraction of the print drawn (segment-based; master variable)
let xrayOn = false;     // X-ray view: transparent path + dimmed bed (see-through)
let playing = false;
let fitOnShow = false;
let viewFramed = false; // the camera has been put on a model once; from then on its angle is the user's
let speedMult = 8;      // playback speed multiplier (1x = real print time), from the speed selector
let playT = 0;          // play clock in seconds, along the extrude-only segT[] timeline

// viridis-ish ramp
function ramp(t) {
  const stops = [[0.17, 0.23, 0.56], [0.12, 0.62, 0.54], [0.81, 0.88, 0.12], [0.99, 0.65, 0.04], [0.88, 0.25, 0.18]];
  t = Math.max(0, Math.min(1, t)); const f = t * (stops.length - 1); const i = Math.floor(f); const a = f - i;
  const c0 = stops[i], c1 = stops[Math.min(i + 1, stops.length - 1)];
  return [c0[0] + (c1[0] - c0[0]) * a, c0[1] + (c1[1] - c0[1]) * a, c0[2] + (c1[2] - c0[2]) * a];
}

// ---- gcode parsing --------------------------------------------------------
const FIL_AREA = Math.PI * (1.75 / 2) * (1.75 / 2);   // mm^2 of 1.75mm filament

// Build a string key for a 2D bucket in the XY support grid.
// bx/bz are printer-space X/Y coordinates; cell is the bucket size in mm.
function bucketKey(bx, bz, cell) {
  return (Math.floor(bx / cell) | 0) + ',' + (Math.floor(bz / cell) | 0);
}

// Compute per-segment risk flags using an O(n) XY grid hash.
// A segment is RISKY if its midpoint is above RISK_Z_MIN and no prior
// extruded segment midpoint lies within RISK_XY horizontally and
// within (RISK_DZ_LO, RISK_DZ_HI] mm below it in printer-Z.
//
// This count MUST agree with trident_gcode/analyze.py's unsupported-move
// counter: the stats panel here calls it "Unsupported moves" and the
// generated safety report calls it "unsupported" for the very same file, so
// two different numbers would read as a contradiction rather than two views
// of one thing. analyze.py is the authority -- its number is what the
// printed report shows -- and it defends against unbounded memory growth on
// tall prints by quantising and de-duplicating the support points it STORES
// (0.5mm XY, 0.1mm Z) into 2mm grid cells keyed by round(coord / cell), while
// still distance-testing each new QUERY midpoint unquantised. Mirror that
// exactly: quantise/dedup what we store below, never what we query, and use
// round() (not floor()) for the cell index so a point lands in the same
// bucket on both sides of the language boundary.
//
// Measured after this change, viewer vs analyze.py: 02_twisted_star
// 9679/9678, 05_aggressive_twist_star 13649/13649, surf_ripple 7020/7018,
// surf_saddle 13871/13869, surf_stl 979/978 -- was ~5% apart before (7968 vs
// 7564 on one design), now at most 2 moves in ~14000. The residual is not a
// logic difference: Python's round() is half-to-EVEN while JS Math.round() is
// half-up, so the two split differently on coordinates landing exactly on a
// .5 boundary, and bit-level float parity across the two languages is not
// worth buying. What matters is the SIGN: every measured difference has the
// viewer counting the same or MORE, never fewer, so this readout can only
// over-warn relative to the authoritative report -- if that ever inverts,
// something here has drifted and needs looking at.
// Returns a Uint8Array of length nSeg (1=risky, 0=safe).
function computeRiskFlags(ext, nSeg) {
  // Grid maps "bucket_x,bucket_z" -> Map of "qx,qy,qz" -> {wx,wy,wz}, the
  // de-duplicated, quantised prior midpoints in that cell (Map dedups on the
  // quantised-string key the way analyze.py's per-cell set() does).
  const grid = new Map();
  const risk = new Uint8Array(nSeg);

  const XY_STEP = 0.5, Z_STEP = 0.1;                 // match analyze.py's storage quantisation
  const quant = (v, step) => Math.round(v / step) * step;

  for (let s = 0; s < nSeg; s++) {
    const base = s * 6;
    // Midpoint in printer coordinates (not world coords).
    // ext[] stores world-space: ax=printerX-cx, ay=printerZ(=worldY), az=cy-printerY
    // (negated -- see the coordinate-mapping note near the top of this file).
    // We stored ax/ay/az for start, bx/by/bz for end.
    const mx = (ext[base + 0] + ext[base + 3]) * 0.5;   // world X = printerX - cx
    const mz = (ext[base + 2] + ext[base + 5]) * 0.5;   // world Z = cy - printerY
    // NOTE: this function only ever uses mz through hypot()/distance math below,
    // so the sign of the Y<->Z mapping does not affect its result -- confirmed,
    // no logic change needed here beyond the comment.
    const my = (ext[base + 1] + ext[base + 4]) * 0.5;   // world Y = printerZ

    // Only test segments above the first-layer threshold.
    if (my > RISK_Z_MIN) {
      // Check neighbouring buckets in XY. Bucket index uses round(), matching
      // analyze.py's `round(mx / CELL)` exactly (NOT Math.floor: a floor-based
      // index and a round-based index can disagree on which cell a point near
      // a boundary falls into, which is the whole reason the two sides used
      // to diverge).
      const bxi = Math.round(mx / BUCKET_CELL);
      const bzi = Math.round(mz / BUCKET_CELL);
      let supported = false;

      // 3x3 neighbour-cell scan (radius 1), same as analyze.py's
      // cx in (gx-1, gx, gx+1) x cy in (gy-1, gy, gy+1).
      outer:
      for (let di = -1; di <= 1 && !supported; di++) {
        for (let dj = -1; dj <= 1 && !supported; dj++) {
          const key = (bxi + di) + ',' + (bzi + dj);
          const bucket = grid.get(key);
          if (!bucket) continue;
          for (const pr of bucket.values()) {
            // Distance test against the RAW (unquantised) query midpoint --
            // only what we store below is quantised, exactly as analyze.py
            // quantises what it stores, not what it queries.
            const dxy = Math.hypot(pr.wx - mx, pr.wz - mz);
            if (dxy > RISK_XY) continue;
            const dz = my - pr.wy;  // positive = current is above prior
            if (dz > RISK_DZ_LO && dz <= RISK_DZ_HI) { supported = true; break; }
          }
        }
      }
      if (!supported) risk[s] = 1;
    }

    // Insert this segment's midpoint into the grid for future segments,
    // quantised (0.5mm XY, 0.1mm Z) and de-duplicated per cell -- mirrors
    // analyze.py's `grid.setdefault(key, set()).add((round(mx*2)/2, ...))`.
    const key = Math.round(mx / BUCKET_CELL) + ',' + Math.round(mz / BUCKET_CELL);
    let bucket = grid.get(key);
    if (!bucket) { bucket = new Map(); grid.set(key, bucket); }
    const qx = quant(mx, XY_STEP), qy = quant(my, Z_STEP), qz = quant(mz, XY_STEP);
    const qkey = qx + ',' + qy + ',' + qz;
    if (!bucket.has(qkey)) bucket.set(qkey, { wx: qx, wy: qy, wz: qz });
  }
  return risk;
}

// Compute a per-segment LOCAL OVERHANG ANGLE (degrees) using the same O(n) XY
// grid hash as computeRiskFlags. For each extruded segment midpoint we look
// among PRIOR segment midpoints for the nearest one (in printer-XY) whose
// printer-Z lies in (mz - OVH_DZ_HI, mz - OVH_DZ_LO] -- i.e. a support point
// just below. The overhang angle = atan2(horizontalDistance, dz), so a wall
// stacked straight up -> ~0 deg, a 45 deg lean -> 45 deg, and a strand printed
// into thin air (no support within OVH_SEARCH_R) -> 90 deg. First-layer
// segments (printer-Z <= OVH_Z_FIRST) are pinned to 0 deg. Returns a
// Float32Array of length nSeg.
function computeOverhang(ext, nSeg) {
  const grid = new Map();
  const ovh = new Float32Array(nSeg);
  const NR = Math.ceil(OVH_SEARCH_R / BUCKET_CELL) + 1;

  for (let s = 0; s < nSeg; s++) {
    const base = s * 6;
    // Printer coordinates: world X = printerX, world Z = cy - printerY (both
    // the horizontal plane, Y negated per the top-of-file mapping note);
    // world Y = printerZ (height). This function only ever uses mx/my/mz
    // through hypot()/atan2(h, dz) with h itself a hypot() -- purely metric,
    // no chirality -- so the sign of the Y<->Z mapping does not change its
    // output; confirmed, no logic change needed here beyond this comment.
    const mx = (ext[base + 0] + ext[base + 3]) * 0.5;   // printer X (horizontal)
    const mz = (ext[base + 1] + ext[base + 4]) * 0.5;   // printer Z (height)
    const my = (ext[base + 2] + ext[base + 5]) * 0.5;   // printer Y (horizontal)

    let deg;
    if (mz <= OVH_Z_FIRST) {
      deg = 0;                                       // first layer: sits on plate
    } else {
      const bxi = Math.floor(mx / BUCKET_CELL);
      const byi = Math.floor(my / BUCKET_CELL);
      let bestH = Infinity, bestDz = 0;
      for (let di = -NR; di <= NR; di++) {
        for (let dj = -NR; dj <= NR; dj++) {
          const bucket = grid.get((bxi + di) + ',' + (byi + dj));
          if (!bucket) continue;
          for (let k = 0; k < bucket.length; k++) {
            const pr = bucket[k];
            const dz = mz - pr.mz;                    // height above the prior point
            if (dz > OVH_DZ_LO && dz <= OVH_DZ_HI) {
              const h = Math.hypot(pr.mx - mx, pr.my - my);
              if (h > OVH_SEARCH_R) continue;
              if (h < bestH) { bestH = h; bestDz = dz; }
            }
          }
        }
      }
      deg = (bestH === Infinity)
        ? 90                                          // unsupported -> bridge/air
        : Math.atan2(bestH, bestDz) * 180 / Math.PI;
    }
    ovh[s] = deg;

    // Insert this midpoint for later segments (keyed by printer-XY).
    const key = bucketKey(mx, my, BUCKET_CELL);
    let bucket = grid.get(key);
    if (!bucket) { bucket = []; grid.set(key, bucket); }
    bucket.push({ mx, my, mz });
  }
  return ovh;
}

// Map an overhang angle (deg) to a green -> yellow -> red RGB triple.
function overhangColor(deg) {
  const green = [0.15, 0.75, 0.20], yellow = [0.95, 0.85, 0.10], red = [0.88, 0.16, 0.12];
  if (deg <= 0) return green.slice();
  if (deg >= OVH_RED_DEG) return red.slice();
  if (deg <= OVH_YELLOW_DEG) {
    const t = deg / OVH_YELLOW_DEG;
    return [green[0] + (yellow[0] - green[0]) * t, green[1] + (yellow[1] - green[1]) * t, green[2] + (yellow[2] - green[2]) * t];
  }
  const t = (deg - OVH_YELLOW_DEG) / (OVH_RED_DEG - OVH_YELLOW_DEG);
  return [yellow[0] + (red[0] - yellow[0]) * t, yellow[1] + (red[1] - yellow[1]) * t, yellow[2] + (red[2] - yellow[2]) * t];
}

// Effective duration (seconds) of extrude segment s. Shared physics for both
// the print-time estimate and the time-based playback clock, so they always
// agree: effective_speed = min(commandedSpeed, sqrt(dist * ACCEL)) approximates
// segments that never reach commanded speed (short moves stay slow), and the
// Z-component speed is additionally capped at MAX_Z_SPEED.
function segDuration(ext, segSpeed, s) {
  const base = s * 6;
  const dx = ext[base + 3] - ext[base + 0];
  const dy = ext[base + 4] - ext[base + 1];  // world Y = printer Z
  const dz = ext[base + 5] - ext[base + 2];
  const dist = Math.sqrt(dx * dx + dy * dy + dz * dz);
  if (dist < 1e-9) return 0;
  let spd = segSpeed[s] || 1;
  // Acceleration-limited effective speed for short moves.
  const accelSpd = Math.sqrt(dist * ACCEL);
  spd = Math.min(spd, accelSpd);
  // Z-axis speed cap: if the Z fraction of speed exceeds MAX_Z_SPEED, scale down.
  const zFrac = Math.abs(dy) / dist;
  const maxSpd = zFrac > 1e-6 ? MAX_Z_SPEED / zFrac : Infinity;
  spd = Math.min(spd, maxSpd);
  if (spd < 1e-9) spd = 1;
  return dist / spd;
}

// Binary search a cumulative, ascending time array `segT` (length nSeg+1,
// segT[0]=0) for the largest index k with segT[k] <= t. Used to map the
// play clock (seconds) to a segment count for setProgress. Clamps t outside
// [segT[0], segT[last]] to the nearest end.
function timeToSegIndex(segT, t) {
  const n = segT.length;
  if (n === 0) return 0;
  if (t <= segT[0]) return 0;
  if (t >= segT[n - 1]) return n - 1;
  let lo = 0, hi = n - 1;
  while (hi - lo > 1) {
    const mid = (lo + hi) >> 1;
    if (segT[mid] <= t) lo = mid; else hi = mid;
  }
  return lo;
}

// Estimate total print time (seconds) summing dist/effective_speed for every move.
function computeEstTime(ext, trv, segSpeed, nExtSeg) {
  let total = 0;

  // Extrude segments -- segSpeed[] has one entry per extrude seg.
  for (let s = 0; s < nExtSeg; s++) total += segDuration(ext, segSpeed, s);

  // Travel segments -- trv[] has no per-segment speed; use a nominal travel speed.
  // We cannot recover per-travel speed after parsing, so skip or use a default.
  // The travel array only has positions; we do best-effort with no speed data.
  // (Travel time is typically small compared to extrude time.)
  const nTrv = trv.length / 6;
  for (let s = 0; s < nTrv; s++) {
    const base = s * 6;
    const dx = trv[base + 3] - trv[base + 0];
    const dy = trv[base + 4] - trv[base + 1];
    const dz = trv[base + 5] - trv[base + 2];
    const dist = Math.sqrt(dx * dx + dy * dy + dz * dz);
    if (dist < 1e-9) continue;
    // Travel speed is not stored -- use 200 mm/s as a typical Voron travel speed.
    const spd = Math.min(200, Math.sqrt(dist * ACCEL));
    total += dist / spd;
  }
  return total;
}

// Format seconds into "Xh Ym" or "Xm Ys" string.
function fmtTime(secs) {
  secs = Math.round(secs);
  const h = Math.floor(secs / 3600);
  const m = Math.floor((secs % 3600) / 60);
  const s = secs % 60;
  if (h > 0) return h + 'h ' + m + 'm';
  if (m > 0) return m + 'm ' + s + 's';
  return s + 's';
}

// Format seconds as a clock readout: "M:SS" (e.g. "4:12"), or "H:MM:SS" once
// past an hour (e.g. "1:04:12"). Used for the elapsed/total playback readout.
function fmtClock(secs) {
  secs = Math.max(0, Math.round(secs));
  const h = Math.floor(secs / 3600);
  const m = Math.floor((secs % 3600) / 60);
  const s = secs % 60;
  const ss = String(s).padStart(2, '0');
  if (h > 0) return h + ':' + String(m).padStart(2, '0') + ':' + ss;
  return m + ':' + ss;
}

function parseGcode(text) {
  const cx = fileBed[0], cy = fileBed[1];
  let x = 0, y = 0, z = 0, has = false, curF = 0;
  let minz = Infinity, maxz = -Infinity, minx = Infinity, maxx = -Infinity, miny = Infinity, maxy = -Infinity;
  // Bounding box of ONLY the seam ring's own extrude moves, kept separate
  // from minx/maxx/miny/maxy above (the whole print's bbox, used for the
  // "Footprint" stat). A wall that flares wider than the planar base below
  // it -- a star wall on a round mesh base, e.g. -- used to size the seam
  // marker plane (see buildGeometry below) off the WHOLE print's bbox, so
  // the marker ballooned out to the wall's widest point instead of the
  // actual seam ring it is meant to mark.
  //
  // NOT captured by Z-proximity to hybridSeamZ (an earlier version of this
  // fix tried exactly that, `abs(nz - hybridSeamZ) <= layerHeight/2`, and
  // shipped briefly): this app's non-planar walls apply an ANGLE-dependent
  // Z-wave (z_waves/z_amp), so within a single revolution Z can swing well
  // outside a quarter-layer epsilon depending on where around the ring you
  // are. A Z-window catches only the handful of points where the wave
  // happens to cross back near the nominal seam height -- a small, lopsided
  // arc, not the full ring -- which is exactly what made a real design's
  // marker come out half-sized and badly off-centre (64 x 32mm, y=[128,160]
  // instead of a full ~64x64mm circle) despite the fix's own math being
  // correct for a flat (non-wavy) first ring.
  //
  // Captured by COUNT instead: once Z first reaches the seam height, every
  // extrude move is part of the wall, and HYBRID_POINTS_PER_TURN consecutive
  // ones are exactly one full revolution -- sampling every angle around the
  // ring regardless of how Z wanders within it. Capped at exactly one turn
  // (not "everything from here on") so this still cannot re-widen into the
  // original whole-print bug as the wall opens further into its parametric
  // shape a few turns later.
  let seamMinX = Infinity, seamMaxX = -Infinity, seamMinY = Infinity, seamMaxY = -Infinity;
  let seamCaptureActive = false, seamCaptureCount = 0;
  // Mirrors serve.py's _HYBRID_POINTS_PER_TURN -- both hybrid endpoints
  // hardcode 240 there (see that constant's own comment); duplicated here,
  // not shared, because this project is deliberately a no-build-step vanilla
  // JS frontend + stdlib-only Python backend with no mechanism to share a
  // literal between them (see CLAUDE.md). If that server-side value ever
  // changes, this needs to change with it.
  const HYBRID_POINTS_PER_TURN = 240;
  let fil = 0, extrudeCount = 0, travelCount = 0, maxZrate = 0, relE = false;
  // G90/G91 (absolute/relative X/Y/Z) and the running absolute-E counter --
  // mirrors trident_gcode/analyze.py exactly (its abs_xyz/e locals), not a
  // separate invented convention. This app's own Bambu/Creality-Marlin end
  // G-code (profile.py's _bambu_end/_creality_marlin_end) brackets its
  // final Z-lift + park move in G91/G90 -- ignoring those two codes made
  // the viewer read that lift as an ABSOLUTE Z=10 move (straight down
  // through the part) instead of the +10mm relative lift it actually is.
  let absXYZ = true, eAbs = 0;
  let curFan = 0, minFan = Infinity, maxFan = -Infinity, fanEverOn = false;   // sticky M106/M107 state (0..1)
  const ext = [], extCol = [], trv = [];          // world-space vertex arrays
  const segSpeed = [], segFlow = [];            // per-extrude-segment telemetry
  const meta = { lineWidth: null, layerHeight: null, nozzle: null, nozzleTemp: null, hybridSeamZ: null };

  for (let raw of text.split('\n')) {
    const line = raw.trim(); if (!line) continue;
    if (line[0] === ';') {                        // header metadata comments
      let m;
      if ((m = line.match(/line_width=([\d.]+)/))) meta.lineWidth = parseFloat(m[1]);
      if ((m = line.match(/layer_height=([\d.]+)/))) meta.layerHeight = parseFloat(m[1]);
      if ((m = line.match(/nozzle=([\d.]+)/))) meta.nozzle = parseFloat(m[1]);
      // Emitted once by trident_gcode/hybrid.py at the planar/non-planar
      // handoff -- see build_hybrid_print()'s marker-comment call.
      if ((m = line.match(/hybrid: non-planar wall begins here \(z=([\d.]+)\)/))) meta.hybridSeamZ = parseFloat(m[1]);
      continue;
    }
    const up = line.toUpperCase();
    if (up.startsWith('M106')) {
      const m = up.match(/S([\d.]+)/);
      if (m) curFan = Math.min(1, Math.max(0, parseFloat(m[1]) / 255));
      fanEverOn = true;                     // fan commanded on at least once
      continue;
    }
    if (up.startsWith('M107')) { curFan = 0; continue; }
    if (up.startsWith('M83')) { relE = true; continue; }
    if (up.startsWith('M82')) { relE = false; continue; }
    if (up.startsWith('G91')) { absXYZ = false; continue; }
    if (up.startsWith('G90')) { absXYZ = true; continue; }
    // G92 E<n>: reset the absolute-E counter, exactly as analyze.py's G92
    // branch does. Absolute-E (M82) files from other slicers reset E with
    // "G92 E0" routinely; without this, every move after a reset computes a
    // negative delta against the stale counter and renders as a travel.
    if (up.startsWith('G92')) {
      for (const tok of up.split(/\s+/).slice(1)) {
        if (tok[0] === 'E') { const v = parseFloat(tok.slice(1)); if (!Number.isNaN(v)) eAbs = v; }
      }
      continue;
    }
    // Nozzle temp: Bambu-style profiles emit M104/M109 S<temp>; the Trident
    // (default) profile emits PRINT_START EXTRUDER=<temp> ... instead. S0 is
    // the heater-off line in the end G-code, not a real target -- ignored so
    // it doesn't clobber the value read from the start of the file.
    if (up.startsWith('M104') || up.startsWith('M109')) {
      const m = up.match(/S([\d.]+)/);
      if (m) { const t = parseFloat(m[1]); if (t > 0) meta.nozzleTemp = t; }
      continue;
    }
    if (up.startsWith('PRINT_START')) {
      const m = up.match(/EXTRUDER=([\d.]+)/);
      if (m) meta.nozzleTemp = parseFloat(m[1]);
      continue;
    }
    if (!(up.startsWith('G0') || up.startsWith('G1'))) continue;
    let nx = x, ny = y, nz = z, eTok = null, f = null;
    for (const tok of line.split(/\s+/).slice(1)) {
      const c = tok[0].toUpperCase(), v = parseFloat(tok.slice(1));
      if (Number.isNaN(v)) continue;
      // X/Y/Z: absolute value in G90 (default), else added to the CURRENT
      // (pre-move) position -- same `v if abs_xyz else x + v` analyze.py uses.
      if (c === 'X') nx = absXYZ ? v : x + v;
      else if (c === 'Y') ny = absXYZ ? v : y + v;
      else if (c === 'Z') nz = absXYZ ? v : z + v;
      else if (c === 'E') eTok = v; else if (c === 'F') f = v;
    }
    if (f !== null) curF = f;                       // feedrate is sticky across moves
    // E: mirror analyze.py's de/e exactly. In M83 (relative) the token IS
    // the delta; in M82 (absolute, the default) the delta is the token
    // minus the running absolute counter -- "the raw token value is > 0"
    // is NOT "this move is extruding" in absolute mode, since a retract
    // still reads as a large positive absolute E right up until the next
    // move's value drops below it. eAbs is kept up to date in both modes
    // so a mid-file M82<->M83 switch cannot desync it; a G92 E reset is
    // handled above.
    let de = null;
    if (eTok !== null) {
      de = relE ? eTok : (eTok - eAbs);
      eAbs = relE ? (eAbs + eTok) : eTok;
    }
    const extruding = de !== null && de > 1e-6;
    if (has) {
      // Remap to world (Y up). Y is NEGATED (cy-y, not y-cy) so the swap of
      // two axes (printer Z-up -> Three.js Y-up) stays a rotation rather than
      // a reflection -- an un-negated swap has determinant -1 and mirrors any
      // chiral geometry (e.g. xy_twist) in the preview relative to what the
      // machine actually prints. Every other printer-Y <-> world-Z site in
      // this file (fitView, computeTurns, the measure tool, the shape cage,
      // the nav cube) must use this same negated form.
      const ax = x - cx, ay = z, az = cy - y;
      const bx = nx - cx, by = nz, bz = cy - ny;
      const len = Math.hypot(nx - x, ny - y, nz - z);
      const speed = curF / 60;                       // mm/s
      // Peak Z-rate deliberately mirrors trident_gcode/analyze.py's max_z_rate
      // (see analyze.py around line 216: `if dist > 0 and speed > 0: zr = ...`).
      // That is computed over EVERY move -- travel included -- not just
      // extruding ones, because a fast Z-lift on a travel move stresses the Z
      // axis exactly as much as one made while extruding. analyze.py's number
      // is the authoritative safety report the server prints; scoping this to
      // extruding-only (as it used to be) made the viewer under-report the
      // same file's peak Z-rate by 4x. Keep this outside the extruding branch
      // below so the two panels cannot drift apart again.
      if (len > 0 && speed > 0) { const zr = speed * Math.abs(nz - z) / len; if (zr > maxZrate) maxZrate = zr; }
      if (extruding) {
        ext.push(ax, ay, az, bx, by, bz);
        extCol.push(nz, nz);            // store z; convert to colour after
        extrudeCount++;
        // volumetric flow = filament volume extruded / time = de*area*speed/len
        // -- de is already a true per-move delta in BOTH E modes (see its
        // own comment above), so this no longer needs to special-case relE.
        const flow = (len > 0) ? de * FIL_AREA * speed / len : 0;
        segSpeed.push(speed); segFlow.push(flow);
        // skip pre-M106 extrudes (fan-off adhesion window) so they don't pin minFan to 0
        if (fanEverOn) { if (curFan < minFan) minFan = curFan; if (curFan > maxFan) maxFan = curFan; }
        fil += de;
        minz = Math.min(minz, z, nz); maxz = Math.max(maxz, z, nz);
        minx = Math.min(minx, nx); maxx = Math.max(maxx, nx); miny = Math.min(miny, ny); maxy = Math.max(maxy, ny);
        // See seamMinX's own comment above: capture exactly one full
        // revolution's worth of points once the wall begins, by count, not
        // by Z-proximity.
        if (meta.hybridSeamZ != null && seamCaptureCount < HYBRID_POINTS_PER_TURN) {
          if (!seamCaptureActive && nz >= meta.hybridSeamZ) seamCaptureActive = true;
          if (seamCaptureActive) {
            seamMinX = Math.min(seamMinX, nx); seamMaxX = Math.max(seamMaxX, nx);
            seamMinY = Math.min(seamMinY, ny); seamMaxY = Math.max(seamMaxY, ny);
            seamCaptureCount++;
          }
        }
      } else {
        trv.push(ax, ay, az, bx, by, bz); travelCount++;
      }
    }
    x = nx; y = ny; z = nz; has = true;
  }

  const nExtSeg = extrudeCount;
  // Build the flat ext/trv arrays from the pushed values.
  const extFlat = new Float32Array(ext);
  const trvFlat = new Float32Array(trv);

  // NOTE: risk flags (computeRiskFlags) and overhang angles (computeOverhang)
  // are deliberately NOT computed here. Both are O(extrude segments) grid-hash
  // passes as heavy as this parse loop, and load() below stages them as
  // separate "Analyzing supports..." / "Computing overhangs..." steps with a
  // yield to the browser in between so a big file's tab doesn't freeze with
  // zero feedback. Callers must run those two passes themselves and merge the
  // results into this object -- see load().

  // Compute estimated print time.
  const estTimeSec = computeEstTime(extFlat, trvFlat, segSpeed, nExtSeg);
  const estTime = fmtTime(estTimeSec);

  // Cumulative per-segment time (seconds), extrude-only -- the timeline that
  // time-based playback walks. segT[0]=0, segT[nExtSeg]=total extrude-only
  // path time (differs from estTimeSec by the excluded travel time).
  const segT = new Float64Array(nExtSeg + 1);
  for (let s = 0; s < nExtSeg; s++) segT[s + 1] = segT[s] + segDuration(extFlat, segSpeed, s);

  // No M106 seen at all (e.g. a printer profile with no part-cooling fan) --
  // minFan/maxFan stay at their unset Infinity/-Infinity sentinels; null reads
  // better than a nonsensical range in the telemetry card.
  const fanSeen = extrudeCount > 0 && isFinite(minFan);

  return {
    ext: extFlat, extCol, trv: trvFlat, segSpeed, segFlow, meta, minz, maxz, minx, maxx, miny, maxy,
    seamMinX, seamMaxX, seamMinY, seamMaxY,
    fil, extrudeCount, travelCount, maxZrate,
    riskFlags: null, riskyCount: null, overhang: null,   // filled in by load() -- see NOTE above
    estTime, estTimeSec, segT,
    minFan: fanSeen ? minFan : null, maxFan: fanSeen ? maxFan : null
  };
}
// Automation/test hook, same convention as window.__camera/__controls above
// -- lets dev_smoke.html feed parseGcode a raw G-code string directly (e.g.
// the Bambu/Creality-Marlin end sequence, G91 lift + G90 + park) and assert
// on its parsed bounds/segments without needing a real file load.
window.__parseGcode = parseGcode;

// Swap the Display-panel legend to match the active colour mode: height shows
// the viridis gradient + z-range labels, overhang shows a green->yellow->red
// gradient + angle labels, plain hides the legend entirely.
function updateLegend(colorMode, d) {
  const legend = document.getElementById('legend');
  const labels = document.getElementById('legend-labels');
  const lo = document.getElementById('z-lo');
  const mid = document.getElementById('z-mid');
  const hi = document.getElementById('z-hi');
  if (!legend || !labels) return;
  if (colorMode === 'overhang') {
    legend.style.display = ''; labels.style.display = '';
    legend.style.background = 'linear-gradient(90deg,#26bf33,#f2d919,#e0402f)';
    if (lo) lo.textContent = '0°';
    if (mid) mid.textContent = 'overhang';
    if (hi) hi.textContent = '≥55°';
  } else if (colorMode === 'plain') {
    legend.style.display = 'none'; labels.style.display = 'none';
  } else {  // height
    legend.style.display = ''; labels.style.display = '';
    legend.style.background = '';   // fall back to the CSS viridis gradient
    if (lo) lo.textContent = d ? d.minz.toFixed(0) : '0';
    if (mid) mid.textContent = 'height (mm)';
    if (hi) hi.textContent = d ? d.maxz.toFixed(0) : '–';
  }
}

function buildGeometry(d) {
  if (pathObj) { scene.remove(pathObj); if (pathMat) pathMat.dispose(); }
  if (travelObj) { scene.remove(travelObj); travelObj.geometry.dispose(); }
  if (hybridSeamObj) {
    scene.remove(hybridSeamObj);
    hybridSeamObj.geometry.dispose(); hybridSeamObj.material.dispose();
    hybridSeamObj = null;
    if (window.__hideSeamTooltip) window.__hideSeamTooltip();
  }

  const colorMode = document.getElementById('t-colormode').value;   // 'height' | 'overhang' | 'plain'
  updateLegend(colorMode, d);
  const banding = document.getElementById('t-bands').checked;
  const showRisk = document.getElementById('t-risk').checked;
  const nSeg = d.ext.length / 6;

  // Map each segment to its spiral-turn index so we can shade alternating turns.
  const segTurn = new Int32Array(nSeg);
  if (banding && cuts && cuts.length > 1) {
    let ti = 0;
    for (let s = 0; s < nSeg; s++) { while (ti + 1 < cuts.length && s >= cuts[ti + 1]) ti++; segTurn[s] = ti; }
  }
  const span = Math.max(1e-6, d.maxz - d.minz);
  // Plain mode carries no data, so it is free to just look like filament: a
  // bright natural PLA cream, lit like everything else in the scene.
  const PLAIN_RGB = [0xff / 255, 0xf6 / 255, 0xe4 / 255];   // bright cream PLA (0xfff6e4)
  const ext = d.ext;
  const beadW = (d.meta && d.meta.lineWidth) ? d.meta.lineWidth : 0.45;
  const layerH = (d.meta && d.meta.layerHeight) ? d.meta.layerHeight : 0.3;

  // A dim, hue-neutral emissive floor: the old UNLIT renderer showed vertex
  // colours completely flat, unaffected by angle -- lifting the shadow side
  // of the real lit geometry closer to that flatness (rather than pushing
  // albedo brighter again, which only helps the lit side) is what "still too
  // dark" was actually asking for. Additive, not multiplied by instance
  // colour, so it lifts every colour mode's shadow floor equally without
  // shifting anyone's hue.
  pathMat = new THREE.MeshStandardMaterial({
    vertexColors: true, roughness: 0.6, metalness: 0.05,
    emissive: 0x4a4436, emissiveIntensity: 1.0
  });
  pathObj = new THREE.InstancedMesh(PATH_BOX_GEOM, pathMat, nSeg);
  for (let s = 0; s < nSeg; s++) {
    const zc = d.extCol[s * 2];
    let rgb;
    // Risky segments get bright red override when highlight-risky is enabled.
    if (showRisk && d.riskFlags && d.riskFlags[s]) {
      rgb = [1.0, 0.15, 0.1];
    } else {
      if (colorMode === 'overhang') {
        rgb = overhangColor(d.overhang ? d.overhang[s] : 0);
      } else if (colorMode === 'plain') {
        rgb = PLAIN_RGB;
      } else {
        rgb = ramp((zc - d.minz) / span);       // height (viridis)
      }
      if (banding) {
        // Darken every other turn -> one stripe per real layer_height. 0.55
        // (chosen for the old UNLIT fat-line renderer, which had zero depth
        // cues of its own) is too strong now that the toolpath is real lit
        // geometry: the wavy wall's own highlights/shadows already vary with
        // view angle, and multiplying a heavy darken on top landed unevenly --
        // bright on a wave peak, near-black in a trough -- reading as blotchy
        // patches rather than clean rings. 0.85 adds just enough definition
        // without fighting the geometry's own shading.
        const b = (segTurn[s] % 2 === 0) ? 1.0 : 0.85;
        rgb = [rgb[0] * b, rgb[1] * b, rgb[2] * b];
      }
    }
    pathObj.setColorAt(s, _pbColor.setRGB(rgb[0], rgb[1], rgb[2]));

    // One box per segment: scaled to (line_width, layer_height, segment
    // length) and oriented with lookAt()'s stable up-relative basis (not a
    // shortest-arc quaternion) so the layer_height edge stays close to
    // world-up across neighbouring segments instead of twisting -- adjacent
    // beads would otherwise show visible seams rather than reading as one
    // continuous corrugated wall.
    _pbStart.set(ext[s * 6], ext[s * 6 + 1], ext[s * 6 + 2]);
    _pbEnd.set(ext[s * 6 + 3], ext[s * 6 + 4], ext[s * 6 + 5]);
    _pbMid.addVectors(_pbStart, _pbEnd).multiplyScalar(0.5);
    _pbDir.subVectors(_pbEnd, _pbStart);
    const len = Math.max(_pbDir.length(), 1e-4);
    const up = Math.abs(_pbDir.y / len) > 0.999 ? _pbAltUp : _pbUp;
    _pbM4.lookAt(_pbStart, _pbEnd, up);
    _pbQuat.setFromRotationMatrix(_pbM4);
    _pbScale.set(beadW, layerH, len);
    _pbM4.compose(_pbMid, _pbQuat, _pbScale);
    pathObj.setMatrixAt(s, _pbM4);
  }
  pathObj.instanceMatrix.needsUpdate = true;
  if (pathObj.instanceColor) pathObj.instanceColor.needsUpdate = true;
  scene.add(pathObj);

  const tg = new THREE.BufferGeometry();
  tg.setAttribute('position', new THREE.Float32BufferAttribute(d.trv, 3));
  // 0x5a5a5a was tuned against the 0x1c1f22 canvas; against the lighter
  // 0x2b3036 background its contrast dropped by roughly half, so it is
  // lifted again here to keep travel moves legible without turning them into
  // a distraction from the extrude path they are meant to sit behind.
  //
  // #t-travel now starts UNCHECKED (index.html). That tuning, and the old
  // default-on, both date from when every file this viewer opened was a
  // continuous non-planar spiral: one path, essentially no travels, so the
  // handful that existed read as useful context. An Orca-sliced planar base
  // puts ~1600 travels into a few millimetres of Z, drawn as long straight
  // lines right across the part's own holes -- dense enough that the first
  // reading is "the model is broken" rather than "these are travels". They
  // are diagnostic, not part of the printed object, so the default view now
  // shows what actually gets printed and the toggle brings them back for
  // anyone chasing oozing or a stringing-prone travel pattern.
  travelObj = new THREE.LineSegments(tg, new THREE.LineBasicMaterial({ color: 0x74747a, transparent: true, opacity: 0.45 }));
  travelObj.visible = document.getElementById('t-travel').checked;
  scene.add(travelObj);

  // Hybrid planar/non-planar handoff marker (see trident_gcode/hybrid.py's
  // marker comment and parseGcode()'s hybridSeamZ above). Smallest useful
  // feedback for v1: one reference plane at the seam height, sized to the
  // SEAM RING's own XY footprint (seamMinX/seamMaxX/seamMinY/seamMaxY --
  // extrude moves at the seam height only) rather than the whole print's
  // bbox. Using the whole-print bbox here used to balloon the marker out to
  // the widest point of the ENTIRE object -- e.g. a star wall's points
  // flaring past the round mesh base it sits on made the marker match the
  // star's width, not the actual (narrower, round) seam ring underneath it.
  // Falls back to the whole-print bbox only if no move landed within the
  // seam-height epsilon (seamMinX stays Infinity), so a file with an
  // unusually large layer height still gets a marker instead of none.
  if (d.meta.hybridSeamZ != null && isFinite(d.minx) && isFinite(d.maxx)) {
    const cx2 = fileBed[0], cy2 = fileBed[1];
    const pad = 4; // mm, a little larger than the footprint so the edge is visible
    const haveSeamFootprint = isFinite(d.seamMinX) && isFinite(d.seamMaxX);
    const fx0 = haveSeamFootprint ? d.seamMinX : d.minx;
    const fx1 = haveSeamFootprint ? d.seamMaxX : d.maxx;
    const fy0 = haveSeamFootprint ? d.seamMinY : d.miny;
    const fy1 = haveSeamFootprint ? d.seamMaxY : d.maxy;
    const sx = Math.max(fx1 - fx0 + pad * 2, pad * 2);
    const sz = Math.max(fy1 - fy0 + pad * 2, pad * 2);
    const pgeo = new THREE.PlaneGeometry(sx, sz);
    const pmat = new THREE.MeshBasicMaterial({
      color: 0x2f6bff, transparent: true, opacity: 0.16,
      side: THREE.DoubleSide, depthWrite: false,
    });
    hybridSeamObj = new THREE.Mesh(pgeo, pmat);
    hybridSeamObj.rotation.x = -Math.PI / 2;   // plane is XY by default; lay it flat (world XZ)
    hybridSeamObj.position.set(
      (fx0 + fx1) / 2 - cx2,
      d.meta.hybridSeamZ,
      cy2 - (fy0 + fy1) / 2
    );
    scene.add(hybridSeamObj);
  }

  // Init print-process animation: reveal is by instance count (1 per segment).
  animSeg = d.ext.length / 6;
  extArr = d.ext;

  applyXray();   // (re)apply the current X-ray state to the freshly built material
}

// Apply the X-ray toggle to the path's bead material. On: semi-transparent
// and depth-test off so the whole toolpath is see-through; the bed is dimmed by
// render(). Off: fully opaque with normal depth testing. Reads the checkbox so
// it stays correct after buildGeometry rebuilds pathMat from scratch.
function applyXray() {
  xrayOn = !!document.getElementById('t-xray').checked;
  if (pathMat) {
    pathMat.transparent = xrayOn;
    pathMat.opacity = xrayOn ? 0.28 : 1.0;
    pathMat.depthTest = !xrayOn;
    pathMat.needsUpdate = true;
  }
}

// Frame the camera on the loaded model (not the whole bed). Flat prints (e.g.
// a single-layer calibration disk) get a steep, near-top-down view so the
// spiral fill is actually visible; tall prints get the classic 3/4 view.
//
// instant    no camera move, the view is simply there
// keepAngle  look from where the user looks now; only distance and centre change
function fitView(instant, keepAngle) {
  let box = null;
  if (viewerModeActive()) {
    if (!lastData) return;
    const d = lastData;
    // z uses the bed centre - (miny+maxy)/2 (not the reverse) to match parseGcode's
    // negated printer-Y -> world-Z mapping (az = cy - y).
    box = {
      cx: (d.minx + d.maxx) / 2 - fileBed[0], cy: (d.minz + d.maxz) / 2, cz: fileBed[1] - (d.miny + d.maxy) / 2,
      wide: Math.max(d.maxx - d.minx, d.maxy - d.miny), h: d.maxz - d.minz
    };
  } else if (previewBounds) {
    const p = previewBounds;                    // already world axes: y is up
    box = {
      cx: (p.minx + p.maxx) / 2, cy: (p.miny + p.maxy) / 2, cz: (p.minz + p.maxz) / 2,
      wide: Math.max(p.maxx - p.minx, p.maxz - p.minz), h: p.maxy - p.miny
    };
  } else {
    // Nothing designed yet: the plate, as the page first shows it.
    cameraTo(new THREE.Vector3(BED_X * 0.9, BED_Z * 1.1, BED_Y * 1.3), new THREE.Vector3(0, BED_Z * 0.25, 0), instant);
    return;
  }
  const span = Math.max(box.wide, box.h * 1.6, 12);
  const flat = box.h < span * 0.15;
  // A canvas taller than it is wide shows less to the sides.
  const dist = span * 1.7 * Math.max(1, 1 / (camera.aspect || 1));
  const elev = flat ? 1.15 : 0.55;          // steeper for flat prints
  // Positive Z offset from the model centre = the FRONT side of the bed
  // (world +Z is printer Y=0 after the negated mapping above), so this is a
  // deliberate front-right-above 3/4 view, matching the initial
  // camera.position.set() near the top of this file -- not an accident of
  // the sign of `dist`.
  const target = new THREE.Vector3(box.cx, box.cy, box.cz);
  const off = new THREE.Vector3(Math.cos(elev) * 0.75, Math.sin(elev), Math.cos(elev) * 0.75).multiplyScalar(dist);
  if (keepAngle) {
    const now = camera.position.clone().sub(controls.target);
    if (now.lengthSq() > 1e-6) off.copy(now.setLength(off.length()));
  }
  cameraTo(target.clone().add(off), target, instant);
}

// The one way the camera moves by itself. It turns round the target instead of
// cutting straight through the model, and any press or key ends it at once.
let userView = false;       // the user has set this view; do not take it from them
controls.addEventListener('start', () => { userView = true; });
function cameraTo(toPos, toTarget, instant) {
  const a = new THREE.Spherical().setFromVector3(camera.position.clone().sub(controls.target));
  const b = new THREE.Spherical().setFromVector3(toPos.clone().sub(toTarget));
  const from = controls.target.clone();
  const land = () => {
    camera.position.copy(toPos);
    controls.target.copy(toTarget);
    controls.update();
  };
  userView = false;
  // Spin turns the camera itself; two movements at once would fight.
  if (instant || !uxc || controls.autoRotate) {
    if (uxc) uxc.drop('camera');
    land(); render();
    return;
  }
  let turn = b.theta - a.theta;
  turn = Math.atan2(Math.sin(turn), Math.cos(turn));      // the short way round
  const s = new THREE.Spherical();
  const moved = uxc.tween('camera', {
    ms: 420, weight: drawWeight(),
    step(e) {
      if (e >= 1) { land(); return; }
      s.set(a.radius + (b.radius - a.radius) * e, a.phi + (b.phi - a.phi) * e, a.theta + turn * e).makeSafe();
      controls.target.lerpVectors(from, toTarget, e);
      camera.position.setFromSpherical(s).add(controls.target);
      camera.lookAt(controls.target);
    }
  });
  if (!moved) render();
}
// Roughly how much one frame has to draw, in draft lines. A printed bead is a
// lit box and costs about ten of them.
function drawWeight() {
  if (pathObj && pathObj.visible) return animSeg * 10;
  return previewObj ? previewPositions.length / 6 : 1;
}
// Is any of the loaded print inside the picture?
function modelInView() {
  const d = lastData, v = new THREE.Vector3();
  camera.updateMatrixWorld();
  v.set((d.minx + d.maxx) / 2 - fileBed[0], (d.minz + d.maxz) / 2, fileBed[1] - (d.miny + d.maxy) / 2).project(camera);
  return Math.abs(v.x) < 1 && Math.abs(v.y) < 1 && v.z < 1;
}

let gcodeTitleEl = null;
function showGcodeTitle(name) {
  if (!gcodeTitleEl) {
    gcodeTitleEl = document.createElement('div');
    gcodeTitleEl.id = 'gcode-title';
    // Tokens resolve normally here: this is an ordinary element inside
    // #canvas-wrap, so var() inherits from :root like anywhere else. (The
    // literal-hex rule in style.css applies to data-URI SVG XML, which cannot
    // read custom properties -- not to a plain div.)
    gcodeTitleEl.style.cssText =
      'position:absolute;top:8px;left:50%;transform:translateX(-50%);' +
      'padding:3px 12px;border-radius:var(--radius-sm);background:rgba(30,33,36,0.86);' +
      'color:var(--ink);font-size:12px;font-weight:600;pointer-events:none;' +
      'z-index:5;font-family:var(--font-ui);max-width:60%;overflow:hidden;' +
      'text-overflow:ellipsis;white-space:nowrap;border:1px solid var(--line)';
    wrap.appendChild(gcodeTitleEl);
  }
  gcodeTitleEl.textContent = name;
  gcodeTitleEl.style.display = 'block';
}

// The Z-rate ceiling comes from the SELECTED PRINTER's own declared limit,
// never a literal in this file -- CLAUDE.md's "No machine limit may be a
// module constant" invariant names this exact spot: a bare 25.1 (the Voron
// Trident's max_z_velocity) here would call a file "ok" on some other
// printer's Z axis and "! " on the Trident's, regardless of what that other
// printer can actually take. The agent wiring up the printer-select UI
// publishes the active profile's limit on window.__printerLimits with the
// shape { key, name, max_z_velocity }, refreshed on load and on every printer
// change; that global is read here defensively (it depends on an async
// fetch, so it may be absent or incomplete at the instant this runs). Returns
// a finite number, or null if no grounded limit is available -- callers must
// withhold the ok/danger verdict in the null case rather than guess.
function currentMaxZVelocity() {
  const lim = window.__printerLimits;
  const v = lim && lim.max_z_velocity;
  return (typeof v === 'number' && isFinite(v)) ? v : null;
}

function showStats(name, d) {
  document.getElementById('stats-group').style.display = 'block';
  document.getElementById('overlay').style.display = 'none';
  showGcodeTitle(name);
  const set = (id, v) => document.getElementById(id).textContent = v;
  set('s-name', name.length > 20 ? name.slice(0, 18) + '...' : name);
  set('s-moves', d.extrudeCount.toLocaleString());
  set('s-travel', d.travelCount.toLocaleString());
  set('s-height', (d.maxz - d.minz).toFixed(1) + ' mm');
  set('s-foot', `${(d.maxx - d.minx).toFixed(0)}x${(d.maxy - d.miny).toFixed(0)} mm`);
  set('s-fil', d.fil > 0 ? (d.fil / 1000).toFixed(2) + ' m' : 'n/a');
  const zr = d.maxZrate;
  const zLimit = currentMaxZVelocity();
  const zrateEl = document.getElementById('s-zrate');
  if (zLimit != null) {
    // One part in a billion of float headroom, nothing more: a move written
    // at exactly the limit (e.g. an Ender 3's F300 = 5.0 mm/s Z lift) can
    // divide out to 5.000000000000001 here and flag red on a file that is
    // exactly at, not over, the ceiling. analyze.py itself allows 0.1 mm/s.
    const over = zr > zLimit * (1 + 1e-9);
    set('s-zrate', zr.toFixed(1) + ' mm/s' + (over ? ' !' : ' ok'));
    zrateEl.classList.toggle('state-danger', over);
  } else {
    // No grounded limit available -- show the measured rate but withhold the
    // verdict rather than inventing or falling back to a ceiling. A verdict
    // that isn't backed by the selected printer's own declared limit is
    // worse than none (CLAUDE.md).
    set('s-zrate', zr.toFixed(1) + ' mm/s (limit unknown)');
    zrateEl.classList.remove('state-danger');
  }
  set('s-time', d.estTime || '--');            // d.estTime is the server's own figure for a generated file
  set('s-risk', d.riskyCount != null ? d.riskyCount.toLocaleString() : '--');
  document.getElementById('s-risk').classList.toggle('state-warn', !!d.riskyCount);
  // Legend labels are owned by updateLegend so they stay correct in every
  // colour mode (height z-range vs overhang angle scale vs hidden for plain).
  updateLegend(document.getElementById('t-colormode').value, d);
}

// ---- sparkline ------------------------------------------------------------
// Offscreen canvas holds the static chart bitmap; cursor is drawn on the
// visible canvas on top of a blitted copy each setProgress call.
let sparkOffscreen = null;

const SPARK_FLOW_MAX_REF = 17;    // melt-ceiling reference line at 17 mm^3/s
const SPARK_BUCKETS = 600;
const SPARK_BG = 'rgba(30,33,36,0.85)';  // tracks --surface (#1e2124)
const SPARK_LINE_COL = '#5a8aff';
const SPARK_FILL_COL = 'rgba(47,107,255,0.18)';
const SPARK_REF_COL = '#ffb454';  // mirrors --warn in style.css (safety-state color, not decoration)
const SPARK_CURSOR_COL = 'rgba(255,255,255,0.75)';

function buildSparkline(d) {
  const canvas = document.getElementById('spark');
  if (!canvas) return;
  const W = canvas.offsetWidth || canvas.parentElement.clientWidth || 400;
  const H = 26;
  canvas.width = W;
  canvas.height = H;

  const nSeg = d.segFlow.length;
  if (nSeg === 0) { sparkOffscreen = null; return; }

  // Downsample to SPARK_BUCKETS: take max flow in each bucket.
  const nb = Math.min(SPARK_BUCKETS, nSeg);
  const buckets = new Float32Array(nb);
  for (let s = 0; s < nSeg; s++) {
    const bi = Math.floor(s / nSeg * nb);
    const v = d.segFlow[s] || 0;
    if (v > buckets[bi]) buckets[bi] = v;
  }

  // Find max flow for vertical scale (at least 2x the ref line so ref is visible).
  let maxFlow = 0;
  for (let i = 0; i < nb; i++) if (buckets[i] > maxFlow) maxFlow = buckets[i];
  maxFlow = Math.max(maxFlow, SPARK_FLOW_MAX_REF * 1.2, 1);

  // Draw to an offscreen canvas so we can blit + cursor cheaply.
  const off = document.createElement('canvas');
  off.width = W; off.height = H;
  const ctx = off.getContext('2d');

  // Background.
  ctx.fillStyle = SPARK_BG;
  ctx.fillRect(0, 0, W, H);

  // Reference line at SPARK_FLOW_MAX_REF mm^3/s.
  const refY = H - (SPARK_FLOW_MAX_REF / maxFlow) * H;
  ctx.strokeStyle = SPARK_REF_COL;
  ctx.lineWidth = 1;
  ctx.setLineDash([3, 3]);
  ctx.beginPath();
  ctx.moveTo(0, refY);
  ctx.lineTo(W, refY);
  ctx.stroke();
  ctx.setLineDash([]);

  // Filled area.
  ctx.beginPath();
  ctx.moveTo(0, H);
  for (let i = 0; i < nb; i++) {
    const px = (i / nb) * W;
    const py = H - (buckets[i] / maxFlow) * H;
    if (i === 0) ctx.lineTo(px, py); else ctx.lineTo(px, py);
  }
  ctx.lineTo(W, H);
  ctx.closePath();
  ctx.fillStyle = SPARK_FILL_COL;
  ctx.fill();

  // Line on top.
  ctx.beginPath();
  ctx.strokeStyle = SPARK_LINE_COL;
  ctx.lineWidth = 1.5;
  for (let i = 0; i < nb; i++) {
    const px = (i / nb) * W;
    const py = H - (buckets[i] / maxFlow) * H;
    if (i === 0) ctx.moveTo(px, py); else ctx.lineTo(px, py);
  }
  ctx.stroke();

  sparkOffscreen = off;
  // Draw the initial state (progress = 1 = fully done).
  drawSparkCursor(progress);
}

// Blit the offscreen sparkline and overlay a cursor line at the given progress.
function drawSparkCursor(p) {
  const canvas = document.getElementById('spark');
  if (!canvas || !sparkOffscreen) return;
  const W = canvas.width, H = canvas.height;
  if (W === 0 || H === 0) return;
  const ctx = canvas.getContext('2d');
  ctx.drawImage(sparkOffscreen, 0, 0);
  // Cursor line.
  const cx = Math.round(p * W);
  ctx.strokeStyle = SPARK_CURSOR_COL;
  ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.moveTo(cx, 0);
  ctx.lineTo(cx, H);
  ctx.stroke();
}

// Seek on sparkline click/drag -- same fraction math as the scrub slider.
function sparkSeek(e) {
  const canvas = document.getElementById('spark');
  if (!canvas) return;
  const rect = canvas.getBoundingClientRect();
  const frac = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
  stopPlay();
  setProgress(frac);
}

{
  const spark = document.getElementById('spark');
  let draggingSpark = false;
  spark.addEventListener('mousedown', e => { draggingSpark = true; sparkSeek(e); });
  window.addEventListener('mousemove', e => { if (draggingSpark) sparkSeek(e); });
  window.addEventListener('mouseup', () => { draggingSpark = false; });
}

// ---- telemetry card collapse (persisted across reloads) -------------------
{
  const TM_KEY = 'telemetry-collapsed';
  const card = document.getElementById('telemetry-card');
  const toggleBtn = document.getElementById('telemetry-toggle');
  function setTelemetryCollapsed(collapsed) {
    card.classList.toggle('collapsed', collapsed);
    toggleBtn.setAttribute('aria-expanded', String(!collapsed));
  }
  // Closed on a small screen, where it would cover the print. A choice is kept.
  const kept = localStorage.getItem(TM_KEY);
  setTelemetryCollapsed(kept === null ? window.innerWidth <= 900 : kept === '1');
  toggleBtn.addEventListener('click', () => {
    const c = !card.classList.contains('collapsed');
    setTelemetryCollapsed(c);
    localStorage.setItem(TM_KEY, c ? '1' : '0');
  });
}

// Which layer is under the mouse on the strip or the slider: words only, so it
// costs no drawing. The strip runs over the moves, the slider over the time.
{
  const tip = document.getElementById('tl-hover');
  const bar = document.getElementById('tl-wrap');
  const over = (id, seg) => {
    const e = document.getElementById(id);
    e.addEventListener('pointermove', ev => {
      if (!tip || !lastData || !animSeg || cuts.length < 2) return;
      const r = e.getBoundingClientRect();
      const s = Math.min(animSeg - 1, Math.max(0, seg(Math.min(1, Math.max(0, (ev.clientX - r.left) / r.width)))));
      let n = 1;
      while (n < cuts.length - 1 && cuts[n] <= s) n++;
      tip.textContent = 'Layer ' + n + ' of ' + (cuts.length - 1) + ', Z ' + extArr[s * 6 + 4].toFixed(1) + ' mm';
      tip.style.display = 'block';
      const b = bar.getBoundingClientRect(), half = tip.offsetWidth / 2;
      tip.style.left = Math.min(b.width - half, Math.max(half, ev.clientX - b.left)) + 'px';
    });
    e.addEventListener('pointerleave', () => { if (tip) tip.style.display = 'none'; });
  };
  over('spark', f => Math.floor(f * animSeg));
  over('scrub', f => timeToSegIndex(lastData.segT, f * lastData.segT[lastData.segT.length - 1]));
}

let lastData = null;
let cuts = [0];   // extrude-segment indices at each spiral-turn boundary (+ the end)

// ---- staged load overlay ---------------------------------------------------
// load() below runs several O(extrude segments) passes back to back
// (parseGcode -> computeRiskFlags -> computeOverhang -> buildGeometry). On a
// large file each one can take seconds, and with nothing on screen to say so
// a frozen tab looks exactly like a crash. This overlay names the current
// stage; loadYield() below hands control back to the browser between stages
// so that label actually paints before the next heavy pass blocks the thread.
// Built as a plain DOM node with inline styles (same pattern as
// showGcodeTitle's #gcode-title) rather than a stylesheet class. Tokens are
// read through var() -- they inherit from :root here like anywhere else -- and
// deliberately avoid --ok/--warn/--danger/--accent-purple, which are reserved
// to other subsystems.
let loadOverlayEl = null, loadOverlayStageEl = null, loadOverlayFileEl = null;
function showLoadOverlay(name) {
  if (uxc) { uxc.reading('Reading the file', name); return; }
  if (!loadOverlayEl) {
    loadOverlayEl = document.createElement('div');
    loadOverlayEl.id = 'load-overlay';
    loadOverlayEl.style.cssText =
      'position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;' +
      'justify-content:center;gap:6px;background:rgba(23,25,27,0.82);' +
      'color:var(--ink);font-family:var(--font-ui);z-index:8;pointer-events:none;text-align:center;';
    loadOverlayStageEl = document.createElement('div');
    loadOverlayStageEl.id = 'load-overlay-stage';
    loadOverlayStageEl.style.cssText = 'font-size:14px;font-weight:600;';
    loadOverlayFileEl = document.createElement('div');
    loadOverlayFileEl.id = 'load-overlay-file';
    loadOverlayFileEl.style.cssText =
      'font-size:12px;font-weight:400;opacity:0.72;max-width:70%;overflow:hidden;' +
      'text-overflow:ellipsis;white-space:nowrap;';
    loadOverlayEl.appendChild(loadOverlayStageEl);
    loadOverlayEl.appendChild(loadOverlayFileEl);
    wrap.appendChild(loadOverlayEl);
  }
  loadOverlayFileEl.textContent = name;
  loadOverlayEl.style.display = 'flex';
}
function setLoadStage(text) {
  if (uxc) { uxc.reading(text); return; }
  if (loadOverlayStageEl) loadOverlayStageEl.textContent = text;
}
function hideLoadOverlay() {
  if (uxc) uxc.readDone();
  if (loadOverlayEl) loadOverlayEl.style.display = 'none';
}
// Yield to the browser and guarantee at least one paint has happened before
// resuming. A single requestAnimationFrame callback runs BEFORE that frame's
// paint, so it alone does not guarantee the label update is on screen yet --
// the standard double-rAF idiom does: the first rAF fires at the start of the
// next frame (paint follows), and the second rAF (scheduled from inside the
// first) cannot fire until the frame after that, i.e. after the paint has
// happened.
//
// Measured while testing this: Chrome can suspend rAF ENTIRELY for a hidden
// or backgrounded tab (a user alt-tabbing away mid-load, or an occluded
// window), and a pure double-rAF wait then never resolves -- the load just
// hangs forever instead of freezing for seconds, which is worse than the bug
// this was meant to fix. A setTimeout fallback races it: on a visible tab it
// never fires (the rAFs win in well under 200ms), so the paint guarantee
// above still holds; on a hidden tab it guarantees forward progress anyway,
// just without that guarantee -- which is fine, because there is nothing to
// paint for the user to see until the tab is visible again regardless.
function loadYield() {
  return new Promise(resolve => {
    let done = false;
    const finish = () => { if (!done) { done = true; resolve(); } };
    requestAnimationFrame(() => requestAnimationFrame(finish));
    setTimeout(finish, 200);
  });
}

// opts.bed      [x, y] bed size the file was made for; default: the selected printer
// opts.stay     keep the current mode (a DANGER result must stay on its warning)
// opts.generated  this app just made it: keep the user's view, and unless it
//                 has to stay on a warning, let the print build itself up once
// opts.estTime  the server's print time in seconds; it knows the printer's own
//               limits, computeEstTime() only knows the Trident's
let loadSeq = 0;
async function load(name, text, opts) {
  const mine = ++loadSeq;               // a newer file or result takes over at the next pause
  showLoadOverlay(name);
  try {
    // Cheap upfront count for the parse-stage label; a single split() is
    // negligible next to the per-line regex work parseGcode does below.
    const totalLines = text.split('\n').length;
    setLoadStage(`Reading the file (${totalLines.toLocaleString()} lines)`);
    await loadYield();
    if (mine !== loadSeq) return;
    const bed = opts && opts.bed;
    fileBed = bed && bed[0] > 0 && bed[1] > 0 ? [bed[0] / 2, bed[1] / 2] : designBed();
    const parsed = parseGcode(text);      // heavy: O(lines)
    if (!parsed.extrudeCount && !(opts && opts.generated)) {   // nothing to show; keep what is open
      const say = name + ' has no printing moves in it, so it was not opened.';
      if (window.UX && window.UX.toast) window.UX.toast(say); else alert(say);
      return;
    }

    setLoadStage('Looking for moves in mid-air');
    await loadYield();
    if (mine !== loadSeq) return;
    const riskFlags = computeRiskFlags(parsed.ext, parsed.extrudeCount);   // heavy: O(segments)
    let riskyCount = 0;
    for (let i = 0; i < riskFlags.length; i++) riskyCount += riskFlags[i];

    setLoadStage('Looking for steep overhangs');
    await loadYield();
    if (mine !== loadSeq) return;
    const overhang = computeOverhang(parsed.ext, parsed.extrudeCount);    // heavy: O(segments)

    setLoadStage('Drawing the print');
    await loadYield();
    if (mine !== loadSeq) return;
    parsed.riskFlags = riskFlags;
    parsed.riskyCount = riskyCount;
    parsed.overhang = overhang;
    if (opts && opts.estTime > 0) {
      parsed.estTime = fmtTime(opts.estTime);
      // The playback clock runs on the same estimate, or two times would be shown.
      const total = parsed.segT[parsed.segT.length - 1];
      if (total > 0) for (let i = 0; i < parsed.segT.length; i++) parsed.segT[i] *= opts.estTime / total;
    }
    lastData = parsed;
    window.__lastData = lastData;          // automation/debug hook, same convention as __camera/__controls
    cuts = computeTurns(lastData);           // turn boundaries (used for banding + stepping)
    window.__cuts = cuts;                  // automation/debug hook, same convention as __camera/__controls
    buildGeometry(lastData); showStats(name, lastData);   // heavy: O(segments)
    measureReload();                       // new model: any old measurement is meaningless
    // A file was loaded (dropped, picked, or generated) - show the viewer mode.
    // This happens BEFORE the canvas chrome appears and before fitView(),
    // because switching mode is what reveals that chrome now: visibility is
    // syncCanvasChromeForMode()'s decision alone. load() used to show the
    // strip, the telemetry card and the has-timeline class by hand, which is
    // how they survived into Design mode -- two places setting them, only one
    // ever clearing them.
    const made = !!(opts && opts.generated);
    if (uxc) uxc.finish();
    holdRender(() => {                     // one picture, not one per line below
      if (window.setAppMode && !(opts && opts.stay)) window.setAppMode('viewer');
      syncCanvasChromeForMode();           // also covers designer.js being absent
      stopPlay(); setProgress(1);          // start fully drawn
      if (viewerModeActive() && !(made && userView && modelInView())) fitView(true, made && viewFramed);
      viewFramed = viewFramed || viewerModeActive();
      fitOnShow = !viewerModeActive();     // a risky result stays in Design; frame it when it is looked at
      if (uxc) uxc.loaded(name, lastData, made);
      if (made && !opts.stay && viewerModeActive() && uxc && animSeg > 0) {
        uxc.tween('build', { ms: 1500, weight: animSeg * 10, step: e => setProgress(e) });
      }
    });
    // Build the sparkline after layout settles (offsetWidth needs a rendered frame).
    requestAnimationFrame(() => { buildSparkline(lastData); drawSparkCursor(1); });
  } finally {
    // Always clears, success or failure -- a stuck overlay would be worse
    // than the freeze it replaces (looks like a hang forever, not just once).
    if (mine === loadSeq) hideLoadOverlay();
  }
}

// Detect spiral-turn boundaries directly from Z height: in vase/spiral mode
// layer_height IS "mm of Z rise per one XY revolution" by construction, so
// crossing each layer_height multiple is exactly one turn -- no need to
// unwrap the path's XY angle about a rotation centre at all.
//
// This replaces an earlier angle-unwrap approach (about a bounding-box
// centroid, offset by the viewer's own hardcoded BED_X/BED_Y since it
// renders every printer on one generic plate) that quietly assumed the
// print has a single, stable rotation centre. A leaning or heavily
// asymmetric print does not: its footprint can sprawl far past its actual
// cross-section, so the assumed centre landed nowhere near the true axis,
// the angle stopped winding monotonically, and the whole print collapsed
// to a single detected "turn" -- exactly the failure that made Emphasize
// layers render as one flat colour with no visible layer lines. Z always
// climbs monotonically once per revolution regardless of any XY lean.
function computeTurns(d) {
  const extCol = d.extCol, nSeg = extCol.length / 2;
  const lh = Math.max((d.meta && d.meta.layerHeight) || 0.3, 1e-6);
  const out = [0]; let last = 0;
  for (let s = 0; s < nSeg; s++) {
    const t = Math.floor((extCol[s * 2] - d.minz) / lh);
    if (t > last) { last = t; out.push(s); }
  }
  out.push(nSeg);            // final boundary = end of print
  return out;
}
// Test/automation hooks so the path + playback can be driven programmatically.
window.loadGcode = load;
window.__camera = camera;   // camera access for automation/tests
window.__controls = controls;   // OrbitControls access for automation/tests (freeze regression checks)
window.__segColor = (s) => {           // brightness (sum of rgb) of segment s
  if (!pathObj || !pathObj.instanceColor) return null;
  const a = pathObj.instanceColor;
  return +(a.getX(s) + a.getY(s) + a.getZ(s)).toFixed(3);
};
window.__previewState = () => ({
  animSeg,
  progress: +progress.toFixed(4),
  drawnSegs: pathObj ? pathObj.count : null,
  nozzleVisible: nozzle.visible,
  nozzlePos: nozzle.visible ? nozzle.position.toArray().map(v => +v.toFixed(1)) : null,
  // Segment count of the blue DRAFT preview currently on the bed (0 = none).
  // Distinct from drawnSegs above, which counts generated G-code. Exposed so a
  // test can tell "the draft is on screen" from "the canvas is empty", which
  // is the whole difference the session-restore prompt turns on.
  draftSegments: previewPositions ? previewPositions.length / 6 : 0,
  riskyCount: lastData ? lastData.riskyCount : null,
  estTime: lastData ? lastData.estTime : null,
  telemetry: {
    speed: document.getElementById('tm-speed')?.textContent,
    flow: document.getElementById('tm-flow')?.textContent,
    layerHeight: document.getElementById('tm-lh')?.textContent,
    lineWidth: document.getElementById('tm-lw')?.textContent
  },
});

// ---- print-process playback ------------------------------------------------
// `progress` (0..1 over extrude segments) stays the master variable that every
// downstream consumer (instance reveal, nozzle marker, sparkline cursor,
// telemetry lookup) reads -- unchanged from before. `playT` is a parallel
// clock in seconds along lastData.segT, kept in sync here.
//
// `fromClock` is true only when playLoop calls this: the play loop already
// advanced playT itself (a continuous clock) and computed the matching
// segment index k via binary search, so resyncing playT = segT[k] here would
// snap the clock backward to the start of segment k every single frame --
// for any segment whose duration exceeds one animation frame (typical at low
// speedMult, or on coarse/slow moves) that snap-back would out-race the next
// frame's dt*speedMult increment and playback would stall. Every OTHER
// progress-setter (scrub, sparkline seek, per-turn stepping, Home/End, load)
// only knows a target segment fraction, not a time, so those DO resync playT
// from segT[k] -- that direction is safe and idempotent (segT[k] is exactly
// the time timeToSegIndex would map back to k).
function setProgress(p, fromClock) {
  progress = Math.min(1, Math.max(0, p));
  let k = 0;
  if (animSeg > 0) k = Math.round(progress * animSeg);
  if (pathObj && animSeg > 0) {
    pathObj.count = k;                              // reveal only printed segments
    if (k > 0 && progress < 1) {
      const i = (k - 1) * 6 + 3;                            // end of last drawn segment
      nozzle.position.set(extArr[i], extArr[i + 1], extArr[i + 2]);
      nozzle.visible = true;
    } else {
      nozzle.visible = false;                         // hide at 0% and when finished
    }
  }
  const segT = lastData && lastData.segT;
  const total = (segT && segT.length) ? segT[segT.length - 1] : 0;
  if (!fromClock) playT = (segT && segT.length) ? segT[Math.min(k, segT.length - 1)] : 0;
  document.getElementById('play').disabled = !(total > 0);

  // The nozzle's own height at the end of the last drawn move, not a share of
  // the total: moves are not spread evenly over the height.
  const z = extArr && k > 0 ? extArr[(k - 1) * 6 + 4] : (lastData ? lastData.minz : 0);
  let layerHtml = '';
  if (cuts && cuts.length > 1) {
    const tot = cuts.length - 1;
    const cur = Math.min(tot, cuts.filter(c => c <= k).length);
    // Turn/revolution counter gets visual primacy -- per-spiral-turn stepping
    // (arrow keys) is this tool's signature playback mode.
    layerHtml = ` &middot; <span class="turn-count">L${cur}/${tot}</span>`;
  }
  // Elapsed/total print time is strictly more informative than a bare percent
  // (e.g. "4:12 / 17:30" tells you how long the real print has left); fall
  // back to percent only when there's no usable timeline (zero extrude
  // segments) to avoid a div-by-zero readout.
  const timeHtml = total > 0
    ? ` &middot; ${fmtClock(playT)} / ${fmtClock(total)}`
    : ` &middot; ${Math.round(progress * 100)}%`;
  document.getElementById('tl-read').innerHTML =
    `Z ${z.toFixed(1)}mm${layerHtml}${timeHtml}`;
  // Scrub bar now maps to TIME fraction, not segment fraction, so dragging
  // feels uniform in time regardless of how segment density varies.
  const timeFrac = total > 0 ? Math.min(1, playT / total) : progress;
  document.getElementById('scrub').value = Math.round(timeFrac * 1000);
  updateTelemetry(k, z);
  drawSparkCursor(progress);
  render();
}

// Live telemetry HUD -- reflects the move under the playhead.
function updateTelemetry(k, z) {
  if (!lastData) return;
  const seg = Math.min(Math.max(k - 1, 0), (lastData.segSpeed.length - 1));
  const spd = lastData.segSpeed[seg] ?? 0;
  const flow = lastData.segFlow[seg] ?? 0;
  const set = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
  set('tm-speed', spd ? spd.toFixed(0) + ' mm/s' : '--');
  const flowWarn = flow > 17 ? ' !' : '';   // 17 mm^3/s ~ typical melt ceiling
  set('tm-flow', flow ? flow.toFixed(1) + ' mm\u00b3/s' + flowWarn : '--');
  const tmFlowEl = document.getElementById('tm-flow');
  if (tmFlowEl) tmFlowEl.classList.toggle('state-danger', flow > 17);
  // Fan min/max are whole-print constants (actual M106 range in the loaded
  // file, not a per-segment value) -- set once here rather than looked up
  // per playhead position, same way meta.lineWidth/layerHeight/nozzle are.
  set('tm-fan-min', lastData.minFan != null ? Math.round(lastData.minFan * 100) + '%' : '--');
  set('tm-fan-max', lastData.maxFan != null ? Math.round(lastData.maxFan * 100) + '%' : '--');
  set('tm-z', z.toFixed(2) + ' mm');
  set('tm-lh', lastData.meta.layerHeight != null ? lastData.meta.layerHeight.toFixed(2) + ' mm' : '--');
  set('tm-lw', lastData.meta.lineWidth != null ? lastData.meta.lineWidth.toFixed(2) + ' mm' : '--');
  set('tm-nz', lastData.meta.nozzle != null ? lastData.meta.nozzle.toFixed(2) + ' mm' : '--');
  set('tm-temp', lastData.meta.nozzleTemp != null ? Math.round(lastData.meta.nozzleTemp) + ' \u00b0C' : '--');
}
const PLAY_ICON = '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path fill="currentColor" d="M4 2.5v11l9-5.5z"/></svg>';
const PAUSE_ICON = '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path fill="currentColor" d="M3.5 2.5h3v11h-3zM9.5 2.5h3v11h-3z"/></svg>';
let playShown = null;
function updatePlayBtn() {
  if (playShown === playing) return;
  playShown = playing;
  const b = document.getElementById('play');
  b.innerHTML = playing ? PAUSE_ICON : PLAY_ICON;
  b.setAttribute('aria-label', playing ? 'Pause' : 'Play');
  b.title = playing ? 'Pause (space)' : 'Play (space)';
}
updatePlayBtn();
function stopPlay() { playing = false; if (uxc) uxc.drop('build'); updatePlayBtn(); }
let _lastT = 0;
function playLoop(t) {
  if (!playing) return;
  if (!_lastT) _lastT = t; const dt = (t - _lastT) / 1000; _lastT = t;
  const segT = lastData && lastData.segT;
  const total = (segT && segT.length) ? segT[segT.length - 1] : 0;
  if (total <= 0 || animSeg <= 0) { stopPlay(); return; }   // guard: zero-extrude-segment file
  playT = Math.min(total, playT + dt * speedMult);
  const k = timeToSegIndex(segT, playT);
  setProgress(k / animSeg, true);          // fromClock: don't snap playT back to segT[k]
  if (playT >= total) { stopPlay(); return; }
  requestAnimationFrame(playLoop);
}
document.getElementById('play').addEventListener('click', () => {
  if (playing) { stopPlay(); return; }
  const segT = lastData && lastData.segT;
  const total = (segT && segT.length) ? segT[segT.length - 1] : 0;
  if (total <= 0) return;                    // guard: nothing to play
  if (progress >= 1) { progress = 0; playT = 0; } // replay from the start
  playing = true; _lastT = 0; updatePlayBtn(); requestAnimationFrame(playLoop);
});
document.getElementById('scrub').addEventListener('input', e => {
  stopPlay();
  const segT = lastData && lastData.segT;
  const total = (segT && segT.length) ? segT[segT.length - 1] : 0;
  if (total > 0) {
    // Scrub bar is a time fraction now: derive playT directly from it (more
    // precise than round-tripping through a segment index) and pass
    // fromClock so setProgress doesn't re-snap it to segT[k].
    playT = (e.target.value / 1000) * total;
    const k = timeToSegIndex(segT, playT);
    setProgress(animSeg > 0 ? k / animSeg : 0, true);
  } else {
    setProgress(e.target.value / 1000);
  }
});
document.getElementById('speed').addEventListener('change', e => { speedMult = parseFloat(e.target.value); });

// ---- per-layer (per-turn) stepping ----------------------------------------
function stepLayer(dir) {
  if (cuts.length < 2 || !animSeg) return;
  stopPlay();
  const k = Math.round(progress * animSeg);
  const to = dir > 0 ? cuts.find(c => c > k) : cuts.filter(c => c < k).pop();
  setProgress(to === undefined ? (dir > 0 ? 1 : 0) : to / animSeg);
}
window.stepLayer = stepLayer;   // automation hook

// ---- global-shortcut guards -------------------------------------------------
// Every window-level shortcut in this file has to answer the same two
// questions before it fires, and each one used to answer them differently.
// That is not cosmetic: these handlers call preventDefault(), so a missed
// case does not merely fire the shortcut, it SWALLOWS the keystroke.
//
// TEXTAREA was the missing case. The printer-import modal edits start/end
// G-code in #pm-start-gcode / #pm-end-gcode, which are textareas, not inputs
// -- so hand-typing "G1 F3000" lost the space to play/pause and the F to
// fit-view, and what got saved was "G1F3000". Start G-code is the one blob of
// text in this app that goes to the machine unedited, which makes a silently
// dropped character a hardware problem, not a typo.
function typingInField(e) {
  const el = e.target;
  if (!el) return false;
  const tag = el.tagName;
  return tag === 'INPUT' || tag === 'SELECT' || tag === 'TEXTAREA' ||
    el.isContentEditable === true;
}

// Playback shortcuts belong to the G-code viewer, not to the design form.
// The old guard tested #tl-wrap's inline display, which reads as "a file is
// loaded" but never as "the viewer is on screen": #tl-wrap lives in
// #canvas-wrap, outside BOTH mode panels, so load() reveals it once and
// nothing hides it again. After one generate, space/arrows/Home/End stayed
// armed over the whole design form for the rest of the session.
function viewerModeActive() {
  const p = document.getElementById('mode-viewer');
  return !!(p && p.classList.contains('active'));
}
window.addEventListener('keydown', e => {
  if (typingInField(e)) return;
  if (!viewerModeActive()) return;
  if (document.getElementById('tl-wrap').style.display === 'none') return;
  if (e.key === 'ArrowRight' || e.key === 'ArrowUp') { stepLayer(1); e.preventDefault(); }
  else if (e.key === 'ArrowLeft' || e.key === 'ArrowDown') { stepLayer(-1); e.preventDefault(); }
  else if (e.key === 'Home') { setProgress(0); e.preventDefault(); }
  else if (e.key === 'End') { setProgress(1); e.preventDefault(); }
  else if (e.key === ' ') {
    // On a focused button space presses that button, not Play.
    if (e.target.closest && e.target.closest('button, a[href], summary, [role="button"], [role="radio"]')) return;
    document.getElementById('play').click(); e.preventDefault();
  }
});

// ---- file input -----------------------------------------------------------
const fileInput = document.getElementById('file');
document.getElementById('drop').addEventListener('click', () => fileInput.click());
document.getElementById('drop').addEventListener('keydown', e => {
  if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); fileInput.click(); }
});
let openSeq = 0;                        // two files in a row: the one asked for last is shown
function openFile(f) {
  const mine = ++openSeq;
  if (/\.(stl|trident|json)$/i.test(f.name)) {   // a design or a model: the Import button's job
    const input = document.getElementById('load-design-file'), dt = new DataTransfer();
    if (window.setAppMode) window.setAppMode('design');
    dt.items.add(f);
    input.files = dt.files;
    input.dispatchEvent(new Event('change'));
    return;
  }
  f.text().then(t => { if (mine === openSeq) load(f.name, t); });
}
fileInput.addEventListener('change', e => {
  const f = e.target.files[0];
  e.target.value = '';                  // or the same file, changed on disk, could not be opened again
  if (f) openFile(f);
});
['dragenter', 'dragover'].forEach(ev => window.addEventListener(ev, e => { e.preventDefault(); document.getElementById('drop').classList.add('hot'); }));
['dragleave', 'drop'].forEach(ev => window.addEventListener(ev, e => { e.preventDefault(); document.getElementById('drop').classList.remove('hot'); }));
window.addEventListener('drop', e => { const f = e.dataTransfer.files[0]; if (f) openFile(f); });

// ---- toggles --------------------------------------------------------------
document.getElementById('t-colormode').addEventListener('change', () => { if (lastData) { buildGeometry(lastData); setProgress(progress); } else { updateLegend(document.getElementById('t-colormode').value, null); } });
updateLegend(document.getElementById('t-colormode').value, null); // Sync initial state
document.getElementById('t-xray').addEventListener('change', () => { applyXray(); render(); });
document.getElementById('t-bands').addEventListener('change', () => { if (lastData) { buildGeometry(lastData); setProgress(progress); } });
document.getElementById('t-risk').addEventListener('change', () => { if (lastData) { buildGeometry(lastData); setProgress(progress); } });
document.getElementById('t-travel').addEventListener('change', e => { if (travelObj) { travelObj.visible = e.target.checked; render(); } });
document.getElementById('t-bed').addEventListener('change', e => { bedGroup.visible = e.target.checked; render(); });
document.getElementById('t-printer').addEventListener('change', e => { printerGroup.visible = e.target.checked; render(); });
document.getElementById('fit-view').addEventListener('click', () => fitView());
renderer.domElement.addEventListener('dblclick', () => {
  if (measureOn || cageHover >= 0 || !controls.enabled) return;     // those clicks are for the tool
  fitView();
});
window.addEventListener('keydown', e => {
  if (typingInField(e)) return;
  if ((e.key === 'f' || e.key === 'F') && !e.ctrlKey && !e.metaKey) { fitView(); e.preventDefault(); }
});
controls.autoRotateSpeed = 1.2;
document.getElementById('t-spin').addEventListener('change', e => { controls.autoRotate = e.target.checked; if (e.target.checked) spinLoop(); });

// ---- on-demand rendering --------------------------------------------------
// Render only when something changes (orbit, resize, load, toggle). Keeps the
// page idle when nothing moves -- lighter on the GPU and lets screenshots settle.
let renderHeld = 0, renderWanted = false;
function holdRender(fn) {
  renderHeld++;
  try { fn(); } finally { renderHeld--; }
  if (!renderHeld && renderWanted) render();
}
let drawCount = 0;
window.__drawCount = () => drawCount;   // debug/test hook
function render() {
  if (renderHeld) { renderWanted = true; return; }
  renderWanted = false;
  // Fade the bed plate when the camera is below the print surface so the
  // model stays visible when orbiting to a floor-up view. X-ray view also
  // dims the bed so the see-through toolpath reads clearly against it.
  if (window.__bedMats) {
    const below = camera.position.y < 2;
    const op = xrayOn ? 0.12 : (below ? 0.12 : 0.95);
    for (const m of window.__bedMats) m.opacity = op;
  }
  renderer.render(scene, camera);
  drawCount++;
  // Measure tool's floating value tag is a DOM node, so it has to be
  // re-projected after every camera change. Read off `window` (same idiom as
  // __bedMats above) because render() runs once during module init, before the
  // measure section further down has initialised its bindings.
  if (window.__measureSync) window.__measureSync();
  // Same for the shape cage's drag readout -- a DOM node pinned to a handle,
  // so it has to be re-projected whenever the camera moves. Read off `window`
  // for the same TDZ reason as __measureSync above.
  if (window.__cageSync) window.__cageSync();
  // Zone Overrides' on-model mm height labels -- same DOM-tracks-a-3D-point
  // reprojection idiom, same TDZ reason (defined further down this file).
  if (window.__zoneLabelSync) window.__zoneLabelSync();
  // Orientation cube tracks the main camera every frame this renders --
  // see the comment on navSyncCamera() further down for why this is a
  // window.__* hook rather than a direct call (TDZ: that section is defined
  // after this function, and render() also runs once during module init).
  if (window.__navCubeSync) window.__navCubeSync();
}
function resize() {
  if (uxc) uxc.finish();
  const w = wrap.clientWidth, h = wrap.clientHeight;
  renderer.setSize(w, h); camera.aspect = w / h; camera.updateProjectionMatrix();
  // Rebuild sparkline if data is loaded (canvas width may have changed).
  if (lastData && sparkOffscreen) requestAnimationFrame(() => { buildSparkline(lastData); drawSparkCursor(progress); });
  render();
}
controls.addEventListener('change', render);
function spinLoop() {
  if (!controls.autoRotate) return;
  controls.update(); render();
  requestAnimationFrame(spinLoop);
}
window.addEventListener('resize', resize); resize();
render();
if (uxc) {
  const gl = renderer.getContext(), px = new Uint8Array(4);
  uxc.attach({
    hold(fn) { renderWanted = true; holdRender(fn); },
    flush() { gl.readPixels(0, 0, 1, 1, gl.RGBA, gl.UNSIGNED_BYTE, px); }
  });
}

// Expose resize so the panel splitter can trigger a viewport recalculation
// when the canvas area changes width (e.g. dragging the resizable splitter).
window.__viewerResize = resize;

// Debug/test hook: report which layer is currently shown (generated rainbow
// path vs the live blue draft) so automated checks can confirm the swap.
window.__viewFlags = function () {
  return {
    pathVisible: !!(pathObj && pathObj.visible),
    draftPresent: !!previewObj,
    draftLabel: previewLabel ? previewLabel.style.display : 'none'
  };
};

// Debug/test hook: the draft as drawn THIS frame, which may be on its way to
// the final one that __previewState and the measure tool report.
window.__draftShown = function () {
  if (!previewObj) return null;
  const a = shownArray(previewObj), n = a.length / 6;
  let r = 0;
  for (let i = 0; i < a.length; i += 3) r = Math.max(r, Math.hypot(a[i], a[i + 2]));
  return { radius: r, segs: Math.min(n, previewObj.geometry.instanceCount), all: n, opacity: previewObj.material.opacity, fading: !!draftFading };
};

// Debug/test hook: bucket the loaded path's per-segment colours so automated
// checks can confirm the active colour mode without pixel sampling. Reads the
// InstancedMesh's per-instance colour attribute (one RGB triple per segment).
window.__colorStats = function () {
  if (!pathObj || !pathObj.instanceColor) return null;
  const a = pathObj.instanceColor;
  const n = a.count;
  let green = 0, yellow = 0, red = 0, plain = 0, other = 0;
  for (let i = 0; i < n; i++) {
    const r = a.getX(i), g = a.getY(i), b = a.getZ(i);
    // Plain mode's beige filament. Warm (b below r) and light on all three
    // channels, which no viridis height stop and no overhang colour reaches:
    // viridis peaks yellow (b ~= 0.14) and the overhang ramp is green/yellow/
    // red, all far below b>0.6.
    if (r > 0.8 && g > 0.75 && b > 0.6 && b < r) plain++;
    else if (r < 0.4 && g > 0.55 && b < 0.35) green++;      // safe overhang
    else if (r > 0.7 && g > 0.6 && b < 0.35) yellow++;      // caution
    else if (r > 0.7 && g < 0.45 && b < 0.3) red++;         // steep/air
    else other++;
  }
  return {
    mode: document.getElementById('t-colormode').value,
    xray: !!(pathMat && pathMat.transparent),
    opacity: pathMat ? +pathMat.opacity.toFixed(2) : null,
    n, green, yellow, red, plain, other
  };
};

// ---- draft preview layer ----------------------------------------------------
// Shows an instant preview from generatePreview() while the user tweaks sliders.
// Visually distinct from the real G-code path: single accent colour, thinner.
let previewObj = null;
let previewSiteObj = null;
let previewLabel = null;
// The measure tool's Design-mode source: the same flat [x0,y0,z0,x1,y1,z1,...]
// world-space segment array showPreview() draws, plus its bounding box (kept
// alongside rather than recomputed per pick -- see measureRaySpan). Both null
// whenever there is no draft on screen.
let previewPositions = null;
let previewBounds = null;

// Disposes the drawn objects only -- NOT previewPositions/previewBounds, and
// NOT the measure-tool invalidation that goes with them. showPreview() uses
// this to clear the old draft's THREE objects a beat before it draws the new
// one; going through the public clearPreview() there would null
// previewPositions in between and read as "the draft is gone" to
// syncCanvasChromeForMode(), which would silently switch the measure tool off
// on every single slider tweak instead of just once when the draft actually
// ends.
//
// ``keepActiveCageDrag`` is passed by showPreview() (a REFRESH of the draft)
// and never by clearPreview() (a teardown of it) -- see the hideShapeCage
// call below for what it protects.
let draftFading = null;      // the draft before this one, while it fades out
let draftSeen = false;       // a draft has been on the plate before
function dropLines(o) { scene.remove(o); o.geometry.dispose(); o.material.dispose(); }
const shownArray = o => o.geometry.attributes.instanceStart.data.array;
// The old draft point by point against the new one, or null when the walls do
// not match. The solid base may differ (a wider vase has more base rings): its
// lines are paired by how far along the base they are.
function pairUp(old, positions, wallStart) {
  const from = shownArray(old), was = old.userData.wallStart;
  if (from.length === positions.length && was === wallStart) return from;
  if (from.length - was !== positions.length - wallStart) return null;
  const out = new Float32Array(positions);
  out.set(from.subarray(was), wallStart);
  const n = wallStart / 6, m = was / 6;
  if (m) for (let i = 0; i < n; i++) {
    const k = Math.floor(i / n * m) * 6;
    for (let j = 0; j < 6; j++) out[i * 6 + j] = from[k + j];
  }
  return out;
}
function sameNumbers(a, b) {
  for (let i = 0; i < a.length; i++) if (a[i] !== b[i]) return false;
  return true;
}

// Ease the picture from the old draft to the one just built. `old` is what was
// on screen, possibly half way through the last change.
function easeDraft(old, positions) {
  const now = previewObj, g = now.geometry, m = now.material, sites = previewSiteObj;
  const applied = uxc.takeApplied(), nSeg = positions.length / 6, full = m.opacity;
  const first = !draftSeen;
  draftSeen = true;
  const settle = () => { if (sites) sites.visible = true; now.frustumCulled = true; };
  if (uxc.pressed()) { if (old) dropLines(old); return; }     // a drag is followed directly
  let ms = applied ? 420 : 220, step = null, end = settle, weight = nSeg;
  const from = old && pairUp(old, positions, now.userData.wallStart);
  if (from) {
    const data = g.attributes.instanceStart.data, to = positions;
    dropLines(old); old = null;
    if (sameNumbers(from, to)) return;
    step = e => {
      const a = data.array;
      if (e >= 1) a.set(to); else for (let i = 0; i < a.length; i++) a[i] = from[i] + (to[i] - from[i]) * e;
      data.needsUpdate = true;
    };
  } else if (old || first || applied) {
    const grow = first || applied;               // up from the plate, the way it prints
    if (grow) ms = 560;
    if (old) { draftFading = old; weight += shownArray(old).length / 6; }
    const oldOp = old ? old.material.opacity : 0;
    step = e => {
      if (old) old.material.opacity = oldOp * (1 - e);
      if (grow) g.instanceCount = e >= 1 ? nSeg : Math.ceil(nSeg * e); else m.opacity = full * e;
    };
    end = () => {
      if (draftFading && draftFading === old) { dropLines(old); draftFading = null; }
      m.opacity = full; g.instanceCount = nSeg;
      settle();
    };
  }
  if (!step) return;
  now.frustumCulled = false;                     // its bounds are the final ones
  if (sites) sites.visible = false;
  uxc.tween('draft', { ms, weight, step, end });
  // A new object gets framed, from the side the user looks from. A changed
  // value never moves the camera.
  if ((applied || (first && !userView)) && !viewerModeActive()) { fitView(false, applied && viewFramed); viewFramed = true; }
}

function disposePreviewObjects(keepActiveCageDrag) {
  if (uxc) uxc.drop('draft');
  if (previewObj) {
    scene.remove(previewObj);
    previewObj.geometry.dispose();
    previewObj.material.dispose();
    previewObj = null;
  }
  if (previewSiteObj) {
    scene.remove(previewSiteObj);
    previewSiteObj.geometry.dispose();
    previewSiteObj.material.dispose();
    previewSiteObj = null;
  }
  // Imported-STL preview mesh (see "---- imported mesh preview ----" below):
  // torn down like previewObj/previewSiteObj above on every draft refresh --
  // but deliberately WITHOUT geometry.dispose()/material.dispose() here.
  // Those two are cheap to rebuild from scratch every ~100ms redraw (a
  // wave-profile line strip, a handful of site dots); an imported STL can be
  // up to 50 MB (MESH_MAX_MB, designer.js) and re-parsing + re-uploading its
  // GPU buffers on every slider tweak during a drag would stutter exactly
  // the interaction this feature exists to support. The geometry/material
  // are cached and reused (see meshBaseGeometry/meshBaseMaterial) until a
  // genuinely new upload replaces them or a real teardown -- clicking
  // "Clear mesh", which calls window.clearMeshBasePreview() -- disposes them
  // for real. showPreview() below re-adds this same Mesh wrapper from the
  // cached geometry every redraw, so it survives this teardown visually.
  if (meshPreviewObj) {
    scene.remove(meshPreviewObj);
    meshPreviewObj = null;
  }
  if (previewLabel) previewLabel.style.display = 'none';
  // NOT while a cage handle is being dragged. hideShapeCage() disposes every
  // handle and clears cageActive/__silDragActive as a failsafe, so the
  // debounced live preview (designer.js schedulePreview, 100ms) cancelled the
  // drag mid-press: the pointer was still down, but the handle no longer
  // existed, and the user had to release and grab the dot again to carry on.
  //
  // It surfaced at the [0.5, 1.5] clamp because that is where the pointer
  // naturally rests -- the handle stops following, the user hesitates, and a
  // pause longer than the debounce is all it takes. Any mid-drag pause did it.
  //
  // Keeping the group is safe, not merely convenient: the drag handler moves
  // the handles itself on every pointermove, and refreshShapeCage() already
  // declines to rebuild the cage while __silDragActive is set -- a guard that
  // only works if this call has not cleared the flag a moment earlier.
  // A teardown (clearPreview) passes no flag and still hides unconditionally.
  if (window.hideShapeCage && !(keepActiveCageDrag && cageActive)) window.hideShapeCage();
  // Restore the generated (rainbow) path that showPreview hid, so viewing the
  // G-code again brings it back. Travels follow their own toggle.
  if (pathObj) pathObj.visible = true;
  if (travelObj) travelObj.visible = document.getElementById('t-travel').checked;
  // Restore drop overlay only if no real gcode is loaded.
  if (!lastData) {
    var ov = document.getElementById('overlay');
    if (ov) ov.style.display = '';
  }
}

// One picture per new draft: the steps in here each ask for a redraw, and the
// old draft is still in the scene for some of them.
window.showPreview = function (positions) { holdRender(() => showDraft(positions)); };
function showDraft(positions) {
  // positions: Float32Array [x0,y0,z0, x1,y1,z1, ...]
  if (!positions || positions.length < 6) return;
  if (uxc) uxc.drop('draft');
  const oldDraft = uxc ? previewObj : null;      // taken over by easeDraft()
  if (oldDraft) previewObj = null;
  disposePreviewObjects(true);   // a refresh must not cancel a cage drag

  // Measure tool's Design-mode source array, plus its bounds for
  // measureRaySpan's slab test -- computed once here rather than per pick.
  previewPositions = positions;
  {
    let minx = Infinity, maxx = -Infinity, miny = Infinity, maxy = -Infinity, minz = Infinity, maxz = -Infinity;
    for (let i = 0; i < positions.length; i += 3) {
      const x = positions[i], y = positions[i + 1], z = positions[i + 2];
      if (x < minx) minx = x; if (x > maxx) maxx = x;
      if (y < miny) miny = y; if (y > maxy) maxy = y;
      if (z < minz) minz = z; if (z > maxz) maxz = z;
    }
    previewBounds = { minx, maxx, miny, maxy, minz, maxz };
  }

  const nSeg = positions.length / 6;
  // Base colour: semi-transparent accent blue, lerped toward each Zone
  // Override band's OWN colour (window.__zonePreviewBands, published by
  // preview_math.js's generatePreview in world-Y mm, carries each band's
  // palette slot `ci`) -- the highlight fades in and out across the same
  // blend ramp the print itself will use, so the 3-D view shows the ramp,
  // not just a hard-edged band.
  //
  // Overlap (v2): weights are SUMMED across bands, then rescaled by
  // max(1, sum) -- mirroring spiral_path()'s own texture-crossfade
  // normalization exactly (paths.py), so what the model shows here is the
  // same blend the printer will actually make. Two fully-overlapping bands
  // therefore mix 50/50, not one hiding the other.
  const cols = new Float32Array(nSeg * 6);   // 2 vertices * 3 rgb per segment
  const zoneBands = window.__zonePreviewBands;
  const inertBands = window.__zoneInertBands;
  const paletteRGB = ZONE_PALETTE.map(function (c) {
    return [((c >> 16) & 0xff) / 255, ((c >> 8) & 0xff) / 255, (c & 0xff) / 255];
  });
  for (let i = 0; i < nSeg; i++) {
    const base = i * 6;
    let r = 0.30, g = 0.76, b = 1.00;
    let activeHit = false;
    const needY = (zoneBands && zoneBands.length) || (inertBands && inertBands.length);
    const ymid = needY ? (positions[base + 1] + positions[base + 4]) / 2 : 0;
    if (zoneBands && zoneBands.length) {
      let wsum = 0;
      const ws = new Array(zoneBands.length);
      for (let bi = 0; bi < zoneBands.length; bi++) {
        const band = zoneBands[bi];
        let bw = 0;
        if (ymid > band.y0 && ymid < band.y1) {
          bw = 1;
          const bl = band.b;
          if (bl > 0) {
            if (ymid < band.y0 + bl) bw = (ymid - band.y0) / bl;
            else if (ymid > band.y1 - bl) bw = (band.y1 - ymid) / bl;
          }
        }
        ws[bi] = bw;
        wsum += bw;
      }
      if (wsum > 0) {
        const norm = Math.max(1, wsum);
        let zr = 0, zg = 0, zb = 0, wtot = 0;
        for (let bi = 0; bi < zoneBands.length; bi++) {
          const wn = ws[bi] / norm;
          if (wn <= 0) continue;
          const pal = paletteRGB[((zoneBands[bi].ci % paletteRGB.length) + paletteRGB.length) % paletteRGB.length];
          zr += pal[0] * wn; zg += pal[1] * wn; zb += pal[2] * wn;
          wtot += wn;
        }
        if (wtot > 0) {
          // ZONE_TINT_BOOST only scales how far this segment travels toward
          // the already-normalized blend colour (zr/wtot etc) -- it never
          // touches ws[]/wsum/norm, so the max(1,sum) overlap-safety proof
          // (two fully-overlapping bands mix 50/50, never double-strength)
          // holds exactly as before. Clamped to 1 so a boosted plateau still
          // can't overshoot the pure palette colour.
          const mix = Math.min(1, wtot * ZONE_TINT_BOOST);
          r += (zr / wtot - r) * mix; g += (zg / wtot - g) * mix; b += (zb / wtot - b) * mix;
          activeHit = true;
        }
      }
    }
    // Inert zones (enabled, placed, but overriding nothing) get a flat,
    // hard-edged, dimmed fill across their whole band -- deliberately NOT
    // the ramped active-zone look, so a zone that changes nothing about the
    // print can never be mistaken for one that does. Skipped wherever an
    // active band already tinted this segment.
    if (!activeHit && inertBands && inertBands.length) {
      for (let bi = 0; bi < inertBands.length; bi++) {
        const band = inertBands[bi];
        if (ymid > band.y0 && ymid < band.y1) {
          const pal = paletteRGB[((band.ci % paletteRGB.length) + paletteRGB.length) % paletteRGB.length];
          r += (pal[0] - r) * ZONE_INERT_DIM; g += (pal[1] - g) * ZONE_INERT_DIM; b += (pal[2] - b) * ZONE_INERT_DIM;
          break;
        }
      }
    }
    cols[base] = r; cols[base + 1] = g; cols[base + 2] = b;
    cols[base + 3] = r; cols[base + 4] = g; cols[base + 5] = b;
  }

  const g = new LineSegmentsGeometry();
  g.setPositions(uxc ? new Float32Array(positions) : positions);   // easing moves the copy, never the data
  g.setColors(cols);
  const mat = new LineMaterial({
    vertexColors: true,
    worldUnits: true,
    linewidth: 0.25,          // thinner than the real bead (~0.45)
    transparent: true,
    opacity: 0.65
  });
  mat.resolution.set(wrap.clientWidth || 1, wrap.clientHeight || 1);
  previewObj = new LineSegments2(g, mat);
  previewObj.computeLineDistances();
  const wall = window.__previewWallStart;
  previewObj.userData.wallStart = wall > 0 && wall < positions.length ? wall : 0;
  scene.add(previewObj);

  // Site dots (loop-fabric hanging-loop markers), if the design has them.
  const siteDots = window.__sitePreviewSites;
  if (siteDots && siteDots.length >= 3) {
    const bg = new THREE.BufferGeometry();
    bg.setAttribute('position', new THREE.Float32BufferAttribute(siteDots, 3));
    const bmat = new THREE.PointsMaterial({
      size: 1.6,
      sizeAttenuation: true,
      color: 0xffc24c,
      transparent: true,
      opacity: 0.9
    });
    previewSiteObj = new THREE.Points(bg, bmat);
    scene.add(previewSiteObj);
  }

  // "Draft preview" label -- top-right, clear of the telemetry card (which
  // owns the top-left corner) at any telemetry collapsed/expanded state.
  if (!previewLabel) {
    previewLabel = document.createElement('div');
    previewLabel.className = 'draft-preview-label';
    previewLabel.textContent = 'Draft preview';
    wrap.appendChild(previewLabel);
  }
  previewLabel.style.display = 'block';

  // Hide the "drop gcode" overlay while the draft preview is visible.
  var ov = document.getElementById('overlay');
  if (ov) ov.style.display = 'none';

  // Hide any previously-generated (rainbow) path so the live blue draft is
  // clearly visible while the user is designing — the generated path is
  // opaque and would otherwise occlude the thin draft line. It is restored
  // by clearPreview() when the user views the generated G-code again.
  if (pathObj) pathObj.visible = false;
  if (travelObj) travelObj.visible = false;
  nozzle.visible = false;

  // The shape just changed under the measure tool: its Design-mode pick grid
  // was built from the previous draft and any in-progress pick pointed at a
  // vertex that no longer exists. syncCanvasChromeForMode() drops both (see
  // its own comment) and reveals the rail the first time Design mode has
  // something to measure.
  syncCanvasChromeForMode();

  // Re-add the imported-STL preview mesh (if one is loaded) from its cached,
  // already-parsed geometry -- disposePreviewObjects() above just removed
  // the previous wrapper. No-op when no mesh is loaded (meshBaseGeometry is
  // null). See "---- imported mesh preview ----" below.
  _rebuildMeshPreviewObj();

  render();
  if (uxc) easeDraft(oldDraft, positions);
}

window.clearPreview = function () {
  disposePreviewObjects();
  // The draft the measure tool was reading from in Design mode is gone.
  // syncCanvasChromeForMode() drops its pick grid and any in-progress pick
  // (see its own comment) and hides the rail if there is nothing left to
  // measure -- it just needs previewPositions cleared first so it sees that.
  previewPositions = null;
  previewBounds = null;
  syncCanvasChromeForMode();
  render();
};

// ---- imported mesh preview (Design tab draft: the user's own uploaded STL) -
// The parametric draft above (generatePreview/showPreview, preview_math.js)
// never drew an uploaded mesh at all -- reported as "i couldnt see my file on
// the bed". This draws the ACTUAL uploaded triangles as a solid THREE.Mesh on
// the bed, via designer.js's window.setMeshBasePreview(arrayBuffer, opts),
// called after a successful /api/upload_mesh, on every mesh-scale edit, and
// whenever the selected printer's bed centre changes (designer.js's
// refreshMeshBasePreview()). Placement mirrors EXACTLY what the server does
// for both the mesh-hybrid planar base (trident_gcode/hybrid.py's
// build_mesh_hybrid_print, "3. Placement" comment) and mesh-texture mode: the
// scaled mesh's XY bounding-box midpoint centred on the bed, minz dropped to
// 0. Uses the /api/upload_mesh response's own server-computed `bounds`
// (designer.js passes boundsMin/boundsMax straight through) rather than a
// second client-side bbox derivation, which could drift from the server's
// and lie about where the mesh actually sits.
//
// Colour: terracotta, not the draft's own accent blue or --cage's amber
// (viewer/style.css's reserved-token ledger) -- MESH_COLOR mirrors --mesh in
// style.css. Keep the two in step.
const MESH_COLOR = 0xd4622a;
const stlLoader = new STLLoader();
let meshBaseGeometry = null;     // parsed once per upload/replace (see disposePreviewObjects's comment on why this is NOT torn down every draft refresh)
let meshBaseMaterial = null;
let meshBaseWorldPos = null;     // {x,y,z}, world-space, set by setMeshBasePreview()
let meshBaseScale = 1;
let meshBaseSourceBuffer = null; // identity check: same ArrayBuffer -> skip re-parsing
let meshPreviewObj = null;       // the live Mesh in the scene; rebuilt every draft refresh from the cached geometry above

// Raw (unscaled, printer-frame, UNTRANSLATED) triangle data + bounds, cached
// alongside meshBaseGeometry above for window.getMeshTopContour() below --
// see that function's own comment for why the seam ring needs a true planar
// slice rather than anything Three.js's own surface Raycaster can answer.
// Rebuilt only when the source ArrayBuffer changes (same guard as the THREE
// geometry above), never on a scale/blend-height/blend-intensity edit -- the
// triangle data itself never changes, only the uniform scale multiplying it.
let meshBaseRawTris = null;      // [[[x,y,z],[x,y,z],[x,y,z]], ...] raw file mm
let meshBaseRawBoundsMin = null; // [x,y,z] raw file mm, server-computed (opts.boundsMin)
let meshBaseRawBoundsMax = null; // [x,y,z] raw file mm, server-computed (opts.boundsMax)

// designer.js calls this after a successful /api/upload_mesh (with the
// upload's own raw ArrayBuffer and the response's `bounds`), on every mesh
// scale-input edit, and whenever the selected printer's bed centre changes.
// `opts`:
//   boundsMin/boundsMax  [x,y,z], server-computed, UNSCALED raw mesh bounds
//   scale        mesh_base_scale / mesh_texture's own `scale` (uniform, from
//                the mesh's own origin -- mirrors trident_gcode/hybrid.py's
//                _scaled: v * k, NOT a scale about the bbox centre)
//   bedCx/bedCy  selected printer's bed centre in PRINTER mm (designer.js's
//                design.bed_center, the same profile-aware value
//                preview_math.js's BED_CX/BED_CY carry -- NOT this file's
//                own hardcoded BED_X/BED_Y, which stays a fixed 235x235
//                regardless of printer; see the derivation below)
window.setMeshBasePreview = function (arrayBuffer, opts) {
  if (!arrayBuffer || !opts || !opts.boundsMin || !opts.boundsMax) return;
  if (arrayBuffer !== meshBaseSourceBuffer) {
    let geom;
    try { geom = stlLoader.parse(arrayBuffer); }
    catch (e) { return; } // malformed buffer -- /api/upload_mesh already validated the file server-side
    // Extract raw (printer-frame, unrotated) triangles BEFORE the render
    // geometry below gets baked into world axes -- window.getMeshTopContour()
    // needs the mesh in the same (x,y,z) convention trident_gcode/mesh.py's
    // slice_segments() and profile_stack.py's mesh_xy_midpoint() use, so the
    // ported slice math can mirror them directly with no axis juggling.
    meshBaseRawTris = _extractRawTriangles(geom);
    meshBaseRawBoundsMin = [opts.boundsMin[0], opts.boundsMin[1], opts.boundsMin[2]];
    meshBaseRawBoundsMax = [opts.boundsMax[0], opts.boundsMax[1], opts.boundsMax[2]];
    // Bake the printer->world axis remap into the geometry ONCE (see this
    // file's "---- bed ----" comment above): rotating -90deg about X sends a
    // raw STL vertex (x,y,z) -> (x, z, -y) -- printer X -> world X, printer
    // Z -> world Y (up), printer Y -> world Z (NEGATED, the same negation
    // that comment and parseGcode() both require to keep the basis
    // right-handed, or a chiral shape like an xy_twist would preview
    // mirrored). Re-baking on every scale/bed-centre update would be
    // pointless -- neither changes the triangle data, only the uniform
    // mesh.scale/position applied below.
    geom.rotateX(-Math.PI / 2);
    if (meshBaseGeometry) meshBaseGeometry.dispose();
    meshBaseGeometry = geom;
    meshBaseSourceBuffer = arrayBuffer;
    if (!meshBaseMaterial) {
      meshBaseMaterial = new THREE.MeshStandardMaterial({
        color: MESH_COLOR, roughness: 0.85, metalness: 0.05,
        side: THREE.DoubleSide, flatShading: true
      });
    }
  }

  const k = (typeof opts.scale === 'number' && isFinite(opts.scale) && opts.scale > 0) ? opts.scale : 1.0;
  const bMin = opts.boundsMin, bMax = opts.boundsMax;
  // Scaled bounding-box midpoint and dropped minz -- build_mesh_hybrid_print's
  // own "1. Uniform scale" then "3. Placement" order (scale first, from the
  // mesh's own origin, THEN measure the midpoint of the now-scaled bounds).
  const mx = k * (bMin[0] + bMax[0]) / 2;
  const my = k * (bMin[1] + bMax[1]) / 2;
  const minzScaled = k * bMin[2];
  const bedCx = (typeof opts.bedCx === 'number' && isFinite(opts.bedCx)) ? opts.bedCx : 117.5;
  const bedCy = (typeof opts.bedCy === 'number' && isFinite(opts.bedCy)) ? opts.bedCy : 117.5;

  // 1. Placement, mirroring hybrid.py's own dx/dy/dz exactly: translate so
  //    the scaled bbox midpoint sits at the SELECTED printer's bed centre,
  //    and minz -> 0.
  const printerShiftX = bedCx - mx, printerShiftY = bedCy - my, printerShiftZ = -minzScaled;
  // 2. Printer -> world, applied to that shift (this file's own "---- bed
  //    ----" comment: origin shifted so bed centre sits at world origin,
  //    i.e. world = printer - bedCentre; Z axis negated). bedCx/bedCy cancel
  //    out of the result by construction -- step 1 moves the mesh TO this
  //    same bed centre, step 2 moves the WORLD origin back to it -- so the
  //    mesh's own bbox midpoint always lands at world (0, *, 0), exactly
  //    like the parametric draft (preview_math.js's generatePreview, which
  //    is ALSO unconditionally centred at world origin), whichever printer
  //    is selected. Threaded through explicitly rather than pre-cancelled to
  //    a bare -mx/my so a future change to either bed-centring rule stays
  //    visible here instead of silently drifting the two apart again.
  meshBaseScale = k;
  meshBaseWorldPos = {
    x: printerShiftX - bedCx,
    y: printerShiftZ,
    z: bedCy - printerShiftY
  };

  _rebuildMeshPreviewObj();
  render();
};

// True teardown -- disposes the cached geometry/material for real, unlike
// disposePreviewObjects()'s per-draft-refresh removal above. Called only by
// designer.js's "Clear mesh" button handler.
window.clearMeshBasePreview = function () {
  if (meshPreviewObj) { scene.remove(meshPreviewObj); meshPreviewObj = null; }
  if (meshBaseGeometry) { meshBaseGeometry.dispose(); meshBaseGeometry = null; }
  if (meshBaseMaterial) { meshBaseMaterial.dispose(); meshBaseMaterial = null; }
  meshBaseWorldPos = null;
  meshBaseScale = 1;
  meshBaseSourceBuffer = null;
  meshBaseRawTris = null;
  meshBaseRawBoundsMin = null;
  meshBaseRawBoundsMax = null;
  render();
};

// Non-indexed [[x,y,z],[x,y,z],[x,y,z]] triangle list from a freshly-parsed
// STLLoader geometry, straight off its position attribute (STL has no
// meaningful shared vertices, but handle an indexed geometry defensively
// anyway -- nothing guarantees STLLoader never produces one).
function _extractRawTriangles(geom) {
  const pos = geom.attributes.position;
  const idx = geom.index;
  const tris = [];
  const nTris = idx ? (idx.count / 3) : (pos.count / 3);
  for (let t = 0; t < nTris; t++) {
    const tri = [];
    for (let v = 0; v < 3; v++) {
      const vi = idx ? idx.getX(t * 3 + v) : (t * 3 + v);
      tri.push([pos.getX(vi), pos.getY(vi), pos.getZ(vi)]);
    }
    tris.push(tri);
  }
  return tris;
}

// ---------------------------------------------------------------------------
// window.getMeshTopContour(): live-preview port of trident_gcode/profile_
// stack.py's top_contour_from_mesh() + mesh_xy_midpoint(), and of hybrid.py's
// build_mesh_hybrid_print() seam-height derivation. Called by preview_math.js
// (generatePreview()) whenever a mesh is loaded as the planar base, so the
// draft can show the SAME seam the server will actually cut -- see the
// "Design tab draft preview never drew the mesh base" fix this belongs to.
//
// This is deliberately a faithful geometric port, not an approximation: a
// raycast against the mesh's rendered SURFACE (e.g. THREE.Raycaster) answers
// a different question (where the outer skin sits at a given XY) than a true
// planar cross-section, and would silently mislead near any overhang, boss,
// or non-convex rim on the mount -- exactly the kind of feature this whole
// codebase exists to preserve rather than approximate away.
//
// Returns null if no mesh is loaded. Otherwise returns
//   { achievedBaseHeightMm, ring }
// where achievedBaseHeightMm mirrors hybrid.py's `achieved_base_height =
// mesh_height` (the SCALED mesh's own maxz-minz) -- the caller needs this
// even when `ring` comes back null, to still position the wall on top of the
// base (Part A of this fix) even if the seam-blend ring itself (Part B)
// could not be computed. `ring` is `points_per_turn` [x,y] pairs in the
// mesh's own origin-centred frame, in SCALED real mm (matching the units the
// parametric preview's own rings already use) -- or null when the live
// cross-section does not meet the same requirements the server enforces (one
// unambiguous outer boundary -- holes fully inside it are fine, a second,
// separate island is not -- star-convex about the mesh's own bbox XY
// midpoint): a live preview must degrade gracefully on an in-progress/
// invalid edit, never throw, so every failure path below returns ring: null
// rather than raising.

// _polygon_area(loop) (trident_gcode/mesh.py) -- shoelace formula, signed
// (sign only used to compare magnitudes here, never to enforce winding: the
// downstream star-convexity/ray-radius checks are winding-agnostic).
function _polygonArea2D(loop) {
  let a = 0;
  const n = loop.length;
  for (let i = 0; i < n; i++) {
    const [x0, y0] = loop[i], [x1, y1] = loop[(i + 1) % n];
    a += x0 * y1 - x1 * y0;
  }
  return a / 2.0;
}

// _point_in_polygon(pt, poly) (trident_gcode/mesh.py) -- ray-casting
// containment test, same edge convention (points exactly on an edge are
// undefined, matching the Python docstring).
function _pointInPolygon2D(pt, poly) {
  const x = pt[0], y = pt[1];
  let inside = false;
  const n = poly.length;
  for (let i = 0; i < n; i++) {
    const [x0, y0] = poly[i], [x1, y1] = poly[(i + 1) % n];
    if ((y0 > y) !== (y1 > y)) {
      const xint = x0 + (y - y0) * (x1 - x0) / (y1 - y0);
      if (x < xint) inside = !inside;
    }
  }
  return inside;
}

// One cross-section, at one RAW (unscaled) Z, resampled to `pointsPerTurn`
// [x, y] pairs in SCALED mm about the mesh's own bbox XY midpoint -- or null
// on any of the bail-outs documented on getMeshTopContour above (no
// crossing, a genuine second island, a non-star-convex outline, the ray
// origin sitting on the outline).
//
// Factored out of getMeshTopContour so the whole-stack slicer
// (getMeshContourStack, below it) runs the SAME geometry rather than a
// second, subtly-different copy -- the two modes have to agree about what a
// cross-section of this mesh is, or the draft contradicts itself depending
// on which radio is selected.
function _meshRingAtRawZ(targetZRaw, pointsPerTurn, k) {
  if (!meshBaseRawTris || !meshBaseRawBoundsMin || !meshBaseRawBoundsMax) return null;

  // ---- mesh_xy_midpoint(tris): raw bbox XY midpoint, the ray origin -------
  const ox = (meshBaseRawBoundsMin[0] + meshBaseRawBoundsMax[0]) / 2.0;
  const oy = (meshBaseRawBoundsMin[1] + meshBaseRawBoundsMax[1]) / 2.0;

  // ---- slice_segments(tris, h): every triangle edge crossing z=h ---------
  const segs = [];
  for (let i = 0; i < meshBaseRawTris.length; i++) {
    const tri = meshBaseRawTris[i];
    const hits = [];
    for (let e = 0; e < 3; e++) {
      const p0 = tri[e], p1 = tri[(e + 1) % 3];
      const below0 = p0[2] < targetZRaw, below1 = p1[2] < targetZRaw;
      if (below0 !== below1) {
        const t = (targetZRaw - p0[2]) / (p1[2] - p0[2]);
        hits.push([p0[0] + t * (p1[0] - p0[0]), p0[1] + t * (p1[1] - p0[1])]);
      }
    }
    if (hits.length === 2) segs.push(hits);
  }
  if (!segs.length) return null;

  // ---- stitch_loops(segs): connect endpoints into closed loops -----------
  const EPS = 1e-4;
  const key = (p) => Math.round(p[0] / EPS) + ',' + Math.round(p[1] / EPS);
  const endmap = new Map();
  segs.forEach((s, i) => {
    [s[0], s[1]].forEach((p) => {
      const kk = key(p);
      if (!endmap.has(kk)) endmap.set(kk, []);
      endmap.get(kk).push(i);
    });
  });
  const used = new Array(segs.length).fill(false);
  const loops = [];
  for (let start = 0; start < segs.length; start++) {
    if (used[start]) continue;
    used[start] = true;
    let [p, q] = segs[start];
    const loop = [p, q];
    let cur = q;
    const startKey = key(p);
    for (;;) {
      const k2 = key(cur);
      const bucket = endmap.get(k2) || [];
      let nxt = -1;
      for (const j of bucket) { if (!used[j]) { nxt = j; break; } }
      if (nxt < 0) break;
      used[nxt] = true;
      const [a, b] = segs[nxt];
      cur = (key(a) === k2) ? b : a;
      loop.push(cur);
      if (key(cur) === startKey) break;
    }
    if (loop.length >= 4) loops.push(loop);
  }
  if (!loops.length) return null;

  // ---- top_contour_from_mesh() step 1-2: pick the OUTER loop, tolerating --
  // ---- holes -- a mount with screw holes has one big outer boundary plus --
  // ---- several small loops fully CONTAINED in it, which is an explicitly --
  // ---- fine case (Orca slices the true solid, holes and all); only a loop
  // ---- that is NOT contained in the outer one (a genuine second island) is
  // ---- the ambiguous case that must bail out. Mirrors profile_stack.py's
  // ---- top_contour_from_mesh exactly, including its area_eps=0.01 sliver
  // ---- filter -- previously this bailed on ANY second loop at all, which
  // ---- silently broke the draft preview for every mesh with holes even
  // ---- though the real generator handled them fine.
  const AREA_EPS = 0.01;
  const areas = loops.map(_polygonArea2D);
  const absAreas = areas.map(Math.abs);
  const bigArea = Math.max.apply(null, absAreas);
  let outerIdx = 0;
  let kept = loops.map((lp, i) => i);
  if (bigArea > 0.0) {
    kept = loops.map((lp, i) => i).filter((i) => absAreas[i] >= AREA_EPS * bigArea);
    if (kept.length > 1) {
      outerIdx = kept.reduce((best, i) => (absAreas[i] > absAreas[best] ? i : best), kept[0]);
      for (const i of kept) {
        if (i === outerIdx) continue;
        if (!_pointInPolygon2D(loops[i][0], loops[outerIdx])) return null; // a genuine island -- ambiguous, bail
      }
    } else {
      outerIdx = kept.length ? kept[0] : 0;
    }
  }

  // ---- local = loop - origin, star-convexity about (0,0) -----------------
  const local = loops[outerIdx].map((p) => [p[0] - ox, p[1] - oy]);
  const n = local.length;
  // top_contour_from_mesh tests star-convexity about the RAY ORIGIN (0,0) in
  // this local frame, not the polygon's own centroid (see _is_star_convex's
  // docstring on why those can disagree) -- mirror that exactly, never
  // average `local` into a second center here.
  let total = 0;
  let signOk = true;
  for (let i = 0; i < n; i++) {
    const [x0, y0] = local[i];
    const [x1, y1] = local[(i + 1) % n];
    if ((x0 === 0 && y0 === 0) || (x1 === 0 && y1 === 0)) return null; // origin on the outline
    let d = Math.atan2(y1, x1) - Math.atan2(y0, x0);
    d = Math.atan2(Math.sin(d), Math.cos(d)); // wrap to [-pi, pi]
    total += d;
  }
  if (Math.abs(Math.abs(total) - 2.0 * Math.PI) > 1e-3) return null; // origin outside, or self-wraps
  const sweepSign = total >= 0 ? 1 : -1;
  for (let i = 0; i < n; i++) {
    const [x0, y0] = local[i];
    const [x1, y1] = local[(i + 1) % n];
    let d = Math.atan2(y1, x1) - Math.atan2(y0, x0);
    d = Math.atan2(Math.sin(d), Math.cos(d));
    if (sweepSign * d < -1e-6) { signOk = false; break; }
  }
  if (!signOk) return null;

  // ---- _ray_radius(local, theta), angle-resampled ------------------------
  const ring = [];
  for (let j = 0; j < pointsPerTurn; j++) {
    const theta = 2.0 * Math.PI * j / pointsPerTurn;
    const dx = Math.cos(theta), dy = Math.sin(theta);
    let best = null;
    for (let i = 0; i < n; i++) {
      const [ax, ay] = local[i];
      const [bx, by] = local[(i + 1) % n];
      const ex = bx - ax, ey = by - ay;
      const denom = dx * ey - dy * ex;
      if (denom === 0) continue;
      const u = (ax * dy - ay * dx) / denom;
      if (u < -1e-9 || u > 1.0 + 1e-9) continue;
      const s = (ax * ey - ay * ex) / denom;
      if (s > 0 && (best === null || s > best)) best = s;
    }
    if (best === null || !isFinite(best)) return null; // no crossing at this angle -- abandon the ring
    // Scale to real mm here (raw local units * mesh scale), matching the
    // units the parametric preview's own rings already use.
    ring.push([k * best * dx, k * best * dy]);
  }

  return ring;
}

window.getMeshTopContour = function (layerHeightMm, pointsPerTurn) {
  if (!meshBaseRawTris || !meshBaseRawBoundsMin || !meshBaseRawBoundsMax) return null;
  if (!(layerHeightMm > 0) || !isFinite(layerHeightMm)) return null;
  if (!(pointsPerTurn >= 3)) return null;

  const k = meshBaseScale;
  const rawMinZ = meshBaseRawBoundsMin[2], rawMaxZ = meshBaseRawBoundsMax[2];
  const meshHeightScaled = k * (rawMaxZ - rawMinZ);
  if (!(meshHeightScaled > 0) || !isFinite(meshHeightScaled)) return null;

  const result = { achievedBaseHeightMm: meshHeightScaled, ring: null };
  // hybrid.py's own floor: under two layers, there is no seam ring to slice
  // (and Generate itself will refuse the print) -- just skip the ring.
  if (meshHeightScaled < 2.0 * layerHeightMm) return result;

  // Same z hybrid.py's build_mesh_hybrid_print samples at: half a layer below
  // the mesh's own true top (SCALED mm, measured from the translated minz=0),
  // converted back to the RAW (unscaled) frame this cached triangle data is
  // still in.
  const targetZScaled = meshHeightScaled - layerHeightMm * 0.5;
  const targetZRaw = rawMinZ + targetZScaled / k;

  result.ring = _meshRingAtRawZ(targetZRaw, pointsPerTurn, k);
  return result;
};

// window.getMeshContourStack(): the "Texture the whole model" counterpart to
// getMeshTopContour() above. That one answers "where does the wall RESUME
// from" (one ring, at the mesh's top) for the planar-base mode; this one
// answers "what IS the wall" (every ring, bottom to top) for texture mode,
// which is a port of trident_gcode/profile_stack.py's stack_from_mesh().
//
// Why this exists: the draft preview used to draw the PARAMETRIC design
// (shape/radius/Height from the Design tab) even when a mesh was loaded as
// Texture the whole model -- but that mode replaces the wall outright with
// the mesh's own outline at the mesh's own height. A 64mm-wide, 5mm-tall
// mount previewed as a 60mm-tall cylinder and then generated as a 5mm disc:
// "the generated gcode is nowhere near what we seen in the draft preview".
// The preview now slices the same mesh the server will slice.
//
// Returns null when no mesh is loaded, else
//   { heightMm, layerCount, rings }
// where `heightMm` is the SCALED mesh height (what the print will actually
// be tall), and `rings[i]` is that layer's outline as `pointsPerTurn` [x, y]
// pairs in scaled mm about the mesh's own XY midpoint -- or null for a layer
// whose cross-section the live slicer could not resolve unambiguously (the
// same bail-outs getMeshTopContour documents). Callers interpolate across
// nulls; stack_from_mesh does the same thing server-side rather than
// dropping the layer and letting the stack drift out of index.
window.getMeshContourStack = function (layerHeightMm, pointsPerTurn) {
  if (!meshBaseRawTris || !meshBaseRawBoundsMin || !meshBaseRawBoundsMax) return null;
  if (!(layerHeightMm > 0) || !isFinite(layerHeightMm)) return null;
  if (!(pointsPerTurn >= 3)) return null;

  const k = meshBaseScale;
  const rawMinZ = meshBaseRawBoundsMin[2], rawMaxZ = meshBaseRawBoundsMax[2];
  const meshHeightScaled = k * (rawMaxZ - rawMinZ);
  if (!(meshHeightScaled > 0) || !isFinite(meshHeightScaled)) return null;

  // stack_from_mesh: n_layers = round(height / layer_height), sampled at
  // mid-layer heights. Capped here (and only here) because this runs on every
  // preview redraw in a browser, unlike the server's one-shot slice: a tall
  // mesh at a fine layer height would otherwise slice thousands of rings per
  // keystroke. Over the cap the rings are sampled evenly and the wall is
  // drawn through them -- a draft, at draft resolution.
  const MAX_PREVIEW_RINGS = 160;
  const trueLayers = Math.max(1, Math.round(meshHeightScaled / layerHeightMm));
  const layerCount = Math.min(trueLayers, MAX_PREVIEW_RINGS);

  const rings = [];
  for (let i = 0; i < layerCount; i++) {
    // Even sampling across the mesh's height: at or under the cap this is
    // exactly stack_from_mesh's (i + 0.5) * layer_height mid-layer ladder.
    const frac = (i + 0.5) / layerCount;
    const targetZRaw = rawMinZ + frac * (rawMaxZ - rawMinZ);
    rings.push(_meshRingAtRawZ(targetZRaw, pointsPerTurn, k));
  }
  return { heightMm: meshHeightScaled, layerCount: layerCount, rings: rings };
};

// Rebuilds the live Mesh wrapper from the cached geometry/material/placement
// -- called by setMeshBasePreview() above and by showPreview() below (after
// disposePreviewObjects() has just torn the previous wrapper down). A no-op
// whenever no mesh is loaded.
function _rebuildMeshPreviewObj() {
  if (meshPreviewObj) { scene.remove(meshPreviewObj); meshPreviewObj = null; }
  if (!meshBaseGeometry || !meshBaseMaterial || !meshBaseWorldPos) return;
  meshPreviewObj = new THREE.Mesh(meshBaseGeometry, meshBaseMaterial);
  meshPreviewObj.scale.setScalar(meshBaseScale);
  meshPreviewObj.position.set(meshBaseWorldPos.x, meshBaseWorldPos.y, meshBaseWorldPos.z);
  scene.add(meshPreviewObj);
}

// ---- shape cage (3D, draggable grid of points on the draft preview) --------
// A full N-row x M-col cage of orange spheres wrapped around the model that
// lets the user drag local radius bumps/dents directly on the 3D preview,
// mirrored two-way with design.cage (see designer.js refreshShapeCage).
//
// Picking is screen-space (cagePickAt), not a raycast against the tiny 1.6mm
// spheres -- a raycast miss used to fall straight through to OrbitControls
// and yank the view while the user was trying to grab a dot. Merely hovering
// a handle now suppresses the left-button orbit BEFORE the click happens
// (cageSetHoverLock), so a grab can never be mistaken for an orbit gesture.
// Wheel zoom and right-button pan deliberately keep working while hovering --
// see cageSetHoverLock for why that distinction matters.
//
// Freeze-safety: pointerdown is the only *drag-starting* listener on the
// renderer canvas -- pointermove/pointerup/pointercancel for an active drag
// live on `window` so a drag that ends with the mouse released outside the
// canvas (or the window losing focus) still terminates the drag and
// re-enables OrbitControls. `controls.enabled = false` is written in exactly
// one place (drag start) and restored on every exit: cageEndDrag(), window
// blur, and hideShapeCage(). The lighter hover-lock is released by those same
// three plus canvas pointerleave.
let cageGroup = null;            // THREE.Group holding spheres + wireframe
let cageSpheres = [];            // flat list of {mesh,i,j}, ordered i*cols+j
let cageRows = 0, cageCols = 0;
let cageBase = null;             // N x M base radii (mm, before cage scale)
let cageScales = null;           // N x M current cage scale values
let cageHeight = 0;
let cageDragCallback = null;     // onDrag(changes) -- changes = [{i,j,scale}, ...]
let cageActive = null;           // {i,j} of the handle being dragged, or null
let cageRowLines = [];           // THREE.Line per row (closed ring)
let cageColLines = [];           // THREE.Line per column (open polyline)
let cageHover = -1;              // index into cageSpheres currently hovered, or -1
let cageSelection = new Set();   // flat indices (i*cageCols+j) currently selected
let cageDragStart = null;        // [{idx,i,j,scale}, ...] snapshot at drag start
let cageDragAnchorScale = 0;     // starting scale of the actively-dragged handle
let cageRings = [];              // one camera-facing ring sprite per handle
let cageRingTex = null;          // shared ring texture, built once and cached
const CAGE_PICK_PX = 14;         // screen-space pick radius, in CSS pixels
// Ring sprite size in mm. Must leave clear dark space between the dot and the
// ring: at 6.5 the stroke landed 0.28mm off a hovered (2.16mm) dot, close
// enough that it blended into the dot's antialiased edge and read as an
// orange halo rather than a white ring. At 9.0 the stroke sits ~3.5mm out,
// about 1mm clear, while still fitting between adjacent handles on a small
// model (8 columns on a 10mm radius puts neighbours 7.9mm apart).
const CAGE_RING_MM = 9.0;
// Captured at module load, before any hover can have nulled it out.
const CAGE_LEFT_BUTTON = controls.mouseButtons.LEFT;
const cageRaycaster = new THREE.Raycaster();
const cagePointerNDC = new THREE.Vector2();
const cageDragPlane = new THREE.Plane();
const cageDragPoint = new THREE.Vector3();
const cageTangent = new THREE.Vector3();
const cageRadialDir = new THREE.Vector3();
let cageListenersBound = false;

function cageClamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }

function cageUpdatePointerNDC(e) {
  const rect = renderer.domElement.getBoundingClientRect();
  cagePointerNDC.x = ((e.clientX - rect.left) / rect.width) * 2 - 1;
  cagePointerNDC.y = -((e.clientY - rect.top) / rect.height) * 2 + 1;
}

// Screen-space proximity pick: returns the index into cageSpheres of the
// nearest handle within CAGE_PICK_PX of (clientX, clientY), or -1. Deliberately
// NOT a raycast against the handle geometry -- the spheres are 1.6mm, so a
// raycast miss by a pixel used to fall straight through to OrbitControls.
// Projection matches window.__cageDebug()'s screen-position math exactly.
// Ties (equal screen distance) break toward the handle nearer the camera.
function cagePickAt(clientX, clientY) {
  if (!cageSpheres.length) return -1;
  const rect = renderer.domElement.getBoundingClientRect();
  let best = -1, bestDist = Infinity, bestZ = Infinity;
  for (let k = 0; k < cageSpheres.length; k++) {
    const v = cageSpheres[k].mesh.position.clone().project(camera);
    if (v.z < -1 || v.z > 1) continue;   // behind the camera / clipped
    const sx = rect.left + (v.x + 1) / 2 * rect.width;
    const sy = rect.top + (1 - v.y) / 2 * rect.height;
    const dx = sx - clientX, dy = sy - clientY;
    const dist = Math.sqrt(dx * dx + dy * dy);
    if (dist > CAGE_PICK_PX) continue;
    if (dist < bestDist || (dist === bestDist && v.z < bestZ)) {
      best = k; bestDist = dist; bestZ = v.z;
    }
  }
  return best;
}

// White ring drawn around a selected handle, as a Sprite so it always faces
// the camera without any per-frame billboarding work.
//
// Selection needs its own channel. It was originally folded into the size
// bump, which made a selected dot and a hovered dot both 1.35x -- visually
// identical, so there was no way to tell "this is picked" from "the cursor
// happens to be here". The three states are now fully orthogonal:
//   colour = edited (red) / hovered (orange) / idle (amber)
//   size   = hovered
//   ring   = selected
// White is chosen deliberately: it is outside the amber/orange/red ramp, so
// it reads on all three dot colours and adds no new meaning to that ramp.
function cageRingTexture() {
  if (cageRingTex) return cageRingTex;
  const S = 128;
  const c = document.createElement('canvas');
  c.width = S; c.height = S;
  const g = c.getContext('2d');
  // Dark outer casing first, so the white ring keeps its edge even when it
  // passes over a bright amber dot or a pale part of the model behind it.
  g.strokeStyle = 'rgba(0,0,0,0.55)';
  g.lineWidth = 16;
  g.beginPath();
  g.arc(S / 2, S / 2, S / 2 - 14, 0, Math.PI * 2);
  g.stroke();
  g.strokeStyle = '#ffffff';
  g.lineWidth = 10;
  g.beginPath();
  g.arc(S / 2, S / 2, S / 2 - 14, 0, Math.PI * 2);
  g.stroke();
  // Cached for the page lifetime and shared by every ring; deliberately NOT
  // disposed in hideShapeCage, since the cage is shown/hidden repeatedly.
  cageRingTex = new THREE.CanvasTexture(c);
  // Tag it as sRGB so the white stays white through the renderer's colour
  // pipeline instead of being treated as linear data.
  if (THREE.SRGBColorSpace) cageRingTex.colorSpace = THREE.SRGBColorSpace;
  return cageRingTex;
}

// Walks every handle and sets its material color + mesh scale from its
// edited/hovered/selected state. Colour precedence is deliberately
// edited-over-hover: hovering an edited dot must not hide the fact that it
// is edited, so hover never overwrites the "you changed this" red. Hover is
// instead ALWAYS signalled by size instead, which stays legible on top of
// either colour. Selection is also signalled by size (additively), so a
// selected+hovered dot is visibly larger than either alone.
// These are three.js hex literals private to this subsystem, deliberately
// NOT the reserved CSS --danger/--warn safety tokens (see style.css) -- this
// red means "you edited this point", not "unsafe machine state".
function cageRestyle() {
  for (let k = 0; k < cageSpheres.length; k++) {
    const s = cageSpheres[k];
    const idx = s.i * cageCols + s.j;
    const scale = (cageScales && cageScales[s.i]) ? cageScales[s.i][s.j] : 1.0;
    const edited = Math.abs(scale - 1.0) > 1e-6;
    const hovered = (idx === cageHover);
    const selected = cageSelection.has(idx);
    const color = edited ? 0xe8443a : (hovered ? 0xff8c1a : 0xffc24c);
    s.mesh.material.color.setHex(color);
    // Size carries hover ONLY -- see cageRingTexture() for why selection is
    // not allowed to share this channel.
    s.mesh.scale.setScalar(hovered ? 1.35 : 1.0);
    const ring = cageRings[k];
    if (ring) {
      ring.visible = selected;
      // Handles move while dragging, so keep the ring pinned to its dot here
      // (cageRestyle runs on every drag move).
      const p = s.mesh.position;
      ring.position.set(p.x, p.y, p.z);
    }
  }
  if (typeof window.onCageSelectionChange === 'function') window.onCageSelectionChange(cageSelection.size);
}

// ---- cage drag readout ------------------------------------------------------
// A handle's whole meaning is a RADIUS SCALE, and a bare "1.10x" does not tell
// anyone how far anything actually moved -- 1.10x is 1.2 mm on a 12 mm waist
// and 4.8 mm at a 48 mm bulge. So the headline number is millimetres, signed,
// measured from the handle's ORIGINAL (undeformed, scale 1.0) position:
// positive is pushed out, negative is pulled in.
//
// It is the HANDLE's own radial displacement -- base_radius * (scale - 1),
// off the same cageBase the handle is drawn from -- so the number and the dot
// on screen can never disagree. On a circle that is also exactly how far the
// wall moves. On a lobed outline (star, squircle) the wall at that angle is
// shape(theta) times this, because designer.js builds cageBase from
// radius * silhouette without the lobe factor and the handles are placed the
// same way; reporting the wall figure instead would print a number the dot
// under it visibly contradicts.
//
// Measured from 1.0 rather than from wherever this particular press started,
// because that is the number that still means something after the mouse comes
// up: nudge a dot three times and it reads +3.0 mm, not +1.0 three times over.
// The per-press movement is still shown, on its own line, whenever the handle
// did NOT start this drag at its original position -- that is the only case
// where the two numbers differ and the distinction is worth the extra line.
let cageTagEl = null;
let cageTagIdx = -1;            // flat index the tag currently describes, or -1
const cageTagProj = new THREE.Vector3();

function cageOffsetMm(i, j, scale) {
  if (!cageBase || !cageBase[i]) return 0;
  return cageBase[i][j] * (scale - 1.0);
}

function cageFmtMm(mm) {
  // Explicit '+' so a bulge and a pinch are told apart at a glance; -0.00 is
  // an artefact of the sign of a rounded zero, never something to show.
  if (Math.abs(mm) < 0.005) return '0.00 mm';
  return (mm > 0 ? '+' : '') + mm.toFixed(2) + ' mm';
}

// Fills the tag for handle index `k`. `dragging` adds the facts that only
// exist mid-press: how many handles are moving together, and how far this
// press has moved them.
//
// Built as DOM nodes with textContent rather than an innerHTML string. Every
// value here is a locally computed number, so there is nothing to inject
// today -- but a tag that renders markup is one refactor away from being
// handed a name or a label, and this costs nothing now.
function cageFillTag(el, k, dragging) {
  const s = cageSpheres[k];
  const scale = (cageScales && cageScales[s.i]) ? cageScales[s.i][s.j] : 1.0;
  const meta = [scale.toFixed(2) + 'x'];
  // Naming the end of the range is the point: without it, a handle that has
  // stopped following the pointer looks broken rather than clamped.
  if (scale >= 1.5 - 1e-9) meta.push('max');
  else if (scale <= 0.5 + 1e-9) meta.push('min');
  if (dragging && cageDragStart && cageDragStart.length > 1) {
    meta.push(cageDragStart.length + ' pts');
  }

  const span = (cls, text) => {
    const n = document.createElement('span');
    if (cls) n.className = cls;
    n.textContent = text;
    return n;
  };
  el.textContent = '';
  el.appendChild(span('cage-tag-mm', cageFmtMm(cageOffsetMm(s.i, s.j, scale))));
  el.appendChild(document.createTextNode(' '));
  el.appendChild(span('cage-tag-meta', meta.join(', ')));
  if (dragging && Math.abs(cageDragAnchorScale - 1.0) > 1e-6) {
    const moved = cageOffsetMm(s.i, s.j, scale)
      - cageOffsetMm(s.i, s.j, cageDragAnchorScale);
    el.appendChild(span('cage-tag-delta', cageFmtMm(moved) + ' this drag'));
  }
}

function cageShowTag(k) {
  if (k < 0 || k >= cageSpheres.length) { cageHideTag(); return; }
  if (!cageTagEl) {
    cageTagEl = document.createElement('div');
    cageTagEl.className = 'cage-tag';
    wrap.appendChild(cageTagEl);
  }
  cageTagIdx = k;
  cageFillTag(cageTagEl, k, !!cageActive);
  cageSyncTag();
}

function cageHideTag() {
  cageTagIdx = -1;
  if (cageTagEl) cageTagEl.style.display = 'none';
}

// Re-projects the tag onto the handle it describes. Called from render() via
// window.__cageSync (same idiom as the measure tag) so it tracks orbit, zoom
// and resize -- hovering still allows wheel zoom, so the tag has to follow.
function cageSyncTag() {
  if (!cageTagEl) return;
  if (cageTagIdx < 0 || cageTagIdx >= cageSpheres.length) {
    cageTagEl.style.display = 'none';
    return;
  }
  cageTagProj.copy(cageSpheres[cageTagIdx].mesh.position).project(camera);
  if (cageTagProj.z < -1 || cageTagProj.z > 1) {
    cageTagEl.style.display = 'none';
    return;
  }
  cageTagEl.style.display = '';
  cageTagEl.style.left = ((cageTagProj.x + 1) / 2 * wrap.clientWidth) + 'px';
  cageTagEl.style.top = ((1 - cageTagProj.y) / 2 * wrap.clientHeight) + 'px';
}
window.__cageSync = cageSyncTag;

// Hover-lock. Suppresses ONLY the left-button orbit, by nulling OrbitControls'
// LEFT binding -- deliberately not `controls.enabled = false`, which would also
// kill wheel zoom and right-button pan. With 40 handles at a 14px pick radius
// the pointer rests on a dot constantly while just looking at the model, and
// having the scroll wheel go dead whenever that happened would be worse than
// the mis-grab this whole feature exists to fix. Left-drag is the grab gesture,
// so that is the only binding that has to yield.
// An actual in-progress drag still takes the full `controls.enabled = false`
// lock below -- that path is unchanged and proven.
function cageSetHoverLock(on) {
  controls.mouseButtons.LEFT = on ? null : CAGE_LEFT_BUTTON;
}

// Ends the current drag exactly the same way regardless of what triggered it
// (pointerup on window, pointercancel, or the window losing focus mid-drag).
// Controls always come back on; if the pointer is still resting on a handle the
// lighter hover-lock takes over from the full drag lock.
function cageEndDrag() {
  cageActive = null;
  cageDragStart = null;
  window.__silDragActive = false;
  controls.enabled = true;
  cageSetHoverLock(cageHover >= 0);
  // Releasing over the handle keeps its readout up (now without the
  // mid-press extras); releasing anywhere else drops it.
  if (cageHover >= 0) cageShowTag(cageHover); else cageHideTag();
  renderer.domElement.style.cursor =
    measureOn ? 'crosshair' : ((cageHover >= 0) ? 'pointer' : '');
}

function cageRebuildLines() {
  if (!cageGroup) return;
  for (let i = 0; i < cageRows; i++) {
    const line = cageRowLines[i];
    if (!line) continue;
    const pos = line.geometry.attributes.position;
    for (let j = 0; j < cageCols; j++) {
      const p = cageSpheres[i * cageCols + j].mesh.position;
      pos.setXYZ(j, p.x, p.y, p.z);
    }
    const first = cageSpheres[i * cageCols + 0].mesh.position;
    pos.setXYZ(cageCols, first.x, first.y, first.z);   // close the ring
    pos.needsUpdate = true;
  }
  for (let j = 0; j < cageCols; j++) {
    const line = cageColLines[j];
    if (!line) continue;
    const pos = line.geometry.attributes.position;
    for (let i = 0; i < cageRows; i++) {
      const p = cageSpheres[i * cageCols + j].mesh.position;
      pos.setXYZ(i, p.x, p.y, p.z);
    }
    pos.needsUpdate = true;
  }
}

// Distance from the axis, in the direction of a handle, of the point under the
// pointer. Null when the view looks along that plane.
function cagePointerDist(e, mesh) {
  const theta = mesh.userData.theta;
  // Tangent = d/dtheta of the handle's world position (cos t, ., -sin t),
  // i.e. (-sin t, ., -cos t) -- the world Z component carries the same
  // negation as the placement in showShapeCage. It is the drag plane's normal,
  // so the plane spans the radial direction and the vertical axis.
  cageTangent.set(-Math.sin(theta), 0, -Math.cos(theta));
  cageDragPlane.setFromNormalAndCoplanarPoint(cageTangent, mesh.position);
  cageUpdatePointerNDC(e);
  cageRaycaster.setFromCamera(cagePointerNDC, camera);
  if (!cageRaycaster.ray.intersectPlane(cageDragPlane, cageDragPoint)) return null;
  cageRadialDir.set(Math.cos(theta), 0, -Math.sin(theta));
  return cageDragPoint.dot(cageRadialDir);
}
let cageGrab = null;
let cageMissAt = null;               // an unmodified press on empty space

function cageBindListeners() {
  if (cageListenersBound) return;
  cageListenersBound = true;
  const canvas = renderer.domElement;

  // pointerdown stays on the canvas. Picking is screen-space (cagePickAt),
  // not a raycast -- see the comment on that function.
  canvas.addEventListener('pointerdown', function (e) {
    if (!cageSpheres.length) return;
    // The measure tool owns the left button while it is active. Without this
    // a click aimed at a measurement point would also land as "clicked empty
    // space" here and silently wipe the cage selection underneath.
    if (measureOn) return;
    // A Zone Overrides ring drag already owns the pointer -- mutual exclusion
    // is symmetric with zoneRingPickAt's own "cage wins ties" check below.
    if (zoneRingActive >= 0) return;
    // Left button only. Right-drag is OrbitControls' pan and middle is its
    // dolly; hijacking either to move a handle would make navigation
    // unpredictable exactly where the dots are densest.
    if (e.button !== 0) return;
    const hit = cagePickAt(e.clientX, e.clientY);

    // Multi-select modifier. Shift is accepted alongside ctrl/meta because
    // ctrl+click is unreliable in practice -- some platforms and input
    // devices re-map or swallow it (on macOS it is right-click emulation),
    // and when it is swallowed the click falls through to the plain-click
    // path, which REPLACES the selection and makes previously picked dots
    // silently vanish. Shift is never intercepted, so it is the dependable
    // path; both are documented in the panel hint.
    const addToSel = e.ctrlKey || e.metaKey || e.shiftKey;

    if (hit < 0) {
      // Missed every handle. A plain click (not an orbit: see the pointerup
      // below) clears the selection; a modified
      // click on empty space is a no-op (so a stray miss while multi-
      // selecting doesn't wipe the picks already made). Either way, do NOT
      // preventDefault -- let OrbitControls orbit normally.
      cageMissAt = addToSel ? null : [e.clientX, e.clientY];
      return;
    }

    const s = cageSpheres[hit];
    const idx = s.i * cageCols + s.j;

    if (addToSel) {
      // Toggle membership only -- never starts a drag.
      if (cageSelection.has(idx)) cageSelection.delete(idx); else cageSelection.add(idx);
      cageRestyle();
      render();
      e.preventDefault();
      return;
    }

    if (!cageSelection.has(idx)) {
      cageSelection.clear();
      cageSelection.add(idx);
    }

    // Snapshot every selected handle's starting scale so the whole group can
    // be dragged rigidly together (see the delta-clamp in the move handler).
    cageDragStart = [];
    cageSelection.forEach(function (fi) {
      const si = Math.floor(fi / cageCols), sj = fi % cageCols;
      const sc = (cageScales && cageScales[si]) ? cageScales[si][sj] : 1.0;
      cageDragStart.push({ idx: fi, i: si, j: sj, scale: sc });
    });
    cageDragAnchorScale = (cageScales && cageScales[s.i]) ? cageScales[s.i][s.j] : 1.0;
    cageActive = { i: s.i, j: s.j };
    // Taken hold of beside its centre, the handle keeps that distance: a click
    // must not move it. `live` once the pointer travelled more than a click does.
    const grab = cagePointerDist(e, s.mesh);
    cageGrab = {
      x: e.clientX, y: e.clientY, live: false,
      off: grab == null ? 0 : grab - cageBase[s.i][s.j] * cageDragAnchorScale
    };
    window.__silDragActive = true;
    controls.enabled = false;
    canvas.style.cursor = 'grabbing';
    cageShowTag(hit);        // readout follows the grabbed handle from the press
    e.preventDefault();
  });

  canvas.addEventListener('pointerup', function (e) {
    const at = cageMissAt;
    cageMissAt = null;
    if (!at || !cageSelection.size || Math.hypot(e.clientX - at[0], e.clientY - at[1]) > 4) return;
    cageSelection.clear();
    cageRestyle();
    render();
  });

  // Hover tracking lives on the canvas (not window) -- only cursor-over-
  // canvas should highlight/lock. Guarded so it only does work when the
  // hovered handle actually changes; pointermove fires constantly.
  canvas.addEventListener('pointermove', function (e) {
    if (cageActive) return;   // mid-drag: the window listener below owns this
    if (measureOn) return;    // measure tool owns hover + cursor while active
    const hit = cagePickAt(e.clientX, e.clientY);
    if (hit === cageHover) return;
    cageHover = hit;
    cageRestyle();
    // Hovering reads the same number the drag shows, so a handle's current
    // offset stays inspectable after the mouse comes up -- the red "edited"
    // dot says THAT it moved, this says by how much.
    if (cageHover >= 0) cageShowTag(cageHover); else cageHideTag();
    pointerLook();   // orbit is dead before the click lands
    render();
  });

  // Leaving the canvas clears hover and releases the hover-lock -- see the
  // freeze-safety note at the top of this section. Skipped mid-drag: dragging
  // a handle out past the canvas edge is normal, and the drag's own full lock
  // must stay in force until pointerup.
  canvas.addEventListener('pointerleave', function () {
    if (cageActive) return;
    if (cageHover < 0) return;   // nothing to clear; don't burn a render
    cageHover = -1;
    cageRestyle();
    cageHideTag();
    cageSetHoverLock(false);
    canvas.style.cursor = '';
    render();
  });

  // move/up/cancel + blur all live on window so releasing (or losing focus)
  // outside the canvas can never leave controls.enabled stuck at false.
  window.addEventListener('pointermove', function (e) {
    if (!cageActive) return;
    const i = cageActive.i, j = cageActive.j;
    const mesh = cageSpheres[i * cageCols + j].mesh;
    if (!cageGrab.live && Math.hypot(e.clientX - cageGrab.x, e.clientY - cageGrab.y) < 3) return;
    cageGrab.live = true;
    const at = cagePointerDist(e, mesh);
    if (at == null) return;   // ray near-parallel to the plane -- ignore this move
    const dist = at - cageGrab.off;
    const base = cageBase[i][j];
    const newScale = cageClamp(dist / base, 0.5, 1.5);

    // Move the whole selection together, but clamp the shared delta so no
    // selected handle would leave [0.5, 1.5] -- this keeps the group rigid
    // instead of letting handles pile up on the rail and silently distort
    // the group's relative shape.
    let delta = newScale - cageDragAnchorScale;
    let maxDelta = Infinity, minDelta = -Infinity;
    for (let k = 0; k < cageDragStart.length; k++) {
      maxDelta = Math.min(maxDelta, 1.5 - cageDragStart[k].scale);
      minDelta = Math.max(minDelta, 0.5 - cageDragStart[k].scale);
    }
    delta = Math.max(minDelta, Math.min(maxDelta, delta));

    const changes = [];
    for (let k = 0; k < cageDragStart.length; k++) {
      const st = cageDragStart[k];
      const s = st.scale + delta;
      if (cageScales && cageScales[st.i]) cageScales[st.i][st.j] = s;
      const m = cageSpheres[st.i * cageCols + st.j].mesh;
      const th = m.userData.theta;
      const r = cageBase[st.i][st.j] * s;
      m.position.set(r * Math.cos(th), m.position.y, -r * Math.sin(th));
      changes.push({ i: st.i, j: st.j, scale: s });
    }

    cageRebuildLines();
    cageRestyle();
    cageShowTag(i * cageCols + j);   // live mm readout for the grabbed handle
    render();
    if (cageDragCallback) cageDragCallback(changes);
  });

  window.addEventListener('pointerup', cageEndDrag);
  window.addEventListener('pointercancel', cageEndDrag);
  // blur is a stronger reset than cageEndDrag alone -- hover state has no
  // meaning once the window isn't focused, so force controls back on
  // unconditionally rather than leaving them hostage to a hover that will
  // never get a pointerleave to clear it (e.g. alt-tab while hovering).
  window.addEventListener('blur', function () {
    cageHover = -1;            // cleared BEFORE cageEndDrag so it can't re-lock
    cageEndDrag();
    controls.enabled = true;
    cageSetHoverLock(false);
    canvas.style.cursor = '';
    if (cageSpheres.length) { cageRestyle(); render(); }
  });

  // Escape: mid-drag, revert to the pre-drag scales (and tell designer.js so
  // design.cage matches); otherwise, if there's a selection, just clear it.
  window.addEventListener('keydown', function (e) {
    if (e.key !== 'Escape') return;
    if (measureOn) return;    // Esc belongs to the measure tool while it is open
    if (cageActive && cageDragStart) {
      const changes = [];
      for (let k = 0; k < cageDragStart.length; k++) {
        const st = cageDragStart[k];
        if (cageScales && cageScales[st.i]) cageScales[st.i][st.j] = st.scale;
        const m = cageSpheres[st.i * cageCols + st.j].mesh;
        const th = m.userData.theta;
        const r = cageBase[st.i][st.j] * st.scale;
        m.position.set(r * Math.cos(th), m.position.y, -r * Math.sin(th));
        changes.push({ i: st.i, j: st.j, scale: st.scale });
      }
      cageRebuildLines();
      if (cageDragCallback) cageDragCallback(changes);
      if (window.__histCancelRun) window.__histCancelRun();
      cageEndDrag();
      cageRestyle();
      render();
    } else if (cageSelection.size) {
      cageSelection.clear();
      cageRestyle();
      render();
    }
  });
}

window.showShapeCage = function (data, onDrag) {
  if (!data || !data.base || !data.base.length || !data.cols) return;
  // A preview refresh (e.g. right after a drag) calls back in here and must
  // not lose the user's selection -- snapshot it before the internal
  // hideShapeCage() call (which clears it) and restore below, but only if
  // the grid shape didn't change: the flat indices in the selection mean a
  // different handle once rows/cols change, so a stale selection would
  // silently select the wrong points.
  const prevRows = cageRows, prevCols = cageCols;
  const prevSelection = new Set(cageSelection);
  window.hideShapeCage();

  const N = data.rows, M = data.cols;
  cageRows = N; cageCols = M;
  cageHeight = data.height;
  cageBase = data.base;
  cageScales = data.scales;
  cageDragCallback = onDrag;

  const group = new THREE.Group();
  const sphereGeo = new THREE.SphereGeometry(1.6, 12, 10);
  cageSpheres = [];
  cageRings = [];

  for (let i = 0; i < N; i++) {
    const t = N > 1 ? i / (N - 1) : 0;
    for (let j = 0; j < M; j++) {
      const theta = 2 * Math.PI * j / M;
      const scale = (cageScales && cageScales[i]) ? cageScales[i][j] : 1.0;
      const r = cageBase[i][j] * scale;
      // transparent + high renderOrder so the dots draw in the transparent
      // pass AFTER the semi-transparent blue draft (opaque objects always
      // render before transparent ones, so an opaque dot would be painted
      // over by the draft and vanish at some angles). depthTest off keeps
      // them on top of the model geometry.
      const mat = new THREE.MeshBasicMaterial({
        color: 0xffc24c,
        depthTest: false, depthWrite: false, transparent: true, opacity: 1.0
      });
      const mesh = new THREE.Mesh(sphereGeo, mat);
      mesh.renderOrder = 20;
      // World Z is NEGATED printer Y (see the coordinate-mapping note at the
      // top of this file). Handle (i,j) steers the model at printer bed angle
      // theta = 2*pi*j/M, and preview_math.js sweeps that angle to world
      // (r*cos theta, ., -r*sin theta) -- so the handle must be drawn there
      // too. Without the minus sign the cage is the mirror image of the model
      // it deforms, and dragging the front-left handle bulges the front-right.
      mesh.position.set(r * Math.cos(theta), t * data.height, -r * Math.sin(theta));
      mesh.userData = { i: i, j: j, theta: theta, t: t };
      group.add(mesh);
      cageSpheres.push({ mesh: mesh, i: i, j: j });

      // Selection ring, hidden until the handle is selected. renderOrder 19
      // puts it just under the dot (20) so the dot stays crisp on top; the
      // ring radius clears even a hovered 1.35x dot, so they never overlap.
      // color is set explicitly rather than left to default so the ring can
      // never pick up a tint from anywhere else.
      const ringMat = new THREE.SpriteMaterial({
        map: cageRingTexture(),
        color: 0xffffff, depthTest: false, depthWrite: false, transparent: true
      });
      const ring = new THREE.Sprite(ringMat);
      ring.scale.set(CAGE_RING_MM, CAGE_RING_MM, 1);
      ring.position.set(mesh.position.x, mesh.position.y, mesh.position.z);
      // Above the dot (20): the ring clears the dot geometrically, so drawing
      // it on top costs nothing and guarantees it is never occluded.
      ring.renderOrder = 21;
      ring.visible = false;
      group.add(ring);
      cageRings.push(ring);
    }
  }

  // Row rings (closed loops around the model at each height).
  cageRowLines = [];
  for (let i = 0; i < N; i++) {
    const positions = [];
    for (let j = 0; j <= M; j++) {
      const p = cageSpheres[i * M + (j % M)].mesh.position;
      positions.push(p.x, p.y, p.z);
    }
    const geo = new THREE.BufferGeometry();
    geo.setAttribute('position', new THREE.Float32BufferAttribute(positions, 3));
    const mat = new THREE.LineBasicMaterial({ color: 0xffc24c, transparent: true, opacity: 0.35, depthTest: false });
    const line = new THREE.Line(geo, mat);
    line.renderOrder = 10;
    group.add(line);
    cageRowLines.push(line);
  }
  // Column polylines (vertical ribs connecting each angular position).
  cageColLines = [];
  for (let j = 0; j < M; j++) {
    const positions = [];
    for (let i = 0; i < N; i++) {
      const p = cageSpheres[i * M + j].mesh.position;
      positions.push(p.x, p.y, p.z);
    }
    const geo = new THREE.BufferGeometry();
    geo.setAttribute('position', new THREE.Float32BufferAttribute(positions, 3));
    const mat = new THREE.LineBasicMaterial({ color: 0xffc24c, transparent: true, opacity: 0.35, depthTest: false });
    const line = new THREE.Line(geo, mat);
    line.renderOrder = 10;
    group.add(line);
    cageColLines.push(line);
  }

  group.userData.sphereGeo = sphereGeo;
  scene.add(group);
  cageGroup = group;

  cageBindListeners();

  if (prevRows === N && prevCols === M) {
    cageSelection = prevSelection;
  } else if (prevRows) {
    // Grid shape changed -- the stored flat indices now name other handles,
    // so this is the one place a selection is dropped without the user
    // asking. (prevRows 0 means there was no previous cage at all.)
    cageSelection = new Set();
  }
  cageRestyle();   // so a reloaded design shows its edited points red immediately
  pointerRepick();
  render();
};

// Returns the current selection as [{i,j}, ...] for designer.js's "reset
// selected points" button.
// Clears the selection from the sidebar, so it never depends on the Esc key
// reaching this listener.
window.clearCageSelection = function () {
  if (!cageSelection.size) return;
  cageSelection.clear();
  cageRestyle();
  render();
};

window.getCageSelection = function () {
  return Array.from(cageSelection).sort(function (a, b) { return a - b; }).map(function (idx) {
    return { i: Math.floor(idx / cageCols), j: idx % cageCols };
  });
};

// Debug/automation hook: handle count + world/screen positions so tests can
// drive drags without knowing three.js internals.
window.__cageDebug = function () {
  const rect = renderer.domElement.getBoundingClientRect();
  return {
    // The element the cage's own pointerdown listener is bound to, and the
    // one `screen` below is measured against. Handed out because a test
    // cannot pick it out of the DOM: #canvas-wrap holds three canvases (the
    // nav cube, the sparkline, and this one, appended by script), and a
    // press sent to either of the others silently does nothing.
    canvas: renderer.domElement,
    rows: cageRows, cols: cageCols,
    count: cageSpheres.length,
    hasGroup: !!cageGroup,
    inScene: cageGroup ? scene.children.indexOf(cageGroup) >= 0 : null,
    dragActive: !!cageActive,
    tag: {
      idx: cageTagIdx,
      visible: !!(cageTagEl && cageTagEl.style.display !== 'none' && cageTagIdx >= 0),
      text: cageTagEl ? cageTagEl.textContent : null
    },
    hover: cageHover,
    selection: Array.from(cageSelection).sort(function (a, b) { return a - b; }),
    controlsEnabled: controls.enabled,
    hoverLocked: controls.mouseButtons.LEFT === null,
    colors: cageSpheres.map(function (s) { return s.mesh.material.color.getHex(); }),
    scaleValues: cageSpheres.map(function (s) {
      return (cageScales && cageScales[s.i]) ? cageScales[s.i][s.j] : 1.0;
    }),
    dotScales: cageSpheres.map(function (s) { return s.mesh.scale.x; }),
    ringsVisible: cageRings.map(function (r) { return !!r.visible; }),
    dotMat: cageSpheres.length ? {
      transparent: cageSpheres[0].mesh.material.transparent,
      depthTest: cageSpheres[0].mesh.material.depthTest,
      depthWrite: cageSpheres[0].mesh.material.depthWrite,
      renderOrder: cageSpheres[0].mesh.renderOrder
    } : null,
    handles: cageSpheres.map(function (s) {
      const v = s.mesh.position.clone().project(camera);
      return {
        i: s.i, j: s.j,
        pos: s.mesh.position.toArray(),
        screen: [rect.left + (v.x + 1) / 2 * rect.width, rect.top + (1 - v.y) / 2 * rect.height]
      };
    })
  };
};

// Test-only: set one handle's scale exactly, doing everything the drag
// handler does (scale, mesh position, cage lines, readout) so an assertion
// about the READOUT'S ARITHMETIC can name an exact multiplier instead of
// hoping a synthetic screen-space drag happens to land on one. Never called
// by the app; same convention as designer.js's __test* hooks.
window.__cageSetScaleForTest = function (i, j, scale) {
  if (!cageScales || !cageScales[i] || !cageSpheres.length) return null;
  cageScales[i][j] = scale;
  const m = cageSpheres[i * cageCols + j].mesh;
  const th = m.userData.theta;
  const r = cageBase[i][j] * scale;
  m.position.set(r * Math.cos(th), m.position.y, -r * Math.sin(th));
  cageRebuildLines();
  cageRestyle();
  cageShowTag(i * cageCols + j);
  render();
  return cageTagEl ? cageTagEl.textContent : null;
};

window.hideShapeCage = function () {
  if (cageGroup) {
    cageSpheres.forEach(function (s) { s.mesh.material.dispose(); });
    cageRings.forEach(function (r) { r.material.dispose(); });   // shared map kept
    if (cageGroup.userData.sphereGeo) cageGroup.userData.sphereGeo.dispose();
    cageRowLines.forEach(function (l) { l.geometry.dispose(); l.material.dispose(); });
    cageColLines.forEach(function (l) { l.geometry.dispose(); l.material.dispose(); });
    scene.remove(cageGroup);
    cageGroup = null;
  }
  cageSpheres = [];
  cageRings = [];
  cageRowLines = [];
  cageColLines = [];
  // Failsafe: always leave drag/hover/selection state clean, even if hide is
  // called mid-drag or mid-hover (e.g. the checkbox is toggled off while
  // dragging, or a preview refresh rebuilds the cage under the mouse).
  cageActive = null;
  cageDragStart = null;
  cageHover = -1;
  cageHideTag();          // its handle no longer exists
  // The SELECTION deliberately survives a hide. clearPreview() calls this
  // every time the draft preview is rebuilt -- which happens as soon as you
  // start dragging a handle -- so clearing here made a multi-point selection
  // evaporate the instant the user began adjusting it. The selection is only
  // dropped by an explicit user action (Esc / Clear selection, both via
  // window.clearCageSelection) or by a grid-shape change in showShapeCage,
  // where the stored flat indices would otherwise point at other handles.
  window.__silDragActive = false;
  controls.enabled = true;
  pointerLook();
  // Re-assert the real count: the sidebar buttons stay correct even with no
  // handles on screen, and getCageSelection() still resolves (cageCols is
  // left intact), so "Reset selected points" keeps working.
  if (typeof window.onCageSelectionChange === 'function') {
    window.onCageSelectionChange(cageSelection.size);
  }
  render();
};

// ---------------------------------------------------------------------------
// Zone Overrides: in-model drag rings (v2). Two thin rings per zone (its
// t_lo/t_hi edges), sliced directly out of `previewPositions` using
// window.__previewWallMeta (published by preview_math.js's generatePreview)
// -- zero duplicated wall math, so a ring always sits exactly on the drafted
// wall (texture, cage, ovality, spine, Point Edit all included, since they
// already shaped the samples being sliced). Design mode only: Zone Overrides
// is a generation-time parameter of the current design, not a property of
// whatever G-code happens to be loaded in G-code Viewer mode.
//
// A RING rather than a single handle: a zone edge is a HEIGHT, azimuth-
// independent, so a handle on only one side of the model would misrepresent
// it as local to that side. A ring stays visible and grabbable at every
// orbit angle with no per-frame re-derivation, and it lies ON the wall
// rather than in front of it, so it occludes nothing.
// ---------------------------------------------------------------------------
const ZONE_PALETTE = [0xff6fd8, 0x9daa0e, 0xbc57db, 0x92e8a3, 0x6fed26];
// mirrors --zone-c1..c5 in style.css -- keep the two in step. Lightness, not
// just hue, now does most of the work separating same-gap colours (a dark
// olive c2 vs a pale mint c4 vs a bright grass c5, all in the same 117deg
// green gap) -- see the :root palette comment in style.css for the full
// reasoning, including the two real-usage cases that made hue-only spacing
// provably not enough.

// Active-zone tint gets boosted toward the palette colour for contrast (a
// plateau at wtot=1 used to land only 100% -- of a blend that itself
// averages several already-translucent line colours -- against the accent-
// blue base, which read as barely-there). 4.0 (raised from an initial 1.5,
// which user testing found still too weak) means anything past 25% into a
// band's ramp is already full palette colour, so only a thin sliver right at
// each edge actually fades -- the rest of the band reads as a solid block.
// This ONLY scales the lerp factor in showPreview()'s vertex-colour loop,
// never the underlying zoneWeight() sum/normalization, so the overlap-safety
// proof (combined effect bounded by max(1,sum)) is untouched -- see the
// comment at that call site.
const ZONE_TINT_BOOST = 4.0;
// Inert zones (enabled, placed, override nothing yet) get a flat, hard-
// edged fill dimmed well below active strength, so they read as "present
// but doing nothing" rather than "actively texturing" -- see showPreview().
// Raised alongside ZONE_TINT_BOOST so an inert band still reads as clearly
// coloured, just flat, next to a now much more saturated active band.
const ZONE_INERT_DIM = 0.85;
const ZONE_RING_WHITE = new THREE.Color(0xffffff);

const ZONE_RING_PICK_PX = 8;      // tighter than CAGE_PICK_PX (14): a ring is
// long, a generous radius would sit under
// the cursor constantly and fight orbit.
const ZONE_RING_PICK_STRIDE = 5;  // project every 5th sample (~48 per ring)

let zoneRingGroup = null;
let zoneRings = [];        // [{zoneIdx, edge:'lo'|'hi', line, t}]
let zoneRingHover = -1;    // index into zoneRings, or -1
let zoneRingActive = -1;   // index into zoneRings mid-drag, or -1
window.__zoneRingDragActive = false;

const ZONE_LEFT_BUTTON = controls.mouseButtons.LEFT;   // same original value CAGE_LEFT_BUTTON captured
const zoneRaycaster = new THREE.Raycaster();
const zonePointerNDC = new THREE.Vector2();
const zoneDragPlane = new THREE.Plane();
const zoneDragPoint = new THREE.Vector3();
const zoneDragNormal = new THREE.Vector3();
let zoneDragGrabOffset = 0;
let zoneDragSlide = false;
let zoneDragBody = false;    // true when the active drag grabbed the BAND BODY, not an edge ring
let zoneDragRevert = null;   // {zoneIdx, t_lo, t_hi} snapshot for Escape
let zoneBandHover = -1;      // zoneIdx of the band body currently hovered, or -1

// On-model mm height labels -- see zoneLabelsRebuild()/zoneLabelsSync()
// below. Persistent whenever any zone ring exists (not hover-gated): a
// freshly-added zone gets no colour TINT until a texture is chosen
// (activeZones() in preview_math.js filters an all-inherit zone out of
// __zonePreviewBands), so its two rings are the only evidence it exists --
// these labels are what make that legible without opening the modal.
const ZONE_LABEL_GAP_PX = 15;   // min vertical spacing between chips before one is culled
const ZONE_LABEL_OFF_PX = 10;   // chip's horizontal offset from the model silhouette
let zoneLabelHost = null;       // .zone-tags container, created lazily
let zoneLabels = [];            // [{el, basis, t, prio, zoneIdx, edge, meta}]
let zoneLabelEditingEl = null;  // the .zone-tag currently showing its inline edit <input>, or null

// The sample index a ring at height fraction `t` starts from -- exposed
// separately from zoneRingPositionsAt() below because zoneBandContains()
// needs it too, to line up the two rings' azimuth sampling (see that
// function's own comment for why misaligned k0s would build a twisted quad).
function zoneRingK0(t) {
  const meta = window.__previewWallMeta;
  if (!meta) return 0;
  const total = meta.totalSteps, ppt = meta.pointsPerTurn;
  return Math.max(0, Math.min(Math.round(t * total), total - ppt));
}

function zoneRingPositionsAt(t) {
  const meta = window.__previewWallMeta;
  if (!meta || !previewPositions) return null;
  const bfc = meta.baseFloatCount, total = meta.totalSteps, ppt = meta.pointsPerTurn;
  if (total < ppt) return null;
  const k0 = zoneRingK0(t);
  const arr = new Float32Array(ppt * 3);
  for (let j = 0; j < ppt; j++) {
    const idx = bfc + (k0 + j) * 6;
    if (idx + 2 >= previewPositions.length) return null;
    arr[j * 3] = previewPositions[idx];
    arr[j * 3 + 1] = previewPositions[idx + 1];
    arr[j * 3 + 2] = previewPositions[idx + 2];
  }
  return arr;
}

// Horizontal centroid + mean radius of a ring's samples -- the label anchor
// (zoneLabelsSync below) deliberately does NOT take Y from this: it uses the
// EXACT wallOff + t*height instead, so a chip's printed number and its
// on-screen height can never disagree by the fraction of a layer a real
// spiral turn climbs over one ring's ppt samples.
function zoneBasisFromPositions(arr) {
  if (!arr || !arr.length) return null;
  let cx = 0, cz = 0, cr = 0;
  const n = arr.length / 3;
  for (let i = 0; i < n; i++) { cx += arr[i * 3]; cz += arr[i * 3 + 2]; }
  cx /= n; cz /= n;
  for (let i = 0; i < n; i++) { cr += Math.hypot(arr[i * 3] - cx, arr[i * 3 + 2] - cz); }
  return { cx: cx, cz: cz, r: cr / n };
}

// Sets a ring's height fraction, geometry AND cached azimuth/basis together
// -- used by showZoneRings, the drag move handler, and the slide's "other
// ring" branch, replacing three copies of the same three lines. Both rings
// of a sliding band MUST go through this (not just have .t reassigned), or
// the stale one's k0/basis desyncs and its label drifts off the ring.
function zoneRingApplyT(ring, t) {
  ring.t = t;
  ring.k0 = zoneRingK0(t);
  ring.pos = zoneRingPositionsAt(t);
  if (ring.pos) ring.line.geometry.setAttribute('position', new THREE.Float32BufferAttribute(ring.pos, 3));
  ring.basis = zoneBasisFromPositions(ring.pos);
  // Only during a live drag: on the initial showZoneRings() build, zoneLabels
  // doesn't exist yet (zoneLabelsRebuild runs after, and builds each chip
  // straight from the just-applied ring.t/basis, making this redundant and,
  // worse, a no-op lookup into a stale/empty array).
  if (window.__zoneRingDragActive) zoneLabelSyncRing(ring);
}

// Rings render fully opaque now (contrast pass -- see showPreview()'s
// ZONE_TINT_BOOST comment for the matching fill-side change), so hover/drag
// engagement can no longer read as an opacity bump. Instead it lerps the
// ring's OWN colour toward white -- 0.3125 chosen to land close to
// --zone-c1 -> --zone-hover in style.css without hardcoding a second colour
// pair per palette slot.
const ZONE_RING_HOVER_LERP = 0.3125;
function zoneRingSetHoverStyle() {
  zoneRings.forEach(function (r, i) {
    const bandLit = zoneBandHover >= 0 && r.zoneIdx === zoneBandHover;
    const lit = (i === zoneRingHover || i === zoneRingActive || bandLit);
    r.line.material.color.copy(r.color);
    if (lit) r.line.material.color.lerp(ZONE_RING_WHITE, ZONE_RING_HOVER_LERP);
  });
}

// Screen-space proximity pick (not a raycast against a 1px line -- same
// reasoning as cagePickAt's own comment). Ties break toward the sample
// nearer the camera.
function zoneRingPickAt(clientX, clientY) {
  if (!zoneRings.length) return -1;
  const rect = renderer.domElement.getBoundingClientRect();
  let best = -1, bestDist = Infinity, bestZ = Infinity;
  const v = new THREE.Vector3();
  for (let r = 0; r < zoneRings.length; r++) {
    const pos = zoneRings[r].line.geometry.attributes.position;
    if (!pos) continue;
    for (let k = 0; k < pos.count; k += ZONE_RING_PICK_STRIDE) {
      v.set(pos.getX(k), pos.getY(k), pos.getZ(k)).project(camera);
      if (v.z < -1 || v.z > 1) continue;
      const sx = rect.left + (v.x + 1) / 2 * rect.width;
      const sy = rect.top + (1 - v.y) / 2 * rect.height;
      const dx = sx - clientX, dy = sy - clientY;
      const dist = Math.sqrt(dx * dx + dy * dy);
      if (dist > ZONE_RING_PICK_PX) continue;
      if (dist < bestDist || (dist === bestDist && v.z < bestZ)) {
        best = r; bestDist = dist; bestZ = v.z;
      }
    }
  }
  return best;
}

const ZONE_BAND_QUAD_STRIDE = 8;   // azimuth step (samples) for the band-body pick quads

function zonePtInTri(px, py, ax, ay, bx, by, cx, cy) {
  const d1 = (px - bx) * (ay - by) - (ax - bx) * (py - by);
  const d2 = (px - cx) * (by - cy) - (bx - cx) * (py - cy);
  const d3 = (px - ax) * (cy - ay) - (cx - ax) * (py - ay);
  const hasNeg = (d1 < 0) || (d2 < 0) || (d3 < 0);
  const hasPos = (d1 > 0) || (d2 > 0) || (d3 > 0);
  return !(hasNeg && hasPos);
}

// Screen-space containment test for ONE zone's band body (the wall surface
// strictly between its lo and hi rings) -- the third pickable target, for
// "grab the middle and slide the whole band" without needing Shift.
//
// Deliberately NOT a measurePick() raycast: that requires msGrid rebuilding
// (forced null + a fresh grid over the whole toolpath) to avoid picking
// stale geometry, which is fine paid once on a right-click but far too
// costly to pay on every pointermove for a hover cursor. This instead reuses
// the two rings' OWN vertex buffers, already in memory and already exactly
// what is drawn -- a screen-space point-in-quad test per azimuth sector.
function zoneBandContains(zoneIdx, clientX, clientY) {
  let lo = null, hi = null;
  for (let i = 0; i < zoneRings.length; i++) {
    if (zoneRings[i].zoneIdx !== zoneIdx) continue;
    if (zoneRings[i].edge === 'lo') lo = zoneRings[i]; else hi = zoneRings[i];
  }
  if (!lo || !hi || !lo.pos || !hi.pos) return false;
  const meta = window.__previewWallMeta;
  if (!meta) return false;
  const ppt = meta.pointsPerTurn;
  const rect = renderer.domElement.getBoundingClientRect();
  const v = new THREE.Vector3();
  function screenAt(posArr, j) {
    v.set(posArr[j * 3], posArr[j * 3 + 1], posArr[j * 3 + 2]).project(camera);
    if (v.z < -1 || v.z > 1) return null;
    return [rect.left + (v.x + 1) / 2 * rect.width, rect.top + (1 - v.y) / 2 * rect.height];
  }
  for (let a = 0; a < ppt; a += ZONE_BAND_QUAD_STRIDE) {
    const a2 = (a + ZONE_BAND_QUAD_STRIDE) % ppt;
    // The two rings were sliced starting at DIFFERENT sample offsets
    // (each ring's own k0 = zoneRingK0(t)), so azimuth `a` is at vertex
    // index `a` in lo's own array but a DIFFERENT index in hi's -- this
    // remaps by the two k0s so a quad's four corners are all actually at
    // the same azimuth. Skipping this alignment builds a quad that crosses
    // the model's interior and produces false hits off the wall.
    const jl0 = ((a - lo.k0) % ppt + ppt) % ppt;
    const jl1 = ((a2 - lo.k0) % ppt + ppt) % ppt;
    const jh0 = ((a - hi.k0) % ppt + ppt) % ppt;
    const jh1 = ((a2 - hi.k0) % ppt + ppt) % ppt;
    const l0 = screenAt(lo.pos, jl0), l1 = screenAt(lo.pos, jl1);
    const h0 = screenAt(hi.pos, jh0), h1 = screenAt(hi.pos, jh1);
    if (!l0 || !l1 || !h0 || !h1) continue;   // sector partly behind camera -- skip, not a false hit
    if (zonePtInTri(clientX, clientY, l0[0], l0[1], l1[0], l1[1], h1[0], h1[1])) return true;
    if (zonePtInTri(clientX, clientY, l0[0], l0[1], h1[0], h1[1], h0[0], h0[1])) return true;
  }
  return false;
}

// Which zone's band body (if any) contains (clientX, clientY). Only
// considers zones with a live ring pair (zoneRings holds only ENABLED
// zones, so a disabled zone is correctly ungrabbable this way). Ties broken
// by SMALLEST span -- a small band nested inside a larger one would
// otherwise be permanently ungrabbable, since the large band covers every
// pixel the small one does. A band too thin to be worth grabbing this way is
// already covered end-to-end by its own two ring picks, which run first.
function zoneBandPickAt(clientX, clientY) {
  const seen = {};
  let best = -1, bestSpan = Infinity;
  for (let i = 0; i < zoneRings.length; i++) {
    const zi = zoneRings[i].zoneIdx;
    if (seen[zi]) continue;
    seen[zi] = true;
    if (!zoneBandContains(zi, clientX, clientY)) continue;
    const lo = zoneRings.find(function (r) { return r.zoneIdx === zi && r.edge === 'lo'; });
    const hi = zoneRings.find(function (r) { return r.zoneIdx === zi && r.edge === 'hi'; });
    if (!lo || !hi) continue;
    const span = Math.abs(hi.t - lo.t);
    if (span < bestSpan || (span === bestSpan && zi > best)) {
      best = zi; bestSpan = span;
    }
  }
  return best;
}

// Hover-lock: only NULLs controls.mouseButtons.LEFT (wheel zoom and
// right-drag pan must survive a ring hover), mirroring cageSetHoverLock.
// Defers to the cage: if a cage handle is active or hovered, the cage
// already owns the lock and must not be clobbered -- "the cage wins ties",
// see the mutual-exclusion checks below.
function zoneSetHoverLock(on) {
  if (cageActive || cageHover >= 0) return;
  controls.mouseButtons.LEFT = on ? null : ZONE_LEFT_BUTTON;
}

// Cursor and left button as the handles under the pointer want them: the cage
// first, then a zone, and neither while the measure tool has the pointer.
function pointerLook() {
  const zone = zoneRingHover >= 0 || zoneBandHover >= 0;
  controls.mouseButtons.LEFT = !measureOn && (cageHover >= 0 || zone) ? null : CAGE_LEFT_BUTTON;
  renderer.domElement.style.cursor = measureOn ? 'crosshair'
    : cageHover >= 0 ? 'pointer' : zoneCursorForHover();
}

// What lies under a pointer at rest after the handles were rebuilt, so the
// highlight, the readout and the grab lock do not wait for the next move.
let handlePointer = null;            // [clientX, clientY], or null when off the canvas
function pointerRepick() {
  if (!handlePointer || measureOn || cageActive || zoneRingActive >= 0) return;
  const x = handlePointer[0], y = handlePointer[1];
  cageHover = cagePickAt(x, y);
  zoneRingHover = cageHover < 0 ? zoneRingPickAt(x, y) : -1;
  zoneBandHover = cageHover < 0 && zoneRingHover < 0 ? zoneBandPickAt(x, y) : -1;
  cageRestyle();
  if (cageHover >= 0) cageShowTag(cageHover); else cageHideTag();
  zoneRingSetHoverStyle();
  pointerLook();
}

let zoneDragAnchor = null;
function zoneRingRebuildPlane(anchor) {
  zoneDragNormal.set(camera.position.x - controls.target.x, 0,
    camera.position.z - controls.target.z);
  if (zoneDragNormal.lengthSq() < 1e-9) zoneDragNormal.set(0, 0, 1);   // top-down guard
  zoneDragNormal.normalize();
  zoneDragPlane.setFromNormalAndCoplanarPoint(zoneDragNormal, anchor);
}
function zoneUpdatePointerNDC(e) {
  const rect = renderer.domElement.getBoundingClientRect();
  zonePointerNDC.x = ((e.clientX - rect.left) / rect.width) * 2 - 1;
  zonePointerNDC.y = -((e.clientY - rect.top) / rect.height) * 2 + 1;
}
function zoneRingAnchor(ring) {
  const pos = ring.line.geometry.attributes.position;
  return new THREE.Vector3(pos.getX(0), pos.getY(0), pos.getZ(0));
}

function zoneCursorForHover() {
  if (zoneRingHover >= 0) return 'ns-resize';
  if (zoneBandHover >= 0) return 'grab';
  return '';
}

function zoneEndDrag() {
  if (zoneRingActive < 0) return;
  zoneRingActive = -1;
  zoneDragBody = false;
  window.__zoneRingDragActive = false;
  zoneDragRevert = null;
  controls.enabled = true;
  zoneSetHoverLock(zoneRingHover >= 0 || zoneBandHover >= 0);
  renderer.domElement.style.cursor = zoneCursorForHover();
  zoneRingSetHoverStyle();
  // setZoneEdge (designer.js) deferred the drag's persist to keep every
  // pointermove cheap -- flush it now that the gesture is actually over, so
  // localStorage/undo-history land exactly once per drag. Must run before
  // the refresh below so a re-synced ring set is never drawn from a design
  // that hasn't actually been persisted yet.
  if (window.__zoneEdgeFlush) window.__zoneEdgeFlush();
  // The refresh suppressed during the drag (designer.js's refreshZoneRings()
  // checks window.__zoneRingDragActive) runs once now, fully re-syncing ring
  // count/order/colour with design state.
  if (window.__refreshZoneRings) window.__refreshZoneRings();
  render();
}

(function bindZoneRingListeners() {
  const canvas = renderer.domElement;

  canvas.addEventListener('pointermove', function (e) {
    handlePointer = e.buttons ? null : [e.clientX, e.clientY];
  });
  canvas.addEventListener('pointerup', function (e) {
    handlePointer = e.pointerType === 'mouse' ? [e.clientX, e.clientY] : null;
  });
  canvas.addEventListener('pointerleave', function () { handlePointer = null; });

  canvas.addEventListener('pointerdown', function (e) {
    if (zoneRingActive >= 0) return;
    if (e.button !== 0) return;   // left only -- right-drag is orbit's pan, and a right-press
    // here would otherwise be read by the contextmenu handler's
    // __zoneRingDragActive check as "a drag owns the pointer",
    // suppressing the right-click menu it is trying to open.
    if (measureOn) return;                                        // measure owns the pointer
    if (cageActive || cagePickAt(e.clientX, e.clientY) >= 0) return;  // cage wins ties
    let hit = zoneRingPickAt(e.clientX, e.clientY);
    let isBody = false;
    if (hit < 0) {
      const bandIdx = zoneBandPickAt(e.clientX, e.clientY);
      if (bandIdx < 0) return;
      hit = zoneRings.findIndex(function (r) { return r.zoneIdx === bandIdx && r.edge === 'lo'; });
      if (hit < 0) return;
      isBody = true;
    }
    e.preventDefault();
    const ring = zoneRings[hit];
    const otherRing = zoneRings.find(function (r) { return r.zoneIdx === ring.zoneIdx && r !== ring; });
    zoneDragSlide = isBody || e.shiftKey;
    // Grab offset is measured against the value setZoneEdge's slideBand path
    // actually treats its `t` argument as -- the BAND MID when sliding, the
    // ring's own edge otherwise. Measuring against ring.t while sliding would
    // teleport the band by half its span on the very first move whenever the
    // grabbed ring is not exactly at the mid (i.e. always).
    const grabBasis = zoneDragSlide
      ? (ring.t + (otherRing ? otherRing.t : ring.t)) / 2
      : ring.t;
    const anchor = zoneRingAnchor(ring);
    zoneRingRebuildPlane(anchor);
    zoneDragAnchor = anchor;

    zoneUpdatePointerNDC(e);
    zoneRaycaster.setFromCamera(zonePointerNDC, camera);
    let grabOffset = 0;
    if (zoneRaycaster.ray.intersectPlane(zoneDragPlane, zoneDragPoint) && window.__zoneTFromWorldY) {
      grabOffset = window.__zoneTFromWorldY(zoneDragPoint.y, true) - grabBasis;
    }

    zoneDragRevert = {
      zoneIdx: ring.zoneIdx,
      t_lo: ring.edge === 'lo' ? ring.t : (otherRing ? otherRing.t : ring.t),
      t_hi: ring.edge === 'hi' ? ring.t : (otherRing ? otherRing.t : ring.t)
    };
    zoneRingActive = hit;
    zoneDragBody = isBody;
    window.__zoneRingDragActive = true;
    zoneDragGrabOffset = grabOffset;
    controls.enabled = false;
    canvas.style.cursor = isBody ? 'grabbing' : 'ns-resize';
    zoneRingSetHoverStyle();
  });

  canvas.addEventListener('pointermove', function (e) {
    if (zoneRingActive >= 0) return;   // mid-drag: the window listener below owns this
    if (measureOn) return;
    if (cageActive || cagePickAt(e.clientX, e.clientY) >= 0) {
      if (zoneRingHover >= 0 || zoneBandHover >= 0) {
        zoneRingHover = -1; zoneBandHover = -1;
        zoneRingSetHoverStyle();
        zoneSetHoverLock(false);
        render();
      }
      return;
    }
    const hit = zoneRingPickAt(e.clientX, e.clientY);
    // Band-body hover only tried once ring picking misses, same priority as
    // the pointerdown grab below -- an edge ring always wins near its own
    // boundary, the body owns the rest of the tinted region.
    const bandHit = hit < 0 ? zoneBandPickAt(e.clientX, e.clientY) : -1;
    if (hit === zoneRingHover && bandHit === zoneBandHover) return;
    zoneRingHover = hit;
    zoneBandHover = bandHit;
    zoneRingSetHoverStyle();
    canvas.style.cursor = zoneCursorForHover();
    // While the cursor rests on a band, left-drag slides it instead of
    // orbiting; orbit stays available everywhere else in the viewport, and
    // the 'grab' cursor marks exactly the region where that trade applies.
    zoneSetHoverLock(zoneRingHover >= 0 || zoneBandHover >= 0);
    render();
  });

  canvas.addEventListener('pointerleave', function () {
    if (zoneRingActive >= 0) return;
    if (zoneRingHover < 0 && zoneBandHover < 0) return;
    zoneRingHover = -1;
    zoneBandHover = -1;
    zoneRingSetHoverStyle();
    zoneSetHoverLock(false);
    canvas.style.cursor = '';
    render();
  });

  // move/up/cancel + blur all live on window, same reasoning as the cage's
  // own listeners: releasing (or losing focus) outside the canvas can never
  // leave controls.enabled stuck at false.
  window.addEventListener('pointermove', function (e) {
    if (zoneRingActive < 0) return;
    const ring = zoneRings[zoneRingActive];
    if (!ring || !window.__zoneTFromWorldY || !window.__zoneRingDrag) return;

    // Recomputed every move so an orbit mid-drag cannot strand the plane.
    // Through the point first grabbed: the ring is resampled as it moves, so its
    // own first vertex jumps to another angle and the plane depth with it.
    zoneRingRebuildPlane(zoneDragAnchor || zoneRingAnchor(ring));
    zoneUpdatePointerNDC(e);
    zoneRaycaster.setFromCamera(zonePointerNDC, camera);
    if (!zoneRaycaster.ray.intersectPlane(zoneDragPlane, zoneDragPoint)) return;   // ray near-parallel -- ignore

    const t = window.__zoneTFromWorldY(zoneDragPoint.y, true) - zoneDragGrabOffset;
    const result = window.__zoneRingDrag(ring.zoneIdx, ring.edge, t, zoneDragSlide);
    if (!result) return;

    zoneRingApplyT(ring, ring.edge === 'lo' ? result.t_lo : result.t_hi);
    if (zoneDragSlide) {
      const other = zoneRings.find(function (r) { return r.zoneIdx === ring.zoneIdx && r !== ring; });
      if (other) zoneRingApplyT(other, other.edge === 'lo' ? result.t_lo : result.t_hi);
    }
    render();
  });

  window.addEventListener('pointerup', zoneEndDrag);
  window.addEventListener('pointercancel', zoneEndDrag);
  window.addEventListener('blur', function () {
    zoneRingHover = -1;
    zoneEndDrag();
    controls.enabled = true;
    zoneSetHoverLock(false);
    canvas.style.cursor = '';
  });

  // Escape mid-drag reverts to the pre-drag t_lo/t_hi (hi first, then lo --
  // both are the ORIGINAL valid pre-drag values), then hi once more: a band
  // slid up has its lo above the old hi, so the first hi was stopped there.
  // Mirrors the cage's own Escape-reverts-a-drag behaviour exactly.
  window.addEventListener('keydown', function (e) {
    if (e.key !== 'Escape') return;
    if (measureOn) return;              // Esc belongs to the measure tool while it is open
    if (zoneRingActive < 0 || !zoneDragRevert || !window.__zoneRingDrag) return;
    window.__zoneRingDrag(zoneDragRevert.zoneIdx, 'hi', zoneDragRevert.t_hi, false);
    window.__zoneRingDrag(zoneDragRevert.zoneIdx, 'lo', zoneDragRevert.t_lo, false);
    window.__zoneRingDrag(zoneDragRevert.zoneIdx, 'hi', zoneDragRevert.t_hi, false);
    zoneEndDrag();
  });
})();

// Builds the on-model mm chips: two per zone ring, plus two "scale" chips
// marking the wall's own base (t=0) and top (t=1) -- the model's total
// height, shown right where the user is already looking instead of only in
// the Model step's own Height field. Called once after every showZoneRings()
// rebuild (which already runs on every debounced preview regen -- rebuilding
// <=18 tiny <div>s at that cadence is the same cost class as the rings
// themselves, so no pooling).
// Hoisted to module scope (was a zoneLabelsRebuild-local closure) so
// zoneLabelSyncRing below can reuse the exact same mm-text formatting during
// a live drag, instead of re-deriving it.
function zoneLabelSetText(el, mm, metaText) {
  el.textContent = '';
  el.appendChild(document.createTextNode(mm.toFixed(2) + ' mm'));
  if (metaText) {
    const meta = document.createElement('span');
    meta.className = 'zone-tag-meta';
    meta.textContent = metaText;
    el.appendChild(meta);
  }
}

// Double-click an on-model zone-edge chip to type its mm value directly,
// instead of only being able to drag it (or go through the modal's row
// inputs). Not offered on the two scale chips (zoneIdx -1, base/top) -- they
// show the wall's own fixed extent, not a zone edge, so there is nothing for
// them to commit. Routes the actual mutation through window.__zoneRingDrag
// (== designer.js's setZoneEdge) -- the SAME single funnel the in-model ring
// drag and the modal axis drag already share -- so a typed value can never
// disagree with what a drag would have clamped it to.
function zoneLabelBeginEdit(label) {
  if (label.zoneIdx < 0) return;
  if (label.el.querySelector('input')) return;   // already editing this chip
  const el = label.el;
  const mm = window.__zoneMmFromT ? window.__zoneMmFromT(label.t) : 0;
  el.textContent = '';
  const inp = document.createElement('input');
  inp.type = 'text';
  inp.inputMode = 'decimal';
  inp.className = 'zone-tag-input';
  inp.value = mm.toFixed(2);
  el.appendChild(inp);
  zoneLabelEditingEl = el;   // zoneLabelsSync's collision-cull skips this element -- see its own comment

  let settled = false;
  function settle(commit) {
    if (settled) return;   // Enter settles directly; the blur it triggers must not settle twice
    settled = true;
    if (zoneLabelEditingEl === el) zoneLabelEditingEl = null;
    if (commit && inp.value !== mm.toFixed(2)) {     // untouched: the box shows a rounded number
      const v = parseFloat(inp.value);
      // Reject, never clamp, anything that isn't a real finite number --
      // the same rule the modal row's own From/To (mm) inputs already
      // follow (designer.js's numField handlers: bad input is refused, not
      // silently coerced into something that then flows onward).
      if (!Number.isNaN(v) && Number.isFinite(v) && window.__zoneTFromMm && window.__zoneRingDrag) {
        window.__zoneRingDrag(label.zoneIdx, label.edge, window.__zoneTFromMm(v), false);
        // setZoneEdge (designer.js) just persisted, re-armed the debounced
        // preview, and -- since neither drag flag is set here -- ran its
        // OWN full refreshZoneRings(), which already tore down and rebuilt
        // every ring and every label chip. This element is already gone
        // from the DOM; nothing left to restore.
        return;
      }
    }
    // Cancelled, or the typed value didn't parse: put the chip's own text
    // back exactly as zoneLabelsRebuild would have. No mutation happened,
    // so no rebuild is coming to do this for us.
    zoneLabelSetText(el, window.__zoneMmFromT ? window.__zoneMmFromT(label.t) : 0, null);
  }
  inp.addEventListener('keydown', function (e) {
    if (e.key === 'Enter') { e.preventDefault(); settle(true); }
    else if (e.key === 'Escape') { e.preventDefault(); settle(false); }
    e.stopPropagation();   // never let Enter/Escape reach a global shortcut
    // (undo, the ring-drag Escape-revert, etc.)
  });
  inp.addEventListener('blur', function () { settle(true); });   // click-away commits, like a normal inline edit
  inp.focus();
  inp.select();
}

function zoneLabelsRebuild() {
  if (!zoneRings.length) { zoneLabels = []; if (zoneLabelHost) zoneLabelHost.innerHTML = ''; return; }
  if (!zoneLabelHost) {
    zoneLabelHost = document.createElement('div');
    zoneLabelHost.className = 'zone-tags';
    wrap.appendChild(zoneLabelHost);
  }
  zoneLabelHost.innerHTML = '';
  zoneLabels = [];

  function makeChip(cls, color) {
    const el = document.createElement('div');
    el.className = cls;
    if (color) el.style.color = color;
    zoneLabelHost.appendChild(el);
    return el;
  }
  zoneRings.forEach(function (ring, i) {
    if (!ring.basis) return;
    const el = makeChip('zone-tag', ring.colorHex);
    const mm = window.__zoneMmFromT ? window.__zoneMmFromT(ring.t) : 0;
    zoneLabelSetText(el, mm, null);
    const entry = {
      el: el, basis: ring.basis, t: ring.t,
      zoneIdx: ring.zoneIdx, edge: ring.edge, ringIdx: i,
      // Beats a scale chip's prio 2 on collision (see that push below) --
      // a zone edge is the actionable, double-click-editable one of the
      // two, and a zone parked at t=0/1 would otherwise sit exactly on top
      // of "0.00 mm base"/"...top" and lose every tie to it, making that
      // edge permanently unreachable (can't hover/double-click what's
      // hidden). Also reprioritised to 0 in zoneLabelsSync() for whichever
      // zone is hovered/dragged/being edited, ahead of every other zone.
      prio: 1
    };
    zoneLabels.push(entry);
    el.addEventListener('dblclick', function (e) {
      e.stopPropagation();   // never let it reach the canvas underneath (ring pick/orbit)
      zoneLabelBeginEdit(entry);
    });
  });

  const baseArr = zoneRingPositionsAt(0), topArr = zoneRingPositionsAt(1);
  const baseBasis = zoneBasisFromPositions(baseArr), topBasis = zoneBasisFromPositions(topArr);
  if (baseBasis) {
    const el = makeChip('zone-tag zone-tag-scale', null);
    zoneLabelSetText(el, window.__zoneMmFromT ? window.__zoneMmFromT(0) : 0, 'base');
    // prio 2, below a zone chip's prio 1 (see that push above): the wall's
    // own extent mark is informational only, not editable, and the mm value
    // it shows is redundant with a zone edge parked at the same height --
    // it should be the one to yield a collision, not the one blocking a
    // real edge from ever being reachable.
    zoneLabels.push({ el: el, basis: baseBasis, t: 0, zoneIdx: -1, edge: null, prio: 2 });
  }
  if (topBasis) {
    const el = makeChip('zone-tag zone-tag-scale', null);
    zoneLabelSetText(el, window.__zoneMmFromT ? window.__zoneMmFromT(1) : 0, 'top');
    zoneLabels.push({ el: el, basis: topBasis, t: 1, zoneIdx: -1, edge: null, prio: 2 });
  }

  zoneLabelsSync();
}

// Keeps a single ring's chip (text + reprojection basis) in step with the
// ring during a live drag, without a full zoneLabelsRebuild() (which would
// tear down and recreate every chip's DOM element every drag frame). Matched
// by (zoneIdx, edge) rather than array index -- same reasoning as the
// hover re-resolve in showZoneRings -- so it can't silently update the wrong
// chip if array ordering ever changes. Called from zoneRingApplyT, which
// every drag path (axis-drag, in-model edge-drag, in-model band-slide)
// already funnels through, so this needs no new call sites of its own.
function zoneLabelSyncRing(ring) {
  // A ring's basis can legitimately come back null near an edge (t->0/1,
  // zoneRingPositionsAt running off the sampled wall buffer) -- mirrors the
  // guard zoneLabelsRebuild already has for the same reason (its own
  // "if(!ring.basis) return;" a few lines up). Skipping here leaves the
  // label showing its last good position/text for one frame rather than
  // poisoning it with a null basis, which zoneLabelsSync's per-frame
  // reprojection (render(), via l.basis.cx/.cz/.r) would then dereference
  // and crash on -- exactly what __zoneRingsMoveZone's new call into this
  // function (the modal axis drag path) started hitting at extreme t.
  if (!ring.basis) return;
  const l = zoneLabels.find(function (o) { return o.zoneIdx === ring.zoneIdx && o.edge === ring.edge; });
  if (!l) return;
  l.t = ring.t;
  l.basis = ring.basis;
  const mm = window.__zoneMmFromT ? window.__zoneMmFromT(ring.t) : 0;
  zoneLabelSetText(l.el, mm, null);
}

// Reprojects every label to the current camera, every render() -- same
// per-frame DOM-tracks-a-3D-point idiom as the measure tag / cage tag.
// Exposed as window.__zoneLabelSync for the same TDZ reason those use.
function zoneLabelsSync() {
  if (!zoneLabelHost) return;
  if (!zoneLabels.length) { zoneLabelHost.style.display = 'none'; return; }
  zoneLabelHost.style.display = '';

  const meta = window.__previewWallMeta;
  if (!meta) { zoneLabels.forEach(function (l) { l.el.style.display = 'none'; }); return; }

  // Screen-right direction in world XZ, once per sync -- every chip anchors
  // to its ring's silhouette edge along this same direction, so the whole
  // column of chips lines up vertically rather than scattering around the
  // model.
  let fx = camera.position.x - controls.target.x, fz = camera.position.z - controls.target.z;
  const flen = Math.hypot(fx, fz);
  if (flen < 1e-6) { fx = 0; fz = 1; } else { fx /= flen; fz /= flen; }
  const rightX = fz, rightZ = -fx;

  const rect = renderer.domElement.getBoundingClientRect();
  const v = new THREE.Vector3();
  const placed = [];   // {sy} of chips already placed, for the collision cull

  const hoveredZone = zoneRingActive >= 0 ? zoneRings[zoneRingActive].zoneIdx
    : (zoneRingHover >= 0 ? zoneRings[zoneRingHover].zoneIdx : zoneBandHover);

  const ordered = zoneLabels.slice().sort(function (a, b) {
    const pa = (hoveredZone >= 0 && a.zoneIdx === hoveredZone) ? 0 : a.prio;
    const pb = (hoveredZone >= 0 && b.zoneIdx === hoveredZone) ? 0 : b.prio;
    return pa - pb;
  });

  ordered.forEach(function (l) {
    const y = meta.wallOff + l.t * meta.height;   // EXACT -- not the ring's own sampled Y,
    // so the printed number and the chip's
    // height can never disagree.
    v.set(l.basis.cx + rightX * l.basis.r, y, l.basis.cz + rightZ * l.basis.r).project(camera);
    if (v.z < -1 || v.z > 1) { l.el.style.display = 'none'; return; }
    const sx = rect.left + (v.x + 1) / 2 * rect.width;
    const sy = rect.top + (1 - v.y) / 2 * rect.height;

    // Also immune to the collision cull below while its inline edit <input>
    // is open -- getting hidden mid-edit would strand a focused, invisible
    // input the user is actively typing into.
    const isHovered = (hoveredZone >= 0 && l.zoneIdx === hoveredZone) || l.el === zoneLabelEditingEl;
    for (let i = 0; i < placed.length; i++) {
      if (!isHovered && Math.abs(placed[i] - sy) < ZONE_LABEL_GAP_PX) {
        l.el.style.display = 'none';
        return;
      }
    }
    placed.push(sy);

    l.el.style.display = '';
    l.el.style.top = Math.round(sy) + 'px';
    let left = sx + ZONE_LABEL_OFF_PX;
    const w = l.el.offsetWidth;
    if (left + w > rect.left + rect.width - 6) left = sx - w - ZONE_LABEL_OFF_PX;
    left = Math.max(rect.left + 6, left);
    l.el.style.left = Math.round(left - rect.left) + 'px';

    if (l.el === zoneLabelEditingEl) return;   // its only child is the <input> -- nothing below to sync
    // Derived facts (span, zone number) only on the HOVERED/DRAGGED zone's
    // HI chip -- present on engagement, never competing with the mm.
    const metaSpan = l.el.querySelector('.zone-tag-meta');
    if (metaSpan && l.zoneIdx === -1) return;   // scale chip keeps its own fixed meta text
    if (isHovered && l.edge === 'hi') {
      const lo = zoneLabels.find(function (o) { return o.zoneIdx === l.zoneIdx && o.edge === 'lo'; });
      const span = lo ? Math.abs(l.t - lo.t) * meta.height : 0;
      const text = 'span ' + span.toFixed(2) + ' mm, zone ' + (l.zoneIdx + 1);
      if (metaSpan) metaSpan.textContent = text;
      else {
        const s = document.createElement('span');
        s.className = 'zone-tag-meta';
        s.textContent = text;
        l.el.appendChild(s);
      }
    } else if (metaSpan) {
      metaSpan.remove();
    }
  });
}
window.__zoneLabelSync = zoneLabelsSync;

window.showZoneRings = function (zonesList) {
  if (!zonesList || !zonesList.length || (typeof viewerModeActive === 'function' && viewerModeActive())) {
    window.hideZoneRings();
    return;
  }
  // Rebuild wholesale -- cheap (at most 2*ZONE_MAX = 16 rings), and simpler
  // than diffing against the previous set. Guarded against a concurrent drag
  // by the caller (designer.js's refreshZoneRings checks
  // window.__zoneRingDragActive before ever calling this).
  const wasHoverIdx = zoneRingHover >= 0 ? zoneRings[zoneRingHover] : null;
  const wasBandHover = zoneBandHover;
  if (zoneRingGroup) {
    zoneRings.forEach(function (r) { r.line.geometry.dispose(); r.line.material.dispose(); });
    scene.remove(zoneRingGroup);
  }
  zoneRingGroup = new THREE.Group();
  zoneRings = [];
  zonesList.forEach(function (zi) {
    const color = new THREE.Color(zi.color);
    [['lo', zi.t_lo], ['hi', zi.t_hi]].forEach(function (pair) {
      const edge = pair[0], t = pair[1];
      const posArr = zoneRingPositionsAt(t);
      if (!posArr) return;
      const geo = new THREE.BufferGeometry();
      geo.setAttribute('position', new THREE.Float32BufferAttribute(posArr, 3));
      const mat = new THREE.LineBasicMaterial({
        color: color, depthTest: false, depthWrite: false,
        transparent: true, opacity: 1.0
      });
      const line = new THREE.LineLoop(geo, mat);
      line.renderOrder = 21;   // one above the cage dots' 20 -- a ring is a
      // coarser target and must not hide behind
      // the semi-transparent draft.
      zoneRingGroup.add(line);
      // ring.color is the ring's OWN, un-lerped colour -- zoneRingSetHoverStyle
      // below lerps material.color toward white and must always have this to
      // lerp FROM, never the (possibly already-lit) current material.color.
      const ring = { zoneIdx: zi.idx, edge: edge, line: line, t: t, colorHex: zi.color, color: color };
      zoneRingApplyT(ring, t);   // fills in k0/basis (pos/geometry already set above)
      zoneRings.push(ring);
    });
  });
  scene.add(zoneRingGroup);
  // Re-resolve hover by (zoneIdx, edge)/(zoneIdx) rather than array index --
  // the rebuild may have changed ordering/count.
  zoneRingHover = -1;
  if (wasHoverIdx) {
    for (let i = 0; i < zoneRings.length; i++) {
      if (zoneRings[i].zoneIdx === wasHoverIdx.zoneIdx && zoneRings[i].edge === wasHoverIdx.edge) {
        zoneRingHover = i; break;
      }
    }
  }
  zoneBandHover = -1;
  if (wasBandHover >= 0 && zoneRings.some(function (r) { return r.zoneIdx === wasBandHover; })) {
    zoneBandHover = wasBandHover;
  }
  zoneRingSetHoverStyle();
  zoneLabelsRebuild();
  pointerRepick();
  render();
};

// Moves one zone's two existing rings to new edge heights IN PLACE, instead
// of showZoneRings()'s wholesale dispose-and-rebuild of every ring and every
// label chip -- that rebuild is fine paid once per debounced preview regen
// (its caller, refreshZoneRings), not once per pointermove. Used only by the
// modal axis-handle drag (designer.js's setZoneEdge), which -- unlike the
// in-model ring drag -- has no live ring object of its own to update
// directly. Returns false (do nothing else) when this zone currently has no
// live rings to move, e.g. the design is out of zone-overrides scope, the
// zone is disabled, or the modal just opened and showZoneRings() hasn't run
// yet -- the caller falls back to the full refresh in that case.
window.__zoneRingsMoveZone = function (zoneIdx, tLo, tHi) {
  if (!zoneRings.length) return false;
  let matched = false;
  zoneRings.forEach(function (r) {
    if (r.zoneIdx !== zoneIdx) return;
    matched = true;
    zoneRingApplyT(r, r.edge === 'lo' ? tLo : tHi);
    // zoneRingApplyT's OWN call to zoneLabelSyncRing is gated on
    // window.__zoneRingDragActive (false here -- this is the modal path,
    // not the in-model one), because during showZoneRings()'s rebuild
    // zoneLabels still holds the previous build's about-to-be-discarded
    // elements (see that gate's own comment). Call it explicitly instead --
    // no double call, since the in-model path never reaches this function.
    zoneLabelSyncRing(r);
  });
  if (matched) render();
  return matched;
};

window.hideZoneRings = function () {
  const had = !!zoneRingGroup;     // runs after every draft; nothing to hide, nothing to redraw
  if (zoneRingGroup) {
    zoneRings.forEach(function (r) { r.line.geometry.dispose(); r.line.material.dispose(); });
    scene.remove(zoneRingGroup);
    zoneRingGroup = null;
  }
  zoneRings = [];
  zoneRingHover = -1;
  zoneBandHover = -1;
  if (zoneRingActive >= 0) controls.enabled = true;   // hidden under a live drag: give the view back
  zoneRingActive = -1;
  zoneDragBody = false;
  window.__zoneRingDragActive = false;
  zoneSetHoverLock(false);
  zoneLabels = [];
  if (zoneLabelHost) zoneLabelHost.innerHTML = '';
  if (had) {
    pointerLook();
    render();
  }
};

// Test/debug hook, mirroring window.__cageDebug's shape and purpose.
window.__zoneDebug = function () {
  const rect = renderer.domElement.getBoundingClientRect();
  function screenOf(ring) {
    if (!ring.pos) return null;
    const v = new THREE.Vector3(ring.pos[0], ring.pos[1], ring.pos[2]).project(camera);
    if (v.z < -1 || v.z > 1) return null;
    return [rect.left + (v.x + 1) / 2 * rect.width, rect.top + (1 - v.y) / 2 * rect.height];
  }
  return {
    canvas: { left: rect.left, top: rect.top, width: rect.width, height: rect.height },
    ringCount: zoneRings.length,
    hover: zoneRingHover, bandHover: zoneBandHover,
    dragActive: zoneRingActive >= 0, dragBody: zoneDragBody, dragSlide: zoneDragSlide,
    controlsEnabled: controls.enabled,
    hoverLocked: controls.mouseButtons.LEFT === null,
    rings: zoneRings.map(function (r) {
      return { zoneIdx: r.zoneIdx, edge: r.edge, t: r.t, k0: r.k0, screen: screenOf(r) };
    }),
    labels: zoneLabels.map(function (l) {
      return {
        text: l.el.textContent, visible: l.el.style.display !== 'none',
        color: l.el.style.color, screen: [parseFloat(l.el.style.left) || 0, parseFloat(l.el.style.top) || 0]
      };
    }),
    bandPickAt: function (x, y) { return zoneBandPickAt(x, y); }
  };
};

// ---- measure tool -----------------------------------------------------------
// A read-only instrument. It reports distances read off whatever is already
// on screen -- the loaded G-code's toolpath in G-code Viewer mode, or the
// live draft preview in Design mode -- and it never writes G-code or feeds a
// value back into the design. See measureSourceArr() for which one backs a
// given pick.
//
// What the numbers mean, precisely: every figure is measured on the toolpath
// CENTRELINE, which is not what calipers read off the finished part. A bead
// straddles its centreline, so the printed wall stands half a line width
// further out on each side -- an outer diameter is centreline + one full line
// width, a bore is centreline - one full line width. The card prints those two
// derived figures beside the measured one and labels them derived, rather than
// folding the correction in silently. A dimension that quietly means something
// other than what you would measure is how a lid gets printed to the wrong
// size.
//
// Picks snap to the toolpath and never to empty space, so the same spot clicked
// twice gives the same number.

const MEASURE_CELL = 2.0;       // pick-grid cell size (mm)
const MEASURE_STEP = 1.0;       // max spacing between pick samples along a segment (mm)
const MEASURE_PICK_PX = 14;     // screen-space pick radius (CSS px), as CAGE_PICK_PX
const MEASURE_CLICK_PX = 5;     // pointer travel under which a press counts as a click
const MEASURE_COL = 0x22d3ee;   // mirrors --measure in style.css -- keep the two in step
const MEASURE_MIN_RING = 12;    // fewest band samples that can define a cross-section
// Largest angular gap to the far side of a cross-section that still counts as
// "closed". Past this there is no opposite wall within reach and the diameter
// is withheld rather than measured to whatever happened to be nearest.
const MEASURE_OPP_RAD = 0.25;   // radians (~14 deg)
const MEASURE_BAND_MAX = 2.0;   // widest half-band the ring search will grow to (mm)
const MEASURE_BINS = 72;        // angular sectors (5 deg) used to trace the outer profile

let measureOn = false;
let measureMode = 'span';       // 'span' = point to point, 'ring' = radius/diameter
let measurePts = [];            // picked world-space points, in click order
let measureHoverPt = null;      // ghost point under the cursor, or null
let measureRingInfo = null;     // measureRing() result for the current ring pick
let measureGroup = null;        // scene overlay (markers + spans)
let measureLineMat = null;      // shared fat-line material for the overlay
let measureTagEl = null;        // floating value tag over the canvas
let measureTagPos = null;       // world anchor for that tag, or null when hidden
let measureDownX = 0, measureDownY = 0, measureDownOK = false;
let measureHoverX = 0, measureHoverY = 0, measureHoverRAF = 0;
let measureListenersBound = false;

// Pick cloud: one sample every MEASURE_STEP mm (or less) along the extrude
// path, plus the segment each sample came from -- so a pick can be refined onto
// the exact segment, and so segments the scrubber has not revealed yet can be
// excluded.
let msX = null, msY = null, msZ = null, msSeg = null, msEvenN = 0;
let msGrid = null;              // Map "ix,iy,iz" -> array of sample indices

const msRaycaster = new THREE.Raycaster();
const msNDC = new THREE.Vector2();
const msPoint = new THREE.Vector3();
const msProj = new THREE.Vector3();

function measureKey(x, y, z) {
  return Math.floor(x / MEASURE_CELL) + ',' + Math.floor(y / MEASURE_CELL) + ',' +
    Math.floor(z / MEASURE_CELL);
}

// Which flat [x0,y0,z0,x1,y1,z1,...] segment array the measure tool reads
// from right now: the loaded G-code's world-space extrude path in G-code
// Viewer mode, or the live draft preview's in Design mode. Both share the
// same layout and world-space coordinates (previewPositions is exactly what
// showPreview() draws), so every function below can stay agnostic of which
// one it got.
function measureSourceArr() {
  return viewerModeActive() ? extArr : previewPositions;
}

function measureBuildGrid() {
  msX = msY = msZ = msSeg = null;
  msGrid = null;
  const arr = measureSourceArr();
  if (!arr || arr.length < 6) return;
  const nSeg = arr.length / 6;
  const xs = [], ys = [], zs = [], sg = [], ends = [];
  for (let s = 0; s < nSeg; s++) {
    const b = s * 6;
    const ax = arr[b], ay = arr[b + 1], az = arr[b + 2];
    const dx = arr[b + 3] - ax, dy = arr[b + 4] - ay, dz = arr[b + 5] - az;
    // Long moves (a calibration disk's straight fills) would otherwise only
    // register at their endpoints, and clicking the middle of one would snap
    // the marker to an end. Subdivide anything longer than MEASURE_STEP.
    const n = Math.max(1, Math.ceil(Math.sqrt(dx * dx + dy * dy + dz * dz) / MEASURE_STEP));
    for (let k = 0; k < n; k++) {
      const t = k / n;
      xs.push(ax + dx * t); ys.push(ay + dy * t); zs.push(az + dz * t); sg.push(s);
    }
    // The next segment normally starts where this one ends. After a travel it
    // does not, and the end of the line could not be picked at all.
    const nb = b + 6;
    if (nb < arr.length && (arr[nb] !== arr[b + 3] || arr[nb + 1] !== arr[b + 4] || arr[nb + 2] !== arr[b + 5])) {
      ends.push(s);
    }
  }
  const lb = (nSeg - 1) * 6;                        // close with the final vertex
  xs.push(arr[lb + 3]); ys.push(arr[lb + 4]); zs.push(arr[lb + 5]); sg.push(nSeg - 1);
  // Last, and left out of the ring average (msEvenN): the end of a closed ring
  // is its start again, and counting that spot twice pulls the centre over.
  msEvenN = xs.length;
  for (const s of ends) {
    const b = s * 6;
    xs.push(arr[b + 3]); ys.push(arr[b + 4]); zs.push(arr[b + 5]); sg.push(s);
  }

  msX = new Float32Array(xs); msY = new Float32Array(ys); msZ = new Float32Array(zs);
  msSeg = new Uint32Array(sg);
  msGrid = new Map();
  for (let i = 0; i < msX.length; i++) {
    const key = measureKey(msX[i], msY[i], msZ[i]);
    const cell = msGrid.get(key);
    if (cell) cell.push(i); else msGrid.set(key, [i]);
  }
}

// How much of the print is currently on screen. Measuring a wall the scrubber
// has not drawn yet would report a number for something the user cannot see.
// A fresh InstancedBufferGeometry starts at Infinity (= draw everything).
// Design mode has no scrubber -- the whole draft is always on screen.
function measureDrawnSegs() {
  if (!viewerModeActive()) return previewPositions ? previewPositions.length / 6 : 0;
  if (!pathObj || !extArr) return 0;
  const n = pathObj.count;
  const all = extArr.length / 6;
  return (n == null || !isFinite(n)) ? all : Math.min(n, all);
}

// Millimetres per on-screen pixel at `dist` from the camera. The pick
// tolerance is defined in CSS pixels and converted through this, so it stays a
// constant on-screen size at every zoom level instead of getting unusably tight
// when you zoom out.
function measureMmPerPx(dist) {
  const h = wrap.clientHeight || 1;
  return 2 * dist * Math.tan(camera.fov * Math.PI / 360) / h;
}

// Slab test: [entry, exit] parameters of `ray` through the drawn model's
// bounds, padded so a pick just off the surface still starts marching inside.
// null when the ray misses the model entirely.
//
// G-code Viewer mode uses lastData's PRINTER-space bounds (BED_X/BED_Y below
// convert them to world), because parseGcode already computed them. Design
// mode has no such record: previewBounds is computed straight off the draft's
// own vertices in showPreview(), which are already world-space, so no BED
// conversion applies there.
function measureRaySpan(ray, pad) {
  let lo, hi;
  if (viewerModeActive()) {
    if (!lastData) return null;
    const d = lastData;
    // World Z runs OPPOSITE printer Y (wz = cy - printerY), so the printer-Y
    // span [miny, maxy] maps to the world-Z span [cy-maxy, cy-miny] -- max and
    // min swap sides. Subtracting cy from each without the flip gave the
    // mirror-image slab, which for an off-centre model does not contain the
    // model at all and made every measure pick miss.
    lo = [d.minx - fileBed[0] - pad, d.minz - pad, fileBed[1] - d.maxy - pad];
    hi = [d.maxx - fileBed[0] + pad, d.maxz + pad, fileBed[1] - d.miny + pad];
  } else {
    if (!previewBounds) return null;
    const b = previewBounds;
    lo = [b.minx - pad, b.miny - pad, b.minz - pad];
    hi = [b.maxx + pad, b.maxy + pad, b.maxz + pad];
  }
  const o = [ray.origin.x, ray.origin.y, ray.origin.z];
  const v = [ray.direction.x, ray.direction.y, ray.direction.z];
  let t0 = 0, t1 = Infinity;
  for (let a = 0; a < 3; a++) {
    if (Math.abs(v[a]) < 1e-9) {
      if (o[a] < lo[a] || o[a] > hi[a]) return null;   // parallel and outside the slab
      continue;
    }
    let ta = (lo[a] - o[a]) / v[a], tb = (hi[a] - o[a]) / v[a];
    if (ta > tb) { const s = ta; ta = tb; tb = s; }
    if (ta > t0) t0 = ta;
    if (tb < t1) t1 = tb;
    if (t0 > t1) return null;
  }
  return [t0, t1];
}

// Closest point on extrude segment `s` to `ray`, clamped to the segment ends.
// Standard closest-approach between two lines; the ray direction is unit
// length, so its own squared length drops out of the denominator.
function measureClosestOnSeg(s, ray, out) {
  const arr = measureSourceArr();
  const b = s * 6;
  const ax = arr[b], ay = arr[b + 1], az = arr[b + 2];
  const ux = arr[b + 3] - ax, uy = arr[b + 4] - ay, uz = arr[b + 5] - az;
  const o = ray.origin, d = ray.direction;
  const wx = ax - o.x, wy = ay - o.y, wz = az - o.z;
  const uu = ux * ux + uy * uy + uz * uz;
  const ud = ux * d.x + uy * d.y + uz * d.z;
  const uw = ux * wx + uy * wy + uz * wz;
  const dw = d.x * wx + d.y * wy + d.z * wz;
  const den = uu - ud * ud;
  let f = (den > 1e-9) ? (ud * dw - uw) / den : 0;
  if (f < 0) f = 0; else if (f > 1) f = 1;
  return out.set(ax + ux * f, ay + uy * f, az + uz * f);
}

// Nearest toolpath point under (clientX, clientY), or null. Marches the camera
// ray through the sample grid rather than projecting every vertex: a 3 MB
// G-code file is well over 100k segments, and a full projection sweep on every
// pointermove would make the hover ghost stutter. Front-most wins, which is
// what "the point I am looking at" means on a surface.
function measurePick(clientX, clientY) {
  if (!msGrid) measureBuildGrid();
  if (!msGrid) return null;
  const drawn = measureDrawnSegs();
  if (drawn <= 0) return null;             // scrubbed to 0% -- nothing is on screen

  const rect = renderer.domElement.getBoundingClientRect();
  msNDC.x = ((clientX - rect.left) / rect.width) * 2 - 1;
  msNDC.y = -((clientY - rect.top) / rect.height) * 2 + 1;
  msRaycaster.setFromCamera(msNDC, camera);
  const ray = msRaycaster.ray;

  // Pad the bounds by the pick tolerance as well as a couple of cells: zoomed
  // right out, 14 px is several millimetres of world space, and a pick aimed at
  // the silhouette edge would otherwise never enter the box to start marching.
  const mmPerPx = measureMmPerPx(camera.position.distanceTo(controls.target));
  const span = measureRaySpan(ray, MEASURE_CELL * 2 + MEASURE_PICK_PX * mmPerPx);
  if (!span) return null;
  const ox = ray.origin.x, oy = ray.origin.y, oz = ray.origin.z;
  const dx = ray.direction.x, dy = ray.direction.y, dz = ray.direction.z;

  const seen = new Set();                 // each cell is scanned once per pick
  let best = -1, bestT = Infinity;
  for (let t = Math.max(span[0], 0); t <= span[1]; t += MEASURE_CELL) {
    const ix = Math.floor((ox + dx * t) / MEASURE_CELL);
    const iy = Math.floor((oy + dy * t) / MEASURE_CELL);
    const iz = Math.floor((oz + dz * t) / MEASURE_CELL);
    for (let a = -1; a <= 1; a++) for (let b = -1; b <= 1; b++) for (let c = -1; c <= 1; c++) {
      const key = (ix + a) + ',' + (iy + b) + ',' + (iz + c);
      if (seen.has(key)) continue;
      seen.add(key);
      const cell = msGrid.get(key);
      if (!cell) continue;
      for (let m = 0; m < cell.length; m++) {
        const i = cell[m];
        if (msSeg[i] >= drawn) continue;             // not drawn at this scrub position
        const wx = msX[i] - ox, wy = msY[i] - oy, wz = msZ[i] - oz;
        const along = wx * dx + wy * dy + wz * dz;
        if (along <= 0 || along >= bestT) continue;  // behind the camera, or already beaten
        const px = wx - dx * along, py = wy - dy * along, pz = wz - dz * along;
        if (Math.sqrt(px * px + py * py + pz * pz) > MEASURE_PICK_PX * measureMmPerPx(along)) continue;
        bestT = along; best = i;
      }
    }
  }
  if (best < 0) return null;

  // Refine onto the exact segment the winning sample came from, so the reading
  // is the toolpath itself and not the sampling lattice.
  measureClosestOnSeg(msSeg[best], ray, msPoint);
  return { point: msPoint.clone(), seg: msSeg[best] };
}

// ---------------------------------------------------------------------------
// Right-click context menu on the 3-D model: Zone Overrides entry point.
// "Right-click model on the build plate" per the feature brief -- the other
// entry point is #zone-btn in the Texture step (designer.js), for anyone who
// never discovers the right-click. Design mode only: Zone Overrides is a
// generation-time parameter of the CURRENT design, not a property of
// whatever G-code happens to be loaded in G-code Viewer mode, so the native
// browser menu is left alone there.
// ---------------------------------------------------------------------------
// Chrome colour (subsystem identity: entry button, modal, context-menu dot)
// stays --zone / ZONE_PALETTE[0] -- see ZONE_PALETTE's own definition below
// for the per-zone identity palette this feature actually paints bands with.
const CTX_DRAG_PX = 4;       // pointer travel past which a right-press counts as a pan, not a click

let ctxDownX = 0, ctxDownY = 0, ctxDownButton = -1;
renderer.domElement.addEventListener('pointerdown', function (e) {
  ctxDownButton = e.button;
  ctxDownX = e.clientX; ctxDownY = e.clientY;
}, true);

const ctxMenuEl = document.getElementById('canvas-ctx-menu');

function hideCtxMenu() {
  if (ctxMenuEl) ctxMenuEl.style.display = 'none';
}

// Context-aware: right-clicking a spot already inside a zone's band leads
// with editing/removing THAT zone; right-clicking bare model offers to add
// one there; "Zone Overrides..." (the all-zones form) is always present.
// "Add zone here" never opens the modal -- the zone appears with its rings
// and mm labels immediately, ready to drag; the modal is reached only when
// the user actually wants to set a texture (see openModal's own comment in
// designer.js for why every add used to force it open, and the friction
// that caused).
function openCtxMenu(clientX, clientY) {
  if (!ctxMenuEl || !window.__openZoneModal) return;
  // Force a fresh pick grid: msGrid only rebuilds itself when null (see
  // measurePick's own comment), so a right-click right after editing a
  // slider would otherwise pick against the PREVIOUS draft's geometry.
  msGrid = null;
  const hit = measurePick(clientX, clientY);
  const seedT = (hit && hit.point && window.__zoneTFromWorldY)
    ? window.__zoneTFromWorldY(hit.point.y) : null;
  const bandIdx = zoneBandPickAt(clientX, clientY);

  if (seedT == null && bandIdx < 0) {
    if (window.__openPresetMenu) {
      window.__openPresetMenu(clientX, clientY);
      return;
    }
  }

  ctxMenuEl.innerHTML = '';

  function addItem(label, swatchColor, onClick, disabled) {
    const item = document.createElement('button');
    item.type = 'button';
    item.className = 'ctx-item';
    if (disabled) item.disabled = true;
    const dot = document.createElement('span');
    dot.className = swatchColor ? 'zo-row-swatch' : 'zo-dot active';
    if (swatchColor) dot.style.background = swatchColor;
    item.appendChild(dot);
    item.appendChild(document.createTextNode(label));
    if (!disabled) item.addEventListener('click', function () { hideCtxMenu(); onClick(); });
    ctxMenuEl.appendChild(item);
    return item;
  }
  function addSep() {
    const sep = document.createElement('div');
    sep.className = 'ctx-sep';
    ctxMenuEl.appendChild(sep);
  }

  if (bandIdx >= 0) {
    const ring = zoneRings.find(function (r) { return r.zoneIdx === bandIdx; });
    const color = ring ? ring.colorHex : ZONE_PALETTE[0];
    addItem('Edit zone ' + (bandIdx + 1) + ' textures...', color, function () {
      window.__zoneOpenModalAt(bandIdx);
    });
    if (window.__zoneRemove) {
      addItem('Remove zone ' + (bandIdx + 1), color, function () {
        window.__zoneRemove(bandIdx);
      });
    }
    addSep();
  }

  if (seedT != null && window.__zoneAddAt) {
    const canAdd = !window.__zoneCanAdd || window.__zoneCanAdd();
    addItem(canAdd ? 'Add zone here' : 'Add zone here (max 8)', null, function () {
      window.__zoneAddAt(seedT);
    }, !canAdd);
  }

  addItem('Zone Overrides…', null, function () {
    window.__openZoneModal(null);
  });

  // Clamp inside the viewport, same idea as the parameter tooltip's own
  // position() -- a menu opened near the right/bottom edge must not overflow.
  ctxMenuEl.style.left = '0px'; ctxMenuEl.style.top = '0px';
  ctxMenuEl.style.display = 'block';
  const mw = ctxMenuEl.offsetWidth, mh = ctxMenuEl.offsetHeight;
  const margin = 8;
  let x = clientX, y = clientY;
  if (x + mw + margin > window.innerWidth) x = window.innerWidth - mw - margin;
  if (y + mh + margin > window.innerHeight) y = window.innerHeight - mh - margin;
  ctxMenuEl.style.left = Math.max(margin, Math.round(x)) + 'px';
  ctxMenuEl.style.top = Math.max(margin, Math.round(y)) + 'px';
}

if (ctxMenuEl) {
  renderer.domElement.addEventListener('contextmenu', function (e) {
    e.preventDefault();
    if (viewerModeActive()) return;                    // Design-mode tool only
    if (measureOn) return;                              // measure tool owns the pointer
    // Test the explicit drag flags, NOT controls.mouseButtons.LEFT -- that
    // also goes null on a mere HOVER (cageSetHoverLock/zoneSetHoverLock), so
    // testing it here would suppress the menu just because the pointer rests
    // on a cage handle or a Zone Overrides ring, not only during a real drag.
    if (window.__silDragActive || window.__zoneRingDragActive) return;
    const moved = Math.abs(e.clientX - ctxDownX) > CTX_DRAG_PX ||
      Math.abs(e.clientY - ctxDownY) > CTX_DRAG_PX;
    if (ctxDownButton === 2 && moved) return;            // right-drag pan, not a click
    openCtxMenu(e.clientX, e.clientY);
  });
  document.addEventListener('pointerdown', function (e) {
    if (ctxMenuEl.style.display !== 'none' && !ctxMenuEl.contains(e.target)) hideCtxMenu();
    if (window.__closePresetMenu) {
      const presetMenu = document.getElementById('preset-context-menu');
      if (presetMenu && presetMenu.style.display !== 'none' && !presetMenu.contains(e.target)) {
        window.__closePresetMenu();
      }
    }
  }, true);
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape') {
      hideCtxMenu();
      if (window.__closePresetMenu) window.__closePresetMenu();
    }
  });
  renderer.domElement.addEventListener('wheel', function () {
    hideCtxMenu();
    if (window.__closePresetMenu) window.__closePresetMenu();
  }, { passive: true });
  controls.addEventListener('change', function () {
    hideCtxMenu();
    if (window.__closePresetMenu) window.__closePresetMenu();
  });
}

// One horizontal cross-section through `p`, using samples within +/-`band` of
// its height. Returns the section's centroid (the local axis), the radius out
// to `p`, and the section's OUTER wall on both the pick's side and the far side.
//
// The outer wall is found by splitting the section into angular sectors and
// keeping the FARTHEST point in each. Taking the nearest point across from the
// pick instead is what the first cut of this did, and it read 36.0 mm across a
// vase whose base is 64.0 mm: the base is solid, so there is toolpath at every
// radius from the centre outwards, and the search happily returned an infill
// line near the middle and called it the far wall. Calipers close on the
// outside of a part, so the outside is what gets traced.
function measureRingAt(p, band, drawn) {
  const n = msX.length;
  let sx = 0, sz = 0, count = 0;
  for (let i = 0; i < msEvenN; i++) {
    if (msSeg[i] >= drawn) continue;
    if (Math.abs(msY[i] - p.y) > band) continue;
    sx += msX[i]; sz += msZ[i]; count++;
  }
  if (count < 3) return null;
  const cx = sx / count, cz = sz / count;

  const outR = new Float64Array(MEASURE_BINS);
  const outX = new Float64Array(MEASURE_BINS);
  const outY = new Float64Array(MEASURE_BINS);
  const outZ = new Float64Array(MEASURE_BINS);
  const used = new Uint8Array(MEASURE_BINS);
  for (let i = 0; i < n; i++) {
    if (msSeg[i] >= drawn) continue;
    if (Math.abs(msY[i] - p.y) > band) continue;
    const dx = msX[i] - cx, dz = msZ[i] - cz;
    const r = Math.hypot(dx, dz);
    let b = Math.floor((Math.atan2(dz, dx) + Math.PI) / (2 * Math.PI) * MEASURE_BINS);
    if (b < 0) b = 0; else if (b >= MEASURE_BINS) b = MEASURE_BINS - 1;
    if (!used[b] || r > outR[b]) {
      used[b] = 1; outR[b] = r; outX[b] = msX[i]; outY[b] = msY[i]; outZ[b] = msZ[i];
    }
  }

  // Nearest occupied sector to `ang`, plus how far off it is in radians. An
  // empty sector means the section genuinely has no wall in that direction at
  // this height, which the caller reports rather than papering over.
  function nearestBin(ang) {
    const binW = 2 * Math.PI / MEASURE_BINS;
    // Wrap into [0, MEASURE_BINS) first. Callers pass theta+PI for the far
    // side, which runs past 2*PI, and an unwrapped target made the distance
    // below come out NEGATIVE -- which then slid under every "is the section
    // closed" threshold unchallenged.
    let target = ((ang + Math.PI) / (2 * Math.PI) * MEASURE_BINS) % MEASURE_BINS;
    if (target < 0) target += MEASURE_BINS;
    let best = -1, bestOff = Infinity;
    for (let b = 0; b < MEASURE_BINS; b++) {
      if (!used[b]) continue;
      let off = Math.abs((b + 0.5) - target);
      if (off > MEASURE_BINS / 2) off = MEASURE_BINS - off;
      if (off < bestOff) { bestOff = off; best = b; }
    }
    // Discount half a sector: a fully covered section still lands up to half a
    // bin off the exact direction purely from binning, and reporting that as a
    // gap would overstate how open the section is.
    return { bin: best, off: Math.max(0, bestOff * binW - binW / 2) };
  }

  const radius = Math.hypot(p.x - cx, p.z - cz);
  const theta = Math.atan2(p.z - cz, p.x - cx);
  const near = nearestBin(theta);
  const far = nearestBin(theta + Math.PI);

  let coverage = 0, outerMin = Infinity, outerMax = -Infinity;
  for (let b = 0; b < MEASURE_BINS; b++) {
    if (!used[b]) continue;
    coverage++;
    if (outR[b] < outerMin) outerMin = outR[b];
    if (outR[b] > outerMax) outerMax = outR[b];
  }

  return {
    cx: cx, cz: cz, radius: radius, band: band, count: count,
    nearR: near.bin >= 0 ? outR[near.bin] : radius,
    farR: far.bin >= 0 ? outR[far.bin] : 0,
    gap: far.bin >= 0 ? far.off : Math.PI,
    nearPt: near.bin >= 0
      ? new THREE.Vector3(outX[near.bin], outY[near.bin], outZ[near.bin])
      : p.clone(),
    opp: far.bin >= 0
      ? new THREE.Vector3(outX[far.bin], outY[far.bin], outZ[far.bin])
      : new THREE.Vector3(cx, p.y, cz),
    coverage: coverage, bins: MEASURE_BINS,
    outerMin: coverage ? outerMin : 0, outerMax: coverage ? outerMax : 0
  };
}

// Cross-section through the picked point, widening the band until the section
// actually closes.
//
// It has to widen. This generator modulates Z by up to z_amp_max, so a
// horizontal slice cuts several spiral turns at whatever phase each is in, and
// a band sized for flat layers can come back as a few disconnected arcs. A
// centroid taken from arcs is not on the axis at all, and the radius read off
// it is wrong by a lot rather than a little. So the band grows until the far
// side is genuinely covered -- and the band that was used is printed on the
// card, because a reading smeared over 2 mm of height is a different claim
// from one taken over 0.2 mm.
function measureRing(p) {
  // lastData is only used below for its (optional) layer height, to pick a
  // starting band size -- it is not required for the ring search itself.
  // Gating the whole function on it meant Design mode, which has no
  // lastData until a file is actually loaded, could never form a
  // cross-section at all.
  if (!msX) return null;
  const drawn = measureDrawnSegs();
  if (drawn <= 0) return null;
  const lh = (lastData && lastData.meta && lastData.meta.layerHeight) || null;
  // Half a layer is the floor: a spiral vase climbs one layer height per
  // revolution, so a thinner band cannot contain a whole turn even on a
  // perfectly flat-layered print.
  let band = lh ? Math.max(lh * 0.55, 0.15) : 0.5;
  let out = null;
  for (; ;) {
    const got = measureRingAt(p, band, drawn);
    if (got) out = got;
    if (got && got.count >= MEASURE_MIN_RING && got.gap <= MEASURE_OPP_RAD) return got;
    if (band >= MEASURE_BAND_MAX) break;
    band = Math.min(band * 2, MEASURE_BAND_MAX);
  }
  return out;   // best effort; the caller reports the gap instead of a diameter
}

// ---- overlay ---------------------------------------------------------------
// Markers and spans deliberately ignore the depth buffer: a measurement you can
// only see when it happens to fall on the near side of the model is not much of
// a measurement. renderOrder keeps them above the toolpath.

function measureLineMaterial() {
  if (measureLineMat) return measureLineMat;
  measureLineMat = new LineMaterial({
    color: MEASURE_COL, linewidth: 2,
    worldUnits: false, depthTest: false, transparent: true
  });
  measureLineMat.resolution.set(wrap.clientWidth || 1, wrap.clientHeight || 1);
  return measureLineMat;
}

function measureDot(p, ghost) {
  const m = new THREE.Mesh(
    new THREE.SphereGeometry(ghost ? 0.55 : 0.8, 12, 8),
    new THREE.MeshBasicMaterial({
      color: MEASURE_COL, depthTest: false,
      transparent: true, opacity: ghost ? 0.45 : 1.0
    }));
  m.position.copy(p);
  m.renderOrder = 1000;
  return m;
}

// `pts` is a polyline; LineSegmentsGeometry wants explicit endpoint pairs.
function measureLine(pts) {
  const segs = [];
  for (let i = 0; i + 1 < pts.length; i++) {
    segs.push(pts[i].x, pts[i].y, pts[i].z, pts[i + 1].x, pts[i + 1].y, pts[i + 1].z);
  }
  const g = new LineSegmentsGeometry();
  g.setPositions(segs);
  const l = new LineSegments2(g, measureLineMaterial());
  l.renderOrder = 1000;
  return l;
}

function measureEnsureGroup() {
  if (!measureGroup) {
    measureGroup = new THREE.Group();
    scene.add(measureGroup);
  }
  return measureGroup;
}

function measureClearOverlay() {
  if (!measureGroup) return;
  while (measureGroup.children.length) {
    const c = measureGroup.children[0];
    measureGroup.remove(c);
    if (c.geometry) c.geometry.dispose();
    // The line material is shared and cached for the page lifetime; marker
    // materials are one per marker and must go with them.
    if (c.material && c.material !== measureLineMat) c.material.dispose();
  }
}

function measureSetTag(pos, text) {
  measureTagPos = pos;
  if (!measureTagEl) {
    measureTagEl = document.createElement('div');
    measureTagEl.className = 'measure-tag';
    wrap.appendChild(measureTagEl);
  }
  if (text != null) measureTagEl.textContent = text;
}

// Re-projects the floating tag. Called from render() through window.__measureSync
// so it tracks orbit, zoom and resize without a loop of its own.
function measureSync() {
  if (measureLineMat) measureLineMat.resolution.set(wrap.clientWidth || 1, wrap.clientHeight || 1);
  if (!measureTagEl) return;
  if (!measureOn || !measureTagPos) { measureTagEl.style.display = 'none'; return; }
  msProj.copy(measureTagPos).project(camera);
  if (msProj.z < -1 || msProj.z > 1) { measureTagEl.style.display = 'none'; return; }
  measureTagEl.style.display = '';
  measureTagEl.style.left = ((msProj.x + 1) / 2 * wrap.clientWidth) + 'px';
  measureTagEl.style.top = ((1 - msProj.y) / 2 * wrap.clientHeight) + 'px';
}
window.__measureSync = measureSync;

function measureMid(a, b) {
  return new THREE.Vector3((a.x + b.x) / 2, (a.y + b.y) / 2, (a.z + b.z) / 2);
}

function measureRedraw() {
  measureClearOverlay();
  measureTagPos = null;
  if (measureOn) {
    const g = measureEnsureGroup();
    if (measureMode === 'span') {
      for (let i = 0; i < measurePts.length; i++) g.add(measureDot(measurePts[i], false));
      if (measurePts.length >= 2) {
        g.add(measureLine([measurePts[0], measurePts[1]]));
        measureSetTag(measureMid(measurePts[0], measurePts[1]),
          measurePts[0].distanceTo(measurePts[1]).toFixed(2) + ' mm');
      } else if (measurePts.length === 1 && measureHoverPt) {
        // Rubber band: the span updates live as the cursor moves, so you can
        // see the number before committing the second point.
        g.add(measureDot(measureHoverPt, true));
        g.add(measureLine([measurePts[0], measureHoverPt]));
        measureSetTag(measureMid(measurePts[0], measureHoverPt),
          measurePts[0].distanceTo(measureHoverPt).toFixed(2) + ' mm');
      } else if (measureHoverPt) {
        g.add(measureDot(measureHoverPt, true));
      }
    } else {
      if (measureHoverPt && !measurePts.length) g.add(measureDot(measureHoverPt, true));
      if (measurePts.length) {
        const p = measurePts[0], r = measureRingInfo;
        g.add(measureDot(p, false));
        if (r) {
          const axis = new THREE.Vector3(r.cx, p.y, r.cz);
          const closed = r.gap <= MEASURE_OPP_RAD && r.radius > 0.05;
          // Axis tick: a short cross on the section centre, so it is obvious
          // which point the radius is being measured from.
          g.add(measureLine([new THREE.Vector3(r.cx - 1.5, p.y, r.cz),
          new THREE.Vector3(r.cx + 1.5, p.y, r.cz)]));
          g.add(measureLine([new THREE.Vector3(r.cx, p.y, r.cz - 1.5),
          new THREE.Vector3(r.cx, p.y, r.cz + 1.5)]));
          // The diameter is drawn across the outer wall, which is where it is
          // measured -- when the pick is on that wall the two coincide, and
          // when it is not (a pick on a solid base's infill) the line shows
          // plainly that the span is not the one through the picked point.
          g.add(measureLine(closed ? [r.nearPt, axis, r.opp] : [p, axis]));
          if (closed) {
            g.add(measureDot(r.opp, true));
            measureSetTag(axis, 'd ' + (r.nearR + r.farR).toFixed(2) + ' mm');
          } else {
            measureSetTag(measureMid(p, axis), 'r ' + r.radius.toFixed(2) + ' mm');
          }
        }
      }
    }
  }
  measureSync();
  render();
}

// ---- readout ---------------------------------------------------------------

function measureFmt(v) { return v.toFixed(2) + ' mm'; }

// Printer coordinates. The scene is bed-centred with Y up; the machine is
// corner-origin with Z up. Always report what the machine would call the point,
// so a number read here can be typed straight into G-code.
//
// Printer Y is the INVERSE of parseGcode's wz = cy - printerY, i.e.
// printerY = cy - worldZ -- NOT worldZ + cy. The un-negated form reported the
// mirror-image Y for every point, and this readout is documented as safe to
// type straight into G-code, so it was handing back a coordinate on the wrong
// side of the bed.
function measureFmtPt(p) {
  const mid = bedMid();
  return (p.x + mid[0]).toFixed(1) + ', ' + (mid[1] - p.z).toFixed(1) + ', ' + p.y.toFixed(1);
}

function measureRow(label, value, primary) {
  return '<div class="mrow' + (primary ? ' is-primary' : '') + '"><span>' + label +
    '</span><b>' + value + '</b></div>';
}

function measureSetHint(text) {
  const el = document.getElementById('measure-hint');
  if (el) el.textContent = text;
}

function measureRenderCard() {
  const body = document.getElementById('measure-read');
  if (!body) return;
  const modeIsViewer = viewerModeActive();
  // Line width is read off the loaded G-code's own header. In Design mode
  // there is no G-code yet -- reusing a value left over from a PREVIOUS
  // viewer session would derive bead offsets for this draft from an
  // unrelated file's line width, so it is withheld instead.
  const lw = modeIsViewer ? ((lastData && lastData.meta && lastData.meta.lineWidth) || null) : null;
  // What the picked points sit on, for wording that stays true in both modes.
  const src = modeIsViewer ? 'toolpath' : 'draft';
  let html = '', hint = '';

  if (measureMode === 'span') {
    if (measurePts.length < 2) {
      html = '<div class="measure-empty">Click two points on the model to span ' +
        'between them. Picks snap to the nearest ' + src + ' point.</div>';
      hint = measurePts.length ? 'Click the second point.' : 'Click the first point.';
    } else {
      const a = measurePts[0], b = measurePts[1];
      // World X is the machine's X, world Z its NEGATED Y, world Y its Z.
      const dx = b.x - a.x, dz = b.z - a.z, dh = b.y - a.y;
      html = measureRow('From X,Y,Z', measureFmtPt(a)) +
        measureRow('To X,Y,Z', measureFmtPt(b)) +
        measureRow('Distance', measureFmt(Math.sqrt(dx * dx + dz * dz + dh * dh)), true) +
        measureRow('Delta X', measureFmt(dx)) +
        measureRow('Delta Y', measureFmt(-dz)) +
        measureRow('Delta Z (height)', measureFmt(dh)) +
        measureRow('In the XY plane', measureFmt(Math.hypot(dx, dz))) +
        '<div class="measure-note">' + (modeIsViewer ? 'Toolpath' : 'Draft') +
        ' centreline, not the outside of the wall. ' + (lw
          ? 'The printed bead stands ' + (lw / 2).toFixed(2) + ' mm beyond it on each side.'
          : (modeIsViewer
            ? 'This file declares no line width, so the bead offset is unknown.'
            : 'Generate G-code to see the bead offset -- this draft has no line width yet.')) +
        '</div>';
      hint = 'Click again to start a new span.';
    }
  } else {
    if (!measurePts.length) {
      html = '<div class="measure-empty">Click a point on the wall. Reports the ' +
        'radius out to it and the diameter across the model at that height.</div>';
      hint = 'Click a point on the wall.';
    } else if (!measureRingInfo) {
      html = '<div class="measure-empty">Not enough of the model is drawn at this ' +
        'height to form a cross-section. ' +
        (modeIsViewer ? 'Scrub the timeline further along, or pick a point ' +
          'lower down.' : 'Pick a point lower down.') + '</div>';
      hint = 'No cross-section here.';
    } else {
      const p = measurePts[0], r = measureRingInfo;
      const closed = r.gap <= MEASURE_OPP_RAD && r.radius > 0.05;
      const dia = r.nearR + r.farR;
      // A pick that is not itself on the outer wall (the solid base of a vase,
      // or any infill) still has an honest radius, but the diameter beside it
      // is measured wall-to-wall and is NOT twice that radius. Say so rather
      // than letting the two numbers sit together implying they match.
      const inside = closed && r.radius < r.nearR - 0.05;
      html = measureRow('Point X,Y,Z', measureFmtPt(p)) +
        // printerY = cy - worldZ, as measureFmtPt above -- r.cz is a
        // world-space centre and needs the same inverse, not an offset.
        measureRow('Section centre', (r.cx + bedMid()[0]).toFixed(1) + ', ' +
          (bedMid()[1] - r.cz).toFixed(1)) +
        measureRow('Radius to pick', measureFmt(r.radius), !closed);
      if (closed) {
        html += measureRow('Diameter', measureFmt(dia), true);
        if (lw) {
          html += measureRow('Outer / inner',
            (dia + lw).toFixed(2) + ' / ' + (dia - lw).toFixed(2) + ' mm');
        }
      }
      html += '<div class="measure-note">Cross-section at Z ' + p.y.toFixed(2) +
        ', from ' + r.count + ' ' + src + ' points within +/-' + r.band.toFixed(2) +
        ' mm of that height; the centre above is their centroid, not an assumed ' +
        'axis. Outer wall traced in ' + r.coverage + ' of ' + r.bins +
        ' sectors, ranging ' + r.outerMin.toFixed(2) + ' to ' + r.outerMax.toFixed(2) +
        ' mm from that centre, so the section is ' +
        ((r.outerMax - r.outerMin) <= 0.05
          ? 'round to within the reading.'
          : 'not round -- the diameter depends on which way you measure.');
      if (!closed) {
        html += r.radius <= 0.05
          ? ' No diameter: that pick is on the section centre, so there is no ' +
          'direction to measure across. Pick a point on the wall.'
          : ' No diameter: the section has no wall opposite the pick at this ' +
          'height (nearest is ' + (r.gap * 180 / Math.PI).toFixed(0) +
          ' deg off), so there is nothing to measure across to.';
      } else {
        if (inside) {
          html += ' The diameter is measured across the outer wall, which your ' +
            'pick is ' + (r.nearR - r.radius).toFixed(2) + ' mm inside of, so it ' +
            'is not twice the radius above.';
        }
        html += lw
          ? ' Outer and inner add and remove one full ' + lw.toFixed(2) +
          ' mm line width -- derived from the file header, not measured.'
          : (modeIsViewer
            ? ' This file declares no line width, so the outer and inner wall ' +
            'diameters cannot be derived.'
            : ' This draft has no line width yet, so the outer and inner wall ' +
            'diameters cannot be derived -- generate G-code to get them.');
      }
      html += '</div>';
      hint = 'Click elsewhere to move the measurement.';
    }
  }
  body.innerHTML = html;
  measureSetHint(hint);
}

// ---- interaction -----------------------------------------------------------

function measureAddPoint(clientX, clientY) {
  const hit = measurePick(clientX, clientY);
  if (!hit) {
    measureSetHint('Nothing there -- click on the ' +
      (viewerModeActive() ? 'toolpath' : 'draft') + ' itself.');
    return;
  }
  if (measureMode === 'ring') {
    measurePts = [hit.point];
    measureRingInfo = measureRing(hit.point);
  } else {
    if (measurePts.length >= 2) measurePts = [];
    measurePts.push(hit.point);
  }
  measureRedraw();
  measureRenderCard();
}

function measureClear() {
  measurePts = [];
  measureRingInfo = null;
  measureRedraw();
  measureRenderCard();
}

// Hover is throttled to one pick per frame: pointermove fires far faster than
// the overlay needs rebuilding, and each rebuild allocates geometry.
function measureQueueHover(x, y) {
  if (!measureOn) return;
  measureHoverX = x; measureHoverY = y;
  if (measureHoverRAF) return;
  measureHoverRAF = requestAnimationFrame(function () {
    measureHoverRAF = 0;
    if (!measureOn) return;
    const hit = measurePick(measureHoverX, measureHoverY);
    const p = hit ? hit.point : null;
    if (!p && !measureHoverPt) return;                                    // still nothing
    if (p && measureHoverPt && p.distanceToSquared(measureHoverPt) < 1e-6) return;
    measureHoverPt = p;
    measureRedraw();
  });
}

function measureBindListeners() {
  if (measureListenersBound) return;
  measureListenersBound = true;
  const canvas = renderer.domElement;

  // A press that turns into an orbit must not drop a point, so the point lands
  // on pointerup and only when the pointer barely moved. Orbit, pan and zoom
  // all keep working untouched while the tool is active -- nothing here ever
  // takes controls.enabled away, which is what makes this tool safe to leave on.
  canvas.addEventListener('pointerdown', function (e) {
    if (!measureOn || e.button !== 0) return;
    measureDownOK = true; measureDownX = e.clientX; measureDownY = e.clientY;
  });
  canvas.addEventListener('pointerup', function (e) {
    if (!measureOn || !measureDownOK || e.button !== 0) return;
    measureDownOK = false;
    if (Math.abs(e.clientX - measureDownX) > MEASURE_CLICK_PX ||
      Math.abs(e.clientY - measureDownY) > MEASURE_CLICK_PX) return;   // that was an orbit
    measureAddPoint(e.clientX, e.clientY);
  });
  canvas.addEventListener('pointermove', function (e) { measureQueueHover(e.clientX, e.clientY); });
  canvas.addEventListener('pointerleave', function () {
    measureDownOK = false;
    if (!measureOn || !measureHoverPt) return;
    measureHoverPt = null;
    measureRedraw();
  });
}

function measureSetOn(on) {
  if (measureOn === on) return;
  measureOn = on;
  document.getElementById('tool-measure').setAttribute('aria-pressed', on ? 'true' : 'false');
  document.getElementById('measure-card').style.display = on ? '' : 'none';
  if (on) {              // no handle keeps the highlight or the left button
    cageHover = zoneRingHover = zoneBandHover = -1;
    cageRestyle();
    zoneRingSetHoverStyle();
  }
  pointerLook();
  if (on) {
    // The measure tool owns the canvas's pointer from here (the cage's own
    // hover and pointerdown handlers both bail out while it is on), so a cage
    // readout left over from the last hover would sit there un-updatable.
    cageHideTag();
    measureBindListeners();
    if (!msGrid) measureBuildGrid();
    // Place the card fresh below wherever the rail currently is, unless the
    // user has already dragged the card somewhere of its own (see the
    // "measure card: drag / lock / reset" IIFE below) -- so opening the tool
    // always puts the readout right next to the button that opened it.
    measureRepositionCard();
  } else {
    measurePts = [];
    measureHoverPt = null;
    measureRingInfo = null;
  }
  measureRedraw();
  measureRenderCard();
}

// A new file invalidates everything the tool knows: the pick grid was built
// from the old path, and a measurement taken on it means nothing here.
function measureReload() {
  msGrid = null; msX = msY = msZ = msSeg = null;
  measurePts = [];
  measureHoverPt = null;
  measureRingInfo = null;
  syncCanvasChromeForMode();
  if (measureOn) measureBuildGrid();
  measureRedraw();
  measureRenderCard();
}

// Everything that floats ON the canvas has to follow the app mode by hand.
// The canvas is visible in BOTH modes, so none of this chrome is covered by
// the panel's own .active class toggling -- it has to be told. Called on
// load and from designer.js's mode switch.
//
// The telemetry card is here for exactly that reason: load() shows it when a
// file loads (see the has-timeline block) and nothing hid it again, so
// switching Design -> G-code Viewer -> Design left a telemetry readout
// floating over the design view, describing G-code the user is no longer
// looking at. Its display is restored (not forced) when returning to the
// viewer so the card's own collapsed/expanded state survives.
function syncCanvasChromeForMode() {
  const show = viewerModeActive() && !!extArr;

  // Zone Overrides' interactive on-model rings + mm chips are a Design-mode
  // tool (viewer.js's showZoneRings() already refuses to (re)build them in
  // viewer mode -- see its own guard), but that guard is only checked the
  // NEXT time a zone edit calls it. Switching modes with no further edit
  // left whatever rings/chips were already built sitting in `scene` forever
  // -- depthTest:false, so they render fully on top of the loaded G-code,
  // geometrically stale (built from the Designer's own draft wall sample,
  // not the real toolpath) and visibly detached from it. Same "ownership
  // belongs to the mode switch" rule as the toolpath visibility below.
  if (viewerModeActive() && window.hideZoneRings) window.hideZoneRings();

  // The measure rail is an instrument of BOTH modes now -- G-code Viewer
  // measures the loaded toolpath, Design measures the live draft -- so it is
  // gated on "is there anything to measure right now" rather than on `show`.
  // Without that split the rail stayed on the canvas in Design mode with no
  // draft loaded yet, one click away from measuring stale G-code the canvas
  // was no longer showing.
  const measureAvailable = viewerModeActive() ? !!extArr : !!previewPositions;
  const rail = document.getElementById('tool-rail');
  if (rail) rail.style.display = measureAvailable ? '' : 'none';
  if (!measureAvailable && measureOn) measureSetOn(false);
  // Whichever array measureSourceArr() reads from just changed with the mode,
  // so drop the grid and any in-progress pick -- otherwise a measurement taken
  // on the OTHER mode's geometry keeps floating over this one (same failure
  // as the telemetry/timeline leaks below, same fix: the mode switch owns it).
  msGrid = null; msX = msY = msZ = msSeg = null;
  measurePts = [];
  measureHoverPt = null;
  measureRingInfo = null;
  measureRedraw();
  measureRenderCard();

  const tele = document.getElementById('telemetry-card');
  if (tele) tele.style.display = show ? '' : 'none';

  // The machine-readout strip and the filename label are the same kind of
  // thing and were missed: load() revealed them and nothing put them back, so
  // Design -> G-code Viewer -> Design left a playback timeline and a .gcode
  // filename sitting over the design view. Worse than untidy -- the scrub bar
  // is live, so dragging it there drove playback of a print the canvas was no
  // longer showing, and the layer readout kept counting against it.
  const tl = document.getElementById('tl-wrap');
  if (tl) tl.style.display = show ? '' : 'none';
  // .has-timeline widens --overlay-bottom to clear that strip; with the strip
  // hidden the clearance has to go too, or the nav cube floats 92px above
  // nothing (the exact fault the class was added to fix, in mirror image).
  if (wrap) wrap.classList.toggle('has-timeline', show);
  if (gcodeTitleEl) gcodeTitleEl.style.display = show ? 'block' : 'none';

  const ov = document.getElementById('overlay');
  if (ov) {
    if (viewerModeActive() && !lastData) {
      ov.style.display = '';
    } else {
      ov.style.display = 'none';
    }
  }

  // The toolpath IN the scene has to follow the mode as well -- it is not
  // chrome, but it is on the same shared canvas and the rule is the same.
  //
  // Hiding it used to be a side effect of drawing the blue draft
  // (showPreview() hides the generated path; clearPreview() restores it),
  // which works only if a draft actually gets drawn. The draft stays off
  // until the user touches a design control, so anyone who generated without
  // editing -- or who scrubbed, then switched straight back -- was left
  // looking at the generated G-code in DESIGN mode, still clipped to wherever
  // the scrub was left, with the nozzle marker parked mid-print. Ownership
  // belongs to the mode switch, not to whether some other feature ran.
  if (show) {
    if (pathObj) pathObj.visible = true;
    if (travelObj) travelObj.visible = document.getElementById('t-travel').checked;
    // Re-derive the marker and the readouts from the progress we left at, so
    // returning to the viewer resumes where the scrub was rather than showing
    // a marker-less path until the next scrub.
    if (lastData) setProgress(progress);
    if (fitOnShow && lastData) { fitOnShow = false; if (!userView) fitView(true, viewFramed); viewFramed = true; }
  } else {
    if (uxc) uxc.finish('build');
    // A running playback would undo every line above on its next frame, and
    // it has no business animating a canvas that is showing the design.
    stopPlay();
    if (pathObj) pathObj.visible = false;
    if (travelObj) travelObj.visible = false;
    nozzle.visible = false;
  }
  render();
}
// Kept under the old name too: designer.js's activateMode() calls it, and a
// silently-renamed hook is a chrome-desync bug that only shows up at runtime.
window.__syncCanvasChrome = syncCanvasChromeForMode;
window.__measureAppMode = syncCanvasChromeForMode;

document.getElementById('tool-measure').addEventListener('click', function () {
  measureSetOn(!measureOn);
});
document.getElementById('measure-close').addEventListener('click', function () {
  measureSetOn(false);
});
document.getElementById('measure-clear').addEventListener('click', measureClear);
document.querySelectorAll('.measure-mode').forEach(function (btn) {
  btn.addEventListener('click', function () {
    const m = btn.getAttribute('data-mmode');
    if (m === measureMode) return;
    measureMode = m;
    document.querySelectorAll('.measure-mode').forEach(function (b) {
      const on = (b === btn);
      b.classList.toggle('is-on', on);
      b.setAttribute('aria-checked', on ? 'true' : 'false');
    });
    measureClear();   // the two modes mean different things by "the points"
  });
});

window.addEventListener('keydown', function (e) {
  if (e.ctrlKey || e.metaKey || e.altKey) return;
  if (typingInField(e)) return;
  if (e.key === 'm' || e.key === 'M') {
    const rail = document.getElementById('tool-rail');
    // The rail's own display already tracks "is there anything to measure in
    // THIS mode right now" (syncCanvasChromeForMode), so checking it alone is
    // enough in both G-code Viewer and Design.
    if (!rail || rail.style.display === 'none') return;   // nothing to measure
    measureSetOn(!measureOn);
    e.preventDefault();
  } else if (e.key === 'Escape' && measureOn) {
    // First Esc drops the measurement, second closes the tool, so an accidental
    // pick is cheap to undo without losing the tool you are in the middle of.
    if (measurePts.length) measureClear(); else measureSetOn(false);
  }
});

// Test/automation hook: measure at a known machine coordinate instead of a
// screen click, so the arithmetic can be checked against a model whose real
// dimensions are known without having to land a pixel-perfect click. Snaps to
// the nearest toolpath point exactly as a click does.
window.__measureAt = function (px, py, pz) {
  if (!msGrid) measureBuildGrid();
  if (!msX) return null;
  // Same printer -> world transform parseGcode uses, negation included
  // (wz = cy - printerY). This hook exists to check measurement arithmetic
  // against known dimensions, so it has to land on the same point a click
  // would; the un-negated form snapped to the mirror-image point instead.
  const mid = bedMid();
  const wx = px - mid[0], wy = pz, wz = mid[1] - py;
  const drawn = measureDrawnSegs();
  let best = -1, bestD = Infinity;
  for (let i = 0; i < msX.length; i++) {
    if (msSeg[i] >= drawn) continue;
    const dx = msX[i] - wx, dy = msY[i] - wy, dz = msZ[i] - wz;
    const d = dx * dx + dy * dy + dz * dz;
    if (d < bestD) { bestD = d; best = i; }
  }
  if (best < 0) return null;
  const p = new THREE.Vector3(msX[best], msY[best], msZ[best]);
  if (measureMode === 'ring') {
    measurePts = [p];
    measureRingInfo = measureRing(p);
  } else {
    if (measurePts.length >= 2) measurePts = [];
    measurePts.push(p);
  }
  measureRedraw();
  measureRenderCard();
  return window.__measureState();
};

// Test/automation hook, same shape as __previewState / __viewFlags.
window.__measureState = function () {
  return {
    on: measureOn,
    mode: measureMode,
    points: measurePts.map(function (p) {
      // Printer coords, same inverse as measureFmtPt: printerY = cy - worldZ.
      return [+(p.x + bedMid()[0]).toFixed(3), +(bedMid()[1] - p.z).toFixed(3), +p.y.toFixed(3)];
    }),
    samples: msX ? msX.length : 0,
    cells: msGrid ? msGrid.size : 0,
    ring: measureRingInfo ? {
      radius: +measureRingInfo.radius.toFixed(3),
      diameter: +(measureRingInfo.nearR + measureRingInfo.farR).toFixed(3),
      band: +measureRingInfo.band.toFixed(3),
      count: measureRingInfo.count,
      coverage: measureRingInfo.coverage,
      outerMin: +measureRingInfo.outerMin.toFixed(3),
      outerMax: +measureRingInfo.outerMax.toFixed(3),
      gapDeg: +(measureRingInfo.gap * 180 / Math.PI).toFixed(2)
    } : null
  };
};

// ---- tool rail: drag -------------------------------------------------------
// The rail ships CSS-anchored to the canvas's right edge (.tool-rail in
// style.css). Dragging it swaps it to an explicit inline left/top, same
// pattern .measure-card's own drag (below) already uses -- and #measure-card,
// in turn, follows wherever the rail ends up (see measureRepositionCard,
// assigned inside that IIFE).
//
// There is deliberately no grip strip and no lock button here: the rail is one
// button, and a head strip above it both doubled its height and (having been
// built in BOTH index.html and this file at one point) rendered twice. The
// drag is driven straight off the rail element, with a movement threshold
// separating "click the Measure button" from "move the rail".
const RAIL_POS_KEY = 'tool-rail-pos';
const RAIL_REACH_PAD = 24;     // px of the rail that must stay reachable, however far it is dragged
const RAIL_DRAG_SLOP = 4;      // px of travel before a press on the rail counts as a drag, not a click

// Lock-toggle glyphs for the measure card's lock button (the rail has no lock).
// Drawn as inline SVG using stroke="currentColor" rather than the U+1F512/1F513
// padlock emoji: those codepoints have no BMP text-presentation form, so Windows
// renders them via the full-color emoji font -- a jarring glyph next to the
// rest of the UI's thin monochrome symbol glyphs (the card's reset arrow, the
// close X). This stays crisp and on-theme at any OS/font.
const LOCK_GLYPH_CLOSED = '<svg viewBox="0 0 24 24" width="11" height="11" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><rect x="5" y="11" width="14" height="9" rx="1.5"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/></svg>';
const LOCK_GLYPH_OPEN = '<svg viewBox="0 0 24 24" width="11" height="11" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><rect x="5" y="11" width="14" height="9" rx="1.5"/><path d="M8 11V7a4 4 0 0 1 7.5-2"/></svg>';

// Repositions #measure-card under the rail's current spot, if the card has
// no custom position of its own -- installed by the "measure card: drag /
// lock / reset" IIFE below. A no-op until then (there is nothing to
// reposition before the card's own setup has run), and a plain module-scope
// `let` rather than a `window.__` export because both IIFEs, and
// measureSetOn() above, already share this module's scope.
let measureRepositionCard = function () { };

(function () {
  const rail = document.getElementById('tool-rail');
  if (!rail) return;   // defensive: markup shape changed elsewhere

  // `armed` is the gap between "pointer went down on the rail" and "this is a
  // drag": the press is recorded but nothing moves until the pointer has
  // travelled RAIL_DRAG_SLOP, so a plain click still reaches #tool-measure.
  let armed = false;
  let dragging = false;
  let suppressClick = false;
  let hasCustomPos = false;
  let dragStartX = 0, dragStartY = 0, dragOrigLeft = 0, dragOrigTop = 0;

  // Same reasoning as measure-card's clamp() below: keep at least
  // RAIL_REACH_PAD px reachable on every side so a bad drag can never strand
  // the rail (and with it, the only way to reopen the measure tool) somewhere
  // the user can't click back from.
  function clamp(left, top) {
    const w = rail.offsetWidth || 56;
    const minLeft = RAIL_REACH_PAD - w;
    const maxLeft = Math.max(minLeft, wrap.clientWidth - RAIL_REACH_PAD);
    const maxTop = Math.max(0, wrap.clientHeight - RAIL_REACH_PAD);
    return {
      left: Math.min(maxLeft, Math.max(minLeft, left)),
      top: Math.min(maxTop, Math.max(0, top))
    };
  }

  function applyPos(left, top) {
    const c = clamp(left, top);
    rail.style.right = 'auto';
    rail.style.left = c.left + 'px';
    rail.style.top = c.top + 'px';
  }

  function savePos() {
    try {
      localStorage.setItem(RAIL_POS_KEY, JSON.stringify({
        left: parseFloat(rail.style.left), top: parseFloat(rail.style.top)
      }));
    } catch (e) { }
  }

  // The double-click reset below has no visible affordance, so this is its
  // only discoverability: a title only appears once there is something to
  // reset, on the rail itself rather than #tool-measure so it doesn't
  // compete with that button's own "(M)" shortcut hint.
  function updateResetHint() {
    rail.title = hasCustomPos ? 'Double-click to reset to the edge' : '';
  }

  function endDrag() {
    armed = false;
    if (!dragging) return;
    dragging = false;
    // The browser fires a click after the pointerup that ended this drag, on
    // whatever is under the pointer -- which is #tool-measure, the rail's only
    // child. Without this flag every drag would also toggle the measure tool.
    suppressClick = true;
    // Belt and braces: if the drag ended somewhere that produces no click at
    // all (released off the rail, pointercancel, window blur), nothing would
    // consume the flag and the NEXT genuine click on Measure would be eaten.
    // A click is dispatched in the same turn as the pointerup that spawned it,
    // well before a zero-delay timer, so this only ever clears a stale flag.
    setTimeout(function () { suppressClick = false; }, 0);
    rail.classList.remove('rail-dragging');
    savePos();
    updateResetHint();
    measureRepositionCard();   // the card follows, unless it has its own custom spot
  }

  rail.addEventListener('pointerdown', function (e) {
    if (e.button !== 0) return;
    const railRect = rail.getBoundingClientRect();
    const wrapRect = wrap.getBoundingClientRect();
    dragOrigLeft = railRect.left - wrapRect.left;
    dragOrigTop = railRect.top - wrapRect.top;
    dragStartX = e.clientX;
    dragStartY = e.clientY;
    armed = true;
    // Deliberately NOT preventDefault()ed here. This handler sits on the rail
    // itself, so the press it sees is usually a press on the Measure button,
    // and cancelling the default action would also cancel that button's focus.
    // Text/image selection during a drag is handled in CSS instead
    // (user-select:none on .tool-rail in style.css).
  });

  // move/up/cancel + blur all live on window, the same freeze-safety pattern
  // the measure card, shape-cage and nav-cube drags in this file use.
  window.addEventListener('pointermove', function (e) {
    if (!armed) return;
    const dx = e.clientX - dragStartX, dy = e.clientY - dragStartY;
    if (!dragging) {
      // Under the threshold this is still a click in progress: leave the rail
      // exactly where it is, so releasing now moves nothing.
      if (Math.abs(dx) <= RAIL_DRAG_SLOP && Math.abs(dy) <= RAIL_DRAG_SLOP) return;
      dragging = true;
      hasCustomPos = true;
      rail.classList.add('rail-dragging');
    }
    applyPos(dragOrigLeft + dx, dragOrigTop + dy);
    measureRepositionCard();   // live-follow while dragging, not just on release
  });
  window.addEventListener('pointerup', endDrag);
  window.addEventListener('pointercancel', endDrag);
  window.addEventListener('blur', endDrag);

  // Capture phase on the RAIL runs before the bubble-phase click listener
  // #tool-measure registers (see the measureSetOn toggle above), so stopping
  // the event here keeps it from ever reaching that handler.
  rail.addEventListener('click', function (e) {
    if (!suppressClick) return;
    suppressClick = false;
    e.stopPropagation();
    e.preventDefault();
  }, true);

  window.addEventListener('resize', function () {
    if (hasCustomPos) {
      applyPos(parseFloat(rail.style.left) || 0, parseFloat(rail.style.top) || 0);
      savePos();
    }
    measureRepositionCard();
  });

  // Double-click resets the rail back to its CSS-anchored default (right
  // edge). There is deliberately no visible reset control here (see the
  // "no grip strip" note above) -- once a drag has stuck the rail somewhere
  // awkward, a plain click can't fix it (that's the button's primary
  // action), so the un-stick gesture has to be something a plain click
  // never produces. Clearing the SAVED key matters as much as clearing the
  // inline style: without it, a page loaded before this reset -- another
  // tab, still sitting on the old dragged position in memory -- can resave
  // that stale position on its own next resize and undo the reset from
  // outside this page entirely.
  rail.addEventListener('dblclick', function () {
    if (!hasCustomPos) return;
    hasCustomPos = false;
    rail.style.left = '';
    rail.style.top = '';
    rail.style.right = '';
    try { localStorage.removeItem(RAIL_POS_KEY); } catch (e) { }
    updateResetHint();
    measureRepositionCard();
  });

  let storedPos = null;
  try { storedPos = JSON.parse(localStorage.getItem(RAIL_POS_KEY) || 'null'); } catch (e) { }
  if (storedPos && isFinite(storedPos.left) && isFinite(storedPos.top)) {
    hasCustomPos = true;
    applyPos(storedPos.left, storedPos.top);
  }
  updateResetHint();
})();

// ---- measure card: drag / lock / reset -------------------------------------
// The card's RESTING spot is no longer a fixed canvas corner: it opens
// directly below the tool rail's current position (see positionBelowRail,
// called from measureSetOn() and whenever the rail moves), so it always
// appears next to the button that opened it -- including after the rail
// itself has been dragged. Dragging the CARD swaps it to an explicit inline
// left/top of its own, same as before; Reset drops that custom spot and
// snaps back to following the rail, rather than back to a fixed corner.
//
// The lock/reset buttons and their styling are injected from here rather than
// hand-added to index.html/style.css, because the whole measure-card drag
// feature is self-contained in this IIFE -- markup, listeners and chrome move
// together. New rules here must still use the shared tokens (see below).
// Colour stays on --measure/MEASURE_COL, same token the rest of this tool
// uses -- see the reserved-token comment at the top of style.css.
const MEASURE_POS_KEY = 'measure-card-pos';
const MEASURE_LOCK_KEY = 'measure-card-locked';
const MEASURE_CARD_W = 246;      // mirrors .measure-card's width in style.css
const MEASURE_REACH_PAD = 28;    // px of the card that must stay reachable, however far it is dragged
const MEASURE_RAIL_GAP = 8;      // px between the rail's bottom edge and the card, when following it

(function () {
  const card = document.getElementById('measure-card');
  const head = card ? card.querySelector('.measure-head') : null;
  const closeBtn = document.getElementById('measure-close');
  if (!card || !head || !closeBtn) return;   // defensive: markup shape changed elsewhere

  const css = document.createElement('style');
  css.textContent =
    '.measure-head{cursor:grab;touch-action:none;}' +
    '.measure-head.measure-dragging{cursor:grabbing;}' +
    '.measure-head.measure-locked{cursor:default;}' +
    '.measure-head-actions{display:flex;align-items:center;gap:2px;}' +
    '.measure-drag-btn{display:inline-flex;align-items:center;justify-content:center;' +
    'background:none;border:none;color:var(--ink);cursor:pointer;' +
    'font-size:12px;min-width:22px;min-height:22px;padding:2px 5px;line-height:1;' +
    'border-radius:var(--radius-sm);font-family:var(--font-ui);opacity:.75;' +
    'transition:color .15s,background-color .15s,opacity .15s,transform .1s ease;}' +
    '.measure-drag-btn:active{transform:scale(0.95);}' +
    '.measure-drag-btn:hover{opacity:1;color:var(--ink);background:var(--surface-raised);}' +
    '.measure-drag-btn[aria-pressed="true"]{opacity:1;color:var(--measure);' +
    'background:var(--measure-dim);}';
  document.head.appendChild(css);

  // Grouping reset+lock+close in their own flex box (instead of dropping them
  // straight into .measure-head) keeps the existing title-left/controls-right
  // layout: .measure-head is `justify-content:space-between` over exactly two
  // children today, and adding buttons directly would spread all of them out
  // evenly instead of clustering them against the close button.
  const actions = document.createElement('div');
  actions.className = 'measure-head-actions';

  const resetBtn = document.createElement('button');
  resetBtn.id = 'measure-reset-pos';
  resetBtn.type = 'button';
  resetBtn.className = 'measure-drag-btn';
  resetBtn.title = 'Reset card position';
  resetBtn.setAttribute('aria-label', 'Reset card position');
  resetBtn.innerHTML = '&#8634;';    // anticlockwise open circle arrow

  const lockBtn = document.createElement('button');
  lockBtn.id = 'measure-lock-pos';
  lockBtn.type = 'button';
  lockBtn.className = 'measure-drag-btn';
  lockBtn.setAttribute('aria-pressed', 'false');

  actions.appendChild(resetBtn);
  actions.appendChild(lockBtn);
  actions.appendChild(closeBtn);   // re-parented, not cloned -- its own listener (below) is untouched
  head.appendChild(actions);

  let locked = false;
  let dragging = false;
  let hasCustomPos = false;   // false = follow the rail; true = the user dragged it
  let dragStartX = 0, dragStartY = 0, dragOrigLeft = 0, dragOrigTop = 0;

  function updateLockUI() {
    lockBtn.setAttribute('aria-pressed', locked ? 'true' : 'false');
    lockBtn.title = locked ? 'Unlock card position' : 'Lock card position (prevents dragging)';
    lockBtn.setAttribute('aria-label', lockBtn.title);
    lockBtn.innerHTML = locked ? LOCK_GLYPH_CLOSED : LOCK_GLYPH_OPEN;
    head.classList.toggle('measure-locked', locked);
  }

  // Keeps at least MEASURE_REACH_PAD px of the card within the wrap on every
  // side: horizontally by bounding how far left/right of it can go relative
  // to its own (fixed) width, vertically by never letting the header strip
  // above the wrap's top edge and never letting the whole card slide past the
  // bottom. This is what stands between a bad drag and a card the user can
  // never click again -- see the CLAUDE.md-adjacent brief for why that matters.
  function clamp(left, top) {
    const minLeft = MEASURE_REACH_PAD - MEASURE_CARD_W;
    const maxLeft = Math.max(minLeft, wrap.clientWidth - MEASURE_REACH_PAD);
    const maxTop = Math.max(0, wrap.clientHeight - MEASURE_REACH_PAD);
    return {
      left: Math.min(maxLeft, Math.max(minLeft, left)),
      top: Math.min(maxTop, Math.max(0, top))
    };
  }

  function applyPos(left, top) {
    const c = clamp(left, top);
    card.style.right = 'auto';
    card.style.bottom = 'auto';
    card.style.left = c.left + 'px';
    card.style.top = c.top + 'px';
  }

  function savePos() {
    try {
      localStorage.setItem(MEASURE_POS_KEY, JSON.stringify({
        left: parseFloat(card.style.left), top: parseFloat(card.style.top)
      }));
    } catch (e) { }
  }

  // Right-aligns the card under the rail's current bottom-right corner --
  // the same spatial relationship (card beside/below the button, never
  // covering it) the old fixed CSS default had, just anchored to wherever
  // the rail actually is instead of a corner that stops meaning anything
  // once the rail itself can move.
  function positionBelowRail() {
    const rail = document.getElementById('tool-rail');
    if (!rail) return;
    const railRect = rail.getBoundingClientRect();
    const wrapRect = wrap.getBoundingClientRect();
    applyPos(
      (railRect.left - wrapRect.left),
      (railRect.bottom - wrapRect.top) + MEASURE_RAIL_GAP
    );
  }

  function repositionIfFollowing() {
    if (hasCustomPos || locked) return;   // a custom spot, or a locked one, holds still
    positionBelowRail();
  }
  measureRepositionCard = repositionIfFollowing;

  function resetPos() {
    hasCustomPos = false;
    // Reset only clears the remembered position; a reload without this would
    // put the card right back where it was, which is not what "reset" means.
    try { localStorage.removeItem(MEASURE_POS_KEY); } catch (e) { }
    positionBelowRail();
  }

  function endDrag() {
    if (!dragging) return;
    dragging = false;
    head.classList.remove('measure-dragging');
    savePos();
  }

  head.addEventListener('pointerdown', function (e) {
    if (locked || e.button !== 0) return;
    if (e.target.closest('button')) return;   // reset/lock/close live in this same strip
    const cardRect = card.getBoundingClientRect();
    const wrapRect = wrap.getBoundingClientRect();
    dragOrigLeft = cardRect.left - wrapRect.left;
    dragOrigTop = cardRect.top - wrapRect.top;
    dragStartX = e.clientX;
    dragStartY = e.clientY;
    dragging = true;
    hasCustomPos = true;
    applyPos(dragOrigLeft, dragOrigTop);
    head.classList.add('measure-dragging');
    // The card is a sibling of the canvas, not a descendant, so this can
    // never reach OrbitControls' own pointerdown listener regardless --
    // preventDefault here just stops the browser reading the drag as a text
    // or image selection gesture.
    e.preventDefault();
  });

  // move/up/cancel + blur all live on window, the same freeze-safety pattern
  // the shape-cage and nav-cube drags in this file use: if the pointer is
  // released (or the window loses focus) anywhere other than exactly over the
  // card, the drag still has to end, or the card is stuck following the
  // pointer with no way to let go of it.
  window.addEventListener('pointermove', function (e) {
    if (!dragging) return;
    applyPos(dragOrigLeft + (e.clientX - dragStartX), dragOrigTop + (e.clientY - dragStartY));
  });
  window.addEventListener('pointerup', endDrag);
  window.addEventListener('pointercancel', endDrag);
  window.addEventListener('blur', endDrag);

  // A stored (or mid-session) position can be stranded off-screen by a window
  // resize -- reclamp live, not just on the next load. A card still following
  // the rail re-follows instead (the rail's own resize handler also calls
  // measureRepositionCard(), but only once the rail itself has a custom
  // position to reclamp -- this covers the "rail is still at its CSS
  // default" case, which that handler skips).
  window.addEventListener('resize', function () {
    if (hasCustomPos) {
      applyPos(parseFloat(card.style.left) || 0, parseFloat(card.style.top) || 0);
      savePos();
    } else {
      positionBelowRail();
    }
  });

  resetBtn.addEventListener('click', resetPos);
  lockBtn.addEventListener('click', function () {
    locked = !locked;
    updateLockUI();
    try { localStorage.setItem(MEASURE_LOCK_KEY, locked ? '1' : '0'); } catch (e) { }
  });

  // Restore persisted position/lock at load. The card is display:none at this
  // point (nothing is loaded yet), but clamp() only needs the CSS-fixed card
  // width (MEASURE_CARD_W) and the wrap's own size, neither of which depend
  // on the card's own layout, so restoring while hidden is safe.
  let storedPos = null;
  try { storedPos = JSON.parse(localStorage.getItem(MEASURE_POS_KEY) || 'null'); } catch (e) { }
  if (storedPos && isFinite(storedPos.left) && isFinite(storedPos.top)) {
    hasCustomPos = true;
    applyPos(storedPos.left, storedPos.top);
  }
  let storedLock = null;
  try { storedLock = localStorage.getItem(MEASURE_LOCK_KEY); } catch (e) { }
  locked = storedLock === '1';
  updateLockUI();
})();

// ---- orientation / view cube -----------------------------------------------
// Bambu-Studio-style gizmo: a small cube in the corner that mirrors the main
// camera's orientation and whose faces snap the camera to a standard view
// when clicked.
//
// It gets its OWN canvas, renderer, scene and camera rather than sharing the
// main renderer through a scissored viewport. A scissor pass would still
// leave the gizmo's pointer handling entangled with the main canvas's -- any
// hit-test would have to happen in the same event stream OrbitControls reads,
// which is exactly the kind of "is this click for the model or for the cube"
// ambiguity this widget cannot afford. A separate DOM element sidesteps that
// completely: it sits on top in z-order, so every pointer event inside its
// 96x96 box belongs to it and never reaches OrbitControls underneath.
const navCanvas = document.getElementById('navcube');
const navRenderer = new THREE.WebGLRenderer({ canvas: navCanvas, alpha: true, antialias: true });
navRenderer.setPixelRatio(Math.min(devicePixelRatio, 2));
navRenderer.setSize(132, 132, false);   // false: leave the CSS size (style.css #navcube) alone

const navScene = new THREE.Scene();
const navCamera = new THREE.PerspectiveCamera(30, 1, 0.1, 20);
// Distance is what decides how much of the 132px frame the cube fills, and so
// how big the baked face labels end up. At fov 30 the visible height here is
// 2*d*tan(15deg) = 0.536*d. The cube's own corner-to-corner diagonal is
// 1.6*sqrt(3) = 2.77 (d must stay above ~5.17 for that alone), but the axis
// triad added below sticks out further: TRIAD_ORIGIN ~= (-0.95,-0.95,-0.95)
// is 0.95*sqrt(3) = 1.645 from the origin, and its label sprites poke out to
// roughly 1.68 including their own footprint -- both past the cube's own
// 0.8*sqrt(3) = 1.386. Using 2*1.68 = 3.36 as the worst-case extent in place
// of 2.77, d must stay above 3.36/0.536 = ~6.27 or the triad clips. 6.9 keeps
// ~10% margin on that while the frame grew to 132px (from 112, in step) so
// the baked face labels stay at ~13.4 CSS px -- just above the ~13px
// legibility floor this was tuned to (see the face-texture comment below).
const NAV_CAM_DIST = 6.9;

// Face order MUST match THREE.BoxGeometry's material-group order:
// [+X, -X, +Y, -Y, +Z, -Z]. Directions describe the face's outward normal in
// world space. Labels describe the PRINTER's axes (world Y = printer Z,
// world Z = NEGATED printer Y -- see the coordinate-mapping note near the top
// of this file), because every number this app reports is in printer
// coordinates.
//
// Front/back: parseGcode() maps printer Y to world Z via `az = cy - y`
// (cy = BED_Y/2), so printer Y=0 -- the origin corner, the edge the operator
// stands at -- sits at POSITIVE world Z, and printer Y=BED_Y sits at negative
// world Z. Front is therefore world +Z and Back world -Z. Both were the other
// way round while the mapping was un-negated; the negation swapped them, so
// clicking Front used to walk the camera round to the back of the machine.
//
// Top/bottom carry a tiny epsilon off the exact +/-Y axis. Camera.up is
// never touched anywhere in this app (OrbitControls bakes object.up into an
// internal quaternion the FIRST time update() runs and never recomputes it),
// so a dead-on top-down view would put the view direction exactly parallel
// to that fixed up vector -- a degenerate camera.lookAt with an undefined
// roll. The epsilon keeps Top/Bottom visually indistinguishable from a true
// top-down view while staying just off the singularity.
const NAV_EPS = 0.02;
const NAV_FACES = [
  { key: 'right', label: 'Right', dir: new THREE.Vector3(1, 0, 0) },
  { key: 'left', label: 'Left', dir: new THREE.Vector3(-1, 0, 0) },
  // The epsilon's sign picks which way is up on screen in a top-down view.
  // A camera offset toward world -Z (i.e. +NAV_EPS on the dir's Z, since the
  // camera sits along +dir) makes screen-up land on world -Z, which under the
  // negated mapping is printer +Y -- the BACK of the bed at the top of the
  // view, how every slicer (and anyone standing at the machine) reads it.
  // It was -NAV_EPS while world +Z meant printer +Y; the negation flipped
  // which sign gets that, so leaving it would have shown the bed upside down.
  //
  // `spin` rotates the baked label, NOT the camera, and is now unnecessary:
  // BoxGeometry's +Y/-Y face UVs put the texture's "up" toward world -Z,
  // which is exactly where screen-up now lands, so the labels read the right
  // way up unrotated. (They were spun by PI when screen-up was world +Z,
  // without which "Top" read as "doL".)
  { key: 'top', label: 'Top', dir: new THREE.Vector3(0, 1, NAV_EPS).normalize() },
  { key: 'bottom', label: 'Bottom', dir: new THREE.Vector3(0, -1, NAV_EPS).normalize() },
  // Front/Back swapped POSITION in this array, not just their `dir` vectors:
  // slot 4 is BoxGeometry's +Z material group and slot 5 its -Z, so the label
  // baked into each slot has to be the one whose outward normal that slot
  // carries. Swapping only the vectors would have painted "Back" on the front
  // face while still flying the camera to the right place.
  { key: 'front', label: 'Front', dir: new THREE.Vector3(0, 0, 1) },
  { key: 'back', label: 'Back', dir: new THREE.Vector3(0, 0, -1) },
];

// Face textures are drawn with the 2D canvas API -- no external font/image
// files, per the no-build-step / no-new-dependency rule. Two variants per
// face (idle + hover) are baked up front and swapped wholesale on hover
// rather than tinted at render time, so the hover colour is exactly --accent
// with no blending artifacts against the label text.
function navFaceTexture(label, hovered, spin) {
  const S = 256;
  const c = document.createElement('canvas');
  c.width = S; c.height = S;
  const g = c.getContext('2d');
  // Idle faces sit in the cool-slate palette; hover uses --accent (#2f6bff)
  // and NOTHING else may use that highlight -- --accent-purple/--ok/--warn/
  // --danger/--measure are reserved elsewhere.
  //
  // The idle fill was #343b42, chosen against the old #1c1f22 canvas. The
  // canvas is now #2b3036, which left the cube barely a shade off its own
  // background -- a widget for reading orientation that you first had to find.
  // Lifted well clear of it instead.
  g.fillStyle = hovered ? '#2f6bff' : '#4a535e';
  g.fillRect(0, 0, S, S);
  g.strokeStyle = hovered ? 'rgba(255,255,255,0.45)' : 'rgba(255,255,255,0.22)';
  g.lineWidth = 8;
  g.strokeRect(4, 4, S - 8, S - 8);
  g.fillStyle = '#ffffff';
  // 60px of a 256px texture on a face that projects to ~57px (at the 132px
  // frame / NAV_CAM_DIST=6.9 pairing -- widened for the axis triad, see the
  // comment on NAV_CAM_DIST) lands the label at ~13.4 CSS px, matching the
  // icon-legibility floor set in style.css.
  g.font = '700 60px Inter, sans-serif';
  g.textAlign = 'center';
  g.textBaseline = 'middle';
  // Applied to the glyph only -- the fill and border are rotationally
  // symmetric, so spinning them would be a no-op. See `spin` in NAV_FACES.
  if (spin) {
    g.translate(S / 2, S / 2);
    g.rotate(spin);
    g.translate(-S / 2, -S / 2);
  }
  g.fillText(label, S / 2, S / 2);
  const tex = new THREE.CanvasTexture(c);
  if (THREE.SRGBColorSpace) tex.colorSpace = THREE.SRGBColorSpace;
  return tex;
}

const navTexIdle = NAV_FACES.map(f => navFaceTexture(f.label, false, f.spin));
const navTexHover = NAV_FACES.map(f => navFaceTexture(f.label, true, f.spin));
// MeshBasicMaterial (unlit): a gizmo's faces must show their true assigned
// colour regardless of viewing angle, not get shaded darker/lighter by a
// light direction the user has no control over.
const navMats = NAV_FACES.map((f, i) => new THREE.MeshBasicMaterial({ map: navTexIdle[i] }));
const navGeo = new THREE.BoxGeometry(1.6, 1.6, 1.6);
const navCube = new THREE.Mesh(navGeo, navMats);
navCube.add(new THREE.LineSegments(new THREE.EdgesGeometry(navGeo),
  new THREE.LineBasicMaterial({ color: 0x14171a })));   // dark seam between faces, decorative only
navScene.add(navCube);

// ---- axis triad -------------------------------------------------------
// Small XYZ indicator anchored just outside the cube corner that stands for
// the printer's origin (smallest X, Y and Z), RGB = XYZ per the universal
// convention. All three arrows therefore point inward across the cube, the
// way a machine's axes leave its origin. Added to navScene directly (NOT as
// a child of navCube) so navPickIndex's intersectObject(navCube, false)
// never sees it -- face picking below is unaffected by its presence.
//
// The labels are PRINTER axes, matching every other number this app
// reports, NOT Three.js world axes. Per the coordinate-mapping note near
// the top of this file: printer X -> world X, printer Y -> world -Z
// (NEGATED), printer Z (up) -> world Y. So the red line (world +X) reads
// "X", the green line (world -Z) reads "Y", and the blue line (world +Y)
// reads "Z". The green line pointed at world +Z while the mapping was
// un-negated; leaving it there would make the widget lie about which way
// the machine actually moves. Printer Y smallest is world Z largest, which
// is why the anchor sits at +Z.
const TRIAD_ORIGIN = new THREE.Vector3(-0.95, -0.95, 0.95);   // just outside the 0.8 half-extent cube
const TRIAD_LEN = 0.9;
const TRIAD_LABEL_GAP = 0.18;   // label sprite sits this far past the line tip, clear of it
const TRIAD_AXES = [
  { dir: new THREE.Vector3(1, 0, 0), color: '#e8483f', label: 'X' },   // printer X -> world +X
  { dir: new THREE.Vector3(0, 0, -1), color: '#4cc264', label: 'Y' },  // printer Y -> world -Z (negated)
  { dir: new THREE.Vector3(0, 1, 0), color: '#4a90e8', label: 'Z' },   // printer Z (up) -> world +Y
];

// Canvas-drawn sprite, same no-external-font/image reasoning as
// navFaceTexture above. Drawn at 128px and scaled down via sprite.scale
// (0.5) rather than drawn small, so the GPU supersamples instead of
// rasterising an already-jagged glyph.
function navAxisLabelSprite(text, color) {
  const S = 128;
  const c = document.createElement('canvas');
  c.width = S; c.height = S;
  const g = c.getContext('2d');
  g.fillStyle = color;
  g.font = '700 88px Inter, sans-serif';
  g.textAlign = 'center';
  g.textBaseline = 'middle';
  g.fillText(text, S / 2, S / 2 + 4);
  const tex = new THREE.CanvasTexture(c);
  if (THREE.SRGBColorSpace) tex.colorSpace = THREE.SRGBColorSpace;
  const sprite = new THREE.Sprite(new THREE.SpriteMaterial({ map: tex }));
  sprite.scale.set(0.5, 0.5, 1);
  return sprite;
}

for (const axis of TRIAD_AXES) {
  const end = TRIAD_ORIGIN.clone().addScaledVector(axis.dir, TRIAD_LEN);
  const line = new THREE.Line(
    new THREE.BufferGeometry().setFromPoints([TRIAD_ORIGIN, end]),
    new THREE.LineBasicMaterial({ color: axis.color }));
  navScene.add(line);
  const label = navAxisLabelSprite(axis.label, axis.color);
  label.position.copy(TRIAD_ORIGIN).addScaledVector(axis.dir, TRIAD_LEN + TRIAD_LABEL_GAP);
  navScene.add(label);
}

let navHoverIdx = -1;
let navLastView = null;

const navRaycaster = new THREE.Raycaster();
const navNDC = new THREE.Vector2();

function navPickIndex(clientX, clientY) {
  const rect = navCanvas.getBoundingClientRect();
  navNDC.x = ((clientX - rect.left) / rect.width) * 2 - 1;
  navNDC.y = -((clientY - rect.top) / rect.height) * 2 + 1;
  navRaycaster.setFromCamera(navNDC, navCamera);
  // recursive MUST be false: intersectObject's default is recursive=true, which
  // also tests the decorative edge LineSegments child added below. Line
  // raycasting uses a fixed world-space pick threshold (Raycaster.params.Line
  // .threshold, default 1) meant for full-size scene geometry -- on this 1.6
  // unit cube that threshold is bigger than the cube itself, so the edges
  // reported a bogus near-camera "hit" (no .face) on almost every ray and
  // permanently shadowed the real box hit, making every click silently miss.
  const hit = navRaycaster.intersectObject(navCube, false)[0];
  return (hit && hit.face) ? hit.face.materialIndex : -1;
}

function navApplyHover() {
  for (let i = 0; i < navMats.length; i++) {
    navMats[i].map = (i === navHoverIdx) ? navTexHover[i] : navTexIdle[i];
    navMats[i].needsUpdate = true;
  }
}

function navRenderCube() {
  navRenderer.render(navScene, navCamera);
}

// Mirrors the main camera's orientation into the gizmo: keep the cube fixed
// and unrotated at the origin, and instead move the gizmo's OWN camera to
// the same direction (from the target) that the main camera sits at. Called
// from the main render() via the window.__* guard pattern (see the comment
// on window.__measureSync above) so it tracks orbit/zoom/resize for free,
// with no extra render loop of its own.
function navSyncCamera() {
  const dir = camera.position.clone().sub(controls.target);
  if (dir.lengthSq() < 1e-8) dir.set(0, 0, 1);   // degenerate camera-at-target guard
  dir.normalize().multiplyScalar(NAV_CAM_DIST);
  navCamera.position.copy(dir);
  navCamera.up.copy(camera.up);
  navCamera.lookAt(0, 0, 0);
  navRenderCube();
}
window.__navCubeSync = navSyncCamera;

// Moves the MAIN camera to an orthogonal view along `dir`, preserving the
// current distance from controls.target (so zoom level survives a view
// snap). `instant` skips the animation -- used by the automation hook below
// so tests don't have to wait out a tween -- and reduced-motion users get
// the same instant jump for the real click path.
function navAnimateTo(toPos, instant) {
  cameraTo(toPos, controls.target.clone(), instant);
  userView = true;                                // a named view was asked for: keep it
}

function navGoToFace(idx, instant) {
  const f = NAV_FACES[idx];
  if (!f) return;
  navLastView = f.key;
  // Asking for a named view is asking the camera to STOP there, so auto-spin
  // has to yield. Without this the click looked like it did nothing at all:
  // OrbitControls applies autoRotate inside update(), which the tween below
  // calls every frame, so the rotation cancelled each lerp step -- and
  // spinLoop's own rAF loop kept turning the camera long after the tween
  // finished. The checkbox is cleared too, so the control still reports the
  // truth about what the camera is doing.
  if (controls.autoRotate) {
    controls.autoRotate = false;
    const spin = document.getElementById('t-spin');
    if (spin) spin.checked = false;
  }
  const dist = camera.position.distanceTo(controls.target);
  const toPos = controls.target.clone().add(f.dir.clone().multiplyScalar(dist));
  navAnimateTo(toPos, instant);
}

// ---- drag-to-orbit ------------------------------------------------------
// Press-and-drag on the cube orbits the MAIN camera, Fusion/Bambu-style.
// A click is just a drag that never crossed the movement threshold, so
// pointerdown starts tracking, pointermove rotates once past the threshold,
// and pointerup either snapped a face (no movement) or ends the drag
// (movement happened) -- never both for the same gesture.
let navDragButtonDown = false;   // button 0 is currently held on this canvas
let navDragMoved = false;        // this press has crossed the click/drag threshold
let navDragging = false;         // exposed on __navCubeState: true for the duration of an actual drag
let navDragCount = 0;            // exposed on __navCubeState: gestures that became a drag
let navDragLastX = 0, navDragLastY = 0;
let navDragStartX = 0, navDragStartY = 0;
const NAV_DRAG_THRESHOLD = 3;    // px of movement before a press counts as a drag, not a click
const NAV_DRAG_K = 0.008;        // rad of camera rotation per px of pointer movement

// Rotates the MAIN camera about controls.target by a pixel delta. Shared by
// the real pointermove handler below and the __navCubeDrag test hook so
// both exercise identical math. THREE.Spherical's phi is measured from the
// +Y axis, which is "up" in this app's world space, so clamping it to
// [0.02, PI-0.02] keeps the orbit just off the poles -- the same singularity
// NAV_EPS sidesteps for the Top/Bottom face snap above.
function navOrbitBy(dx, dy) {
  const sph = new THREE.Spherical().setFromVector3(camera.position.clone().sub(controls.target));
  userView = true;
  sph.theta -= dx * NAV_DRAG_K;
  sph.phi = Math.max(0.02, Math.min(Math.PI - 0.02, sph.phi - dy * NAV_DRAG_K));
  camera.position.setFromSpherical(sph).add(controls.target);
  controls.update();
  render();   // re-syncs the cube for free, same as navAnimateTo's step()
}

navCanvas.addEventListener('pointerdown', function (e) {
  if (e.button !== 0) return;
  // Best-effort: capture keeps the drag alive if the pointer leaves the
  // canvas mid-gesture, but its absence must not skip the state setup below
  // -- an environment where capture throws (seen from synthetic/automated
  // pointer events, which have no browser-tracked "active pointer" to
  // capture) would otherwise silently break dragging entirely.
  try { navCanvas.setPointerCapture(e.pointerId); } catch (err) { /* no active pointer to capture */ }
  navDragButtonDown = true;
  navDragMoved = false;
  navDragStartX = navDragLastX = e.clientX;
  navDragStartY = navDragLastY = e.clientY;
  // A press is a request for a specific orientation, same as a face-snap
  // click -- auto-spin has to yield for the same reason given in the
  // comment inside navGoToFace above, so it does not fight the drag.
  if (controls.autoRotate) {
    controls.autoRotate = false;
    const spin = document.getElementById('t-spin');
    if (spin) spin.checked = false;
  }
});
navCanvas.addEventListener('pointermove', function (e) {
  if (navDragButtonDown) {
    const dx = e.clientX - navDragLastX, dy = e.clientY - navDragLastY;
    navDragLastX = e.clientX; navDragLastY = e.clientY;
    if (!navDragMoved) {
      const totalX = e.clientX - navDragStartX, totalY = e.clientY - navDragStartY;
      if (Math.hypot(totalX, totalY) > NAV_DRAG_THRESHOLD) {
        navDragMoved = true;
        navDragging = true;
        navDragCount++;
        navCanvas.style.cursor = 'grabbing';
      }
    }
    if (navDragMoved) navOrbitBy(dx, dy);
    return;
  }
  const idx = navPickIndex(e.clientX, e.clientY);
  if (idx !== navHoverIdx) {
    navHoverIdx = idx;
    navApplyHover();
    // 'grab', not 'default': the whole canvas is drag-enabled now, not just
    // the pickable faces, so even a non-face hover gets the grab affordance.
    navCanvas.style.cursor = idx >= 0 ? 'pointer' : 'grab';
    navRenderCube();
  }
});
function navEndDrag(e) {
  if (!navDragButtonDown) return;
  navDragButtonDown = false;
  navDragging = false;
  navCanvas.style.cursor = 'grab';
  if (e && e.pointerId !== undefined) {
    try { navCanvas.releasePointerCapture(e.pointerId); } catch (err) { /* already released */ }
  }
}
navCanvas.addEventListener('pointerup', function (e) {
  if (e.button !== 0) return;
  const wasDrag = navDragMoved;
  navDragMoved = false;
  navEndDrag(e);
  // Only a press that never crossed the drag threshold snaps a face -- a
  // real drag already did its job by orbiting the camera, and actioning a
  // face on top of that would fight the orientation the drag just set.
  if (!wasDrag) {
    const idx = navPickIndex(e.clientX, e.clientY);
    if (idx >= 0) navGoToFace(idx);
  }
});
navCanvas.addEventListener('pointercancel', function (e) { navDragMoved = false; navEndDrag(e); });
window.addEventListener('blur', function () { navDragMoved = false; navEndDrag(); });
navCanvas.addEventListener('pointerleave', function () {
  if (navHoverIdx !== -1) {
    navHoverIdx = -1;
    navApplyHover();
    if (!navDragButtonDown) navCanvas.style.cursor = 'grab';
    navRenderCube();
  }
});

navSyncCamera();   // first frame -- render() already ran once, before this section existed

// Test/automation hooks, same shape as __measureState / __measureAt.
window.__navCubeState = function () {
  return {
    faces: NAV_FACES.map(f => f.key),
    hovered: (navHoverIdx >= 0 && NAV_FACES[navHoverIdx]) ? NAV_FACES[navHoverIdx].key : null,
    lastView: navLastView,
    dragging: navDragging,
    dragCount: navDragCount
  };
};
window.__navCubeClick = function (key) {
  const idx = NAV_FACES.findIndex(f => f.key === key);
  if (idx < 0) return null;
  navGoToFace(idx, true);   // instant: automation shouldn't have to wait out the tween
  return window.__navCubeState();
};
// Synthetic drag for automation: applies navOrbitBy's math directly rather
// than dispatching real pointer events, since pointer capture + a movement
// threshold are awkward to drive from a test harness. Counts as one drag
// gesture, matching what a real press-move-release does.
window.__navCubeDrag = function (dx, dy) {
  navDragging = true;
  navDragCount++;
  navOrbitBy(dx, dy);
  navDragging = false;
  return window.__navCubeState();
};
