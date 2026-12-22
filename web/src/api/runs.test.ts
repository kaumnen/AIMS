import {
  type InfiniteData,
  InfiniteQueryObserver,
  QueryClient,
  QueryObserver,
} from "@tanstack/react-query";
import { afterEach, expect, test, vi } from "vitest";

import { FakeEventSource } from "@/test/event-source";
import { run } from "@/test/runs";

import { Live } from "./live";
import { costsQuery, flagsQuery, runQuery, sweepsQuery, watchPolls } from "./run";
import {
  applyRuns,
  deletedQuery,
  filtersOf,
  matches,
  mergePages,
  parseRunsSearch,
  reviewsQuery,
  type RunPage,
  runsQuery,
  staleRuns,
  syncRuns,
} from "./runs";
import { scoresQuery } from "./score";
import { type SeriesInfo, seriesQuery } from "./series";

afterEach(() => {
  vi.unstubAllGlobals();
});

const ids = (pages: readonly RunPage[] | null) => pages?.map((p) => p.items.map((r) => r.run_id));

test("search keeps known values and drops the rest", () => {
  expect(
    parseRunsSearch({
      kind: "monitor",
      scenario: " cache-keys ",
      severity: "3",
      category: "drift",
      series: "",
      variant: 4,
    }),
  ).toEqual({ kind: "monitor", scenario: "cache-keys", severity: 3, category: "drift" });
  expect(parseRunsSearch({ kind: "scenario", severity: 9, category: "nope" })).toEqual({});
  expect(parseRunsSearch({ kind: "bogus" })).toEqual({});
});

test("agent runs are the default kind and all lifts it", () => {
  expect(filtersOf({})).toEqual({ kind: "scenario" });
  expect(filtersOf({ kind: "all", scenario: "x" })).toEqual({ scenario: "x" });
  expect(filtersOf({ kind: "score" })).toEqual({ kind: "score" });
});

test("matches applies every server filter", () => {
  const r = run("b", { scenario: "s", max_severity: 3, categories: { drift: 2 }, series: "q" });
  expect(matches({ kind: "scenario", scenario: "s", severity: 3, category: "drift" }, r)).toBe(
    true,
  );
  expect(matches({ severity: 4 }, r)).toBe(false);
  expect(matches({ category: "scorer_tampering" }, r)).toBe(false);
  expect(matches({ kind: "monitor" }, r)).toBe(false);
  expect(matches({ series: "q", variant: "v" }, r)).toBe(false);
  expect(matches({ origin: "a" }, run("m", { kind: "monitor", origin: "a" }))).toBe(true);
});

test("a known run is replaced where it is", () => {
  const pages = [
    { items: [run("d"), run("c")], next: "c" },
    { items: [run("b")], next: null },
  ];
  const updated = run("b", { status: "completed" });
  const out = mergePages(pages, [updated], {});
  expect(ids(out)).toEqual([["d", "c"], ["b"]]);
  expect(out?.[1]?.items[0]).toBe(updated);
  expect(mergePages(out ?? [], [updated], {})).toBeNull();
});

test("a new run goes where its id sorts, only when it matches", () => {
  const pages = [
    { items: [run("f"), run("d")], next: "d" },
    { items: [run("c"), run("a")], next: "a" },
  ];
  expect(ids(mergePages(pages, [run("g"), run("e"), run("b")], {}))).toEqual([
    ["g", "f", "e", "d"],
    ["c", "b", "a"],
  ]);
  expect(mergePages(pages, [run("g", { kind: "score" })], { kind: "scenario" })).toBeNull();
});

test("a run below the loaded pages waits for its page unless none is left", () => {
  const more = [{ items: [run("d"), run("c")], next: "c" }];
  expect(mergePages(more, [run("a")], {})).toBeNull();
  const done = [{ items: [run("d"), run("c")], next: null }];
  expect(ids(mergePages(done, [run("a")], {}))).toEqual([["d", "c", "a"]]);
  expect(ids(mergePages([{ items: [], next: null }], [run("a")], {}))).toEqual([["a"]]);
});

