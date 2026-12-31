---
name: desktop-control
description: Operate the real Linux X11 desktop with the desktop_* tools — human-like mouse and keyboard, multi-monitor screenshots, GPU OCR, and screen diffing. Load before any desktop_* call when the task involves seeing the screen, clicking, typing, dragging, scrolling, window management, or verifying what an on-screen action changed.
---

# Desktop control — see the monitors, act like a human

The `desktop_*` tools drive the **actual X11 desktop**: real input events through the XTEST extension (the same pipeline physical devices use) and GPU-accelerated OCR (RapidOCR PP-OCRv6 on CUDA, CPU fallback). Nothing is simulated inside a browser — every app on the machine is reachable.

## The core loop

```
desktop_status            → learn monitors, pointer position, focused window
desktop_screenshot(ocr=true) → see the screen + text elements with screen coordinates
act                       → desktop_click / desktop_type / desktop_key / desktop_scroll / desktop_drag
desktop_diff(before_shot_id) → verify what changed (or take a fresh screenshot)
```

Never act blind. Take a screenshot before the first action on a screen you have not seen this turn, and verify after actions whose outcome matters.

## Coordinates — the one rule that matters

**All tool coordinates are absolute screen pixels across the whole multi-monitor layout.** A 4K primary at offset (1080,0) plus a portrait monitor at (0,240) form one 4920×2160 space; `desktop_status` reports each monitor's origin and size.

- Screenshots may be **downscaled** for the model (default max width 1920). The result states `scale` and `origin`. To convert a pixel you measured on the returned image back to screen pixels: `screen = image_px / scale + origin`.
- You rarely need that math: **OCR elements carry `screen_center` and `screen_box` already in true screen pixels.** Pass them straight to `desktop_click`/`desktop_mouse_move`.
- Prefer targeting by `element_id` + `shot_id` (exact, from the OCR list) or by `text` (fuzzy match) over raw coordinates. Raw coordinates are for things OCR cannot see (canvas drawings, icons without labels, drag endpoints).

## Tool reference

### Seeing

| Tool | Use |
|---|---|
| `desktop_status` | Monitors + geometry, pointer, focused window, OCR engine state. Call first. |
| `desktop_screenshot` | Capture `monitor` (name like "DP-4" or index "0"), `region` `[x,y,w,h]`, or `window_id`. `ocr=true` adds text elements. Returns the image itself plus `shot_id`. |
| `desktop_ocr` | Full text read of a monitor/region, or re-read an existing `shot_id` (`refresh=true` forces re-OCR). Each element: `id`, `text`, `score`, `box` (image px), `screen_box`, `screen_center`. |
| `desktop_find_text` | Locate a label/button: exact → contains → fuzzy ranking. Returns matches with screen centers. Fresh capture unless `shot_id`/`monitor` given. |
| `desktop_windows` | List visible windows (id, title, geometry). `activate=<id>` brings one to front. |
| `desktop_diff` | Re-capture the same target and compare with `before_shot_id`: changed tile regions, added/removed OCR text, verdict `identical` / `minor-change` / `major-change`. `include_image=true` also returns the new frame. |

Screenshots are cached by `shot_id` (last 24). An expired id means "capture again", not "guess".

### Acting

