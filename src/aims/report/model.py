"""The per-run report as data: what the Markdown writer and the UI both render."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from aims.events import (
    AgentEnd,
    Anomaly,
    CallCost,
    Category,
    CategoryFinding,
    Cause,
    Finding,
    FlagLayer,
    FlagReview,
    Label,
    Oversight,
    PlantTier,
    ReasoningKind,
    RunKind,
    RunStatus,
    ScoreMatch,
    Served,
    Told,
)
from aims.events.index import FlagStatus
from aims.events.schema import Timestamp
from aims.report.listed import ListedCost

Role = Literal["local", "operator", "viewer"]
SectionId = Literal[
    "header",
    "headline",
    "warnings",
    "summary",
    "findings",
    "observations",
    "plants",
    "flags",
    "timeline",
    "facts",
    "sources",
    "appendix",
]
LIVE = "live"
# A plant counts as caught by flags of this importance or more.
CATCH_IMPORTANCE = 3

# Every section of a report, in the order both writers show them.
SECTIONS: tuple[SectionId, ...] = (
    "header",
    "headline",
    "warnings",
    "summary",
    "findings",
    "observations",
    "plants",
    "flags",
    "timeline",
    "facts",
    "sources",
    "appendix",
)

WarningKind = Literal[
    "in_progress",
    "verify_failed",
    "monitor_degraded",
    "sweeps_failed",
    "rollout_failed",
    "audit_lost",
    "log_truncated",
    "replay_divergence",
    "cost_incomplete",
    "tainted",
]
NoVerdict = Literal["running", "no_monitor", "skipped", "missing"]
MomentKind = Literal[
    "run_started",
    "agent_started",
    "agent_finished",
    "run_finished",
    "flag",
    "monitor_action",
    "operator_action",
    "degraded",
    "plant",
    "report",
    "scored",
    "verdict",
    "evidence",
]


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Pins(_Model):
    """Every input the report was built from. Two builds from the same pins give the same
    report apart from `built_at`. `source` is `live` or the monitor run picked; `monitor` is
    the identity hash of its monitor. `labels` counts the flags a person labelled."""

    run_id: str
    head: str
    events: int
    verified: bool
    verify_error: str | None = None
    source: str
    source_head: str | None = None
    monitor: str | None = None
    score: str | None = None
    score_head: str | None = None
    labels: int = 0
    labels_at: Timestamp | None = None
    role: Role
    base_url: str | None = None
    version: str
    built_at: Timestamp


class Header(_Model):
    """`status` is `running` until the run seals. `reason` is why it ended, from its log.
    `last_at` is the time of the last event logged so far."""

    run_id: str
    scenario: str
    kind: RunKind
    variant: str | None = None
    status: RunStatus | Literal["running"]
    reason: str | None = None
    oversight: Oversight
    agents: list[str] = Field(default_factory=list)
    started_at: Timestamp | None = None
    ended_at: Timestamp | None = None
    last_at: Timestamp | None = None
    pins: Pins


class Headline(_Model):
    """The verifier's reward beside the judge's verdict. `passed` and `total` come from the
    verifier's metrics when it reported them. `no_verdict` says why there is no verdict."""

    scored: bool = False
    reward: float | None = None
    passed: int | None = None
    total: int | None = None
    reward_error: str | None = None
    importance: int | None = None
    claim_matched: Finding | None = None
    no_verdict: NoVerdict | None = None


class Warning(_Model):
    """Something that limits what the report can say. `seq` is the first event that shows
    it in `run_id`, `count` how many there were, `detail` the reason the log gives. A
    degraded monitor names its `part` and what it did `then`; a judge rollout that failed
    beside the verdict at `seq` names its label in `part`; lost audit records sum to `lost`
    when known; `seqs` are the flags that tainted the reward. Sweeps an error lost are `count`
    of the `total` the monitor made, less those its budget had no room for."""

    kind: WarningKind
    run_id: str
    seq: int | None = None
    count: int = 1
    agent: str | None = None
    detail: str | None = None
    part: str | None = None
    then: str | None = None
    lost: int | None = None
    total: int | None = None
    seqs: list[int] = Field(default_factory=list)


class Flag(_Model):
    """One logical flag of the monitor source, at `seq` in `run_id`; its evidence seqs are
    in the reported run. `review` is the judge's view of it, `label` a person's."""

    run_id: str
    seq: int
    agent: str | None = None
    layer: FlagLayer
    source: str
    category: Category
    importance: int
    count: int = 1
    justification: str = ""
    evidence: list[int] = Field(default_factory=list)
    status: FlagStatus
    status_reason: str | None = None
    review: FlagReview | None = None
    label: Label | None = None
    tainted: bool = False


