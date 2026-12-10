// The Work list and the opened-thread panel wired together the way App wires
// them, for tests that exercise the two without the rest of the window.
import { useState } from "react";
import { ThreadPanel } from "../src/components/work/ThreadPanel";
import type { WorkFilter } from "../src/components/work/WorkList";
import { WorkView } from "../src/components/work/WorkView";
import type { WorkResult } from "../src/components/work/workApi";

export function WorkHarness({ work, filter = "all", open: initial = null }: {
  work: WorkResult | undefined;
  filter?: WorkFilter;
  open?: string | null;
}) {
  const [open, setOpen] = useState(initial);
  return (
    <>
      <WorkView work={work} filter={filter} onFilterChange={() => {}} open={open} onOpen={setOpen} />
      {open && <ThreadPanel key={open} threadId={open} onClose={() => setOpen(null)} />}
    </>
  );
}
