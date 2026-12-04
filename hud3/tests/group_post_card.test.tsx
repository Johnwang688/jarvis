import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ApprovalPanel } from "../src/components/approvals/ApprovalPanel";
import type { ApprovalRequest, ApprovalRow } from "../src/components/approvals/approvalApi";

const TEXT = "Here is the plan:\n" + "meet at noon and bring the drawings. ".repeat(40);
let host: HTMLElement;
let root: Root;

beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.spyOn(document, "hidden", "get").mockReturnValue(false);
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

async function mount(tool: string, title: string, rows: ApprovalRow[]) {
  const request: ApprovalRequest = {
    id: "example", digest: "a".repeat(64), tool, card: { title, rows },
    asked_at: 1_700_000_000, expires_in: 120, level: "L0", why: "auto-off",
  };
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ approvals: [request] }))));
  await act(async () => root.render(<ApprovalPanel count={1} stopping={false} />));
  await act(async () => { await vi.advanceTimersByTimeAsync(600); });
}

it("offers approval for a group post and shows the whole message", async () => {
  await mount("group_post", "Post to the group", [{ label: "Message", value: TEXT }]);
  expect(host.querySelector<HTMLButtonElement>(".approval-approve")?.disabled).toBe(false);
  expect(Array.from(host.querySelectorAll("dd")).some((row) => row.textContent === TEXT)).toBe(true);
});

it("offers approval when the message holds a redaction marker", async () => {
  const text = "The key was [withheld: GitHub token], rotate it.";
  await mount("group_post", "Post to the group", [{ label: "Message", value: text }]);
  expect(host.querySelector<HTMLButtonElement>(".approval-approve")?.disabled).toBe(false);
  expect(Array.from(host.querySelectorAll("dd")).some((row) => row.textContent === text)).toBe(true);
});

it("withholds approval when the message hides characters", async () => {
  await mount("group_post", "Post to the group", [{ label: "Message", value: "meet at\u200b noon\u202e" }]);
  expect(host.querySelector(".approval-approve")).toBeNull();
});

it.each([
  ["no message row", "Post to the group", []],
  ["another title", "Post somewhere else", [{ label: "Message", value: TEXT }]],
  ["two message rows", "Post to the group", [{ label: "Message", value: TEXT }, { label: "Message", value: "other" }]],
  ["an empty message", "Post to the group", [{ label: "Message", value: "   " }]],
] as [string, string, ApprovalRow[]][])("withholds approval with %s", async (_name, title, rows) => {
  await mount("group_post", title, rows);
  expect(host.querySelector(".approval-approve")).toBeNull();
});

it("does not treat a message row as the target of another tool", async () => {
  await mount("vault_add", "Add a vault entry", [{ label: "Message", value: TEXT }]);
  expect(host.querySelector(".approval-approve")).toBeNull();
});
