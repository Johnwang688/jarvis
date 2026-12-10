import type { ReactNode } from "react";
import { span } from "../../Status";
import { statusLabel } from "./WorkList";
import { workTitle } from "./WorkRows";
import { useThreadDetail } from "./useThreadDetail";

export function ThreadDetail({ threadId, revision, onClose, children }: {
  threadId: string;
  revision: number;
  onClose(): void;
  children: ReactNode;
}) {
  const { detail, error } = useThreadDetail(threadId, revision);
  const status = detail && statusLabel(detail);

  return (
    <section className="work-detail" data-detail data-thread={threadId} aria-labelledby="panel-thread">
      <header className="work-detail-bar">
        <h2 id="panel-thread">Thread</h2>
        <button type="button" className="panel-close" aria-label="Close thread" title="Close thread"
          onClick={onClose}>
          <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true">
            <path d="M4 4l8 8M12 4l-8 8" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />
          </svg>
        </button>
      </header>
      <div className="work-detail-content">
        {error && <p className="work-detail-error" role="status">{error}</p>}
        {!detail || !status ? (
          !error && <p>Checking thread…</p>
        ) : (
          <>
            <header className="work-detail-header">
              <div className="work-detail-tags">
                <bdi className="work-thread-project">{detail.project}</bdi>
                <span className="work-state" data-state={status.state}>
                  <span className="work-dot" aria-hidden="true" />
                  {status.label}
                </span>
              </div>
              <h3><bdi>{workTitle(detail.title)}</bdi></h3>
              <dl className="work-facts">
                <dt>Started</dt><dd>{span(Date.now() / 1000 - detail.started_at)} ago</dd>
                <dt>Branch</dt><dd>{detail.branch ? <code dir="auto">{detail.branch}</code> : "—"}</dd>
                <dt>Model</dt><dd><bdi>{detail.provider}</bdi> · <bdi>{detail.model}</bdi></dd>
                <dt>Runs</dt><dd>{detail.run_count ?? "—"}</dd>
              </dl>
            </header>
            {detail.pending_requests > 0 && (
              <p className="work-pending"><strong>T3 is asking ({detail.pending_requests})</strong> · answer it in T3</p>
            )}
            <h4 className="work-messages-heading">Latest messages</h4>
            <div className="work-messages" tabIndex={detail.messages.length ? 0 : undefined} role="region" aria-label="Latest messages">
              {detail.messages.length ? detail.messages.map(({ role, text }, index) => (
                <article className="work-message" data-role={role === "user" ? "user" : "thread"} key={index}>
                  <div>{role === "user" ? "You" : "Thread"}</div>
                  <p dir="auto">{text}</p>
                </article>
              )) : <p>No messages yet.</p>}
            </div>
          </>
        )}
      </div>
      {detail && !detail.drive && children}
    </section>
  );
}
