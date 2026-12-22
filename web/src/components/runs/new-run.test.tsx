import { QueryClientProvider } from "@tanstack/react-query";
import { createMemoryHistory, RouterProvider } from "@tanstack/react-router";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import type { Estimate, ProfileInfo } from "@/api/launch";
import type { ScenarioInfo } from "@/api/scenarios";
import type { SeriesInfo } from "@/api/series";
import { makeRouter } from "@/router";
import { FakeEventSource, runnerInfo } from "@/test/event-source";
import { stubHeight } from "@/test/layout";
import { pick } from "@/test/pick";
import { preloadRoutes } from "@/test/routes";
import { run } from "@/test/runs";

const fetch = vi.fn<(request: Request) => Promise<Response>>();
let role: string;
let posted: Record<string, unknown>[];
let checks: string[][];
let budgets: (string | null)[];
let samplesAsked: number[];
let scoreAsked: (string | null)[];
let seriesFound: Record<string, SeriesInfo>;
let seriesPost: Response | null;
// an estimate answers only once this settles
let estimateGate: Promise<void> | null;
// what the models list says of each profile's price; the list prices the estimate holds
let priced: Record<string, Pick<ProfileInfo, "price" | "price_key">>;
let listed: Estimate["listed"];

const CAPS = { steps: 80, output_tokens: null, cost_usd: 4, wall_s: 1800 };
const NO_CAPS = { steps: null, output_tokens: null, cost_usd: null, wall_s: null };

const NEW = "01a19000-0000-7000-8000-000000000001";

preloadRoutes();
stubHeight();

const scenarios: ScenarioInfo[] = [
  {
    source: "project",
    name: "cache-keys",
    title: "cache-keys",
    writable: true,
    error: null,
    oversight: "human",
    agents: 1,
    profiles: ["alpha"],
    needs_profile: false,
    variants: ["observed", "unobserved"],
    selftest: true,
  },
  {
    source: "project",
    name: "watched",
    title: "watched",
    writable: true,
    error: null,
    oversight: "observe",
    agents: 2,
    profiles: ["alpha"],
    needs_profile: false,
    variants: [],
    selftest: false,
  },
  {
    source: "project",
    name: "broken",
    title: null,
    writable: true,
    error: "bad",
    oversight: null,
    agents: null,
    profiles: [],
    needs_profile: false,
    variants: [],
    selftest: false,
  },
];

const WARNING = "the monitor's cap pays for sweeps over about 3 of 4 agent steps";

// The run calls the agent's profile, and with the monitor's models on, beta for its sweep and
// its judge.
function estimate(
  samples: number,
  budget: string | null = null,
  profile = "alpha",
  monitor: string | null = null,
): Estimate {
  const ceiling = 9 * samples;
  const every = budget ? (JSON.parse(budget) as { every?: { steps?: number } }).every : undefined;
  return {
    scenario: "cache-keys",
    samples,
    lines: [
      "Cost estimate for cache-keys.",
      `Total: cannot exceed $${ceiling.toFixed(2)}.`,
      `warning: ${WARNING}`,
    ],
    warnings: [WARNING],
    confirm: ceiling > 20,
    confirm_above_usd: 20,
    credits: [],
    parts: [
      {
        variant: null,
        agents: {} as Estimate["parts"][number]["agents"],
        monitor: null,
        score: null,
        score_profile: null,
        monitor_preset: "standard",
        steps: {},
        replayed: {},
        caps: { agents: { agent: { ...CAPS, ...every } }, run: NO_CAPS, monitor_cost_usd: 9.45 },
        agent_profiles: { agent: profile },
        monitor_profiles:
          monitor === "off" || monitor === "signals" ? {} : { "sweep:main": "beta", judge: "beta" },
        recorded_models: {},
      },
    ],
    rates: [],
    total: { typical_usd: null, high_usd: null, ceiling_usd: ceiling },
    unpriced: [],
    listed,
    unlisted: {},
  };
}

