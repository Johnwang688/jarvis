import { apiFetch } from "../../api";

interface VaultLocation {
  ref: string;
  kind: string;
  name: string;
}

interface VaultSummary extends VaultLocation {
  description: string;
  updated: string;
  status: string;
}

export type VaultRow = (VaultLocation & { readable: false }) | (VaultSummary & { readable: true });

export interface VaultEntry extends VaultSummary {
  source: string;
  replaced_by: string;
  body: string;
  revision: string;
}

type VaultRoute = "vault" | "vaultRead" | "vaultEdit" | "vaultArchive";

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isLocation(value: Record<string, unknown>): value is Record<string, unknown> & VaultLocation {
  return typeof value.ref === "string" && typeof value.kind === "string" && typeof value.name === "string";
}

function hasSummary(value: Record<string, unknown>): boolean {
  return typeof value.description === "string" && typeof value.updated === "string"
    && typeof value.status === "string";
}

function isRow(value: unknown): value is VaultRow {
  return record(value) && isLocation(value)
    && (value.readable === false || (value.readable === true && hasSummary(value)));
}

function isEntry(value: unknown, ref: string): value is VaultEntry {
  return record(value) && isLocation(value) && value.ref === ref && hasSummary(value)
    && typeof value.source === "string" && typeof value.replaced_by === "string"
    && typeof value.body === "string" && typeof value.revision === "string"
    && /^[a-f0-9]{64}$/.test(value.revision);
}

async function request(route: VaultRoute, fallback: string, body?: object, signal?: AbortSignal): Promise<unknown> {
  const response = await apiFetch(route, {
    signal, cache: "no-store", redirect: "error",
    ...(body && {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    }),
  });
  const value: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new Error(record(value) && typeof value.error === "string" && value.error ? value.error : fallback);
  }
  return value;
}

// The window unmounts this view on tab changes. A remount reads the list after
// any write that was still running when the owner left the tab.
let pendingWrite: Promise<unknown> | undefined;

export async function listVault(signal: AbortSignal): Promise<VaultRow[]> {
  await pendingWrite?.catch(() => undefined);
  signal.throwIfAborted();
  const value = await request("vault", "Vault is unavailable.", undefined, signal);
  if (!record(value) || !Array.isArray(value.entries) || !value.entries.every(isRow)) {
    throw new Error("Could not read the vault list.");
  }
  return value.entries;
}

export async function readEntry(ref: string, signal: AbortSignal): Promise<VaultEntry> {
  const value = await request("vaultRead", "Could not read this entry.", { ref }, signal);
  if (!isEntry(value, ref)) throw new Error("Could not read this entry.");
  return value;
}

function write<T>(operation: () => Promise<T>): Promise<T> {
  if (pendingWrite) return Promise.reject(new Error("A vault write is already in progress."));
  const result = operation().finally(() => { pendingWrite = undefined; });
  pendingWrite = result;
  return result;
}

export function editEntry({ ref, revision }: VaultEntry, body: string): Promise<VaultEntry> {
  return write(async () => {
    const value = await request("vaultEdit", "Could not save this entry.", { ref, revision, body });
    if (!isEntry(value, ref)) throw new Error("Could not read the saved entry.");
    return value;
  });
}

export function archiveEntry({ ref, revision }: VaultEntry, replacedBy: string): Promise<void> {
  return write(async () => {
    const body = replacedBy ? { ref, revision, replaced_by: replacedBy } : { ref, revision };
    const value = await request("vaultArchive", "Could not archive this entry.", body);
    if (!record(value) || value.archived !== ref) throw new Error("Could not confirm the archive.");
  });
}
