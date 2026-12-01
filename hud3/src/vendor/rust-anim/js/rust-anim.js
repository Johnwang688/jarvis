// <rust-anim> — runs a Rust/WebGL2 animation from rust-anim's wasm build.
//
//   <script type="module" src="/js/rust-anim.js"></script>
//   <rust-anim name="orb" speed="1.2" color-a="#cfe3ff" style="height:480px"></rust-anim>
//
// Any numeric attribute is passed to the animation's set_param. Reserved
// attributes: name, preset, size, color-a, color-b, paused, motion, wasm-url.
// `size` makes the element a square of that size (number = px, or any CSS
// length); without it the element fills its width at 1:1, or your own CSS.
// `preset="swarm"` applies a named setup from presets.js first; attributes on
// the element override it (so color-a / color-b recolour a preset).
// Methods: trigger(effect), setParam(key, value), setParams(obj), setColor(slot, hex).
// trigger() calls made before the wasm has loaded are queued and play on start.
// Events: "ready" (detail: {name}), "error" (detail: Error).

import init, { Animation } from '../pkg/rust_anim.js';
import { PRESETS, registerPreset } from './presets.js';

export { PRESETS, registerPreset };

let ready = null;

/** Load the wasm once per page. Pass a URL if the .wasm is served elsewhere. */
export function loadRustAnim(wasmUrl) {
  ready ??= init(wasmUrl ? { module_or_path: wasmUrl } : undefined);
  return ready;
}

/** Names of the animations in this build. */
export async function animationNames() {
  await loadRustAnim();
  return Animation.names();
}

const RESERVED = new Set([
  'name', 'preset', 'size', 'color-a', 'color-b', 'paused', 'motion', 'wasm-url',
  'class', 'style', 'id', 'role', 'tabindex', 'title', 'slot', 'part', 'hidden',
]);
const COLOR_SLOTS = { 'color-a': 0, 'color-b': 1 };
const MAX_DPR = 2;

function hexToRgb(hex) {
  const m = /^#?([0-9a-f]{3}|[0-9a-f]{6})$/i.exec(String(hex).trim());
  if (!m) return null;
  let h = m[1];
  if (h.length === 3) h = [...h].map((c) => c + c).join('');
  const n = parseInt(h, 16);
  return [((n >> 16) & 255) / 255, ((n >> 8) & 255) / 255, (n & 255) / 255];
}

const template = document.createElement('template');
template.innerHTML = `
<style>
  :host { display: block; position: relative; width: 100%; aspect-ratio: 1 / 1; contain: layout paint; }
  :host([size]) { width: var(--rust-anim-size); height: var(--rust-anim-size); aspect-ratio: auto; }
  :host([hidden]) { display: none; }
  canvas { position: absolute; inset: 0; width: 100%; height: 100%; display: block; touch-action: none; }
</style>
<canvas part="canvas"></canvas>`;

export class RustAnimElement extends HTMLElement {
  #canvas;
  #anim = null;
  #gen = 0;
  #raf = 0;
  #t0 = 0;
  #last = 0;
  #onScreen = true;
  #cleanup = [];
  #pending = [];

  constructor() {
    super();
    this.attachShadow({ mode: 'open' }).appendChild(template.content.cloneNode(true));
    this.#canvas = this.shadowRoot.querySelector('canvas');
  }

  // `size` is layout, so it applies straight away, before the wasm loads.
  static observedAttributes = ['size'];

  attributeChangedCallback(name, _old, value) {
    if (name !== 'size') return;
    if (value == null || value.trim() === '') {
      this.style.removeProperty('--rust-anim-size');
    } else {
      const n = Number(value);
      this.style.setProperty('--rust-anim-size', Number.isFinite(n) ? `${n}px` : value.trim());
    }
  }

  connectedCallback() {
    this.#start();
  }

  disconnectedCallback() {
    this.#stop();
  }

