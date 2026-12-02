import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { VaultView } from "../src/components/vault/VaultView";

const path = "/v3/owner/vault";
const conflict = "Memory changed. Reload it before saving.";
const blocked = "Memory scanner blocked content (fixture).";
const refs = ["facts/fixture-delayed-conflict", "facts/fixture-delayed-save",
  "facts/fixture-delayed-archive", "facts/fixture-delayed-selection", "facts/fixture-delayed-unavailable"];
const entry = (ref: string, body: string, version: string) => ({
  ref, kind: "fact", name: ref.split("/")[1], description: "", updated: "2026-12-01",
  status: "active", readable: true, source: "fixture", replaced_by: "", body, revision: version.repeat(64),
});

let box: HTMLDivElement;
let root: ReturnType<typeof createRoot>;
beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  box = document.body.appendChild(document.createElement("div"));
  root = createRoot(box);
});
afterEach(() => {
  act(() => root.unmount());
  box.remove();
  vi.unstubAllGlobals();
});

const button = (label: string) => [...box.querySelectorAll("button")].find((el) => el.textContent === label);
const click = (element: HTMLElement) => act(async () => { element.click(); });
const select = (ref: string) => click(box.querySelector<HTMLButtonElement>(`[data-ref="${ref}"]`)!);
const editor = () => box.querySelector<HTMLTextAreaElement>('textarea[name="body"]');
const body = () => box.querySelector("[data-entry] pre")?.textContent;
const alert = () => box.querySelector('[data-entry] [role="alert"]')?.textContent;
const type = (value: string) => act(async () => {
  editor()!.value = value;
  editor()!.dispatchEvent(new Event("input", { bubbles: true }));
});

async function start(ref: string, concurrentEdit = false) {
  let stored = entry(ref, "Original", "1");
  const other = entry("facts/fixture-other", "Other entry", "1");
  let archived = false;
  let readCount = 0;
  let refreshSignal: AbortSignal | null | undefined;
  let finishRefresh!: (response: Response) => void;
  const pending = new Promise<Response>((resolve) => { finishRefresh = resolve; });
  let snapshot = stored;
  vi.stubGlobal("fetch", vi.fn(async (url: string, init: RequestInit) => {
    if (url === path) return Response.json({ entries: archived ? [other] : [stored, other] });
    const request = JSON.parse(String(init.body));
    if (url === `${path}/read`) {
      if (request.ref === other.ref) return Response.json(other);
      if (++readCount === 2) {
        snapshot = stored;
        refreshSignal = init.signal;
        return pending;
      }
      return Response.json(stored);
    }
    if (request.revision !== stored.revision) return Response.json({ error: conflict }, { status: 409 });
    if (url === `${path}/archive`) {
      archived = true;
      return Response.json({ archived: ref });
    }
    if (url !== `${path}/edit`) throw new Error(`Unexpected request ${url}`);
    if (request.body === "Rejected draft") return Response.json({ error: blocked }, { status: 422 });
    stored = entry(ref, request.body, "3");
    return Response.json(stored);
  }));
  await act(async () => { root.render(<VaultView />); });
  await select(ref);
  await click(button("Edit")!);
  await type("Rejected draft");
  if (concurrentEdit) stored = entry(ref, "Other window's edit", "2");
  await click(button("Save")!);
  expect(alert()).toBe(concurrentEdit ? conflict : blocked);
  expect(editor()?.value).toBe("Rejected draft");
  expect(readCount).toBe(2);
  return {
    otherRef: other.ref,
    signal: refreshSignal,
    release: (status = 200) => act(async () => {
      finishRefresh(Response.json(status === 200 ? snapshot : { error: "Vault is unavailable." }, { status }));
    }),
  };
}

it("opens a fresh draft when Cancel and Edit happen during a conflict refresh", async () => {
  const refresh = await start(refs[0], true);
  await click(button("Cancel")!);
  const edit = button("Edit");
  if (edit && !edit.disabled) await click(edit);
  await refresh.release();
  if (!editor()) await click(button("Edit")!);
  expect(editor()?.value).toBe("Other window's edit");
});

it("keeps the saved body when a refresh from a rejected save arrives late", async () => {
  const refresh = await start(refs[1]);
  await type("Corrected draft");
  await click(button("Save")!);
  expect(body()).toBe("Corrected draft");
  await refresh.release();
  expect(body()).toBe("Corrected draft");
});

it("keeps the entry pane clear after archiving while a refresh is pending", async () => {
  const refresh = await start(refs[2]);
  await click(button("Cancel")!);
  await click(button("Archive…")!);
  await click(button("Archive")!);
  expect(box.querySelector(`[data-ref="${refs[2]}"]`)).toBeNull();
  expect(body()).toBeUndefined();
  await refresh.release();
  expect(body()).toBeUndefined();
});

it("aborts a background refresh when another entry is selected and ignores its response", async () => {
  const refresh = await start(refs[3]);
  await select(refresh.otherRef);
  expect(refresh.signal?.aborted).toBe(true);
  await refresh.release();
  expect(body()).toBe("Other entry");
});

it("keeps the draft and save error when the refresh fails and still allows a corrected save", async () => {
  const refresh = await start(refs[4]);
  await refresh.release(503);
  expect(editor()?.value).toBe("Rejected draft");
  expect(alert()).toBe(blocked);
  await type("Corrected draft");
  await click(button("Save")!);
  expect(body()).toBe("Corrected draft");
});
