#!/usr/bin/env python3
"""
Records the README GIFs from the demo mode (demo.py), with headless Google Chrome.

    .venv/bin/python docs/demo/record.py            # all GIFs -> docs/img/
    .venv/bin/python docs/demo/record.py upgrade    # one of: upgrade, terminal, tui

Needs: google-chrome, Pillow (pip install pillow). Nothing here touches the network or real boards.
"""

import base64
import io
import json
import os
import pty
import re
import select
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OUT = os.path.join(ROOT, "docs", "img")
_VENV = os.path.join(ROOT, ".venv", "bin", "python")
PY = os.environ.get("MODAFLEET_PY") or (_VENV if os.path.exists(_VENV) else sys.executable)


# --------------------------------------------------------------------------- chrome over the DevTools pipe
class Chrome:
    def __init__(self, w, h):
        self.prof = tempfile.mkdtemp(prefix="modafleet-rec-")
        r1, w1 = os.pipe()
        r2, w2 = os.pipe()

        def pre():                      # chrome reads commands on fd 3 and answers on fd 4
            a, b = os.dup(r1), os.dup(w2)
            os.dup2(a, 3)
            os.dup2(b, 4)
        self.proc = subprocess.Popen(
            ["google-chrome", "--headless=new", "--disable-gpu", "--hide-scrollbars", "--no-first-run",
             "--force-device-scale-factor=1", f"--user-data-dir={self.prof}", f"--window-size={w},{h}",
             "--remote-debugging-pipe", "about:blank"],
            preexec_fn=pre, close_fds=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        os.close(r1)
        os.close(w2)
        self.w, self.r, self.n, self.buf, self.lock = w1, r2, 0, b"", threading.Lock()
        tid = self.call("Target.createTarget", url="about:blank")["targetId"]
        self.s = self.call("Target.attachToTarget", targetId=tid, flatten=True)["sessionId"]
        self.call("Runtime.enable", sid=True)
        self.call("Emulation.setDeviceMetricsOverride", sid=True, width=w, height=h, deviceScaleFactor=1, mobile=False)

    def call(self, method, sid=False, **params):
        with self.lock:
            self.n += 1
            msg = {"id": self.n, "method": method, "params": params}
            if sid:
                msg["sessionId"] = self.s
            os.write(self.w, json.dumps(msg).encode() + b"\0")
            while True:
                while b"\0" not in self.buf:
                    self.buf += os.read(self.r, 1 << 20)
                raw, self.buf = self.buf.split(b"\0", 1)
                x = json.loads(raw)
                if x.get("method") == "Runtime.exceptionThrown":
                    print("  page error:", x["params"]["exceptionDetails"].get("exception", {}).get("description", "?")[:200])
                if x.get("id") == self.n:
                    if "error" in x:
                        raise RuntimeError(x["error"])
                    return x.get("result", {})

    def js(self, expr):
        r = self.call("Runtime.evaluate", sid=True, expression=expr, returnByValue=True, awaitPromise=True, userGesture=True)
        return r.get("result", {}).get("value")

    def go(self, url):
        self.call("Page.navigate", sid=True, url=url)
        for _ in range(50):                            # wait until the new page answers
            time.sleep(0.1)
            try:
                if self.js("document.readyState") == "complete":
                    return
            except RuntimeError:
                pass

    def shot(self):
        data = self.call("Page.captureScreenshot", sid=True, format="jpeg", quality=92)["data"]
        return Image.open(io.BytesIO(base64.b64decode(data))).convert("RGB")

    def key(self, key, code, vk, mods=0, text=None):
        a = dict(key=key, code=code, windowsVirtualKeyCode=vk, modifiers=mods)
        self.call("Input.dispatchKeyEvent", sid=True, type="keyDown", **a, **({"text": text} if text else {}))
        self.call("Input.dispatchKeyEvent", sid=True, type="keyUp", **a)

    def type(self, text, cps=14):
        for ch in text:
            if ch == "\n":
                self.key("Enter", "Enter", 13, text="\r")
            else:
                self.call("Input.dispatchKeyEvent", sid=True, type="char", text=ch)
            yield 1 / cps

    def click(self, selector):
        r = self.js(f"(()=>{{const e=document.querySelector({json.dumps(selector)});if(!e)return null;"
                    f"const b=e.getBoundingClientRect();return [b.x+b.width/2,b.y+b.height/2]}})()")
        if not r:
            raise RuntimeError("not found: " + selector)
        for t in ("mouseMoved", "mousePressed", "mouseReleased"):
            self.call("Input.dispatchMouseEvent", sid=True, type=t, x=r[0], y=r[1], button="left", clickCount=1)

    def close(self):
        self.proc.kill()


# --------------------------------------------------------------------------- frames -> gif
class Film:
    """Grabs frames at a steady rate while the scene runs; writes a sped-up GIF."""

    def __init__(self, chrome, fps=6):
        self.c, self.fps, self.frames, self.t0 = chrome, fps, [], None

    def grab(self):
        now = time.time()
        if self.t0 is None:
            self.t0 = now
        if not self.frames or now - self.frames[-1][0] >= 1 / self.fps:
            self.frames.append((now, self.c.shot()))

    def wait(self, seconds):
        end = time.time() + seconds
        while time.time() < end:
            self.grab()
            time.sleep(0.01)

    def save(self, path, speed=1.0, width=None, hold_end=2.5):
        imgs = []
        for i, (t, im) in enumerate(self.frames):
            nxt = self.frames[i + 1][0] if i + 1 < len(self.frames) else t + hold_end * speed
            if width and im.width != width:
                im = im.resize((width, round(im.height * width / im.width)), Image.LANCZOS)
            imgs.append((im, max(20, int((nxt - t) / speed * 1000))))
        # merge identical neighbours, then quantize every frame to one shared palette (smaller, no flicker)
        merged = []
        for im, d in imgs:
            if merged and im.tobytes() == merged[-1][0].tobytes():
                merged[-1][1] += d
            else:
                merged.append([im, d])
        pal = merged[len(merged) // 2][0].quantize(colors=255, method=Image.Quantize.MEDIANCUT)
        q = [im.quantize(palette=pal, dither=Image.Dither.NONE) for im, _ in merged]
        q[0].save(path, save_all=True, append_images=q[1:], duration=[d for _, d in merged], loop=0,
                  optimize=True, disposal=1)
        print(f"  {os.path.relpath(path, ROOT)}: {len(q)} frames, {os.path.getsize(path) / 1e6:.1f} MB")


# --------------------------------------------------------------------------- the demo server
def start_demo(port, mode="web", unplug=14, size=None):
    info = tempfile.mktemp(prefix="modafleet-demo-", suffix=".json")
    env = dict(os.environ, MODAFLEET_DEMO_START=info, MODAFLEET_DEMO_UNPLUG=str(unplug))
    args = [PY, os.path.join(ROOT, "demo.py"), "--mode", mode, "--web-port", str(port), "--web-host", "127.0.0.1"]
    if mode == "cli":
        pid, fd = pty.fork()
        if pid == 0:
            os.environ.clear()
            os.environ.update(env, TERM="xterm-256color", LANG="C.UTF-8")
            os.execv(args[0], args)
        import fcntl, struct, termios
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", size[1], size[0], 0, 0))
        proc = (pid, fd)
    else:
        proc = subprocess.Popen(args, env=env, stdout=open(info + ".log", "w"), stderr=subprocess.STDOUT,
                                start_new_session=True)
    DEMOS.append(proc)
    while not os.path.exists(info) or not os.path.getsize(info):
        time.sleep(0.05)
    with open(info) as f:
        state = json.load(f)["state"]
    while not os.path.exists(os.path.join(state, "start.json")):
        time.sleep(0.05)
    with open(os.path.join(state, "start.json")) as f:
        return proc, json.load(f)


DEMOS = []


def stop(proc):
    """Stop the demo and its simulated child processes (they share its process group)."""
    pid = proc[0] if isinstance(proc, tuple) else proc.pid
    for sig in (signal.SIGINT, signal.SIGKILL):
        try:
            os.killpg(pid, sig)
        except OSError:
            pass
        time.sleep(1.5)


def api(port):
    return json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=3))


