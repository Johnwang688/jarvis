import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { ReplyBox } from "../src/components/work/ReplyBox";

it("lets the IME commit a candidate with Enter without sending the reply", () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const host = document.body.appendChild(document.createElement("div"));
  const root = createRoot(host);
  const send = vi.fn();
  try {
    act(() => root.render(<ReplyBox text="確認" sending={false} onChange={() => {}} onSend={send} />));
    const reply = host.querySelector("textarea")!;
    // Some browsers report isComposing=false on the Enter that commits a candidate.
    act(() => reply.dispatchEvent(new KeyboardEvent("keydown", {
      key: "Enter", keyCode: 229, isComposing: false, bubbles: true, cancelable: true,
    })));
    expect(send).not.toHaveBeenCalled();
  } finally {
    act(() => root.unmount());
    host.remove();
    vi.unstubAllGlobals();
  }
});
