import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { VaultView } from "../src/components/vault/VaultView";

it("keeps a rejected save and its error when the owner returns to Vault", async () => {
  const ref = "facts/fixture-note";
  const row = { ref, kind: "fact", name: "fixture-note", description: "Fixture note",
    updated: "2026-12-01", status: "active", readable: true };
  const entry = { ...row, body: "Original", source: "fixture", replaced_by: "", revision: "1".repeat(64) };
  const error = "Memory changed. Reload it before saving.";
  const draft = "The owner typed a new paragraph.";
  let changedElsewhere = false;
  let submitted: unknown;
  let rejectSave!: (response: Response) => void;
  const pending = new Promise<Response>((resolve) => { rejectSave = resolve; });
  const fetch = vi.fn(async (url: string, init: RequestInit) => {
    if (url === "/v3/owner/vault") return Response.json({ entries: [row] });
    if (url === "/v3/owner/vault/read") {
      return Response.json(changedElsewhere ? { ...entry, body: "Other window's edit", revision: "2".repeat(64) } : entry);
    }
    if (url === "/v3/owner/vault/edit") {
      submitted = JSON.parse(String(init.body));
      return pending;
    }
    throw new Error(`Unexpected request: ${url}`);
  });
  vi.stubGlobal("fetch", fetch);
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const box = document.body.appendChild(document.createElement("div"));
  const root = createRoot(box);
  const click = (el: HTMLElement) => act(async () => { el.click(); });
  const button = (label: string) => [...box.querySelectorAll("button")].find((el) => el.textContent === label)!;
  const textarea = () => box.querySelector<HTMLTextAreaElement>('textarea[name="body"]');
  try {
    await act(async () => { root.render(<VaultView />); });
    await click(box.querySelector<HTMLElement>(`[data-ref="${ref}"]`)!);
    await click(button("Edit"));
    await act(async () => {
      textarea()!.value = draft;
      textarea()!.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await click(button("Save"));
    expect(submitted).toEqual({ ref, revision: entry.revision, body: draft });
    // App unmounts Vault when the owner selects another tab.
    await act(async () => { root.render(null); });
    await act(async () => {
      changedElsewhere = true;
      rejectSave(Response.json({ error }, { status: 409 }));
    });
    await act(async () => { root.render(<VaultView />); });
    if (!textarea()) await click(box.querySelector<HTMLElement>(`[data-ref="${ref}"]`)!);
    expect(textarea()?.value).toBe(draft);
    expect(box.querySelector('[data-entry] [role="alert"]')?.textContent).toBe(error);
  } finally {
    act(() => root.unmount());
    box.remove();
    vi.unstubAllGlobals();
  }
});
