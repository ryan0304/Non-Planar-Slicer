#!/usr/bin/env python3
"""The designer's control search box, tested in a real browser.

Plain ``python tools/test_viewer_search_index.py``: PASS/FAIL/SKIP per case,
non-zero exit on failure. Needs Chrome; without it the browser cases are SKIP.

What once broke, and what is therefore checked on the results a visitor sees:

  * labels had swallowed the info-button glyph ("Wall generator (i)");
  * every row of the right-hand planar bar claimed to be in "Design" instead of
    its own group ("wall generator is at the planar > quality");
  * so Quality's and Speed's "Outer wall" rows looked identical.

The user then settled the shape of the crumb: a planar row shows its group name
ALONE ("Quality", never "Planar > Quality") and the left sidebar keeps showing
only its step, or "Viewer". Do not "fix" that toward compound crumbs.

The expected results are not taken from the search code. They come from the
page as laid out: the text a row shows, the heading printed above it, the name
on the step button that opens it.
"""
from __future__ import annotations

import collections
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from web_harness import ROOT, Checks, Chrome, Server, find_chrome  # noqa: E402

T = Checks()

# Every labelled control row on the page, with the place a visitor finds it.
# (A row inside the Point Edit window is not searchable, by design.)
ROWS = r"""(function(){
  var out = [];
  document.querySelectorAll('#panel-scroll .drow, #panel-scroll label.row,' +
      ' #planar-panel .panel-scroll .drow, #planar-panel .panel-scroll label.row').forEach(function(row){
    var span = [].filter.call(row.children, function(e){ return e.tagName === 'SPAN'; })[0];
    if(!span) return;
    var label = [].filter.call(span.childNodes, function(n){ return n.nodeType === 3; })
      .map(function(n){ return n.data; }).join('').replace(/\s+/g, ' ').trim();
    if(!label) return;
    var planar = !!row.closest('#planar-panel'), place;
    if(planar){
      [].forEach.call(document.querySelectorAll('#planar-panel h3'), function(h){
        if(h.compareDocumentPosition(row) & 4)
          place = [].filter.call(h.childNodes, function(n){ return n.nodeType === 3; })
            .map(function(n){ return n.data; }).join('').trim();
      });
    } else if(row.closest('#mode-viewer')) place = 'Viewer';
    else {
      var p = row.closest('.step-panel');
      var b = p && document.querySelector('.step-item[data-step=' + p.id.slice(5) + ']');
      place = b ? b.textContent.replace(/[^A-Za-z]/g, '') : 'Design';
    }
    out.push({label: label, place: place, planar: planar});
  });
  return out; })()"""

# What the box lists for each query, exactly as rendered.
ASK = r"""(function(queries){
  var box = document.getElementById('param-search-input');
  var list = document.getElementById('param-search-results');
  return queries.map(function(q){
    box.value = q; box.dispatchEvent(new Event('input', {bubbles: true}));
    if(!list.offsetHeight) return [];
    return [].map.call(list.querySelectorAll('.param-search-item'), function(i){
      return [i.children[0].textContent, i.children[1].textContent]; });
  }); })(%s)"""

PLANAR_GROUPS = {"Quality", "Strength", "Speed", "Support", "Others", "Seam blend"}
LEFT_PLACES = {"Model", "Texture", "Print", "Generate", "Viewer", "Design"}


def test_results(c):
    rows = c.js(ROWS)
    planar = [r for r in rows if r["planar"]]
    T.check(len(rows) > 80, "the page has %d labelled controls" % len(rows))
    T.check(len(planar) >= 40, "%d of them are in the planar bar" % len(planar))

    want = collections.defaultdict(collections.Counter)
    for r in rows:
        want[r["label"]][r["place"]] += 1
    labels = sorted(want)
    got = dict(zip(labels, c.js(ASK % json.dumps(labels))))
    missing, wrong, seen = [], [], []
    for label in labels:
        shown = collections.Counter(p for lab, p in got[label] if lab == label)
        seen += [(lab, p) for lab, p in got[label]]
        if not shown:
            missing.append(label)
        elif shown != want[label] and len(got[label]) < 12:   # 12 = list is cut
            wrong.append((label, dict(shown), dict(want[label])))
    T.check(not missing, "typing any control's label finds it", missing[:6])
    T.check(not wrong, "each result shows where that control is", wrong[:4])

    glyphs = [s for s in seen if re.search("[\u24d8\u25be\x00-\x1f\x7f]", s[0])]
    T.check(not glyphs, "no label has swallowed a button or chevron glyph", glyphs[:4])
    T.check(all(s[0].strip() and len(s[0]) <= 40 for s in seen),
            "no label is blank or long enough to be leaked markup",
            [s for s in seen if not s[0].strip() or len(s[0]) > 40][:3])
    places = {p for _l, p in seen}
    T.check(places <= PLANAR_GROUPS | LEFT_PLACES and PLANAR_GROUPS <= places,
            "crumbs are a planar group or a step, alone", sorted(places))
    T.check(got.get("Wall generator") == [["Wall generator", "Quality"]],
            "'Wall generator' is in Quality", got.get("Wall generator"))
    for label in ("Outer wall", "Inner wall", "Top surface", "Sparse infill",
                  "Internal solid infill"):
        T.check(sorted(p for lab, p in got.get(label, []) if lab == label)
                == ["Quality", "Speed"], "'%s' is listed under Quality and Speed" % label,
                got.get(label))

    # Two results that look the same cannot be told apart. The two known pairs
    # (the design's and the imported model's height) are accepted; no new ones.
    twins = {(label, p) for label in labels
             for p, n in collections.Counter(p for lab, p in got[label] if lab == label).items()
             if n > 1}
    T.check(twins == {("Height (mm)", "Model"), ("Layer height", "Model")},
            "no two results look identical, except the two known pairs", sorted(twins))


