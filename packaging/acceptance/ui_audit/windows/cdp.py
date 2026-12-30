#!/usr/bin/env python3
"""Read and drive the app's pages in the user's real Chromium browser (Edge, opened by edge_cdp.ps1) over the DevTools protocol. Standard library only.

    cdp.py --out DIR [--port 9222] [--match REGEX] COMMAND ...

    tabs                       the open tabs (addresses with one-time codes redacted) -> stdout
    close-tabs                 close every tab of the app (--match), e.g. after the app quit, so a new "Start & open" is not confused with it
    wait-tab [--timeout S]     wait for the app's tab (--match, default the app's loopback page http://127.0.0.1:<port>/)
    shot NAME [--full]         the tab as rendered -> DIR/shots/NAME-page.png, its address and visible text -> DIR/shots/NAME.txt
    text                       the tab's visible text -> stdout
    click TEXT [--nth N]       a trusted mouse click at the centre of the Nth visible button, link, tab or menu item whose text or label is TEXT
    fill LABEL (--value V | --value-file F)   focus the input labelled LABEL, select its content and type (a key: --value-file, never logged)
    press KEY                  a trusted key press on the focused element: Enter, Escape, Tab, Backspace, ArrowDown, ArrowUp (a box with no
                               button, such as the Sidekick box, is submitted with Enter)
    wait-text TEXT [--timeout S]
    sweep PREFIX               every sidebar section and every tab in it: shot each, list alerts -> DIR/shots/PREFIX-sweep.json
    eval JS                    Runtime.evaluate, the value printed

Clicks and typing are Input.dispatchMouseEvent / Input.insertText: the page receives them as a user's input. Addresses and text written anywhere have
one-time launch codes (#lc=, #tx=) redacted. The connection is to 127.0.0.1 only and sends no Origin header.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import socket
import struct
import sys
import time
import urllib.request

REDACT = re.compile(r"#(lc|tx)=[A-Za-z0-9_-]+")
APP_TAB = r"^http://127\.0\.0\.1:\d+/"


def redact(s: str) -> str:
    return REDACT.sub(r"#\1=<redacted>", str(s))


class WebSocket:
    """A minimal RFC 6455 client: text frames out (masked), text/binary frames in, ping answered, fragments joined."""

    def __init__(self, url: str, timeout: float = 30):
        m = re.match(r"^ws://([^/:]+):(\d+)(/.*)$", url)
        if not m or m.group(1) not in ("127.0.0.1", "localhost"):
            raise ValueError(f"only a loopback DevTools address: {url}")
        self.sock = socket.create_connection((m.group(1), int(m.group(2))), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET {m.group(3)} HTTP/1.1\r\nHost: {m.group(1)}:{m.group(2)}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                           f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("the DevTools socket closed during the handshake")
            head += chunk
        status, _, self.buf = head.partition(b"\r\n\r\n")
        first = status.split(b"\r\n")[0]
        if b" 101 " not in first:
            raise ConnectionError("DevTools refused the socket: " + first.decode(errors="replace"))

    def _read(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.sock.recv(1 << 20)
            if not chunk:
                raise ConnectionError("the DevTools socket closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send(self, text: str, opcode: int = 1):
        data = text.encode() if isinstance(text, str) else text
        head = bytes([0x80 | opcode])
        n = len(data)
        head += bytes([0x80 | n]) if n < 126 else (bytes([0x80 | 126]) + struct.pack(">H", n) if n < 65536 else bytes([0x80 | 127]) + struct.pack(">Q", n))
        mask = os.urandom(4)
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def recv(self) -> str:
        message = b""
        while True:
            b0, b1 = self._read(2)
            opcode, n = b0 & 0x0F, b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            mask = self._read(4) if b1 & 0x80 else None
            data = self._read(n)
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if opcode == 9:
                self.send(data, 10)
                continue
            if opcode == 8:
                raise ConnectionError("the DevTools socket was closed by the browser")
            message += data
            if b0 & 0x80:
                return message.decode("utf-8", errors="replace")


class Tab:
    def __init__(self, ws_url: str):
        self.ws, self.n = WebSocket(ws_url), 0

    def call(self, method: str, **params):
        self.n += 1
        self.ws.send(json.dumps({"id": self.n, "method": method, "params": params}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == self.n:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result") or {}

    def eval(self, js: str):
        r = self.call("Runtime.evaluate", expression=js, returnByValue=True, awaitPromise=True)
        if r.get("exceptionDetails"):
            raise RuntimeError(f"page script failed: {r['exceptionDetails'].get('text')}")
        return (r.get("result") or {}).get("value")


FIND = r"""(function(text, nth){
  const want = text.trim().toLowerCase();
  const sel = 'button, a, [role=button], [role=tab], [role=menuitem], [role=link], summary, label';
  const seen = [...document.querySelectorAll(sel)].filter(e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; });
  const name = e => ((e.innerText || '') + '').trim().toLowerCase() || (e.getAttribute('aria-label') || '').trim().toLowerCase();
  let hits = seen.filter(e => name(e) === want);
  if (!hits.length) hits = seen.filter(e => name(e).includes(want));
  const e = hits[nth]; if (!e) return {found: hits.length};
  e.scrollIntoView({block: 'center'});
  const r = e.getBoundingClientRect();
  return {x: r.left + r.width / 2, y: r.top + r.height / 2, name: name(e).slice(0, 80), found: hits.length};
})"""

FOCUS = r"""(function(label){
  const want = label.trim().toLowerCase();
  let el = null;
  for (const l of document.querySelectorAll('label')) {
    if ((l.innerText || '').trim().toLowerCase().includes(want)) { el = l.control || l.querySelector('input,textarea,select'); if (el) break; }
  }
  if (!el) el = [...document.querySelectorAll('input,textarea')].find(e => ((e.getAttribute('aria-label') || e.placeholder || '') + '').toLowerCase().includes(want));
  if (!el) return false;
  el.scrollIntoView({block: 'center'}); el.focus(); el.select && el.select(); return true;
})"""


def tabs(port: int) -> list:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=10) as r:
        return [t for t in json.loads(r.read()) if t.get("type") == "page"]


def app_tab(port: int, match: str, timeout: float = 0) -> Tab:
    end = time.time() + timeout
    while True:
        found = [t for t in tabs(port) if re.match(match, t.get("url", "")) and f":{port}" not in t.get("url", "")]
        if found:
            return Tab(found[0]["webSocketDebuggerUrl"])
        if time.time() >= end:
            raise SystemExit(f"no tab matching {match}; open tabs: {[redact(t.get('url')) for t in tabs(port)]}")
        time.sleep(1)


def shot(tab: Tab, out: str, name: str, full: bool = False) -> str:
    d = os.path.join(out, "shots")
    os.makedirs(d, exist_ok=True)
    params = {"format": "png"}
    if full:
        size = tab.call("Page.getLayoutMetrics").get("cssContentSize") or {}
        params.update(captureBeyondViewport=True, clip={"x": 0, "y": 0, "width": size.get("width", 1280), "height": min(size.get("height", 800), 16000), "scale": 1})
    data = tab.call("Page.captureScreenshot", **params)["data"]
    with open(os.path.join(d, f"{name}-page.png"), "wb") as f:
        f.write(base64.b64decode(data))
    with open(os.path.join(d, f"{name}.txt"), "w", encoding="utf-8") as f:
        f.write(redact(tab.eval("location.href")) + "\n\n" + redact(tab.eval("document.body ? document.body.innerText : ''")))
    return name


def click(tab: Tab, text: str, nth: int = 0) -> dict:
    r = tab.eval(f"{FIND}({json.dumps(text)}, {nth})")
    if not r or "x" not in r:
        raise SystemExit(f"no visible control named {text!r} (#{nth}); {r and r.get('found')} found")
    time.sleep(0.3)
    for kind in ("mouseMoved", "mousePressed", "mouseReleased"):
        tab.call("Input.dispatchMouseEvent", type=kind, x=r["x"], y=r["y"], button="left", clickCount=1)
    return r


def fill(tab: Tab, label: str, value: str) -> None:
    if not tab.eval(f"{FOCUS}({json.dumps(label)})"):
        raise SystemExit(f"no input labelled {label!r}")
    tab.call("Input.dispatchKeyEvent", type="keyDown", key="Delete", code="Delete", windowsVirtualKeyCode=46)
    tab.call("Input.dispatchKeyEvent", type="keyUp", key="Delete", code="Delete", windowsVirtualKeyCode=46)
    tab.call("Input.insertText", text=value)


KEYS = {"Enter": ("Enter", 13, "\r"), "Escape": ("Escape", 27, ""), "Tab": ("Tab", 9, ""), "Backspace": ("Backspace", 8, ""),
        "ArrowDown": ("ArrowDown", 40, ""), "ArrowUp": ("ArrowUp", 38, "")}


def press(tab: Tab, key: str) -> None:
    if key not in KEYS:
        raise SystemExit(f"press: one of {', '.join(KEYS)}")
    code, vk, text = KEYS[key]
    down = {"type": "keyDown", "key": key, "code": code, "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk}
    if text:
        down["text"] = text
    tab.call("Input.dispatchKeyEvent", **down)
    tab.call("Input.dispatchKeyEvent", type="keyUp", key=key, code=code, windowsVirtualKeyCode=vk, nativeVirtualKeyCode=vk)


def sweep(tab: Tab, out: str, prefix: str) -> list:
    side = "[...document.querySelectorAll('nav button, aside button, nav a')].filter(b => (b.innerText||'').trim() && b.getBoundingClientRect().width > 0)"
    names = tab.eval(f"{side}.map(b => b.innerText.trim().split('\\n').pop())") or []
    found = []
    for i, n in enumerate(names):
        try:
            click(tab, n)
        except SystemExit as e:
            found.append({"view": n, "error": str(e)})
            continue
        time.sleep(3)
        name = f"{prefix}-{i:02d}-{re.sub(r'[^a-z0-9]+', '-', n.lower()).strip('-')}"
        shot(tab, out, name, full=True)
        alerts = tab.eval("[...document.querySelectorAll('[role=alert], .error')].map(e => e.innerText.trim()).filter(Boolean).slice(0, 5)") or []
        found.append({"view": n, "shot": name, "alerts": [redact(a) for a in alerts], "loading": "Loading" in (tab.eval("document.body.innerText") or "")})
        tab_names = tab.eval("[...document.querySelectorAll('main [role=tab], main [role=tablist] button')].filter(t => t.getBoundingClientRect().width > 0)"
                             ".map(t => t.innerText.trim()).filter(Boolean)") or []
        for j, tn in enumerate(tab_names):
            try:
                click(tab, tn)
                time.sleep(2.5)
                tname = f"{name}-{j:02d}-{re.sub(r'[^a-z0-9]+', '-', tn.lower()).strip('-')[:30]}"
                shot(tab, out, tname, full=True)
                found.append({"view": n, "tab": tn, "shot": tname})
            except (SystemExit, RuntimeError) as e:
                found.append({"view": n, "tab": tn, "error": str(e)[:200]})
    os.makedirs(os.path.join(out, "shots"), exist_ok=True)
    with open(os.path.join(out, "shots", f"{prefix}-sweep.json"), "w", encoding="utf-8") as f:
        json.dump(found, f, indent=1)
    return found


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", default=".")
    ap.add_argument("--port", type=int, default=9222)
    ap.add_argument("--match", default=APP_TAB)
    ap.add_argument("command")
    ap.add_argument("args", nargs="*")
    ap.add_argument("--timeout", type=float, default=60)
    ap.add_argument("--nth", type=int, default=0)
    ap.add_argument("--full", action="store_true")
    ap.add_argument("--value")
    ap.add_argument("--value-file")
    a = ap.parse_args(argv)
    # page text and tool descriptions are Unicode; a Windows console or pipe is cp1252 by default (and -I ignores PYTHONIOENCODING)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    if a.command == "tabs":
        for t in tabs(a.port):
            print(redact(t.get("url")), "|", redact(t.get("title")))
        return 0
    if a.command == "close-tabs":
        gone = [t for t in tabs(a.port) if re.match(a.match, t.get("url", "")) and f":{a.port}" not in t.get("url", "")]
        for t in gone:
            with urllib.request.urlopen(f"http://127.0.0.1:{a.port}/json/close/{t['id']}", timeout=10) as r:
                r.read()
        print(f"closed {len(gone)} tab(s) of the app")
        return 0
    tab = app_tab(a.port, a.match, a.timeout if a.command == "wait-tab" else 5)
    if a.command == "wait-tab":
        print("app tab:", redact(tab.eval("location.href")))
    elif a.command == "shot":
        print(shot(tab, a.out, a.args[0], a.full))
    elif a.command == "text":
        print(redact(tab.eval("document.body.innerText")))
    elif a.command == "click":
        print(json.dumps(click(tab, " ".join(a.args), a.nth)))
    elif a.command == "fill":
        value = open(a.value_file, encoding="utf-8").read().strip() if a.value_file else a.value
        if value is None:
            raise SystemExit("fill needs --value or --value-file")
        fill(tab, " ".join(a.args), value)
        print("filled", " ".join(a.args), "(value not shown)" if a.value_file else "")
    elif a.command == "press":
        press(tab, a.args[0] if a.args else "")
        print("pressed", a.args[0] if a.args else "")
    elif a.command == "wait-text":
        want, end = " ".join(a.args), time.time() + a.timeout
        while time.time() < end:
            if want in (tab.eval("document.body.innerText") or ""):
                print("found:", want)
                return 0
            time.sleep(1)
        print("not found:", want)
        return 1
    elif a.command == "sweep":
        print(json.dumps(sweep(tab, a.out, a.args[0] if a.args else "S"), indent=1))
    elif a.command == "eval":
        print(json.dumps(tab.eval(" ".join(a.args)))[:8000])
    else:
        ap.error(f"unknown command {a.command}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
