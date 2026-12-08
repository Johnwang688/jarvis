import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import App from "../src/App";

const thread = (id: string, waiting: boolean) => ({
  thread_id: id, project: "example", title: id, status: waiting ? "waiting" : "running",
  waiting_on_owner: waiting, started_at: 1, updated_at: 2,
});
const waiting = [thread("first", true), thread("second", true)];
let threads: ReturnType<typeof thread>[];
let box: HTMLDivElement;
let root: Root;

beforeEach(async () => {
  vi.useFakeTimers();
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  sessionStorage.clear();
  threads = [...waiting, thread("running", false)];
  vi.stubGlobal("fetch", vi.fn(async (path: string) => {
    if (path.endsWith("/work")) return Response.json({ projects: [{ name: "example" }], threads });
    if (path.endsWith("/feed")) return Response.json({ briefs: [], recent: [] });
    return Response.json({});
  }));
  box = document.body.appendChild(document.createElement("div"));
  root = createRoot(box);
  await act(async () => root.render(<App />));
});

afterEach(() => {
  act(() => root.unmount());
  box.remove();
  sessionStorage.clear();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

const work = () => box.querySelector<HTMLElement>('[data-panel="work"]')!;
const click = (selector: string) => act(async () => box.querySelector<HTMLButtonElement>(selector)!.click());

it("reveals the waiting-thread list when the badge is pressed from a thread detail", async () => {
  await click('[data-thread-id="running"]');
  expect(work().dataset.pane).toBe("detail");
  await click(".agent-needs-you");
  expect(work().dataset.filter).toBe("needs-you");
  expect(work().querySelectorAll(".work-thread")).toHaveLength(2);
  // The narrow-layout stylesheet hides the whole sidebar while data-pane is detail.
  expect(work().dataset.pane).toBe("list");
});

it("returns to the list if a refresh removes the thread whose detail was opened", async () => {
  await click('[data-thread-id="first"]');
  expect(work().dataset.pane).toBe("detail");
  threads = [waiting[1]];
  await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
  expect(work().querySelector('[data-thread-id="first"]')).toBeNull();
  expect(work().querySelector('[data-thread-id="second"]')).not.toBeNull();
  expect(work().dataset.pane).toBe("list");
});
