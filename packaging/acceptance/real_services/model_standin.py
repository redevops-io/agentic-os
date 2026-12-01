"""A stand-in for an image model: answers the OpenAI images API (`POST /v1/images/generations`) with a synthetic PNG. SIMULATED: no model runs. Stdlib only."""
import base64
import json
import struct
import zlib
from http.server import BaseHTTPRequestHandler, HTTPServer


def png(w: int, h: int, seed: int) -> bytes:
    rows = b"".join(b"\x00" + bytes(((x * 255 // max(w - 1, 1) + seed) % 256, (y * 255 // max(h - 1, 1)) % 256, 128) [i % 3] for x in range(w) for i in range(3)) for y in range(h))

    def chunk(t: bytes, d: bytes) -> bytes:
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


class H(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
        w, h = (int(x) for x in str(body.get("size", "256x256")).split("x"))
        out = json.dumps({"data": [{"b64_json": base64.b64encode(png(min(w, 512), min(h, 512), int(body.get("seed") or 0))).decode()}]}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


HTTPServer(("0.0.0.0", 8000), H).serve_forever()
