import { useEffect, useRef, useState } from "react";
import { focusAfterSwap } from "../paneFocus";
import { archiveEntry, editEntry, listVault, readEntry, type VaultEntry, type VaultRow } from "./vaultApi";

const kinds = [
  ["all", "All"], ["person", "People"], ["project", "Projects"],
  ["preference", "Preferences"], ["style", "Style"], ["fact", "Facts"],
  ["commitments", "Commitments"], ["USER", "About you"],
] as const;
type KindFilter = typeof kinds[number][0];
// `revision` is the one the draft was written against. A retry after a conflict keeps it, so it
// conflicts again instead of overwriting the other window's newer body.
type EditDraft = { type: "edit"; body: string; revision: string; error: string; reopenOnSelect: boolean };
type EntryAction = EditDraft | { type: "archive"; replacedBy: string };

// The Vault tab unmounts on navigation. Keep drafts in memory for this window.
const drafts = new Map<string, EditDraft>();

function isRoot(ref: string) {
  return ref === "USER" || ref === "commitments";
}

function kindOf(row: VaultRow) {
  return isRoot(row.ref) ? row.ref : row.kind;
}

function entryName({ ref, name, description }: { ref: string; name: string; description: string }) {
  if (ref === "USER") return "About you";
  if (ref === "commitments") return "Commitments";
  return name || description;
}

const shortDate = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric", timeZone: "UTC" });

function listDate(updated: string) {
  const date = new Date(updated);
  return Number.isFinite(date.getTime()) ? shortDate.format(date) : updated;
}

