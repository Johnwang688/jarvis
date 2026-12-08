import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { shortSpan, span } from "../src/Status";
import { WorkView } from "../src/components/work/WorkView";
import type { WorkResult } from "../src/components/work/workApi";

describe("time spans", () => {
  it.each([
    [0, "0 s", "0s"], [59, "59 s", "59s"], [60, "1 min", "1m"], [3599, "59 min", "59m"],
    [3600, "1 h", "1h"], [5 * 3600, "5 h", "5h"], [5 * 3600 + 60, "5 h 1 min", "5h"],
    [22 * 3600 + 13 * 60, "22 h 13 min", "22h"], [86_400, "1 d", "1d"], [2 * 86_400 + 4 * 3600, "2 d 4 h", "2d"],
    [-30, "0 s", "0s"],
  ])("%i s reads %s, short %s, and never prints a zero unit", (seconds, full, short) => {
    expect(span(seconds)).toBe(full);
    expect(shortSpan(seconds)).toBe(short);
  });
});

describe("the Work detail pane before a thread is chosen", () => {
  let host: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
    host = document.body.appendChild(document.createElement("div"));
    root = createRoot(host);
  });

  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    vi.unstubAllGlobals();
  });

  const detail = (work: WorkResult | undefined, filter: "all" | "needs-you" = "all") => {
    act(() => root.render(<WorkView work={work} filter={filter} onFilterChange={() => {}} />));
    return host.querySelector<HTMLElement>("[data-detail]");
  };

  it.each([
    ["loading", undefined, "Loading threads"],
    ["unreachable", "unreachable" as const, "Couldn't load"],
    ["unreadable", "unreadable" as const, "Couldn't load"],
  ])("renders a message while %s", (_, work, text) => {
    expect(detail(work)?.textContent).toContain(text);
  });

  it("names the command for a first run, as one code element", () => {
    const pane = detail({ projects: [], threads: [] });
    expect(pane?.querySelector("code")?.textContent).toBe("jarvis work add");
  });

  it("says what shows there when projects have no threads, or none need the owner", () => {
    expect(detail({ projects: [{ name: "alpha" }], threads: [] })?.textContent).toContain("No threads yet");
    expect(detail({ projects: [{ name: "alpha" }], threads: [] }, "needs-you")?.textContent).toContain("Nothing needs you");
  });

  it("marks which pane a narrow view shows, starting with the list", () => {
    detail({ projects: [], threads: [] });
    expect(host.querySelector<HTMLElement>('[data-panel="work"]')?.dataset.pane).toBe("list");
  });
});
