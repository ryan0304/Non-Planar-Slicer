#!/usr/bin/env python3
"""Tests for serve.py's static file allowlist.

Plain ``python tools/test_static_allowlist.py``: prints PASS/FAIL per case,
exits non-zero on any failure.

The document root is the repo checkout, so on a hosted instance anything the
static handler will serve is public. Requests go to a real server on a free
127.0.0.1 port through http.client, which sends the path exactly as written
(a browser or urllib would tidy ".." away before the server saw it).
"""
from __future__ import annotations

import http.client
import os
import posixpath
import re
import shutil
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import serve

_FAILURES: list[str] = []
_SKIPPED: list[str] = []


def skip(label: str) -> None:
    print(f"SKIP  {label}")
    _SKIPPED.append(label)


def check(cond: bool, label: str, detail: str = "") -> None:
    if cond:
        print(f"PASS  {label}")
    else:
        print(f"FAIL  {label}  {detail}")
        _FAILURES.append(label)


class _Quiet(serve.Handler):
    def log_message(self, fmt, *args):
        pass


def _request(port, method, path):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        conn.request(method, path)
        r = conn.getresponse()
        return r.status, dict(r.getheaders()), r.read()
    finally:
        conn.close()


SERVED = [
    ("/viewer/index.html", "viewer/index.html"),
    ("/viewer/", "viewer/index.html"),
    ("/viewer/index.html?selftest=1", "viewer/index.html"),
    ("/viewer/style.css?v=7", "viewer/style.css"),
    ("/viewer/viewer.js", "viewer/viewer.js"),
    ("/viewer/preview_math.js", "viewer/preview_math.js"),
    ("/viewer/param_help.js", "viewer/param_help.js"),
    ("/viewer/designer.js", "viewer/designer.js"),
    ("/viewer/guide.js", "viewer/guide.js"),
    ("/viewer/guide/00-read-first.png", "viewer/guide/00-read-first.png"),
    ("/viewer/guide/01-fastest-start/01.png",
     "viewer/guide/01-fastest-start/01.png"),
    ("/viewer/dev_smoke.html", "viewer/dev_smoke.html"),
    ("/viewer/brand/trident-mark-full.svg", "viewer/brand/trident-mark-full.svg"),
    ("/examples/01_gentle_wave_vase.gcode",
     "examples/01_gentle_wave_vase.gcode"),
    ("/examples/01b_probe_safe_vase.gcode",
     "examples/01b_probe_safe_vase.gcode"),
    ("/viewer/%69ndex.html", "viewer/index.html"),
]

BLOCKED = [
    "/serve.py", "/CLAUDE.md", "/README.md", "/render.yaml", "/Dockerfile",
    "/generate.py", "/trident_gcode/__init__.py", "/tools", "/tools/",
    "/tools/check_regression.py", "/regression_ref/",
    "/regression_ref/ref_surface_spiral.gcode",
    # Directory listings, allowed trees included.
    "/viewer/guide", "/viewer/guide/", "/viewer/brand/", "/examples",
    "/examples/", "/.", "/./",
    # Wrong type inside an allowed tree.
    "/viewer/brand/README.md", "/examples/mesh_fc.py",
    "/examples/cylinder.stl",
    # Hidden names.
    "/.git/config", "/.git/HEAD", "/.gitignore", "/%2egit/config",
    "/viewer/.hidden.js",
    # Traversal: literal, encoded, double encoded.
    "/viewer/../serve.py", "/viewer/%2e%2e/serve.py",
    "/viewer/%2E%2E%2Fserve.py", "/viewer/..%2fserve.py",
    "/viewer/%252e%252e/serve.py", "/viewer/guide/../../serve.py",
    "/viewer/./index.html", "/viewer/..", "/viewer/../",
    # Double slashes.
    "//serve.py", "///CLAUDE.md", "/viewer//../serve.py",
    "/viewer//index.html", "//viewer/../serve.py",
    # Backslashes, drive letters, absolute paths.
    "/viewer\\..\\serve.py", "/viewer/..\\serve.py",
    "/viewer/%5c..%5cserve.py", "/viewer/..%5c..%5cserve.py",
    "/C:/Windows/win.ini", "/viewer/C:/Windows/win.ini",
    "/viewer/C:%5cWindows%5cwin.ini", "/viewer/%2fserve.py",
    # NTFS streams, trailing dot and space, NUL, 8.3 names, bad UTF-8.
    "/serve.py::$DATA", "/viewer/index.html::$DATA",
    "/viewer/index.html:stream", "/serve.py.", "/serve.py%20",
    "/viewer/index.html.", "/viewer/index.html%20", "/viewer/index.html%00",
    "/serve.py%00.js", "/viewer/INDEX~1.HTM", "/viewer/%c0%ae%c0%ae/serve.py",
    # Case tricks.
    "/SERVE.PY", "/Serve.Py", "/claude.MD", "/Tools/", "/VIEWER/../SERVE.PY",
    "/viewer/brand/README.MD",
    # Not files.
    "/viewer/nope.js", "/favicon.ico", "/nope",
]