export function VaultView() {
  const [rows, setRows] = useState<VaultRow[] | null>(null);
  const [listError, setListError] = useState("");
  const [reload, setReload] = useState(0);
  const [kind, setKind] = useState<KindFilter>("all");
  const [query, setQuery] = useState("");
  const [selected, setSelected] = useState<string | null>(null);
  // A narrow view shows the list or the entry, one at a time; a wide view shows both and ignores this.
  const [pane, setPane] = useState<"list" | "entry">("list");
  const [entry, setEntry] = useState<VaultEntry | null>(null);
  const [entryError, setEntryError] = useState("");
  const [action, setAction] = useState<EntryAction | null>(null);
  const [writing, setWriting] = useState(false);
  // A background re-read after a failed save is running (see refreshEntry).
  const [refreshing, setRefreshing] = useState(false);
  const readRequest = useRef<AbortController | null>(null);
  const writeInProgress = useRef(false);
  const mounted = useRef(true);

  useEffect(() => {
    const request = new AbortController();
    const { signal } = request;
    void listVault(signal).then((nextRows) => {
      if (signal.aborted) return;
      setRows(nextRows);
      setListError("");
    }).catch((error: unknown) => {
      if (!signal.aborted) setListError(error instanceof Error && error.message ? error.message : "Vault is unavailable.");
    });
    return () => request.abort();
  }, [reload]);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      readRequest.current?.abort();
    };
  }, []);

  async function selectEntry(ref: string) {
    if (writeInProgress.current) return;
    readRequest.current?.abort();
    setRefreshing(false);
    const request = new AbortController();
    readRequest.current = request;
    setSelected(ref);
    setPane("entry");
    focusAfterSwap(document, '[data-panel="vault"] .library-back');
    setEntry(null);
    setEntryError("");
    setAction(null);
    try {
      const next = await readEntry(ref, request.signal);
      if (!request.signal.aborted) {
        setEntry(next);
        const draft = drafts.get(ref);
        if (draft?.reopenOnSelect) setAction(draft);
      }
    } catch (error) {
      if (!request.signal.aborted) {
        setEntryError(error instanceof Error && error.message ? error.message : "Could not read this entry.");
      }
    }
  }

  // After a failed save, fetch the entry again in the background. The draft keeps the revision it
  // was written against (so a retry still conflicts), but Cancel then shows the newer body and the
  // next Edit starts from it. Edit waits for it; a new selection or any write cancels it, so a late
  // answer never replaces a newer save or brings back an archived entry.
  async function refreshEntry(ref: string) {
    readRequest.current?.abort();
    const request = new AbortController();
    readRequest.current = request;
    setRefreshing(true);
    try {
      const next = await readEntry(ref, request.signal);
      if (!request.signal.aborted && mounted.current) setEntry(next);
    } catch {
      // Keep showing what was read before; the draft and its error are still on screen.
    } finally {
      if (readRequest.current === request && mounted.current) setRefreshing(false);
    }
  }

  function changeAction(next: EntryAction | null) {
    setEntryError("");
    setAction(next);
  }

  function cancelAction() {
    if (entry && action?.type === "edit") drafts.delete(entry.ref);
    changeAction(null);
  }

  async function writeEntry() {
    if (!entry || !action || writeInProgress.current || unavailableReplacement) return;
    writeInProgress.current = true;
    readRequest.current?.abort();
    setRefreshing(false);
    setWriting(true);
    setEntryError("");
    try {
      if (action.type === "edit") {
        const saved = await editEntry({ ...entry, revision: action.revision }, action.body);
        drafts.delete(entry.ref);
        if (mounted.current) setEntry(saved);
      } else {
        await archiveEntry(entry, action.replacedBy);
        if (mounted.current) {
          setRows((current) => current?.filter((row) => row.ref !== entry.ref) ?? null);
          setSelected(null);
          setEntry(null);
        }
      }
      if (mounted.current) setAction(null);
    } catch (error) {
      const message = error instanceof Error && error.message ? error.message : "Could not write this entry.";
      if (action.type === "edit") {
        const draft = { ...action, error: message, reopenOnSelect: action.reopenOnSelect || !mounted.current };
        drafts.set(entry.ref, draft);
        if (mounted.current) {
          setAction(draft);
          void refreshEntry(entry.ref);
        }
      } else if (mounted.current) {
        setEntryError(message);
      }
    } finally {
      writeInProgress.current = false;
      if (mounted.current) {
        setWriting(false);
        setReload((current) => current + 1);
      }
    }
  }

  const needle = query.trim().toLowerCase();
  const counts = new Map<string, number>();
  for (const row of rows ?? []) {
    const key = kindOf(row);
    counts.set(key, (counts.get(key) ?? 0) + 1);
  }
  const filtered = (rows ?? []).filter((row) =>
    (kind === "all" || kindOf(row) === kind) &&
    (row.name.toLowerCase().includes(needle) ||
      (row.readable && (entryName(row).toLowerCase().includes(needle) || row.description.toLowerCase().includes(needle)))));
  const replacements = entry && action?.type === "archive" ? (rows ?? []).filter((row) =>
    row.readable && row.status === "active" && row.kind === entry.kind && row.ref !== entry.ref && !isRoot(row.ref)) : [];
  const unavailableReplacement = action?.type === "archive" && action.replacedBy &&
    !replacements.some((row) => row.ref === action.replacedBy) ? action.replacedBy : "";
  const error = action?.type === "edit" && !writing ? action.error : entryError;

  return (
    <section className="library-view" data-panel="vault" data-pane={selected ? pane : "list"} aria-labelledby="panel-vault">
      <nav className="agent-panel library-column vault-kinds" aria-labelledby="vault-kinds">
        <h2 className="library-heading" id="vault-kinds">Kinds</h2>
        {kinds.map(([value, label]) => (
          <button key={value} type="button" aria-pressed={kind === value} disabled={writing}
            onClick={() => setKind(value)}>
            {/* No counts until the list has loaded: zeros during a load error read as an empty vault. */}
            {label}{rows && <span className="vault-count">{(value === "all" ? rows.length : counts.get(value)) ?? 0}</span>}
          </button>
        ))}
      </nav>
      <div className="agent-panel library-column library-list" aria-label="Vault entries" role="region">
        <h2 className="library-heading" id="panel-vault">Vault</h2>
        <input type="search" aria-label="Search memory" placeholder="Search memory…" value={query}
          onInput={(event) => setQuery(event.currentTarget.value)} />
        {listError && <p className="load-error" role="status">{listError}</p>}
        {!rows && !listError && <p role="status">Loading vault…</p>}
        {rows && !filtered.length && <p>No matching entries.</p>}
        {filtered.map((row) => row.readable ? (
          <button key={row.ref} type="button" className="library-card" data-ref={row.ref}
            aria-pressed={selected === row.ref} disabled={writing} onClick={() => void selectEntry(row.ref)}>
            <span className="library-row"><span className="library-tag">{row.kind}</span>
              <time className="library-muted" dateTime={row.updated}>{listDate(row.updated)}</time></span>
            <span className="library-name">{entryName(row)}</span>
            {row.name && row.description && <span className="library-muted library-summary">{row.description}</span>}
          </button>
        ) : (
          <div key={row.ref} className="library-card" data-ref={row.ref}>
            <span className="library-tag">{row.kind}</span>
            {row.name && <span className="library-name">{row.name}</span>}
            <span className="library-muted">Can't read this entry</span>
          </div>
        ))}
      </div>
      <div className="agent-panel library-column library-detail" data-entry role="region" aria-label="Vault entry">
        {selected && <button type="button" className="library-back" onClick={() => {
          setPane("list");
          focusAfterSwap(document, '[data-panel="vault"] .library-card[aria-pressed="true"]');
        }}>Back to entries</button>}
        {!selected && <p>Select an entry to read it.</p>}
        {selected && !entry && !entryError && <p role="status">Loading entry…</p>}
        {entry && <>
          <div className="library-row">
            <span className="library-tag">{entry.kind}</span>
            {!action && <div className="vault-actions">
              <button type="button" disabled={writing || refreshing} onClick={() => changeAction(drafts.get(entry.ref) ??
                { type: "edit", body: entry.body, revision: entry.revision, error: "", reopenOnSelect: false })}>Edit</button>
              {!isRoot(entry.ref) && <button type="button" disabled={writing}
                onClick={() => changeAction({ type: "archive", replacedBy: "" })}>Archive…</button>}
            </div>}
          </div>
          <h2>{entryName(entry)}</h2>
          {entry.name && entry.description && <p>{entry.description}</p>}
          <dl className="vault-metadata">
            <dt>Source</dt><dd>{entry.source}</dd>
            <dt>Updated</dt><dd><time dateTime={entry.updated}>{entry.updated}</time></dd>
            <dt>Status</dt><dd>{entry.status}</dd>
          </dl>
          {action?.type === "edit" ? (
            <textarea name="body" aria-label="Entry body" value={action.body} readOnly={writing} autoFocus
              onInput={(event) => {
                const draft = { ...action, body: event.currentTarget.value };
                drafts.set(entry.ref, draft);
                setAction(draft);
              }} />
          ) : <pre className="library-text">{entry.body}</pre>}
          {action?.type === "archive" && (
            <label className="vault-replacement">Archive this entry? Choose an optional replacement.
              <select name="replaced_by" value={action.replacedBy} disabled={writing} autoFocus
                onChange={(event) => setAction({ type: "archive", replacedBy: event.currentTarget.value })}>
                <option value="">No replacement</option>
                {unavailableReplacement && <option value={unavailableReplacement} disabled>{unavailableReplacement} (unavailable)</option>}
                {replacements.map((row) => <option key={row.ref} value={row.ref}>{row.name}</option>)}
              </select>
            </label>
          )}
          {action && <div className="vault-actions">
            <button type="button" className={action.type === "archive" ? "vault-archive" : "vault-save"}
              disabled={writing || Boolean(unavailableReplacement)} onClick={() => void writeEntry()}>{action.type === "edit" ? "Save" : "Archive"}</button>
            <button type="button" disabled={writing} onClick={cancelAction}>Cancel</button>
          </div>}
        </>}
        {error && <p className="vault-error" role="alert">{error}</p>}
      </div>
    </section>
  );
}
