// Acceptance tests for HUD rework F1 (plan docs/plans/2026-12-01-hud3-rework-plan.md, P0 + P1).
// Written by the lead before the build. The implementer may not edit this file.
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  EFFECT_MS,
  IMPLODE_MS,
  THINKING_EFFECTS,
  useThinkingOrb,
  type ThinkingPhase,
} from "../src/components/orb/thinkingOrb";
import { JarvisOrb } from "../src/components/orb/JarvisOrb";

let box: HTMLElement;
let root: Root;
let phase: ThinkingPhase | undefined;
const trigger = vi.fn<(effect: string) => void>();

function Probe({ thinking, reduced = false }: { thinking: boolean; reduced?: boolean }) {
  phase = useThinkingOrb(thinking, trigger, reduced);
  return null;
}

function show(thinking: boolean, reduced = false) {
  act(() => root.render(<Probe thinking={thinking} reduced={reduced} />));
}

function advance(ms: number) {
  act(() => { vi.advanceTimersByTime(ms); });
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  trigger.mockReset();
  phase = undefined;
  box = document.body.appendChild(document.createElement("div"));
  root = createRoot(box);
});

afterEach(() => {
  act(() => root.unmount());
  box.remove();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("thinking orb timing", () => {
  it("pins the owner's tweak: four distinct movements, then implode", () => {
    expect([...THINKING_EFFECTS]).toEqual(["swirl", "wave", "scan", "pulse"]);
    expect(EFFECT_MS).toBeGreaterThanOrEqual(1000);
    expect(EFFECT_MS).toBeLessThanOrEqual(2500);
    expect(IMPLODE_MS).toBeGreaterThanOrEqual(400);
    expect(IMPLODE_MS).toBeLessThanOrEqual(1200);
  });

  it("starts hidden and triggers nothing while not thinking", () => {
    show(false);
    advance(EFFECT_MS * 5);
    expect(phase).toBe("hidden");
    expect(trigger).not.toHaveBeenCalled();
  });

  it("cycles the movements in order while thinking", () => {
    show(true);
    expect(phase).toBe("thinking");
    advance(EFFECT_MS * 6);
    expect(trigger.mock.calls.map(([effect]) => effect))
      .toEqual(["swirl", "wave", "scan", "pulse", "swirl", "wave"]);
  });

  it("implodes once when thinking ends, then hides", () => {
    show(true);
    advance(EFFECT_MS);
    trigger.mockClear();
    show(false);
    expect(phase).toBe("imploding");
    expect(trigger.mock.calls).toEqual([["implode"]]);
    advance(IMPLODE_MS - 1);
    expect(phase).toBe("imploding");
    advance(1);
    expect(phase).toBe("hidden");
    advance(EFFECT_MS * 4);
    expect(trigger.mock.calls).toEqual([["implode"]]);
  });

  it("goes back to thinking if a new turn starts mid-implode", () => {
    show(true);
    show(false);
    advance(IMPLODE_MS / 2);
    show(true);
    expect(phase).toBe("thinking");
    advance(IMPLODE_MS);
    expect(phase).toBe("thinking");
  });

  it("under reduced motion: no movements, no implode, hides at once", () => {
    show(true, true);
    expect(phase).toBe("thinking");
    advance(EFFECT_MS * 4);
    show(false, true);
    expect(phase).toBe("hidden");
    expect(trigger).not.toHaveBeenCalled();
  });

  it("triggers nothing after unmount", () => {
    show(true);
    act(() => root.unmount());
    root = createRoot(box);
    advance(EFFECT_MS * 4);
    expect(trigger).not.toHaveBeenCalled();
  });
});

describe("JarvisOrb", () => {
  it("falls back to the canvas orb where WebGL2 is missing (jsdom)", () => {
    act(() => root.render(<JarvisOrb size={56} />));
    expect(box.querySelector('[data-orb="fallback"]')).not.toBeNull();
    expect(box.querySelector('[data-orb="rust"]')).toBeNull();
  });
});

describe("dark tokens", () => {
  it("overrides --text in hud3.css with a soft white, never pure white", () => {
    const css = readFileSync(resolve(__dirname, "../src/hud3.css"), "utf8");
    const values = [...css.matchAll(/--text:\s*([^;]+);/g)].map((m) => m[1].trim().toLowerCase());
    expect(values.length).toBeGreaterThan(0);
    for (const value of values) {
      expect(["#fff", "#ffffff", "white", "rgb(255, 255, 255)", "rgb(255,255,255)"]).not.toContain(value);
    }
  });
});
