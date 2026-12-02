import { useEffect, useState } from "react";
import { readWorkDetail, WORK_DETAIL_ERROR, type WorkDetail } from "./workApi";

const POLL_MS = 5_000;

export function useThreadDetail(threadId: string, revision: number) {
  const [detail, setDetail] = useState<WorkDetail>();
  const [error, setError] = useState<string>();

  useEffect(() => {
    let active: AbortController | undefined;
    let timer: ReturnType<typeof setInterval> | undefined;

    async function poll() {
      if (document.hidden || active) return;
      const request = new AbortController();
      active = request;
      try {
        const next = await readWorkDetail(threadId, request.signal);
        if (active !== request) return;
        setDetail(next);
        setError(undefined);
      } catch (problem) {
        if (active === request) setError(problem instanceof Error ? problem.message : WORK_DETAIL_ERROR);
      } finally {
        if (active === request) active = undefined;
      }
    }

    function stop() {
      clearInterval(timer);
      timer = undefined;
      const request = active;
      active = undefined;
      request?.abort();
    }

    function syncVisibility() {
      if (document.hidden) stop();
      else if (timer === undefined) {
        void poll();
        timer = setInterval(poll, POLL_MS);
      }
    }

    document.addEventListener("visibilitychange", syncVisibility);
    syncVisibility();
    return () => {
      document.removeEventListener("visibilitychange", syncVisibility);
      stop();
    };
  }, [threadId, revision]);

  return { detail, error };
}
