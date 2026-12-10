import { apiFetch } from "../../api";

interface WorkProject {
  name: string;
}

export interface WorkThread {
  thread_id: string;
  project: string;
  title: string;
  message?: boolean;
  digest?: boolean;
  status: string;
  waiting_on_owner: boolean;
  started_at: number;
  updated_at: number;
}

export interface WorkSnapshot {
  projects: WorkProject[];
  threads: WorkThread[];
}

export type WorkResult = WorkSnapshot | "unreachable" | "unreadable";

export interface WorkDetail extends Pick<WorkThread, "thread_id" | "project" | "title" | "status" | "waiting_on_owner" | "started_at"> {
  pending_requests: number;
  provider: string;
  model: string;
  run_count: number | null;
  settled_at: number | null;
  branch: string | null;
  drive: boolean;
  messages: { role: string; text: string }[];
}

const projectName = /^[a-z0-9][a-z0-9-]{0,31}$/;
const threadStatus = /^[a-z_]{1,32}$/;

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isProject(value: unknown): value is WorkProject {
  return record(value) && typeof value.name === "string" && projectName.test(value.name);
}

function isThread(value: unknown): value is WorkThread {
  if (!record(value)) return false;
  const { thread_id, project, title, message, digest, status, waiting_on_owner, started_at, updated_at } = value;
  return typeof thread_id === "string" && thread_id.length >= 1 && thread_id.length <= 256
    && typeof project === "string" && projectName.test(project)
    && typeof title === "string" && title.length >= 1 && title.length <= 200
    && (message === undefined || typeof message === "boolean")
    && (digest === undefined || typeof digest === "boolean")
    && typeof status === "string" && threadStatus.test(status)
    && typeof waiting_on_owner === "boolean"
    && typeof started_at === "number" && Number.isFinite(started_at)
    && typeof updated_at === "number" && Number.isFinite(updated_at);
}

function readSnapshot(value: unknown): WorkSnapshot | "unreadable" {
  if (!record(value)) return "unreadable";
  const { projects, threads } = value;
  if (!Array.isArray(projects) || projects.length > 32 || !projects.every(isProject)
    || !Array.isArray(threads) || threads.length > 50 || !threads.every(isThread)
    || new Set(projects.map((project) => project.name)).size !== projects.length
    || new Set(threads.map((thread) => thread.thread_id)).size !== threads.length) {
    return "unreadable";
  }
  return { projects, threads };
}

export async function readWork(signal: AbortSignal): Promise<WorkResult> {
  const response = await apiFetch("work", { signal, cache: "no-store", redirect: "error" });
  if (!response.ok) return response.status === 503 ? "unreadable" : "unreachable";
  const value: unknown = await response.json().catch(() => null);
  return readSnapshot(value);
}

function isDetail(value: unknown, threadId: string): value is WorkDetail {
  return record(value) && value.thread_id === threadId
    && typeof value.project === "string" && typeof value.title === "string"
    && typeof value.status === "string" && typeof value.waiting_on_owner === "boolean"
    && typeof value.started_at === "number" && Number.isFinite(value.started_at)
    && Number.isInteger(value.pending_requests)
    && (value.run_count === null || Number.isInteger(value.run_count))
    && typeof value.provider === "string" && typeof value.model === "string"
    && (value.settled_at === null || Number.isFinite(value.settled_at))
    && (value.branch === null || typeof value.branch === "string")
    && typeof value.drive === "boolean"
    && Array.isArray(value.messages) && value.messages.every((message: unknown) =>
      record(message) && typeof message.role === "string" && typeof message.text === "string");
}

async function postWork(name: "workShow" | "workSend", body: object, fallback: string, signal?: AbortSignal) {
  const response = await apiFetch(name, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    cache: "no-store",
    redirect: "error",
    signal,
  }).catch(() => { throw new Error(fallback); });
  if (response.ok && name === "workSend") return;
  const value: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    const message = record(value) && typeof value.error === "string" ? value.error : "";
    throw new Error(message || fallback);
  }
  return value;
}

export const WORK_CLOSE_ERROR = "Could not dismiss. Try again.";

/** Dismiss a daily digest. It leaves the lists; the T3 thread is untouched. */
export const WORK_CLOSE_TIMEOUT_MS = 15_000;

export async function closeDigest(threadId: string): Promise<void> {
  // A request that never answers must not leave every Dismiss button disabled.
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), WORK_CLOSE_TIMEOUT_MS);
  try {
    const response = await apiFetch("workClose", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ thread_id: threadId }),
      cache: "no-store",
      redirect: "error",
      signal: controller.signal,
    });
    if (!response.ok) throw new Error(WORK_CLOSE_ERROR);
  } catch {
    throw new Error(WORK_CLOSE_ERROR);
  } finally {
    clearTimeout(timer);
  }
}

export const WORK_DETAIL_ERROR = "Work detail is unavailable.";
export const WORK_SEND_ERROR = "Could not send. Try again.";

export async function readWorkDetail(threadId: string, signal: AbortSignal): Promise<WorkDetail> {
  const value = await postWork("workShow", { thread_id: threadId }, WORK_DETAIL_ERROR, signal);
  if (!isDetail(value, threadId)) throw new Error(WORK_DETAIL_ERROR);
  return value;
}

const replyEncoder = new TextEncoder();
// Python's str.strip() also treats U+001C–U+001F as whitespace.
const replyContent = /[^\p{White_Space}\u001c-\u001f]/u;

export function canSendWorkReply(text: string) {
  return replyContent.test(text) && replyEncoder.encode(text).length <= 8192;
}

export const WORK_SEND_TIMEOUT_MS = 30_000;
export const WORK_SEND_STALLED = "No answer from T3. Check the thread before sending again.";

// A send that never answers would hold the thread's send lock for the page's life. Give up after
// a while; the turn may still have landed, so the message asks the owner to look before resending.
export async function sendWorkReply(threadId: string, text: string): Promise<void> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), WORK_SEND_TIMEOUT_MS);
  try {
    await postWork("workSend", { thread_id: threadId, text }, WORK_SEND_ERROR, controller.signal);
  } catch (problem) {
    throw controller.signal.aborted ? new Error(WORK_SEND_STALLED) : problem;
  } finally {
    clearTimeout(timer);
  }
}
