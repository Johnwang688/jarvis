import { WorkList } from "./WorkList";
import type { WorkResult } from "./workApi";

export function WorkPanel({ work }: { work: WorkResult | undefined }) {
  return (
    <section className="agent-panel work-panel" data-panel="t3" aria-labelledby="panel-t3">
      <h2 id="panel-t3">T3</h2>
      <WorkList work={work} />
    </section>
  );
}
