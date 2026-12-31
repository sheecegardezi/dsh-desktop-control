#!/usr/bin/env python3
"""
dsh-desktop-control backend — persistent JSON-lines server.

Owns:
  * xhelper subprocess (X11/XTEST input + XGetImage capture)
  * RapidOCR engine on CUDA (lazy init, CPU fallback)
  * human-like pointer motion (minimum-jerk trajectory + overshoot + jitter)
  * screenshot store with coordinate mapping, OCR element registry, frame diff

Protocol: one JSON request per line on stdin -> one JSON response per line on
stdout. {"id": ..., "cmd": "...", ...} -> {"id": ..., "ok": true, ...} or
{"id": ..., "ok": false, "error": "..."}. Logs go to stderr only.
"""
import base64
import io
import json
import math
import os
import random
import re
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent
PLUGIN_DIR = BACKEND_DIR.parent
VENV_DIR = PLUGIN_DIR / ".venv"

# ctypes-preload pip-installed NVIDIA libs (cudnn/cublas/...) with RTLD_GLOBAL
# so onnxruntime-gpu resolves them; LD_LIBRARY_PATH alone is read too late by
# the dynamic loader for an already-running process.
import ctypes  # noqa: E402
import glob as _glob  # noqa: E402

_nv_patterns = ["libcudart.so*", "libcublasLt.so*", "libcublas.so*", "libcufft.so*",
                "libcurand.so*", "libnvJitLink.so*", "libcudnn*.so*"]
_nv_dirs = sorted(_glob.glob(str(VENV_DIR / "lib" / "python*" / "site-packages" / "nvidia" / "*" / "lib")))
for _pat in _nv_patterns:
    for _d in _nv_dirs:
        for _lib in sorted(_glob.glob(os.path.join(_d, _pat))):
            try:
                ctypes.CDLL(_lib, mode=ctypes.RTLD_GLOBAL)
            except OSError:
                pass
os.environ.setdefault("DISPLAY", ":1")
os.environ.setdefault("ORT_LOG_LEVEL", "3")

import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402

DATA_DIR = Path(os.environ.get("DSH_DESKTOP_DATA", str(Path.home() / ".dsh" / "desktop-control")))
SHOTS_DIR = DATA_DIR / "shots"
SHOTS_DIR.mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------------------
# xhelper bridge


class XHelper:
    def __init__(self):
        self.proc = subprocess.Popen(
            [str(BACKEND_DIR / "xhelper")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, bufsize=1, env={**os.environ},
        )
        self.lock = threading.Lock()
        r = self.cmd("PING")
        if not r.startswith("OK"):
            raise RuntimeError(f"xhelper failed to start: {r}")

    def cmd(self, line):
        with self.lock:
            self.proc.stdin.write(line + "\n")
            self.proc.stdin.flush()
            out = self.proc.stdout.readline().strip()
            return out

    def multi(self, line):
        """Command that returns OK <n>, n data lines, END."""
        with self.lock:
            self.proc.stdin.write(line + "\n")
            self.proc.stdin.flush()
            head = self.proc.stdout.readline().strip()
            if not head.startswith("OK"):
                raise RuntimeError(head)
            rows = []
            while True:
                row = self.proc.stdout.readline().strip()
                if row == "END":
                    break
                rows.append(row)
            return rows

    def close(self):
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=2)
        except Exception:
            self.proc.kill()


X = None  # initialized in main


def xcheck(line):
    r = X.cmd(line)
    if not r.startswith("OK"):
        raise RuntimeError(f"xhelper: {r}")
    return r


def pointer_pos():
    r = xcheck("POS")
    _, xs, ys = r.split()
    return int(xs), int(ys)


def monitors():
    rows = X.multi("MONITORS")
    out = []
    for i, row in enumerate(rows):
        parts = row.split()
        # M name x y w h primary
        out.append({
            "index": i, "name": parts[1],
            "x": int(parts[2]), "y": int(parts[3]),
            "width": int(parts[4]), "height": int(parts[5]),
            "primary": parts[6] == "1",
        })
    return out