def state(c, id_):
    return c.js("""(function(e){ var row = e.closest('.drow, label.row'), r = row.getBoundingClientRect();
      return {seen: r.height > 0 && r.top >= 0 && r.bottom <= innerHeight,
              lit: row.classList.contains('param-search-hit'),
              open: document.getElementById('param-search-results').classList.contains('open')}; })
      (document.getElementById(%s))""" % json.dumps(id_))


def query(c, text):
    if not c.visible("#param-search-input"):
        c.click("#mode-viewer .mode-btn[data-mode=design]")
    c.click("#param-search-input")
    c.js("document.getElementById('param-search-input').select()")
    c.call("Input.insertText", text=text)


def test_use(c):
    """Real keyboard and mouse: choosing a result takes you to the control."""
    query(c, "skirt")
    c.click("#param-search-results .param-search-item")
    c.pump(0.2)
    s = state(c, "d-skirt")
    T.check(s["seen"] and s["lit"] and not s["open"], "a click goes to the control", s)

    T.check(not c.visible("#d-spine"), "(Lean is in a closed section)")
    query(c, "lean (mm)")
    c.key("Enter", 13)
    c.pump(0.2)
    s = state(c, "d-spine")
    T.check(s["seen"] and s["lit"], "Enter opens a closed section and shows the control", s)

    query(c, "twist")
    first = c.text("#param-search-results .param-search-item.active")
    c.key("ArrowDown", 40)
    second = c.text("#param-search-results .param-search-item.active")
    T.check(first and second and first != second, "arrow keys move through the results",
            (first, second))
    c.key("Escape", 27)
    T.check(c.value("#param-search-input") == "" and not c.visible("#param-search-results"),
            "Escape clears the box and closes the list")

    query(c, "print speed")
    c.key("Enter", 13)
    c.pump(0.2)
    T.check(state(c, "d-speed")["seen"], "a result on another step opens that step")
    query(c, "x-ray")
    c.key("Enter", 13)
    c.pump(0.2)
    T.check(state(c, "t-xray")["seen"], "a viewer result switches to the viewer")

    query(c, "no such control")
    T.check(not c.visible("#param-search-results"), "nothing found shows no list")
    c.key("Escape", 27)
    T.check(c.value("#param-search-input") == "", "Escape clears a query without results")


def test_sections(c):
    """Every heading that names a group folds exactly its own rows."""
    bad = c.js(r"""[].filter.call(document.querySelectorAll('[id^=sec-head-]'), function(h){
      var body = document.getElementById(h.getAttribute('aria-controls'));
      if(!body || !h.classList.contains('sec-toggle')) return true;
      var a = body.style.display; h.click(); var b = body.style.display; h.click();
      return a === b || body.style.display !== a;
    }).map(function(h){ return h.id; })""")
    n = c.js("document.querySelectorAll('#planar-panel [id^=sec-head-]').length")
    T.check(not bad and n == 6, "every section heading folds and unfolds its section", (bad, n))


def test_dead_registrations():
    """registerSection() silently ignores ids that do not exist, so nothing on
    screen shows a dead call. Two are known and harmless; no new ones."""
    with open(os.path.join(ROOT, "viewer", "designer.js"), encoding="utf-8") as f:
        js = f.read()
    with open(os.path.join(ROOT, "viewer", "index.html"), encoding="utf-8") as f:
        html = f.read()
    calls = re.findall(r"registerSection\(\s*'([^']+)'\s*,\s*document\.getElementById\('([^']+)'\)"
                       r"\s*,\s*document\.getElementById\('([^']+)'\)", js)
    dead = {k for k, a, b in calls if 'id="%s"' % a not in html or 'id="%s"' % b not in html}
    T.check(len(calls) > 10 and dead == {"importstl", "cooling"},
            "the only dead section registrations are the two known ones", sorted(dead))


def main():
    t0 = time.time()
    test_dead_registrations()
    if not find_chrome():
        T.skip("search box in the browser", "Chrome not found")
        return T.summary(time.time() - t0)
    with Server() as s, Chrome() as c:
        c.goto(s.base + "/viewer/index.html", "!!window.__zoneDebug")
        c.click("#guide-modal-close")
        for test in (test_results, test_use, test_sections):
            try:
                test(c)
            except Exception as e:
                T.check(False, test.__name__ + " ran to its end", "%s: %s"
                        % (type(e).__name__, e))
        T.check(not c.errors, "no console errors", c.errors[:3])
    return T.summary(time.time() - t0)


if __name__ == "__main__":
    sys.exit(main())