# What a browser needs to be told, by extension. A .js or .css with the wrong
# type is refused outright by a browser that honours nosniff.
TYPES = {
    ".html": {"text/html"}, ".css": {"text/css"}, ".png": {"image/png"},
    ".js": {"text/javascript", "application/javascript"},
    ".svg": {"image/svg+xml"}, ".webp": {"image/webp"},
}


def _type_ok(url_or_rel, headers):
    ext = os.path.splitext(url_or_rel)[1]
    got = headers.get("Content-type", headers.get("Content-Type", ""))
    return ext not in TYPES or got.split(";")[0].strip() in TYPES[ext]


def test_real_landing(port):
    """The landing page in this checkout: everything it links to is served.

    test_landing() below proves the rules on a made-up site; this one proves
    that the real page does not ask for something those rules refuse.
    """
    raw = (ROOT / "landing" / "index.html").read_bytes()
    page = raw.decode("utf-8")
    status, headers, body = _request(port, "GET", "/")
    check(status == 200 and body == raw
          and _type_ok(".html", headers), "GET / is the real landing page",
          f"status {status} {headers}")
    refs = set(re.findall(r'(?:src|href)="([^"#:]+)"', page))
    for css in (ROOT / "landing" / "css").glob("*.css"):
        for u in re.findall(r"url\(['\"]?([^)'\"#:]+)['\"]?\)",
                            css.read_text(encoding="utf-8")):
            refs.add("/css/" + u if not u.startswith("/") else u)
    check(len(refs) >= 9, f"the landing page has {len(refs)} local references")
    for ref in sorted(refs):
        url = ref if ref.startswith("/") else "/" + ref
        if "/../" in url:                   # as a browser would resolve it
            url = posixpath.normpath(url)
        status, headers, body = _request(port, "GET", url)
        check(status == 200 and body and _type_ok(url, headers),
              f"landing page's {ref} is served with the right type",
              f"status {status}, {headers.get('Content-type')}")


def test_served(port):
    for url, rel in SERVED:
        want = (ROOT / rel).read_bytes()
        status, headers, body = _request(port, "GET", url)
        check(status == 200 and body == want, f"GET {url} served",
              f"status {status}, {len(body)} bytes")
        check(_type_ok(rel, headers), f"GET {url} has the right type",
              str(headers.get("Content-type")))
        check(headers.get("Cache-Control") == "no-cache",
              f"GET {url} keeps Cache-Control", str(headers))
        status, headers, body = _request(port, "HEAD", url)
        check(status == 200 and body == b""
              and headers.get("Content-Length") == str(len(want)),
              f"HEAD {url} served", f"status {status}")


def test_blocked(port):
    secret = (ROOT / "serve.py").read_bytes()[:64]
    for url in BLOCKED:
        for method in ("GET", "HEAD"):
            status, _, body = _request(port, method, url)
            check(status == 404 and secret not in body
                  and b"Directory listing" not in body,
                  f"{method} {url} is 404", f"status {status}")


def test_redirects_and_api(port):
    for method in ("GET", "HEAD"):
        status, headers, _ = _request(port, method, "/viewer?selftest=1")
        check(status == 301 and headers.get("Location") == "/viewer/?selftest=1",
              f"{method} /viewer redirects to /viewer/", f"status {status}")
    for url in ("/api/printers", "/api/filaments", "/api/orca_status",
                "/api/printer?key=trident", "/api/printer/export?key=trident"):
        status, _, body = _request(port, "GET", url)
        check(status == 200 and body.startswith(b"{"), f"GET {url} answers",
              f"status {status}")


