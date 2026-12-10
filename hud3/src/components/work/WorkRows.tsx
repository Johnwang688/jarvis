import type { ReactNode } from "react";
import { shortSpan, span } from "../../Status";
import type { WorkResult, WorkThread } from "./workApi";

export function WorkNotice({ work }: { work: Extract<WorkResult, string> | undefined }) {
  // load-error: the one red style every panel's load failure shares (hud3.css).
  if (work === "unreachable") return <p className="load-error">T3 threads are not reachable.</p>;
  if (work === "unreadable") return <p className="load-error">T3 threads could not be read.</p>;
  return <p>Checking…</p>;
}

export function workTitle(title: string) {
  return title.replace(/\p{Bidi_Control}/gu, "");
}

export function WorkRow({ thread, state, label, age, showProject = false, selection, children }: {
  thread: WorkThread;
  state: string;
  label: string;
  age: number;
  showProject?: boolean;
  selection?: { active: boolean; select(threadId: string): void };
  children?: ReactNode;
}) {
  if (selection) {
    return (
      <li className="work-row" data-state={state}>
        <button type="button" className="work-thread" data-thread-id={thread.thread_id}
          aria-pressed={selection.active} onClick={() => selection.select(thread.thread_id)}>
          {/* The title has the whole first line; the time is short and sits at the end of the second. */}
          <span className="work-thread-main">
            <span className="work-dot" aria-hidden="true" />
            <bdi className="work-title">{workTitle(thread.title)}</bdi>
          </span>
          <span className="work-thread-meta">
            <span className="work-thread-project">{thread.project}</span>
            <span className="work-status">{label}</span>
            <span className="work-when" title={`Updated ${span(age)} ago`} aria-hidden="true">{shortSpan(age)}</span>
            <span className="work-sr-only">updated {span(age)} ago</span>
          </span>
        </button>
      </li>
    );
  }
  return (
    <li className="work-row" data-state={state}>
      <bdi className="work-title">{workTitle(thread.title)}</bdi>
      {showProject && <span className="work-thread-project">{thread.project}</span>}
      <span className="work-status">{label}</span>
      <span className="work-when">{span(age)} ago</span>
      {children}
    </li>
  );
}
