import { useEffect, type RefObject } from "react";
import "./glass/liquid-glass.js";

// The theme's #aurora washes (hud/src/theme.css), bottom layer first:
// [token, width radius, height radius, centre x, centre y, fade stop], all as fractions.
const WASHES = [
  ["--wash-3", 0.80, 0.70, 0.52, 1.04, 0.72],
  ["--wash-2", 0.65, 0.60, 0.92, 0.18, 0.70],
  ["--wash-1", 0.75, 0.65, 0.10, 0.06, 0.70],
] as const;

function clearOf(ctx: CanvasRenderingContext2D, color: string): string {
  ctx.fillStyle = color;
  const parsed = ctx.fillStyle;
  const hex = /^#([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})$/i.exec(parsed);
  if (hex) return `rgba(${hex.slice(1).map((part) => parseInt(part, 16)).join(", ")}, 0)`;
  return parsed.replace(/rgba?\(([^,]+),([^,]+),([^,)]+).*$/, "rgba($1,$2,$3, 0)");
}

// WebGL cannot read the DOM, so the glass refracts this painted copy of the aurora.
export function paintAurora(width: number, height: number, dpr: number): HTMLCanvasElement {
  const canvas = document.createElement("canvas");
  canvas.width = Math.round(width * dpr);
  canvas.height = Math.round(height * dpr);
  const ctx = canvas.getContext("2d");
  if (!ctx) return canvas;
  const css = getComputedStyle(document.documentElement);
  ctx.scale(dpr, dpr);
  ctx.fillStyle = css.getPropertyValue("--base").trim() || "#0a1116";
  ctx.fillRect(0, 0, width, height);
  for (const [token, rx, ry, cx, cy, stop] of WASHES) {
    const color = css.getPropertyValue(token).trim();
    if (!color) continue;
    // A CSS radial-gradient ellipse: a unit circle scaled to its two radii.
    ctx.save();
    ctx.translate(cx * width, cy * height);
    ctx.scale(rx * width, ry * height);
    const gradient = ctx.createRadialGradient(0, 0, 0, 0, 0, 1);
    gradient.addColorStop(0, color);
    // Fade to the same colour at zero alpha; a transparent black stop would darken the edge.
    gradient.addColorStop(stop, clearOf(ctx, color));
    ctx.fillStyle = gradient;
    ctx.fillRect(-1, -1, 2, 2);
    ctx.restore();
  }
  return canvas;
}

const PLAIN = "(prefers-reduced-transparency: reduce), (prefers-contrast: more)";

// Mounts real liquid glass on the stage's [data-glass] elements. Where WebGL is missing,
// or the owner asks for less transparency or more contrast, the theme's panes stay; a
// change to either setting while the app is open takes effect at once.
export function useLiquidGlass(stage: RefObject<HTMLElement>) {
  useEffect(() => {
    const element = stage.current;
    const engine = window.LiquidGlass;
    if (!element || !engine || typeof WebGLRenderingContext === "undefined") return;
    const plain = typeof matchMedia === "function" ? matchMedia(PLAIN) : undefined;
    let glass: ReturnType<typeof engine.mount> | undefined;
    const apply = () => {
      glass?.destroy();
      glass = undefined;
      if (plain?.matches) return;
      // orbit: false keeps the light still when no finger is down, so an idle screen does no frame
      // work. fixed: the canvas covers the viewport, so a stage that scrolls (the sign-in screen on a
      // short viewport) keeps its glass under its panels. fallback: false hands a lost WebGL context
      // back to the theme's panes instead of a 2D copy that repaints every frame.
      const mounted = engine.mount(element, {
        background: paintAurora, light: "pointer", orbit: false, drag: false, maxDpr: 2, specPow: 220,
        fixed: true, fallback: false,
      });
      if (mounted.webgl) glass = mounted;
      else mounted.destroy();
    };
    apply();
    plain?.addEventListener("change", apply);
    return () => {
      plain?.removeEventListener("change", apply);
      glass?.destroy();
    };
  }, [stage]);
}
