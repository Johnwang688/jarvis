import { ReplyBox } from "./ReplyBox";
import { sendReply, setReplyText, useReply } from "./replyStore";
import { ThreadDetail } from "./ThreadDetail";

// An opened thread in the centre split: its detail, its reply box and a close button.
export function ThreadPanel({ threadId, onClose }: { threadId: string; onClose(): void }) {
  const reply = useReply(threadId);
  return (
    <ThreadDetail threadId={threadId} revision={reply.revision} onClose={onClose}>
      <ReplyBox text={reply.text} sending={reply.sending} notice={reply.notice}
        onChange={(text) => setReplyText(threadId, text)}
        onSend={() => { void sendReply(threadId); }} />
    </ThreadDetail>
  );
}
