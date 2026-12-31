# Desktop control

See the monitors and operate the real mouse and keyboard like a human, on X11.

## What it does

- **Screenshots of any monitor** (multi-monitor aware), a screen region, or a single window. Images are returned to the model through DSH's durable attachment store.
- **GPU OCR** — RapidOCR (PaddleOCR PP-OCRv6 models) on ONNX Runtime CUDA, with automatic CPU fallback. A 4K screen reads in ~0.4 s warm on an RTX 4080. Every text element gets an id, confidence, and **absolute screen coordinates**, so the model knows exactly where to click.
- **Human-like input** via the XTEST extension (the same pipeline real devices use):
  - pointer moves follow curved minimum-jerk trajectories with distance-scaled speed, micro-jitter, and occasional overshoot-and-correct on long moves;
  - clicks have variable hover and press durations; double-click, right/middle click, and click-and-hold are supported;
  - typing has per-key jitter, punctuation pauses, and occasional think-pauses; Unicode works;
  - key combos (`ctrl+shift+t`, `alt+tab`, …) hold modifiers in order and release in reverse.
- **Screen diffing** — capture the same target again and get changed regions, added/removed text, and a verdict (`identical` / `minor-change` / `major-change`) to verify what an action did.

## Tools

| Tool | Purpose |
|---|---|
| `desktop_status` | Monitors + geometry, pointer position, focused window, OCR state |
| `desktop_screenshot` | Capture monitor/region/window; optional OCR elements |
| `desktop_ocr` | Read all text with boxes and screen coordinates |
| `desktop_find_text` | Locate a label/button by exact/contains/fuzzy match |
| `desktop_click` | Click by coordinates, OCR text, or element id |
| `desktop_mouse_move` | Human-like absolute or relative pointer motion |
| `desktop_drag` | Press–drag–release along a natural path |
| `desktop_scroll` | Wheel steps with pauses, optionally at a position |
| `desktop_type` | Type literal text with human cadence |
| `desktop_key` | Key combinations in the focused window |
| `desktop_windows` | List windows; activate one to take focus |
| `desktop_diff` | Compare a new capture against a previous shot_id |

Typical loop: `desktop_status` → `desktop_screenshot(ocr=true)` → act → `desktop_diff(before_shot_id)`.

## Requirements

- Linux with **X11** (XTEST + RandR). Wayland sessions are not supported by this backend.
- Python 3.12 venv at the plugin root (`.venv`) with `onnxruntime-gpu`, `rapidocr`, `numpy`, `pillow`, `mss`, and the `nvidia-cudnn-cu12` / `nvidia-cublas-cu12` wheels. NVIDIA GPU optional — OCR falls back to CPU.
- The compiled `backend/xhelper` binary (build: `gcc -O2 -o backend/xhelper backend/xhelper.c -lX11 -lXtst -lXrandr`).

## Configuration

```yaml
config:
  display: ':1'      # X display to operate (default :1)
  maxWidth: 1920     # screenshot downscale width; coordinates stay native
```

## Safety

Input is real and irreversible. The tools type into whatever window has focus. Never enter credentials or confirm destructive dialogs unless the user explicitly asked for that exact action. Screenshots may contain private information; they are stored under `~/.dsh/desktop-control/shots` (last 24) and in DSH's attachment store.