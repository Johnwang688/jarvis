import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SkillsView } from "../src/components/skills/SkillsView";
import { VaultView } from "../src/components/vault/VaultView";

const vault = "/v3/owner/vault";
const skills = "/v3/owner/skills";
const first = "people/fixture-first";
const second = "people/fixture-second";
const revision = "1".repeat(64);
const nextRevision = "2".repeat(64);
const json = (value: unknown, status = 200) => Response.json(value, { status });

function row(ref: string, status = "active") {
  return { ref, kind: "person", name: ref.split("/").at(-1), description: "Fixture entry",
    updated: "2026-12-01", status, readable: true };
}

function entry(ref: string, body: string, version = revision) {
  return { ...row(ref), body, source: "fixture", replaced_by: "", revision: version };
}

function deferredResponse() {
  let resolve!: (value: Response) => void;
  const promise = new Promise<Response>((done) => { resolve = done; });
  return { promise, resolve };
}

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
  vi.unstubAllGlobals();
});

const find = <T extends HTMLElement = HTMLElement>(selector: string) => container.querySelector<T>(selector)!;
const button = (text: string) => [...container.querySelectorAll("button")].find((el) => el.textContent === text)!;
const click = (element: HTMLElement) => act(async () => { element.click(); });

describe("Vault and Skills request ordering", () => {
  it.each(["vault", "skills"] as const)("ignores a late %s response after aborting it", async (view) => {
    const isVault = view === "vault";
    const older = deferredResponse();
    let oldSignal: AbortSignal | null | undefined;
    const makeSkill = (name: string) => ({ name, description: "Fixture skill", uses: 1, last_used: null, status: "active" });
    vi.stubGlobal("fetch", vi.fn(async (url: string, init: RequestInit) => {
      if (url === vault) return json({ entries: [row(first), row(second)] });
      if (url === skills) return json({ skills: [makeSkill("fixture-first"), makeSkill("fixture-second")] });
      const { ref, name } = JSON.parse(String(init.body));
      if ((ref ?? name).endsWith("-first")) {
        oldSignal = init.signal;
        return older.promise;
      }
      return json(isVault ? entry(second, "Current text") : { name, text: "Current text" });
    }));
    await act(async () => { root.render(isVault ? <VaultView /> : <SkillsView />); });
    const selector = isVault ? "data-ref" : "data-skill";
    await click(find(`[${selector}$="fixture-first"]`));
    await click(find(`[${selector}$="fixture-second"]`));
    expect(oldSignal?.aborted).toBe(true);
    await act(async () => { older.resolve(json(isVault ? entry(first, "Old text") : { name: "fixture-first", text: "Old text" })); });
    const detail = find(isVault ? "[data-entry]" : "[data-skill-text]");
    expect(detail.textContent).toContain("Current text");
    expect(detail.textContent).not.toContain("Old text");
  });

  it("blocks duplicate writes before React commits and uses the returned revision on the next edit", async () => {
    const pending = deferredResponse();
    const saves: unknown[] = [];
    let lists = 0;
    vi.stubGlobal("fetch", vi.fn(async (url: string, init: RequestInit) => {
      if (url === vault) {
        lists += 1;
        return json({ entries: [row(first), row(second)] });
      }
      if (url === `${vault}/read`) return json(entry(first, "Original text"));
      saves.push(JSON.parse(String(init.body)));
      return saves.length === 1 ? pending.promise : json(entry(first, "Saved text", nextRevision));
    }));
    await act(async () => { root.render(<VaultView />); });
    await click(find(`[data-ref="${first}"]`));
    await click(button("Edit"));
    const save = button("Save");
    await act(async () => { save.click(); save.click(); });
    expect(save.disabled).toBe(true);
    expect(button("Cancel").disabled).toBe(true);
    expect(find<HTMLButtonElement>(`[data-ref="${second}"]`).disabled).toBe(true);
    expect(saves).toEqual([{ ref: first, revision, body: "Original text" }]);
    await act(async () => { pending.resolve(json(entry(first, "Saved text", nextRevision))); });
    expect(lists).toBe(2);
    await click(button("Edit"));
    await click(button("Save"));
    expect(saves[1]).toEqual({ ref: first, revision: nextRevision, body: "Saved text" });
    expect(lists).toBe(3);
  });

  it("waits for an in-flight archive before listing on a remount", async () => {
    const pending = deferredResponse();
    let archived = false;
    let lists = 0;
    const fetch = vi.fn(async (url: string, init: RequestInit) => {
      if (url === vault) {
        lists += 1;
        return json({ entries: archived ? [] : [row(first)] });
      }
      if (url === `${vault}/read`) return json(entry(first, "Original text"));
      expect(JSON.parse(String(init.body))).toEqual({ ref: first, revision });
      return pending.promise;
    });
    vi.stubGlobal("fetch", fetch);
    await act(async () => { root.render(<VaultView />); });
    await click(find(`[data-ref="${first}"]`));
    await click(button("Archive…"));
    await click(button("Archive"));
    await act(async () => { root.render(null); });
    await act(async () => { root.render(<VaultView />); });
    expect(lists).toBe(1);
    archived = true;
    await act(async () => { pending.resolve(json({ archived: first })); });
    expect(lists).toBe(2);
    expect(container.querySelector("[data-ref]")).toBeNull();
  });

  it("keeps the archive confirmation open when the route refuses it", async () => {
    const error = "Memory changed. Reload it before saving.";
    let lists = 0;
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      if (url === vault) {
        lists += 1;
        return json({ entries: [row(first), row(second), row("USER"),
          row("people/fixture-archived", "archived"), { ...row("people/fixture-broken"), readable: false }] });
      }
      if (url === `${vault}/read`) return json(entry(first, "Original text"));
      return json({ error }, 409);
    }));
    await act(async () => { root.render(<VaultView />); });
    await click(find(`[data-ref="${first}"]`));
    await click(button("Archive…"));
    const picker = find<HTMLSelectElement>('select[name="replaced_by"]');
    expect([...picker.options].map((option) => option.value)).toEqual(["", second]);
    await act(async () => {
      picker.value = second;
      picker.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await click(button("Archive"));
    expect(find('[data-entry] [role="alert"]').textContent).toBe(error);
    expect(picker.isConnected).toBe(true);
    expect(picker.value).toBe(second);
    expect(find(`[data-ref="${first}"]`)).not.toBeNull();
    expect(lists).toBe(2);
  });
});
