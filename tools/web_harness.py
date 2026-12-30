"""Shared pieces for the website tests (standard library only).

    Checks    PASS / FAIL / SKIP counter. SKIP is counted, never a pass.
    Server    the real serve.py on a free port, output kept in a temp file.
    Chrome    a real Chrome with a throwaway profile, driven over the DevTools
              protocol through the small WebSocket client below.
    Gcode     an INDEPENDENT reading of a G-code file. It deliberately shares
              nothing with trident_gcode/analyze.py, so a mistake there cannot
              hide a mistake in the file.
    Stl       an independent STL reader with a watertightness check.

Used by tools/test_website.py and tools/test_viewer_search_index.py.
"""
from __future__ import annotations

import base64
import json
import math
import os
import random
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MIN_FREE_BYTES = 2 * 1024 ** 3


# ---- results -----------------------------------------------------------------
class Checks:
    def __init__(self):
        self.passed = 0
        self.failed = []
        self.skipped = []
        self.group = ""

    def check(self, ok, label, detail=""):
        name = ("[%s] " % self.group if self.group else "") + label
        if ok:
            self.passed += 1
            print("PASS  " + name, flush=True)
        else:
            self.failed.append(name)
            print("FAIL  %s   -> %s" % (name, ascii_only(detail)), flush=True)
        return bool(ok)

    def near(self, got, want, tol, label):
        ok = (isinstance(got, (int, float)) and math.isfinite(got)
              and abs(got - want) <= tol)
        return self.check(ok, "%s = %g (+-%g)" % (label, want, tol),
                          "got %r" % (got,))

    def skip(self, label, why):
        name = ("[%s] " % self.group if self.group else "") + label
        self.skipped.append(name)
        print("SKIP  %s   -> %s" % (name, ascii_only(why)), flush=True)

    def summary(self, seconds):
        print("\n%d passed, %d failed, %d skipped in %.0f s"
              % (self.passed, len(self.failed), len(self.skipped), seconds))
        for n in self.failed:
            print("  FAILED   " + n)
        for n in self.skipped:
            print("  SKIPPED  " + n)
        return 1 if self.failed or not self.passed else 0


def ascii_only(s):
    return str(s).encode("ascii", "backslashreplace").decode("ascii")


# ---- server ------------------------------------------------------------------
def free_port():
    """A free port from 8831 up. 8777 (the app's own default) is below the
    range, so a copy the user has open is never touched. Random, so that two
    test runs side by side do not take each other's port during a restart."""
    for _ in range(200):
        port = random.randrange(8831, 9900)
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", port))
            return port
        except OSError:
            continue
        finally:
            s.close()
    raise RuntimeError("no free port")


class Server:
    def __init__(self, env=None, root=ROOT, port=None, run=None):
        self.args = ["-c", run] if run else ["serve.py"]
        self.env = env or {}
        self.root = root
        self.port = port or free_port()
        self.chosen = port is not None
        self.base = "http://127.0.0.1:%d" % self.port
        self.proc = None
        self.log = None
        self.temp = None

    def start(self):
        env = dict(os.environ, PORT=str(self.port), PYTHONDONTWRITEBYTECODE="1")
        # Its own temp folder: stop() kills it, and what it was just checking
        # would stay behind (1.4 GB after three days of test runs).
        self.temp = tempfile.mkdtemp(prefix="webtest_server_")
        env.update(TMP=self.temp, TEMP=self.temp, TMPDIR=self.temp)
        env.update(self.env)
        self.log = tempfile.TemporaryFile()
        self.proc = subprocess.Popen(
            [sys.executable] + self.args, cwd=self.root, env=env,
            stdin=subprocess.DEVNULL, stdout=self.log, stderr=subprocess.STDOUT)
        end = time.time() + 40
        while time.time() < end:
            if self.proc.poll() is not None:
                raise RuntimeError("server exited: " + self.output())
            try:
                urllib.request.urlopen(self.base + "/api/printers", timeout=2).read()
            except OSError:
                time.sleep(0.1)
                continue
            if self.chosen:         # the answer may come from another program on that
                try:                # port; ours then ends, and must not pass for it
                    self.proc.wait(timeout=2)
                    continue
                except subprocess.TimeoutExpired:
                    pass
            return self
        self.stop()
        raise RuntimeError("server did not start")

    def output(self):
        self.log.seek(0)
        return self.log.read().decode("utf-8", "replace")

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=10)
        if self.temp:
            shutil.rmtree(self.temp, ignore_errors=True)

    __enter__ = start

    def __exit__(self, *exc):
        self.stop()