def windows():
    rows = X.multi("WINDOWS")
    out = []
    for row in rows:
        parts = row.split(None, 6)
        # W id x y w h name
        out.append({
            "id": parts[1], "x": int(parts[2]), "y": int(parts[3]),
            "width": int(parts[4]), "height": int(parts[5]),
            "title": parts[6] if len(parts) > 6 else "",
        })
    return out


def grab_region(x, y, w, h):
    """Return PIL RGB image of an absolute screen region."""
    tmp = SHOTS_DIR / f"_grab_{uuid.uuid4().hex[:8]}.ppm"
    try:
        xcheck(f"GRAB {x} {y} {w} {h} {tmp}")
        img = Image.open(tmp)
        img.load()
        return img.convert("RGB")
    finally:
        tmp.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Human-like motion

def _min_jerk(t):
    return t * t * t * (10 + t * (-15 + 6 * t))


def human_move(tx, ty, duration=None, rng=None):
    """Move pointer to (tx,ty) along a curved minimum-jerk path with slight
    overshoot for long moves, sub-pixel jitter, and variable event timing."""
    rng = rng or random
    sx, sy = pointer_pos()
    dist = math.hypot(tx - sx, ty - sy)
    if dist < 1:
        return {"from": [sx, sy], "to": [tx, ty], "duration_ms": 0, "steps": 0}
    if duration is None:
        # Fitts-ish: ~120ms base + distance scaling, capped; jitter ±15%
        duration = min(1.4, 0.12 + dist / 2600.0) * rng.uniform(0.85, 1.15)
    steps = max(8, min(90, int(duration * 90)))
    # control point for a gentle arc perpendicular to the straight line
    mx, my = (sx + tx) / 2, (sy + ty) / 2
    nx, ny = -(ty - sy) / dist, (tx - sx) / dist
    bend = rng.uniform(-0.12, 0.12) * min(dist * 0.25, 120)
    cx, cy = mx + nx * bend, my + ny * bend
    overshoot = dist > 350 and rng.random() < 0.6
    ox = oy = 0.0
    if overshoot:
        mag = rng.uniform(4, 14)
        ox, oy = (tx - sx) / dist * mag, (ty - sy) / dist * mag
    t0 = time.perf_counter()
    last = None
    for i in range(1, steps + 1):
        t = i / steps
        e = _min_jerk(t)
        # quadratic bezier through control point
        u = 1 - e
        px = u * u * sx + 2 * u * e * cx + e * e * (tx + ox)
        py = u * u * sy + 2 * u * e * cy + e * e * (ty + oy)
        if 0.15 < t < 0.9:
            px += rng.uniform(-0.7, 0.7)
            py += rng.uniform(-0.7, 0.7)
        ix, iy = int(round(px)), int(round(py))
        if (ix, iy) != last:
            X.cmd(f"MOVE {ix} {iy}")
            last = (ix, iy)
        target_t = t0 + duration * t
        now = time.perf_counter()
        if target_t > now:
            time.sleep(target_t - now)
    if overshoot:
        # corrective sub-move back onto the target
        time.sleep(rng.uniform(0.03, 0.09))
        X.cmd(f"MOVE {int(tx)} {int(ty)}")
    else:
        X.cmd(f"MOVE {int(tx)} {int(ty)}")
    return {"from": [sx, sy], "to": [int(tx), int(ty)],
            "duration_ms": int((time.perf_counter() - t0) * 1000), "steps": steps}


BUTTONS = {"left": 1, "middle": 2, "right": 3, "back": 8, "forward": 9}


def click_at(x, y, button="left", clicks=1, hold_ms=None, move=True, rng=None):
    rng = rng or random
    info = {}
    if move:
        info["move"] = human_move(x, y, rng=rng)
    b = BUTTONS[button]
    time.sleep(rng.uniform(0.04, 0.12))
    for i in range(clicks):
        if hold_ms is not None:
            hold = hold_ms / 1000.0
        else:
            hold = rng.uniform(0.05, 0.13)
        xcheck(f"BTN {b} 1")
        time.sleep(hold)
        xcheck(f"BTN {b} 0")
        if i + 1 < clicks:
            time.sleep(rng.uniform(0.08, 0.16))
    info["button"] = button
    info["clicks"] = clicks
    info["pos"] = list(pointer_pos())
    return info


