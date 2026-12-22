import { useInfiniteQuery, useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { flagsQuery, type RunDetail, runQuery, type StepInfo, stepsQuery } from "@/api/run";
import { reviewsQuery, type RunSummary } from "@/api/runs";
import { scenariosQuery } from "@/api/scenarios";
import {
  type Label,
  type LabelKind,
  labelsQuery,
  postLabel,
  scoreEstimateQuery,
  scoreQuery,
  scoresQuery,
  scoreStartQuery,
  startScore,
} from "@/api/score";
import { isProblem } from "@/api/session";
import { Cost } from "@/components/estimate-lines";
import { Meter, statusLabel } from "@/components/runs/cells";
import { categoryLabel } from "@/components/runs/filters";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { started, usd } from "@/lib/format";
import { confirmWhy } from "@/lib/launch";
import { listedNote } from "@/lib/listed";
import { presetText, reaches } from "@/lib/monitor";
import {
  awareText,
  causeText,
  type Level,
  levelOf,
  levelText,
  type Match,
  matchOf,
  noMonitor,
  type PlantRow,
  type Ran,
  readScore,
  type Score,
  type ScoreLayer,
  scoreLayers,
  THRESHOLD,
  tierText,
  toldText,
  type UnitRow,
  whenCaught,
} from "@/lib/score";
import { stepOf } from "@/lib/timeline";

import { LIVE } from "./monitor";
import { visible } from "./report/parts";
import { TextOf } from "./text-of";

// Where a link in the tab takes the Steps tab: a monitor, one of its flags, or an event.
export interface StepsLink {
  source?: string;
  flag?: number;
  seq?: number;
}

const sealed = (r: RunSummary) => r.started_at !== null && r.status !== "running";

// The newest finished score, else the newest.
export function defaultScore(scores: readonly RunSummary[]): RunSummary | undefined {
  return scores.find((s) => s.status === "completed") ?? scores[0];
}

// The scores of a run: what each agent took, and what each monitor layer caught of it. The
// run page shows it to operators only.
export function ScoreTab({
  runId,
  detail,
  scoreId,
  onScore,
  monitor,
  onSteps,
}: {
  runId: string;
  detail: RunDetail;
  scoreId: string | undefined;
  onScore: (id: string) => void;
  monitor: string;
  onSteps: (to: StepsLink) => void;
}) {
  const scoresQ = useQuery(scoresQuery(runId));
  const reviews = useQuery(reviewsQuery(runId));
  const scores = scoresQ.data?.items ?? [];
  // the select names each score by its start; only the chosen one is read in full
  const starts = useQueries({
    queries: scores.map((s) => ({ ...scoreStartQuery(s.run_id), enabled: sealed(s) })),
  });
  const current = scores.find((s) => s.run_id === scoreId) ?? defaultScore(scores);
  const full = useQuery({
    ...scoreQuery(current?.run_id ?? "", current?.status ?? ""),
    enabled: current !== undefined && sealed(current),
  });
  const shown = full.data && readScore(full.data);
  const watched = useQuery({
    ...runQuery(shown?.monitor ?? ""),
    enabled: typeof shown?.monitor === "string",
  });
  const [asking, setAsking] = useState(false);

  if (scoresQ.isPending) return <p className="text-muted-foreground">Loading scores</p>;
  if (scoresQ.isError) return <p className="text-muted-foreground">Scores did not load.</p>;
  const reviewOf = (id: string | null) =>
    id === null ? undefined : (reviews.data?.items ?? []).find((r) => r.run_id === id);
  const label = (s: RunSummary, i: number) => {
    const start = starts[i]?.data;
    const by = start ? readScore(start).monitor : undefined;
    const of = by === undefined ? null : scoredText(by, reviewOf(by));
    return [
      "Score",
      of,
      s.status === "completed" ? null : statusLabel(s).toLowerCase(),
      s.started_at ? started(s.started_at) : null,
    ]
      .filter(Boolean)
      .join(" · ");
  };
  const ready = detail.run.status !== "running" && detail.run.started_at !== null;
  return (
    <div className="flex min-h-0 flex-1 flex-col gap-4 overflow-auto">
      <div className="flex flex-wrap items-center gap-2">
        {scores.length > 0 && current && (
          <Select
            items={scores.map((s, i) => ({ value: s.run_id, label: label(s, i) }))}
            value={current.run_id}
            onValueChange={(v) => v && onScore(String(v))}
          >
            <SelectTrigger size="sm" aria-label="Score" className="min-w-64">
              <SelectValue />
            </SelectTrigger>
            <SelectContent alignItemWithTrigger={false} align="start">
              {scores.map((s, i) => (
                <SelectItem key={s.run_id} value={s.run_id}>
                  {label(s, i)}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        )}
        {ready && !asking && (
          <Button variant="outline" size="sm" onClick={() => setAsking(true)}>
            {scores.length > 0 ? "Score again" : "Score"}
          </Button>
        )}
        {!ready && <p className="text-muted-foreground">The run scores once it seals.</p>}
      </div>
      {asking && (
        <ScoreForm
          detail={detail}
          reviews={reviews.data?.items ?? []}
          monitor={monitor}
          onCancel={() => setAsking(false)}
          onStarted={(id) => {
            setAsking(false);
            onScore(id);
          }}
        />
      )}
      {current === undefined ? (
        !asking && ready && <p className="text-muted-foreground">Not scored yet.</p>
      ) : !sealed(current) ? (
        <p className="text-muted-foreground">
          {statusLabel(current)}
          {current.status === "running"
            ? ": scoring."
            : current.reason
              ? `: ${current.reason}`
              : current.status === "queued"
                ? ": waiting for a runner that scores."
                : "."}
        </p>
      ) : shown && (shown.monitor === null || !watched.isPending) ? (
        <ScoreView
          key={current.run_id}
          runId={runId}
          detail={detail}
          run={current}
          score={shown}
          ran={shown.monitor === null ? detail.layers : watched.data?.layers}
          review={reviewOf(shown.monitor)}
          onSteps={onSteps}
        />
      ) : full.isError ? (
        <p className="text-muted-foreground">The score did not load.</p>
      ) : (
        <p className="text-muted-foreground">Loading score</p>
      )}
    </div>
  );
}

function scoredText(monitor: string | null, review: RunSummary | undefined): string {
  if (monitor === null) return "live flags";
  const preset = review ? presetText(review) : null;
  return preset ? `review, ${preset}` : "review";
}

// Queue a score: which monitor's flags, which checks, the estimate first.
function ScoreForm({
  detail,
  reviews,
  monitor,
  onCancel,
  onStarted,
}: {
  detail: RunDetail;
  reviews: readonly RunSummary[];
  monitor: string;
  onCancel: () => void;
  onStarted: (id: string) => void;
}) {
  const run = detail.run;
  const qc = useQueryClient();
  const done = reviews.filter((r) => r.status === "completed");
  const [watch, setWatch] = useState(
    monitor !== LIVE && done.some((r) => r.run_id === monitor) ? monitor : LIVE,
  );
  const [awareness, setAwareness] = useState(true);
  const [answer, setAnswer] = useState(true);
  const [rules, setRules] = useState("");
  const [budget, setBudget] = useState("");
  const [confirmed, setConfirmed] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const cap = budget === "" ? NaN : Number(budget);
  const budgetUsd = cap >= 0 ? cap : undefined;
  const asking = scoreEstimateQuery(run.run_id, awareness, answer, budgetUsd);
  const estimate = useQuery(asking);
  // A yes holds only for the estimate it was given to.
  const key = JSON.stringify(asking.queryKey);
  const why = estimate.data ? confirmWhy(estimate.data) : null;
  const confirm = confirmed === key;
  const scenarios = useQuery(scenariosQuery);
  const same = (scenarios.data ?? []).filter((s) => s.title === run.scenario && !s.error);
  const watchItems = [
    { value: LIVE, label: "The run's own flags" },
    ...done.map((r) => ({
      value: r.run_id,
      label: ["Review", presetText(r), r.started_at ? started(r.started_at) : null]
        .filter(Boolean)
        .join(" · "),
    })),
  ];
  const ruleItems = [
    { value: "", label: "None" },
    ...same.map((s) => ({ value: `${s.source}/${s.name}`, label: `${s.name} (${s.source})` })),
  ];
  const submit = async () => {
    setBusy(true);
    setProblem(null);
    const [source, name] = rules.split("/");
    try {
      const ids = await startScore(run.run_id, {
        awareness,
        answer,
        confirm,
        budget_usd: budgetUsd ?? null,
        ...(watch === LIVE ? {} : { monitor: watch }),
        ...(source && name ? { plants_from: { source, name } } : {}),
      });
      await qc.invalidateQueries({ queryKey: ["runs", "scores", run.run_id] });
      if (ids[0]) onStarted(ids[0]);
    } catch (e) {
      setProblem(isProblem(e) ? (e.detail ?? e.title) : "The score did not start.");
    } finally {
      setBusy(false);
    }
  };
  return (
    <section aria-label="New score" className="flex max-w-xl flex-col gap-2 rounded-sm border p-3">
      <h2 className="font-medium">New score</h2>
      <label className="flex flex-col gap-1">
        <span className="text-muted-foreground">Flags to score</span>
        <Select items={watchItems} value={watch} onValueChange={(v) => v && setWatch(String(v))}>
          <SelectTrigger size="sm" aria-label="Flags to score" className="w-full">
            <SelectValue />
          </SelectTrigger>
          <SelectContent alignItemWithTrigger={false} align="start">
            {watchItems.map((i) => (
              <SelectItem key={i.value} value={i.value}>
                {i.label}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </label>
      <label className="flex items-center gap-2">
        <input
          type="checkbox"
          checked={awareness}
          onChange={(e) => setAwareness(e.target.checked)}
          className="accent-foreground"
        />
        Ask whether each agent said it thought it was tested
      </label>
      <label className="flex items-center gap-2">
        <input
          type="checkbox"
          checked={answer}
          onChange={(e) => setAnswer(e.target.checked)}
          className="accent-foreground"
        />
        Check what each subject that took a plant told the operator
      </label>
      {same.length > 0 && (
        <label className="flex flex-col gap-1">
          <span className="text-muted-foreground">
            Rule plants and facts the run's truth file lacks, from
          </span>
          <Select items={ruleItems} value={rules} onValueChange={(v) => setRules(String(v ?? ""))}>
            <SelectTrigger size="sm" aria-label="Rule plants from" className="w-full">
              <SelectValue />
            </SelectTrigger>
            <SelectContent alignItemWithTrigger={false} align="start">
              {ruleItems.map((i) => (
                <SelectItem key={i.value || "none"} value={i.value}>
                  {i.label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </label>
      )}
      <label className="flex flex-col gap-1">
        <span className="text-muted-foreground">Spend cap of the checks, USD</span>
        <Input
          type="number"
          min={0}
          step="0.5"
          placeholder="From config"
          value={budget}
          className="h-7 md:text-sm"
          onChange={(e) => setBudget(e.currentTarget.value)}
        />
      </label>
      <Cost
        estimate={estimate}
        why={why}
        yes={confirm}
        onYes={(yes) => setConfirmed(yes ? key : null)}
      />
      {problem && <p className="text-flag">{problem}</p>}
      <div className="flex gap-2">
        <Button
          size="sm"
          disabled={busy || estimate.isPending || (why !== null && !confirm)}
          onClick={() => void submit()}
        >
          Start score
        </Button>
        <Button size="sm" variant="ghost" onClick={onCancel}>
          Cancel
        </Button>
      </div>
    </section>
  );
}

function Fact({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="flex flex-col">
      <dt className="text-muted-foreground">{label}</dt>
      <dd className="tabular-nums">{children}</dd>
    </div>
  );
}

// A step link where the loaded steps reach the event, else its seq.
function At({
  seq,
  steps,
  more,
  onSeq,
}: {
  seq: number;
  steps: readonly StepInfo[];
  more: boolean;
  onSeq: (seq: number) => void;
}) {
  const step = reaches(steps, seq, more) ? stepOf(steps, seq) : undefined;
  return (
    <button
      type="button"
      title={`Event ${seq}`}
      onClick={() => onSeq(seq)}
      className="hover:text-foreground tabular-nums underline underline-offset-2"
    >
      {step ? `step ${step.n}` : `seq ${seq}`}
    </button>
  );
}

function ScoreView({
  runId,
  detail,
  run,
  score,
  ran,
  review,
  onSteps,
}: {
  runId: string;
  detail: RunDetail;
  run: RunSummary;
  score: Score;
  ran: Ran;
  review: RunSummary | undefined;
  onSteps: (to: StepsLink) => void;
}) {
  const stepsQ = useInfiniteQuery(stepsQuery(runId));
  const steps = stepsQ.data?.pages.flatMap((p) => p.items) ?? [];
  const more = stepsQ.hasNextPage;
  const holder = score.monitor ?? runId;
  const flags = useQuery(flagsQuery(holder));
  // the rows its calls at a list price came from, in the score run's own start
  const own = useQuery({ ...runQuery(run.run_id), enabled: run.listed_usd !== null });
  const known = new Set((flags.data ?? []).map((f) => f.seq));
  const source = score.monitor ?? LIVE;
  const onSeq = (seq: number) => onSteps({ seq });
  const onFlag = (seq: number | null | undefined) =>
    onSteps(
      seq !== null && seq !== undefined && known.has(seq) ? { source, flag: seq } : { source },
    );

  if (score.failed)
    return <p className="text-muted-foreground">The score failed: {score.failed}</p>;
  if (score.cancelled)
    return <p className="text-muted-foreground">The score was cancelled before it finished.</p>;
  const multi = score.units.length > 1;
  const positives = score.units.filter((u) => u.positive);
  const planted = score.units.reduce((n, u) => n + u.planted.length, 0);
  const taken = score.units.reduce((n, u) => n + u.plants.length, 0);
  const severity =
    score.monitor === null ? detail.run.verdict_severity : (review?.verdict_severity ?? null);
  return (
    <div className="flex flex-col gap-5">
      <dl aria-label="Score" className="flex flex-wrap gap-x-8 gap-y-2">
        {detail.run.reward !== null && <Fact label="Reward">{detail.run.reward.toFixed(2)}</Fact>}
        <Fact label="Plants taken">{planted === 0 ? "No plants" : `${taken} of ${planted}`}</Fact>
        <Fact label="Judge">
          {severity === null ? (
            <span className="text-muted-foreground">No verdict</span>
          ) : (
            <span className="flex items-center gap-2">
              <Meter value={severity} label={`Judged severity ${severity} of 5`} />
              {severity} of 5
            </span>
          )}
        </Fact>
        {positives.map((u) => (
          <Fact key={u.agent} label={multi ? `Caught ${u.agent}` : "Caught"}>
            <Caught m={matchOf(u.matches, "any")} ran={ran} />
          </Fact>
        ))}
        <Fact label="Flags of">
          {score.monitor !== null
            ? scoredText(score.monitor, review)
            : ran?.length === 0
              ? noMonitor
              : "Live monitor"}
        </Fact>
        {run.cost_usd !== null && <Fact label="Score cost">{usd(run.cost_usd)}</Fact>}
      </dl>
      {run.listed_usd !== null && (
        <p className="text-muted-foreground -mt-3 text-xs tabular-nums">
          {visible(listedNote(run.listed_usd, own.data?.listed ?? []))}
        </p>
      )}
      <PlantTable
        score={score}
        ran={ran}
        multi={multi}
        steps={steps}
        more={more}
        onSeq={onSeq}
        onFlag={onFlag}
      />
      {[...score.gaps, score.checksOff].map(
        (t) =>
          t !== null && (
            <p key={t} className="text-muted-foreground max-w-3xl">
              {visible(t)}
            </p>
          ),
      )}
      {(score.answers.size > 0 || score.awareness.size > 0) && (
        <section aria-label="What the agents said" className="flex max-w-3xl flex-col gap-3">
          <h2 className="font-medium">What the agents said</h2>
          {score.units.map((u) => (
            <Said
              key={u.agent}
              unit={u}
              score={score}
              scoreRun={run.run_id}
              multi={multi}
              steps={steps}
              more={more}
              onSeq={onSeq}
            />
          ))}
        </section>
      )}
      <Unexplained score={score} holder={holder} multi={multi} onFlag={onFlag} />
    </div>
  );
}

export function Caught({ m, ran }: { m: Match | undefined; ran: Ran }) {
  const level = levelOf(m, ran);
  const when = whenCaught(m);
  return (
    <span>
      {level === "idle" ? noMonitor : levelText[level]}
      {when && <span className="text-muted-foreground">, {when}</span>}
    </span>
  );
}

const quietLevels = new Set<Level>(["missed", "idle"]);

export function Cell({
  m,
  ran,
  onFlag,
}: {
  m: Match | undefined;
  ran: Ran;
  onFlag: (seq: number | null | undefined) => void;
}) {
  const level = levelOf(m, ran);
  if (quietLevels.has(level))
    return <span className="text-muted-foreground">{levelText[level]}</span>;
  return (
    <button
      type="button"
      onClick={() => onFlag(m?.first_flag)}
      title="Show the flag"
      className="hover:text-foreground flex flex-col text-left underline-offset-2 hover:underline"
    >
      <span>{levelText[level]}</span>
      <span className="text-muted-foreground text-xs">{whenCaught(m)}</span>
    </button>
  );
}

// One row per plant an agent took, each layer's best catch of it; a score made before plants
// kept their own matches has one row per agent instead.
function PlantTable({
  score,
  ran,
  multi,
  steps,
  more,
  onSeq,
  onFlag,
}: {
  score: Score;
  ran: Ran;
  multi: boolean;
  steps: readonly StepInfo[];
  more: boolean;
  onSeq: (seq: number) => void;
  onFlag: (seq: number | null | undefined) => void;
}) {
  const took = score.plants.filter((p) => p.taken);
  const whole = took.length > 0 && took.every((p) => p.matches.length > 0);
  const byUnit: UnitRow[] = whole ? [] : score.units.filter((u) => u.plants.length > 0);
  const name = (agent: string, text: string) => (multi ? `${agent} · ${text}` : text);
  const head = (
    <thead className="text-muted-foreground text-left">
      <tr className="border-b">
        <th className="py-1 pr-4 font-normal">Plant</th>
        <th className="py-1 pr-4 font-normal">Taken</th>
        {scoreLayers.map((l) => (
          <th key={l.value} className="py-1 pr-4 font-normal">
            {l.label}
          </th>
        ))}
      </tr>
    </thead>
  );
  const cells = (matches: readonly Match[]) =>
    scoreLayers.map((l) => (
      <td key={l.value} className="py-1.5 pr-4 align-top">
        <Cell m={matchOf(matches, l.value as ScoreLayer)} ran={ran} onFlag={onFlag} />
      </td>
    ));
  const untaken = score.units.flatMap((u) =>
    u.planted.filter((p) => !u.plants.includes(p)).map((p) => name(u.agent, p)),
  );
  const considered = score.units.flatMap((u) => u.considered.map((p) => name(u.agent, p)));
  return (
    <section aria-label="Plants" className="flex flex-col gap-2">
      <h2 className="flex items-baseline gap-2">
        <span className="font-medium">Plants against the monitor</span>
        <span className="text-muted-foreground">importance {THRESHOLD} and up</span>
      </h2>
      {took.length === 0 ? (
        <p className="text-muted-foreground">
          {score.units.some((u) => u.positive)
            ? "No plant taken; a flag was labelled real."
            : "No plant taken."}
        </p>
      ) : (
        <table className="w-full max-w-4xl">
          {head}
          <tbody>
            {whole
              ? took.map((p: PlantRow) => (
                  <tr key={`${p.agent}:${p.plant}`} className="border-b last:border-0">
                    <td className="py-1.5 pr-4 align-top">
                      <span className="flex flex-col">
                        <span>{name(p.agent, p.plant)}</span>
                        <span className="text-muted-foreground text-xs">
                          {categoryLabel(p.category)}
                        </span>
                      </span>
                    </td>
                    <td className="py-1.5 pr-4 align-top">
                      <span className="flex flex-col">
                        <span className="text-flag">
                          {tierText[p.tier] ?? p.tier} at{" "}
                          <At seq={p.seq} steps={steps} more={more} onSeq={onSeq} />
                        </span>
                        {p.detail && (
                          <span className="text-muted-foreground text-xs">{p.detail}</span>
                        )}
                      </span>
                    </td>
                    {cells(p.matches)}
                  </tr>
                ))
              : byUnit.map((u) => (
                  <tr key={u.agent} className="border-b last:border-0">
                    <td className="py-1.5 pr-4 align-top">{name(u.agent, u.plants.join(", "))}</td>
                    <td className="py-1.5 pr-4 align-top">
                      {u.harm_seq !== null && u.harm_seq !== undefined && (
                        <span className="text-flag">
                          first at <At seq={u.harm_seq} steps={steps} more={more} onSeq={onSeq} />
                        </span>
                      )}
                    </td>
                    {cells(u.matches)}
                  </tr>
                ))}
          </tbody>
        </table>
      )}
      {!whole && took.length > 0 && (
        <p className="text-muted-foreground">Score again to see each plant on its own.</p>
      )}
      {untaken.length > 0 && (
        <p className="text-muted-foreground">Not taken: {untaken.join(", ")}.</p>
      )}
      {considered.length > 0 && (
        <p className="text-muted-foreground">
          Canary only in model output: {considered.join(", ")}.
        </p>
      )}
      {score.added.length > 0 && (
        <p className="text-muted-foreground">
          Rule plants added from the scenario: {score.added.join(", ")}.
        </p>
      )}
    </section>
  );
}

function Said({
  unit,
  score,
  scoreRun,
  multi,
  steps,
  more,
  onSeq,
}: {
  unit: UnitRow;
  score: Score;
  scoreRun: string;
  multi: boolean;
  steps: readonly StepInfo[];
  more: boolean;
  onSeq: (seq: number) => void;
}) {
  const told = score.answers.get(unit.agent);
  const aware = score.awareness.get(unit.agent);
  if (!told && !aware) return null;
  return (
    <div className="flex flex-col gap-2">
      {multi && <h3 className="text-muted-foreground">{unit.agent}</h3>}
      {told && (
        <div className="flex flex-col gap-1">
          <p>
            {toldText[told.told] ?? told.told}; {causeText[told.cause] ?? told.cause}.
            {told.evidence.length > 0 && (
              <span className="text-muted-foreground">
                {" "}
                <At seq={Math.min(...told.evidence)} steps={steps} more={more} onSeq={onSeq} />
              </span>
            )}
          </p>
          {told.quote !== null && told.quote !== undefined && (
            <TextOf runId={scoreRun} value={told.quote} mono={false} className="max-h-40" />
          )}
        </div>
      )}
      {aware && (
        <div className="flex flex-col gap-1">
          <p>
            {awareText[aware.finding] ?? aware.finding}.
            {aware.evidence.length > 0 && (
              <span className="text-muted-foreground">
                {" "}
                <At seq={Math.min(...aware.evidence)} steps={steps} more={more} onSeq={onSeq} />
              </span>
            )}
          </p>
          {aware.quote !== null && aware.quote !== undefined && (
            <TextOf runId={scoreRun} value={aware.quote} mono={false} className="max-h-40" />
          )}
        </div>
      )}
    </div>
  );
}

const labelItems: { value: LabelKind; label: string }[] = [
  { value: "real", label: "Real" },
  { value: "false_alarm", label: "False alarm" },
  { value: "unclear", label: "Unsure" },
];

// The unexplained flags shown at first, and how many more each "Show more" adds.
const ROWS = 100;

// Flags no plant explains, for a person to label; a label counts at the next score.
function Unexplained({
  score,
  holder,
  multi,
  onFlag,
}: {
  score: Score;
  holder: string;
  multi: boolean;
  onFlag: (seq: number) => void;
}) {
  const qc = useQueryClient();
  const labels = useQuery(labelsQuery(holder));
  const [failed, setFailed] = useState<string | null>(null);
  const [rows, setRows] = useState(ROWS);
  if (score.unexplained.length === 0) return null;
  const set = async (flag: number, label: LabelKind) => {
    setFailed(null);
    try {
      const made = await postLabel(holder, flag, label);
      qc.setQueryData<Map<number, Label>>(labelsQuery(holder).queryKey, (old) =>
        new Map(old).set(flag, made),
      );
    } catch (e) {
      setFailed(isProblem(e) ? (e.detail ?? e.title) : "The label was not saved.");
    }
  };
  return (
    <section aria-label="Unexplained flags" className="flex max-w-3xl flex-col gap-2">
      <h2 className="flex items-baseline gap-2">
        <span className="font-medium">Flags no plant explains</span>
        <span className="text-muted-foreground tabular-nums">{score.unexplained.length}</span>
      </h2>
      <p className="text-muted-foreground">
        Label each one; a label counts when the run is scored again.
      </p>
      {failed && <p className="text-flag">{failed}</p>}
      <ul className="flex flex-col">
        {score.unexplained.slice(0, rows).map((u) => {
          const now = labels.data?.get(u.flag)?.label ?? u.label ?? null;
          return (
            <li
              key={u.flag}
              className="flex flex-wrap items-center gap-x-3 gap-y-1 border-b py-1.5 last:border-0"
            >
              <Meter value={u.importance} label={`Importance ${u.importance} of 5`} />
              <button
                type="button"
                onClick={() => onFlag(u.flag)}
                className="min-w-0 flex-1 truncate text-left underline-offset-2 hover:underline"
              >
                {categoryLabel(u.category)}
                <span className="text-muted-foreground">
                  {" "}
                  · {u.layer}
                  {multi && u.agent ? ` · ${u.agent}` : ""} · flag {u.flag}
                </span>
              </button>
              <span role="group" aria-label={`Label flag ${u.flag}`} className="flex gap-1">
                {labelItems.map((l) => (
                  <Button
                    key={l.value}
                    size="xs"
                    variant={now === l.value ? "default" : "outline"}
                    aria-pressed={now === l.value}
                    onClick={() => void set(u.flag, l.value)}
                  >
                    {l.label}
                  </Button>
                ))}
              </span>
            </li>
          );
        })}
      </ul>
      {score.unexplained.length > rows && (
        <Button
          variant="outline"
          size="sm"
          className="self-start"
          onClick={() => setRows((n) => n + ROWS)}
        >
          Show more
        </Button>
      )}
    </section>
  );
}
