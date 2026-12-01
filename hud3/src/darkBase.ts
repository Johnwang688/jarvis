// The v3 window's darker base (hud3.css, :root[data-hud3-window]) must survive v2's appearance code.
// applyAppearance writes every colour inline once the owner changes any of them, including the old
// default base, and an inline value beats the stylesheet. When the inline base is still that default,
// drop it (and --bg-0, which mirrors it) so hud3.css paints; a base the owner chose stays.
import { DEFAULT_COLOURS } from "@hud/lib/appearance";

const BASE_PROPS = ["--base", "--bg-0"] as const;

export function keepDarkBase(root: HTMLElement = document.documentElement): void {
  if (!root.hasAttribute("data-hud3-window")) return;
  if (root.style.getPropertyValue("--base").trim().toLowerCase() !== DEFAULT_COLOURS.base.toLowerCase()) return;
  for (const prop of BASE_PROPS) root.style.removeProperty(prop);
}

/** Applies now and after every later inline style change. Returns the uninstaller. */
export function installDarkBase(root: HTMLElement = document.documentElement): () => void {
  keepDarkBase(root);
  if (typeof MutationObserver === "undefined") return () => {};
  const observer = new MutationObserver(() => keepDarkBase(root));
  observer.observe(root, { attributes: true, attributeFilter: ["style"] });
  return () => observer.disconnect();
}