# ---------------------------------------------------------------------------
# Keysyms

_KEY_ALIASES = {
    "enter": 0xFF0D, "return": 0xFF0D, "tab": 0xFF09, "escape": 0xFF1B, "esc": 0xFF1B,
    "backspace": 0xFF08, "delete": 0xFFFF, "del": 0xFFFF, "insert": 0xFF63,
    "home": 0xFF50, "end": 0xFF57, "pageup": 0xFF55, "pagedown": 0xFF56,
    "up": 0xFF52, "down": 0xFF54, "left": 0xFF51, "right": 0xFF53,
    "shift": 0xFFE1, "shift_l": 0xFFE1, "shift_r": 0xFFE2,
    "ctrl": 0xFFE3, "control": 0xFFE3, "ctrl_l": 0xFFE3, "ctrl_r": 0xFFE4,
    "alt": 0xFFE9, "alt_l": 0xFFE9, "alt_r": 0xFFEA, "altgr": 0xFE03,
    "super": 0xFFEB, "win": 0xFFEB, "meta": 0xFFEB, "cmd": 0xFFEB, "super_l": 0xFFEB, "super_r": 0xFFEC,
    "capslock": 0xFFE5, "numlock": 0xFF7F, "printscreen": 0xFF61, "print": 0xFF61,
    "scrolllock": 0xFF14, "pause": 0xFF13, "menu": 0xFF67, "space": 0x0020,
    "f1": 0xFFBE, "f2": 0xFFBF, "f3": 0xFFC0, "f4": 0xFFC1, "f5": 0xFFC2, "f6": 0xFFC3,
    "f7": 0xFFC4, "f8": 0xFFC5, "f9": 0xFFC6, "f10": 0xFFC7, "f11": 0xFFC8, "f12": 0xFFC9,
    "kp_enter": 0xFF8D, "kp_add": 0xFFAB, "kp_subtract": 0xFFAD,
    "kp_multiply": 0xFFAA, "kp_divide": 0xFFAF, "kp_decimal": 0xFFAE,
    **{f"kp_{i}": 0xFFB0 + i for i in range(10)},
    "volumeup": 0x1008FF13, "volumedown": 0x1008FF11, "mute": 0x1008FF12,
    "play": 0x1008FF14, "stop_media": 0x1008FF15, "prev_track": 0x1008FF16, "next_track": 0x1008FF17,
    "brightnessup": 0x1008FF02, "brightnessdown": 0x1008FF03,
}


def keysym_for(name):
    n = name.strip().lower()
    if n in _KEY_ALIASES:
        return _KEY_ALIASES[n]
    if len(name) == 1:
        cp = ord(name)
        return cp if cp < 0x100 else 0x01000000 + cp
    raise ValueError(f"unknown key name: {name!r}")


def press_combo(keys, rng=None):
    """keys like ['ctrl','shift','t'] — press in order, release reversed."""
    rng = rng or random
    syms = [keysym_for(k) for k in keys]
    for s in syms:
        xcheck(f"KEY {s} 1")
        time.sleep(rng.uniform(0.015, 0.05))
    time.sleep(rng.uniform(0.03, 0.08))
    for s in reversed(syms):
        xcheck(f"KEY {s} 0")
        time.sleep(rng.uniform(0.01, 0.04))
    return {"keys": keys}


def type_text(text, wpm=None, rng=None):
    """Type unicode text char-by-char with human-ish inter-key delays."""
    rng = rng or random
    if wpm is None:
        wpm = rng.uniform(320, 520)  # fast typist; chars/sec = wpm*5/60
    base = 60.0 / (wpm * 5)
    n = 0
    for ch in text:
        if ch == "\n":
            sym = 0xFF0D
        elif ch == "\t":
            sym = 0xFF09
        else:
            cp = ord(ch)
            sym = cp if cp < 0x100 else 0x01000000 + cp
        xcheck(f"TYPEKEY {sym}")
        n += 1
        delay = base * rng.uniform(0.5, 1.6)
        if ch in " .,!?":
            delay += rng.uniform(0.02, 0.09)
        if rng.random() < 0.02:
            delay += rng.uniform(0.1, 0.3)  # occasional think-pause
        time.sleep(delay)
    return {"typed_chars": n, "wpm": round(wpm)}


