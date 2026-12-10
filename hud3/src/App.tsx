import { useEffect, useRef, useState, type KeyboardEvent } from "react";
import BootOverlay from "@hud/components/BootOverlay";
import { JarvisOrb } from "./components/orb/JarvisOrb";
import { Jobs, StatusView, useDaemonStatus } from "./Status";
import { ChatPanel } from "./components/chat/ChatPanel";
import { FeedPanel } from "./components/feed/FeedPanel";
import { SkillsView } from "./components/skills/SkillsView";
import { VaultView } from "./components/vault/VaultView";
import { needsOwner, type WorkFilter } from "./components/work/WorkList";
import { ThreadPanel } from "./components/work/ThreadPanel";
import { WorkView } from "./components/work/WorkView";
import { useWork } from "./components/work/useWork";
import { VoicePanel } from "./components/voice/VoicePanel";

const tabs = [
  ["work", "Work"], ["vault", "Vault"], ["skills", "Skills"], ["cron", "Cron"],
] as const;
type View = typeof tabs[number][0];
const viewKey = "hud3.view";
// The thread open beside the Jarvis chat, if any. One at a time: opening
// another thread replaces it, and the Jarvis chat itself never closes.
const openKey = "hud3.open";

function readOpen(): string | null {
  try { return sessionStorage.getItem(openKey) || null; } catch { return null; }
}

function readView(): { tab: View; filter: WorkFilter } {
  try {
    const saved = JSON.parse(sessionStorage.getItem(viewKey) ?? "null");
    const tab = tabs.find(([id]) => id === saved?.tab)?.[0];
    const filter = saved?.filter;
    if (tab && (filter === "all" || filter === "needs-you")) return { tab, filter };
  } catch { /* Storage is optional. */ }
  return { tab: "work", filter: "all" };
}

function VoiceControl() {
  const [open, setOpen] = useState(false);
  const control = useRef<HTMLDivElement>(null);
  const button = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    if (!open) return;
    function escape(event: globalThis.KeyboardEvent) {
      if (event.key !== "Escape") return;
      if (control.current?.contains(document.activeElement)) button.current?.focus();
      setOpen(false);
    }
    function outside(event: MouseEvent) {
      if (event.target instanceof Node && !control.current?.contains(event.target)) setOpen(false);
    }
    document.addEventListener("keydown", escape, true);
    document.addEventListener("click", outside, true);
    return () => {
      document.removeEventListener("keydown", escape, true);
      document.removeEventListener("click", outside, true);
    };
  }, [open]);

  return (
    <div className="agent-voice-control" ref={control}>
      <button ref={button} type="button" aria-expanded={open} aria-controls={open ? "voice-popover" : undefined}
        onClick={() => setOpen((current) => !current)}>Voice</button>
      {open && <div className="agent-voice-popover" id="voice-popover"><VoicePanel /></div>}
    </div>
  );
}

// The startup animation is v2's, unchanged: once per window, skipped by a click
// or a key, never with reduced motion, never over an approval card, and never
// under automation unless its own suite forces it. It is decorative: the
// window loads and polls underneath, and nothing waits on it.
function bootAllowed(): boolean {
  return typeof matchMedia === "function" && (!navigator.webdriver || window.__hudBootForce === true);
}

