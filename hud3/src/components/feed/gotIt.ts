import { useSyncExternalStore } from "react";

// "Got it" marks are the owner's own view state: a marked brief or message
// leaves the main list for a folded section at the bottom of its box. They
// live in this browser's localStorage so a reload or a reopened window keeps
// them, and nothing is sent to the daemon.
const KEY = "hud3.gotIt";
// Oldest marks drop first, so the list cannot grow without bound.
const LIMIT = 500;
const empty: ReadonlySet<string> = new Set();
const listeners = new Set<() => void>();
let cache: { raw: string | null; marks: ReadonlySet<string> } = { raw: null, marks: empty };
// Set when storage refuses a write; marks then last for the page only.
let memoryOnly = false;

export const briefMark = (id: string) => `brief:${id}`;
export const threadMark = (threadId: string) => `thread:${threadId}`;

function read(): ReadonlySet<string> {
  if (memoryOnly) return cache.marks;
  let raw: string | null;
  try {
    raw = localStorage.getItem(KEY);
  } catch {
    return cache.marks;
  }
  if (raw === cache.raw) return cache.marks;
  let marks: string[] = [];
  try {
    const parsed: unknown = JSON.parse(raw ?? "[]");
    if (Array.isArray(parsed)) marks = parsed.filter((mark): mark is string => typeof mark === "string");
  } catch { /* A damaged value counts as no marks. */ }
  cache = { raw, marks: new Set(marks) };
  return cache.marks;
}

function notify() {
  for (const listener of listeners) listener();
}

function onStorage(event: StorageEvent) {
  if (event.key === KEY || event.key === null) notify();
}

function subscribe(listener: () => void) {
  if (!listeners.size) window.addEventListener("storage", onStorage);
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
    if (!listeners.size) window.removeEventListener("storage", onStorage);
  };
}

export function useGotIt() {
  return useSyncExternalStore(subscribe, read, () => empty);
}

export function setGotIt(mark: string, on: boolean) {
  const current = read();
  if (current.has(mark) === on) return;
  const next = [...current].filter((item) => item !== mark);
  if (on) next.push(mark);
  const kept = next.slice(-LIMIT);
  const raw = JSON.stringify(kept);
  try {
    localStorage.setItem(KEY, raw);
    // Storage now holds every mark again, so other windows' changes count.
    memoryOnly = false;
  } catch {
    memoryOnly = true;
  }
  cache = { raw, marks: new Set(kept) };
  notify();
}

/** Tests only: forget every mark, in storage and in memory. */
export function resetGotIt() {
  try { localStorage.removeItem(KEY); } catch { /* Storage is optional. */ }
  cache = { raw: null, marks: empty };
  memoryOnly = false;
  notify();
}