def http(url, body=None, headers=None, timeout=300, method=None):
    """(status, headers, bytes). A 4xx/5xx is an answer here, not an exception.
    Redirects are not followed."""
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    data = None
    hdr = dict(headers or {})
    if body is not None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        hdr.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data, hdr, method=method)
    try:
        r = urllib.request.build_opener(NoRedirect).open(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        r = e
    with r:
        return r.status, r.headers, r.read()


def http_json(url, body=None, headers=None, timeout=300):
    status, _h, raw = http(url, body, headers, timeout)
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, {}


# ---- websocket ---------------------------------------------------------------
class WebSocket:
    """Client side of RFC 6455, only what the DevTools protocol needs."""

    def __init__(self, url):
        m = re.match(r"ws://([^:/]+):(\d+)(/.*)$", url)
        self.sock = socket.create_connection((m[1], int(m[2])), timeout=20)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((
            "GET %s HTTP/1.1\r\nHost: %s:%s\r\nUpgrade: websocket\r\n"
            "Connection: Upgrade\r\nSec-WebSocket-Key: %s\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n" % (m[3], m[1], m[2], key)).encode())
        self.buf = b""
        while b"\r\n\r\n" not in self.buf:
            self.buf += self.sock.recv(4096)
        head, self.buf = self.buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n")[0]:
            raise RuntimeError("websocket refused: %r" % head[:100])

    def _frame(self, op, data):
        n = len(data)
        head = bytes([0x80 | op])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        key = int.from_bytes((mask * (n // 4 + 1))[:n], "big") if n else 0
        body = (int.from_bytes(data, "big") ^ key).to_bytes(n, "big") if n else b""
        self.sock.settimeout(30)
        self.sock.sendall(head + mask + body)

    def send(self, text):
        self._frame(1, text.encode())

    def _need(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(1 << 20)
            if not chunk:
                raise ConnectionError("browser closed the connection")
            self.buf += chunk

    def recv(self, timeout):
        """One whole text message, or None if nothing arrives in `timeout`.
        A timeout never loses bytes: a frame is taken only once complete."""
        end = time.time() + timeout
        parts = b""
        while True:
            self.sock.settimeout(max(0.001, end - time.time()))
            try:
                self._need(2)
            except (socket.timeout, TimeoutError):
                if not parts:
                    return None
                end = time.time() + 30
                continue
            self.sock.settimeout(30)
            b0, n, at = self.buf[0], self.buf[1] & 127, 2
            if n == 126:
                self._need(4)
                n, at = struct.unpack(">H", self.buf[2:4])[0], 4
            elif n == 127:
                self._need(10)
                n, at = struct.unpack(">Q", self.buf[2:10])[0], 10
            self._need(at + n)
            data, self.buf = self.buf[at:at + n], self.buf[at + n:]
            op = b0 & 15
            if op == 8:
                raise ConnectionError("browser closed the connection")
            if op == 9:
                self._frame(10, data)
                continue
            if op == 10:
                continue
            parts += data
            if b0 & 0x80:
                return parts.decode("utf-8", "replace")

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


# ---- chrome ------------------------------------------------------------------
def find_chrome():
    names = [os.environ.get("CHROME", ""),
             r"C:\Program Files\Google\Chrome\Application\chrome.exe",
             r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
             "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"]
    names += [shutil.which(n) or "" for n in
              ("google-chrome", "chromium", "chromium-browser", "chrome")]
    return next((n for n in names if n and os.path.isfile(n)), None)


class JsError(Exception):
    pass


class UiError(Exception):
    """A visitor could not do this: the control is missing, hidden or covered."""


class Chrome:
    """One browser with one throwaway profile and one page."""

    def __init__(self, headed=False, webgl=True, width=1400, height=900):
        exe = find_chrome()
        if not exe:
            raise FileNotFoundError("Chrome not found")
        if shutil.disk_usage(tempfile.gettempdir()).free < MIN_FREE_BYTES:
            raise RuntimeError("less than 2 GB free on the temp disk")
        self.headed = headed
        self.profile = tempfile.mkdtemp(prefix="webtest_chrome_")
        if os.name == "nt":            # Chrome wants native separators
            self.profile = self.profile.replace("/", "\\")
        self.downloads = self.profile + ("\\" if os.name == "nt" else "/") + "dl"
        os.mkdir(self.downloads)
        args = [exe, "--remote-debugging-port=0", "--user-data-dir=" + self.profile,
                "--no-first-run", "--no-default-browser-check", "--disable-extensions",
                "--safebrowsing-disable-download-protection",
                "--disable-component-update", "--disable-background-networking",
                "--disable-background-timer-throttling",
                "--disable-renderer-backgrounding", "--disk-cache-size=50000000",
                "--window-size=%d,%d" % (width, height + 90)]
        if not headed:
            args.append("--headless=new")
        if webgl:
            # The machine's own GPU when it has one (a software frame of a
            # whole toolpath takes 8 s), otherwise SwiftShader.
            args += ["--ignore-gpu-blocklist", "--enable-unsafe-swiftshader"]
        else:
            args += ["--disable-gpu", "--disable-3d-apis"]
        self.ws = None
        self.proc = subprocess.Popen(args + ["about:blank"], stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.next_id = 0
        self.replies = {}
        self.reset_logs()
        try:
            self._connect()
            for d in ("Page", "Runtime", "Log", "Network", "DOM"):
                self.call(d + ".enable")
            self.call("Browser.setDownloadBehavior", behavior="allow",
                      downloadPath=self.downloads, eventsEnabled=True)
            self.size(width, height)
        except BaseException:
            self.close()
            raise

    def _connect(self):
        path = os.path.join(self.profile, "DevToolsActivePort")
        end = time.time() + 60
        while time.time() < end:
            try:
                with open(path) as f:
                    port = f.read().split("\n")[0]
                if port:
                    pages = json.loads(urllib.request.urlopen(
                        "http://127.0.0.1:%s/json" % port, timeout=5).read())
                    page = next(p for p in pages if p["type"] == "page")
                    self.ws = WebSocket(page["webSocketDebuggerUrl"])
                    return
            except (OSError, StopIteration):
                pass
            time.sleep(0.1)
        raise RuntimeError("Chrome did not open its debugging port")

    def reset_logs(self):
        self.errors = []      # console errors, exceptions, failed loads
        self.dialogs = []
        self.saved = {}
        self.requests = {}    # requestId -> dict(url, method, body, status, mime)

    def _event(self, m):
        name, p = m["method"], m.get("params", {})
        if name == "Runtime.consoleAPICalled" and p["type"] in ("error", "assert"):
            self.errors.append("console: " + " ".join(
                str(a.get("value", a.get("description", ""))) for a in p["args"])[:400])
        elif name == "Runtime.exceptionThrown":
            d = p["exceptionDetails"]
            self.errors.append("exception: " + (d.get("exception", {}).get("description")
                                                or d["text"])[:400])
        elif name == "Log.entryAdded" and p["entry"]["level"] == "error":
            self.errors.append("log: %s %s" % (p["entry"]["text"][:300],
                                               p["entry"].get("url", "")))
        elif name == "Browser.downloadWillBegin":
            self.saved[p["guid"]] = {"name": p["suggestedFilename"], "state": ""}
        elif name == "Browser.downloadProgress" and p["guid"] in self.saved:
            self.saved[p["guid"]]["state"] = p["state"]
        elif name == "Page.javascriptDialogOpening":
            self.dialogs.append(p["message"])
            self._send("Page.handleJavaScriptDialog", {"accept": True})
        elif name == "Network.requestWillBeSent":
            r = p["request"]
            self.requests[p["requestId"]] = {
                "id": p["requestId"], "url": r["url"], "method": r["method"],
                "body": r.get("postData"), "has_body": r.get("hasPostData"),
                "status": None, "mime": None, "failed": None}
        elif name == "Network.responseReceived":
            q = self.requests.get(p["requestId"])
            if q:
                q["status"] = p["response"]["status"]
                q["mime"] = p["response"]["mimeType"]
        elif name == "Network.loadingFailed":
            q = self.requests.get(p["requestId"])
            if q and not p.get("canceled"):
                q["failed"] = p.get("errorText")

    def _send(self, method, params):
        self.next_id += 1
        self.ws.send(json.dumps({"id": self.next_id, "method": method,
                                 "params": params}))
        return self.next_id

    def _read(self, timeout):
        raw = self.ws.recv(timeout)
        if raw is None:
            return False
        m = json.loads(raw)
        if "id" in m:
            self.replies[m["id"]] = m
        else:
            self._event(m)
        return True

    def call(self, method, timeout=120, **params):
        i = self._send(method, params)
        end = time.time() + timeout
        while i not in self.replies:
            left = end - time.time()
            if left <= 0:
                raise TimeoutError(method + " got no answer")
            self._read(min(left, 5))
        m = self.replies.pop(i)
        self.replies.clear()          # answers nobody waits for (dialogs)
        if "error" in m:
            raise JsError("%s: %s" % (method, m["error"].get("message")))
        return m["result"]

    def pump(self, seconds):
        end = time.time() + seconds
        while time.time() < end:
            self._read(max(0.001, end - time.time()))

    # -- page --
    def js(self, expr, timeout=120):
        r = self.call("Runtime.evaluate", timeout=timeout, expression=expr,
                      awaitPromise=True, returnByValue=True, userGesture=True)
        if "exceptionDetails" in r:
            d = r["exceptionDetails"]
            raise JsError(d.get("exception", {}).get("description") or d["text"])
        return r["result"].get("value")

    def wait(self, expr, timeout=30, what=None):
        """Waits until `expr` is truthy and returns its value."""
        end = time.time() + timeout
        while True:
            try:
                v = self.js(expr)
            except JsError:
                v = None              # page is between two documents
            if v:
                return v
            if time.time() > end:
                raise UiError("timed out waiting for " + (what or expr))
            self.pump(0.05)

    def goto(self, url, ready="true", timeout=60):
        self.js("window.__leaving = true")
        self.call("Page.navigate", url=url)
        self.wait("!window.__leaving && document.readyState === 'complete' && (%s)" % ready,
                  timeout, "page " + url)

    def reload(self, ready="true", timeout=60):
        self.js("window.__leaving = true")
        self.call("Page.reload")
        self.wait("!window.__leaving && document.readyState === 'complete' && (%s)" % ready,
                  timeout, "reload")

    def size(self, w, h, mobile=False):
        self.call("Emulation.setDeviceMetricsOverride", width=w, height=h,
                  deviceScaleFactor=1, mobile=mobile)

    def media(self, reduced_motion):
        self.call("Emulation.setEmulatedMedia", features=[{
            "name": "prefers-reduced-motion",
            "value": "reduce" if reduced_motion else "no-preference"}])

    def shot(self, path):
        with open(path, "wb") as f:
            f.write(base64.b64decode(
                self.call("Page.captureScreenshot", format="png")["data"]))

    # -- input, the way a person gives it --
    def _slow(self):
        if self.headed:
            self.pump(0.35)

    def point(self, sel):
        """Scrolls `sel` into view and returns its centre, or raises UiError
        when a visitor could not click it (missing, hidden, disabled, covered).
        Waits until it stops moving: a notice that opens above it shifts it."""
        r = self.js("""(async function(){
          var e = document.querySelector(%s);
          if(!e) return {why:'not on the page'};
          var hit = e;
          if(e.type === 'radio' || e.type === 'checkbox'){
            var b = e.getBoundingClientRect();
            if((!b.width || getComputedStyle(e).opacity === '0') && e.closest('label')) hit = e.closest('label');
          }
          var r, was = '';
          for(var k = 0; k < 30; k++){
            hit.scrollIntoView({block:'center', inline:'center', behavior:'instant'});
            r = hit.getBoundingClientRect();
            var now = [r.left, r.top, r.width, r.height].join();
            if(now === was) break;
            was = now;
            await new Promise(function(f){ setTimeout(f, 20); });
          }
          if(!r.width || !r.height || getComputedStyle(hit).visibility !== 'visible') return {why:'not visible'};
          if(e.disabled) return {why:'disabled'};
          var pts = [[.5,.5],[.2,.5],[.8,.5],[.5,.25],[.5,.75]];
          for(var i=0;i<pts.length;i++){
            var x = r.left + r.width*pts[i][0], y = r.top + r.height*pts[i][1];
            var t = document.elementFromPoint(x, y);
            if(t && (hit.contains(t) || t.contains(hit) && t.closest('label') === hit.closest('label') && t.closest('label'))) return {x:x, y:y};
          }
          var c = document.elementFromPoint(r.left+r.width/2, r.top+r.height/2);
          return {why:'covered by ' + (c ? c.tagName + '#' + c.id + '.' + c.className : 'nothing (off screen)')};
        })()""" % json.dumps(sel))
        if "why" in r:
            raise UiError("%s is %s" % (sel, r["why"]))
        return r["x"], r["y"]

    def mouse(self, kind, x, y, button="left", clicks=1):
        self.call("Input.dispatchMouseEvent", type=kind, x=x, y=y,
                  button=button if kind != "mouseMoved" else "none",
                  clickCount=clicks if kind != "mouseMoved" else 0)

    def click(self, sel):
        x, y = self.point(sel)
        self.mouse("mouseMoved", x, y)
        self.mouse("mousePressed", x, y)
        self.mouse("mouseReleased", x, y)
        self._slow()

    def drag(self, x0, y0, x1, y1, steps=8):
        self.mouse("mouseMoved", x0, y0)
        self.mouse("mousePressed", x0, y0)
        for i in range(1, steps + 1):
            self.call("Input.dispatchMouseEvent", type="mouseMoved", button="left",
                      buttons=1, x=x0 + (x1 - x0) * i / steps, y=y0 + (y1 - y0) * i / steps)
        self.mouse("mouseReleased", x1, y1)
        self._slow()

    def key(self, name, code):
        for t in ("keyDown", "keyUp"):
            self.call("Input.dispatchKeyEvent", type=t, key=name, code=name,
                      windowsVirtualKeyCode=code)

    def type(self, sel, value):
        """Clicks a field, replaces its text and leaves it (Tab)."""
        self.click(sel)
        self.js("document.querySelector(%s).select()" % json.dumps(sel))
        self.call("Input.insertText", text=str(value))
        self.key("Tab", 9)
        self._slow()

    def choose(self, sel, value):
        """Native <select>: the popup is outside the page, so the option is set
        and the same two events Chrome fires are sent. The control must be
        visible and must really offer the option."""
        self.point(sel)
        ok = self.js("""(function(e, v){
          if(![].some.call(e.options, function(o){ return o.value === v && !o.disabled; })) return false;
          e.value = v;
          e.dispatchEvent(new Event('input', {bubbles:true}));
          e.dispatchEvent(new Event('change', {bubbles:true}));
          return true; })(document.querySelector(%s), %s)"""
                     % (json.dumps(sel), json.dumps(str(value))))
        if not ok:
            raise UiError("%s has no option %r" % (sel, value))
        self._slow()

    def tick(self, sel, on=True):
        if bool(self.js("document.querySelector(%s).checked" % json.dumps(sel))) != on:
            self.click(sel)

    def text(self, sel):
        return self.js("(function(e){ return e ? (e.innerText || e.textContent || '').trim() : ''; })"
                       "(document.querySelector(%s))" % json.dumps(sel)) or ""

    def value(self, sel):
        return self.js("document.querySelector(%s).value" % json.dumps(sel))

    def visible(self, sel):
        return bool(self.js(
            "(function(e){ if(!e) return false; var r = e.getBoundingClientRect();"
            " return r.width > 0 && r.height > 0 && getComputedStyle(e).visibility === 'visible'; })"
            "(document.querySelector(%s))" % json.dumps(sel)))

    def files(self, sel, *paths):
        """Gives files to an <input type=file>, as the file dialog would."""
        r = self.call("Runtime.evaluate",
                      expression="document.querySelector(%s)" % json.dumps(sel))
        self.call("DOM.setFileInputFiles", files=[os.path.abspath(p) for p in paths],
                  objectId=r["result"]["objectId"])
        self._slow()

    def download(self, action, timeout=60):
        """Runs `action` and returns the path of the file it downloads. The
        end is Chrome's own report, so a half-written file is never read."""
        for f in os.listdir(self.downloads):
            try:
                os.remove(os.path.join(self.downloads, f))
            except OSError:            # Chrome's own scratch file, still open
                pass
        self.saved = {}
        action()
        end = time.time() + timeout
        while time.time() < end:
            for guid, d in self.saved.items():
                if d["state"] == "completed":
                    return os.path.join(self.downloads, d["name"])
                if d["state"] == "canceled":
                    raise UiError("the download was cancelled")
            self.pump(0.05)
        raise UiError("no file was downloaded")

    def posted(self, path):
        """The JSON body of the last request to `path`."""
        for q in reversed(list(self.requests.values())):
            if q["method"] == "POST" and q["url"].endswith(path):
                body = q["body"]
                if body is None and q["has_body"]:
                    body = self.call("Network.getRequestPostData",
                                     requestId=q["id"])["postData"]
                return json.loads(body)
        return None

    def close(self):
        try:
            if self.ws:
                self._send("Browser.close", {})
                self.proc.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            pass
        if self.proc.poll() is None:
            if os.name == "nt":       # the whole tree of OUR browser, by pid
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(self.proc.pid)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                self.proc.kill()
            self.proc.wait(timeout=10)
        if self.ws:
            self.ws.close()
        for _ in range(40):           # Windows lets go of the files a bit later
            shutil.rmtree(self.profile, ignore_errors=True)
            if not os.path.exists(self.profile):
                return
            time.sleep(0.25)
        print("WARNING: could not delete " + self.profile)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


# ---- G-code ------------------------------------------------------------------
class Move:
    __slots__ = ("x0", "y0", "z0", "x", "y", "z", "e", "f", "sec", "line")

    @property
    def xy(self):
        return math.hypot(self.x - self.x0, self.y - self.y0)

    @property
    def length(self):
        return math.sqrt((self.x - self.x0) ** 2 + (self.y - self.y0) ** 2
                         + (self.z - self.z0) ** 2)


class Gcode:
    """Reads a file as a printer would: modes, positions, feedrates, heaters.

    Every number must be a plain finite decimal; anything else is recorded in
    `bad`. `sec` is the last whole-line comment, which is how the generator
    labels the parts of a print. `known` is False until each axis was given an
    absolute position, so nothing is assumed about where the head starts.
    """
    NUM = re.compile(r"^[-+]?(\d+(\.\d*)?|\.\d+)$")

    def __init__(self, text):
        self.text = text
        self.bad = []
        self.moves = []
        self.cmds = []                 # (line number, command, {letter: value}, code)
        pos = {"X": 0.0, "Y": 0.0, "Z": 0.0}
        known = set()
        e_pos, f = 0.0, None
        self.abs_xyz, self.rel_e = True, False
        self.moves_e_absolute = 0      # extruding moves made in M82 mode
        sec = ""
        for n, raw in enumerate(text.splitlines(), 1):
            code, _, note = raw.partition(";")
            code = code.strip()
            if not code:
                if note.strip():
                    sec = note.strip()
                continue
            words = code.split()
            cmd = words[0].upper()
            if not re.match(r"^[GMT]\d", cmd):
                self.cmds.append((n, cmd, {}, code))   # a Klipper macro
                continue
            args = {}
            for w in words[1:]:
                k, v = w[0].upper(), w[1:]
                if v and not self.NUM.match(v):
                    if cmd in ("G0", "G1", "G2", "G3", "G92", "M104", "M109",
                               "M140", "M190", "M106"):
                        self.bad.append("line %d: %s" % (n, code))
                    continue
                args[k] = float(v) if v else None
            self.cmds.append((n, cmd, args, code))
            if cmd == "G90":
                self.abs_xyz = True
            elif cmd == "G91":
                self.abs_xyz = False
            elif cmd == "M83":
                self.rel_e = True
            elif cmd == "M82":
                self.rel_e = False
            elif cmd == "G92":
                if "E" in args:
                    e_pos = args["E"] or 0.0
            elif cmd == "G28":
                known |= {"X", "Y", "Z"} if not args else set(args)
                for a in ("X", "Y", "Z"):
                    if not args or a in args:
                        pos[a] = 0.0
            elif cmd in ("G0", "G1"):
                m = Move()
                m.x0, m.y0, m.z0 = pos["X"], pos["Y"], pos["Z"]
                for a in ("X", "Y", "Z"):
                    if args.get(a) is not None:
                        if self.abs_xyz:
                            pos[a] = args[a]
                            known.add(a)
                        else:
                            pos[a] += args[a]
                if args.get("F") is not None:
                    f = args["F"]
                m.x, m.y, m.z = pos["X"], pos["Y"], pos["Z"]
                m.e = 0.0
                if args.get("E") is not None:
                    if self.rel_e:
                        m.e = args["E"]
                    else:
                        m.e, e_pos = args["E"] - e_pos, args["E"]
                        self.moves_e_absolute += 1
                m.f, m.sec, m.line = f, sec, n
                self.moves.append(m)
            elif cmd in ("G2", "G3"):
                self.bad.append("line %d: arc move not expected: %s" % (n, code))

    def section(self, word):
        return [m for m in self.moves if word in m.sec]

    def wall(self):
        """Printed points of the wall spiral, in order."""
        return [m for m in self.section("wall spiral") if m.e > 0 and m.xy > 0]

    def heats(self, *cmds):
        return [a["S"] for _n, c, a, _l in self.cmds if c in cmds and a.get("S")]


class HeightMap:
    """Top of the plastic so far, on a grid of 0.25 mm cells."""
    CELL = 0.25

    def __init__(self):
        self.top = {}

    def walk(self, m):
        """Cells and heights along a move, one sample per cell length."""
        n = max(1, int(math.ceil(m.xy / self.CELL)))
        for i in range(1, n + 1):
            f = i / n
            yield (int(math.floor((m.x0 + (m.x - m.x0) * f) / self.CELL)),
                   int(math.floor((m.y0 + (m.y - m.y0) * f) / self.CELL)),
                   m.z0 + (m.z - m.z0) * f)

    def deepest_hit(self, moves, printing_tol):
        """Runs all moves in order. Returns (depth, line) of the deepest place
        where the nozzle was below plastic already there: beyond
        `printing_tol` for a printing move, at all for a travel."""
        worst, where = 0.0, 0
        for m in moves:
            printing = m.e > 0 and m.xy > 0
            cells = list(self.walk(m)) if m.xy > 0 else []
            tol = printing_tol if printing else 0.02
            # The nozzle leaves from, and arrives on, plastic it just printed.
            for x, y, z in (cells if printing else cells[4:-4]):
                d = self.top.get((x, y), -1e9) - z
                if d > tol and d > worst:
                    worst, where = d, m.line
            if printing:
                for x, y, z in cells:
                    if z > self.top.get((x, y), -1e9):
                        self.top[(x, y)] = z
        return worst, where


# ---- STL ---------------------------------------------------------------------
class Stl:
    def __init__(self, data):
        self.tris = []
        n = struct.unpack("<I", data[80:84])[0] if len(data) >= 84 else -1
        if len(data) == 84 + 50 * n:
            for i in range(n):
                v = struct.unpack_from("<12f", data, 84 + 50 * i)
                self.tris.append((v[3:6], v[6:9], v[9:12]))
        else:
            v = [tuple(map(float, m)) for m in re.findall(
                r"vertex\s+(\S+)\s+(\S+)\s+(\S+)", data.decode("ascii", "replace"))]
            self.tris = [tuple(v[i:i + 3]) for i in range(0, len(v) - 2, 3)]
        pts = [p for t in self.tris for p in t]
        self.lo = [min(p[k] for p in pts) for k in range(3)] if pts else None
        self.hi = [max(p[k] for p in pts) for k in range(3)] if pts else None

    def open_edges(self):
        """Edges not shared by exactly two triangles running opposite ways."""
        count = {}
        for t in self.tris:
            k = [tuple(round(c, 4) for c in p) for p in t]
            if len(set(k)) < 3:
                continue
            for a, b in ((k[0], k[1]), (k[1], k[2]), (k[2], k[0])):
                count[(a, b)] = count.get((a, b), 0) + 1
        return sum(1 for (a, b), n in count.items() if n != count.get((b, a), 0) or n != 1)

    def volume(self):
        """Positive when the triangles face outwards."""
        return sum(a[0] * (b[1] * c[2] - b[2] * c[1])
                   - a[1] * (b[0] * c[2] - b[2] * c[0])
                   + a[2] * (b[0] * c[1] - b[1] * c[0]) for a, b, c in self.tris) / 6.0
