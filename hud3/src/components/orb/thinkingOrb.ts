import { useLayoutEffect, useRef, useState } from "react";

export const THINKING_EFFECTS = ["swirl", "wave", "scan", "pulse"] as const;
export const EFFECT_MS = 1600;
export const IMPLODE_MS = 700;
export type ThinkingPhase = "hidden" | "thinking" | "imploding";

export function useThinkingOrb(
  thinking: boolean,
  trigger: (effect: string) => void,
  reducedMotion: boolean,
): ThinkingPhase {
  const [phase, setPhase] = useState<ThinkingPhase>(thinking ? "thinking" : "hidden");
  const wasThinking = useRef(false);
  const triggerRef = useRef(trigger);

  useLayoutEffect(() => {
    triggerRef.current = trigger;
  }, [trigger]);

  useLayoutEffect(() => {
    const ended = wasThinking.current && !thinking;
    wasThinking.current = thinking;

    if (thinking) {
      setPhase("thinking");
      if (reducedMotion) return;
      let next = 0;
      const timer = window.setInterval(() => {
        triggerRef.current(THINKING_EFFECTS[next]);
        next = (next + 1) % THINKING_EFFECTS.length;
      }, EFFECT_MS);
      return () => window.clearInterval(timer);
    }

    if (reducedMotion || !ended) {
      setPhase("hidden");
      return;
    }

    triggerRef.current("implode");
    setPhase("imploding");
    const timer = window.setTimeout(() => setPhase("hidden"), IMPLODE_MS);
    return () => window.clearTimeout(timer);
  }, [thinking, reducedMotion]);

  return phase;
}