export default function App() {
  const status = useDaemonStatus();
  const work = useWork();
  const [approvals, setApprovals] = useState(0);
  const [boot] = useState(bootAllowed);
  const [{ tab, filter }, setView] = useState(readView);
  const [decisions, setDecisions] = useState(0);
  const [open, setOpen] = useState(readOpen);
  // Each press of "need you" asks Briefs to show its decisions too: the count is both lists.
  const [showDecisions, setShowDecisions] = useState(0);
  const tabButtons = useRef<(HTMLButtonElement | null)[]>([]);
  const waiting = work && typeof work !== "string" ? work.threads.filter(needsOwner).length : 0;
  const needsYou = waiting + decisions;

  useEffect(() => {
    try {
      sessionStorage.setItem(viewKey, JSON.stringify({ tab, filter }));
    } catch { /* Storage is optional. */ }
  }, [tab, filter]);

  useEffect(() => {
    try {
      if (open) sessionStorage.setItem(openKey, open);
      else sessionStorage.removeItem(openKey);
    } catch { /* Storage is optional. */ }
  }, [open]);

  // A thread that left T3's list (removed, or a stale id from storage) closes.
  const known = !work || typeof work === "string" || !open
    || work.threads.some((thread) => thread.thread_id === open && !thread.message);
  useEffect(() => {
    if (!known) setOpen(null);
  }, [known]);

  function closeThread() {
    const closing = open;
    const panel = document.querySelector("[data-detail]");
    const hadFocus = !!panel && panel.contains(document.activeElement);
    setOpen(null);
    // Focus goes back to the thread's row when the close button had it; the
    // row is absent while another tab shows, and then focus is left alone.
    // Focus the owner has already moved elsewhere is never taken back.
    if (hadFocus && closing) {
      requestAnimationFrame(() => {
        if (document.activeElement && document.activeElement !== document.body) return;
        [...document.querySelectorAll<HTMLElement>("button[data-thread-id]")]
          .find((row) => row.dataset.threadId === closing)?.focus();
      });
    }
  }

  function selectTab(next: View) {
    setView((view) => view.tab === next ? view : { ...view, tab: next });
  }

  function navigateTabs(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    let next: number;
    switch (event.key) {
      case "ArrowLeft": next = (index + tabs.length - 1) % tabs.length; break;
      case "ArrowRight": next = (index + 1) % tabs.length; break;
      case "Home": next = 0; break;
      case "End": next = tabs.length - 1; break;
      default: return;
    }
    event.preventDefault();
    tabButtons.current[next]?.focus();
  }

  return (
    <main className="agent-window">
      {boot && <BootOverlay cardUp={approvals > 0} />}
      <header className="agent-top">
        <JarvisOrb id="orb" size={56} />
        <h1>J.A.R.V.I.S. Agent</h1>
        <div className="agent-tabs" role="tablist" aria-label="Views">
          {tabs.map(([id, name], index) => (
            <button key={id} ref={(button) => { tabButtons.current[index] = button; }} type="button"
              role="tab" id={`tab-${id}`} aria-selected={tab === id} aria-controls="hud3-view"
              tabIndex={tab === id ? 0 : -1} onFocus={() => selectTab(id)} onClick={() => selectTab(id)}
              onKeyDown={(event) => navigateTabs(event, index)}>{name}</button>
          ))}
        </div>
        <div className="agent-top-actions">
          {needsYou > 0 && <button type="button" className="agent-needs-you"
            onClick={() => {
              setView({ tab: "work", filter: "needs-you" });
              if (decisions > 0) setShowDecisions((count) => count + 1);
            }}>{needsYou} need you</button>}
          <VoiceControl />
          <section className="agent-statusbar" data-panel="status" aria-labelledby="panel-status">
            <h2 id="panel-status">Status</h2>
            <StatusView status={status} />
          </section>
        </div>
      </header>
      <div className="agent-grid" data-tab={tab}>
        <div className="agent-view" role="tabpanel" id="hud3-view" aria-labelledby={`tab-${tab}`} tabIndex={0}>
          {tab === "work" && <WorkView work={work} filter={filter} open={known ? open : null} onOpen={setOpen}
            onFilterChange={(next) => setView((view) => ({ ...view, filter: next }))} />}
          {tab === "vault" && <VaultView />}
          {tab === "skills" && <SkillsView />}
          {tab === "cron" && (
            <section className="agent-panel" data-panel="cron" aria-labelledby="panel-cron">
              <h2 id="panel-cron">Cron</h2>
              <Jobs status={status} />
            </section>
          )}
        </div>
        {/* The Jarvis chat is the centre box. An opened thread splits it: the
            thread on the left, the Jarvis chat always on the right. */}
        <div className="agent-center" data-split={open && known ? "" : undefined}>
          {open && known && <ThreadPanel key={open} threadId={open} onClose={closeThread} />}
          <ChatPanel key="jarvis" onApprovalsChange={setApprovals} />
        </div>
        <div className="agent-side">
          <FeedPanel work={work} onDecisionsChange={setDecisions} showDecisions={showDecisions} />
        </div>
      </div>
    </main>
  );
}
