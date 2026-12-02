import { WorkList, type WorkFilter } from "./WorkList";
import type { WorkResult } from "./workApi";

export function WorkView({ work, filter, onFilterChange }: {
  work: WorkResult | undefined;
  filter: WorkFilter;
  onFilterChange(next: WorkFilter): void;
}) {
  return (
    <section className="agent-panel work-panel" data-panel="work" data-filter={filter} aria-labelledby="panel-work">
      <h2 id="panel-work">Work</h2>
      <div className="work-filters" role="group" aria-label="Filter work">
        <button type="button" aria-pressed={filter === "all"} onClick={() => onFilterChange("all")}>All</button>
        <button type="button" aria-pressed={filter === "needs-you"} onClick={() => onFilterChange("needs-you")}>Needs you</button>
      </div>
      <WorkList work={work} filter={filter} />
    </section>
  );
}
