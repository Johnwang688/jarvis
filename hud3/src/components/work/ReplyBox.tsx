import { canSendWorkReply } from "./workApi";

export function ReplyBox({ text, sending, notice, onChange, onSend }: {
  text: string;
  sending: boolean;
  notice?: { text: string; error: boolean };
  onChange(text: string): void;
  onSend(): void;
}) {
  const canSend = !sending && canSendWorkReply(text);

  return (
    <form className="work-reply" onSubmit={(event) => {
      event.preventDefault();
      if (canSend) onSend();
    }}>
      {notice && <p className={notice.error ? "work-detail-error" : undefined} role="status">{notice.text}</p>}
      <textarea name="reply" aria-label="Reply to this thread" aria-describedby="work-reply-hint"
        placeholder="Reply to this thread…" rows={2} value={text} readOnly={sending}
        onChange={(event) => onChange(event.target.value)}
        onKeyDown={(event) => {
          const { isComposing, keyCode } = event.nativeEvent;
          if (event.key !== "Enter" || event.shiftKey || isComposing || keyCode === 229) return;
          event.preventDefault();
          // A held Enter repeats; only a fresh press sends (a held key must not resend after a timeout).
          if (canSend && !event.repeat) onSend();
        }} />
      <div className="work-reply-actions">
        <span id="work-reply-hint">Sends now as its next turn</span>
        <button type="submit" disabled={!canSend}>Send</button>
      </div>
    </form>
  );
}
