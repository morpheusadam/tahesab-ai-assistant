"""Tutor vision daemon: finds clickable things in a screenshot on the GPU.

Used when Windows UI Automation cannot see inside an app (old Delphi/VB forms
often expose nothing), so the tutor still gets exact element positions instead
of guessing coordinates from pixels. Approach from Microsoft OmniParser:
an icon/control detector (OmniParser v2 `icon_detect`, a YOLO model) plus OCR
(EasyOCR, Persian + English), merged so each element is either a text label or
an unlabeled interactive icon. Florence captions are skipped on purpose: Claude
already sees the screenshot, it only needs the boxes.

Licence note: the OmniParser icon_detect weights are AGPL-3.0 (YOLO). They are
NOT shipped with this repo: download them yourself (see README) and check what
AGPL-3.0 means for your use before you redistribute or offer this as a service.

Binds 127.0.0.1 only. Runs inside its own venv (default: vision-venv next to
this file; see TUTOR_VISION_PYTHON). Weights path: TUTOR_ICON_DETECT_WEIGHTS.
POST /parse  body = PNG/JPEG bytes -> {"elements": [...], "ms": n}
GET  /health -> "ok"
"""
import io
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import tutor_config

tutor_config.load_env()
HOST, PORT = "127.0.0.1", 8772
BASE = os.path.dirname(os.path.abspath(__file__))
WEIGHTS = tutor_config.path("TUTOR_ICON_DETECT_WEIGHTS", os.path.join(BASE, "weights", "icon_detect", "model.pt"))
IDLE_EXIT = 3 * 3600
MAX_ELEMENTS = 160

_last = time.time()
_lock = threading.Lock()
_yolo = None
_ocr = None


def _load():
    global _yolo, _ocr
    with _lock:
        if _yolo is None:
            from ultralytics import YOLO
            _yolo = YOLO(WEIGHTS)
        if _ocr is None:
            import easyocr
            import torch
            _ocr = easyocr.Reader(["fa", "en"], gpu=torch.cuda.is_available(), verbose=False)
    return _yolo, _ocr


def _iou_inside(a, b):
    """Share of box a that lies inside box b."""
    x0, y0 = max(a[0], b[0]), max(a[1], b[1])
    x1, y1 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0, x1 - x0) * max(0, y1 - y0)
    area = max(1e-6, (a[2] - a[0]) * (a[3] - a[1]))
    return inter / area


def parse(data: bytes) -> dict:
    from PIL import Image
    import numpy as np
    t0 = time.time()
    img = Image.open(io.BytesIO(data)).convert("RGB")
    w, h = img.size
    yolo, ocr = _load()

    texts = []
    for box, text, conf in ocr.readtext(np.array(img), paragraph=False):
        if conf < 0.25 or not text.strip():
            continue
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        texts.append({"bbox": [min(xs) / w, min(ys) / h, max(xs) / w, max(ys) / h],
                      "label": text.strip(), "type": "text"})

    icons = []
    res = yolo.predict(img, conf=0.05, iou=0.1, verbose=False, imgsz=1280)[0]
    for b in res.boxes.xyxy.tolist():
        icons.append({"bbox": [b[0] / w, b[1] / h, b[2] / w, b[3] / h], "label": "", "type": "icon"})

    elements = []
    for ic in icons:
        inside = [t for t in texts if _iou_inside(t["bbox"], ic["bbox"]) > 0.8]
        if inside:  # a control with a caption: label the control, drop the loose texts
            ic["label"] = " ".join(t["label"] for t in sorted(inside, key=lambda t: -t["bbox"][0]))
            for t in inside:
                t["used"] = True
        elements.append(ic)
    elements += [t for t in texts if not t.get("used")]

    # drop near-duplicates, keep reading order (top-to-bottom, right-to-left for RTL forms)
    kept = []
    for e in sorted(elements, key=lambda e: (round(e["bbox"][1], 2), -e["bbox"][0])):
        if any(_iou_inside(e["bbox"], k["bbox"]) > 0.9 and _iou_inside(k["bbox"], e["bbox"]) > 0.9 for k in kept):
            continue
        kept.append(e)
    out = []
    for i, e in enumerate(kept[:MAX_ELEMENTS], 1):
        out.append({"id": i, "label": e["label"][:60], "type": e["type"],
                    "bbox": [round(v, 4) for v in e["bbox"]],
                    "interactive": e["type"] == "icon" or len(e["label"]) <= 30})
    return {"elements": out, "ms": int((time.time() - t0) * 1000), "size": [w, h]}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body: bytes, ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._send(200, b"ok", "text/plain")

    def do_POST(self):
        global _last
        _last = time.time()
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            result = parse(body) if self.path == "/parse" else {"error": "unknown path"}
            self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
        except Exception as e:
            self._send(500, json.dumps({"error": str(e)}).encode("utf-8"))
        _last = time.time()


def _idle_watch(server):
    while True:
        time.sleep(60)
        if time.time() - _last > IDLE_EXIT:
            server.shutdown()
            return


def main():
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    threading.Thread(target=_idle_watch, args=(server,), daemon=True).start()
    threading.Thread(target=_load, daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    main()
