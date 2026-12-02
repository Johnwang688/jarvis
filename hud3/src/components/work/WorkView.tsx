import { useEffect, useState } from "react";
import { ReplyBox } from "./ReplyBox";
import { sendReply, setReplyText, useReply } from "./replyStore";
import { ThreadDetail } from "./ThreadDetail";
import { groupThreads, ThreadList, type WorkFilter } from "./WorkList";
import type { WorkResult } from "./workApi";

const THREAD_KEY = "hud3.thread";

export function WorkView({ work, filter, onFilterChange }: {
  work: WorkResult | undefined;
  filter: WorkFilter;
  onFilterChange(next: WorkFilter): void;
}) {
  const [preferred, setPreferred] = useState(() => {
    try { return sessionStorage.getItem(THREAD_KEY); } catch { return null; }
  });
  const groups = groupThreads(work, filter);
  const threads = Object.values(groups).flat();
  const selected = (threads.find((thread) => thread.thread_id === preferred) ?? threads[0])?.thread_id;
  const reply = useReply(selected);

  useEffect(() => {
    if (!selected) return;
    setPreferred(selected);
    try { sessionStorage.setItem(THREAD_KEY, selected); } catch { /* selection still works */ }
  }, [selected]);

  return (
    <section className="agent-panel work-panel" data-panel="work" data-filter={filter} aria-labelledby="panel-work">
      <div className="work-sidebar">
        <h2 id="panel-work">Work</h2>
        <div className="work-filters" role="group" aria-label="Filter work">
          <button type="button" aria-pressed={filter === "all"} onClick={() => onFilterChange("all")}>All</button>
          <button type="button" aria-pressed={filter === "needs-you"} onClick={() => onFilterChange("needs-you")}>Needs you</button>
        </div>
        <ThreadList work={work} filter={filter} groups={groups} selected={selected} onSelect={setPreferred} />
      </div>
      {selected && (
        <ThreadDetail key={selected} threadId={selected} revision={reply.revision}>
          <ReplyBox text={reply.text} sending={reply.sending} notice={reply.notice}
            onChange={(text) => setReplyText(selected, text)}
            onSend={() => { void sendReply(selected); }} />
        </ThreadDetail>
      )}
    </section>
  );
}