# ---------------------------------------------------------------------------
# OCR engine (lazy)

_OCR = None
_OCR_LOCK = threading.Lock()
_OCR_PROVIDER = None


def get_ocr(use_cuda=True):
    global _OCR, _OCR_PROVIDER
    with _OCR_LOCK:
        if _OCR is not None:
            return _OCR
        from rapidocr import RapidOCR
        params = {
            "Global.use_cls": False,
            "Global.max_side_len": 4096,
            "Det.limit_side_len": 1280,
            "Global.log_level": "error",
        }
        provider = "cpu"
        if use_cuda:
            try:
                import onnxruntime as ort
                if "CUDAExecutionProvider" in ort.get_available_providers():
                    params["EngineConfig.onnxruntime.use_cuda"] = True
                    provider = "cuda"
            except Exception:
                pass
        try:
            _OCR = RapidOCR(params=params)
            _OCR_PROVIDER = provider
        except Exception:
            params.pop("EngineConfig.onnxruntime.use_cuda", None)
            _OCR = RapidOCR(params=params)
            _OCR_PROVIDER = "cpu"
        return _OCR


def ocr_image(img):
    """img: PIL RGB. Returns list of {text, score, box:[x1,y1,x2,y2], center:[cx,cy]}."""
    arr = np.asarray(img)[:, :, ::-1].copy()  # BGR for rapidocr
    engine = get_ocr()
    res = engine(arr)
    out = []
    boxes = res.boxes if res.boxes is not None else []
    txts = res.txts or []
    scores = res.scores or []
    for box, txt, score in zip(boxes, txts, scores):
        xs = [float(p[0]) for p in box]
        ys = [float(p[1]) for p in box]
        x1, y1, x2, y2 = min(xs), min(ys), max(xs), max(ys)
        out.append({
            "text": str(txt), "score": round(float(score), 3),
            "box": [round(x1), round(y1), round(x2), round(y2)],
            "center": [round((x1 + x2) / 2), round((y1 + y2) / 2)],
        })
    return out


# ---------------------------------------------------------------------------
# Screenshot registry & diff

SHOTS = {}          # shot_id -> meta
SHOT_ORDER = []     # LRU
MAX_SHOTS = 24


def resolve_target(monitor=None, region=None, window_id=None):
    """Return (x, y, w, h, label) in absolute screen coords."""
    mons = monitors()
    if window_id:
        for w in windows():
            if w["id"] == str(window_id):
                return w["x"], w["y"], w["width"], w["height"], f"window:{w['title'][:60]}"
        raise ValueError(f"window {window_id} not found")
    if region:
        if len(region) != 4:
            raise ValueError("region must be [x, y, width, height]")
        return int(region[0]), int(region[1]), int(region[2]), int(region[3]), "region"
    if monitor is not None:
        if isinstance(monitor, str):
            cand = [m for m in mons if m["name"] == monitor]
        else:
            cand = [m for m in mons if m["index"] == int(monitor)]
        if not cand:
            raise ValueError(f"monitor {monitor!r} not found; have {[m['name'] for m in mons]}")
        m = cand[0]
        return m["x"], m["y"], m["width"], m["height"], f"monitor:{m['name']}"
    prim = next((m for m in mons if m["primary"]), mons[0])
    return prim["x"], prim["y"], prim["width"], prim["height"], f"monitor:{prim['name']}"


def take_shot(monitor=None, region=None, window_id=None, max_width=1920, jpeg_quality=82):
    x, y, w, h, label = resolve_target(monitor, region, window_id)
    img = grab_region(x, y, w, h)
    scale = 1.0
    if max_width and img.width > max_width:
        scale = max_width / img.width
        img = img.resize((max_width, max(1, round(img.height * scale))), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=jpeg_quality)
    data = buf.getvalue()
    shot_id = uuid.uuid4().hex[:12]
    path = SHOTS_DIR / f"{shot_id}.jpg"
    path.write_bytes(data)
    meta = {
        "shot_id": shot_id, "path": str(path), "label": label,
        "origin": [x, y], "native_size": [w, h],
        "image_size": [img.width, img.height], "scale": round(scale, 6),
        "bytes": len(data), "taken_at": time.time(),
        "elements": None,
    }
    SHOTS[shot_id] = meta
    SHOT_ORDER.append(shot_id)
    while len(SHOT_ORDER) > MAX_SHOTS:
        old = SHOT_ORDER.pop(0)
        m = SHOTS.pop(old, None)
        if m:
            Path(m["path"]).unlink(missing_ok=True)
    return meta, data


