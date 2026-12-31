# dsh-desktop-control

**See your monitors and drive the real mouse & keyboard like a human — a [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness) plugin for Linux X11.**

GPU-accelerated OCR (RapidOCR PP-OCRv6 on CUDA) reads every monitor and returns text with absolute screen coordinates; XTEST injects genuine input events with human-like motion — curved pointer paths, natural typing cadence, plausible click timing. Ships with a detailed agent skill (`desktop-control`) that teaches the model the full observe → act → verify loop.

| | |
|---|---|
| **Screenshots** | Any monitor, region, or window; multi-monitor aware; returned to the model through DSH's durable attachment store |
| **GPU OCR** | 4K screen → ~150 text elements in **0.36 s warm** on an RTX 4080; CPU fallback; every element gets `screen_center` / `screen_box` in true screen pixels |
| **Human-like input** | Minimum-jerk curved trajectories with micro-jitter and overshoot-correction; variable click hold/hover; typing with punctuation pauses and think-pauses; Shift/AltGr-correct symbols and Unicode |
| **Verification** | `desktop_diff` compares frames: changed regions, added/removed text, verdict (`identical` / `minor-change` / `major-change`) |
| **Skill** | Bundled `desktop-control` skill: coordinate rules, focus handling, recipes, failure recovery, safety rules |

## Requirements

- Linux with an **X11 session** (XTEST + RandR). Wayland is not supported.
- Python 3.12, `gcc`, and X11 dev headers: `sudo apt-get install -y gcc libx11-dev libxtst-dev libxrandr-dev`
- NVIDIA GPU optional (CUDA OCR); falls back to CPU automatically.
- [`uv`](https://docs.astral.sh/uv/) recommended (falls back to `python3 -m venv` + pip).

## Install

```bash
git clone https://github.com/sheecegardezi/dsh-desktop-control.git
cd dsh-desktop-control
./setup.sh                     # builds xhelper + provisions the GPU-OCR venv (~1–2 min)
```

Then add it to DSH (either way):

- **Web GUI:** Plugins → **Add plugin** → select the `dsh-desktop-control` directory.
- **CLI:** `dsh plugin --profile web add /absolute/path/to/dsh-desktop-control`

The plugin activates immediately (HMR) — no restart. Verify by asking your agent: *"look at my monitors and tell me what is open"*.

## Tools (12)

| Tool | Purpose |
|---|---|
| `desktop_status` | Monitors + geometry, pointer position, focused window, OCR state |
| `desktop_screenshot` | Capture monitor/region/window; `ocr=true` adds text elements; returns the image |
| `desktop_ocr` | Read all text with boxes and absolute screen coordinates |
| `desktop_find_text` | Locate a label/button by exact/contains/fuzzy match |
| `desktop_click` | Click by coordinates, OCR text, or element id; double/right/middle/hold |
| `desktop_mouse_move` | Human-like absolute or relative pointer motion |
| `desktop_drag` | Press–drag–release along a natural path |
| `desktop_scroll` | Wheel steps with pauses, optionally at a position |
| `desktop_type` | Type literal text with human cadence (Unicode, shifted symbols) |
| `desktop_key` | Key combinations in the focused window |
| `desktop_windows` | List windows; activate one to take focus |
| `desktop_diff` | Compare a new capture against a previous `shot_id` |

The bundled **skill** loads with `skill({ name: "desktop-control" })` and covers the coordinate system, focus discipline, verification patterns, recipes, and safety rules.

## Configuration

In the plugin row config (Plugins → Desktop control):

```yaml
display: ':1'      # X display to operate (default :1)
maxWidth: 1920     # screenshot downscale width; coordinates stay native
```

## How it works

```
DSH tools (index.js)
   │  JSON-lines over stdin/stdout
   ▼
backend/server.py          persistent worker: OCR engine, shot registry,
   │                       human-motion planner, diffing
   ▼
backend/xhelper (C)        XTEST fake events + XGetImage capture + RandR
                           monitor enumeration + EWMH window list/activate
```

- Input goes through **XTEST**, the same server pipeline physical devices use — apps accept it as real input.
- OCR runs **RapidOCR (PP-OCRv6 det/rec)** on **onnxruntime-gpu**; pip-provided cuDNN/cuBLAS are preloaded via ctypes so no system CUDA install is needed.
- Screenshots are stored under `~/.dsh/desktop-control/shots` (last 24) and in DSH's attachment store.

## Safety

Input is real and irreversible. The tools type into whatever window has focus. The bundled skill instructs the model to never enter credentials or confirm destructive dialogs unless you explicitly asked for that exact action, and to restore state after tests. Review the source before installing — like any DSH plugin, it runs with your permissions.

## Development

```bash
./setup.sh                                    # rebuild after backend changes
printf 'PING\nMONITORS\n' | DISPLAY=:1 backend/xhelper   # helper smoke test
echo '{"id":1,"cmd":"status"}' | DISPLAY=:1 .venv/bin/python backend/server.py
```

After editing `index.js` or the backend, toggle the plugin row (disable → enable) to reload the worker.

## License

[MIT + No Capture License (MITNC-1.1)](LICENSE) — MIT-style rights for everyone except Excluded Parties (AI labs that capture public knowledge and then lock the public out). Commercial use, forks, and resale are free for non-excluded parties. See [the-shop/mitnc](https://github.com/the-shop/mitnc) for the full terms.
