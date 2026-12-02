import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { VaultView } from "../src/components/vault/VaultView";

it("finds the About you row by the name shown in the vault list", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ entries: [{ ref: "USER", kind: "person",
    name: "USER", description: "Owner profile", updated: "2026-12-01", status: "active", readable: true }] })));
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const box = document.body.appendChild(document.createElement("div"));
  const root = createRoot(box);
  const row = () => box.querySelector('[data-ref="USER"]');
  try {
    await act(async () => { root.render(<VaultView />); });
    expect(row()?.textContent).toContain("About you");
    const search = box.querySelector<HTMLInputElement>('input[type="search"]')!;
    await act(async () => {
      search.value = "ABOUT YOU";
      search.dispatchEvent(new Event("input", { bubbles: true }));
    });
    expect(row()).not.toBeNull();
  } finally {
    act(() => root.unmount());
    box.remove();
    vi.unstubAllGlobals();
  }
});
