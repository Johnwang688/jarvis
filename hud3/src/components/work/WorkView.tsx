import { groupThreads, ThreadList, type WorkFilter } from "./WorkList";
import type { WorkResult } from "./workApi";

// The Work tab is the thread list. A click opens the thread beside the Jarvis
// chat in the centre of the window (App owns which thread is open).
export function WorkView({ work, filter, onFilterChange, open, onOpen }: {
  work: WorkResult | undefined;
  filter: WorkFilter;
  onFilterChange(next: WorkFilter): void;
  open: string | null;
  onOpen(threadId: string): void;
}) {
  const groups = groupThreads(work, filter);

  return (
    <section className="agent-panel work-panel" data-panel="work" data-filter={filter} aria-labelledby="panel-work">
      <div className="work-sidebar">
        <h2 id="panel-work">Work</h2>
        <div className="work-filters" role="group" aria-label="Filter work">
          <button type="button" aria-pressed={filter === "all"} onClick={() => onFilterChange("all")}>All</button>
          <button type="button" aria-pressed={filter === "needs-you"} onClick={() => onFilterChange("needs-you")}>Needs you</button>
        </div>
        <ThreadList work={work} filter={filter} groups={groups} selected={open ?? undefined} onSelect={onOpen} />
      </div>
    </section>
  );
}
