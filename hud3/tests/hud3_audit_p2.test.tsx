import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ApprovalPanel } from "../src/components/approvals/ApprovalPanel";
import type { ApprovalRequest } from "../src/components/approvals/approvalApi";
import { Jobs } from "../src/Status";
import cards from "./fixtures/work-approval-cards.json";

let host: HTMLElement;
let root: ReturnType<typeof createRoot>;

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  host = document.body.appendChild(document.createElement("div"));
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

it("shows the full Brief in the approval body and keeps other summary fields previewed", async () => {
  vi.useFakeTimers();
  vi.spyOn(document, "hidden", "get").mockReturnValue(false);
  const brief = "Review the example changes before running the fixture. ".repeat(4) + "\n  npm ci --ignore-scripts";
  const threadTitle = "Example ".repeat(20).trim();
  const request: ApprovalRequest = {
    id: "sample-work", digest: "a".repeat(64), tool: "work_start",
    asked_at: 1_700_000_000, expires_in: 120, level: "L2", why: "default:thread.start",
    card: {
      ...cards.work_start,
      rows: cards.work_start.rows.map((row) => {
        if (row.label === "Brief") return { ...row, value: brief };
        if (row.label === "Thread title") return { ...row, value: threadTitle };
        return row;
      }),
    },
  };
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ approvals: [request] }))));
  await act(async () => root.render(<ApprovalPanel count={1} stopping={false} />));
  await act(async () => { await vi.advanceTimersByTimeAsync(600); });

  const rows = [...host.querySelectorAll(".approval-summary .approval-field")];
  const fieldValue = (label: string) =>
    rows.find((row) => row.querySelector("dt")?.textContent === label)?.querySelector("dd")?.textContent;
  expect(host.querySelector("details")?.open).toBe(false);
  expect(fieldValue("Brief")).toBe(brief);
  expect(fieldValue("Thread title")).toBe(threadTitle.slice(0, 119) + "…");
});

it("uses the shared load error style when scheduled jobs are unreachable", async () => {
  await act(async () => root.render(<Jobs status={null} />));
  expect(host.querySelector("p.load-error")?.textContent).toBe("Scheduled jobs are not reachable.");
});
