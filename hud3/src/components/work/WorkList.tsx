import { WorkNotice, WorkRow } from "./WorkRows";
import type { WorkResult, WorkThread } from "./workApi";

export type WorkFilter = "all" | "needs-you";

export function needsOwner(thread: WorkThread) {
  return !thread.message && (thread.waiting_on_owner || thread.status === "waiting");
}

export function statusLabel({ status, waiting_on_owner }: Pick<WorkThread, "status" | "waiting_on_owner">) {
  if (waiting_on_owner || status === "waiting") return { state: "waiting", label: "waiting on you" };
  switch (status) {
    case "started":
    case "queued":
    case "preparing":
    case "starting":
    case "running":
      return { state: "running", label: "running" };
    case "failed":
    case "interrupted":
    case "cancelled":
    case "gone":
      return { state: "error", label: status };
    case "completed":
    case "idle":
    case "exported":
      return { state: "done", label: status };
    case "rolled_back":
      return { state: "done", label: "rolled back" };
    default:
      return { state: "unknown", label: "unknown" };
  }
}

export function groupThreads(work: WorkResult | undefined, filter: WorkFilter) {
  const groups: Record<"Needs you" | "Running" | "Done", WorkThread[]> = { "Needs you": [], Running: [], Done: [] };
  if (!work || typeof work === "string") return groups;

  const threads = work.threads.filter((thread) => !thread.message);
  threads.sort((a, b) => b.updated_at - a.updated_at);
  for (const thread of threads) {
    const { state } = statusLabel(thread);
    if (state === "waiting") groups["Needs you"].push(thread);
    else if (filter === "all") groups[state === "running" ? "Running" : "Done"].push(thread);
  }
  return groups;
}

export function ThreadList({ work, filter, groups, selected, onSelect }: {
  work: WorkResult | undefined;
  filter: WorkFilter;
  groups: ReturnType<typeof groupThreads>;
  selected: string | undefined;
  onSelect(threadId: string): void;
}) {
  if (!work || typeof work === "string") return <WorkNotice work={work} />;
  if (!Object.values(groups).some((threads) => threads.length)) {
    if (!work.projects.length && !work.threads.some((thread) => !thread.message)) {
      return <p>No projects registered. Use <code>jarvis work add</code>.</p>;
    }
    return <p>{filter === "needs-you" ? "No threads need you." : "No threads yet."}</p>;
  }

  const now = Date.now() / 1000;
  return (
    <div className="work-list">
      {Object.entries(groups).map(([heading, threads]) => {
        if (!threads.length) return null;
        const rows = (
          <ul>
            {threads.map((thread) => (
              <WorkRow key={thread.thread_id} thread={thread} {...statusLabel(thread)} age={now - thread.updated_at}
                selection={{ active: thread.thread_id === selected, select: onSelect }} />
            ))}
          </ul>
        );
        // Done threads sit last, folded until the owner opens them.
        if (heading === "Done") {
          return (
            <details key={heading} className="work-group work-fold" data-group="done">
              <summary><h3>{heading}</h3><span className="work-fold-count">{threads.length}</span></summary>
              {rows}
            </details>
          );
        }
        return <div key={heading} className="work-group"><h3>{heading}</h3>{rows}</div>;
      })}
    </div>
  );
}

export function WorkList({ work, filter = "all" }: { work: WorkResult | undefined; filter?: WorkFilter }) {
  if (!work || typeof work === "string") return <WorkNotice work={work} />;
  const threads = work.threads.filter(filter === "needs-you" ? needsOwner : (thread) => !thread.message);
  if (!threads.length) {
    if (filter === "needs-you") return <p>No threads need you.</p>;
    return work.projects.length ? <p>No threads yet.</p> : <p>No projects registered. Use <code>jarvis work add</code>.</p>;
  }

  // Registered names keep their order. Removed projects follow in thread order.
  const groups = new Map<string, WorkThread[]>(work.projects.map(({ name }) => [name, []]));
  for (const thread of threads) {
    const group = groups.get(thread.project);
    if (group) group.push(thread);
    else groups.set(thread.project, [thread]);
  }

  const now = Date.now() / 1000;
  return (
    <div className="work-list">
      {[...groups].map(([project, threads]) => threads.length > 0 && (
        <div key={project} className="work-project" data-work-project={project}>
          <h3>{project}</h3>
          <ul>
            {threads.map((thread) => (
              <WorkRow key={thread.thread_id} thread={thread} {...statusLabel(thread)} age={now - thread.updated_at} />
            ))}
          </ul>
        </div>
      ))}
    </div>
  );
}
