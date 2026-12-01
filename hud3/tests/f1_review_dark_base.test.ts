// Verifier counterexample (F1 review 1, MEDIUM), rewritten by the lead with the same intent: an owner
// who saved only a custom accent still gets the v3 dark base, and a base the owner chose still wins.
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { afterEach, beforeEach, expect, it } from "vitest";
import { APPEARANCE_EVENT, APPEARANCE_KEY, resolveColours } from "@hud/lib/appearance";
import { installAppearance } from "@hud/lib/appearanceApply";
import { installDarkBase } from "../src/darkBase";

const root = document.documentElement;
let sheet: HTMLStyleElement;
let cleanups: (() => void)[] = [];

beforeEach(() => {
  root.setAttribute("data-hud3-window", "");
  sheet = document.createElement("style");
  sheet.textContent = readFileSync(resolve(__dirname, "../src/hud3.css"), "utf8");
  document.head.append(sheet);
});

afterEach(() => {
  for (const undo of cleanups) undo();
  cleanups = [];
  localStorage.removeItem(APPEARANCE_KEY);
  root.removeAttribute("data-hud3-window");
  root.removeAttribute("style");
  sheet.remove();
});

const install = () => { cleanups.push(installAppearance(), installDarkBase()); };
const settle = () => new Promise((done) => setTimeout(done, 0));

it("keeps the v3 dark base when the owner has saved only a custom accent", async () => {
  localStorage.setItem(APPEARANCE_KEY, JSON.stringify({ accent: "#f4b650" }));
  install();
  const style = getComputedStyle(root);
  expect(style.getPropertyValue("--accent").trim()).toBe("#f4b650");
  expect(style.getPropertyValue("--base").trim()).toBe("#020509");
  expect(style.getPropertyValue("--bg-0").trim()).toBe("#020509");

  localStorage.setItem(APPEARANCE_KEY, JSON.stringify({ accent: "#78d8a3" }));
  window.dispatchEvent(new Event(APPEARANCE_EVENT));
  await settle();
  expect(getComputedStyle(root).getPropertyValue("--accent").trim()).toBe("#78d8a3");
  expect(getComputedStyle(root).getPropertyValue("--base").trim()).toBe("#020509");
});

it("lets a base colour the owner chose win", () => {
  localStorage.setItem(APPEARANCE_KEY, JSON.stringify({ base: "#101820" }));
  install();
  const chosen = resolveColours({ base: "#101820" }).base;
  expect(chosen).not.toBe("#020509");
  expect(getComputedStyle(root).getPropertyValue("--base").trim()).toBe(chosen);
});
