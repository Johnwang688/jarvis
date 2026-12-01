export declare function loadRustAnim(wasmUrl?: string | URL): Promise<unknown>;

export interface Preset {
  label?: string;
  name?: string;                    // animation, default "orb"
  params?: Record<string, number>;
  colors?: [string, string?];       // [core, rim]; color-a / color-b override
}
export declare const PRESETS: Record<string, Preset>;
export declare function registerPreset(key: string, def: Preset): void;
export declare function animationNames(): Promise<string[]>;

/** Effects the orb understands. Other animations may add their own. */
export type OrbEffect = 'pulse' | 'wave' | 'swirl' | 'scan' | 'scatter' | 'implode' | 'explode';

/** Numeric params the orb understands (default 1 unless noted). */
export interface OrbParams {
  speed?: number;      // 0..4, time scale for everything
  spin?: number;       // -5..5, whole-orb rotation
  drift?: number;      // 0..5, how fast rings slide past each other
  'particle-size'?: number; // 0.2..4 (the `size` attribute is the element's box size)
  scale?: number;      // 0.2..2, orb radius
  wander?: number;     // 0..2, how far it roams round the frame
  turbulence?: number; // 0..6, idle shimmer
  interact?: number;   // 0..4, pointer push strength
  brightness?: number; // 0.1..4
  count?: number;      // 12..5000, total particles (default 140, rebuilds)
  rings?: number;      // 1..12, intertwined rings (default 4, rebuilds)
  waviness?: number;   // 0..3, how far rings snake and weave
  thread?: number;     // 0..3, the faint line joining beads on a ring (0 = off)
  calm?: number;       // 1 = no idle motion (set automatically for reduced motion)
}

export declare class RustAnimElement extends HTMLElement {
  trigger(effect: OrbEffect | string): boolean;
  setParam(key: keyof OrbParams | string, value: number): void;
  setParams(params: OrbParams | Record<string, number>): void;
  setColor(slot: 0 | 1, hex: string): void;
  readonly running: boolean;
}

declare global {
  interface HTMLElementTagNameMap {
    'rust-anim': RustAnimElement;
  }
}
