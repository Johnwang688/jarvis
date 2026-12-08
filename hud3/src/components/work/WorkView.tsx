import { useEffect, useRef, useState } from "react";
import { focusAfterSwap } from "../paneFocus";
import { ReplyBox } from "./ReplyBox";
import { sendReply, setReplyText, useReply } from "./replyStore";
import { ThreadDetail } from "./ThreadDetail";
import { groupThreads, ThreadList, type WorkFilter } from "./WorkList";
import type { WorkResult } from "./workApi";

const THREAD_KEY = "hud3.thread";

// The detail pane before there is a thread to show: what goes here, or why nothing does.
function DetailPlaceholder({ work, filter }: { work: WorkResult | undefined; filter: WorkFilter }) {
  let text;
  if (work === undefined) text = <p role="status">Loading threads…</p>;
  else if (typeof work === "string") text = <p className="load-error">Couldn't load the work list. Retrying…</p>;
  else if (!work.projects.length && !work.threads.some((thread) => !thread.message)) {
    text = <p>Register a project with <code className="work-register-command">jarvis work add</code>. Its coding threads show here, with their latest messages and a reply box.</p>;
  } else if (filter === "needs-you") text = <p>Nothing needs you. Threads waiting on you show here.</p>;
  else text = <p>No threads yet. When Jarvis starts one, its latest messages and a reply box show here.</p>;
  return <section className="work-detail work-detail-empty" data-detail aria-label="Thread detail">{text}</section>;
}

export function WorkView({ work, filter, listRequest = 0, onFilterChange }: {
  work: WorkResult | undefined;
  filter: WorkFilter;
  listRequest?: number;
  onFilterChange(next: WorkFilter): void;
}) {
  const [preferred, setPreferred] = useState(() => {
    try { return sessionStorage.getItem(THREAD_KEY); } catch { return null; }
  });
  // In a narrow view the list and the detail take turns; a wide view shows both and ignores this.
  const [opened, setOpened] = useState<{ threadId: string; listRequest: number } | null>(null);
  const panel = useRef<HTMLElement>(null);
  const groups = groupThreads(work, filter);
  const threads = Object.values(groups).flat();
  const selected = (threads.find((thread) => thread.thread_id === preferred) ?? threads[0])?.thread_id;
  const reply = useReply(selected);
  const showingDetail = opened !== null && opened.threadId === selected && opened.listRequest === listRequest;

  // A failed or pending poll lists no threads but says nothing about the opened one, so it
  // keeps the detail to come back to. Only a loaded list without it, or the badge asking
  // for the list, closes it.
  const listed = work !== undefined && typeof work !== "string";
  useEffect(() => {
    if (opened && (opened.listRequest !== listRequest || (listed && opened.threadId !== selected))) setOpened(null);
  }, [opened, listRequest, listed, selected]);

  useEffect(() => {
    if (!selected) return;
    setPreferred(selected);
    try { sessionStorage.setItem(THREAD_KEY, selected); } catch { /* selection still works */ }
  }, [selected]);

  function show(threadId?: string) {
    setOpened(threadId ? { threadId, listRequest } : null);
    focusAfterSwap(panel.current, threadId ? ".work-back" : ".work-thread[aria-pressed='true']");
  }

  return (
    <section ref={panel} className="agent-panel work-panel" data-panel="work" data-filter={filter}
      data-pane={showingDetail ? "detail" : "list"}
      aria-labelledby="panel-work">
      <div className="work-sidebar">
        <h2 id="panel-work">Work</h2>
        <div className="work-filters" role="group" aria-label="Filter work">
          <button type="button" aria-pressed={filter === "all"} onClick={() => onFilterChange("all")}>All</button>
          <button type="button" aria-pressed={filter === "needs-you"} onClick={() => onFilterChange("needs-you")}>Needs you</button>
        </div>
        <ThreadList work={work} filter={filter} groups={groups} selected={selected}
          onSelect={(threadId) => { setPreferred(threadId); show(threadId); }} />
      </div>
      {selected ? (
        <ThreadDetail key={selected} threadId={selected} revision={reply.revision} onBack={() => show()}>
          <ReplyBox text={reply.text} sending={reply.sending} notice={reply.notice}
            onChange={(text) => setReplyText(selected, text)}
            onSend={() => { void sendReply(selected); }} />
        </ThreadDetail>
      ) : <DetailPlaceholder work={work} filter={filter} />}
    </section>
  );
}
