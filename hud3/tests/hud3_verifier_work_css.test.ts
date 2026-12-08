import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { afterEach, beforeEach, expect, it } from "vitest";
import { calc } from "@csstools/css-calc";

const css = readFileSync(resolve(__dirname, "../src/hud3.css"), "utf8");

let sheet: HTMLStyleElement;
let box: HTMLDivElement;

beforeEach(() => {
  sheet = document.head.appendChild(document.createElement("style"));
  sheet.textContent = css;
  box = document.body.appendChild(document.createElement("div"));
});

afterEach(() => {
  sheet.remove();
  box.remove();
  document.documentElement.removeAttribute("data-hud3-window");
});

it("leaves room for Briefs when the two-column window is short and no approval is open", () => {
  document.documentElement.setAttribute("data-hud3-window", "");
  box.innerHTML = '<div class="agent-side"><section class="agent-feed">Briefs</section></div>';
  const cap = getComputedStyle(box.querySelector(".agent-feed")!).maxHeight;
  // jsdom has no layout. Resolve the CSS cap against a 260px side column.
  const resolved = calc(cap.replace(/([\d.]+)%/g, (_, percent) => `${Number(percent) * 2.6}px`));
  const height = cap === "none" ? Infinity : Math.max(0, Number.parseFloat(resolved));
  expect(height, `${cap} resolved to ${resolved}`).toBeGreaterThanOrEqual(48);
});

it("lets a generated branch name wrap inside a narrow Work detail", () => {
  document.documentElement.setAttribute("data-hud3-window", "");
  box.innerHTML = `<section class="agent-panel work-panel" data-panel="work"><dl class="work-facts">
    <dt>Branch</dt><dd><code>jarvis/review-the-example-project-change-list-abcd</code></dd></dl></section>`;
  expect(getComputedStyle(box.querySelector("code")!).whiteSpace).not.toBe("nowrap");
});

it("preserves inline wrapping in the phone Work empty state", () => {
  box.innerHTML = `<section class="agent-panel work-panel" data-panel="t3">
    <p>No projects registered. Use <code>jarvis work add</code>.</p></section>`;
  expect(getComputedStyle(box.querySelector("code")!).whiteSpace).not.toBe("nowrap");
});
