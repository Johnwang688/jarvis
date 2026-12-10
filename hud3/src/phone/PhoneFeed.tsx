import { BriefCard } from "../components/feed/BriefCard";
import { FeedMessages } from "../components/feed/FeedMessages";
import type { Brief } from "../components/feed/feedApi";
import type { FeedState } from "../components/feed/useFeed";
import { WorkNotice, workTitle } from "../components/work/WorkRows";
import { statusLabel } from "../components/work/WorkList";
import type { WorkResult, WorkThread } from "../components/work/workApi";

// Decisions are answered in Chat. The Feed holds notices and digests.
const notice = ({ kind }: Brief) => kind !== "decision";
const noDraft = () => {};

type ThreadRow = ReturnType<typeof statusLabel> & { thread: WorkThread };

function ThreadList({ rows, onOpenWork }: { rows: ThreadRow[]; onOpenWork: () => void }) {
  return (
    <ul className="phone-feed-threads">
      {rows.map(({ thread, state, label }) => (
        <li key={thread.thread_id} className="work-row" data-state={state}>
          <button type="button" className="phone-feed-thread" onClick={onOpenWork}>
            <bdi className="work-title">{workTitle(thread.title)}</bdi>
            <bdi className="work-thread-project">{thread.project}</bdi>
            <span className="work-status">{label}</span>
          </button>
        </li>
      ))}
    </ul>
  );
}

export function PhoneFeed({ feed, work, onOpenWork }: {
  feed: FeedState;
  work: WorkResult | undefined;
  onOpenWork: () => void;
}) {
  const { snapshot, error, pending, writeErrors, write } = feed;
  const active = snapshot?.briefs.filter(notice) ?? [];
  const settled = snapshot?.recent.filter(notice) ?? [];
  const rows = !work || typeof work === "string" ? [] : work.threads
    .filter((thread) => !thread.message)
    .map((thread) => ({ thread, ...statusLabel(thread) }))
    .sort((a, b) => b.thread.updated_at - a.thread.updated_at);
  const waiting = rows.filter(({ state }) => state === "waiting");
  const running = rows.filter(({ state }) => state === "running");
  const card = (brief: Brief) => (
    <BriefCard key={brief.id} brief={brief} busy={pending.has(brief.id)} error={writeErrors.get(brief.id)}
      write={write} setDraft={noDraft} missing={false} heading="h4" compact />
  );

  return (
    <section className="agent-panel agent-feed phone-feed" data-panel="feed" aria-labelledby="panel-feed">
      <h2 id="panel-feed">Feed</h2>
      {waiting.length > 0 && (
        <section className="phone-feed-group phone-feed-waiting" aria-labelledby="feed-waiting">
          <h3 id="feed-waiting">Needs you</h3>
          <ThreadList rows={waiting} onOpenWork={onOpenWork} />
        </section>
      )}
      <section className="phone-feed-group" aria-labelledby="feed-active">
        <h3 id="feed-active">Notices and digests</h3>
        {error && <p className="feed-error" role="status">{error}</p>}
        {!snapshot && !error && <p role="status">Loading…</p>}
        {snapshot && !active.length && <p role="status">Nothing new.</p>}
        {active.length > 0 && <div className="feed-list">{active.map(card)}</div>}
      </section>
      <section className="phone-feed-group phone-feed-running" aria-labelledby="feed-running">
        <h3 id="feed-running">In progress</h3>
        {!work || typeof work === "string" ? <WorkNotice work={work} />
          : running.length ? <ThreadList rows={running} onOpenWork={onOpenWork} />
          : <p>Nothing in progress.</p>}
      </section>
      <FeedMessages work={work} dismissible />
      {settled.length > 0 && (
        <details className="phone-feed-settled">
          <summary><h3>Settled <span className="phone-feed-count">{settled.length}</span></h3></summary>
          <div className="feed-list">{settled.map(card)}</div>
        </details>
      )}
    </section>
  );
}
