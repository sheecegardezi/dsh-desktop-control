#!/usr/bin/env bash
# dsh-desktop-control setup: build the X11 helper and provision the GPU-OCR venv.
# Idempotent — safe to re-run after updates.
set -euo pipefail
cd "$(dirname "$0")"

echo "==> Checking system dependencies"
missing=()
for h in /usr/include/X11/Xlib.h /usr/include/X11/extensions/XTest.h /usr/include/X11/extensions/Xrandr.h; do
  [ -f "$h" ] || missing+=("libx11-dev libxtst-dev libxrandr-dev")
done
command -v gcc >/dev/null || missing+=("gcc")
if [ "${#missing[@]}" -gt 0 ]; then
  echo "Missing build deps: ${missing[*]}"
  echo "Install them with:  sudo apt-get install -y gcc libx11-dev libxtst-dev libxrandr-dev"
  exit 1
fi

echo "==> Building xhelper (X11/XTEST input + capture)"
gcc -O2 -Wall -o backend/xhelper backend/xhelper.c -lX11 -lXtst -lXrandr

echo "==> Provisioning Python venv"
PY=""
if command -v uv >/dev/null; then
  [ -d .venv ] || uv venv .venv --python 3.12
  PY=.venv/bin/python
  INSTALL=(uv pip install --python "$PY")
else
  command -v python3 >/dev/null || { echo "python3 not found"; exit 1; }
  [ -d .venv ] || python3 -m venv .venv
  PY=.venv/bin/python
  INSTALL=("$PY" -m pip install)
fi

echo "==> Installing OCR + capture dependencies (onnxruntime-gpu, rapidocr, CUDA libs)"
"${INSTALL[@]}" "onnxruntime-gpu>=1.20" "rapidocr>=3.4" mss numpy pillow \
  nvidia-cudnn-cu12 nvidia-cublas-cu12 nvidia-cuda-runtime-cu12 nvidia-cufft-cu12 nvidia-curand-cu12

echo "==> Smoke test"
printf 'PING\nSCREEN\nMONITORS\n' | DISPLAY="${DISPLAY:-:1}" ./backend/xhelper

cat <<'EOF'

Setup complete. Install into DSH (pick one):
  * Web GUI:  Plugins -> Add plugin -> select this directory
  * CLI:      dsh plugin --profile web add /absolute/path/to/dsh-desktop-control

GPU OCR loads lazily on the first desktop_ocr/desktop_screenshot(ocr=true) call.
Without an NVIDIA GPU it falls back to CPU automatically.
EOF