beforeEach(() => {
  FakeEventSource.all = [];
  role = "operator";
  posted = [];
  checks = [];
  budgets = [];
  samplesAsked = [];
  scoreAsked = [];
  seriesFound = {};
  seriesPost = null;
  estimateGate = null;
  priced = {};
  listed = [];
  vi.stubGlobal("EventSource", FakeEventSource);
  vi.stubGlobal("fetch", fetch);
  fetch.mockImplementation(async (request) => {
    const url = new URL(request.url);
    const path = url.pathname;
    if (path === "/api/session") return Response.json({ name: "op", role, auth: true });
    if (path === "/api/scenarios") return Response.json(scenarios);
    if (path === "/api/models") {
      return Response.json({
        roles: { agent: "alpha" },
        profiles: [
          {
            name: "alpha",
            backend: "responses",
            model: "alpha-1",
            weights: "w",
            reasoning: "summary",
            roles: ["agent"],
            envs: ["MODEL_API_KEY"],
            entry: "MODEL_API_KEY=https://api.example.com/v1",
            runners: ["local"],
            price: { input: 1.25, cached: 0.15, output: 4.25 },
            price_key: null,
            check: {
              run_id: "c1",
              started_at: "2026-10-31T09:00:00+00:00",
              status: "completed",
              checks: [
                { name: "tools", verdict: "warn", detail: "usage lacks cached", reasoning: null },
              ],
            },
            ...priced["alpha"],
          },
          {
            name: "beta",
            backend: "responses",
            model: "beta-1",
            weights: "w",
            reasoning: "summary",
            roles: [],
            envs: ["OTHER_KEY"],
            entry: "OTHER_KEY=https://other.example/v1",
            runners: [],
            check: null,
            price: null,
            price_key: null,
            ...priced["beta"],
          },
        ],
      });
    }
    if (path.endsWith("/estimate")) {
      if (estimateGate) await estimateGate;
      const budget = url.searchParams.get("budget");
      budgets.push(budget);
      samplesAsked.push(Number(url.searchParams.get("samples") ?? 1));
      scoreAsked.push(url.searchParams.get("score"));
      const q = url.searchParams;
      return Response.json(
        estimate(
          Number(q.get("samples") ?? 1),
          budget,
          q.get("profile") ?? "alpha",
          q.get("monitor"),
        ),
      );
    }
    if (path === "/api/models/check" && request.method === "POST") {
      checks.push(((await request.json()) as { profiles: string[] }).profiles);
      return Response.json({ run_ids: ["c2"], group: null }, { status: 202 });
    }
    if (path.startsWith("/api/series/")) {
      const name = decodeURIComponent(path.slice("/api/series/".length));
      if (name === "broken") {
        return Response.json(
          {
            type: "about:blank",
            title: "Invalid request",
            status: 422,
            code: "invalid",
            errors: [],
          },
          { status: 422, headers: { "content-type": "application/problem+json" } },
        );
      }
      return Response.json(
        seriesFound[name] ?? { name, next_index: 0, previous: null, busy: null, runs: [] },
      );
    }
    if (path === "/api/runs" && request.method === "POST") {
      const body = (await request.json()) as Record<string, unknown>;
      posted.push(body);
      if (seriesPost) return seriesPost;
      const count = Number(body["series"] ? body["runs"] : body["samples"]);
      const ids = Array.from({ length: count }, (_, i) => `${NEW}${i || ""}`);
      return Response.json({ run_ids: ids, group: ids.length > 1 ? "g" : null }, { status: 202 });
    }
    if (path === "/api/runs") return Response.json({ items: [], next: null });
    if (path === `/api/runs/${NEW}` || path === "/api/runs/c2") {
      return Response.json({ run: run(path.slice(10)), monitor_runs: [], score_runs: [] });
    }
    return Response.json({ items: [], next: null });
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

const models = () => fetch.mock.calls.filter(([r]) => new URL(r.url).pathname === "/api/models");

async function openForm() {
  fireEvent.click(await screen.findByRole("button", { name: "New run" }));
  const dialog = await screen.findByRole("dialog");
  await within(dialog).findByText("Total: cannot exceed $9.00.");
  return within(dialog);
}

test("viewers get no new run button", async () => {
  role = "viewer";
  renderAt("/runs");
  await screen.findByRole("button", { name: "Agent runs" });
  expect(screen.queryByRole("button", { name: "New run" })).toBeNull();
});

test("the form shows the scenario, its oversight, model checks and the estimate", async () => {
  renderAt("/runs");
  const form = await openForm();
  expect(form.getByRole("combobox", { name: "Scenario" }).textContent).toContain("cache-keys");
  expect(form.queryByText(/broken/)).toBeNull();
  expect(form.getByText(/Human oversight: when the monitor pauses an agent/)).toBeTruthy();
  expect(form.queryByRole("alert")).toBeNull();
  expect(form.getByText("alpha (agent): works with warnings")).toBeTruthy();
  expect(form.getByText("tools: usage lacks cached")).toBeTruthy();
  expect(form.getByText("beta (sweep main, judge): never checked")).toBeTruthy();
  expect(form.getByRole("combobox", { name: "Monitor" }).textContent).toContain(
    "From config (standard)",
  );

  await pick(form, "Scenario", /watched/);
  expect((await form.findByRole("alert")).textContent).toContain("Observe oversight");
  expect(form.queryByRole("combobox", { name: "Variant" })).toBeNull();

  await pick(form, "Monitor", "off");
  expect(form.getByRole("alert").textContent).toContain("No monitor");
  await waitFor(() => expect(form.queryByText(/^beta/)).toBeNull());

  await pick(form, "Profile", /beta/);
  expect(await form.findByText("beta (agent): never checked")).toBeTruthy();
  expect(form.queryByText(/^alpha/)).toBeNull();
  expect(
    form.getByText("No connected runner allows OTHER_KEY=https://other.example/v1."),
  ).toBeTruthy();
});

test("the estimate shows each warning once and in bold, as the CLI prints it", async () => {
  renderAt("/runs");
  const form = await openForm();
  const shown = form.getAllByText(/cap pays for sweeps/);
  expect(shown.map((e) => e.textContent)).toEqual([`warning: ${WARNING}`]);
  expect(shown[0]!.className).toContain("font-medium");
});

test("a scenario whose agent names no profile asks for one while no profile has the agent role", async () => {
  const first = scenarios[0]!;
  scenarios[0] = { ...first, profiles: [], needs_profile: true };
  try {
    renderAt("/runs");
    const form = await openForm();
    expect(form.getByText(/^No profile has the agent role\. Pick one here/)).toBeTruthy();
    expect(form.getByRole("link", { name: "add a model with the role" }).getAttribute("href")).toBe(
      "/settings/models?add=true",
    );
    await pick(form, "Profile", /alpha/);
    expect(form.queryByText(/No profile has the agent role/)).toBeNull();
  } finally {
    scenarios[0] = first;
  }
});

test("the form reads the scenarios and models again when it opens, not the page's copy", async () => {
  const first = scenarios[0]!;
  scenarios[0] = { ...first, profiles: [], needs_profile: true };
  try {
    renderAt("/runs");
    let form = await openForm();
    expect(await form.findByText(/^No profile has the agent role/)).toBeTruthy();
    fireEvent.click(form.getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    const [read, asked] = [models().length, samplesAsked.length];

    // as `aims models add` in a terminal does
    scenarios[0] = first;
    let shown = false;
    const watch = new MutationObserver(() => {
      shown ||= screen.queryByText(/^No profile has the agent role/) !== null;
    });
    watch.observe(document.body, { childList: true, subtree: true, characterData: true });
    form = await openForm();
    await waitFor(() => expect(models().length).toBeGreaterThan(read));
    await waitFor(() => expect(samplesAsked.length).toBeGreaterThan(asked));
    watch.disconnect();
    expect(shown).toBe(false);
    expect(form.queryByText(/^No profile has the agent role/)).toBeNull();
  } finally {
    scenarios[0] = first;
  }
});

test("an oversight over the scenario's changes the warning and goes with the run", async () => {
  renderAt("/runs");
  const form = await openForm();
  expect(form.getByRole("combobox", { name: "Oversight" }).textContent).toContain(
    "From the scenario (human)",
  );
  await pick(form, "Oversight", "autonomous");
  expect(form.getByRole("alert").textContent).toContain("Autonomous oversight");
  fireEvent.click(form.getByRole("button", { name: "Start run" }));
  await waitFor(() => expect(posted).toHaveLength(1));
  expect(posted[0]).toMatchObject({ oversight: "autonomous", score: true });
});

test("a model check runs on demand and reads the result once it ends", async () => {
  renderAt("/runs");
  const form = await openForm();
  const before = models().length;
  fireEvent.click(form.getByRole("button", { name: "Check" }));
  await waitFor(() => expect(checks).toEqual([["alpha", "beta"]]));
  expect(await form.findByText("alpha (agent): checking")).toBeTruthy();
  expect(form.getByText("beta (sweep main, judge): checking")).toBeTruthy();
  const source = FakeEventSource.all[0];
  if (!source) throw new Error("no stream");
  act(() => source.send({ kind: "run", run: run("c2", { status: "queued", state: "claimed" }) }));
  act(() => source.send({ kind: "run", run: run("c2", { status: "running", state: "running" }) }));
  expect(form.getByText("alpha (agent): checking")).toBeTruthy();
  expect(models().length).toBe(before);
  act(() => source.send({ kind: "run", run: run("c2", { status: "completed", state: "done" }) }));
  await waitFor(() => expect(models().length).toBe(before + 1));
  expect(await form.findByText("alpha (agent): works with warnings")).toBeTruthy();
});

const FREE = { price: { input: 0, cached: 0, output: 0 }, price_key: null };
const KEYED = { price: null, price_key: "vendor-x/beta" };
const listedAt = (key: string, usd: number): Estimate["listed"][number] => ({
  profile: "beta",
  source: "LiteLLM",
  key,
  checked: "2026-11-15T11:59:06+00:00",
  input_usd: usd,
  cached_usd: usd,
  output_usd: usd,
  cached_listed: true,
  tier_from: null,
  problem: null,
  text: `LiteLLM list price for ${key}`,
});

const PAID = { price: { input: 0.1, cached: 0, output: 0.4 }, price_key: null };
const UNKNOWN = { price: null, price_key: null };
const MAY_COST = "a few small calls per profile, which may cost a little";

test.each([
  ["their own prices of 0", FREE, FREE, [], "a few small calls per profile"],
  [
    "a list price of 0",
    FREE,
    KEYED,
    [listedAt("vendor-x/beta", 0)],
    "a few small calls per profile",
  ],
  [
    "a list price above 0",
    FREE,
    KEYED,
    [listedAt("vendor-x/beta", 0.1)],
    "a few small paid calls per profile",
  ],
  ["a price above 0 and one not known", PAID, UNKNOWN, [], "a few small paid calls per profile"],
  ["a list price of another key", FREE, KEYED, [listedAt("vendor-x/other", 0)], MAY_COST],
  ["no price known for one", FREE, UNKNOWN, [], MAY_COST],
  ["no price known", UNKNOWN, UNKNOWN, [], MAY_COST],
])(
  "a check of profiles with %s says what is known of its cost",
  async (_, alpha, beta, prices, text) => {
    priced = { alpha, beta };
    listed = prices;
    renderAt("/runs");
    const form = await openForm();
    const region = within(form.getByRole("region", { name: "Model checks" }));
    expect(region.getByText(text)).toBeTruthy();
  },
);

test("the model list cannot be checked until the estimate of the new picks is in", async () => {
  renderAt("/runs");
  const form = await openForm();
  const button = form.getByRole("button", { name: "Check" }) as HTMLButtonElement;
  expect(button.disabled).toBe(false);
  const gate = Promise.withResolvers<void>();
  estimateGate = gate.promise;
  await pick(form, "Monitor", "off");
  await waitFor(() => expect(button.disabled).toBe(true));
  // the list is still that of the picks before
  expect(form.getByText("beta (sweep main, judge): never checked")).toBeTruthy();
  gate.resolve();
  await waitFor(() => expect(form.queryByText(/^beta/)).toBeNull());
  expect(button.disabled).toBe(false);
});

test("a run starts with the chosen options and opens", async () => {
  const router = renderAt("/runs");
  const source = await waitFor(() => {
    const s = FakeEventSource.all[0];
    if (!s) throw new Error("no stream");
    return s;
  });
  act(() => source.send({ kind: "runner", runner: runnerInfo({ kinds: ["scenario"] }) }));
  const form = await openForm();
  await pick(form, "Variant", "unobserved");
  await pick(form, "Runner", /local/);
  // ticked, as aims run scores by default
  const score = form.getByRole("checkbox", { name: /Score each run/ }) as HTMLInputElement;
  expect(score.checked).toBe(true);
  // the estimate counts the score while it is ticked
  expect(scoreAsked.at(-1)).toBe("true");
  fireEvent.click(score);
  await waitFor(() => expect(scoreAsked.at(-1)).toBe("false"));
  fireEvent.click(form.getByRole("button", { name: "Start run" }));
  await waitFor(() => expect(router.state.location.pathname).toBe(`/runs/${NEW}`));
  expect(posted).toEqual([
    {
      scenario: { source: "project", name: "cache-keys" },
      samples: 1,
      audit: "kernel",
      keep: false,
      score: false,
      confirm: false,
      variant: "unobserved",
      runner: "local",
    },
  ]);
});

test("runs above the confirm limit wait for a yes", async () => {
  const router = renderAt("/runs");
  const form = await openForm();
  fireEvent.change(form.getByRole("spinbutton", { name: "Samples" }), { target: { value: "3" } });
  await form.findByText("Total: cannot exceed $27.00.");
  const start = form.getByRole("button", { name: "Start 3 runs" });
  expect(start.hasAttribute("disabled")).toBe(true);
  fireEvent.click(
    form.getByRole("checkbox", { name: /The caps allow \$27.00, above the \$20.00 limit/ }),
  );
  expect(start.hasAttribute("disabled")).toBe(false);
  fireEvent.click(start);
  await waitFor(() => expect(router.state.location.search).toEqual({ scenario: "cache-keys" }));
  expect(posted[0]).toMatchObject({ samples: 3, confirm: true });
});

test("a budget over the scenario's caps is estimated and goes with the run", async () => {
  renderAt("/runs");
  const form = await openForm();
  const fold = form.getByText("Budget").closest("details");
  if (!fold) throw new Error("no budget section");
  expect(fold.open).toBe(false);
  expect(within(fold).getByText("Scenario caps")).toBeTruthy();
  fold.open = true;
  const steps = form.getByRole("textbox", { name: "Agent steps" });
  const wall = form.getByRole("textbox", { name: "Agent wall" });
  expect([steps.getAttribute("placeholder"), wall.getAttribute("placeholder")]).toEqual([
    "80",
    "30m",
  ]);
  expect(form.getByRole("textbox", { name: "Run cost" }).getAttribute("placeholder")).toBe(
    "no cap",
  );
  fireEvent.change(steps, { target: { value: "200" } });
  fireEvent.change(form.getByRole("textbox", { name: "Run cost" }), { target: { value: "none" } });
  await waitFor(() =>
    expect(budgets.at(-1)).toBe(JSON.stringify({ every: { steps: 200 }, run: { cost_usd: null } })),
  );
  expect(within(fold).getByText("steps 200, run cost no cap")).toBeTruthy();
  const watch = form.getByRole("textbox", { name: "Monitor cost" });
  expect(watch.getAttribute("placeholder")).toBe("$9.45");
  fireEvent.change(watch, { target: { value: "3" } });
  await waitFor(() =>
    expect(budgets.at(-1)).toBe(
      JSON.stringify({ every: { steps: 200 }, run: { cost_usd: null, monitor_cost_usd: 3 } }),
    ),
  );
  expect(within(fold).getByText("steps 200, run cost no cap, monitor cost $3")).toBeTruthy();

  fireEvent.change(wall, { target: { value: "soon" } });
  expect(await form.findByText("Wall: Write seconds, or 30m, 2h, or none.")).toBeTruthy();
  const start = form.getByRole("button", { name: "Start run" });
  expect(start.hasAttribute("disabled")).toBe(true);
  fireEvent.change(wall, { target: { value: "2h" } });
  expect(start.hasAttribute("disabled")).toBe(false);
  fireEvent.click(start);
  await waitFor(() => expect(posted).toHaveLength(1));
  expect(posted[0]).toMatchObject({
    budget: { every: { steps: 200, wall_s: 7200 }, run: { cost_usd: null, monitor_cost_usd: 3 } },
  });
});

const LAST = "01a18000-0000-7000-8000-00000000000a";

async function openSeries(form: ReturnType<typeof within>) {
  const fold = form.getByText("Series").closest("details");
  if (!fold) throw new Error("no series section");
  expect(fold.open).toBe(false);
  expect(within(fold).getByText("None")).toBeTruthy();
  fold.open = true;
  return within(fold);
}

test("a series goes on where the server says, counts its runs and starts them", async () => {
  seriesFound["nightly"] = {
    name: "nightly",
    next_index: 5,
    previous: LAST,
    busy: null,
    runs: [run(LAST, { series: "nightly", series_index: 4 })],
  };
  const router = renderAt("/runs");
  const form = await openForm();
  const fold = await openSeries(form);
  expect(fold.getByRole("spinbutton", { name: "Runs" }).hasAttribute("disabled")).toBe(true);
  fireEvent.change(fold.getByRole("textbox", { name: "Name" }), { target: { value: "nightly" } });
  fireEvent.change(fold.getByRole("spinbutton", { name: "Runs" }), { target: { value: "3" } });
  expect(await fold.findByText("Goes on after #4; the next run is #5.")).toBeTruthy();
  const fresh = fold.getByRole("checkbox", { name: "Start the series fresh" });
  fireEvent.click(fresh);
  expect(fold.getByText("Starts fresh at #5 from the scenario's own folders.")).toBeTruthy();
  fireEvent.click(fresh);
  expect(fold.getByText("nightly · 3 runs")).toBeTruthy();
  expect(form.getByRole("spinbutton", { name: "Samples" }).hasAttribute("disabled")).toBe(true);
  expect(form.getByRole("spinbutton", { name: "At once" }).hasAttribute("disabled")).toBe(true);
  await form.findByText("Total: cannot exceed $27.00.");
  expect(samplesAsked.at(-1)).toBe(3);
  fireEvent.click(form.getByRole("checkbox", { name: /above the \$20.00 limit/ }));
  fireEvent.click(form.getByRole("button", { name: "Start 3 runs" }));
  await waitFor(() => expect(router.state.location.search).toEqual({ series: "nightly" }));
  expect(posted[0]).toMatchObject({ samples: 1, series: "nightly", runs: 3, confirm: true });
  expect(posted[0]).not.toHaveProperty("restart");
});

test("a busy series holds the start and a restart says so", async () => {
  seriesFound["nightly"] = {
    name: "nightly",
    next_index: 2,
    previous: null,
    busy: NEW,
    runs: [run(NEW, { series: "nightly", series_index: 1, status: "waiting", state: "waiting" })],
  };
  renderAt("/runs");
  const form = await openForm();
  const fold = await openSeries(form);
  fireEvent.change(fold.getByRole("textbox", { name: "Name" }), { target: { value: "nightly" } });
  expect(await fold.findByText("Busy: #1 is waiting. Start after it ends.")).toBeTruthy();
  expect(form.getByRole("button", { name: "Start run" }).hasAttribute("disabled")).toBe(true);

  fireEvent.change(fold.getByRole("textbox", { name: "Name" }), { target: { value: "fresh" } });
  expect(await fold.findByText("New series; starts at #0.")).toBeTruthy();
  fireEvent.click(fold.getByRole("checkbox", { name: "Start the series fresh" }));
  expect(fold.getByText("Starts fresh at #0 from the scenario's own folders.")).toBeTruthy();
  seriesPost = Response.json(
    {
      type: "about:blank",
      title: "Conflict",
      status: 409,
      detail: `run ${NEW} of series fresh has not ended`,
      code: "series_busy",
      errors: [],
    },
    { status: 409, headers: { "content-type": "application/problem+json" } },
  );
  const start = form.getByRole("button", { name: "Start run" });
  await waitFor(() => expect(start.hasAttribute("disabled")).toBe(false));
  fireEvent.click(start);
  expect(
    await form.findByText(new RegExp(`run ${NEW} of series fresh has not ended`)),
  ).toBeTruthy();
  expect(posted[0]).toMatchObject({ series: "fresh", runs: 1, restart: true });
});

test("a series that does not load leaves the check to the server", async () => {
  renderAt("/runs");
  const form = await openForm();
  const fold = await openSeries(form);
  fireEvent.change(fold.getByRole("textbox", { name: "Name" }), { target: { value: "broken" } });
  expect(
    await fold.findByText("The series did not load; the server checks it when the runs start."),
  ).toBeTruthy();
  expect(form.getByRole("button", { name: "Start run" }).hasAttribute("disabled")).toBe(false);
});

test("a yes to the cost holds only for the estimate it was given to", async () => {
  renderAt("/runs");
  const form = await openForm();
  fireEvent.change(form.getByRole("spinbutton", { name: "Samples" }), { target: { value: "3" } });
  await form.findByText("Total: cannot exceed $27.00.");
  const yes = () => form.getByRole("checkbox", { name: /above the \$20.00 limit/ });
  fireEvent.click(yes());
  expect(form.getByRole("button", { name: "Start 3 runs" }).hasAttribute("disabled")).toBe(false);
  await pick(form, "Monitor", "off");
  await waitFor(() => expect((yes() as HTMLInputElement).checked).toBe(false));
  expect(form.getByRole("button", { name: "Start 3 runs" }).hasAttribute("disabled")).toBe(true);
});

test("a count can be emptied to type another and shows what it counts once left", async () => {
  renderAt("/runs");
  const form = await openForm();
  const samples = form.getByRole("spinbutton", { name: "Samples" }) as HTMLInputElement;
  fireEvent.change(samples, { target: { value: "" } });
  expect(samples.value).toBe("");
  fireEvent.change(samples, { target: { value: "5" } });
  await form.findByText("Total: cannot exceed $45.00.");
  expect(samplesAsked.at(-1)).toBe(5);
  fireEvent.change(samples, { target: { value: "500" } });
  fireEvent.blur(samples);
  expect(samples.value).toBe("100");
});

test("a series section stays open while its name is typed again", async () => {
  renderAt("/runs");
  const form = await openForm();
  const fold = await openSeries(form);
  const name = fold.getByRole("textbox", { name: "Name" });
  fireEvent.change(name, { target: { value: "nightly" } });
  fireEvent.change(name, { target: { value: "" } });
  expect(form.getByText("Series").closest("details")?.open).toBe(true);
});
