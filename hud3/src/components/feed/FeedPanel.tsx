import { useEffect, useState } from "react";
import { surface } from "../../api";
import { BriefCard, type BriefDraft } from "./BriefCard";
import { FeedMessages } from "./FeedMessages";
import { briefMark, setGotIt, useGotIt } from "./gotIt";
import { useFeed } from "./useFeed";
import type { Brief, BriefKind } from "./feedApi";
import type { WorkResult } from "../work/workApi";

const filters = [
  ["decision", "Decisions"],
  ["news", "News"],
  ["digest", "Digests"],
  ["all", "All"],
] as const;

export function FeedPanel({ work, onDecisionsChange }: { work?: WorkResult; onDecisionsChange?(count: number): void }) {
  const { snapshot, error, pending, writeErrors, write } = useFeed();
  const [filter, setFilter] = useState<BriefKind | "all">("all");
  const [drafts, setDrafts] = useState<ReadonlyMap<string, BriefDraft>>(new Map());
  const marks = useGotIt();
  const marked = (brief: Brief) => marks.has(briefMark(brief.id));
  const matches = (brief: Brief) => filter === "all" || filter === brief.kind;
  const open = snapshot?.briefs.filter(matches) ?? [];
  const openIds = new Set(open.map(({ id }) => id));
  const recentById = new Map(snapshot?.recent.map((brief) => [brief.id, brief]));
  const closed = snapshot?.recent.filter((brief) => matches(brief) && !drafts.has(brief.id)) ?? [];
  const closedDrafts = [...drafts.values()].filter(({ brief }) => matches(brief) && !openIds.has(brief.id));
  // Briefs the owner marked "got it" and handled briefs each fold away at the bottom.
  const briefs = open.filter((brief) => !marked(brief));
  const recent = closed.filter((brief) => !marked(brief));
  const gotIt = [...open, ...closed].filter(marked);
  const populated = snapshot && (snapshot.briefs.length > 0 || snapshot.recent.length > 0);
  const decisions = snapshot?.briefs.filter(({ kind, state }) => kind === "decision" && state === "open").length ?? 0;
  const phone = surface() === "phone";
  const panel = phone ? "feed" : "briefs";

  useEffect(() => { onDecisionsChange?.(decisions); }, [decisions, onDecisionsChange]);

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
      write={write} draft={drafts.get(brief.id)} setDraft={setDraft} missing={missing}
      gotIt={marked(brief)} onGotIt={(on) => setGotIt(briefMark(brief.id), on)} />
  );

  return (
    <section className="agent-panel agent-feed" data-panel={panel} aria-labelledby={`panel-${panel}`}>
      <h2 id={`panel-${panel}`}>{phone ? "Feed" : "Briefs"}</h2>
      <FeedMessages work={work} acknowledge />
      {error && <p className="feed-error" role="status">{error}</p>}
      {!snapshot && !error && <p role="status">Loading briefs…</p>}
      {(populated || drafts.size > 0) && (
        <div className="feed-filters" role="group" aria-label="Filter briefs">
          {filters.map(([kind, label]) => (
            <button key={kind} type="button" aria-pressed={filter === kind} onClick={() => setFilter(kind)}>{label}</button>
          ))}
        </div>
      )}
      {!briefs.length && snapshot && !error && <p role="status">{
        open.length ? "Nothing new. The rest is under Got it."
          : populated && filter !== "all" ? "No open briefs in this view." : "No open briefs."
      }</p>}
      {(briefs.length > 0 || closedDrafts.length > 0) && (
        <div className="feed-list">
          {[...briefs.map((brief) => card(brief)), ...closedDrafts.map(({ brief }) => {
            const closed = recentById.get(brief.id);
            return card(closed ?? brief, !closed);
          })]}
        </div>
      )}
      {gotIt.length > 0 && (
        <details className="feed-fold feed-got-it-section" aria-labelledby="feed-got-it">
          <summary><h3 id="feed-got-it">Got it</h3><span className="feed-fold-count">{gotIt.length}</span></summary>
          <div className="feed-list">{gotIt.map((brief) => card(brief))}</div>
        </details>
      )}
      {recent.length > 0 && (
        <details className="feed-fold feed-recent" aria-labelledby="feed-recent">
          <summary><h3 id="feed-recent">Done</h3><span className="feed-fold-count">{recent.length}</span></summary>
          <div className="feed-list">{recent.map((brief) => card(brief))}</div>
        </details>
      )}
    </section>
  );
}