# --------------------------------------------------------------------------- scene 1: plug in -> upgrade
def scene_upgrade():
    print("upgrade: plug in boards and watch them upgrade")
    port = 8391
    proc, start = start_demo(port)
    while True:
        try:
            api(port)
            break
        except OSError:
            time.sleep(0.1)
    c = Chrome(1440, 900)
    c.go("file://" + os.path.join(ROOT, "docs", "demo", "stage.html"))
    time.sleep(1)
    url = f"http://127.0.0.1:{port}/#overview"
    c.js(f"setup({json.dumps({'url': url, 't0': start['t0'], 'schedule': start['schedule'], 'unplug': start['unplug']})})")
    film = Film(c, fps=5)
    tabs = [(0, "overview"), (44, "boardsPage"), (58, "processes"), (68, "overview")]
    end = start["t0"] + 122
    last_poll = 0
    while time.time() < end:
        t = time.time() - start["t0"]
        while tabs and t >= tabs[0][0]:
            # a fresh load per tab: the dashboard starts at the top of the page
            c.js(f"document.getElementById('frame').src = {json.dumps(url.split('#')[0] + '?t=' + str(round(t)) + '#' + tabs.pop(0)[1])}")
        if time.time() - last_poll > 0.5:
            last_poll = time.time()
            try:
                c.js(f"update({json.dumps(api(port))})")
            except OSError:
                pass
        film.grab()
        time.sleep(0.01)
    stop(proc)
    c.close()
    film.save(os.path.join(OUT, "upgrade.gif"), speed=3.0, width=1200)