  /** Fire a one-shot effect by name (e.g. "pulse"). Returns false if unknown.
   *  Before the animation has started, the call is queued and returns true. */
  trigger(effect) {
    if (this.#anim) return this.#anim.trigger(effect);
    if (this.#pending.length < 8) this.#pending.push(effect);
    return true;
  }

  setParam(key, value) {
    this.#anim?.set_param(key, Number(value));
  }

  setParams(obj) {
    for (const [k, v] of Object.entries(obj ?? {})) this.setParam(k, v);
  }

  setColor(slot, hex) {
    const rgb = hexToRgb(hex);
    if (rgb) this.#anim?.set_color(slot, ...rgb);
  }

  get running() {
    return this.#anim !== null;
  }

  // ---------------------------------------------------------------------

  async #start() {
    const gen = ++this.#gen;
    try {
      await loadRustAnim(this.getAttribute('wasm-url') || undefined);
    } catch (err) {
      this.#fail(err);
      return;
    }
    if (gen !== this.#gen || !this.isConnected) return;

    try {
      this.#anim = Animation.create(this.#animName(), this.#canvas);
    } catch (err) {
      this.#fail(err);
      return;
    }

    this.#applyAll();
    this.#watchMotionPreference();
    this.#watchSize();
    this.#watchVisibility();
    this.#watchPointer();
    this.#watchAttributes();
    this.#watchContext();

    this.#t0 = this.#last = performance.now();
    this.#schedule();
    for (const effect of this.#pending.splice(0)) this.#anim.trigger(effect);
    this.dispatchEvent(new CustomEvent('ready', { detail: { name: this.#animName() } }));
  }

  #preset() {
    const key = this.getAttribute('preset');
    if (key && !PRESETS[key]) console.warn(`[rust-anim] unknown preset "${key}"`);
    return key ? PRESETS[key] : undefined;
  }

  #animName() {
    return this.getAttribute('name') || this.#preset()?.name || 'orb';
  }

  /** Preset first, then the element's own attributes on top. */
  #applyAll() {
    const preset = this.#preset();
    if (preset) {
      for (const [k, v] of Object.entries(preset.params ?? {})) this.#anim.set_param(k, Number(v));
      preset.colors?.forEach((hex, slot) => this.setColor(slot, hex));
    }
    for (const attr of this.getAttributeNames()) this.#applyAttr(attr);
  }

  #stop() {
    this.#gen++;
    cancelAnimationFrame(this.#raf);
    this.#raf = 0;
    for (const fn of this.#cleanup.splice(0)) fn();
    if (this.#anim) {
      this.#anim.destroy();
      this.#anim = null;
    }
  }

  #restart() {
    this.#stop();
    if (this.isConnected) this.#start();
  }

  #fail(err) {
    const error = err instanceof Error ? err : new Error(String(err));
    console.error('[rust-anim]', error);
    this.dispatchEvent(new CustomEvent('error', { detail: error }));
  }

  #schedule() {
    if (!this.#raf && this.#anim) this.#raf = requestAnimationFrame(this.#tick);
  }

  #tick = (now) => {
    this.#raf = 0;
    if (!this.#anim) return;
    const paused = this.hasAttribute('paused') || !this.#onScreen || document.hidden;
    if (paused) {
      this.#last = now;
      return; // resumed by the observers below
    }
    const dt = Math.min((now - this.#last) / 1000, 1 / 20);
    this.#last = now;
    this.#anim.frame((now - this.#t0) / 1000, dt);
    this.#schedule();
  };

  #applyAttr(attr) {
    if (!this.#anim) return;
    if (attr in COLOR_SLOTS) {
      const value = this.getAttribute(attr);
      if (value) this.setColor(COLOR_SLOTS[attr], value);
      return;
    }
    if (attr === 'paused') {
      this.#last = performance.now();
      this.#schedule();
      return;
    }
    if (RESERVED.has(attr) || attr.startsWith('data-') || attr.startsWith('aria-')) return;
    const value = Number(this.getAttribute(attr));
    if (Number.isFinite(value)) this.#anim.set_param(attr, value);
  }

  #watchAttributes() {
    const mo = new MutationObserver((records) => {
      for (const r of records) {
        // A new preset starts from a clean animation, so values from the old
        // one don't linger.
        // Removing a param falls back to the preset or default value, which a
        // clean start gives for free.
        const attr = r.attributeName;
        const removedParam = !this.hasAttribute(attr) && !RESERVED.has(attr) &&
          !attr.startsWith('data-') && !attr.startsWith('aria-');
        if (attr === 'name' || attr === 'wasm-url' || attr === 'preset' || removedParam) {
          this.#restart();
          return;
        }
        this.#applyAttr(r.attributeName);
      }
    });
    mo.observe(this, { attributes: true });
    this.#cleanup.push(() => mo.disconnect());
  }

  #watchSize() {
    const canvas = this.#canvas;
    const apply = (w, h) => {
      w = Math.max(1, Math.round(w));
      h = Math.max(1, Math.round(h));
      if (canvas.width !== w || canvas.height !== h) {
        canvas.width = w;
        canvas.height = h;
      }
      this.#anim?.resize(w, h, Math.min(devicePixelRatio || 1, MAX_DPR));
    };
    const ro = new ResizeObserver(([entry]) => {
      const dpr = Math.min(devicePixelRatio || 1, MAX_DPR);
      const box = entry.devicePixelContentBoxSize?.[0];
      if (box && dpr === (devicePixelRatio || 1)) apply(box.inlineSize, box.blockSize);
      else apply(entry.contentRect.width * dpr, entry.contentRect.height * dpr);
    });
    try {
      ro.observe(canvas, { box: 'device-pixel-content-box' });
    } catch {
      ro.observe(canvas);
    }
    const rect = canvas.getBoundingClientRect();
    const dpr = Math.min(devicePixelRatio || 1, MAX_DPR);
    apply(rect.width * dpr, rect.height * dpr);
    this.#cleanup.push(() => ro.disconnect());
  }

  #watchVisibility() {
    const io = new IntersectionObserver(([entry]) => {
      this.#onScreen = entry.isIntersecting;
      if (this.#onScreen) this.#schedule();
    });
    io.observe(this);
    const onVis = () => !document.hidden && this.#schedule();
    document.addEventListener('visibilitychange', onVis);
    this.#cleanup.push(() => {
      io.disconnect();
      document.removeEventListener('visibilitychange', onVis);
    });
  }

  #watchMotionPreference() {
    const mq = matchMedia('(prefers-reduced-motion: reduce)');
    const apply = () => {
      const calm = mq.matches && this.getAttribute('motion') !== 'full';
      this.#anim?.set_param('calm', calm ? 1 : 0);
    };
    apply();
    mq.addEventListener('change', apply);
    this.#cleanup.push(() => mq.removeEventListener('change', apply));
  }

