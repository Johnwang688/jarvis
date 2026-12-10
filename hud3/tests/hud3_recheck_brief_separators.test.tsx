import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { ApprovalPanel } from "../src/components/approvals/ApprovalPanel";
import cards from "./fixtures/work-approval-cards.json";

it.each([
  ["CRLF", "\r\n"],
  ["Unicode line separator", "\u2028"],
  ["Unicode paragraph separator", "\u2029"],
])("removes outer blank lines with %s", async (_name, separator) => {
  const body = "  Review the example.\r\n\r\n\tKeep this indentation.";
  const blankLines = separator.repeat(5);
  const value = separator === "\r\n" ? body.replace("example", "\u202eexample") : body;
  const card = { ...cards.work_start, rows: cards.work_start.rows.map((row) => row.label === "Brief"
    ? { ...row, value: `${blankLines}${value}${blankLines}` } : row) };
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ approvals: [{
    id: "fixture", digest: "a".repeat(64), tool: "work_start", card,
    level: "L2", why: "Fixture policy", asked_at: 1, expires_in: 120,
  }] })));
  const box = document.body.appendChild(document.createElement("div"));
  const root = createRoot(box);

  try {
    await act(async () => root.render(<ApprovalPanel count={1} stopping={false} />));
    expect(box.querySelector(".approval-brief dd")?.textContent).toBe(body);
  } finally {
    act(() => root.unmount());
    box.remove();
    vi.unstubAllGlobals();
  }
});