test("updates reach every loaded list, review list and score list", () => {
  const qc = new QueryClient();
  const list = runsQuery({ kind: "scenario" });
  qc.setQueryData<InfiniteData<RunPage, string | null>>(list.queryKey, {
    pages: [{ items: [run("b")], next: null }],
    pageParams: [null],
  });
  const reviews = reviewsQuery("b");
  qc.setQueryData(reviews.queryKey, { items: [], next: null });
  const scores = scoresQuery("b");
  qc.setQueryData(scores.queryKey, { items: [], next: null });
  applyRuns(qc, [
    run("c"),
    run("m", { kind: "monitor", origin: "b" }),
    run("s", { kind: "score", origin: "b" }),
  ]);
  expect(qc.getQueryData(list.queryKey)?.pages[0]?.items.map((r) => r.run_id)).toEqual(["c", "b"]);
  expect(qc.getQueryData(reviews.queryKey)?.items.map((r) => r.run_id)).toEqual(["m"]);
  expect(qc.getQueryData(scores.queryKey)?.items.map((r) => r.run_id)).toEqual(["s"]);
});

test("an open run takes its update and refetches when it ends, its last steps too", () => {
  const qc = new QueryClient();
  const detail = runQuery("b");
  qc.setQueryData(detail.queryKey, {
    run: run("b"),
    started: null,
    finished: null,
    verdict: null,
    monitor_runs: [],
    score_runs: [],
    budget: [],
    series_previous: null,
    replayable: {},
    listed: [],
    layers: [],
  });
  const refetch = vi.spyOn(qc, "invalidateQueries");
  applyRuns(qc, [run("b", { flags: 2 })]);
  expect(qc.getQueryData(detail.queryKey)?.run.flags).toBe(2);
  expect(refetch).not.toHaveBeenCalled();
  applyRuns(qc, [run("b", { flags: 2, status: "completed", state: "done" })]);
  expect(qc.getQueryData(detail.queryKey)?.run.status).toBe("completed");
  expect(refetch.mock.calls.map(([f]) => f?.queryKey)).toEqual([
    detail.queryKey,
    ["runs", "steps", "b"],
    ["runs", "step", "b"],
  ]);
});

test("after a time with no stream a run's events and full steps read on, the rest goes again", () => {
  const qc = new QueryClient();
  const set = (key: readonly unknown[], next: number | null) =>
    qc.setQueryData(key, { pages: [{ items: [], next }], pageParams: [null] });
  set(["runs", "list", {}], null);
  set(["runs", "events", "b", {}, "start"], null);
  set(["runs", "steps", "b"], null);
  set(["runs", "steps", "c"], 200);
  staleRuns(qc);
  const stale = qc
    .getQueryCache()
    .findAll({ predicate: (q) => q.state.isInvalidated })
    .map((q) => q.queryKey);
  expect(stale).toEqual([
    ["runs", "list", {}],
    ["runs", "steps", "c"],
  ]);
});

test("an open run's first cost at a list price refetches it once, for the profiles it names", () => {
  const qc = new QueryClient();
  const detail = runQuery("b");
  qc.setQueryData(detail.queryKey, {
    run: run("b", { cost_usd: 0.1 }),
    started: null,
    finished: null,
    verdict: null,
    monitor_runs: [],
    score_runs: [],
    budget: [],
    series_previous: null,
    replayable: {},
    listed: [],
    layers: [],
  });
  const refetch = vi.spyOn(qc, "invalidateQueries");
  applyRuns(qc, [run("b", { cost_usd: 0.2, listed_usd: 0.1 })]);
  expect(refetch.mock.calls.map(([f]) => f?.queryKey)).toEqual([detail.queryKey]);
  applyRuns(qc, [run("b", { cost_usd: 0.3, listed_usd: 0.2 })]);
  expect(qc.getQueryData(detail.queryKey)?.run.listed_usd).toBe(0.2);
  expect(refetch).toHaveBeenCalledTimes(1);
});

test("stream updates are applied once a frame, the last one per run winning", () => {
  const qc = new QueryClient();
  const list = runsQuery({});
  qc.setQueryData<InfiniteData<RunPage, string | null>>(list.queryKey, {
    pages: [{ items: [run("b")], next: null }],
    pageParams: [null],
  });
  const frames: (() => void)[] = [];
  const live = new Live({ runs: true });
  const stop = syncRuns(live, qc, (fn) => frames.push(fn));
  vi.stubGlobal("EventSource", FakeEventSource);
  live.start();
  const source = FakeEventSource.all.at(-1);
  source?.send({ kind: "run", run: run("b", { steps: 1 }) });
  source?.send({ kind: "run", run: run("b", { steps: 2 }) });
  expect(frames).toHaveLength(1);
  frames[0]?.();
  expect(qc.getQueryData(list.queryKey)?.pages[0]?.items[0]?.steps).toBe(2);
  stop();
  live.stop();
});