  #watchPointer() {
    const canvas = this.#canvas;
    const send = (e, inside, pressed) => {
      const r = canvas.getBoundingClientRect();
      const x = ((e.clientX - r.left) / r.width) * 2 - 1;
      const y = 1 - ((e.clientY - r.top) / r.height) * 2;
      this.#anim?.pointer(x, y, inside, pressed);
    };
    const move = (e) => send(e, true, false);
    const down = (e) => send(e, true, true);
    const leave = (e) => send(e, false, false);
    canvas.addEventListener('pointermove', move);
    canvas.addEventListener('pointerdown', down);
    canvas.addEventListener('pointerleave', leave);
    canvas.addEventListener('pointercancel', leave);
    this.#cleanup.push(() => {
      canvas.removeEventListener('pointermove', move);
      canvas.removeEventListener('pointerdown', down);
      canvas.removeEventListener('pointerleave', leave);
      canvas.removeEventListener('pointercancel', leave);
    });
  }

  #watchContext() {
    const canvas = this.#canvas;
    const lost = (e) => {
      e.preventDefault();
      cancelAnimationFrame(this.#raf);
      this.#raf = 0;
    };
    const restored = () => this.#restart();
    canvas.addEventListener('webglcontextlost', lost);
    canvas.addEventListener('webglcontextrestored', restored);
    this.#cleanup.push(() => {
      canvas.removeEventListener('webglcontextlost', lost);
      canvas.removeEventListener('webglcontextrestored', restored);
    });
  }
}

if (!customElements.get('rust-anim')) customElements.define('rust-anim', RustAnimElement);
