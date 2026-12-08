import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { ApprovalPanel } from "../src/components/approvals/ApprovalPanel";
import cards from "./fixtures/work-approval-cards.json";

it("shows the start of a pasted Brief without scrolling through leading blank lines", async () => {
  const firstLine = "Review the example report.";
  const body = `${firstLine}\n\n${"Read the attached example before replying. ".repeat(5)}Done.`;
  const card = {
    ...cards.work_start,
    rows: cards.work_start.rows.map((row) => row.label === "Brief"
      ? { ...row, value: `\n\n\n\n\n${body}` }
      : row),
  };
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ approvals: [{
    id: "fixture", digest: "a".repeat(64), tool: "work_start", card,
    level: "L2", why: "Fixture policy", asked_at: 1, expires_in: 120,
  }] })));
  const box = document.body.appendChild(document.createElement("div"));
  const root = createRoot(box);
  try {
    await act(async () => root.render(<div className="agent-side"><div className="agent-chat">
      <ApprovalPanel count={1} stopping={false} />
    </div></div>));
    const summary = box.querySelector(".approval-summary")!;
    const row = [...summary.querySelectorAll(".approval-field")]
      .find((field) => field.querySelector("dt")?.textContent === "Brief");
    const text = row?.querySelector("dd")?.textContent ?? "";
    expect(text.startsWith(firstLine)).toBe(true);
    expect(text).toContain(body);
  } finally {
    act(() => root.unmount());
    box.remove();
    vi.unstubAllGlobals();
  }
});
