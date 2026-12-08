import { useEffect, useId, useRef, useState, type FormEvent, type KeyboardEvent, type MouseEvent } from "react";
import { surface } from "../../api";
import { useUnlock } from "../UnlockContext";
import { proposalConflict, readProposal, type Brief, type FeedWrite, type ProposalDetails } from "./feedApi";
import "./proposal.css";

const kindLabels = { decision: "Decision", news: "News", digest: "Digest" };
// The phone's Feed calls news briefs notices.
const phoneKindLabels = { ...kindLabels, news: "Notice" };
const resolutionLabels = {
  approved: "Approved", edited: "Edited", other: "Answered",
  dismissed: "Acknowledged", expired: "Expired", done: "Done",
};
const feedback = [
  ["too_long", "Too long"],
  ["missing_context", "Missing context"],
] as const;
const dateFormat = new Intl.DateTimeFormat(undefined, {
  month: "short", day: "numeric", year: "numeric", hour: "numeric", minute: "2-digit",
});

// A closed row has room for the day only; the open brief shows the full time.
const dayFormat = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric" });

function display(text: string) {
  return text.replace(/\p{Bidi_Control}/gu, "");
}

type ProposalLoad = { reference: string } & (
  { state: "loading" | "error" | "conflict" } | { state: "ready"; proposal: ProposalDetails }
);

function ProposalRows({ proposal }: { proposal: ProposalDetails }) {
  const card = proposal.action?.card;
  const rows = [
    { label: "Policy level", value: proposal.level },
    { label: "Why asked", value: proposal.why },
    ...(card?.rows ?? []),
  ];
  return (
    <>
      {proposal.tainted && <p className="feed-proposal-taint">Based on untrusted text</p>}
      {proposal.basis.length > 0 && (
        <ul aria-label="Proposal basis">
          {proposal.basis.map(({ type, id }, index) => (
            <li key={index}><bdi>{display(type)}</bdi><bdi>{display(id)}</bdi></li>
          ))}
        </ul>
      )}
      {card && <p><strong><bdi>{display(card.title)}</bdi></strong></p>}
      <dl className="feed-proposal-rows">
        {rows.map(({ label, value }, index) => (
          <div key={index}>
            <dt><bdi>{display(label)}</bdi></dt>
            <dd><bdi>{display(value)}</bdi></dd>
          </div>
        ))}
      </dl>
    </>
  );
}

function timeLabel(value: string, format = dateFormat) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? display(value) : format.format(date);
}

