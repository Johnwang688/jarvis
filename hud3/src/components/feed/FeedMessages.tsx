import { useState } from "react";
import { WorkNotice, WorkRow } from "../work/WorkRows";
import { closeDigest, WORK_CLOSE_ERROR, type WorkResult, type WorkThread } from "../work/workApi";
import { setGotIt, threadMark, useGotIt } from "./gotIt";

function messageStatus({ status, waiting_on_owner }: WorkThread) {
  // A message that was not delivered says so even if T3 also reports a pending request.
  if (waiting_on_owner && !["failed", "interrupted", "cancelled"].includes(status)) {
    return { state: "waiting", label: "waiting on you" };
  }
  switch (status) {
    case "started":
    case "queued":
    case "preparing":
    case "starting":
    case "running":
      return { state: "running", label: "sending" };
    case "completed":
    case "idle":
    case "exported":
      return { state: "done", label: "in T3" };
    case "waiting":
      return { state: "waiting", label: "waiting on you" };
    case "failed":
    case "interrupted":
    case "cancelled":
      return { state: "error", label: "not delivered" };
    default:
      return { state: "unknown", label: "unknown" };
  }
}

function MessageList({ work, dismissible, acknowledge }: { work: WorkResult | undefined; dismissible: boolean; acknowledge: boolean }) {
  // A dismissed row leaves at once; the next read of the list confirms it.
  const [gone, setGone] = useState<ReadonlySet<string>>(new Set());
  const [busy, setBusy] = useState<string>();
  const [error, setError] = useState("");
  const marks = useGotIt();
  if (!work || typeof work === "string") return <WorkNotice work={work} />;
  const all = work.threads.filter((thread) => thread.message === true && !gone.has(thread.thread_id))
    .sort((a, b) => b.started_at - a.started_at);
  // Rows the owner marked "got it" fold into a section at the bottom of the box.
  const marked = (thread: WorkThread) => acknowledge && marks.has(threadMark(thread.thread_id));
  const messages = all.filter((thread) => !marked(thread)).slice(0, 12);
  // The daemon's list is already bounded, so every marked row stays reachable.
  const seen = all.filter(marked);
  if (!messages.length && !seen.length) return <p>No messages yet.</p>;

  async function dismiss(threadId: string) {
    setBusy(threadId);
    setError("");
    try {
      await closeDigest(threadId);
      setGone((current) => new Set(current).add(threadId));
    } catch {
      setError(WORK_CLOSE_ERROR);
    } finally {
      setBusy(undefined);
    }
  }

  const now = Date.now() / 1000;
  const row = (thread: WorkThread, gotIt: boolean) => (
    <WorkRow key={thread.thread_id} thread={thread} {...messageStatus(thread)}
      age={now - thread.started_at} showProject>
      {dismissible && thread.digest === true && (
        <button type="button" className="work-dismiss" disabled={busy !== undefined}
          onClick={() => void dismiss(thread.thread_id)}>Dismiss</button>
      )}
      {acknowledge && (
        <button type="button" className="work-got-it"
          onClick={() => setGotIt(threadMark(thread.thread_id), !gotIt)}>{gotIt ? "Move back" : "Got it"}</button>
      )}
    </WorkRow>
  );
  return (
    <>
      {messages.length ? <ul>{messages.map((thread) => row(thread, false))}</ul> : <p>Nothing new.</p>}
      {error && <p className="feed-error" role="status">{error}</p>}
      {seen.length > 0 && (
        <details className="feed-fold feed-messages-got-it" aria-labelledby="feed-messages-got-it">
          <summary><h4 id="feed-messages-got-it">Got it</h4><span className="feed-fold-count">{seen.length}</span></summary>
          <ul>{seen.map((thread) => row(thread, true))}</ul>
        </details>
      )}
    </>
  );
}

export function FeedMessages({ work, dismissible = false, acknowledge = false }: {
  work: WorkResult | undefined;
  dismissible?: boolean;
  /** Offer "Got it" on each row and fold marked rows away (the desk window). */
  acknowledge?: boolean;
}) {
  return (
    <section className="feed-messages" aria-labelledby="feed-messages">
      <h3 id="feed-messages">Messages</h3>
      <p>Read and answer these in T3.</p>
      <MessageList work={work} dismissible={dismissible} acknowledge={acknowledge} />
    </section>
  );
}
