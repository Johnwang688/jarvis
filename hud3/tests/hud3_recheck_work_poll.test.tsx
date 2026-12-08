import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { WorkView } from "../src/components/work/WorkView";
import { useWork } from "../src/components/work/useWork";

const thread = {
  thread_id: "fixture", project: "example", title: "Example thread", status: "running",
  waiting_on_owner: false, started_at: 1, updated_at: 2,
};

function Fixture() {
  return <WorkView work={useWork()} filter="all" onFilterChange={() => {}} />;
}

it("restores the open Work detail when a failed poll recovers with the same thread", async () => {
  let listUnavailable = false;
  vi.useFakeTimers();
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("fetch", vi.fn(async (path: string) => {
    if (path.endsWith("/work")) return listUnavailable ? new Response(null, { status: 503 })
      : Response.json({ projects: [{ name: "example" }], threads: [thread] });
    if (path.endsWith("/work/show")) return Response.json({
      ...thread, pending_requests: 0, provider: "example", model: "example",
      run_count: 1, settled_at: null, branch: null, drive: false, messages: [],
    });
    throw new Error("Unexpected fixture request");
  }));
  const box = document.body.appendChild(document.createElement("div"));
  const root = createRoot(box);
  const panel = () => box.querySelector<HTMLElement>(".work-panel")!;
  const poll = () => act(async () => { await vi.advanceTimersByTimeAsync(10_000); });

  try {
    await act(async () => root.render(<Fixture />));
    await act(async () => panel().querySelector<HTMLButtonElement>('[data-thread-id="fixture"]')!.click());
    expect(panel().dataset.pane).toBe("detail");
    await poll();
    expect(panel().dataset.pane).toBe("detail");

    listUnavailable = true;
    await poll();
    expect(panel().textContent).toMatch(/retrying/i);
    listUnavailable = false;
    await poll();

    expect(panel().querySelector('.work-thread[aria-pressed="true"]')?.getAttribute("data-thread-id")).toBe("fixture");
    expect(panel().dataset.pane).toBe("detail");
  } finally {
    act(() => root.unmount());
    box.remove();
    sessionStorage.clear();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  }
});
