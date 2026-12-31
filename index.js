/**
 * dsh-desktop-control — see the monitors, move mouse & keyboard like a human.
 *
 * Registers desktop_* tools backed by a persistent Python worker that owns:
 *   - an X11/XTEST C helper (real input events + XGetImage screen capture)
 *   - RapidOCR (PP-OCRv6) on CUDA via onnxruntime-gpu, CPU fallback
 *   - human-like pointer trajectories, typing cadence, and frame diffing
 *
 * Screenshots ride DSH's durable attachment store so the model actually sees
 * them; OCR boxes map back to absolute multi-monitor screen coordinates.
 */
import { spawn } from 'node:child_process';
import { existsSync, readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { defineTool } from '@deepseek-ai/dsh-tools';

const PLUGIN_DIR = dirname(fileURLToPath(import.meta.url));
const PYTHON = join(PLUGIN_DIR, '.venv', 'bin', 'python');
const SERVER = join(PLUGIN_DIR, 'backend', 'server.py');

export const inject = ['tools'];
export const Config = undefined;

const DEFAULTS = { display: '', maxWidth: 1920, requestTimeoutMs: 120000 };

// ---------------------------------------------------------------------------
// Persistent backend worker

class Backend {
  constructor(cfg) {
    this.cfg = cfg;
    this.proc = null;
    this.pending = new Map();
    this.nextId = 1;
    this.buffer = '';
    this.starting = null;
    this.deadReason = null;
  }

  ensure() {
    if (this.proc && this.proc.exitCode === null) return Promise.resolve();
    if (this.starting) return this.starting;
    this.starting = new Promise((resolve, reject) => {
      if (!existsSync(PYTHON)) {
        reject(new Error(`desktop-control venv missing at ${PYTHON}; run: cd ${PLUGIN_DIR} && uv venv .venv --python 3.12 && uv pip install --python .venv/bin/python onnxruntime-gpu rapidocr mss numpy pillow nvidia-cudnn-cu12 nvidia-cublas-cu12`));
        return;
      }
      const env = { ...process.env };
      if (this.cfg.display) env.DISPLAY = this.cfg.display;
      env.DISPLAY ||= ':1';
      const proc = spawn(PYTHON, [SERVER], {
        cwd: PLUGIN_DIR, env, stdio: ['pipe', 'pipe', 'pipe'],
      });
      this.proc = proc;
      this.deadReason = null;
      let stderrTail = '';
      proc.stderr.on('data', (d) => { stderrTail = (stderrTail + d.toString()).slice(-4000); });
      proc.stdout.on('data', (d) => {
        this.buffer += d.toString();
        let idx;
        while ((idx = this.buffer.indexOf('\n')) >= 0) {
          const line = this.buffer.slice(0, idx).trim();
          this.buffer = this.buffer.slice(idx + 1);
          if (!line) continue;
          let msg;
          try { msg = JSON.parse(line); } catch { continue; }
          const p = this.pending.get(msg.id);
          if (!p) continue;
          this.pending.delete(msg.id);
          clearTimeout(p.timer);
          if (msg.ok) p.resolve(msg);
          else p.reject(new Error(msg.error || 'backend error'));
        }
      });
      proc.on('exit', (code) => {
        this.proc = null;
        this.starting = null;
        this.deadReason = `backend exited (code ${code})${stderrTail ? `: ${stderrTail.slice(-600)}` : ''}`;
        for (const [, p] of this.pending) {
          clearTimeout(p.timer);
          p.reject(new Error(this.deadReason));
        }
        this.pending.clear();
      });
      // handshake
      this.request({ cmd: 'ping' }, 30000).then(() => resolve(), (e) => { proc.kill(); reject(e); });
    });
    return this.starting;
  }

  async request(payload, timeoutMs) {
    if (!this.proc || this.proc.exitCode !== null) await this.ensure();
    const id = this.nextId++;
    const ms = timeoutMs ?? this.cfg.requestTimeoutMs;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`desktop backend timed out after ${ms}ms (${payload.cmd})`));
      }, ms);
      this.pending.set(id, { resolve, reject, timer });
      this.proc.stdin.write(JSON.stringify({ id, ...payload }) + '\n');
    });
  }

  stop() {
    if (this.proc) { this.proc.stdin.end(); this.proc.kill(); this.proc = null; }
  }
}