def shot_elements(meta, refresh=False):
    if meta["elements"] is not None and not refresh:
        return meta["elements"]
    img = Image.open(meta["path"])
    els = ocr_image(img)
    ox, oy = meta["origin"]
    inv = 1.0 / meta["scale"]
    for i, e in enumerate(els):
        e["id"] = i
        bx1, by1, bx2, by2 = e["box"]
        e["screen_box"] = [round(ox + bx1 * inv), round(oy + by1 * inv),
                           round(ox + bx2 * inv), round(oy + by2 * inv)]
        e["screen_center"] = [round(ox + e["center"][0] * inv), round(oy + e["center"][1] * inv)]
    meta["elements"] = els
    return els


def find_elements(meta, query, limit=20, fuzzy=True):
    els = shot_elements(meta)
    q = query.lower()
    exact, contains, fuzz = [], [], []
    for e in els:
        t = e["text"].lower()
        if t == q:
            exact.append(e)
        elif q in t:
            contains.append(e)
        elif fuzzy and (q in re.sub(r"\s+", "", t) or _similar(q, t)):
            fuzz.append(e)
    ranked = exact + contains + fuzz
    return ranked[:limit]


def _similar(a, b):
    # cheap containment similarity for OCR noise
    if len(a) < 4:
        return False
    hits = sum(1 for ch in set(a) if ch in b)
    return hits / len(set(a)) >= 0.8 and abs(len(a) - len(b)) <= max(4, len(a) * 0.4)


def diff_shots(prev_meta, curr_meta, tile=64, thresh=18):
    """Tile-based pixel diff between two shots of the same target geometry."""
    a = Image.open(prev_meta["path"]).convert("L")
    b = Image.open(curr_meta["path"]).convert("L")
    if a.size != b.size:
        b = b.resize(a.size)
    aa = np.asarray(a, dtype=np.int16)
    bb = np.asarray(b, dtype=np.int16)
    d = np.abs(aa - bb)
    h, w = d.shape
    changed = []
    total_tiles = 0
    changed_tiles = 0
    for ty in range(0, h, tile):
        for tx in range(0, w, tile):
            block = d[ty:ty + tile, tx:tx + tile]
            total_tiles += 1
            frac = float((block > thresh).mean())
            if frac > 0.06:
                changed_tiles += 1
                changed.append([tx, ty, min(tile, w - tx), min(tile, h - ty), round(frac, 3)])
    # merge adjacent changed tiles into coarse rects (grid union, simple flood)
    rects = _merge_tiles(changed, tile)
    changed_ratio = changed_tiles / max(1, total_tiles)
    # OCR-level text diff
    prev_texts = {e["text"] for e in shot_elements(prev_meta)}
    curr_texts = {e["text"] for e in shot_elements(curr_meta)}
    added = sorted(curr_texts - prev_texts)[:40]
    removed = sorted(prev_texts - curr_texts)[:40]
    return {
        "changed_ratio": round(changed_ratio, 4),
        "changed_regions_image": rects[:30],
        "text_added": added,
        "text_removed": removed,
        "verdict": ("identical" if changed_ratio < 0.001 and not added and not removed
                    else "minor-change" if changed_ratio < 0.05
                    else "major-change"),
    }