def _link_dir(target, link):
    """Directory symlink, or an NTFS junction where symlinks need admin."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except OSError:
        if os.name != "nt":
            return False
    try:
        import _winapi  # stdlib; creates a junction without any privilege
        _winapi.CreateJunction(target, link)
    except (ImportError, AttributeError, OSError):
        return False
    return True


def _unlink_dir(link):
    # Remove the link itself first so rmtree never follows it.
    if os.path.islink(link):
        os.unlink(link)
    else:
        os.rmdir(link)


def test_link_cannot_escape(port):
    """A link inside viewer/ that points outside it, in a throwaway root."""
    saved = serve.REPO_ROOT
    tmp = tempfile.mkdtemp(prefix="trident_static_")
    link = os.path.join(tmp, "viewer", "out")
    linked = False
    try:
        os.mkdir(os.path.join(tmp, "viewer"))
        os.mkdir(os.path.join(tmp, "private"))
        for rel in ("viewer/ok.js", "private/secret.js"):
            with open(os.path.join(tmp, rel), "w") as fh:
                fh.write("x")
        serve.REPO_ROOT = tmp
        linked = _link_dir(os.path.join(tmp, "private"), link)
        status, _, _ = _request(port, "GET", "/viewer/ok.js")
        check(status == 200, "temp root: ordinary file served", str(status))
        if linked:
            status, _, _ = _request(port, "GET", "/viewer/out/secret.js")
            check(status == 404, "link out of viewer/ is 404", str(status))
        else:
            skip("link escape: cannot create a link on this system")
    finally:
        serve.REPO_ROOT = saved
        if linked:
            _unlink_dir(link)
        shutil.rmtree(tmp, ignore_errors=True)


# A throwaway root standing in for a checkout with a landing page.
LANDING_FILES = {
    "landing/index.html": "text/html",
    "landing/css/site.css": "text/css",
    "landing/js/app.js": None,          # JS MIME type differs between OSes
    "landing/assets/a.svg": "image/svg+xml",
    "landing/assets/a.png": "image/png",
    "landing/assets/a.jpg": "image/jpeg",
    "landing/assets/img/b.webp": "image/webp",
}
NOT_LANDING = [
    "serve.py", "private/secret.js", "css/root.css", "viewer/index.html",
    "landing/other.html", "landing/notes.txt", "landing/assets/notes.md",
    "landing/assets/.hidden.png",
]
LANDING_BLOCKED = [
    "/landing", "/landing/", "/landing/index.html", "/landing/css/site.css",
    "/index.html", "/other.html", "/notes.txt", "/serve.py", "/css/root.css",
    "/css", "/css/", "/js/", "/assets/", "/assets/img/", "/assets/notes.md",
    "/assets/.hidden.png", "/CSS/site.css", "/css/site.css::$DATA",
    "/js//app.js", "/css/../index.html", "/css/../../serve.py",
    "/css/%2e%2e/index.html", "/js/..%2f..%2fserve.py",
    "/assets/%5c..%5c..%5cserve.py", "/assets/..%5c..%5cprivate/secret.js",
    "/assets/%252e%252e/%252e%252e/serve.py", "/%2fserve.py",
    "/assets/C:/Windows/win.ini",
]


def _write(root, rel):
    path = os.path.join(root, *rel.split("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(("content of " + rel).encode("ascii"))


def _check_root_redirect(port, why):
    for method in ("GET", "HEAD"):
        for url in ("/", "/?utm=x"):
            status, headers, _ = _request(port, method, url)
            check(status == 302
                  and headers.get("Location") == "/viewer/index.html",
                  f"{why}: {method} {url} redirects to the app",
                  f"status {status}")


def test_landing(port):
    saved = serve.REPO_ROOT
    tmp = tempfile.mkdtemp(prefix="trident_landing_")
    link = os.path.join(tmp, "landing", "assets", "out")
    linked = False
    try:
        serve.REPO_ROOT = tmp
        _write(tmp, "viewer/index.html")
        _check_root_redirect(port, "no landing/")
        _write(tmp, "landing/css/site.css")
        _check_root_redirect(port, "no landing/index.html")

        for rel in list(LANDING_FILES) + NOT_LANDING:
            _write(tmp, rel)
        urls = {"/" + rel[len("landing/"):]: rel for rel in LANDING_FILES}
        del urls["/index.html"]
        urls["/"] = urls["/?utm=x"] = "landing/index.html"
        urls["/viewer/index.html"] = "viewer/index.html"
        for url, rel in urls.items():
            want = ("content of " + rel).encode("ascii")
            ctype = LANDING_FILES.get(rel)
            for method in ("GET", "HEAD"):
                status, headers, body = _request(port, method, url)
                check(status == 200
                      and body == (want if method == "GET" else b"")
                      and headers.get("Content-Length") == str(len(want))
                      and headers.get("Cache-Control") == "no-cache",
                      f"landing: {method} {url} served", f"status {status}")
                if ctype:
                    check(headers.get("Content-type") == ctype,
                          f"landing: {method} {url} is {ctype}",
                          str(headers.get("Content-type")))
        # Explicit, so a machine whose MIME table knows .webp cannot mask it.
        check(serve.Handler.extensions_map.get(".webp") == "image/webp",
              ".webp type does not depend on the OS")

        linked = _link_dir(os.path.join(tmp, "private"), link)
        blocked = list(LANDING_BLOCKED)
        if linked:
            blocked.append("/assets/out/secret.js")
        else:
            skip("landing link escape: cannot create a link")
        for url in blocked:
            for method in ("GET", "HEAD"):
                status, _, _ = _request(port, method, url)
                check(status == 404, f"landing: {method} {url} is 404",
                      f"status {status}")
    finally:
        serve.REPO_ROOT = saved
        if linked:
            _unlink_dir(link)
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    httpd = serve._Server(("127.0.0.1", 0), _Quiet)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        test_served(port)
        test_real_landing(port)
        test_blocked(port)
        test_redirects_and_api(port)
        test_link_cannot_escape(port)
        test_landing(port)
    finally:
        httpd.shutdown()
        httpd.server_close()
    if _FAILURES:
        print(f"\n{len(_FAILURES)} FAILED, {len(_SKIPPED)} skipped")
        return 1
    print(f"\nALL PASS, {len(_SKIPPED)} skipped" if _SKIPPED else "\nALL PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