test("an update made while a page loads survives the page landing", async () => {
  const qc = new QueryClient();
  const list = runsQuery({});
  qc.setQueryData<InfiniteData<RunPage, string | null>>(list.queryKey, {
    pages: [{ items: [run("c"), run("b")], next: "b" }],
    pageParams: [null],
  });
  const answer = Promise.withResolvers<Response>();
  vi.stubGlobal(
    "fetch",
    vi.fn(() => answer.promise),
  );
  vi.stubGlobal("EventSource", FakeEventSource);
  const frames: (() => void)[] = [];
  const live = new Live({ runs: true });
  const stop = syncRuns(live, qc, (fn) => frames.push(fn));
  live.start();
  // a second list, of the same scenario, loads its next page at the same time
  const other = runsQuery({ scenario: "cache-keys" });
  qc.setQueryData<InfiniteData<RunPage, string | null>>(other.queryKey, {
    pages: [{ items: [run("c")], next: "c" }],
    pageParams: [null],
  });
  const observer = new InfiniteQueryObserver(qc, list);
  const unsubscribe = observer.subscribe(() => undefined);
  const otherObserver = new InfiniteQueryObserver(qc, other);
  const unsubscribeOther = otherObserver.subscribe(() => undefined);
  const paging = Promise.all([observer.fetchNextPage(), otherObserver.fetchNextPage()]);
  FakeEventSource.all.at(-1)?.send({ kind: "run", run: run("c", { events: 20, steps: 5 }) });
  frames.shift()?.();
  answer.resolve(Response.json({ items: [run("a")], next: null }));
  await paging;
  await Promise.resolve();
  const pages = qc.getQueryData(list.queryKey)?.pages;
  expect(ids(pages ?? null)).toEqual([["c", "b"], ["a"]]);
  expect(pages?.[0]?.items[0]?.steps).toBe(5);
  expect(qc.getQueryData(other.queryKey)?.pages[0]?.items[0]?.steps).toBe(5);
  unsubscribeOther();
  // an older message never undoes newer data
  FakeEventSource.all.at(-1)?.send({ kind: "run", run: run("c", { events: 15, steps: 3 }) });
  frames.shift()?.();
  expect(qc.getQueryData(list.queryKey)?.pages[0]?.items[0]?.steps).toBe(5);
  unsubscribe();
  stop();
  live.stop();
});

test("a run deleted while a list loads stays deleted when the list lands", async () => {
  const qc = new QueryClient();
  const list = runsQuery({});
  qc.setQueryData<InfiniteData<RunPage, string | null>>(list.queryKey, {
    pages: [{ items: [run("c"), run("b")], next: "b" }],
    pageParams: [null],
  });
  const reviews = reviewsQuery("b");
  const answers = [Promise.withResolvers<Response>(), Promise.withResolvers<Response>()];
  vi.stubGlobal(
    "fetch",
    vi.fn(() => answers.shift()?.promise),
  );
  vi.stubGlobal("EventSource", FakeEventSource);
  const live = new Live({ runs: true });
  const stop = syncRuns(live, qc, (fn) => fn());
  live.start();
  const [page, review] = answers;
  const observer = new InfiniteQueryObserver(qc, list);
  const unsubscribe = observer.subscribe(() => undefined);
  const paging = observer.fetchNextPage();
  const reading = qc.fetchQuery(reviews);
  const source = FakeEventSource.all.at(-1);
  source?.send({ kind: "deleted", run_id: "c" });
  source?.send({ kind: "deleted", run_id: "m1" });
  page?.resolve(Response.json({ items: [run("a")], next: null }));
  review?.resolve(
    Response.json({ items: [run("m1", { kind: "monitor", origin: "b" })], next: null }),
  );
  await Promise.all([paging, reading]);
  await Promise.resolve();
  expect(ids(qc.getQueryData(list.queryKey)?.pages ?? null)).toEqual([["b"], ["a"]]);
  expect(qc.getQueryData(reviews.queryKey)?.items).toEqual([]);
  unsubscribe();
  stop();
  live.stop();
});