def _merge_tiles(tiles, tile):
    if not tiles:
        return []
    grid = {(t[1] // tile, t[0] // tile) for t in tiles}
    seen = set()
    rects = []
    for cell in sorted(grid):
        if cell in seen:
            continue
        # BFS over connected cells
        stack = [cell]
        comp = []
        seen.add(cell)
        while stack:
            c = stack.pop()
            comp.append(c)
            r, cc = c
            for nb in ((r+1, cc), (r-1, cc), (r, cc+1), (r, cc-1)):
                if nb in grid and nb not in seen:
                    seen.add(nb)
                    stack.append(nb)
        r0 = min(c[0] for c in comp) * tile
        c0 = min(c[1] for c in comp) * tile
        r1 = (max(c[0] for c in comp) + 1) * tile
        c1 = (max(c[1] for c in comp) + 1) * tile
        rects.append([c0, r0, c1 - c0, r1 - r0])
    rects.sort(key=lambda r: r[2] * r[3], reverse=True)
    return rects


# ---------------------------------------------------------------------------
# Command dispatch


def handle(req):
    cmd = req.get("cmd", "")
    if cmd == "ping":
        return {"pong": True, "ocr_provider": _OCR_PROVIDER, "pid": os.getpid()}
    if cmd == "status":
        mons = monitors()
        sw, sh = map(int, xcheck("SCREEN").split()[1:])
        focus = X.cmd("FOCUS")
        parts = focus.split(None, 2)
        return {
            "display": os.environ.get("DISPLAY"), "screen": [sw, sh],
            "monitors": mons, "pointer": list(pointer_pos()),
            "focused_window": {"id": parts[1], "title": parts[2] if len(parts) > 2 else ""},
            "ocr_provider": _OCR_PROVIDER, "shots_cached": len(SHOTS),
        }
    if cmd == "monitors":
        return {"monitors": monitors()}
    if cmd == "windows":
        return {"windows": windows()}
    if cmd == "activate_window":
        xcheck(f"ACTIVATE {req['window_id']}")
        time.sleep(0.25)
        return {"activated": str(req["window_id"])}
    if cmd == "screenshot":
        meta, data = take_shot(req.get("monitor"), req.get("region"), req.get("window_id"),
                               max_width=req.get("max_width", 1920))
        out = {k: v for k, v in meta.items() if k != "elements"}
        out["image_base64"] = base64.b64encode(data).decode()
        if req.get("ocr"):
            els = shot_elements(meta)
            out["elements"] = els[:req.get("max_elements", 200)]
            out["element_count"] = len(els)
        return out
    if cmd == "ocr":
        if req.get("shot_id"):
            meta = SHOTS.get(req["shot_id"])
            if not meta:
                raise ValueError(f"unknown shot_id {req['shot_id']}; take a new screenshot")
            els = shot_elements(meta, refresh=req.get("refresh", False))
            return {"shot_id": meta["shot_id"], "elements": els, "element_count": len(els),
                    "ocr_provider": _OCR_PROVIDER}
        meta, _ = take_shot(req.get("monitor"), req.get("region"), req.get("window_id"),
                            max_width=req.get("max_width", 2560))
        els = shot_elements(meta)
        out = {k: v for k, v in meta.items() if k not in ("elements",)}
        out["elements"] = els
        out["element_count"] = len(els)
        out["ocr_provider"] = _OCR_PROVIDER
        return out
    if cmd == "find_text":
        meta = SHOTS.get(req.get("shot_id", ""))
        if meta is None:
            meta, _ = take_shot(req.get("monitor"), req.get("region"), req.get("window_id"),
                                max_width=2560)
        matches = find_elements(meta, req["query"], limit=req.get("limit", 20))
        return {"shot_id": meta["shot_id"], "matches": matches, "match_count": len(matches)}
    if cmd == "diff":
        prev = SHOTS.get(req.get("before_shot_id", ""))
        if prev is None:
            raise ValueError("before_shot_id unknown or expired; screenshots are cached for the last 24 captures")
        meta, data = take_shot(req.get("monitor"), req.get("region"), req.get("window_id"),
                               max_width=prev["image_size"][0])
        d = diff_shots(prev, meta)
        d["before_shot_id"] = prev["shot_id"]
        d["after_shot_id"] = meta["shot_id"]
        if req.get("include_image"):
            d["image_base64"] = base64.b64encode(data).decode()
        return d
    if cmd == "mouse_position":
        return {"pos": list(pointer_pos())}
    if cmd == "mouse_move":
        if req.get("dx") is not None or req.get("dy") is not None:
            px, py = pointer_pos()
            tx, ty = px + int(req.get("dx", 0)), py + int(req.get("dy", 0))
        else:
            tx, ty = int(req["x"]), int(req["y"])
        if req.get("instant"):
            xcheck(f"MOVE {tx} {ty}")
            return {"from": None, "to": [tx, ty], "instant": True}
        return human_move(tx, ty, duration=req.get("duration_ms", None) and req["duration_ms"] / 1000.0)
    if cmd == "click":
        x, y = _resolve_click_target(req)
        return click_at(x, y, button=req.get("button", "left"), clicks=int(req.get("clicks", 1)),
                        hold_ms=req.get("hold_ms"), move=not req.get("no_move"))
    if cmd == "drag":
        sx, sy = pointer_pos()
        if req.get("from_x") is not None:
            sx, sy = int(req["from_x"]), int(req["from_y"])
            human_move(sx, sy)
        tx, ty = int(req["to_x"]), int(req["to_y"])
        b = BUTTONS[req.get("button", "left")]
        time.sleep(random.uniform(0.05, 0.12))
        xcheck(f"BTN {b} 1")
        time.sleep(random.uniform(0.06, 0.15))
        info = human_move(tx, ty, duration=req.get("duration_ms", 900) / 1000.0)
        time.sleep(random.uniform(0.05, 0.12))
        xcheck(f"BTN {b} 0")
        return {"drag": info, "button": req.get("button", "left")}
    if cmd == "scroll":
        amount = int(req.get("amount", 3))
        direction = req.get("direction", "down")
        if req.get("x") is not None:
            human_move(int(req["x"]), int(req["y"]))
        btn = 5 if direction in ("down", "right") else 4
        if direction in ("left", "right"):
            # horizontal wheel = buttons 6/7
            btn = 7 if direction == "right" else 6
        for _ in range(abs(amount)):
            xcheck(f"BTN {btn} 1")
            xcheck(f"BTN {btn} 0")
            time.sleep(random.uniform(0.04, 0.11))
        return {"scrolled": direction, "clicks": abs(amount)}
    if cmd == "type":
        return type_text(req["text"], wpm=req.get("wpm"))
    if cmd == "key":
        keys = req["keys"]
        if isinstance(keys, str):
            keys = [k.strip() for k in keys.split("+")]
        return press_combo(keys)
    if cmd == "mouse_down":
        xcheck(f"BTN {BUTTONS[req.get('button', 'left')]} 1")
        return {"held": req.get("button", "left")}
    if cmd == "mouse_up":
        xcheck(f"BTN {BUTTONS[req.get('button', 'left')]} 0")
        return {"released": req.get("button", "left")}
    raise ValueError(f"unknown cmd {cmd!r}")


def _resolve_click_target(req):
    if req.get("element_id") is not None:
        meta = SHOTS.get(req.get("shot_id", ""))
        if meta is None:
            raise ValueError("element_id requires a valid shot_id from screenshot/ocr/find_text")
        els = shot_elements(meta)
        eid = int(req["element_id"])
        if eid < 0 or eid >= len(els):
            raise ValueError(f"element_id {eid} out of range (0..{len(els)-1}); re-run ocr")
        return els[eid]["screen_center"]
    if req.get("text"):
        meta = SHOTS.get(req.get("shot_id", ""))
        if meta is None:
            meta, _ = take_shot(req.get("monitor"), None, None, max_width=2560)
        matches = find_elements(meta, req["text"], limit=1)
        if not matches:
            raise ValueError(f"text {req['text']!r} not found on screen")
        return matches[0]["screen_center"]
    if req.get("x") is not None:
        return int(req["x"]), int(req["y"])
    return pointer_pos()


def main():
    global X
    X = XHelper()
    sys.stderr.write(f"[desktop-control] ready pid={os.getpid()} display={os.environ.get('DISPLAY')}\n")
    sys.stderr.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception as e:
            print(json.dumps({"id": None, "ok": False, "error": f"bad json: {e}"}), flush=True)
            continue
        rid = req.get("id")
        try:
            result = handle(req)
            print(json.dumps({"id": rid, "ok": True, **result}), flush=True)
        except Exception as e:
            print(json.dumps({"id": rid, "ok": False, "error": f"{type(e).__name__}: {e}"}), flush=True)
    X.close()


if __name__ == "__main__":
    main()
