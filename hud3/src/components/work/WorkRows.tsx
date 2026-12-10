import type { ReactNode } from "react";
import { span } from "../../Status";
import type { WorkResult, WorkThread } from "./workApi";

export function WorkNotice({ work }: { work: Extract<WorkResult, string> | undefined }) {
  if (work === "unreachable") return <p>T3 threads are not reachable.</p>;
  if (work === "unreadable") return <p>T3 threads could not be read.</p>;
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
          <span className="work-thread-main">
            <span className="work-dot" aria-hidden="true" />
            <bdi className="work-title">{workTitle(thread.title)}</bdi>
            <span className="work-when">{span(age)} ago</span>
          </span>
          <span className="work-thread-meta">
            <span className="work-thread-project">{thread.project}</span>
            <span className="work-status">{label}</span>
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