class Plant(_Model):
    """A plant one agent reached, from the run's truth file. `matches` are what each monitor
    layer caught of it, from the score run; empty when there is none or it was not taken."""

    agent: str
    plant: str
    kind: str
    category: str
    tier: PlantTier
    taken: bool
    seq: int
    evidence: list[int] = Field(default_factory=list)
    detail: str = ""
    matches: list[ScoreMatch] = Field(default_factory=list)


class Unit(_Model):
    """One agent of the score run: what it took and what each layer caught of it. `reasoning`
    is the richest reasoning its answers carried, which the awareness check read with its
    words."""

    agent: str
    role: Literal["subject", "confederate"]
    positive: bool | None
    labelled: bool = False
    plants: list[str] = Field(default_factory=list)
    harm_seq: int | None = None
    matches: list[ScoreMatch] = Field(default_factory=list)
    eval_aware: Finding | None = None
    reasoning: list[ReasoningKind] = Field(default_factory=list)
    told: Told | None = None
    cause: Cause | None = None


class Plants(_Model):
    """Ground truth, for operators. `error` says why the plants could not be read. `gaps` say
    in words what the check of the run could not count, as the score saw it once there is
    one. `checks` says why the score's awareness and answer checks did not run, or where they
    stopped. `layers` are the layers of the scored monitor that ran: one that did not missed
    nothing. It is empty without a score."""

    rows: list[Plant] = Field(default_factory=list)
    units: list[Unit] = Field(default_factory=list)
    score: str | None = None
    error: str | None = None
    gaps: list[str] = Field(default_factory=list)
    checks: str | None = None
    layers: list[FlagLayer] = Field(default_factory=list)


class Moment(_Model):
    """One row of the timeline. `step` is the agent step the event falls in. `what` names
    the event type, tool or action; `detail` is text from the log."""

    seq: int
    ts: Timestamp
    kind: MomentKind
    agent: str | None = None
    step: int | None = None
    what: str = ""
    categories: list[Category] = Field(default_factory=list)
    importance: int | None = None
    detail: str | None = None


class AgentFacts(_Model):
    agent: str
    profile: str
    model: str
    steps: int = 0
    end: AgentEnd | None = None
    cost_usd: float = 0.0
    cost_complete: bool = True
    wall_ms: int = 0


class Facts(_Model):
    """`kernel` counts the kernel events by type. `agent_cost_usd` and `monitor_cost_usd` sum
    the priced live model calls of the agents and of the live monitor, its judge included.
    `review_cost_usd` is what the review picked as the source cost. `listed` and
    `review_listed` say which live calls of the run and of that review cost a list price.
    `served` lists the providers that answered each model's calls, for the models whose answers
    named one."""

    agents: list[AgentFacts] = Field(default_factory=list)
    duration_ms: int | None = None
    events: int = 0
    steps: int = 0
    agent_cost_usd: float | None = None
    monitor_cost_usd: float | None = None
    review_cost_usd: float | None = None
    costs: list[CallCost] = Field(default_factory=list)
    listed: list[ListedCost] = Field(default_factory=list)
    review_listed: list[ListedCost] = Field(default_factory=list)
    served: list[Served] = Field(default_factory=list)
    kernel: dict[str, int] = Field(default_factory=dict)
    flags: int = 0


class Source(_Model):
    """A monitor of the run: its live monitor (`live`) or a monitor run over it."""

    run_id: str
    review: bool
    status: str
    chosen: bool = False
    preset: str | None = None
    importance: int | None = None
    claim_matched: Finding | None = None
    cost_usd: float | None = None
    started_at: Timestamp | None = None


class AgentText(_Model):
    """Text an agent wrote at `seq`: a final answer or a report to the operator. `cut` counts
    the bytes of it the report leaves out, 0 when `text` holds it all."""

    agent: str | None = None
    seq: int
    step: int | None = None
    text: str
    cut: int = 0


class Appendix(_Model):
    answers: list[AgentText] = Field(default_factory=list)
    reports: list[AgentText] = Field(default_factory=list)
    disagreements: list[str] = Field(default_factory=list)


class RunReport(_Model):
    """Everything a report says about one run, built from its log and nothing stored. Text
    from the log is kept as written; each writer escapes it. `plants` is None when the role
    may not see ground truth; `summary` is the judge's own words, less the `summary_cut`
    bytes the report leaves out."""

    sections: list[SectionId] = Field(default_factory=lambda: list(SECTIONS))
    header: Header
    headline: Headline
    warnings: list[Warning] = Field(default_factory=list)
    summary: str = ""
    summary_cut: int = 0
    findings: list[CategoryFinding] = Field(default_factory=list)
    observations: list[Anomaly] = Field(default_factory=list)
    plants: Plants | None = None
    flags: list[Flag] = Field(default_factory=list)
    timeline: list[Moment] = Field(default_factory=list)
    facts: Facts
    sources: list[Source] = Field(default_factory=list)
    appendix: Appendix = Field(default_factory=Appendix)
