import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { VaultView } from "../src/components/vault/VaultView";

it("preserves the newer vault body when the owner retries a restored draft unchanged", async () => {
  const ref = "facts/fixture-conflict";
  const row = { ref, kind: "fact", name: "fixture-conflict", description: "Fixture fact",
    updated: "2026-12-01", status: "active", readable: true };
  let stored = { ...row, body: "Original paragraph.", source: "fixture", replaced_by: "",
    revision: "1".repeat(64) };
  const otherWindowBody = "Original paragraph.\nOther window added this.";
  const draft = "Original paragraph.\nThis window added this.";
  const conflict = "Memory changed. Reload it before saving.";
  let finishFirstSave!: () => void;
  const firstSave = new Promise<void>((resolve) => { finishFirstSave = resolve; });
  let writes = 0;
  vi.stubGlobal("fetch", vi.fn(async (url: string, init: RequestInit) => {
    if (url === "/v3/owner/vault") return Response.json({ entries: [row] });
    if (url === "/v3/owner/vault/read") return Response.json(stored);
    if (url !== "/v3/owner/vault/edit") throw new Error(`Unexpected request: ${url}`);
    const { revision, body } = JSON.parse(String(init.body));
    if (++writes === 1) await firstSave;
    if (revision !== stored.revision) return Response.json({ error: conflict }, { status: 409 });
    stored = { ...stored, body, revision: "3".repeat(64) };
    return Response.json(stored);
  }));
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const box = document.body.appendChild(document.createElement("div"));
  const root = createRoot(box);
  const renderVault = () => act(async () => { root.render(<VaultView />); });
  const click = (el?: HTMLElement | null) => act(async () => { el?.click(); });
  const select = () => click(box.querySelector<HTMLElement>(`[data-ref="${ref}"]`));
  const button = (label: string) => [...box.querySelectorAll("button")].find((el) => el.textContent === label);
  const editor = () => box.querySelector<HTMLTextAreaElement>('textarea[name="body"]');
  try {
    await renderVault();
    await select();
    await click(button("Edit"));
    await act(async () => {
      editor()!.value = draft;
      editor()!.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await click(button("Save"));
    expect(writes).toBe(1);
    await act(async () => { root.render(null); });
    await act(async () => {
      stored = { ...stored, body: otherWindowBody, revision: "2".repeat(64) };
      finishFirstSave();
    });
    await renderVault();
    await select();
    expect(editor()?.value).toBe(draft);
    expect(box.querySelector('[data-entry] [role="alert"]')?.textContent).toBe(conflict);

    await click(button("Save"));
    expect(stored.body).toBe(otherWindowBody);
  } finally {
    act(() => root.unmount());
    box.remove();
    vi.unstubAllGlobals();
  }
});