// ---------------------------------------------------------------------------
// Helpers

async function saveShotImage(ctx, shot) {
  const attachments = ctx.get('attachments');
  if (!attachments || !shot.image_base64) return undefined;
  const data = Buffer.from(shot.image_base64, 'base64');
  const ref = await attachments.saveImage({
    data, mediaType: 'image/jpeg', name: `desktop-${shot.shot_id}.jpg`,
  });
  return {
    attachmentId: String(ref.attachmentId), mediaType: ref.mediaType,
    bytes: ref.bytes, width: ref.width, height: ref.height,
    ...(ref.name ? { name: ref.name } : {}),
    coordinateSpace: { width: shot.native_size[0], height: shot.native_size[1] },
    originalDimensions: { width: shot.native_size[0], height: shot.native_size[1] },
  };
}

function shotSummary(shot) {
  const lines = [
    `shot_id=${shot.shot_id} target=${shot.label} native=${shot.native_size[0]}x${shot.native_size[1]} at (${shot.origin[0]},${shot.origin[1]})`,
    `image=${shot.image_size[0]}x${shot.image_size[1]} scale=${shot.scale} (image px / scale + origin = screen px)`,
  ];
  return lines.join('\n');
}

function elementLines(elements, cap = 120) {
  const rows = elements.slice(0, cap).map((e) =>
    `#${e.id} (${e.screen_center[0]},${e.screen_center[1]}) ${JSON.stringify(e.text)} score=${e.score}`);
  if (elements.length > cap) rows.push(`… ${elements.length - cap} more elements; use desktop_find_text to locate specific text`);
  return rows.join('\n');
}

const MONITOR_PARAM = {
  type: 'string',
  description: 'Monitor name (e.g. "DP-4") or index as string ("0"). Omit for the primary monitor. List names with desktop_status.',
};
const REGION_PARAM = {
  type: 'array',
  items: { type: 'integer' },
  description: 'Absolute screen region [x, y, width, height] in pixels; overrides monitor.',
};

// ---------------------------------------------------------------------------
// Plugin apply

