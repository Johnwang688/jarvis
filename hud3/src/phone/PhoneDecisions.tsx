import { useEffect, useState } from "react";
import { BriefCard, type BriefDraft } from "../components/feed/BriefCard";
import type { Brief } from "../components/feed/feedApi";
import type { FeedState } from "../components/feed/useFeed";

const decision = ({ kind }: Brief) => kind === "decision";

/** Open decisions as one-line rows above the chat. A tap opens the full brief. */
export function PhoneDecisions({ feed, onCountChange }: { feed: FeedState; onCountChange?(count: number): void }) {
  const { snapshot, error, pending, writeErrors, write } = feed;
  const [drafts, setDrafts] = useState<ReadonlyMap<string, BriefDraft>>(new Map());
  const open = snapshot?.briefs.filter(decision) ?? [];
  const openIds = new Set(open.map(({ id }) => id));
  const recentById = new Map(snapshot?.recent.map((brief) => [brief.id, brief]));
  // An answer being written stays on screen, marked closed, if the brief closes under it.
  const closedDrafts = [...drafts.values()].filter(({ brief }) => !openIds.has(brief.id));

  useEffect(() => { onCountChange?.(open.length); }, [open.length, onCountChange]);

  function setDraft(id: string, draft: BriefDraft | null) {
    setDrafts((current) => {
      if (!draft && !current.has(id)) return current;
      const next = new Map(current);
      if (draft) next.set(id, draft);
      else next.delete(id);
      return next;
    });
  }

  const card = (brief: Brief, missing = false) => (
    <BriefCard key={brief.id} brief={brief} busy={pending.has(brief.id)} error={writeErrors.get(brief.id)}
      write={write} draft={drafts.get(brief.id)} setDraft={setDraft} missing={missing} compact />
  );

  // A feed that cannot be read says so here too, rather than looking like no decisions.
  if (!open.length && !closedDrafts.length && !error) return null;
  return (
    <section className="agent-panel agent-feed phone-decisions" aria-labelledby="phone-decisions">
      <h2 id="phone-decisions">Decisions <span className="phone-feed-count">{open.length}</span></h2>
      {error && <p className="feed-error" role="status">{error}</p>}
      <div className="feed-list">
        {open.map((brief) => card(brief))}
        {closedDrafts.map(({ brief }) => {
          const closed = recentById.get(brief.id);
          return card(closed ?? brief, !closed);
        })}
      </div>
    </section>
  );
}
