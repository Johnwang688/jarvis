import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { VaultView } from "../src/components/vault/VaultView";

it("does not drop the chosen replacement when retrying a refused archive", async () => {
  const source = "facts/fixture-old";
  const replacement = "facts/fixture-new";
  const revision = "1".repeat(64);
  const row = (ref: string) => ({ ref, kind: "fact", name: ref.split("/")[1], description: "Fixture fact",
    updated: "2026-12-01", status: "active", readable: true });
  const error = "Choose an active memory entry as the replacement.";
  const archives: { ref: string; revision: string; replaced_by?: string }[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init: RequestInit) => {
    if (url === "/v3/owner/vault") {
      return Response.json({ entries: archives.length ? [row(source)] : [row(source), row(replacement)] });
    }
    if (url === "/v3/owner/vault/read") {
      return Response.json({ ...row(source), body: "Fixture body", source: "fixture", replaced_by: "", revision });
    }
    if (url !== "/v3/owner/vault/archive") throw new Error(`Unexpected request: ${url}`);
    const payload = JSON.parse(String(init.body));
    archives.push(payload);
    return payload.replaced_by
      ? Response.json({ error }, { status: 400 })
      : Response.json({ archived: source });
  }));
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const box = document.body.appendChild(document.createElement("div"));
  const root = createRoot(box);
  const click = (el: HTMLElement) => act(async () => { el.click(); });
  const button = (label: string) => [...box.querySelectorAll("button")].find((el) => el.textContent === label)!;
  try {
    await act(async () => { root.render(<VaultView />); });
    await click(box.querySelector<HTMLElement>(`[data-ref="${source}"]`)!);
    await click(button("Archive…"));
    const picker = box.querySelector<HTMLSelectElement>('select[name="replaced_by"]')!;
    await act(async () => {
      picker.value = replacement;
      picker.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await click(button("Archive"));
    expect(archives).toEqual([{ ref: source, revision, replaced_by: replacement }]);
    expect(box.querySelector('[data-entry] [role="alert"]')?.textContent).toBe(error);
    expect(box.querySelector(`[data-ref="${replacement}"]`)).toBeNull();
    // Retrying must keep the original intent or require another choice.
    await click(button("Archive"));
    expect(archives.filter((body) => !body.replaced_by)).toEqual([]);
  } finally {
    act(() => root.unmount());
    box.remove();
    vi.unstubAllGlobals();
  }
});
