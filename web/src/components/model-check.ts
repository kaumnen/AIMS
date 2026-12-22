import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";

import { checkModels, type ListedPrice, modelsQuery, type ProfileInfo } from "@/api/launch";
import { runQuery } from "@/api/run";
import { ended } from "@/api/runs";
import { isProblem } from "@/api/session";

import { useLive } from "./live";

export const CHECK_TEXT = {
  ok: "ok",
  warn: "works with warnings",
  fail: "failed",
  running: "checking",
  none: "never checked",
  cut: "check stopped before it got here",
} as const;

// The calls a check of `profiles` makes, with what their input and output prices say of the cost.
// `listedOf` finds the list price of a profile that sets none. A price not known may cost.
export function checkCalls(
  profiles: readonly ProfileInfo[],
  listedOf: (p: ProfileInfo) => ListedPrice | null | undefined,
): string {
  const prices = profiles.flatMap((p) => {
    const l = listedOf(p);
    return [p.price?.input ?? l?.input_usd, p.price?.output ?? l?.output_usd];
  });
  if (prices.some((x) => x !== undefined && x > 0)) return "a few small paid calls per profile";
  const known = !prices.includes(undefined);
  return `a few small calls per profile${known ? "" : ", which may cost a little"}`;
}

// how often the models and the check's run are read while a check runs, in case the stream
// misses its end
const POLL_MS = 3000;

// Whether the models read name check run `run` as ended.
const checkEnded = (data: { profiles: ProfileInfo[] } | undefined, run: string) =>
  (data?.profiles ?? []).some((p) => p.check?.run_id === run && p.check.status !== "running");

// One provider check at a time: the profiles it covers from the click until its run ends, then
// the models query again for the result.
export function useModelCheck() {
  const qc = useQueryClient();
  const live = useLive();
  // `run` is null while the check is being started
  const [checking, setChecking] = useState<{ run: string | null; profiles: string[] } | null>(null);
  // A check may be paid for, so a second click before the page shows the first starts nothing.
  const starting = useRef(false);
  const [problem, setProblem] = useState<string | null>(null);
  const run = checking?.run ?? null;
  useEffect(() => {
    if (run === null) return;
    return live.on("run", (m) => {
      if (m.run.run_id !== run || !ended(m.run)) return;
      setChecking(null);
      void qc.invalidateQueries({ queryKey: modelsQuery.queryKey });
    });
  }, [live, qc, run]);
  // No profile names a check cancelled in the queue, so its run is read too. Once it ended,
  // the models are read once more for the result.
  const job = useQuery({
    ...runQuery(run ?? ""),
    enabled: run !== null,
    refetchInterval: (q) => (q.state.data && ended(q.state.data.run) ? false : POLL_MS),
  });
  const over = job.data !== undefined && ended(job.data.run);
  useEffect(() => {
    if (over) void qc.invalidateQueries({ queryKey: modelsQuery.queryKey });
  }, [over, qc]);
  const models = useQuery({
    ...modelsQuery,
    enabled: run !== null,
    refetchInterval: (q) =>
      run === null || over || checkEnded(q.state.data, run) ? false : POLL_MS,
  });
  const current =
    checking !== null && (run === null || !(over || checkEnded(models.data, run)))
      ? checking
      : null;
  const check = async (profiles: string[]) => {
    if (starting.current || current !== null) return;
    starting.current = true;
    setChecking({ run: null, profiles });
    setProblem(null);
    try {
      setChecking({ run: await checkModels(profiles), profiles });
    } catch (e) {
      setChecking(null);
      setProblem(isProblem(e) ? (e.detail ?? e.title) : "The check did not start.");
    } finally {
      starting.current = false;
    }
  };
  return { checking: current?.profiles ?? null, problem, check };
}
