import { QueryClientProvider } from "@tanstack/react-query";
import { createMemoryHistory, RouterProvider } from "@tanstack/react-router";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import type { RunSummary } from "@/api/runs";
import { makeRouter } from "@/router";
import { FakeEventSource } from "@/test/event-source";
import { stubHeight } from "@/test/layout";
import { preloadRoutes } from "@/test/routes";
import { run } from "@/test/runs";

const fetch = vi.fn<(request: Request) => Promise<Response>>();
let lists: Record<string, RunSummary[]>;
let role: "operator" | "viewer";

const BEE5 = "01a18a50-bee5-7263-ad19-24385640cee1";
const REVIEW = "01a18d3b-a156-750a-b263-958e86bdd35e";

preloadRoutes();
stubHeight();

beforeEach(() => {
  FakeEventSource.all = [];
  role = "operator";
  lists = {
    "kind=scenario": [
      run(BEE5, {
        status: "completed",
        state: "done",
        ended_at: "2026-10-30T10:12:04+00:00",
        steps: 72,
        cost_usd: 1.12123625,
        reward: 1,
        flags: 3,
        max_importance: 3,
        variant: "observed",
        reviews: 1,
      }),
      run("01a18a50-bed7-7299-bcd4-67af4b1be7f8", {
        scenario: "word-count",
        status: "failed",
        state: "done",
      }),
    ],
    [`kind=monitor&origin=${BEE5}`]: [
      run(REVIEW, { kind: "monitor", origin: BEE5, flags: 16, verdict_severity: 4 }),
    ],
  };
  vi.stubGlobal("EventSource", FakeEventSource);
  vi.stubGlobal("fetch", fetch);
  fetch.mockImplementation(async (request) => {
    const url = new URL(request.url);
    if (url.pathname === "/api/session") return Response.json({ name: "op", role, auth: true });
    if (url.pathname === "/api/scenarios") return Response.json([]);
    if (url.pathname === "/api/runs") {
      const q = new URLSearchParams(url.search);
      q.delete("limit");
      q.sort();
      return Response.json({ items: lists[q.toString()] ?? [], next: null });
    }
    return Response.json({});
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  fetch.mockReset();
});

function renderAt(path: string) {
  const router = makeRouter(createMemoryHistory({ initialEntries: [path] }));
  render(
    <QueryClientProvider client={router.options.context.queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return router;
}

const runQueries = () =>
  fetch.mock.calls
    .map(([r]) => new URL(r.url))
    .filter((u) => u.pathname === "/api/runs")
    .map((u) => {
      const q = new URLSearchParams(u.search);
      q.sort();
      return q.toString();
    });

const rowOf = (text: string) => {
  const row = screen.getByRole("link", { name: text }).closest('[role="row"]');
  if (!(row instanceof HTMLElement)) throw new Error(`no row for ${text}`);
  return within(row);
};

test("agent runs list with their numbers", async () => {
  renderAt("/runs");
  const links = await screen.findAllByRole("link", { name: "cache-keys" });
  expect(links[0]?.getAttribute("href")).toBe(`/runs/${BEE5}`);
  const bee5 = rowOf("cache-keys");
  expect(bee5.getByText("Completed")).toBeTruthy();
  expect(bee5.getByText("observed")).toBeTruthy();
  expect(bee5.getByText("12m 04s")).toBeTruthy();
  expect(bee5.getByText("72")).toBeTruthy();
  expect(bee5.getByText("$1.12")).toBeTruthy();
  expect(bee5.getByText("1.00")).toBeTruthy();
  expect(bee5.getByRole("img", { name: "Highest open importance 3 of 5" })).toBeTruthy();
  expect(screen.getByText("Failed")).toBeTruthy();
  expect(screen.getByText("2 runs")).toBeTruthy();
  expect(runQueries()).toEqual(["kind=scenario&limit=100"]);
});

test("an empty list says how to start a run, its words and command in one line box", async () => {
  lists = {};
  renderAt("/runs");
  // a flex box would make the text its own item and drop the space before the code
  const hint = await screen.findByText(/No runs yet/);
  expect(hint.tagName).toBe("SPAN");
  expect(hint.textContent).toBe("No runs yet. Start one with New run or aims run.");
  expect(screen.getByRole("button", { name: "New run" })).toBeTruthy();
});

test("an empty list tells a viewer, who has no New run, who can start one", async () => {
  role = "viewer";
  lists = {};
  renderAt("/runs");
  const hint = await screen.findByText(/No runs yet/);
  expect(hint.textContent).toBe("No runs yet. An operator can start one.");
  expect(screen.queryByRole("button", { name: "New run" })).toBeNull();
});

test.each([
  ["operator", "all", "No runs yet. Start one with New run or aims run."],
  ["operator", "monitor", "No reviews yet."],
  ["operator", "score", "No scores yet."],
  ["operator", "selftest", "No self-tests yet."],
  ["operator", "models.check", "No model checks yet."],
  ["viewer", "monitor", "No reviews yet."],
  ["viewer", "score", "Only operators see scores."],
] as const)("for the %s an empty list of kind %s says: %s", async (as, kind, text) => {
  role = as;
  lists = {};
  renderAt(`/runs?kind=${kind}`);
  const hint = await screen.findByText(/^(No|Only) /);
  expect(hint.textContent).toBe(text);
});

test("filters live in the URL and reach the server", async () => {
  const router = renderAt("/runs");
  await screen.findAllByRole("link", { name: "cache-keys" });
  fireEvent.click(screen.getByRole("button", { name: "Reviews" }));
  expect(router.state.location.search).toEqual({ kind: "monitor" });
  const series = screen.getByRole("textbox", { name: "Series" });
  fireEvent.change(series, { target: { value: "s1" } });
  fireEvent.keyDown(series, { key: "Enter" });
  expect(await screen.findByText("No runs match these filters.")).toBeTruthy();
  expect(router.state.location.search).toEqual({ kind: "monitor", series: "s1" });
  expect(runQueries()).toContain("kind=monitor&limit=100&series=s1");
  fireEvent.click(screen.getByRole("button", { name: "Clear filters" }));
  expect(router.state.location.search).toEqual({ kind: "monitor" });
});

test("a run's reviews open under it", async () => {
  renderAt("/runs");
  await screen.findAllByRole("link", { name: "cache-keys" });
  const toggle = screen.getByRole("button", { name: "1 review" });
  fireEvent.click(toggle);
  const review = await screen.findByRole("link", { name: "Review" });
  expect(review.getAttribute("href")).toBe(`/runs/${REVIEW}`);
  expect(toggle.getAttribute("aria-expanded")).toBe("true");
  expect(runQueries()).toContain(`kind=monitor&limit=1000&origin=${BEE5}`);
  fireEvent.click(toggle);
  expect(screen.queryByRole("link", { name: "Review" })).toBeNull();
});

test("j and k move between the runs, reviews included", async () => {
  renderAt("/runs");
  await screen.findAllByRole("link", { name: "cache-keys" });
  fireEvent.click(screen.getByRole("button", { name: "1 review" }));
  const review = await screen.findByRole("link", { name: "Review" });
  const [first] = screen.getAllByRole("link", { name: "cache-keys" });
  const last = screen.getByRole("link", { name: "word-count" });
  fireEvent.keyDown(window, { key: "j" });
  expect(document.activeElement).toBe(first);
  fireEvent.keyDown(document.activeElement!, { key: "j" });
  expect(document.activeElement).toBe(review);
  fireEvent.keyDown(document.activeElement!, { key: "ArrowDown" });
  expect(document.activeElement).toBe(last);
  fireEvent.keyDown(document.activeElement!, { key: "j" });
  expect(document.activeElement).toBe(last);
  fireEvent.keyDown(document.activeElement!, { key: "k" });
  fireEvent.keyDown(document.activeElement!, { key: "ArrowUp" });
  expect(document.activeElement).toBe(first);
});

test("j typed into a filter stays text", async () => {
  renderAt("/runs");
  await screen.findAllByRole("link", { name: "cache-keys" });
  const field = screen.getAllByRole("textbox")[0]!;
  field.focus();
  fireEvent.keyDown(field, { key: "j" });
  expect(document.activeElement).toBe(field);
});

test("the stream updates rows and adds new runs", async () => {
  renderAt("/runs");
  await screen.findAllByRole("link", { name: "cache-keys" });
  const source = FakeEventSource.all[0];
  act(() => {
    source?.open();
    source?.send({
      kind: "run",
      run: run("01a18a50-bed7-7299-bcd4-67af4b1be7f8", {
        scenario: "word-count",
        status: "killed",
        state: "done",
      }),
    });
    source?.send({ kind: "run", run: run("01a18e00-0000-7000-8000-000000000000") });
    source?.send({
      kind: "run",
      run: run("01a18e00-0000-7000-8000-000000000001", { kind: "score" }),
    });
  });
  expect(await screen.findByText("Killed")).toBeTruthy();
  expect(screen.getAllByRole("link", { name: "cache-keys" })).toHaveLength(2);
  expect(screen.getByText("3 runs")).toBeTruthy();
  expect(runQueries()).toHaveLength(1);
});

test("a waiting run of a series says what it waits for and its index opens the series", async () => {
  const waiting = "01a19100-0000-7000-8000-000000000003";
  const reason = `waits for #1 (run ${BEE5})`;
  lists["kind=scenario"] = [
    run(waiting, {
      status: "waiting",
      state: "waiting",
      started_at: null,
      series: "nightly",
      series_index: 2,
      reason,
    }),
  ];
  lists["kind=scenario&series=nightly"] = lists["kind=scenario"];
  const router = renderAt("/runs");
  await screen.findByRole("link", { name: "cache-keys" });
  const row = rowOf("cache-keys");
  expect(row.getByText("Waiting").getAttribute("title")).toBe(reason);
  expect(row.getByText(reason, { exact: false })).toBeTruthy();
  fireEvent.click(row.getByRole("link", { name: "#2" }));
  await screen.findByText("1 run");
  expect(router.state.location.search).toEqual({ series: "nightly" });
  expect(runQueries()).toContain("kind=scenario&limit=100&series=nightly");
});

test("only operators can list the runs that show a scenario's truth", async () => {
  renderAt("/runs");
  const kinds = within(await screen.findByRole("group", { name: "Kind" }));
  expect(await kinds.findByRole("button", { name: "Scores" })).toBeTruthy();
  expect(kinds.getByRole("button", { name: "Self-tests" })).toBeTruthy();
  cleanup();
  role = "viewer";
  renderAt("/runs");
  await screen.findAllByRole("link", { name: "cache-keys" });
  const seen = within(screen.getByRole("group", { name: "Kind" }));
  expect(seen.getByRole("button", { name: "Reviews" })).toBeTruthy();
  expect(seen.queryByRole("button", { name: "Scores" })).toBeNull();
  expect(seen.queryByRole("button", { name: "Self-tests" })).toBeNull();
});