function httpsRef(ref: string): string | undefined {
  if (!/^https:\/\//i.test(ref) || display(ref) !== ref || /[\r\n\t]/.test(ref)) return;
  try {
    const url = new URL(ref);
    if (url.protocol === "https:" && !url.username && !url.password) return url.href;
  } catch {
    // Keep malformed references visible as text.
  }
}

function BriefContext({ sources }: { sources: Brief["context"] }) {
  return (
    <details className="feed-context">
      <summary>Context</summary>
      {sources.length ? (
        <ul>
          {sources.map(({ label, ref }, index) => {
            const href = surface() === "window" ? httpsRef(ref) : undefined;
            return (
              <li key={index}>
                <bdi>{display(label)}</bdi>
                {href ? <a href={href} target="_blank" rel="noreferrer noopener"><bdi>{display(ref)}</bdi></a>
                  : <bdi>{display(ref)}</bdi>}
              </li>
            );
          })}
        </ul>
      ) : <p>No sources listed.</p>}
    </details>
  );
}

function DefaultOutcome({ fallback, kind }: { fallback: NonNullable<Brief["default"]>; kind: Brief["kind"] }) {
  const when = fallback.at === null ? null : timeLabel(fallback.at);
  if (fallback.action === "none") {
    return when && kind === "decision" ? <>No action. Closes after <bdi>{when}</bdi>.</> : <>No action scheduled.</>;
  }
  return (
    <>
      <bdi>{display(fallback.action)}</bdi>
      {when && kind === "decision" ? <> is recorded as the default. The brief expires after <bdi>{when}</bdi>.</>
        : <> is listed as the default. No action is scheduled.</>}
    </>
  );
}

export type BriefDraft = { action: "edit" | "other"; text: string; brief: Brief };

export function BriefCard({ brief, busy, error, write, draft, setDraft, missing, compact = false, heading }: {
  brief: Brief;
  busy: boolean;
  error?: string;
  write: (change: FeedWrite) => Promise<boolean>;
  draft?: BriefDraft;
  setDraft: (id: string, draft: BriefDraft | null) => void;
  missing: boolean;
  /** A one-line row that opens only when the owner taps it, even when urgent. */
  compact?: boolean;
  /** The heading level, when the surrounding page needs another one. */
  heading?: "h3" | "h4";
}) {
  const { locked, busy: unlocking, unlock } = useUnlock();
  const editor = draft?.action;
  const text = draft?.text ?? "";
  const headingId = useId();
  const toggle = useRef<HTMLButtonElement>(null);
  const moreId = useId();
  const answersId = useId();
  const open = !missing && brief.state === "open";
  const decision = brief.kind === "decision";
  const urgent = open && brief.rank <= 2;
  // A brief is a two-line row until the owner opens it. An urgent decision
  // starts open, and a brief with an answer being written stays open.
  const [chosen, setChosen] = useState<boolean | null>(null);
  const expanded = !!draft || (chosen ?? (urgent && decision && !compact));
  const Heading = heading ?? (open ? "h3" : "h4");
  const { id, proposal_id: proposalId } = brief;
  const [openProposal, setOpenProposal] = useState<string>();
  const [proposalLoad, setProposalLoad] = useState<ProposalLoad>();
  const detailsOpen = open && expanded && !!proposalId && openProposal === proposalId;
  const details = proposalLoad?.reference === proposalId ? proposalLoad : undefined;
  const needsDetails = decision && !!proposalId && (!detailsOpen || details?.state !== "ready");
  const cardRef = useRef<HTMLElement>(null);
  const actionsRef = useRef<HTMLDivElement>(null);
  const detailsRef = useRef<HTMLDetailsElement>(null);
  // Set by "Show details": once the details have loaded, scroll them into view under the answers.
  const [reveal, setReveal] = useState<{ button: HTMLButtonElement; proposal: string } | null>(null);
  // The button whose press may still move focus onto the loaded details. Any focus or press
  // elsewhere while they load clears it, so focus never comes back to the card on its own.
  const focusClaim = useRef<HTMLButtonElement | null>(null);

  // Approve and Edit stay off until the owner has opened Details and they have loaded. The
  // first answer button opens them instead of sitting disabled with an instruction on it.
  const gate = !needsDetails ? null
    : !detailsOpen ? { label: "Show details", disabled: false }
    : details?.state === "error" ? { label: "Retry details", disabled: false }
    : details?.state === "conflict" ? { label: "Proposal changed", disabled: true }
    : { label: "Loading details…", disabled: true };

  async function setDetails(show: boolean) {
    if (!proposalId) return;
    setOpenProposal(show ? proposalId : undefined);
    if (!show || (details && details.state !== "error")) return;
    const loading = { reference: proposalId, state: "loading" } as const;
    setProposalLoad(loading);
    try {
      const proposal = await readProposal(id);
      if (decision && proposal.action === null) throw new Error("Decision proposal has no action card");
      setProposalLoad((current) => current === loading ? { ...loading, state: "ready", proposal } : current);
    } catch (failure) {
      const state = proposalConflict(failure) ? "conflict" : "error";
      setProposalLoad((current) => current === loading ? { ...loading, state } : current);
    }
  }

  function toggleDetails(event: MouseEvent<HTMLElement>) {
    // Update visibility and action readiness together on summary activation.
    event.preventDefault();
    void setDetails(!detailsOpen);
  }

  function showDetails(button: HTMLButtonElement) {
    if (!open || !proposalId) return;
    if (!detailsOpen || details?.state === "error") void setDetails(true);
    focusClaim.current = button;
    setReveal({ button, proposal: proposalId });
  }

  // While a reveal is pending, focus arriving anywhere but its own button, or a press outside
  // this card, means the owner has moved on. A button that turns disabled loses focus to the
  // page without a focusin, so the ordinary click-and-wait still keeps the claim.
  useEffect(() => {
    if (!reveal) return;
    const button = reveal.button;
    const release = (event: Event) => {
      const target = event.target;
      const kept = event.type === "focusin" ? target === button
        : target instanceof Node && !!cardRef.current?.contains(target);
      if (!kept && focusClaim.current === button) focusClaim.current = null;
    };
    const events = ["focusin", "pointerdown", "mousedown"];
    for (const type of events) document.addEventListener(type, release, true);
    return () => {
      for (const type of events) document.removeEventListener(type, release, true);
    };
  }, [reveal]);

  useEffect(() => {
    if (!reveal) return;
    if (reveal.proposal !== proposalId || !detailsOpen) {
      // The proposal changed, or the details or the brief closed, before they loaded.
      focusClaim.current = null;
      setReveal(null);
      return;
    }
    if (details?.state === "loading") return;
    const claimed = focusClaim.current === reveal.button;
    focusClaim.current = null;
    setReveal(null);
    const panel = detailsRef.current;
    const actions = actionsRef.current;
    if (!panel || !actions) return;
    const focused = document.activeElement;
    if (claimed && (!focused || focused === document.body || focused === reveal.button)) {
      panel.querySelector("summary")?.focus({ preventScroll: true });
    }
    // Scroll the list only as far as it takes to show the details, never past the answers.
    let scroller = panel.parentElement;
    while (scroller && !(scroller.scrollHeight > scroller.clientHeight
      && /auto|scroll/.test(getComputedStyle(scroller).overflowY))) scroller = scroller.parentElement;
    if (!scroller) return;
    const view = scroller.getBoundingClientRect();
    const below = panel.getBoundingClientRect().bottom - view.bottom;
    const above = actions.getBoundingClientRect().top - view.top - 4;
    const by = Math.min(below, above);
    if (by > 0) scroller.scrollTop += by;
  }, [reveal, proposalId, detailsOpen, details?.state]);

  async function answer(body: Extract<FeedWrite, { route: "answer" }>["body"]) {
    if (!open) return;
    if (body.action === "approve" || body.action === "edit") {
      if (needsDetails) return;
      if (locked) {
        unlock();
        return;
      }
    }
    if (await write({ route: "answer", body })) setDraft(id, null);
  }

  // The second press of a double-click is not an answer: the first may have
  // only just opened the row.
  function pressed(event: MouseEvent<HTMLElement>, body: Extract<FeedWrite, { route: "answer" }>["body"]) {
    if (event.detail > 1) return;
    void answer(body);
  }

  function startEditor(action: BriefDraft["action"]) {
    if (!open) return;
    if (action === "edit") {
      if (needsDetails) return;
      if (locked) {
        unlock();
        return;
      }
    }
    if (action !== editor) setDraft(id, { action, text: "", brief });
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    if (!open || busy || !editor || !text.trim()) return;
    void answer({ id, action: editor, text });
  }

  // A press anywhere on a closed row opens it; only the title closes it again.
  function onRowClick(event: MouseEvent<HTMLElement>) {
    if (expanded || event.defaultPrevented) return;
    const target = event.target;
    if (target instanceof Element && target.closest("button, a, input, textarea, select, summary")) return;
    setChosen(true);
  }

  function onKeyDown(event: KeyboardEvent<HTMLElement>) {
    // A closed row shows no answers, so its keys give none.
    if (!open || !decision || !expanded || busy || event.defaultPrevented || event.repeat || event.nativeEvent.isComposing
      || event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
    const target = event.target;
    if (!(target instanceof HTMLElement) || !event.currentTarget.contains(target)
      || target !== document.activeElement || target.isContentEditable
      || target.closest("input, textarea, select, [contenteditable]")) return;

    switch (event.key.toLowerCase()) {
      case "a": void answer({ id, action: "approve" }); break;
      case "e": startEditor("edit"); break;
      case "n": void answer({ id, action: "not_now" }); break;
      default: return;
    }
    event.preventDefault();
  }

  return (
    <article ref={cardRef} className={`feed-card${urgent ? " feed-priority" : ""}${compact ? " feed-compact" : ""}`} tabIndex={open && decision ? 0 : undefined}
      aria-labelledby={headingId} data-collapsed={!expanded || undefined} onKeyDown={onKeyDown} onClick={onRowClick}>
      <header className="feed-ask">
        <Heading id={headingId}>
          <button type="button" className="feed-toggle" ref={toggle} aria-expanded={expanded} aria-controls={open && decision ? `${answersId} ${moreId}` : moreId}
            onClick={() => {
              setChosen(!expanded);
              if (expanded && !draft) setOpenProposal(undefined);
            }}><bdi>{display(brief.ask)}</bdi></button>
        </Heading>
        <div className="feed-chips">
          <span>{(surface() === "phone" ? phoneKindLabels : kindLabels)[brief.kind]}</span>
          {brief.due !== null && <span className="feed-due">Due <bdi>{timeLabel(brief.due, expanded ? dateFormat : dayFormat)}</bdi></span>}
          <span className={urgent && decision ? "feed-rank feed-waiting" : "feed-rank"}>Rank {brief.rank}</span>
          {brief.state !== "open" && (
            <span>{brief.state === "dismissed" && decision ? "Not now" : resolutionLabels[brief.state]}</span>
          )}
        </div>
        {compact && expanded && !draft && (
          <button type="button" className="feed-close" onClick={() => {
            setChosen(false);
            setOpenProposal(undefined);
            toggle.current?.focus();
          }}>Close</button>
        )}
      </header>
      {open && (
        <div className="feed-actions" id={answersId} hidden={decision && !expanded} ref={actionsRef}>
          {decision ? (
            <>
              {gate ? (
                <button type="button" className="feed-primary" aria-controls={detailsOpen ? `${answersId}-details` : undefined}
                  disabled={busy || gate.disabled}
                  onClick={(event) => { if (event.detail <= 1) showDetails(event.currentTarget); }}>
                  {gate.label}
                </button>
              ) : (
                <button type="button" className="feed-primary" aria-keyshortcuts="A" disabled={busy || unlocking}
                  onClick={(event) => pressed(event, { id, action: "approve" })}>
                  {locked ? "Unlock to approve" : "Approve"}
                </button>
              )}
              <button type="button" aria-keyshortcuts="E" aria-expanded={editor === "edit"} disabled={busy || unlocking || needsDetails}
                onClick={(event) => { if (surface() === "window" || event.detail <= 1) startEditor("edit"); }}>
                {locked ? "Unlock to edit" : "Edit"}
              </button>
              <button type="button" aria-expanded={editor === "other"} disabled={busy} onClick={() => startEditor("other")}>Other…</button>
              <button type="button" aria-keyshortcuts="N" disabled={busy} onClick={(event) => pressed(event, { id, action: "not_now" })}>Not now</button>
            </>
          ) : <button type="button" disabled={busy} onClick={(event) => pressed(event, { id, action: "not_now" })}>Got it</button>}
        </div>
      )}
      {draft && (
        <form className="feed-editor" onSubmit={submit}>
          <label>
            {editor === "edit" ? "Your edit" : "Your answer"}
            <textarea key={editor} autoFocus={open} rows={2} maxLength={2000}
              readOnly={busy} value={text} onChange={(event) => setDraft(id, { ...draft, text: event.target.value })} />
          </label>
          {!open && <p role="status">This brief is closed.</p>}
          <div className="feed-actions">
            <button type="submit" className="feed-primary" disabled={!open || busy || !text.trim() || (editor === "edit" && (unlocking || needsDetails))}
              onClick={(event) => { if (surface() === "phone" && editor === "edit" && event.detail > 1) event.preventDefault(); }}>
              {locked && editor === "edit" ? "Unlock to edit" : "Submit"}
            </button>
            <button type="button" disabled={busy} onClick={(event) => {
              event.currentTarget.closest("article")?.focus();
              setDraft(id, null);
            }}>Cancel</button>
          </div>
        </form>
      )}
      {/* Details sit right under the answers they unlock, above the rest of the brief. */}
      {open && expanded && proposalId && (
        <details key={proposalId} id={`${answersId}-details`} ref={detailsRef} className="feed-context feed-proposal" open={detailsOpen}>
          <summary onClick={toggleDetails}>Details</summary>
          {details?.state === "loading" && <p role="status">Loading proposal details…</p>}
          {details?.state === "error" && <p role="status">Could not load proposal details.</p>}
          {details?.state === "conflict" && <p role="status">This proposal changed. It cannot be approved.</p>}
          {details?.state === "ready" && <ProposalRows proposal={details.proposal} />}
        </details>
      )}
      {error && <p className="feed-error" role="status">{error}</p>}
      {brief.why_now && <p className="feed-why"><strong>Why now</strong> <bdi>{display(brief.why_now)}</bdi></p>}
      <div className="feed-more" id={moreId} hidden={!expanded}>
      {brief.recommend && (
        <p><strong>Recommend</strong> <bdi>{display(brief.recommend.label)}</bdi> — because <bdi>{display(brief.recommend.because)}</bdi></p>
      )}
      {brief.options.length > 0 && (
        <p><strong>Other options</strong> {brief.options.map(({ label }, index) => (
          <span key={index}>{index > 0 && ", "}<bdi>{display(label)}</bdi></span>
        ))}</p>
      )}
      {brief.default && (
        <p><strong>If you ignore it</strong> <DefaultOutcome fallback={brief.default} kind={brief.kind} /></p>
      )}
      <BriefContext sources={brief.context} />
      <div className="feed-feedback" role="group" aria-label="Brief feedback">
        {feedback.map(([tag, label]) => (
          <button key={tag} type="button" disabled={missing || busy || brief.feedback.includes(tag)}
            aria-pressed={brief.feedback.includes(tag)}
            onClick={() => void write({ route: "feedback", body: { id, tag } })}>{label}</button>
        ))}
      </div>
      </div>
    </article>
  );
}
