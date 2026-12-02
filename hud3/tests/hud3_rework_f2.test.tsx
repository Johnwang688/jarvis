// Acceptance tests for HUD rework F2, the shell (plan P2, direction B).
// Written by the lead before the build. The implementer may not edit this file.
// Contract: App has a tablist (Work, Vault, Skills, Cron), one view at a time
// ([data-panel="work"|"vault"|"skills"|"cron"]), a right column with
// [data-panel="briefs"] and [data-panel="chat"], a Voice button that opens
// [data-panel="voice"] as a popover, and a "need you" button. The Work view's
// root carries data-filter="all" | "needs-you".
import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "../src/App";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const STATUS = { service: "jarvis-agentd", version: "v3", pid: 4242, started_at: "2026-11-24T05:00:00+00:00", uptime_s: 61, data_dir: "/x/v3", jobs: {} };
const thread = (id: string, extra: object) => ({ thread_id: id, project: "demo", title: `Thread ${id}`, status: "running", waiting_on_owner: false, started_at: 1, updated_at: 2, ...extra });
const WORK = { projects: [{ name: "demo" }], threads: [
  thread("t1", { status: "completed", waiting_on_owner: true }),
  thread("t2", { status: "waiting", waiting_on_owner: true, message: true }),
  thread("t3", {}),
] };
const brief = (id: string, kind: string) => ({ id, kind, rank: 2, due: null, ask: `Ask ${id}`, why_now: "Because.", recommend: null, options: [], default: kind === "decision" ? { action: "not_now", at: null } : null, context: [], state: "open", feedback: [] });
const FEED = { briefs: [brief("b1", "decision"), brief("b2", "news")], recent: [] };
const CHAT = { state: "idle", session_id: "sample", seq: 0, history: [], draft: "", tools: [] };

let root: Root; let box: HTMLElement; let calls: string[];
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
function answer(url: string): Response {
  if (url === "/v3/status") return json(STATUS);
  if (url === "/v3/owner/work") return json(WORK);
  if (url === "/v3/owner/feed") return json(FEED);
  if (url === "/v3/owner/chat") return json(CHAT);
  if (url === "/v3/owner/approvals") return json({ approvals: [] });
  return json({ error: "not in this fixture" }, 503);
}
beforeEach(() => {
  vi.useFakeTimers();
  calls = [];
  try { sessionStorage.clear(); } catch { /* ignore */ }
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => { const url = String(input instanceof Request ? input.url : input); calls.push(url); return answer(url); }));
  box = document.createElement("div"); document.body.append(box);
});
afterEach(() => { act(() => root.unmount()); box.remove(); vi.useRealTimers(); vi.unstubAllGlobals(); });
const settle = async () => { for (let i = 0; i < 4; i++) await act(async () => { await vi.advanceTimersByTimeAsync(0); }); };
const mount = async () => { root = createRoot(box); await act(async () => { root.render(createElement(App)); }); await settle(); };
const panel = (id: string) => box.querySelector<HTMLElement>(`[data-panel="${id}"]`);
const tabs = () => [...box.querySelectorAll<HTMLElement>('[role="tablist"] [role="tab"]')];
const tab = (name: string) => tabs().find((t) => t.textContent?.trim() === name)!;
const click = async (el: HTMLElement) => { await act(async () => { el.click(); }); await settle(); };
const views = () => ["work", "vault", "skills", "cron"].filter((id) => panel(id));

describe("HUD rework shell", () => {
  it("has four tabs in order, Work selected, and one view at a time", async () => {
    await mount();
    expect(tabs().map((t) => t.textContent?.trim())).toEqual(["Work", "Vault", "Skills", "Cron"]);
    expect(tab("Work").getAttribute("aria-selected")).toBe("true");
    expect(views()).toEqual(["work"]);
    for (const [name, id] of [["Vault", "vault"], ["Skills", "skills"], ["Cron", "cron"], ["Work", "work"]] as const) {
      await click(tab(name));
      expect(tab(name).getAttribute("aria-selected")).toBe("true");
      expect(views()).toEqual([id]);
    }
  });

  it("keeps Briefs and chat on every tab, and has no rail or placeholders", async () => {
    await mount();
    for (const name of ["Work", "Vault", "Skills", "Cron"]) {
      await click(tab(name));
      expect(panel("briefs")).not.toBeNull();
      expect(panel("chat")).not.toBeNull();
    }
    expect(panel("briefs")!.querySelector("h2")?.textContent).toBe("Briefs");
    expect(panel("t3")).toBeNull();
    expect(box.querySelector(".agent-rail")).toBeNull();
    expect(box.textContent).not.toMatch(/will appear here/);
  });

  it("moves between tabs with the arrow keys", async () => {
    await mount();
    await act(async () => { tab("Work").dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true })); });
    await settle();
    expect(tab("Vault").getAttribute("aria-selected")).toBe("true");
    expect(views()).toEqual(["vault"]);
  });

  it("remembers the tab across a reload", async () => {
    await mount();
    await click(tab("Skills"));
    act(() => root.unmount());
    await mount();
    expect(tab("Skills").getAttribute("aria-selected")).toBe("true");
  });

  it("counts waiting threads (not message threads) plus open decision briefs", async () => {
    await mount();
    const needs = [...box.querySelectorAll<HTMLElement>("button")].find((b) => /need you/i.test(b.textContent ?? ""));
    expect(needs?.textContent).toMatch(/\b2 need you\b/i);
    await click(tab("Vault"));
    await click(needs!);
    expect(tab("Work").getAttribute("aria-selected")).toBe("true");
    expect(panel("work")!.dataset.filter).toBe("needs-you");
  });

  it("opens Voice as a popover only on request, and closes it with Escape", async () => {
    await mount();
    expect(panel("voice")).toBeNull();
    expect(calls).not.toContain("/v3/owner/voice");
    const voice = [...box.querySelectorAll<HTMLElement>("button")].find((b) => /voice/i.test(b.textContent ?? ""))!;
    expect(voice.getAttribute("aria-expanded")).toBe("false");
    await click(voice);
    expect(voice.getAttribute("aria-expanded")).toBe("true");
    expect(panel("voice")).not.toBeNull();
    await act(async () => { document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); });
    await settle();
    expect(panel("voice")).toBeNull();
    expect(voice.getAttribute("aria-expanded")).toBe("false");
  });

  it("never takes the keyboard on load", async () => {
    const field = document.body.appendChild(document.createElement("input"));
    field.focus();
    await mount();
    expect(document.activeElement).toBe(field);
    field.remove();
  });
});
