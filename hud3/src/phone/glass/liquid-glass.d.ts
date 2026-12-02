// Types for the parts of the vendored liquid-glass.js engine the phone uses.
export interface LiquidGlassHandle {
  readonly webgl: boolean;
  destroy(): void;
}

export type LiquidGlassBackground = (width: number, height: number, dpr: number) => HTMLCanvasElement;

export interface LiquidGlassOptions {
  background?: LiquidGlassBackground;
  light?: "pointer" | "orbit" | "static";
  orbit?: boolean;
  drag?: boolean;
  maxDpr?: number;
  tint?: number;
  specPow?: number;
  fixed?: boolean;
  fallback?: boolean;
}

declare global {
  interface Window {
    LiquidGlass?: { mount(stage: HTMLElement, options?: LiquidGlassOptions): LiquidGlassHandle };
  }
}
