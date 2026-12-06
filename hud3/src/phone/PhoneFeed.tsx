import { BriefCard } from "../components/feed/BriefCard";
import { FeedMessages } from "../components/feed/FeedMessages";
import type { Brief } from "../components/feed/feedApi";
import type { FeedState } from "../components/feed/useFeed";
import { WorkNotice, WorkRow } from "../components/work/WorkRows";
import { statusLabel } from "../components/work/WorkList";
import type { WorkResult } from "../components/work/workApi";

// Decisions are answered in Chat. The Feed holds notices and digests.
const notice = ({ kind }: Brief) => kind !== "decision";
const noDraft = () => {};

function Running({ work }: { work: WorkResult | undefined }) {
  if (!work || typeof work === "string") return <WorkNotice work={work} />;
  const rows = work.threads.filter((thread) => !thread.message)
    .map((thread) => ({ thread, ...statusLabel(thread) }))
    .filter(({ state }) => state === "running" || state === "waiting")
    // Threads waiting on the owner come first, then the most recently active.
    .sort((a, b) => Number(b.state === "waiting") - Number(a.state === "waiting")
      || b.thread.updated_at - a.thread.updated_at);
  if (!rows.length) return <p>Nothing running.</p>;
  const now = Date.now() / 1000;
  return (
    <ul>
      {rows.map(({ thread, state, label }) => (
        <WorkRow key={thread.thread_id} thread={thread} state={state} label={label}
          age={now - thread.updated_at} showProject />
      ))}
    </ul>
  );
}

export function PhoneFeed({ feed, work }: { feed: FeedState; work: WorkResult | undefined }) {
  const { snapshot, error, pending, writeErrors, write } = feed;
  const active = snapshot?.briefs.filter(notice) ?? [];
  const settled = snapshot?.recent.filter(notice) ?? [];
  const card = (brief: Brief) => (
    <BriefCard key={brief.id} brief={brief} busy={pending.has(brief.id)} error={writeErrors.get(brief.id)}
      write={write} setDraft={noDraft} missing={false} heading="h4" />
  );

  return (
    <section className="agent-panel agent-feed phone-feed" data-panel="feed" aria-labelledby="panel-feed">
      <h2 id="panel-feed">Feed</h2>
      <section className="phone-feed-group" aria-labelledby="feed-active">
        <h3 id="feed-active">Notices and digests</h3>
        {error && <p className="feed-error" role="status">{error}</p>}
        {!snapshot && !error && <p role="status">Loading…</p>}
        {snapshot && !active.length && <p role="status">Nothing new.</p>}
        {active.length > 0 && <div className="feed-list">{active.map(card)}</div>}
      </section>
      <section className="phone-feed-group phone-feed-running" aria-labelledby="feed-running">
        <h3 id="feed-running">Running</h3>
        <Running work={work} />
      </section>
      <FeedMessages work={work} />
      {settled.length > 0 && (
        <details className="phone-feed-settled">
          <summary><h3>Settled <span className="phone-feed-count">{settled.length}</span></h3></summary>
          <div className="feed-list">{settled.map(card)}</div>
        </details>
      )}
    </section>
  );
}
