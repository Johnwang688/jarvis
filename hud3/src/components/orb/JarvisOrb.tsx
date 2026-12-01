import { createElement, useCallback, useEffect, useLayoutEffect, useRef, useState, type ForwardedRef } from "react";
import { APPEARANCE_EVENT, DEFAULT_ACCENT, normHex } from "@hud/lib/appearance";
import type { RustAnimElement } from "../../vendor/rust-anim/js/rust-anim.js";
import { CanvasOrb } from "./CanvasOrb";

let rustReady: Promise<boolean> | undefined;
// Set once the wasm has loaded, so later orbs (each chat turn's) start as rust-anim with no fallback flash.
let rustLoaded = false;

async function loadOrb(): Promise<boolean> {
  try {
    if (typeof WebAssembly === "undefined" || typeof WebGL2RenderingContext === "undefined") return false;
    const probe = document.createElement("canvas").getContext("webgl2");
    if (!probe) return false;
    probe.getExtension("WEBGL_lose_context")?.loseContext();
    const [{ loadRustAnim }, { default: wasmUrl }] = await Promise.all([
      import("../../vendor/rust-anim/js/rust-anim.js"),
      import("../../vendor/rust-anim/pkg/rust_anim_bg.wasm?url"),
    ]);
    await loadRustAnim(wasmUrl);
    rustLoaded = true;
    return true;
  } catch {
    return false;
  }
}

function paleTint(hex: string): string {
  return "#" + [1, 3, 5].map((i) => {
    const channel = parseInt(hex.slice(i, i + 2), 16);
    return Math.round((channel + 255) / 2).toString(16);
  }).join("");
}

export function JarvisOrb({ size, thinking = false, orbRef, id }: {
  size: number;
  thinking?: boolean;
  orbRef?: ForwardedRef<RustAnimElement>;
  id?: string;
}) {
  const [rust, setRust] = useState(rustLoaded);
  const element = useRef<RustAnimElement | null>(null);
  const attach = useCallback((orb: RustAnimElement | null) => {
    element.current = orb;
    if (typeof orbRef === "function") orbRef(orb);
    else if (orbRef) orbRef.current = orb;
  }, [orbRef]);

  useEffect(() => {
    let mounted = true;
    (rustReady ??= loadOrb()).then((ready) => {
      if (mounted && ready) setRust(true);
    });
    return () => { mounted = false; };
  }, []);

  useLayoutEffect(() => {
    const orb = element.current;
    if (!orb) return;
    const recolour = () => {
      const accent = normHex(getComputedStyle(document.documentElement).getPropertyValue("--accent").trim()) ?? DEFAULT_ACCENT;
      orb.setAttribute("color-a", paleTint(accent));
      orb.setAttribute("color-b", accent);
    };
    const fallback = () => setRust(false);
    recolour();
    orb.addEventListener("error", fallback);
    window.addEventListener(APPEARANCE_EVENT, recolour);
    window.addEventListener("storage", recolour);
    return () => {
      orb.removeEventListener("error", fallback);
      window.removeEventListener(APPEARANCE_EVENT, recolour);
      window.removeEventListener("storage", recolour);
    };
  }, [rust]);

  return (
    <div className="agent-orb" id={id} style={{ width: size, height: size }} aria-hidden="true"
      data-orb={rust ? undefined : "fallback"}>
      {rust ? createElement("rust-anim", {
        ref: attach,
        "data-orb": "rust",
        name: "orb",
        size,
        scale: 1.35,
        "particle-size": 1.7,
        brightness: 1.4,
        wander: 0,
        interact: 0,
        speed: thinking ? 2 : undefined,
        turbulence: thinking ? 3 : undefined,
      }) : <CanvasOrb />}
    </div>
  );
}