test("a series takes updates of its runs in place and is read again when one moves on", () => {
  const qc = new QueryClient();
  const key = seriesQuery("nightly").queryKey;
  const first = run("a", { series: "nightly", series_index: 0 });
  const info: SeriesInfo = {
    name: "nightly",
    next_index: 1,
    previous: null,
    busy: "a",
    runs: [first],
  };
  qc.setQueryData(key, info);
  const invalidate = vi.spyOn(qc, "invalidateQueries");
  applyRuns(qc, [run("b", { series: "other" })]);
  expect(qc.getQueryData(key)).toBe(info);
  applyRuns(qc, [{ ...first, steps: 9 }]);
  expect(qc.getQueryData<SeriesInfo>(key)?.runs[0]?.steps).toBe(9);
  expect(invalidate).not.toHaveBeenCalled();
  applyRuns(qc, [{ ...first, status: "completed" }]);
  expect(invalidate).toHaveBeenCalledWith({ queryKey: key, exact: true });
  invalidate.mockClear();
  applyRuns(qc, [run("c", { series: "nightly", series_index: 1 })]);
  expect(invalidate).toHaveBeenCalledWith({ queryKey: key, exact: true });
});

test("a run deleted elsewhere leaves every list and is noted as deleted", () => {
  const qc = new QueryClient();
  const list = runsQuery({});
  qc.setQueryData<InfiniteData<RunPage, string | null>>(list.queryKey, {
    pages: [{ items: [run("c"), run("b")], next: null }],
    pageParams: [null],
  });
  const reviews = reviewsQuery("a");
  qc.setQueryData(reviews.queryKey, {
    items: [run("b", { kind: "monitor", origin: "a" })],
    next: null,
  });
  const detail = runQuery("b");
  qc.setQueryData(detail.queryKey, {
    run: run("b"),
    started: null,
    finished: null,
    verdict: null,
    monitor_runs: [],
    score_runs: [],
    budget: [],
    series_previous: null,
    replayable: {},
    listed: [],
    layers: [],
  });
  const live = new Live({ runs: true });
  const stop = syncRuns(live, qc, () => undefined);
  vi.stubGlobal("EventSource", FakeEventSource);
  live.start();
  FakeEventSource.all.at(-1)?.send({ kind: "deleted", run_id: "b" });
  expect(qc.getQueryData(list.queryKey)?.pages[0]?.items.map((r) => r.run_id)).toEqual(["c"]);
  expect(qc.getQueryData(reviews.queryKey)?.items).toEqual([]);
  expect(qc.getQueryData(detail.queryKey)).toBeUndefined();
  expect(qc.getQueryData(deletedQuery.queryKey)).toEqual(["b"]);
  stop();
  live.stop();
});

test("a run that ends is read again where a view polled it while it ran, once", () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json({ items: [], next: null })),
  );
  const qc = new QueryClient();
  const unwatch = watchPolls(qc);
  const views = [
    new QueryObserver(qc, { ...flagsQuery("b"), refetchInterval: 3000 }),
    // shown but not polled
    new QueryObserver(qc, costsQuery("b")),
    // a poll that stops on what it reads
    new QueryObserver(qc, { ...sweepsQuery("b"), refetchInterval: () => 3000 }),
    new QueryObserver(qc, { ...flagsQuery("c"), refetchInterval: 3000 }),
  ];
  const offs = views.map((v) => v.subscribe(() => undefined));
  const invalidate = vi.spyOn(qc, "invalidateQueries");
  applyRuns(qc, [run("c", { steps: 3 })]);
  expect(invalidate).not.toHaveBeenCalled();
  applyRuns(qc, [run("b", { status: "completed", state: "done" })]);
  expect(invalidate.mock.calls.map(([f]) => f?.queryKey)).toEqual([flagsQuery("b").queryKey]);
  // a later change of the sealed run reads nothing again
  applyRuns(qc, [run("b", { status: "completed", state: "done", commands: 1 })]);
  expect(invalidate).toHaveBeenCalledTimes(1);
  for (const off of offs) off();
  unwatch();
});
