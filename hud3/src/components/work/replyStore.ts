import { useSyncExternalStore } from "react";
import { canSendWorkReply, sendWorkReply, WORK_SEND_ERROR } from "./workApi";

interface Reply {
  text: string;
  sending: boolean;
  revision: number;
  notice?: { text: string; error: boolean };
}

const emptyReply: Reply = { text: "", sending: false, revision: 0 };
// Drafts and send locks belong to the page, including while another tab is open.
const replies = new Map<string, Reply>();
const listeners = new Set<() => void>();

function getReply(threadId: string | undefined) {
  return threadId === undefined ? emptyReply : replies.get(threadId) ?? emptyReply;
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

function updateReply(threadId: string, changes: Partial<Reply>) {
  replies.set(threadId, { ...getReply(threadId), ...changes });
  for (const listener of listeners) listener();
}

export function useReply(threadId: string | undefined) {
  return useSyncExternalStore(subscribe, () => getReply(threadId));
}

export function setReplyText(threadId: string, text: string) {
  if (!getReply(threadId).sending) updateReply(threadId, { text });
}

export async function sendReply(threadId: string) {
  const { text, sending, revision } = getReply(threadId);
  if (sending || !canSendWorkReply(text)) return;

  updateReply(threadId, { sending: true, notice: undefined });
  try {
    await sendWorkReply(threadId, text);
    updateReply(threadId, {
      text: "",
      sending: false,
      revision: revision + 1,
      notice: { text: "Sent. Queued as its next turn.", error: false },
    });
  } catch (problem) {
    updateReply(threadId, {
      sending: false,
      notice: { text: problem instanceof Error ? problem.message : WORK_SEND_ERROR, error: true },
    });
  }
}

/** Tests only: forget every draft, notice and lock (the page's lifetime ends). */
export function resetReplies() {
  replies.clear();
  for (const listener of listeners) listener();
}