# --------------------------------------------------------------------------- scene 2: SSH terminal
def scene_terminal():
    print("terminal: connect to an upgraded card, fullscreen")
    port = 8392
    proc, start = start_demo(port, unplug=3600)
    c = Chrome(1440, 860)
    while True:                                      # .23 (already on 3.0.1) can be connected to from ~22 s
        try:
            if api(port)["connectable"]:
                break
        except OSError:
            pass
        time.sleep(0.3)
    c.go(f"http://127.0.0.1:{port}/#connect")
    film = Film(c, fps=7)
    film.wait(2.0)
    c.js("window.scrollTo(0,0)")
    film.wait(1.0)
    c.click("#cards button")
    film.wait(2.5)
    for dt in c.type("cat /etc/buildinfo\n"):
        film.wait(dt)
    film.wait(1.5)
    for dt in c.type("uname -a\n"):
        film.wait(dt)
    film.wait(1.2)
    c.click(".pane:not(.off) .fs")
    film.wait(1.8)
    for dt in c.type("for i in 1 2 3; do echo \"Modalix ready $i\"; sleep 0.4; done\n"):
        film.wait(dt)
    film.wait(2.5)
    c.js("document.exitFullscreen()")
    film.wait(1.2)
    # the flash processes, side by side
    c.js("[...document.querySelectorAll('#tabs .tab')].find(t => t.textContent.includes('Flash')).click()")
    film.wait(5)
    stop(proc)
    c.close()
    film.save(os.path.join(OUT, "terminal.gif"), speed=1.0, width=1200)


# --------------------------------------------------------------------------- scene 3: terminal dashboard
def scene_tui():
    print("tui: the terminal dashboard")
    cols, rows = 150, 40
    proc, start = start_demo(8393, mode="cli", unplug=3600, size=(cols, rows))
    pid, fd = proc
    chunks = []                                      # (t, bytes)

    def reader():
        while True:
            try:
                r, _, _ = select.select([fd], [], [], 0.2)
                if r:
                    chunks.append((time.time(), os.read(fd, 65536)))
            except OSError:
                return
    threading.Thread(target=reader, daemon=True).start()
    keys = [(4, b" "), (37, b"\r"), (45, b"\x1b"), (48, b"4"), (52, b"5"), (56, b"1")]
    t_end = start["t0"] + 80
    while time.time() < t_end:
        t = time.time() - start["t0"]
        while keys and t >= keys[0][0]:
            os.write(fd, keys.pop(0)[1])
        time.sleep(0.05)
    stop(proc)
    # play the bytes back in xterm.js and film it
    c = Chrome(1400, 860)
    vendor = os.path.join(ROOT, "web", "vendor")
    page = os.path.join(tempfile.mkdtemp(), "tui.html")
    with open(page, "w") as f:
        f.write(f"""<!DOCTYPE html><html><head><link rel="stylesheet" href="file://{vendor}/xterm.css">
<script src="file://{vendor}/xterm.js"></script><style>html,body{{margin:0;background:#05070a}}
#t{{padding:18px 20px}}</style></head><body><div id="t"></div><script>
const term = new Terminal({{cols:{cols}, rows:{rows}, fontSize:13, fontFamily:'"DejaVu Sans Mono",monospace', customGlyphs:false,
  theme:{{background:"#05070a", foreground:"#dfe7ef"}}, allowProposedApi:true}});
term.open(document.getElementById("t"));
window.feed = (b64) => new Promise(r => term.write(Uint8Array.from(atob(b64), c => c.charCodeAt(0)), r));
</script></body></html>""")
    c.go("file://" + page)
    time.sleep(1.5)
    w, h = c.js("(()=>{const r=document.querySelector('.xterm-screen').getBoundingClientRect();return [Math.ceil(r.width)+40,Math.ceil(r.height)+36]})()")
    c.call("Emulation.setDeviceMetricsOverride", sid=True, width=w, height=h, deviceScaleFactor=1, mobile=False)
    film = Film(c, fps=1000)
    t0 = chunks[0][0]
    step, t, i = 0.25, t0, 0
    while i < len(chunks):
        batch = b""
        while i < len(chunks) and chunks[i][0] <= t:
            batch += chunks[i][1]
            i += 1
        if batch:
            # xterm.js' DOM renderer collapses underlined spaces in headless Chrome: drop underline (SGR 4)
            batch = re.sub(rb"\x1b\[([0-9;]*)m", lambda m: b"\x1b[" + b";".join(
                x for x in m.group(1).split(b";") if x != b"4") + b"m", batch)
            c.js(f"feed({json.dumps(base64.b64encode(batch).decode())})")
        film.frames.append((t, c.shot()))
        t += step
    c.close()
    film.save(os.path.join(OUT, "tui.gif"), speed=2.0, width=1200)


if __name__ == "__main__":
    os.makedirs(OUT, exist_ok=True)
    which = sys.argv[1:] or ["upgrade", "terminal", "tui"]
    try:
        for name in which:
            {"upgrade": scene_upgrade, "terminal": scene_terminal, "tui": scene_tui}[name]()
    finally:
        for p in DEMOS:
            stop(p)
