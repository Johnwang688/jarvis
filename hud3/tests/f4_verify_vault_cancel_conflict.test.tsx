import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { VaultView } from "../src/components/vault/VaultView";

it.each([
  { scenario: "without reselecting the entry", reselect: false },
  { scenario: "after reselecting the entry", reselect: true },
])("can save after canceling a conflicted draft $scenario", async ({ reselect }) => {
  const ref = reselect ? "facts/fixture-cancel-reselect" : "facts/fixture-cancel-conflict";
  const row = { ref, kind: "fact", name: "Fixture", description: "Fixture fact",
    updated: "2026-12-01", status: "active", readable: true };
  let stored = { ...row, source: "fixture", replaced_by: "", body: "Original",
    revision: "1".repeat(64) };
  const conflict = "Memory changed. Reload it before saving.";
  const fetch = vi.fn(async (url: string, init: RequestInit) => {
    if (url === "/v3/owner/vault") return Response.json({ entries: [row] });
    if (url === "/v3/owner/vault/read") return Response.json(stored);
    if (url !== "/v3/owner/vault/edit") throw new Error(`Unexpected request: ${url}`);
    const { revision, body } = JSON.parse(String(init.body));
    if (revision !== stored.revision) return Response.json({ error: conflict }, { status: 409 });
    stored = { ...stored, body, revision: "3".repeat(64) };
    return Response.json(stored);
  });
  vi.stubGlobal("fetch", fetch);
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const box = document.body.appendChild(document.createElement("div"));
  const root = createRoot(box);
  const click = (el: HTMLElement) => act(async () => { el.click(); });
  const select = () => click(box.querySelector<HTMLElement>(`[data-ref="${ref}"]`)!);
  const button = (label: string) => [...box.querySelectorAll("button")].find((el) => el.textContent === label)!;
  const editor = () => box.querySelector<HTMLTextAreaElement>('textarea[name="body"]');
  const type = (body: string) => act(async () => {
    const field = editor()!;
    field.value = body;
    field.dispatchEvent(new Event("input", { bubbles: true }));
  });
  try {
    await act(async () => { root.render(<VaultView />); });
    await select();
    await click(button("Edit"));
    await type("Discard this draft");
    stored = { ...stored, body: "Other window's edit", revision: "2".repeat(64) };
    await click(button("Save"));
    expect(box.querySelector('[data-entry] [role="alert"]')?.textContent).toBe(conflict);
    expect(editor()?.value).toBe("Discard this draft");

    const requestCount = fetch.mock.calls.length;
    await click(button("Cancel"));
    expect(fetch).toHaveBeenCalledTimes(requestCount);
    expect(editor()).toBeNull();
    if (reselect) await select();
    await click(button("Edit"));
    const reapplied = "Other window's edit\nReapplied change";
    await type(reapplied);
    await click(button("Save"));

    expect(stored.body).toBe(reapplied);
    expect(editor()).toBeNull();

    await click(button("Edit"));
    await type(`${reapplied}\nAnother change`);
    await click(button("Save"));
    expect(stored.body).toBe(`${reapplied}\nAnother change`);
  } finally {
    act(() => root.unmount());
    box.remove();
    vi.unstubAllGlobals();
  }
});
