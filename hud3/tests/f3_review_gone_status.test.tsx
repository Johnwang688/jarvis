import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { WorkView } from "../src/components/work/WorkView";

it("marks a thread the watcher declared gone as an error in the Done group", () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const hidden = vi.spyOn(document, "hidden", "get").mockReturnValue(true);
  const rootHost = document.createElement("div");
  const root = createRoot(rootHost);
  const work = { projects: [{ name: "demo" }], threads: [{
    thread_id: "fixture-gone", project: "demo", title: "Missing thread",
    status: "gone", waiting_on_owner: false, started_at: 1, updated_at: 2,
  }] };
  try {
    act(() => root.render(<WorkView work={work} filter="all" onFilterChange={() => {}} open={null} onOpen={() => {}} />));
    const row = rootHost.querySelector('[data-thread-id="fixture-gone"]')!.closest("li")!;
    expect(row.closest(".work-group")?.querySelector("h3")?.textContent).toBe("Done");
    expect(row.dataset.state).toBe("error");
  } finally {
    act(() => root.unmount());
    sessionStorage.removeItem("hud3.thread");
    hidden.mockRestore();
    vi.unstubAllGlobals();
  }
});