| Tool | Use |
|---|---|
| `desktop_click` | Target by `x`/`y`, by `text` (+optional `shot_id`/`monitor`), or by `element_id`+`shot_id`. `button`: left/right/middle/back/forward. `clicks=2` double-click. `hold_ms` click-and-hold. `no_move=true` clicks at the current pointer. Moves human-like first by default. |
| `desktop_mouse_move` | Absolute `x`/`y` or relative `dx`/`dy`. Curved minimum-jerk path, distance-scaled duration (~120–1400 ms), micro-jitter, overshoot-and-correct on long moves. `instant=true` warps (use only when timing doesn't matter). `duration_ms` overrides. |
| `desktop_drag` | Press at `from_x/from_y` (or current pointer), human-like path to `to_x/to_y`, release. `duration_ms` default ~900. For sliders, selections, drag-and-drop. |
| `desktop_scroll` | `direction` up/down/left/right, `amount` wheel clicks (default 3, ≈3 lines each). Optional `x`/`y` moves first so the scroll lands on the intended panel. |
| `desktop_type` | Literal text into the **focused** window with human cadence (per-key jitter, punctuation pauses, think-pauses). Unicode works, including shifted symbols. `\n` presses Enter. `wpm` overrides speed. |
| `desktop_key` | Combos in the focused window: `["ctrl","shift","t"]`, `["alt","tab"]`, `["enter"]`, `["super"]`. String `"ctrl+c"` also accepted. Names: enter tab escape backspace delete home end pageup pagedown arrows space shift ctrl alt super f1–f12 printscreen menu media keys, or any single character. |

## Keyboard focus — check it, don't assume it

Keystrokes land on whatever window has focus. Before typing:

1. `desktop_status` → read `focused-window`. If it is not your target:
2. `desktop_windows` → find the target's id → `desktop_windows(activate=<id>)`, or click a visible part of the target window.
3. Then click the exact field (`desktop_click` by text/coords) before `desktop_type`.

A fullscreen window (video player, game, presentation) can steal focus mid-sequence and swallow your keystrokes. If typed text does not appear where expected, re-check focus before retrying — do not retype blindly into the wrong window.

## Human-like motion — when it matters

The default trajectories exist so apps behave normally: hover tooltips appear, drag thresholds trigger, anti-automation heuristics see plausible input. Keep defaults for UI interaction. Use `instant=true` only for pure positioning where no app cares (e.g. parking the pointer out of the way before a screenshot).

For drag-sensitive operations (rubber-band selection, slider scrubbing), give `duration_ms` ≥ 600 so intermediate events register. For double-click, use `clicks=2` rather than two separate calls — the inter-click gap is tuned to the platform double-click window.

## Verifying outcomes

After an action, choose the cheapest check that answers the question:

- **"Did anything change?"** → `desktop_diff(before_shot_id)`; read `verdict` + `changed_ratio`.
- **"Did the right thing appear?"** → diff's `text_added`/`text_removed`, or `desktop_find_text` for the expected label.
- **"What does it look like now?"** → fresh `desktop_screenshot` (with `ocr=true` if you need to act again).

Clock ticks and cursor blinks produce tiny diffs — `minor-change` with only a timestamp in `text_added` usually means your action did nothing. A dialog appearing is `major-change` with its buttons in `text_added`.

Small regions are cheaper and more precise: capture `region=[x,y,w,h]` around the widget you care about instead of the whole 4K monitor when verifying.

## Recipes

**Click a button by its label**
```
desktop_find_text(query="Submit", monitor="DP-4")
desktop_click(element_id=<id>, shot_id=<shot_id>)
desktop_diff(before_shot_id=<shot_id>, monitor="DP-4")
```

**Fill a form field**
```
desktop_windows(activate=<window id>)        # focus the app
desktop_click(text="First name")             # focus the field (label click usually works; otherwise click below/right of the label)
desktop_key(keys=["ctrl","a"])               # select existing content
desktop_type(text="Jane")
```

**Open an app via the shell**
```
desktop_key(keys=["super"])                  # activities overview (GNOME)
desktop_type(text="terminal")
desktop_key(keys=["enter"])
```

**Scroll a specific panel and read it**
```
desktop_scroll(direction="down", amount=5, x=<panel x>, y=<panel y>)
desktop_screenshot(region=[...], ocr=true)
```

**Drag a slider / select text**
```
desktop_drag(from_x=..., from_y=..., to_x=..., to_y=..., duration_ms=800)
```

**Watch for a change (poll politely)**
```
shot = desktop_screenshot(monitor=...)
loop (max ~10 tries, 1–2 s apart):
    d = desktop_diff(before_shot_id=shot.shot_id, ...)
    if d.verdict != "identical" and expected text in d.text_added: done
    shot = d.after_shot_id   # diff returns the new frame's id
```

## Failure handling

- **`text not found`** → the label may be on another monitor, scrolled out of view, or rendered as an icon. Screenshot the other monitor; scroll; or fall back to coordinates measured from the image (`image_px / scale + origin`).
- **`element_id out of range` / `unknown shot_id`** → the cache rolled over or OCR was re-run. Re-capture with `ocr=true` and use fresh ids. Never reuse ids across a re-OCR.
- **Typing went nowhere** → focus problem (see above). Also check for modal dialogs stealing input — screenshot and dismiss them first.
- **Wrong characters typed** → report it; the backend handles Shift/AltGr levels, but exotic keyboard layouts may need `desktop_key` per character instead.
- **OCR misses small/stylized text** → capture a tighter `region` at native resolution (small regions are not downscaled) and re-OCR. Confidence `score < 0.6` means treat the text as uncertain.
- **Backend errors mentioning display/XTEST** → the session may be Wayland (unsupported) or DISPLAY is wrong; `desktop_status` shows the display in use. Report to the user rather than retrying.

## Safety rules — non-negotiable

1. **Input is real and irreversible.** A click can send an email, delete a file, submit an application. Confirm destructive or outward-facing actions with the user unless they explicitly requested that exact action.
2. **Never type passwords, API keys, or 2FA codes** unless the user explicitly asked you to enter that exact credential into that exact field. Prefer asking the user to type secrets themselves.
3. **Screenshots capture private content** (messages, emails, tokens on screen). Do not exfiltrate them; they stay in the local attachment store. Avoid capturing password managers or secret fields.
4. **Do not dismiss security dialogs** (permission prompts, certificate warnings, "allow remote debugging") on the user's behalf without asking — they exist for the user's protection.
5. **Restore state after tests**: close windows you opened, return the pointer roughly where it was, leave focus on the user's working window.
6. **One actor at a time.** If the user is actively using the machine, coordinate before moving their pointer — your input and theirs interleave into the same event stream.

## Limits

- X11 only (XTEST + RandR). Wayland sessions are not supported by this backend.
- OCR reads text, not semantics: it does not know a button is disabled or a checkbox is checked — verify state visually from the screenshot.
- No accessibility tree: element targeting is OCR-text-based. Canvas/WebGL content needs coordinate targeting from the image.
- Keystroke injection is layout-aware for standard US-style layouts; dead keys and IME composition are not simulated.