// Acceptance tests for HUD rework F4: the Vault view (browse, edit, archive) and the Skills view
// (plan P5, P6, P7). Written by the lead before the build. The implementer may not edit this file.
// Contract: VaultView() and SkillsView() (F2's slots) with
//   - vault rows [data-ref="<ref>"], kind filter buttons by label, input[type="search"];
//   - the entry detail in [data-entry]; buttons "Edit", "Save", "Cancel", "Archive…" and, to confirm, "Archive";
//   - textarea[name="body"] while editing; select[name="replaced_by"] in the archive confirmation;
//   - skill rows [data-skill="<name>"] and the selected skill's text in [data-skill-text].
import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { VaultView } from "../src/components/vault/VaultView";
import { SkillsView } from "../src/components/skills/SkillsView";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const REV = (n: number) => String(n).repeat(64).slice(0, 64);
const row = (ref: string, kind: string, description: string) => ({ ref, kind, name: ref.split("/").pop(), description, updated: "2026-11-28", status: "active", readable: true });
let entries: object[];
const bodies: Record<string, string> = {};
let revisions: Record<string, string>;
let posts: { url: string; body: Record<string, unknown> }[];
let editAnswer: ((body: Record<string, unknown>) => Response) | undefined;

let root: Root; let box: HTMLElement;
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
function entry(ref: string) {
  const r = entries.find((e) => (e as { ref: string }).ref === ref) as Record<string, unknown>;
  return { ...r, source: "fixture", replaced_by: "", body: bodies[ref], revision: revisions[ref] };
}

beforeEach(() => {
  vi.useFakeTimers();
  entries = [
    row("preferences/short-answers", "preference", "Short answers, plain words"),
    row("preferences/plain-words", "preference", "Plain words"),
    row("people/sample-friend", "person", "A sample friend"),
    { ref: "facts/broken", kind: "fact", name: "broken", readable: false },
    row("USER", "person", "About the owner"),
  ];
  Object.assign(bodies, { "preferences/short-answers": "Lead with the answer.\n<b>not bold</b>", "preferences/plain-words": "Use plain words.", "people/sample-friend": "Likes chess.", USER: "Fixture owner." });
  revisions = { "preferences/short-answers": REV(1), "preferences/plain-words": REV(2), "people/sample-friend": REV(3), USER: REV(4) };
  posts = []; editAnswer = undefined;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input instanceof Request ? input.url : input);
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    if (body) posts.push({ url, body });
    if (url === "/v3/owner/vault") return json({ entries });
    if (url === "/v3/owner/vault/read") return json(entry(body.ref));
    if (url === "/v3/owner/vault/edit") {
      if (editAnswer) return editAnswer(body);
      bodies[body.ref] = body.body; revisions[body.ref] = REV(9);
      return json(entry(body.ref));
    }
    if (url === "/v3/owner/vault/archive") {
      entries = entries.filter((e) => (e as { ref: string }).ref !== body.ref);
      return json({ archived: body.ref });
    }
    if (url === "/v3/owner/skills") return json({ skills: [
      { name: "morning-brief", description: "Daily brief", uses: 31, last_used: Date.now() / 1000 - 60, status: "active" },
      { name: "trip-planner", description: "Plans trips", uses: 0, last_used: null, status: "stale" },
    ] });
    if (url === "/v3/owner/skills/read") return json({ name: body.name, text: `# ${body.name}\n<script>x</script>` });
    return json({ error: "not in this fixture" }, 503);
  }));
  box = document.createElement("div"); document.body.append(box);
});
afterEach(() => { act(() => root.unmount()); box.remove(); vi.restoreAllMocks(); vi.useRealTimers(); vi.unstubAllGlobals(); });

const settle = async () => { for (let i = 0; i < 5; i++) await act(async () => { await vi.advanceTimersByTimeAsync(0); }); };
const mount = async (view: typeof VaultView | typeof SkillsView) => { root = createRoot(box); await act(async () => { root.render(createElement(view)); }); await settle(); };
const ref = (r: string) => box.querySelector<HTMLElement>(`[data-ref="${r}"]`);
const pane = () => box.querySelector<HTMLElement>("[data-entry]");
const button = (label: string) => [...box.querySelectorAll<HTMLButtonElement>("button")].find((b) => b.textContent?.trim() === label);
const click = async (el: HTMLElement) => { await act(async () => { el.click(); }); await settle(); };
async function setValue(el: HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement, value: string) {
  const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : el instanceof HTMLSelectElement ? HTMLSelectElement.prototype : HTMLInputElement.prototype;
  await act(async () => {
    Object.getOwnPropertyDescriptor(proto, "value")!.set!.call(el, value);
    el.dispatchEvent(new Event(el instanceof HTMLSelectElement ? "change" : "input", { bubbles: true }));
  });
  await settle();
}