export function apply(ctx, config) {
  const cfg = { ...DEFAULTS, ...(config ?? {}) };
  const backend = new Backend(cfg);

  ctx.effect(() => () => backend.stop());

  // Register the bundled skill when a skill registry is mounted, so
  // skill({ name: "desktop-control" }) loads the full operating guide.
  ctx.inject(['skills'], (inner) => {
    const skillPath = join(PLUGIN_DIR, 'skills', 'desktop-control', 'SKILL.md');
    let body;
    try {
      body = readFileSync(skillPath, 'utf8');
    } catch {
      return;
    }
    // Strip YAML frontmatter; the registry takes routing fields separately.
    const fm = /^---\n[\s\S]*?\n---\n/.exec(body);
    const content = fm ? body.slice(fm[0].length) : body;
    inner.skills.register({
      name: 'desktop-control',
      description: 'Operate the real Linux X11 desktop with the desktop_* tools: human-like mouse and keyboard, multi-monitor screenshots, GPU OCR, and screen diffing. Load before any desktop_* call when the task involves seeing the screen, clicking, typing, dragging, scrolling, window management, or verifying what an on-screen action changed.',
      source: 'runtime',
      provider: 'dsh-desktop-control',
      content,
    });
  });

  const reg = (tool) => ctx.tools.register(defineTool(tool));

  // ---- desktop_status -----------------------------------------------------
  reg({
    name: 'desktop_status',
    host: 'independent',
    description: 'Report the desktop: monitors with geometry, pointer position, focused window, and OCR engine state. Call first to learn monitor names and the coordinate space.',
    guidance: {
      order: 'TOOL_COMPUTER_USE',
      text: [
        '## Desktop control (real mouse, keyboard, monitors)',
        'The desktop_* tools operate the actual X11 desktop with human-like input and GPU OCR.',
        'Loop: desktop_status (learn monitors) → desktop_screenshot (see; ocr=true for text elements) → act (desktop_click by text/element_id/coordinates, desktop_type, desktop_key, desktop_scroll, desktop_drag) → verify with desktop_diff(before_shot_id) or a fresh screenshot.',
        'All coordinates are absolute screen pixels across monitors; OCR screen_center values can be passed to desktop_click directly. Keyboard input lands on the focused window — desktop_windows lists ids and can activate one.',
        'Input is real and irreversible: never type passwords or confirm destructive dialogs unless the user asked for that exact action.',
      ].join('\n'),
    },
    parameters: {},
    output: {
      schema: { type: 'object', additionalProperties: false, properties: { summary: { type: 'string', required: true } } },
      render: (_a, v) => [{ type: 'text', text: v.summary }],
    },
    isConcurrencySafe: () => true,
    async execute() {
      const r = await backend.request({ cmd: 'status' });
      const mons = r.monitors.map((m) => `${m.index}: ${m.name} ${m.width}x${m.height} at (${m.x},${m.y})${m.primary ? ' [primary]' : ''}`).join('\n');
      const summary = [
        `display=${r.display} total-screen=${r.screen[0]}x${r.screen[1]}`,
        `monitors:\n${mons}`,
        `pointer=(${r.pointer[0]},${r.pointer[1]})`,
        `focused-window: ${r.focused_window.title || '(none)'} [id ${r.focused_window.id}]`,
        `ocr=${r.ocr_provider ?? 'not loaded yet (loads on first OCR)'}`,
      ].join('\n');
      return { summary };
    },
  });

  // ---- desktop_screenshot -------------------------------------------------
  reg({
    name: 'desktop_screenshot',
    host: 'independent',
    description: 'Capture a monitor (or screen region / window) and return the image plus its shot_id. With ocr=true also returns GPU-OCR text elements with ids and absolute screen coordinates. The returned image may be downscaled; element screen_center values are always true screen pixels usable directly by desktop_click/desktop_mouse_move.',
    parameters: {
      monitor: MONITOR_PARAM,
      region: REGION_PARAM,
      window_id: { type: 'string', description: 'Capture exactly this window (id from desktop_windows).' },
      ocr: { type: 'boolean', description: 'Also run OCR and return text elements (default false).' },
      max_width: { type: 'integer', description: `Downscale the returned image to this width in px (default ${DEFAULTS.maxWidth}). Coordinates stay in native screen pixels.` },
    },
    output: {
      schema: {
        type: 'object',
        additionalProperties: false,
        properties: {
          summary: { type: 'string', required: true },
          shot_id: { type: 'string', required: true },
          elements_text: { type: 'string' },
          image: {
            type: 'object',
            additionalProperties: false,
            properties: {
              attachmentId: { type: 'string', required: true },
              mediaType: { type: 'string', required: true },
              bytes: { type: 'integer', required: true },
              width: { type: 'integer', required: true },
              height: { type: 'integer', required: true },
              name: { type: 'string' },
              coordinateSpace: { type: 'object', additionalProperties: false, properties: { width: { type: 'integer', required: true }, height: { type: 'integer', required: true } } },
              originalDimensions: { type: 'object', additionalProperties: false, properties: { width: { type: 'integer', required: true }, height: { type: 'integer', required: true } } },
            },
          },
        },
      },
      render: (_a, v) => {
        const blocks = [{ type: 'text', text: v.summary + (v.elements_text ? `\nOCR elements (id, screen center, text):\n${v.elements_text}` : '') }];
        if (v.image) blocks.push({ type: 'image', attachment: v.image });
        return blocks;
      },
    },
    timeoutMs: 180000,
    async execute(args) {
      const r = await backend.request({
        cmd: 'screenshot', monitor: args.monitor, region: args.region,
        window_id: args.window_id, ocr: args.ocr ?? false,
        max_width: args.max_width ?? cfg.maxWidth,
      });
      const image = await saveShotImage(ctx, r);
      let summary = shotSummary(r);
      if (args.ocr) summary += `\nocr: ${r.element_count} text elements`;
      return {
        summary, shot_id: r.shot_id,
        ...(r.elements ? { elements_text: elementLines(r.elements) } : {}),
        ...(image ? { image } : {}),
      };
    },
  });

  // ---- desktop_ocr ---------------------------------------------------------
  reg({
    name: 'desktop_ocr',
    host: 'independent',
    description: 'Read all text on a monitor/region with the GPU OCR engine and return elements: id, text, confidence, image box, and absolute screen box/center. Pass shot_id to re-read an existing screenshot without capturing again. Element centers feed desktop_click (element_id + shot_id) or any coordinate tool.',
    parameters: {
      shot_id: { type: 'string', description: 'Re-use this captured screenshot instead of taking a new one.' },
      monitor: MONITOR_PARAM,
      region: REGION_PARAM,
      refresh: { type: 'boolean', description: 'With shot_id: re-run OCR even if cached (default false).' },
    },
    output: {
      schema: {
        type: 'object',
        additionalProperties: false,
        properties: {
          shot_id: { type: 'string', required: true },
          count: { type: 'integer', required: true },
          provider: { type: 'string' },
          elements_text: { type: 'string', required: true },
        },
      },
      render: (_a, v) => [{ type: 'text', text: `OCR (${v.provider ?? 'gpu'}): ${v.count} elements, shot_id=${v.shot_id}\n${v.elements_text}` }],
    },
    timeoutMs: 180000,
    async execute(args) {
      const r = await backend.request({
        cmd: 'ocr', shot_id: args.shot_id, monitor: args.monitor,
        region: args.region, refresh: args.refresh,
      });
      return {
        shot_id: r.shot_id, count: r.element_count,
        provider: r.ocr_provider, elements_text: elementLines(r.elements, 200),
      };
    },
  });

  // ---- desktop_find_text ---------------------------------------------------
  reg({
    name: 'desktop_find_text',
    host: 'independent',
    description: 'Locate text on screen by exact/contains/fuzzy match over OCR results. Returns matching elements with absolute screen centers ready for desktop_click. Captures the primary monitor fresh unless shot_id or monitor is given.',
    parameters: {
      query: { type: 'string', required: true, description: 'Text to find, e.g. a button label.' },
      shot_id: { type: 'string', description: 'Search within this existing screenshot.' },
      monitor: MONITOR_PARAM,
      limit: { type: 'integer', description: 'Max matches (default 20).' },
    },
    output: {
      schema: {
        type: 'object',
        additionalProperties: false,
        properties: {
          shot_id: { type: 'string', required: true },
          match_count: { type: 'integer', required: true },
          matches_text: { type: 'string', required: true },
        },
      },
      render: (_a, v) => [{ type: 'text', text: `${v.match_count} match(es), shot_id=${v.shot_id}\n${v.matches_text || '(no matches; check spelling/case or capture the right monitor)'}` }],
    },
    timeoutMs: 180000,
    async execute(args) {
      const r = await backend.request({
        cmd: 'find_text', query: args.query, shot_id: args.shot_id,
        monitor: args.monitor, limit: args.limit,
      });
      return {
        shot_id: r.shot_id, match_count: r.match_count,
        matches_text: r.matches.map((m) =>
          `#${m.id} center=(${m.screen_center[0]},${m.screen_center[1]}) box=[${m.screen_box.join(',')}] ${JSON.stringify(m.text)} score=${m.score}`).join('\n'),
      };
    },
  });

  // ---- desktop_diff ---------------------------------------------------------
  reg({
    name: 'desktop_diff',
    host: 'independent',
    description: 'Capture the same target again and compare against a previous shot_id: changed pixel regions, added/removed OCR text, and a verdict (identical / minor-change / major-change). Use after an action to verify what happened.',
    parameters: {
      before_shot_id: { type: 'string', required: true, description: 'Earlier screenshot to compare against (last 24 captures are kept).' },
      monitor: MONITOR_PARAM,
      region: REGION_PARAM,
      include_image: { type: 'boolean', description: 'Also return the new screenshot image (default false).' },
    },
    output: {
      schema: {
        type: 'object',
        additionalProperties: false,
        properties: {
          summary: { type: 'string', required: true },
          after_shot_id: { type: 'string', required: true },
          image: {
            type: 'object',
            additionalProperties: false,
            properties: {
              attachmentId: { type: 'string', required: true },
              mediaType: { type: 'string', required: true },
              bytes: { type: 'integer', required: true },
              width: { type: 'integer', required: true },
              height: { type: 'integer', required: true },
              name: { type: 'string' },
              coordinateSpace: { type: 'object', additionalProperties: false, properties: { width: { type: 'integer', required: true }, height: { type: 'integer', required: true } } },
              originalDimensions: { type: 'object', additionalProperties: false, properties: { width: { type: 'integer', required: true }, height: { type: 'integer', required: true } } },
            },
          },
        },
      },
      render: (_a, v) => {
        const blocks = [{ type: 'text', text: v.summary }];
        if (v.image) blocks.push({ type: 'image', attachment: v.image });
        return blocks;
      },
    },
    timeoutMs: 180000,
    async execute(args) {
      const r = await backend.request({
        cmd: 'diff', before_shot_id: args.before_shot_id,
        monitor: args.monitor, region: args.region, include_image: args.include_image,
      });
      const parts = [
        `verdict=${r.verdict} changed=${(r.changed_ratio * 100).toFixed(1)}% of tiles`,
        `after_shot_id=${r.after_shot_id}`,
      ];
      if (r.changed_regions_image?.length) {
        parts.push(`changed regions (image px x,y,w,h): ${r.changed_regions_image.slice(0, 12).map((b) => `[${b.join(',')}]`).join(' ')}`);
      }
      if (r.text_added?.length) parts.push(`text appeared: ${r.text_added.map((t) => JSON.stringify(t)).join(', ')}`);
      if (r.text_removed?.length) parts.push(`text disappeared: ${r.text_removed.map((t) => JSON.stringify(t)).join(', ')}`);
      let image;
      if (args.include_image && r.image_base64) {
        const attachments = ctx.get('attachments');
        if (attachments) {
          const data = Buffer.from(r.image_base64, 'base64');
          const ref = await attachments.saveImage({ data, mediaType: 'image/jpeg', name: `desktop-diff-${r.after_shot_id}.jpg` });
          image = {
            attachmentId: String(ref.attachmentId), mediaType: ref.mediaType,
            bytes: ref.bytes, width: ref.width, height: ref.height,
            ...(ref.name ? { name: ref.name } : {}),
          };
        }
      }
      return {
        summary: parts.join('\n'), after_shot_id: r.after_shot_id,
        ...(image ? { image } : {}),
      };
    },
  });

  // ---- desktop_mouse_move ---------------------------------------------------
  reg({
    name: 'desktop_mouse_move',
    host: 'independent',
    description: 'Move the real mouse pointer like a human: curved minimum-jerk trajectory, speed scaled by distance, slight overshoot on long moves, micro-jitter. Absolute screen pixels (any monitor), or relative dx/dy. instant=true teleports without animation.',
    parameters: {
      x: { type: 'integer', description: 'Absolute screen x (with y).' },
      y: { type: 'integer', description: 'Absolute screen y (with x).' },
      dx: { type: 'integer', description: 'Relative x offset (with dy); alternative to x/y.' },
      dy: { type: 'integer', description: 'Relative y offset (with dx).' },
      duration_ms: { type: 'integer', description: 'Override movement duration; default scales with distance (~120–1400ms).' },
      instant: { type: 'boolean', description: 'Warp immediately with no human-like path (default false).' },
    },
    output: {
      schema: { type: 'object', additionalProperties: false, properties: { summary: { type: 'string', required: true } } },
      render: (_a, v) => [{ type: 'text', text: v.summary }],
    },
    timeoutMs: 30000,
    async execute(args) {
      const r = await backend.request({
        cmd: 'mouse_move', x: args.x, y: args.y, dx: args.dx, dy: args.dy,
        duration_ms: args.duration_ms, instant: args.instant,
      });
      return { summary: r.instant ? `pointer warped to (${r.to[0]},${r.to[1]})` : `moved (${r.from?.join(',')}) -> (${r.to.join(',')}) in ${r.duration_ms}ms, ${r.steps} steps` };
    },
  });

  // ---- desktop_click ---------------------------------------------------------
  reg({
    name: 'desktop_click',
    host: 'independent',
    description: 'Click like a human: moves along a natural curve, brief hover, variable press duration. Target by absolute screen x/y, by OCR text (fuzzy), or by element_id+shot_id from desktop_ocr/desktop_screenshot. Supports double-click, right/middle, and click-and-hold.',
    parameters: {
      x: { type: 'integer', description: 'Absolute screen x (with y).' },
      y: { type: 'integer', description: 'Absolute screen y (with x).' },
      text: { type: 'string', description: 'Click the best OCR text match on screen (captures fresh unless shot_id given).' },
      element_id: { type: 'integer', description: 'OCR element id from the referenced shot_id.' },
      shot_id: { type: 'string', description: 'Screenshot whose OCR elements/text to target.' },
      monitor: MONITOR_PARAM,
      button: { type: 'string', enum: ['left', 'right', 'middle', 'back', 'forward'], description: 'Default left.' },
      clicks: { type: 'integer', description: '1=single (default), 2=double.' },
      hold_ms: { type: 'integer', description: 'Hold the button this long before release (click-and-hold).' },
      no_move: { type: 'boolean', description: 'Click at the current pointer position without moving (x/y ignored).' },
    },
    output: {
      schema: { type: 'object', additionalProperties: false, properties: { summary: { type: 'string', required: true } } },
      render: (_a, v) => [{ type: 'text', text: v.summary }],
    },
    timeoutMs: 60000,
    async execute(args) {
      const r = await backend.request({
        cmd: 'click', x: args.x, y: args.y, text: args.text,
        element_id: args.element_id, shot_id: args.shot_id, monitor: args.monitor,
        button: args.button, clicks: args.clicks, hold_ms: args.hold_ms, no_move: args.no_move,
      });
      const mv = r.move ? ` (moved ${r.move.duration_ms}ms)` : '';
      return { summary: `${r.clicks}x ${r.button} click at (${r.pos.join(',')})${mv}` };
    },
  });

  // ---- desktop_drag -----------------------------------------------------------
  reg({
    name: 'desktop_drag',
    host: 'independent',
    description: 'Press, drag along a human-like path, and release. From absolute from_x/from_y (or the current pointer position) to to_x/to_y in screen pixels.',
    parameters: {
      from_x: { type: 'integer', description: 'Start screen x (with from_y); omit to start at the current pointer.' },
      from_y: { type: 'integer', description: 'Start screen y (with from_x).' },
      to_x: { type: 'integer', required: true, description: 'Destination screen x.' },
      to_y: { type: 'integer', required: true, description: 'Destination screen y.' },
      button: { type: 'string', enum: ['left', 'right', 'middle'], description: 'Default left.' },
      duration_ms: { type: 'integer', description: 'Drag duration (default ~900ms).' },
    },
    output: {
      schema: { type: 'object', additionalProperties: false, properties: { summary: { type: 'string', required: true } } },
      render: (_a, v) => [{ type: 'text', text: v.summary }],
    },
    timeoutMs: 60000,
    async execute(args) {
      const r = await backend.request({
        cmd: 'drag', from_x: args.from_x, from_y: args.from_y,
        to_x: args.to_x, to_y: args.to_y, button: args.button, duration_ms: args.duration_ms,
      });
      return { summary: `${r.button} drag (${r.drag.from.join(',')}) -> (${r.drag.to.join(',')}) in ${r.drag.duration_ms}ms` };
    },
  });

  // ---- desktop_scroll -----------------------------------------------------------
  reg({
    name: 'desktop_scroll',
    host: 'independent',
    description: 'Scroll the wheel in human-sized steps with pauses. Optionally move to x/y first so the scroll lands on the intended panel.',
    parameters: {
      direction: { type: 'string', enum: ['up', 'down', 'left', 'right'], required: true },
      amount: { type: 'integer', description: 'Wheel clicks (default 3; ~3 lines each).' },
      x: { type: 'integer', description: 'Move here first (with y).' },
      y: { type: 'integer', description: 'Move here first (with x).' },
    },
    output: {
      schema: { type: 'object', additionalProperties: false, properties: { summary: { type: 'string', required: true } } },
      render: (_a, v) => [{ type: 'text', text: v.summary }],
    },
    timeoutMs: 60000,
    async execute(args) {
      const r = await backend.request({ cmd: 'scroll', direction: args.direction, amount: args.amount, x: args.x, y: args.y });
      return { summary: `scrolled ${r.scrolled} ${r.clicks} wheel clicks` };
    },
  });

  // ---- desktop_type --------------------------------------------------------------
  reg({
    name: 'desktop_type',
    host: 'independent',
    description: 'Type literal text into the focused window with human cadence: per-key jitter, pauses after punctuation, occasional think-pauses. Unicode supported. Focus the target field first (desktop_click). Newlines press Enter; use desktop_key for shortcuts.',
    parameters: {
      text: { type: 'string', required: true, description: 'Exact text to type.' },
      wpm: { type: 'integer', description: 'Typing speed override; default random 320–520 WPM-equivalent.' },
    },
    output: {
      schema: { type: 'object', additionalProperties: false, properties: { summary: { type: 'string', required: true } } },
      render: (_a, v) => [{ type: 'text', text: v.summary }],
    },
    timeoutMs: 300000,
    async execute(args) {
      const r = await backend.request({ cmd: 'type', text: args.text, wpm: args.wpm }, Math.max(cfg.requestTimeoutMs, args.text.length * 250 + 15000));
      return { summary: `typed ${r.typed_chars} chars at ~${r.wpm} wpm` };
    },
  });

  // ---- desktop_key ------------------------------------------------------------------
  reg({
    name: 'desktop_key',
    host: 'independent',
    description: 'Press a key combination in the focused window, e.g. ["ctrl","shift","t"], ["alt","tab"], ["enter"], ["super"]. Modifiers held in order, released in reverse, with human timing. Names: enter tab escape backspace delete home end pageup pagedown up down left right space shift ctrl alt super f1–f12 printscreen menu volumeup mutedown next_track etc., or any single character.',
    parameters: {
      keys: {
        type: 'array', items: { type: 'string' }, required: true,
        description: 'Keys in press order, e.g. ["ctrl","c"]. A single string like "ctrl+c" also works.',
      },
    },
    output: {
      schema: { type: 'object', additionalProperties: false, properties: { summary: { type: 'string', required: true } } },
      render: (_a, v) => [{ type: 'text', text: v.summary }],
    },
    timeoutMs: 30000,
    async execute(args) {
      const r = await backend.request({ cmd: 'key', keys: args.keys });
      return { summary: `pressed ${r.keys.join('+')}` };
    },
  });

  // ---- desktop_windows ------------------------------------------------------------------
  reg({
    name: 'desktop_windows',
    host: 'independent',
    description: 'List visible windows with ids, titles, and screen geometry; activate one by id to bring it to the front (focus follows for keyboard input).',
    parameters: {
      activate: { type: 'string', description: 'Window id to bring to front instead of just listing.' },
    },
    output: {
      schema: { type: 'object', additionalProperties: false, properties: { summary: { type: 'string', required: true } } },
      render: (_a, v) => [{ type: 'text', text: v.summary }],
    },
    timeoutMs: 30000,
    isConcurrencySafe: (args) => !args.activate,
    async execute(args) {
      if (args.activate) {
        await backend.request({ cmd: 'activate_window', window_id: args.activate });
        const r = await backend.request({ cmd: 'status' });
        return { summary: `activated ${args.activate}; focus now: ${r.focused_window.title || '(unknown)'}` };
      }
      const r = await backend.request({ cmd: 'windows' });
      const rows = r.windows.map((w) => `[${w.id}] (${w.x},${w.y}) ${w.width}x${w.height} ${JSON.stringify(w.title)}`);
      return { summary: rows.join('\n') || '(no visible windows)' };
    },
  });

  // ---- guidance ---------------------------------------------------------------------------
}