describe("Vault: browse", () => {
  it("lists entries, filters by kind and by search", async () => {
    await mount(VaultView);
    for (const r of ["preferences/short-answers", "preferences/plain-words", "people/sample-friend", "USER"]) expect(ref(r)).not.toBeNull();
    await click(button("People") ?? [...box.querySelectorAll<HTMLButtonElement>("button")].find((b) => b.textContent?.startsWith("People"))!);
    expect(ref("people/sample-friend")).not.toBeNull();
    expect(ref("preferences/short-answers")).toBeNull();
    await click([...box.querySelectorAll<HTMLButtonElement>("button")].find((b) => b.textContent?.startsWith("All"))!);
    await setValue(box.querySelector<HTMLInputElement>('input[type="search"]')!, "plain");
    expect(ref("preferences/plain-words")).not.toBeNull();
    expect(ref("people/sample-friend")).toBeNull();
  });

  it("marks an unreadable entry and shows a selected entry's body as plain text", async () => {
    await mount(VaultView);
    expect(box.textContent).toMatch(/can.t read|unreadable/i);
    await click(ref("preferences/short-answers")!);
    expect(posts.at(-1)).toEqual({ url: "/v3/owner/vault/read", body: { ref: "preferences/short-answers" } });
    expect(pane()?.textContent).toContain("Lead with the answer.");
    expect(pane()?.textContent).toContain("<b>not bold</b>");
    expect(pane()?.querySelector("b")).toBeNull();
  });
});

describe("Vault: edit", () => {
  it("saves an edited body with the revision it read", async () => {
    await mount(VaultView);
    await click(ref("preferences/short-answers")!);
    await click(button("Edit")!);
    const area = box.querySelector<HTMLTextAreaElement>('textarea[name="body"]')!;
    expect(area.value).toBe("Lead with the answer.\n<b>not bold</b>");
    await setValue(area, "Answer first.");
    await click(button("Save")!);
    expect(posts.find((p) => p.url === "/v3/owner/vault/edit")?.body).toEqual({ ref: "preferences/short-answers", revision: REV(1), body: "Answer first." });
    expect(box.querySelector('textarea[name="body"]')).toBeNull();
    expect(pane()?.textContent).toContain("Answer first.");
  });

  it("keeps the draft and explains a conflict or a scanner block", async () => {
    for (const [status, error] of [[409, "Memory changed. Reload it before saving."], [422, "Memory scanner blocked content (agent-override)."]] as const) {
      editAnswer = () => json({ error }, status);
      await mount(VaultView);
      await click(ref("preferences/short-answers")!);
      await click(button("Edit")!);
      await setValue(box.querySelector<HTMLTextAreaElement>('textarea[name="body"]')!, "My draft");
      await click(button("Save")!);
      expect(box.querySelector<HTMLTextAreaElement>('textarea[name="body"]')?.value).toBe("My draft");
      expect(pane()?.textContent).toContain(error);
      act(() => root.unmount());
    }
    root = createRoot(box);
  });

  it("Cancel leaves the entry unchanged", async () => {
    await mount(VaultView);
    await click(ref("preferences/plain-words")!);
    await click(button("Edit")!);
    await setValue(box.querySelector<HTMLTextAreaElement>('textarea[name="body"]')!, "Changed");
    await click(button("Cancel")!);
    expect(posts.some((p) => p.url === "/v3/owner/vault/edit")).toBe(false);
    expect(pane()?.textContent).toContain("Use plain words.");
  });
});

describe("Vault: archive", () => {
  it("asks first, offers same-kind replacements, and removes the entry", async () => {
    await mount(VaultView);
    await click(ref("preferences/short-answers")!);
    await click(button("Archive…")!);
    expect(posts.some((p) => p.url === "/v3/owner/vault/archive")).toBe(false);
    const select = box.querySelector<HTMLSelectElement>('select[name="replaced_by"]')!;
    const options = [...select.options].map((o) => o.value);
    expect(options).toContain("preferences/plain-words");
    expect(options).not.toContain("preferences/short-answers");
    expect(options).not.toContain("people/sample-friend");
    await setValue(select, "preferences/plain-words");
    await click(button("Archive")!);
    expect(posts.find((p) => p.url === "/v3/owner/vault/archive")?.body).toEqual({ ref: "preferences/short-answers", revision: REV(1), replaced_by: "preferences/plain-words" });
    expect(ref("preferences/short-answers")).toBeNull();
  });

  it("offers no archive for the fixed entries", async () => {
    await mount(VaultView);
    await click(ref("USER")!);
    expect(button("Edit")).toBeDefined();
    expect(button("Archive…")).toBeUndefined();
  });
});

describe("Skills", () => {
  it("lists skills with use counts and shows a skill's text as plain text", async () => {
    await mount(SkillsView);
    const first = box.querySelector<HTMLElement>('[data-skill="morning-brief"]')!;
    expect(first.textContent).toMatch(/31 uses/);
    expect(box.querySelector('[data-skill="trip-planner"]')?.textContent).toMatch(/stale/i);
    await click(first);
    const text = box.querySelector<HTMLElement>("[data-skill-text]")!;
    expect(text.textContent).toContain("# morning-brief");
    expect(text.textContent).toContain("<script>x</script>");
    expect(text.querySelector("script")).toBeNull();
  });
});
